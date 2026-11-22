import asyncio
import json
import threading
from datetime import UTC, datetime, timedelta

import pytest

from zero_dte.shadow_capture import ShadowCapture, read_demand, read_new

NOW = datetime(2026, 11, 23, 14, 45, tzinfo=UTC)
RUN = "20261123T144500000000Z-0123456789ab"


def health(path):
    return json.loads((path / "shadow" / "capture-health.json").read_bytes())


def event_file(path, suffix=""):
    directory = path / "shadow" / "events"
    directory.mkdir(exist_ok=True, parents=True)
    return directory / f"{RUN}{suffix}.jsonl"


def record(seq):
    return json.dumps({"schema_version": 1, "run_id": RUN, "sequence": seq, "kind": "tick",
                       "observed_at": NOW.isoformat(), "elapsed": seq, "payload": {}}).encode() + b"\n"


async def test_order_clocks_snapshot_rotation_and_resume(tmp_path):
    async with ShadowCapture(tmp_path, segment_bytes=550, total_bytes=5000) as capture:
        payload = {"bars": [{"close": 10}]}
        assert capture.emit("bars", payload, NOW, elapsed=1.125)
        payload["bars"][0]["close"] = 99
        for i in range(2, 10):
            assert capture.emit("tick", {"index": i}, NOW, elapsed=1 + i)
    assert 0 <= capture.elapsed()
    assert all(p.stat().st_size <= 550 for p in (tmp_path / "shadow" / "events").iterdir())
    assert len(list((tmp_path / "shadow" / "events").glob("*.jsonl"))) > 1
    cursor = None
    records = []
    for _ in range(10):
        original = dict(cursor) if cursor else None
        batch, next_cursor, issues = read_new(tmp_path, cursor, limit=1)
        assert cursor == original and not issues
        records.extend(batch)
        cursor = next_cursor
    assert [p["sequence"] for p in records] == list(range(1, 10))
    assert records[0]["observed_at"] == NOW.isoformat()
    assert records[0]["elapsed"] == 1.125
    assert records[0]["payload"] == {"bars": [{"close": 10}]}
    assert all(p["run_id"] == capture.run_id for p in records)
    status = health(tmp_path)
    assert status["closed"] and status["written_sequence"] == status["last_sequence"] == 9
    assert status["dropped"] == status["failed"] == 0
    assert not capture.emit("tick", {}) and status["queued"] == 0


async def test_overflow_preserves_oldest_and_reports_trailing_loss(tmp_path):
    async with ShadowCapture(tmp_path, capacity=1) as capture:
        assert capture.emit("tick", {"value": 1})
        assert not capture.emit("tick", {"value": 2})
        assert not capture.emit("tick", {"value": 3})
    rows, _, issues = read_new(tmp_path)
    assert [(r["sequence"], r["kind"]) for r in rows] == [(1, "tick"), (3, "gap")]
    assert rows[-1]["payload"] == {"reason": "capture_loss", "first_sequence": 2, "last_sequence": 3}
    assert issues == ["capture_sequence_gap"]
    assert health(tmp_path)["dropped"] == 2


async def test_slow_disk_never_holds_producer_and_shutdown_has_deadline(tmp_path, monkeypatch):
    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    capture = ShadowCapture(tmp_path)
    capture.drain_timeout = 0.02
    original = capture._segments.append

    def append(line):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(3)
        original(line)

    monkeypatch.setattr(capture._segments, "append", append)
    try:
        await capture.__aenter__()
        assert capture.emit("tick", {"n": 1})
        await asyncio.wait_for(started.wait(), timeout=2)
        assert capture.emit("tick", {"n": 2})
        await asyncio.wait_for(capture.__aexit__(None, None, None), timeout=1)
        assert capture.snapshot()["shutdown_timed_out"]
        assert capture.snapshot()["dropped"] == 1
    finally:
        release.set()
        await asyncio.wait_for(capture._worker, timeout=2)
    rows, _, _ = read_new(tmp_path)
    assert [r["kind"] for r in rows] == ["tick", "gap"]
    assert rows[-1]["payload"]["first_sequence"] == 2
    assert health(tmp_path)["closed"] and health(tmp_path)["shutdown_timed_out"]


async def test_transient_failing_writer_recovers_and_redacts_errors(tmp_path, monkeypatch, caplog):
    async with ShadowCapture(tmp_path) as capture:
        original = capture._segments.append
        def fail_first(line):
            monkeypatch.setattr(capture._segments, "append", original)
            raise OSError("private-disk-contents")

        monkeypatch.setattr(capture._segments, "append", fail_first)
        assert capture.emit("tick", {})
        await asyncio.wait_for(capture._queue.join(), timeout=2)
        assert capture.failed == 1
        assert capture.emit("quotes", {"quotes": []})
    rows, _, issues = read_new(tmp_path)
    assert [(r["kind"], r["sequence"]) for r in rows] == [("gap", 1), ("quotes", 2)]
    assert not issues and health(tmp_path)["failed"] == 1
    assert "private-disk-contents" not in caplog.text


