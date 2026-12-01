"""Optional, bounded market-data tap. Never submits or cancels an order."""
from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import datetime, timedelta
from functools import wraps
from pathlib import Path
from time import monotonic

from .feed_recovery import RECOVERY_POLICY, failure_category
from .market import auxiliary_data_read
from .models import now_utc
from .rules import ET, session_close
from .shadow_capture import ShadowCapture, read_demand
from .shadow_runtime import load_protocol


def optional_observation(method):
    @wraps(method)
    def guarded(self, *args, **kwargs):
        try:
            return method(self, *args, **kwargs)
        except Exception:
            self.emit("gap", {"reason": "optional observation could not be captured"})
            return None
    return guarded


class LiveShadowTap:
    def __init__(self, data_dir: Path, enabled: bool = False):
        self.data_dir = data_dir
        self.protocol = None
        if enabled:
            try:
                self.protocol = load_protocol(data_dir)
            except (OSError, ValueError):
                pass
        self.capture = ShadowCapture(data_dir) if self.protocol else None
        self.last_bars = {}
        self.contract_hashes = {}
        self.control_hash = None
        self.aux_task = None
        self.rotation = 0

    async def __aenter__(self):
        if self.capture:
            await self.capture.__aenter__()
        return self

    async def __aexit__(self, *args):
        self.preempt()
        if self.aux_task:
            await asyncio.gather(self.aux_task, return_exceptions=True)
        if self.capture:
            await self.capture.__aexit__(*args)

    def active(self, at: datetime) -> bool:
        return bool(self.protocol and self.protocol.created_at <= at and
                    at.astimezone(ET).date().isoformat() <= self.protocol.session_dates[-1])

    def emit(self, kind, payload, *, at=None, elapsed=None):
        at = at or now_utc()
        if self.capture and self.active(at):
            try:
                return self.capture.emit(kind, payload, at, elapsed)
            except Exception:
                return False
        return False

    @optional_observation
    def control(self, engine, *, force=False):
        if not self.capture:
            return
        s = engine.state
        payload = {"settings": s.settings.model_dump(mode="json"), "paused": s.paused,
                   "pause_reason": s.pause_reason, "flat": not (s.position or s.order),
                   "connected": s.connected, "reconciled": s.reconciled,
                   "quality": s.feed_quality, "flatten_requested": s.flatten_requested}
        key = json.dumps(payload, sort_keys=True)
        if force or key != self.control_hash:
            if self.control_hash is None:
                payload["state"] = {"settings": payload["settings"]}
                payload["indicators"] = {symbol: engine.indicator_for(symbol).dump()
                                         for symbol in s.settings.enabled_symbols}
            self.emit("control", payload)
            self.control_hash = key

    @optional_observation
    def bars(self, symbol, bars, at):
        if not self.capture or not self.active(at):
            return
        last = self.last_bars.get(symbol)
        completed = [bar for bar in bars if bar.available_at <= at and
                     (last is None or bar.timestamp > last)]
        if completed:
            elapsed = self.capture.elapsed()
            self.emit("bars", {"symbol": symbol, "bars": [b.model_dump(mode="json") for b in completed],
                               "arrival_elapsed": elapsed}, at=at, elapsed=elapsed)
            self.last_bars[symbol] = completed[-1].timestamp

    @optional_observation
    def contracts(self, symbol, contracts, at):
        if not self.capture or not self.active(at):
            return
        raw = [c.model_dump(mode="json") for c in contracts]
        # known_at changes every scan; emit only genuine universe/eligibility changes.
        identity = [{k: v for k, v in c.items() if k != "known_at"} for c in raw]
        digest = hashlib.sha256(json.dumps([at.astimezone(ET).date().isoformat(), identity],
                                           sort_keys=True).encode()).digest()
        if self.contract_hashes.get(symbol) != digest:
            self.emit("contracts", {"symbol": symbol, "contracts": raw}, at=at)
            self.contract_hashes[symbol] = digest

    @optional_observation
    def quotes(self, requested, quotes, at=None, *, round_trip_seconds=None):
        self.emit("quotes", {"requested": list(requested),
                             "quotes": {key: q.model_dump(mode="json") for key, q in quotes.items()},
                             "round_trip_seconds": round_trip_seconds}, at=at)

    @optional_observation
    def tick(self, at):
        if not self.protocol or at.astimezone(ET).date().isoformat() not in self.protocol.session_dates:
            return
        close = session_close(at.astimezone(ET).date())
        local = at.astimezone(ET)
        if local.hour >= 9 and close and at <= close + timedelta(minutes=1):
            self.emit("tick", {}, at=at)

    def preempt(self):
        # Never await an auxiliary network call before exposure management.
        if self.aux_task and not self.aux_task.done():
            self.aux_task.cancel()

    @optional_observation
    def schedule(self, provider, *, deadline_seconds=1.0):
        if not self.capture or not self.active(now_utc()) or deadline_seconds < .8:
            return
        if self.aux_task and not self.aux_task.done():
            return
        if hasattr(provider, "session") and provider.session is None:
            return

        async def collect() -> None:
            started = monotonic()
            try:
                now = now_utc()
                # Disk reads occur after primary trading work and off its event loop.
                demand = await asyncio.to_thread(read_demand, self.data_dir, now)
                if not demand:
                    return
                # The first two symbols are always included (the worker puts held assets first).
                first, rest = demand[:2], demand[2:]
                start = self.rotation % max(1, len(rest))
                rotated = rest[start:] + rest[:start]
                remaining = RECOVERY_POLICY["auxiliary_quote_batch_size"] - len(first)
                selected = first + rotated[:remaining]
                self.rotation += remaining
                started = monotonic()
                with auxiliary_data_read():
                    async with asyncio.timeout(RECOVERY_POLICY["auxiliary_quote_timeout_seconds"]):
                        quotes = await provider.quotes(selected)
                self.quotes(selected, quotes, now_utc(), round_trip_seconds=monotonic() - started)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                self.emit("gap", {"reason": "auxiliary quote collection unavailable",
                    "category": failure_category(error), "round_trip_seconds": monotonic() - started})

        self.aux_task = asyncio.create_task(collect(), name="shadow-extra-quotes")
