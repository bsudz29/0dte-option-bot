import hashlib
import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from zero_dte.engine import Engine
from zero_dte.feed_recovery import EXIT_QUOTE_POLICY, RECOVERY_POLICY, read_exit_quotes
from zero_dte.rules import ET
from zero_dte.shadow_models import implementation_hash
from zero_dte.shadow_runtime import CaptureReplay

from .test_feed_recovery import holding
from .test_poll_ranking import amendment_for
from .test_shadow import Feed
from .test_shadow import study as study_fixture
from .test_shadow_runtime import protocol as protocol_fixture


@pytest.fixture
def study():
    return study_fixture.__wrapped__()


@pytest.fixture
def protocol():
    return protocol_fixture.__wrapped__()


@pytest.mark.parametrize("entry,bid,bad_bid", [(0.57, 0.49, 0.47), (0.47, 0.41, 0.39)])
async def test_incident_quotes_wait_for_source_time_and_do_not_switch_to_false_stop(
    tmp_path, at, contract, quote, monkeypatch, entry, bid, bad_bid
):
    import zero_dte.feed_recovery as module

    clock = at
    monkeypatch.setattr(module, "now_utc", lambda: clock)
    engine, broker = holding(tmp_path, at, contract)
    engine.state.position.entry_price = entry
    primary_quote = quote.model_copy(
        update={
            "bid": bid,
            "ask": bid + 0.01,
            "timestamp": at + timedelta(seconds=0.6),
            "source": "Robinhood MCP",
        }
    )

    async def wait(seconds):
        nonlocal clock
        assert not broker.orders and clock < primary_quote.timestamp
        assert seconds == 0.6
        clock += timedelta(seconds=seconds)

    monkeypatch.setattr(module, "quote_clock_sleep", wait)
    fallback = SimpleNamespace(
        quotes=AsyncMock(
            return_value={
                contract.symbol: quote.model_copy(update={"bid": bad_bid, "quality": "indicative"})
            }
        )
    )
    shadow = Mock()
    books = await read_exit_quotes(
        engine, AsyncMock(return_value={contract.symbol: primary_quote}), fallback, shadow
    )
    assert books[contract.symbol] == primary_quote
    assert primary_quote.timestamp == at + timedelta(seconds=0.6)
    assert primary_quote.fresh(clock, 10)
    fallback.quotes.assert_not_awaited()
    await engine.manage(books, clock)
    assert not broker.orders and engine.state.position.last_bid == bid
    assert any(e["kind"] == "exit_quote_clock_wait" for e in engine.store.recent("events"))
    assert not any(e["kind"] == "exit_quote_failure" for e in engine.store.recent("events"))


@pytest.mark.parametrize("bad_quality", ["indicative", "synthetic"])
async def test_non_real_fallback_cannot_mark_arm_trail_or_submit_exit(
    tmp_path, at, contract, quote, monkeypatch, bad_quality
):
    import zero_dte.feed_recovery as module

    monkeypatch.setattr(module, "now_utc", lambda: at)
    engine, broker = holding(tmp_path, at, contract)
    engine.state.position.last_bid = 0.5
    engine.state.position.high_bid = 0.5
    bad = quote.model_copy(update={"bid": 0.3, "ask": 0.31, "quality": bad_quality})
    fallback = SimpleNamespace(quotes=AsyncMock(return_value={contract.symbol: bad}))
    books = await read_exit_quotes(engine, AsyncMock(return_value={}), fallback, Mock())
    assert books == {}
    await engine.manage(books, at)
    assert engine.state.position.last_bid == 0.5 and engine.state.position.high_bid == 0.5
    assert not engine.state.position.trailing_active and not broker.orders
    await engine.manage({contract.symbol: bad}, at)  # independent management guard
    assert engine.state.position.last_bid == 0.5 and not broker.orders
    assert any(
        e["payload"].get("category") == "quote_quality" for e in engine.store.recent("events")
    )


