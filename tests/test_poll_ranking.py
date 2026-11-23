import asyncio
from datetime import datetime, timedelta
from unittest.mock import Mock

import pytest

from zero_dte.broker import ReplayBroker
from zero_dte.engine import Engine, EntrySetup, MinuteCoordinator, run_engine
from zero_dte.models import Bias, Settings
from zero_dte.shadow_models import implementation_hash
from zero_dte.shadow_runtime import CaptureReplay
from zero_dte.storage import Store
from zero_dte.timing import bar_poll_bucket

from .conftest import candle
from .test_shadow_runtime import protocol as protocol_fixture


def setup(symbol, at):
    return EntrySetup(candle(at, symbol=symbol), symbol + "-signal", 4, "long", 1)


def test_ranking_accepts_recorded_several_second_arrival_spread(at):
    rank = MinuteCoordinator()
    a, b, c = [setup(t, at) for t in ["SPY", "QQQ", "IWM"]]
    assert rank.offer(a.bar, a, 1, 100)
    assert rank.ready(100.75, ["SPY", "QQQ", "IWM"], 1) == []
    assert rank.offer(b.bar, b, 1, 104.248)
    assert rank.offer(c.bar, c, 1, 107.674)
    assert rank.ready(107.674, ["SPY", "QQQ", "IWM"], 1) == [[a, b, c]]
    assert not rank.batches


def test_missing_feed_has_bounded_deadline_and_no_reopened_minute(at):
    rank = MinuteCoordinator()
    a, b, c = [setup(t, at) for t in ["SPY", "QQQ", "IWM"]]
    rank.offer(a.bar, a, 1, 100)
    rank.offer(b.bar, b, 1, 104)
    assert rank.ready(109.99, ["SPY", "QQQ", "IWM"], 1) == []
    assert rank.ready(110, ["SPY", "QQQ", "IWM"], 1) == [[a, b]]
    assert not rank.offer(c.bar, c, 1, 111)
    assert rank.late_setups == [c]
    assert rank.ready(120, ["SPY", "QQQ", "IWM"], 1) == []


def test_signal_freshness_bounds_wait_and_out_of_order_arrivals(at):
    rank = MinuteCoordinator()
    a, b = [setup(t, at) for t in ["SPY", "QQQ"]]
    rank.offer(b.bar, b, 1, 108, expires_at=115)
    rank.offer(a.bar, a, 1, 100, expires_at=106)
    assert rank.batches[a.bar.timestamp].deadline == 106
    assert rank.ready(106, ["SPY", "QQQ"], 1) == [[a]]
    assert rank.late_setups == [b]


async def test_late_qualifier_retries_fresh_bar_without_consuming_attempt(
    tmp_path, at, contract, quote
):
    store, broker = Store(tmp_path), ReplayBroker()
    engine = Engine(store, broker)
    s = engine.state
    s.settings = Settings(
        require_alignment=False, entry_preset="confirmed_transition", cooldown_minutes=0
    )
    s.paused, s.connected, s.reconciled, s.feed_quality = False, True, True, "real"
    engine.indicator.update = Mock(return_value=Bias(direction="long", conviction=4, ready=True))
    first = await engine.on_bar(candle(at - timedelta(minutes=1)), at, [], {}, defer_entry=True)
    rank = MinuteCoordinator()
    rank.closed = first.bar.timestamp
    assert not rank.offer(first.bar, first, s.settings_revision, 100)
    for rejected in rank.late_setups:
        engine.defer_late_setup(rejected, at)
    assert s.entry_signal.retry_pending and s.entry_signal.attempts == 0
    signal_id = s.entry_signal.id
    engine.persist()
    restored = Engine(store, broker)
    t = at + timedelta(minutes=1)
    restored.state.paused, restored.state.connected, restored.state.reconciled = False, True, True
    restored.indicator.update = Mock(return_value=Bias(direction="long", conviction=4, ready=True))
    next_setup = await restored.on_bar(
        candle(t - timedelta(minutes=1)), t, [], {}, defer_entry=True
    )
    assert next_setup is not None and next_setup.signal_id == signal_id
    q = quote.model_copy(update={"timestamp": t})
    await restored.enter_setups([next_setup], t, {"SPY": [contract]}, {contract.symbol: q})
    assert len(broker.orders) == 1 and restored.state.entry_signal.attempts == 1


