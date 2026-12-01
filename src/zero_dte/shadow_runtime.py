"""Disk-only experiment registration, replay, worker, and public status.

This module deliberately has no market-data or live-broker constructor.
"""
from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import os
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path

from .feed_recovery import EXIT_QUOTE_POLICY, RECOVERY_POLICY
from .models import now_utc
from .rules import ET, session_close
from .shadow_capture import read_new
from .shadow_models import FrozenSettings, ShadowPacket, ShadowProtocol, implementation_hash


def atomic_json(path: Path, value: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(value, allow_nan=False, separators=(",", ":")) + "\n")
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def read_json(path: Path, max_bytes: int = 256 * 1024) -> dict:
    with path.open("rb") as stream:
        body = stream.read(max_bytes + 1)
    if len(body) > max_bytes:
        raise ValueError("Experiment file too large")
    value = json.loads(body)
    if not isinstance(value, dict):
        raise ValueError("Expected experiment object")
    return value


def register(data_dir: Path, *, start: date | None = None, at: datetime | None = None) -> ShadowProtocol:
    from .storage import Store

    at = at or now_utc()
    root = data_dir / "shadow"
    if (root / "protocol.json").exists():
        raise ValueError("An experiment is already registered; preserve it before creating another")
    state, _ = Store(data_dir).load()
    if state.position or state.order or not state.reconciled:
        raise ValueError("Register only with a reconciled, flat paper ledger")
    day = start or at.astimezone(ET).date()
    # Never register a partial decision window as a full session.
    if day < at.astimezone(ET).date() or (
        day == at.astimezone(ET).date() and at.astimezone(ET).strftime("%H:%M") >= "09:30"
    ):
        day = at.astimezone(ET).date() + timedelta(days=1)
    dates = []
    while len(dates) < 20:
        if session_close(day) is not None:
            dates.append(day.isoformat())
        day += timedelta(days=1)
    protocol = ShadowProtocol(id=uuid.uuid4().hex, created_at=at, baseline=FrozenSettings.model_validate(state.settings.model_dump()),
                              starting_equity=state.equity, session_dates=tuple(dates))
    root.mkdir(parents=True, exist_ok=True)
    # Exclusive create prevents two registrations from overwriting the preregistration.
    with (root / "protocol.json").open("x") as stream:
        stream.write(protocol.model_dump_json(indent=2) + "\n")
    return protocol


def load_protocol(data_dir: Path) -> ShadowProtocol:
    return ShadowProtocol.model_validate(read_json(data_dir / "shadow" / "protocol.json"))


def read_status(data_dir: Path, now: datetime | None = None) -> dict:
    root = Path(data_dir) / "shadow"
    if not (root / "protocol.json").exists():
        return {"enabled": False, "status": "disabled"}
    try:
        protocol = load_protocol(Path(data_dir))
        try:
            status = read_json(root / "status.json")
        except FileNotFoundError:
            status = {}
        if status.get("protocol_id", protocol.id) != protocol.id:
            raise ValueError("Wrong experiment status")
        heartbeat = status.get("heartbeat")
        stamp = datetime.fromisoformat(heartbeat) if heartbeat else None
        stale = not stamp or stamp.utcoffset() is None or not 0 <= (
            (now or now_utc()) - stamp).total_seconds() <= 10
        state = status.get("status", "waiting")
        state = {"scheduled": "waiting", "running": "collecting", "complete": "completed"}.get(state, state)
        if any(s.get("status") == "incomplete" for s in status.get("sessions", [])) and state != "error":
            state = "incomplete"
        if status.get("capture_healthy") is False and state not in {"completed", "error"}:
            stale = True
        # Explicit allowlist keeps capture paths, tracebacks, and transport details private.
        public = {key: status[key] for key in (
            "heartbeat", "capital_model", "sessions_closed", "valid_pairs", "sessions",
            "variants", "current_session", "heldout", "capture_healthy", "replaying",
            "implementation_amendment", "effective_ranking_window_seconds", "observed_at", "last_sequence", "capture",
        ) if key in status}
        return {**public, "enabled": True, "status": state, "stale": stale,
                "protocol": protocol.model_dump(mode="json")}
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        return {"enabled": True, "status": "error", "stale": True,
                "error": "Experiment status unavailable; inspect the local experiment worker"}