async def test_large_future_quote_is_not_waited_or_retimestamped(
    tmp_path, at, contract, quote, monkeypatch
):
    import zero_dte.feed_recovery as module

    monkeypatch.setattr(module, "now_utc", lambda: at)
    wait = AsyncMock()
    monkeypatch.setattr(module, "quote_clock_sleep", wait)
    engine, _ = holding(tmp_path, at, contract)
    future = quote.model_copy(update={"timestamp": at + timedelta(seconds=1.01)})
    books = await read_exit_quotes(
        engine, AsyncMock(return_value={contract.symbol: future}), None, Mock()
    )
    assert books == {} and future.timestamp > at
    wait.assert_not_awaited()
    assert any(
        e["payload"].get("category") == "future_quote" for e in engine.store.recent("events")
    )


async def test_execution_quote_provenance_survives_lookup_restart_and_fill(
    tmp_path, at, contract, quote
):
    engine, broker = holding(tmp_path, at, contract)
    engine.state.position = None
    broker.held.clear()
    entry = quote.model_copy(update={"source": "Robinhood MCP"})
    await engine.place(contract, "buy", 0.5, at, "test entry", execution_quote=entry)
    identifier = engine.state.order.client_id
    broker.fill(identifier, 0.5, at)
    broker.orders[identifier].execution_quote = None  # real broker does not echo local metadata
    await engine.poll_order(at)
    assert engine.state.position.entry_quote == entry
    engine = Engine(engine.store, broker)
    assert engine.state.position.entry_quote == entry
    exit_quote = quote.model_copy(update={"source": "Alpaca OPRA"})
    await engine.place(contract, "sell", 0.49, at, "test exit", execution_quote=exit_quote)
    identifier = engine.state.order.client_id
    broker.fill(identifier, 0.49, at)
    broker.orders[identifier].execution_quote = None
    await engine.reconcile()
    trade = engine.store.recent("trades")[0]["payload"]
    assert trade["entry_quote"]["source"] == "Robinhood MCP"
    assert trade["exit_quote"]["source"] == "Alpaca OPRA"
    assert trade["exit_quote"]["timestamp"] == exit_quote.model_dump(mode="json")["timestamp"]


def quote_amendment(p):
    first = datetime.fromisoformat(p.session_dates[0]).replace(tzinfo=ET, hour=9, minute=35)
    timing = amendment_for(p, first + timedelta(minutes=1))
    timing["repaired_implementation_hash"] = "1" * 64
    baseline_hash = hashlib.sha256(
        json.dumps(
            p.baseline.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
        ).encode()
    ).hexdigest()
    recovery = {
        "schema_version": 1,
        "kind": "feed_capture_recovery",
        "protocol_id": p.id,
        "original_implementation_hash": p.implementation_hash,
        "repaired_implementation_hash": "2" * 64,
        "previous_implementation_hash": "1" * 64,
        "user_approved": True,
        "parameters_changed": False,
        "risk_settings_changed": False,
        "schedule_changed": False,
        "recovery_policy": dict(RECOVERY_POLICY),
        "approved_at": first.replace(hour=17).isoformat(),
        "effective_at": first.replace(hour=17).isoformat(),
        "prior_amendment": timing,
        "baseline_sha256": baseline_hash,
    }
    effective = datetime.fromisoformat(p.session_dates[1]).replace(tzinfo=ET, hour=12)
    return {
        "schema_version": 1,
        "kind": "exit_quote_quality",
        "protocol_id": p.id,
        "original_implementation_hash": p.implementation_hash,
        "repaired_implementation_hash": implementation_hash(),
        "previous_implementation_hash": "2" * 64,
        "user_approved": True,
        "parameters_changed": False,
        "risk_settings_changed": False,
        "schedule_changed": False,
        "flat_confirmed": True,
        "entries_paused": True,
        "broker_flat_verified": True,
        "exit_quote_policy": dict(EXIT_QUOTE_POLICY),
        "baseline_sha256": baseline_hash,
        "approved_at": effective.isoformat(),
        "effective_at": effective.isoformat(),
        "prior_amendment": recovery,
    }