def test_nonqualifying_late_bar_has_no_setup_to_override_alignment_reason(at):
    rank = MinuteCoordinator()
    rank.closed = candle(at).timestamp
    assert not rank.offer(candle(at), None, 1, 100)
    assert rank.late_setups == []


async def test_polling_returns_slow_symbol_to_common_buckets(tmp_path, at, monkeypatch):
    import zero_dte.engine as module

    clock = at.replace(second=1, microsecond=0)
    initial = clock
    store, broker, stop = Store(tmp_path), ReplayBroker(), asyncio.Event()
    state, _ = store.load()
    state.settings = Settings(enabled_symbols=["SPY", "QQQ", "IWM"])
    store.save(state, {})
    reads = {t: [] for t in state.settings.enabled_symbols}
    release = asyncio.Event()

    class Data:
        name, quality = "poll fixture", "real"

        async def bars(self, since, requested, *, symbol="SPY"):
            reads[symbol].append(requested)
            if symbol == "QQQ" and len(reads[symbol]) == 1:
                await release.wait()
            if all(len(v) >= 3 for v in reads.values()):
                stop.set()
            return []

        async def quotes(self, *_):
            return {}

    original_sleep = asyncio.sleep

    async def advance(_):
        nonlocal clock
        clock += timedelta(seconds=1)
        if (clock - initial).total_seconds() >= 12:
            release.set()
        await original_sleep(0.005)

    monkeypatch.setattr(module, "now_utc", lambda: clock)
    monkeypatch.setattr(module.asyncio, "sleep", advance)
    await asyncio.wait_for(run_engine(store, broker, Data(), stop), 4)
    assert len({bar_poll_bucket(v[2].timestamp()) for v in reads.values()}) == 1
    assert len({v[2] for v in reads.values()}) == 1
    assert not broker.orders


@pytest.fixture
def protocol():
    return protocol_fixture.__wrapped__()


def amendment_for(p, effective):
    return {
        "schema_version": 1,
        "kind": "minute_ranking_timing",
        "protocol_id": p.id,
        "original_implementation_hash": p.implementation_hash,
        "repaired_implementation_hash": implementation_hash(),
        "user_approved": True,
        "approved_at": p.created_at.isoformat(),
        "effective_at": effective.isoformat(),
        "parameters_changed": True,
        "risk_settings_changed": False,
        "schedule_changed": False,
        "ranking_window_seconds_before": 0.75,
        "ranking_window_seconds_after": 10,
        "bar_poll_interval_seconds": 10,
        "max_setup_age_seconds": 30,
        "prior_amendment": {
            "kind": "shadow_indicator_restore",
            "protocol_id": p.id,
            "original_implementation_hash": p.implementation_hash,
            "user_approved": True,
        },
    }


async def test_replay_uses_original_timing_until_cutover_and_withholds_affected_day(protocol):
    p = protocol.model_copy(update={"implementation_hash": "0" * 64})
    start = datetime.fromisoformat(p.session_dates[0]).replace(
        tzinfo=p.created_at.tzinfo, hour=9, minute=35
    )
    effective = start + timedelta(minutes=1)
    a = amendment_for(p, effective)
    replay = CaptureReplay(p, amendment=a)
    await replay.packet(
        "control",
        {
            "settings": p.baseline.model_dump(mode="json"),
            "flat": True,
            "paused": False,
            "connected": True,
            "reconciled": True,
            "quality": "real",
        },
        start,
        0,
    )
    assert replay.runner.protocol.ranking_window_seconds == 0.75
    await replay.packet("tick", {}, effective, 60)
    assert replay.runner.protocol.ranking_window_seconds == 10
    assert replay.runner.active.reasons == {
        "Entry timing amended during this session; original comparison withheld"
    }
    assert p.ranking_window_seconds == 0.75
    for key, value in [
        ("risk_settings_changed", True),
        ("ranking_window_seconds_after", 20),
        ("schedule_changed", True),
    ]:
        with pytest.raises(ValueError, match="matching approved amendment"):
            CaptureReplay(p, amendment={**a, key: value})
