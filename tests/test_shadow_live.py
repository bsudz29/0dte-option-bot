import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from zero_dte.market import RobinhoodData, auxiliary_data_read
from zero_dte.models import Contract
from zero_dte.rules import ET
from zero_dte.shadow_live import LiveShadowTap
from zero_dte.shadow_runtime import atomic_json

from . import test_shadow_runtime
from .conftest import candle


@pytest.fixture
def protocol():
    return test_shadow_runtime.protocol.__wrapped__()


def tap_at(tmp_path, protocol):
    atomic_json(tmp_path / "shadow" / "protocol.json", protocol.model_dump(mode="json"))
    tap = LiveShadowTap(tmp_path, True)
    tap.capture = SimpleNamespace(emit=Mock(return_value=True), elapsed=lambda: 42)
    return tap


def test_arrival_clock_dedup_and_contract_daily_refresh(tmp_path, protocol):
    tap = tap_at(tmp_path, protocol)
    at = datetime(2026, 11, 19, 9, 35, tzinfo=ET)
    bar = candle(at-timedelta(minutes=1))
    tap.bars("SPY", [bar], at)
    args = tap.capture.emit.call_args.args
    assert args[0] == "bars" and args[1]["arrival_elapsed"] == 42
    assert args[2] == at and args[3] == 42
    tap.bars("SPY", [bar], at+timedelta(seconds=10))
    assert tap.capture.emit.call_count == 1
    c = Contract(symbol="SPY261119C00715000", strike=715, expiration=at.date(), kind="call", known_at=at)
    tap.contracts("SPY", [c], at)
    tap.contracts("SPY", [c.model_copy(update={"known_at": at+timedelta(seconds=10)})], at+timedelta(seconds=10))
    assert tap.capture.emit.call_count == 2
    tap.contracts("SPY", [], at)
    tap.contracts("SPY", [], at+timedelta(days=1))
    assert tap.capture.emit.call_count == 4


def test_optional_tap_failure_cannot_fail_primary_data_read(tmp_path, protocol):
    tap = tap_at(tmp_path, protocol)
    tap.capture.emit.side_effect = OSError("disk unavailable")
    tap.quotes(["SPY261119C00715000"], {"bad": object()})
    assert tap.emit("tick", {}) is False


async def test_auxiliary_failure_preserves_active_transport_and_no_login(tmp_path):
    provider = RobinhoodData(tmp_path)
    session = SimpleNamespace(call_tool=AsyncMock(side_effect=TimeoutError()))
    provider.session = session
    provider.start = AsyncMock()
    provider._invalidate = AsyncMock()
    with auxiliary_data_read():
        with pytest.raises(RuntimeError):
            await provider.call("get_option_quotes", {})
    provider.start.assert_not_awaited()
    provider._invalidate.assert_not_awaited()
    assert provider.session is session
    with pytest.raises(RuntimeError):
        await provider.call("get_option_quotes", {})
    provider.start.assert_awaited_once()
    provider._invalidate.assert_awaited_once_with(session)
    provider.session = None
    with auxiliary_data_read(), pytest.raises(RuntimeError, match="existing connection"):
        await provider.call("get_option_quotes", {})


async def test_auxiliary_cancellation_and_ranking_deadline_priority(tmp_path, protocol, monkeypatch):
    import zero_dte.shadow_live as live
    at = datetime(2026, 11, 19, 9, 35, tzinfo=ET)
    monkeypatch.setattr(live, "now_utc", lambda: at)
    tap = tap_at(tmp_path, protocol)
    symbols = [f"SPY261119C{700000+i*1000:08d}" for i in range(100)]
    monkeypatch.setattr(live, "read_demand", lambda *args: symbols)
    started, canceled = asyncio.Event(), asyncio.Event()
    calls = []

    async def quotes(selected):
        calls.append(selected)
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            canceled.set()
            raise
    provider = SimpleNamespace(quotes=quotes)
    tap.schedule(provider, deadline_seconds=.1)
    assert tap.aux_task is None
    tap.schedule(provider)
    await asyncio.wait_for(started.wait(), 1)
    assert len(calls[0]) == 64 and calls[0][:2] == symbols[:2]
    task = tap.aux_task
    tap.schedule(provider)
    assert tap.aux_task is task
    tap.preempt()
    await asyncio.wait_for(canceled.wait(), 1)
    await asyncio.gather(task, return_exceptions=True)
