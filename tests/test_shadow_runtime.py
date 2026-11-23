import asyncio
import json
from datetime import datetime, timedelta
from unittest.mock import Mock

import pytest

from zero_dte.indicator import BiasIndicator
from zero_dte.models import Bias, EngineState, Settings
from zero_dte.rules import ET, session_close
from zero_dte.shadow_capture import ShadowCapture
from zero_dte.shadow_models import ShadowProtocol
from zero_dte.shadow_runtime import (
    CaptureReplay,
    atomic_json,
    read_status,
    register,
    replay,
    worker,
)
from zero_dte.storage import Store

from .test_shadow import Feed


@pytest.fixture
def protocol():
    at = datetime(2026, 11, 19, 9, 30, tzinfo=ET)
    days, day = [], at.date()
    while len(days) < 20:
        if session_close(day):
            days.append(day.isoformat())
        day += timedelta(days=1)
    return ShadowProtocol(id="test-study", created_at=at-timedelta(days=1),
        baseline=Settings(trailing_distance_pct=5, entry_end="09:36", cooldown_minutes=0,
                          require_alignment=False, entry_preset="confirmed_transition"),
        starting_equity=249.68, session_dates=days, ranking_window_seconds=.75)


def save_protocol(tmp_path, protocol):
    atomic_json(tmp_path / "shadow" / "protocol.json", protocol.model_dump(mode="json"))


def test_register_frozen_next_full_sessions_and_no_overwrite(tmp_path):
    store = Store(tmp_path)
    state = EngineState(settings=Settings(trailing_distance_pct=5), reconciled=True, realized=49.68)
    store.save(state, {})
    before = store.load()[0]
    protocol = register(tmp_path, at=datetime(2026, 11, 21, 12, tzinfo=ET))
    assert protocol.session_dates[0] == "2026-11-23"
    assert len(protocol.session_dates) == 20
    assert protocol.session_dates[3] == "2026-11-27"  # Thanksgiving is excluded.
    assert protocol.starting_equity == 249.68
    assert store.load()[0] == before
    with pytest.raises(ValueError, match="already registered"):
        register(tmp_path)


def test_public_status_disabled_stale_and_sanitized(tmp_path, protocol):
    assert read_status(tmp_path) == {"enabled": False, "status": "disabled"}
    save_protocol(tmp_path, protocol)
    result = read_status(tmp_path, protocol.created_at)
    assert result["enabled"] and result["stale"] and result["status"] == "waiting"
    atomic_json(tmp_path / "shadow" / "status.json", {"protocol_id": protocol.id,
        "heartbeat": protocol.created_at.isoformat(), "status": "scheduled", "secret": "never public"})
    result = read_status(tmp_path, protocol.created_at)
    assert not result["stale"] and "secret" not in result
    assert read_status(tmp_path, protocol.created_at+timedelta(seconds=11))["stale"]
    atomic_json(tmp_path / "shadow" / "status.json", {"protocol_id": "wrong"})
    assert read_status(tmp_path)["status"] == "error"


async def test_capture_live_tail_full_replay_identical_simulated_results(tmp_path, protocol, monkeypatch):
    save_protocol(tmp_path, protocol)
    monkeypatch.setattr(BiasIndicator, "update", Mock(return_value=Bias(direction="long", conviction=4, ready=True)))
    feed = Feed(protocol)
    await feed.complete_trades()
    await feed.emit(7*3600, "tick", {})
    tail = CaptureReplay(protocol)
    async with ShadowCapture(tmp_path) as capture:
        for packet in feed.packets:
            assert capture.emit(packet.kind, packet.payload, packet.observed_at, packet.elapsed)
    while await tail.poll(tmp_path):
        pass
    rerun = await replay(tmp_path)
    assert tail.status() == rerun
    assert rerun["valid_pairs"] == 1
    assert rerun["variants"]["5"]["net_pnl"] == 6.94
    assert rerun["variants"]["8"]["net_pnl"] == 4.94


async def test_restart_and_corrupt_tail_withhold_comparison(tmp_path, protocol):
    save_protocol(tmp_path, protocol)
    at = datetime.fromisoformat(protocol.session_dates[0]).replace(tzinfo=ET, hour=9, minute=35)
    async with ShadowCapture(tmp_path) as first:
        first.emit("control", {"settings": protocol.baseline.model_dump(mode="json"),
            "flat": True, "paused": False, "connected": True, "reconciled": True, "quality": "real"}, at, 10)
    async with ShadowCapture(tmp_path) as second:
        second.emit("tick", {}, at+timedelta(seconds=1), .01)
    study = CaptureReplay(protocol)
    while await study.poll(tmp_path):
        pass
    row = study.status()["current_session"]
    assert any("producer_restart" in reason for reason in row["reasons"])
    assert row["variants"]["5"]["net_pnl"] is None
    last = sorted((tmp_path / "shadow" / "events").glob("*.jsonl"))[-1]
    with last.open("a") as stream:
        stream.write('{"broken":')
    await study.poll(tmp_path)
    assert any("incomplete_capture_tail" in reason for reason in study.status()["current_session"]["reasons"])


async def test_worker_publishes_readonly_status_without_live_credentials(tmp_path, protocol):
    save_protocol(tmp_path, protocol)
    stop = asyncio.Event()
    task = asyncio.create_task(worker(tmp_path, stop))
    try:
        for _ in range(100):
            if (tmp_path / "shadow" / "status.json").exists():
                break
            await asyncio.sleep(.01)
        result = read_status(tmp_path)
        assert result["enabled"] and result["valid_pairs"] == 0
        demand = json.loads((tmp_path / "shadow" / "demand.json").read_text())
        assert demand["contracts"] == []
        assert not (tmp_path / "bot.sqlite3").exists()
    finally:
        stop.set()
        await task


def test_changed_implementation_requires_exact_approved_amendment(protocol):
    from zero_dte.shadow_models import implementation_hash

    original = protocol.model_copy(update={"implementation_hash": "0"*64})
    with pytest.raises(ValueError, match="matching approved amendment"):
        CaptureReplay(original)
    amendment = {"schema_version": 1, "kind": "shadow_indicator_restore",
        "protocol_id": original.id, "original_implementation_hash": original.implementation_hash,
        "repaired_implementation_hash": implementation_hash(), "user_approved": True,
        "parameters_changed": False, "schedule_changed": False,
        "approved_at": original.created_at.isoformat()}
    runner = CaptureReplay(original, amendment=amendment)
    assert runner.status()["implementation_amendment"] == amendment
    assert runner.protocol.implementation_hash == "0"*64
    for key, value in [("protocol_id", "other"), ("repaired_implementation_hash", "f"*64),
                       ("original_implementation_hash", "f"*64), ("user_approved", False),
                       ("parameters_changed", True), ("schedule_changed", True),
                       ("kind", "arbitrary_override")]:
        with pytest.raises(ValueError, match="matching approved amendment"):
            CaptureReplay(original, amendment={**amendment, key: value})
