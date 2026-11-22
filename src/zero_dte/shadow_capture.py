"""Bounded, append-only market observations shared by the two shadow experiment arms."""
from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import uuid
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic

log = logging.getLogger(__name__)
_MIB = 1024 * 1024
_MAX_FRAME = _MIB
_KINDS = {"bars", "contracts", "quotes", "tick", "gap", "control"}
_FILE = re.compile(r"(\d{8}T\d{12}Z-[0-9a-f]{12})(?:\.(\d{6}))?\.jsonl")
_OCC = re.compile(r"(?:SPY|QQQ|IWM)([0-9]{6})[CP]([0-9]{8})")
_PRIVATE = re.compile(rb'https?://|"[a-z0-9_.-]*(?:password|secret(?:_key)?|authorization|'
                      rb'api[_-]?key|token|credentials|webhook_url)"\s*:', re.I)


def _utc() -> datetime:
    return datetime.now(UTC)


def _line(packet: dict) -> bytes:
    return (json.dumps(packet, separators=(",", ":"), allow_nan=False) + "\n").encode()


def _file_key(name: str) -> tuple[str, int] | None:
    match = _FILE.fullmatch(name)
    return (match[1], int(match[2] or 0)) if match else None


class _StorageFull(Exception):
    pass


class _Segments:
    """Used by the single writer only. A failed append rolls back to a record boundary."""

    def __init__(self, directory: Path, run_id: str, segment_bytes: int, total_bytes: int):
        self.directory, self.run_id = directory, run_id
        self.segment_bytes, self.total_bytes = segment_bytes, total_bytes
        self.part = self.size = 0
        self.total: int | None = None

    def append(self, line: bytes):
        if self.total is None:
            self.directory.mkdir(parents=True, exist_ok=True)
            self.total = sum(p.stat().st_size for p in self.directory.glob("*.jsonl"))
        if self.total + len(line) > self.total_bytes:
            raise _StorageFull
        if len(line) > self.segment_bytes:
            raise ValueError("Capture record exceeds segment size")
        if self.size and self.size + len(line) > self.segment_bytes:
            self.part += 1
            self.size = 0
        suffix = f".{self.part:06d}" if self.part else ""
        file = self.directory / f"{self.run_id}{suffix}.jsonl"
        with file.open("ab", buffering=0) as stream:
            if stream.tell() != self.size:
                # A short/failed write may have left an unterminated record.
                if stream.tell() < self.size:
                    raise OSError("Capture file was truncated")
                stream.truncate(self.size)
            if stream.write(line) != len(line):
                raise OSError("Incomplete capture write")
        self.size += len(line)
        self.total += len(line)


