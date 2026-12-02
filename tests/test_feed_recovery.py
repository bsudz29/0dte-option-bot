import asyncio
import hashlib
import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from zero_dte.broker import ReplayBroker
from zero_dte.engine import Engine, run_engine
from zero_dte.feed_recovery import (
    RECOVERY_POLICY,
    MarketDataError,
    exit_data_read,
    read_exit_quotes,
)
from zero_dte.market import RobinhoodData, auxiliary_data_read
from zero_dte.models import Order, Position, Settings
from zero_dte.rules import ET
from zero_dte.shadow_capture import read_new
from zero_dte.shadow_live import LiveShadowTap
from zero_dte.shadow_models import implementation_hash
from zero_dte.shadow_runtime import CaptureReplay, atomic_json
from zero_dte.storage import Store

from .test_poll_ranking import amendment_for
from .test_shadow_runtime import protocol as protocol_fixture


def holding(tmp_path, at, contract):
    broker, store = ReplayBroker(), Store(tmp_path)
    engine = Engine(store, broker)
    engine.state.position = Position(
        contract=contract,
        entry_price=0.5,
        entry_time=at,
        entry_fee=0.03,
        settings=Settings(),
        config_version=1,
    )
    broker.held[contract.symbol] = 1
    return engine, broker


@pytest.mark.parametrize("failure", ["timeout", "exception", "missing", "stale", "invalid"])
async def test_bad_primary_books_use_valid_fallback_only_for_management(
    tmp_path, at, contract, quote, monkeypatch, failure
):
    import zero_dte.feed_recovery as recovery

    monkeypatch.setattr(recovery, "now_utc", lambda: at)
    engine, broker = holding(tmp_path, at, contract)

    async def primary(_):
        if failure == "timeout":
            await asyncio.Event().wait()
        if failure == "exception":
            raise RuntimeError("private-secret URL must never reach logs")
        if failure == "missing":
            return {}
        q = (
            quote.model_copy(update={"timestamp": at - timedelta(seconds=11)})
            if failure == "stale"
            else quote.model_copy(update={"bid_size": 0})
        )
        return {contract.symbol: q}

    fallback = SimpleNamespace(
        quotes=AsyncMock(
            return_value={contract.symbol: quote.model_copy(update={"quality": "real"})}
        )
    )
    shadow = SimpleNamespace(emit=Mock(), quotes=Mock())
    books = await asyncio.wait_for(
        read_exit_quotes(engine, primary, fallback, shadow, primary_timeout=0.02), 0.5
    )
    assert books[contract.symbol].quality == "real"
    assert engine.state.position is not None and not broker.orders
    assert shadow.emit.call_args.args[1]["reason"] == "primary exit quote feed unavailable"
    logs = engine.store.recent("events")
    assert "private-secret" not in json.dumps(logs)
    assert any(e["kind"] == "exit_quote_fallback" for e in logs)


async def test_both_feeds_unusable_still_poll_a_working_exit(
    tmp_path, at, contract, quote, monkeypatch
):
    import zero_dte.feed_recovery as recovery

    monkeypatch.setattr(recovery, "now_utc", lambda: at)
    engine, broker = holding(tmp_path, at, contract)
    order = Order(
        client_id="already-working-exit",
        symbol=contract.symbol,
        side="sell",
        limit_price=0.49,
        status="new",
        created_at=at,
        updated_at=at,
        reason="Initial stop",
    )
    engine.state.order = order
    broker.orders[order.client_id] = order
    broker.fill(order.client_id, 0.49, at)

    async def primary(_):
        raise TimeoutError

    fallback = SimpleNamespace(
        quotes=AsyncMock(
            return_value={
                contract.symbol: quote.model_copy(update={"timestamp": at - timedelta(seconds=20)})
            }
        )
    )
    shadow = SimpleNamespace(emit=Mock(), quotes=Mock())
    books = await read_exit_quotes(engine, primary, fallback, shadow)
    assert books == {} and "awaiting fresh" in engine.state.error
    await engine.manage(books, at)
    assert engine.state.position is None and engine.state.order is None
    assert len(broker.orders) == 1
    assert any(e["payload"].get("stage") == "fallback" for e in engine.store.recent("events"))
    assert shadow.emit.called


async def test_primary_recovery_clears_only_quote_health_error(
    tmp_path, at, contract, quote, monkeypatch
):
    import zero_dte.feed_recovery as recovery

    monkeypatch.setattr(recovery, "now_utc", lambda: at)
    engine, _ = holding(tmp_path, at, contract)
    engine.state.error = (
        "Primary exit quotes unavailable; Alpaca quotes used only for closing management"
    )
    fallback = SimpleNamespace(quotes=AsyncMock())
    result = await read_exit_quotes(
        engine, AsyncMock(return_value={contract.symbol: quote}), fallback, Mock()
    )
    assert result[contract.symbol] == quote and engine.state.error is None
    fallback.quotes.assert_not_awaited()
    engine.state.error = "Broker reconciliation required"
    await read_exit_quotes(
        engine, AsyncMock(return_value={contract.symbol: quote}), fallback, Mock()
    )
    assert engine.state.error == "Broker reconciliation required"