async def test_quote_amendment_preserves_old_timing_and_excludes_only_cutover_day(protocol):
    p = protocol.model_copy(update={"implementation_hash": "0" * 64})
    amendment = quote_amendment(p)
    replay = CaptureReplay(p, amendment=amendment)
    first = datetime.fromisoformat(p.session_dates[0]).replace(tzinfo=ET, hour=9, minute=35)
    await replay.packet("tick", {}, first, 0)
    assert replay.runner.protocol.ranking_window_seconds == 0.75
    await replay.packet("tick", {}, first + timedelta(minutes=1), 60)
    assert replay.runner.protocol.ranking_window_seconds == 10
    assert not replay.runner.exit_quote_policy_active
    await replay.packet("tick", {}, datetime.fromisoformat(amendment["effective_at"]), 86400)
    assert replay.runner.exit_quote_policy_active
    assert (
        "Exit quote policy amended during this session; comparison withheld"
        in replay.status()["current_session"]["reasons"]
    )
    assert replay.status()["implementation_amendment"] == amendment
    for key, value in [
        ("flat_confirmed", False),
        ("entries_paused", False),
        ("broker_flat_verified", False),
        ("user_approved", False),
        ("risk_settings_changed", True),
        ("exit_quote_policy", {}),
        ("baseline_sha256", "3" * 64),
        ("previous_implementation_hash", "3" * 64),
    ]:
        with pytest.raises(ValueError):
            CaptureReplay(p, amendment={**amendment, key: value})


async def test_shadow_defers_small_future_book_without_using_it_early(study):
    feed = Feed(study)
    await feed.open()
    feed.runner.amend_exit_quotes(feed.start)
    await feed.bar()
    await feed.quote(0.1, 0.49, 0.5, age=-0.5)
    assert not feed.runner.quotes
    assert all(not arm.engine.state.order for arm in feed.runner.arms.values())
    await feed.emit(0.59, "tick", {})
    assert not feed.runner.quotes
    await feed.emit(0.6, "tick", {})
    assert feed.runner.quotes[feed.symbol].timestamp == feed.start + timedelta(seconds=0.6)
    assert all(arm.engine.state.order for arm in feed.runner.arms.values())
    assert all(not arm.engine.state.position for arm in feed.runner.arms.values())


async def test_daily_candle_logging_survives_session_close(study):
    feed = Feed(study)
    await feed.complete_trades()
    before = feed.runner.snapshot()["current_session"]
    assert before["coverage"] == {"expected_per_symbol": 1, "timely_candles": {"SPY": 1}}
    await feed.emit(7 * 3600, "tick", {})
    closed = feed.runner.snapshot()["sessions"][0]
    assert closed["coverage"] == before["coverage"]
    assert closed["status"] == "valid"


@pytest.mark.parametrize("elapsed_gap", [False, True])
async def test_new_shadow_quote_cannot_hide_a_prior_stale_interval(study, elapsed_gap):
    feed = Feed(study)
    await feed.open()
    feed.runner.amend_exit_quotes(feed.start)
    await feed.bar()
    await feed.quote(0.1, 0.49, 0.5)
    await feed.quote(0.4, 0.49, 0.5)
    assert all(arm.engine.state.position for arm in feed.runner.arms.values())
    feed.runner.quotes[feed.symbol] = feed.runner.quotes[feed.symbol].model_copy(
        update={"timestamp": feed.start - timedelta(seconds=20)}
    )
    if not elapsed_gap:
        feed.runner.observed_at = feed.start + timedelta(seconds=.5)
    await feed.quote(0.5, 0.49, 0.5)
    assert ("Held contract or working order lacked a fresh executable quote"
            in feed.runner.active.reasons) is elapsed_gap