class ShadowCapture:
    drain_timeout = 2.0

    def __init__(self, data_dir: Path, *, capacity: int = 256, queue_bytes: int = 8 * _MIB,
                 segment_bytes: int = 64 * _MIB, total_bytes: int = 512 * _MIB):
        if min(capacity, queue_bytes, segment_bytes, total_bytes) < 1:
            raise ValueError("Capture limits must be positive")
        self.run_id = f"{_utc():%Y%m%dT%H%M%S%fZ}-{uuid.uuid4().hex[:12]}"
        self._root = Path(data_dir) / "shadow"
        self._segments = _Segments(self._root / "events", self.run_id, segment_bytes, total_bytes)
        self._origin = monotonic()
        self._budget, self._used = queue_bytes, 0
        self._queue: asyncio.Queue[tuple[int, bytes, str, float]] = asyncio.Queue(capacity)
        self._wake = asyncio.Event()
        self._worker: asyncio.Task | None = None
        self._stopping = self.closed = self.storage_full = False
        self.shutdown_timed_out = self.health_write_failed = False
        self.last_sequence = self.written_sequence = self.dropped = self.failed = 0

    def elapsed(self) -> float:
        return monotonic() - self._origin

    def snapshot(self) -> dict:
        return {"schema_version": 1, "run_id": self.run_id, "updated_at": _utc().isoformat(),
                "last_sequence": self.last_sequence, "written_sequence": self.written_sequence,
                "queued": self._queue.qsize(), "dropped": self.dropped, "failed": self.failed,
                "storage_full": self.storage_full, "closed": self.closed,
                "shutdown_timed_out": self.shutdown_timed_out,
                "health_write_failed": self.health_write_failed}

    async def __aenter__(self):
        if self._worker is not None:
            raise RuntimeError("Capture already started")
        self._worker = asyncio.create_task(self._run(), name="shadow-capture")
        self._wake.set()
        return self

    def _packet(self, seq: int, kind: str, payload: dict, stamp: str, elapsed: float) -> bytes:
        return _line({"schema_version": 1, "run_id": self.run_id, "sequence": seq,
                      "observed_at": stamp, "elapsed": elapsed, "kind": kind, "payload": payload})

    def emit(self, kind: str, payload: dict, observed_at: datetime | None = None,
             elapsed: float | None = None) -> bool:
        """Called on the engine event loop; owns a serialized snapshot and never performs I/O."""
        if self._worker is None or self._stopping:
            return False
        self.last_sequence += 1
        self._wake.set()
        if self.storage_full or self._queue.full():
            self.dropped += 1
            return False
        try:
            at = observed_at if observed_at is not None else _utc()
            seconds = self.elapsed() if elapsed is None else elapsed
            if (kind not in _KINDS or not isinstance(payload, dict) or at.utcoffset() is None
                or not math.isfinite(seconds) or seconds < 0):
                raise ValueError
            stamp = at.astimezone(UTC).isoformat()
            line = self._packet(self.last_sequence, kind, payload, stamp, seconds)
            if (len(line) > min(_MAX_FRAME, self._segments.segment_bytes)
                or self._used + len(line) > self._budget or _PRIVATE.search(line)):
                raise ValueError
            self._queue.put_nowait((self.last_sequence, line, stamp, seconds))
            self._used += len(line)
            return True
        except Exception:
            self.dropped += 1
            return False

    def _gap_through(self, seq: int, stamp: str, elapsed: float):
        if seq > self.written_sequence:
            self._segments.append(self._packet(seq, "gap", {"reason": "capture_loss",
                "first_sequence": self.written_sequence + 1, "last_sequence": seq}, stamp, elapsed))
            self.written_sequence = seq

    def _append_batch(self, batch, target: int, stamp: str, elapsed: float):
        for seq, line, arrived, offset in batch:
            self._gap_through(seq - 1, arrived, offset)
            self._segments.append(line)
            self.written_sequence = seq
        self._gap_through(target, stamp, elapsed)

    def _publish_health(self, health: dict):
        self._root.mkdir(parents=True, exist_ok=True)
        dest = self._root / "capture-health.json"
        tmp = self._root / f"capture-health-{self.run_id}.tmp"
        tmp.write_bytes(_line(health))
        tmp.replace(dest)

    async def _run(self):
        next_health = 0.
        while True:
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=1)
            except TimeoutError:
                pass
            self._wake.clear()
            batch = []
            while len(batch) < 32 and not self._queue.empty():
                packet = self._queue.get_nowait()
                self._used -= len(packet[1])
                batch.append(packet)
            target = batch[-1][0] if not self._queue.empty() else self.last_sequence
            if not self.storage_full and target > self.written_sequence:
                try:
                    await asyncio.to_thread(self._append_batch, batch, target,
                                            _utc().isoformat(), self.elapsed())
                except Exception as error:
                    self.failed += max(1, sum(item[0] > self.written_sequence for item in batch))
                    if isinstance(error, _StorageFull):
                        self.storage_full = True
                    log.warning("Shadow capture write failed (%s)", type(error).__name__)
            elif self.storage_full:
                self.dropped += len(batch)
            for _ in batch:
                self._queue.task_done()
            if not self._queue.empty():
                self._wake.set()
            # emit() can enqueue/drop new observations while a batch is being written.
            self.closed = self._stopping and self._queue.empty() and target == self.last_sequence
            if self.closed or monotonic() >= next_health:
                try:
                    await asyncio.to_thread(self._publish_health, self.snapshot())
                    self.health_write_failed = False
                except Exception:
                    self.health_write_failed = True
                next_health = monotonic() + 1
            if self.closed:
                break

    async def __aexit__(self, *_):
        if self._worker is None:
            return
        self._stopping = True
        self._wake.set()
        done, _ = await asyncio.wait({self._worker}, timeout=self.drain_timeout)
        if not done:
            # Allow the one in-flight filesystem call to finish. Don't wait for disk in shutdown.
            self.shutdown_timed_out = True
            while not self._queue.empty():
                self._used -= len(self._queue.get_nowait()[1])
                self._queue.task_done()
                self.dropped += 1
            self._wake.set()
            log.warning("Shadow capture drain timed out")
        elif not self._worker.cancelled() and self._worker.exception() is not None:
            log.warning("Shadow capture worker stopped unexpectedly")


def read_demand(data_dir: Path, now: datetime, *, max_age: float = 5,
                max_symbols: int = 256) -> list[str]:
    """Read a bounded worker-owned demand file and retain its held-position-first order."""
    try:
        with (Path(data_dir) / "shadow" / "demand.json").open("rb") as stream:
            body = stream.read(32 * 1024 + 1)
        if len(body) > 32 * 1024 or now.utcoffset() is None:
            return []
        demand = json.loads(body)
        updated = datetime.fromisoformat(demand["updated_at"])
        if updated.utcoffset() is None or not 0 <= (now.astimezone(UTC) - updated.astimezone(UTC)).total_seconds() <= max_age:
            return []
        symbols = demand["contracts"]
        if not isinstance(symbols, list):
            return []
        result = {}
        for symbol in symbols:
            if len(result) >= min(max_symbols, 256):
                break
            match = _OCC.fullmatch(symbol) if isinstance(symbol, str) else None
            if match and int(match[2]) > 0:
                try:
                    datetime.strptime(match[1], "%y%m%d")
                except ValueError:
                    continue
                result[symbol] = None
        return list(result)
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        return []