async def test_background_failure_cannot_tear_down_an_active_exit_read(tmp_path):
    provider = RobinhoodData(tmp_path)
    started, release = asyncio.Event(), asyncio.Event()

    async def tool(name, *_, **__):
        if name == "get_option_quotes":
            started.set()
            await release.wait()
            return SimpleNamespace(isError=False, structuredContent={"data": {"results": []}})
        raise TimeoutError

    session = SimpleNamespace(call_tool=tool)
    provider.session = session
    provider.start = AsyncMock()
    provider._disconnect_locked = AsyncMock()

    async def held():
        with exit_data_read():
            return await provider.call("get_option_quotes", {})

    task = asyncio.create_task(held())
    await started.wait()
    with pytest.raises(MarketDataError):
        await provider.call("get_equity_historicals", {})
    provider._disconnect_locked.assert_not_awaited()
    assert provider.session is session and provider._pending_reconnect is session
    release.set()
    await task
    assert provider._exit_reads == 0 and provider._pending_reconnect is None


async def test_cancelled_exit_read_is_recoverable_without_an_auxiliary_login(tmp_path):
    provider = RobinhoodData(tmp_path)
    started = asyncio.Event()

    async def tool(*_, **__):
        started.set()
        await asyncio.Event().wait()

    provider.session = SimpleNamespace(call_tool=tool)
    provider.start = AsyncMock()

    async def held():
        with exit_data_read():
            await provider.call("get_option_quotes", {})

    task = asyncio.create_task(held())
    await started.wait()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert provider._exit_reads == 0 and provider._pending_reconnect is provider.session
    with auxiliary_data_read(), pytest.raises(MarketDataError, match="mapping"):
        await provider.quotes(["SPY261119C00715000"])
    assert provider.start.await_count == 1


async def test_transient_tool_error_retries_once_and_preserves_transport(tmp_path):
    provider = RobinhoodData(tmp_path)
    provider.start = AsyncMock()
    provider.session = SimpleNamespace(
        call_tool=AsyncMock(
            side_effect=[
                SimpleNamespace(isError=True, structuredContent={"private": "secret"}),
                SimpleNamespace(isError=False, structuredContent={"data": {"results": []}}),
            ]
        )
    )
    assert await provider.call("get_equity_quotes", {}) == {"results": []}
    assert provider.session.call_tool.await_count == 2
    provider.session.call_tool.reset_mock(side_effect=True)
    provider.session.call_tool.return_value = SimpleNamespace(
        isError=True, structuredContent={"private": "secret"}
    )
    with pytest.raises(MarketDataError) as caught:
        await provider.call("get_equity_quotes", {})
    assert caught.value.category == "tool_error" and "secret" not in str(caught.value)
    assert provider.session.call_tool.await_count == 2


@pytest.fixture
def protocol():
    return protocol_fixture.__wrapped__()


async def test_auxiliary_sampling_uses_one_rpc_and_rotates_without_dropping_held_quotes(
    tmp_path, protocol, monkeypatch
):
    import zero_dte.shadow_live as live

    at = datetime.fromisoformat(protocol.session_dates[0]).replace(hour=9, minute=35, tzinfo=ET)
    monkeypatch.setattr(live, "now_utc", lambda: at)
    atomic_json(tmp_path / "shadow/protocol.json", protocol.model_dump(mode="json"))
    tap = LiveShadowTap(tmp_path, True)
    tap.capture = SimpleNamespace(emit=Mock(return_value=True))
    symbols = [f"SPY261119C{700000 + i * 1000:08d}" for i in range(100)]
    monkeypatch.setattr(live, "read_demand", lambda *_: symbols)
    calls = []

    async def quotes(selected):
        for offset in range(0, len(selected), 20):
            calls.append(selected[offset : offset + 20])
            await asyncio.sleep(0.21)
        return {}

    provider = SimpleNamespace(quotes=quotes)
    for _ in range(3):
        tap.schedule(provider)
        await tap.aux_task
    assert len(calls) == 3
    assert all(c[:2] == symbols[:2] for c in calls)
    assert len({s for c in calls for s in c[2:]}) == 54
    assert all(c.args[0] != "gap" for c in tap.capture.emit.call_args_list)


async def test_control_then_tick_uses_actual_observation_clock(tmp_path, protocol, monkeypatch):
    import zero_dte.engine as module
    import zero_dte.shadow_live as live

    clock = datetime.fromisoformat(protocol.session_dates[0]).replace(hour=9, minute=35, tzinfo=ET)

    def now():
        nonlocal clock
        clock += timedelta(milliseconds=1)
        return clock

    monkeypatch.setattr(module, "now_utc", now)
    monkeypatch.setattr(live, "now_utc", now)
    store = Store(tmp_path)
    atomic_json(tmp_path / "shadow/protocol.json", protocol.model_dump(mode="json"))
    original = Engine.persist

    def persist(engine, **kwargs):
        nonlocal clock
        original(engine, **kwargs)
        clock += timedelta(milliseconds=50)

    monkeypatch.setattr(Engine, "persist", persist)
    stop = asyncio.Event()

    class Data:
        name, quality = "clock fixture", "real"

        async def bars(self, *_):
            stop.set()
            return []

        async def quotes(self, *_):
            return {}

    await asyncio.wait_for(run_engine(store, ReplayBroker(), Data(), stop, shadow_enabled=True), 4)
    records, _, issues = read_new(tmp_path)
    times = [datetime.fromisoformat(row["observed_at"]) for row in records]
    assert times == sorted(times) and any(row["kind"] == "tick" for row in records)
    assert not issues