async def test_snapshot_limits_and_private_inputs_become_gap(tmp_path):
    capture = ShadowCapture(tmp_path, queue_bytes=1000)
    async with capture:
        for payload in ({"bad": float("nan")}, {"api_key": "sensitive"}, {"n": "https://example.invalid"},
                        {"unsupported": object()}, {"bulk": "a" * 2000}):
            assert not capture.emit("tick", payload)
        assert not capture.emit("other", {})
        assert not capture.emit("control", {}, NOW.replace(tzinfo=None))
        assert not capture.emit("control", {}, elapsed=-1)
        assert capture.emit("tick", {}, NOW)
    rows, _, _ = read_new(tmp_path)
    assert [r["kind"] for r in rows] == ["gap", "tick"]
    assert rows[0]["payload"]["last_sequence"] == 8
    assert health(tmp_path)["dropped"] == 8
    for file in (tmp_path / "shadow" / "events").glob("*.jsonl"):
        assert b"sensitive" not in file.read_bytes() and b"example.invalid" not in file.read_bytes()


async def test_full_storage_preserves_history_across_restarts(tmp_path):
    async with ShadowCapture(tmp_path, segment_bytes=370, total_bytes=600) as capture:
        for _ in range(6):
            assert capture.emit("quotes", {"rows": "a" * 70}, NOW, 1)
        await asyncio.wait_for(capture._queue.join(), timeout=2)
        assert capture.storage_full and capture.failed > 0
        assert not capture.emit("tick", {}, NOW)
    assert health(tmp_path)["storage_full"] and health(tmp_path)["dropped"] == 1
    rows, cursor, issues = read_new(tmp_path)
    assert 0 < len(rows) < 6 and "unwritten_capture_tail" in issues
    files = {p: p.read_bytes() for p in (tmp_path / "shadow" / "events").glob("*.jsonl")}
    assert sum(map(len, files.values())) <= 600
    async with ShadowCapture(tmp_path, segment_bytes=370, total_bytes=600) as second:
        assert second.emit("quotes", {"rows": "b" * 70}, NOW, 1)
    assert health(tmp_path)["run_id"] == second.run_id and second.storage_full
    assert all(p.read_bytes() == contents for p, contents in files.items())
    assert "unwritten_capture_tail" in read_new(tmp_path, cursor)[2]


def test_live_partial_tail_waits_then_resumes_and_sealed_tail_reports_gap(tmp_path):
    file = event_file(tmp_path)
    first, second = record(1), record(2)
    file.write_bytes(first + second[:30])
    rows, cursor, issues = read_new(tmp_path)
    assert len(rows) == 1 and cursor["offset"] == len(first) and not issues
    assert read_new(tmp_path, cursor) == ([], cursor, [])
    with file.open("ab") as stream:
        stream.write(second[30:] + b"unfinished")
    rows, cursor, issues = read_new(tmp_path, cursor)
    assert [r["sequence"] for r in rows] == [2] and not issues
    event_file(tmp_path, ".000001").write_bytes(record(4))
    rows, cursor, issues = read_new(tmp_path, cursor)
    assert [r["sequence"] for r in rows] == [4]
    assert issues == ["incomplete_capture_tail", "capture_sequence_gap"]
    assert not read_new(tmp_path, cursor)[0]


def test_corrupt_records_missing_and_truncated_cursor_files_report_issues(tmp_path):
    file = event_file(tmp_path)
    file.write_bytes(record(1) + b"invalid\n" + record(1) + record(3))
    rows, cursor, issues = read_new(tmp_path)
    assert [r["sequence"] for r in rows] == [1, 3]
    assert issues == ["invalid_capture_record", "reordered_capture_record", "capture_sequence_gap"]
    file.write_bytes(b"")
    assert read_new(tmp_path, cursor)[2] == ["truncated_capture_file"]
    file.unlink()
    assert read_new(tmp_path, cursor)[2] == ["missing_capture_file"]
    assert read_new(tmp_path, {**cursor, "file": "../anything"})[2] == ["invalid_capture_cursor"]
    with pytest.raises(ValueError):
        read_new(tmp_path, limit=501)


async def test_restart_does_not_mix_packets_from_two_runs_in_one_read(tmp_path):
    async with ShadowCapture(tmp_path) as first:
        assert first.emit("tick", {})
    async with ShadowCapture(tmp_path) as second:
        assert second.emit("tick", {})
    rows, cursor, issues = read_new(tmp_path)
    assert [r["run_id"] for r in rows] == [first.run_id] and not issues
    rows, cursor, issues = read_new(tmp_path, cursor)
    assert [r["run_id"] for r in rows] == [second.run_id] and issues == ["capture_run_changed"]
    assert read_new(tmp_path, cursor) == ([], cursor, [])


def demand(path, symbols, at=NOW):
    folder = path / "shadow"
    folder.mkdir(exist_ok=True)
    (folder / "demand.json").write_text(json.dumps({"updated_at": at.isoformat(), "contracts": symbols}))


def test_demand_priority_bounded_symbols_age_and_no_url(tmp_path):
    assert read_demand(tmp_path, NOW) == []
    held = "IWM261123P00110000"
    other = [f"SPY261123C{n:08}" for n in range(1, 301)]
    demand(tmp_path, [held, None, {}, held, "../outside", "https://example.invalid",
                      "AMD261123C00001000", "SPY261143C00010000", "SPY261123C00000000", *other])
    assert read_demand(tmp_path, NOW + timedelta(seconds=5)) == [held, *other[:255]]
    assert read_demand(tmp_path, NOW, max_symbols=2) == [held, other[0]]
    assert not read_demand(tmp_path, NOW + timedelta(seconds=5.01))
    assert not read_demand(tmp_path, NOW - timedelta(milliseconds=1))
    demand(tmp_path, [held], NOW.replace(tzinfo=None))
    assert not read_demand(tmp_path, NOW)
    demand(tmp_path, [held] * 3000)
    assert not read_demand(tmp_path, NOW)