class CaptureReplay:
    """Normalize process-local capture clocks into one deterministic experiment stream."""

    def __init__(self, protocol: ShadowProtocol, *, amendment: dict | None = None):
        from .shadow import PairedShadowRunner

        current_hash = implementation_hash()
        self.amendment = None
        self.timing_effective_at = None
        self.timing_applied = False
        self.ranking_after = None
        self.quote_policy_effective_at = None
        self.quote_policy_applied = False
        recorded_amendment = amendment
        validation_hash = current_hash
        if isinstance(amendment, dict) and amendment.get("kind") == "exit_quote_quality":
            prior = amendment.get("prior_amendment", {})
            baseline_hash = hashlib.sha256(json.dumps(protocol.baseline.model_dump(mode="json"),
                sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            approved = (amendment.get("schema_version") == 1
                and amendment.get("protocol_id") == protocol.id
                and amendment.get("original_implementation_hash") == protocol.implementation_hash
                and amendment.get("repaired_implementation_hash") == current_hash
                and amendment.get("user_approved") is True
                and amendment.get("parameters_changed") is False
                and amendment.get("risk_settings_changed") is False
                and amendment.get("schedule_changed") is False
                and amendment.get("flat_confirmed") is True
                and amendment.get("entries_paused") is True
                and amendment.get("broker_flat_verified") is True
                and amendment.get("exit_quote_policy") == EXIT_QUOTE_POLICY
                and amendment.get("baseline_sha256") == baseline_hash
                and isinstance(prior, dict) and prior.get("kind") == "feed_capture_recovery"
                and amendment.get("previous_implementation_hash") == prior.get("repaired_implementation_hash"))
            if not approved:
                raise ValueError("Experiment implementation changed; a matching approved amendment is required")
            try:
                approval = datetime.fromisoformat(amendment["approved_at"])
                effective = datetime.fromisoformat(amendment["effective_at"])
                previous_effective = datetime.fromisoformat(prior["effective_at"])
                if (approval.utcoffset() is None or effective.utcoffset() is None
                        or previous_effective.utcoffset() is None or effective < approval
                        or approval < previous_effective or approval < protocol.created_at):
                    raise ValueError
            except (KeyError, ValueError, TypeError):
                raise ValueError("Invalid quote-policy approval/cutover clock") from None
            self.quote_policy_effective_at = effective
            validation_hash = amendment["previous_implementation_hash"]
            amendment = prior
        if isinstance(amendment, dict) and amendment.get("kind") == "feed_capture_recovery":
            prior = amendment.get("prior_amendment", {})
            previous_hash = amendment.get("previous_implementation_hash")
            baseline_hash = hashlib.sha256(json.dumps(protocol.baseline.model_dump(mode="json"),
                sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            approved = (amendment.get("schema_version") == 1
                and amendment.get("protocol_id") == protocol.id
                and amendment.get("original_implementation_hash") == protocol.implementation_hash
                and amendment.get("repaired_implementation_hash") == validation_hash
                and amendment.get("user_approved") is True
                and amendment.get("parameters_changed") is False
                and amendment.get("risk_settings_changed") is False
                and amendment.get("schedule_changed") is False
                and amendment.get("recovery_policy") == RECOVERY_POLICY
                and amendment.get("baseline_sha256") == baseline_hash
                and isinstance(previous_hash, str) and len(previous_hash) == 64
                and all(c in "0123456789abcdef" for c in previous_hash)
                and isinstance(prior, dict) and prior.get("kind") == "minute_ranking_timing"
                and amendment.get("previous_implementation_hash") == prior.get("repaired_implementation_hash"))
            if not approved:
                raise ValueError("Experiment implementation changed; a matching approved amendment is required")
            try:
                approval = datetime.fromisoformat(amendment["approved_at"])
                effective = datetime.fromisoformat(amendment["effective_at"])
                previous_effective = datetime.fromisoformat(prior["effective_at"])
                if (approval.utcoffset() is None or effective.utcoffset() is None
                        or previous_effective.utcoffset() is None or effective < approval
                        or approval < previous_effective or approval < protocol.created_at):
                    raise ValueError
                close = session_close(effective.astimezone(ET).date())
                if close and close.replace(hour=9, minute=30) <= effective < close:
                    raise ValueError
            except (KeyError, ValueError, TypeError):
                raise ValueError("Recovery maintenance requires an approved off-hours cutover") from None
            validation_hash = amendment["previous_implementation_hash"]
            amendment = prior
        if protocol.implementation_hash != current_hash:
            common = (isinstance(amendment, dict) and amendment.get("schema_version") == 1
                and amendment.get("protocol_id") == protocol.id
                and amendment.get("original_implementation_hash") == protocol.implementation_hash
                and amendment.get("repaired_implementation_hash") == validation_hash
                and amendment.get("user_approved") is True
                and amendment.get("schedule_changed") is False)
            if not isinstance(amendment, dict):
                raise ValueError("Experiment implementation changed; a matching approved amendment is required")
            restore = (common and amendment.get("kind") == "shadow_indicator_restore"
                       and amendment.get("parameters_changed") is False)
            prior = amendment.get("prior_amendment", {}) if common else {}
            timing = (common and amendment.get("kind") == "minute_ranking_timing"
                and amendment.get("parameters_changed") is True
                and amendment.get("risk_settings_changed") is False
                and amendment.get("ranking_window_seconds_before") == protocol.ranking_window_seconds
                and amendment.get("ranking_window_seconds_after") == 10
                and amendment.get("bar_poll_interval_seconds") == 10
                and amendment.get("max_setup_age_seconds") == 30
                and isinstance(prior, dict) and prior.get("kind") == "shadow_indicator_restore"
                and prior.get("protocol_id") == protocol.id
                and prior.get("original_implementation_hash") == protocol.implementation_hash
                and prior.get("user_approved") is True)
            if not (restore or timing):
                raise ValueError("Experiment implementation changed; a matching approved amendment is required")
            try:
                approved_at = datetime.fromisoformat(amendment["approved_at"])
                if approved_at.utcoffset() is None:
                    raise ValueError
                if timing:
                    effective_at = datetime.fromisoformat(amendment["effective_at"])
                    if (effective_at.utcoffset() is None or effective_at < approved_at
                            or effective_at < protocol.created_at):
                        raise ValueError
                    self.timing_effective_at = effective_at
                    self.ranking_after = amendment["ranking_window_seconds_after"]
            except (KeyError, TypeError, ValueError):
                raise ValueError("Invalid amendment approval/cutover clock") from None
            if not isinstance(recorded_amendment, dict):
                raise ValueError("An amendment record is required")
            self.amendment = dict(recorded_amendment)
        self.protocol = protocol
        self.runner = PairedShadowRunner(protocol)
        self.cursor = None
        self.run_id = None
        self.offset = 0.0
        self.sequence = 0
        self.last_at = protocol.created_at
        self.last_elapsed = 0.0
        self.issues: set[str] = set()
        self.last_issue_cursor = None

    async def packet(self, kind, payload, at, elapsed):
        if self.quote_policy_effective_at and not self.quote_policy_applied and at >= self.quote_policy_effective_at:
            self.runner.amend_exit_quotes(self.quote_policy_effective_at)
            self.quote_policy_applied = True
        if self.timing_effective_at and not self.timing_applied and at >= self.timing_effective_at:
            self.runner.amend_ranking(self.ranking_after if self.ranking_after is not None else 10.0, self.timing_effective_at)
            self.timing_applied = True
        self.sequence += 1
        frame = ShadowPacket(run_id=self.protocol.id, sequence=self.sequence,
                             observed_at=at, elapsed=elapsed, kind=kind, payload=payload)
        await self.runner.consume(frame)
        self.last_at, self.last_elapsed = at, elapsed

    async def poll(self, data_dir: Path) -> int:
        records, cursor, issues = await asyncio.to_thread(read_new, data_dir, self.cursor)
        self.cursor = cursor
        for raw in records:
            at = datetime.fromisoformat(raw["observed_at"])
            if at < self.protocol.created_at:
                continue
            changed = self.run_id is not None and self.run_id != raw["run_id"]
            if self.run_id != raw["run_id"]:
                self.offset = max(self.last_elapsed, (at - self.protocol.created_at).total_seconds()) - raw["elapsed"]
                self.run_id = raw["run_id"]
            elapsed = self.offset + raw["elapsed"]
            regress = at < self.last_at or elapsed < self.last_elapsed
            at, elapsed = max(at, self.last_at), max(elapsed, self.last_elapsed)
            reasons = [i for i in issues if i != "capture_run_changed"]
            if changed:
                reasons.append("producer_restart")
            if regress:
                reasons.append("capture_clock_regressed")
            if reasons:
                await self.packet("gap", {"reason": ", ".join(sorted(set(reasons)))}, at, elapsed)
                self.issues.update(reasons)
                issues = []
            payload = dict(raw["payload"])
            if "arrival_elapsed" in payload:
                payload["arrival_elapsed"] += self.offset
            await self.packet(raw["kind"], payload, at, elapsed)
        # A corrupt/truncated tail can have no valid following record. Do not lose it.
        fresh = set(issues) - {"capture_run_changed"}
        fingerprint = (json.dumps(cursor, sort_keys=True), tuple(sorted(fresh)))
        if fresh and fingerprint != self.last_issue_cursor:
            self.issues.update(fresh)
            await self.packet("gap", {"reason": ", ".join(sorted(fresh))}, self.last_at, self.last_elapsed)
            self.last_issue_cursor = fingerprint
        return len(records)

    def status(self):
        return {**self.runner.snapshot(), "protocol_id": self.protocol.id,
                "implementation_amendment": self.amendment}


def load_amendment(data_dir: Path) -> dict | None:
    try:
        return read_json(data_dir / "shadow" / "implementation-amendment.json", 16384)
    except FileNotFoundError:
        return None


async def replay(data_dir: Path) -> dict:
    study = CaptureReplay(load_protocol(data_dir), amendment=load_amendment(data_dir))
    while await study.poll(data_dir):
        pass
    return study.status()


async def worker(data_dir: Path, stop: asyncio.Event):
    root = data_dir / "shadow"
    root.mkdir(parents=True, exist_ok=True)
    with (root / "worker.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Another experiment worker owns this study") from None
        study = CaptureReplay(load_protocol(data_dir), amendment=load_amendment(data_dir))
        last_publish = 0.0
        while not stop.is_set():
            try:
                count = await study.poll(data_dir)
                clock = asyncio.get_running_loop().time()
                if clock - last_publish >= .5 or not count:
                    at = now_utc()
                    held = study.runner.held_contracts()
                    contracts = study.runner.ordered_needed_contracts()
                    current = 0 <= (at - study.last_at).total_seconds() <= 5
                    demand = {"updated_at": at.isoformat(), "contracts": contracts[:256] if current else [],
                              "held": sorted(held), "protocol_id": study.protocol.id}
                    try:
                        health = await asyncio.to_thread(read_json, root / "capture-health.json", 8192)
                        stamp = datetime.fromisoformat(health["updated_at"])
                        healthy = (stamp.utcoffset() is not None and not health.get("closed")
                                   and not health.get("storage_full")
                                   and 0 <= (at - stamp).total_seconds() <= 10)
                    except (OSError, ValueError, KeyError, TypeError):
                        healthy = False
                    status = {**study.status(), "heartbeat": at.isoformat(),
                              "capture_healthy": healthy, "replaying": bool(count) and not current,
                              "capture": {key: health.get(key) for key in (
                                  "updated_at", "queued", "dropped", "failed", "storage_full", "closed")}
                                  if healthy else None}
                    await asyncio.to_thread(atomic_json, root / "status.json", status)
                    await asyncio.to_thread(atomic_json, root / "demand.json", demand)
                    last_publish = clock
                if count:
                    await asyncio.sleep(0)
                    continue
                try:
                    await asyncio.wait_for(stop.wait(), .25)
                except TimeoutError:
                    pass
            except Exception:
                # Never serialize broker/transport exceptions or discard recorded observations.
                await asyncio.to_thread(atomic_json, root / "status.json", {
                    "protocol_id": study.protocol.id, "heartbeat": now_utc().isoformat(),
                    "status": "error"})
                await asyncio.to_thread(atomic_json, root / "demand.json", {
                    "updated_at": now_utc().isoformat(), "contracts": []})
                raise RuntimeError("Experiment replay failed; recorded observations preserved") from None