async def test_off_hours_recovery_amendment_preserves_old_timing_and_incomplete_day(protocol):
    p = protocol.model_copy(update={"implementation_hash": "0" * 64})
    day = datetime.fromisoformat(p.session_dates[0]).replace(tzinfo=ET, hour=9, minute=35)
    prior = amendment_for(p, day + timedelta(minutes=1))
    prior["repaired_implementation_hash"] = "1" * 64
    effective = day.replace(hour=17, minute=0)
    amendment = {
        "schema_version": 1,
        "kind": "feed_capture_recovery",
        "protocol_id": p.id,
        "original_implementation_hash": p.implementation_hash,
        "repaired_implementation_hash": implementation_hash(),
        "previous_implementation_hash": "1" * 64,
        "user_approved": True,
        "parameters_changed": False,
        "risk_settings_changed": False,
        "schedule_changed": False,
        "recovery_policy": dict(RECOVERY_POLICY),
        "approved_at": effective.isoformat(),
        "effective_at": effective.isoformat(),
        "prior_amendment": prior,
        "baseline_sha256": hashlib.sha256(
            json.dumps(
                p.baseline.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
            ).encode()
        ).hexdigest(),
    }
    replay = CaptureReplay(p, amendment=amendment)
    await replay.packet("tick", {}, day, 0)
    assert replay.runner.protocol.ranking_window_seconds == 0.75
    await replay.packet("tick", {}, day + timedelta(minutes=1), 60)
    assert replay.runner.protocol.ranking_window_seconds == 10
    await replay.packet("tick", {}, effective, 27000)
    assert replay.status()["sessions"][0]["status"] == "incomplete"
    assert replay.status()["implementation_amendment"] == amendment
    for key, value in [
        ("user_approved", False),
        ("risk_settings_changed", True),
        ("schedule_changed", True),
        ("previous_implementation_hash", "2" * 64),
        ("baseline_sha256", "2" * 64),
        ("recovery_policy", {}),
        ("previous_implementation_hash", None),
    ]:
        with pytest.raises(ValueError):
            CaptureReplay(p, amendment={**amendment, key: value})
    with pytest.raises(ValueError, match="off-hours"):
        CaptureReplay(
            p,
            amendment={
                **amendment,
                "effective_at": day.replace(hour=12).isoformat(),
                "approved_at": day.replace(hour=11).isoformat(),
            },
        )


async def test_engine_closes_with_fallback_while_primary_quote_request_hangs(
    tmp_path, at, contract, quote, monkeypatch
):
    import zero_dte.engine as module
    import zero_dte.feed_recovery as recovery

    monkeypatch.setattr(module, "now_utc", lambda: at)
    monkeypatch.setattr(recovery, "now_utc", lambda: at)
    engine, broker = holding(tmp_path, at, contract)
    engine.state.position.entry_time = at - timedelta(minutes=20)
    engine.persist()
    stop = asyncio.Event()

    class Data:
        name, quality = "hung quote fixture", "real"

        async def quotes(self, *_):
            await asyncio.Event().wait()

        async def bars(self, *_):
            return []

    original = broker.submit

    async def submit(order):
        await original(order)
        broker.fill(order.client_id, order.limit_price, at)
        stop.set()
        return await broker.lookup(order.client_id)

    broker.submit = submit
    fallback = SimpleNamespace(
        quotes=AsyncMock(
            return_value={contract.symbol: quote.model_copy(update={"quality": "real"})}
        )
    )
    result = await asyncio.wait_for(
        run_engine(
            engine.store,
            broker,
            Data(),
            stop,
            fallback=fallback,
            exit_quote_timeout_seconds=0.02,
            fallback_quote_timeout_seconds=0.02,
        ),
        3,
    )
    assert result.state.position is None and result.state.order is None
    assert len(broker.orders) == 1 and next(iter(broker.orders.values())).side == "sell"
    assert any(e["kind"] == "exit_quote_fallback" for e in engine.store.recent("events"))


async def test_malformed_upstream_payload_is_sanitized(tmp_path):
    provider = RobinhoodData(tmp_path)
    provider.start = AsyncMock()
    provider.session = SimpleNamespace(
        call_tool=AsyncMock(
            return_value=SimpleNamespace(
                isError=False, structuredContent={"data": "https://private.invalid/secret"}
            )
        )
    )
    with pytest.raises(MarketDataError) as caught:
        await provider.call("get_equity_quotes", {})
    assert caught.value.category == "response_shape" and "secret" not in str(caught.value)