def _health(directory: Path) -> dict:
    try:
        with (directory / "capture-health.json").open("rb") as stream:
            body = json.loads(stream.read(16_385))
        return body if isinstance(body, dict) else {}
    except (OSError, ValueError):
        return {}


def read_new(data_dir: Path, cursor: dict | None = None, *, limit: int = 500
             ) -> tuple[list[dict], dict | None, list[str]]:
    """Tail one run at a time. Return restartable byte cursor and explicit continuity issues."""
    if not 1 <= limit <= 500:
        raise ValueError("Read limit must be 1–500")
    root = Path(data_dir) / "shadow"
    issues: list[str] = []
    records = []
    directory = root / "events"
    try:
        files = sorted(((key, file) for file in directory.glob("*.jsonl")
                        if (key := _file_key(file.name)) is not None and not file.is_symlink()),
                       key=lambda item: item[0])
    except OSError:
        return [], cursor, ["capture_read_error"]
    health = _health(root)
    resume = cursor.copy() if isinstance(cursor, dict) else None
    if resume:
        try:
            key = _file_key(resume["file"])
            if (not key or resume["run_id"] != key[0] or type(resume["offset"]) is not int
                or resume["offset"] < 0 or type(resume["sequence"]) is not int or resume["sequence"] < 0):
                raise ValueError
        except (TypeError, KeyError, ValueError):
            return [], None, ["invalid_capture_cursor"]
        files = [(index, path) for index, path in files if index >= key]
        if not files or files[0][0] != key:
            issues.append("missing_capture_file")
    if not files:
        if health.get("storage_full") or (
            health.get("closed") and health.get("last_sequence") != health.get("written_sequence")
        ):
            issues.append("unwritten_capture_tail")
        return [], resume, issues

    previous = resume.get("sequence", 0) if resume else 0
    previous_run = resume.get("run_id") if resume else None
    read_bytes = 0
    for i, ((run, _part), file) in enumerate(files):
        if previous_run and run != previous_run:
            # Keep issues on the same run as the returned records.
            if records:
                break
            issues.append("capture_run_changed")
            previous = 0
        previous_run = run
        offset = resume["offset"] if resume and resume["file"] == file.name else 0
        try:
            with file.open("rb") as stream:
                if offset > file.stat().st_size:
                    issues.append("truncated_capture_file")
                    offset = 0
                stream.seek(offset)
                resume = {"file": file.name, "offset": offset, "run_id": run, "sequence": previous}
                while len(records) < limit:
                    line = stream.readline(_MAX_FRAME + 1)
                    if not line:
                        break
                    if read_bytes and read_bytes + len(line) > 4 * _MIB:
                        return records, resume, list(dict.fromkeys(issues))
                    read_bytes += len(line)
                    if len(line) > _MAX_FRAME:
                        issues.append("oversized_capture_record")
                        while line and not line.endswith(b"\n"):
                            line = stream.readline(_MAX_FRAME + 1)
                        resume["offset"] = stream.tell()
                        continue
                    if not line.endswith(b"\n"):
                        sealed = (i + 1 < len(files) or health.get("run_id") == run and health.get("closed"))
                        if sealed:
                            issues.append("incomplete_capture_tail")
                            resume["offset"] = stream.tell()
                        break
                    resume["offset"] = stream.tell()
                    try:
                        record = json.loads(line)
                        seq = record["sequence"]
                        observed = datetime.fromisoformat(record["observed_at"])
                        if (record["schema_version"] != 1 or record["run_id"] != run
                            or record["kind"] not in _KINDS or not isinstance(record["payload"], dict)
                            or type(seq) is not int or seq < 1 or observed.utcoffset() is None
                            or not math.isfinite(record["elapsed"]) or record["elapsed"] < 0):
                            raise ValueError
                    except (ValueError, TypeError, KeyError, OverflowError):
                        issues.append("invalid_capture_record")
                        continue
                    if seq <= previous:
                        issues.append("reordered_capture_record")
                        continue
                    if seq != previous + 1:
                        issues.append("capture_sequence_gap")
                    previous = resume["sequence"] = seq
                    records.append(record)
            if len(records) == limit:
                break
            if health.get("run_id") == run and (health.get("closed") or health.get("storage_full")):
                if i == len(files) - 1 and health.get("written_sequence", 0) < health.get("last_sequence", 0):
                    issues.append("unwritten_capture_tail")
        except OSError:
            issues.append("capture_read_error")
            break
    if (not records and health.get("storage_full") and health.get("last_sequence", 0) > 0
        and not any(index[0] == health.get("run_id") for index, _ in files)):
        issues.append("unwritten_capture_tail")
    return records, resume, list(dict.fromkeys(issues))
