from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from zero_dte.api import create_app
from zero_dte.backtest import run_backtest
from zero_dte.broker import ReplayBroker
from zero_dte.engine import Engine
from zero_dte.indicator import BiasIndicator
from zero_dte.models import Bar, Settings
from zero_dte.rules import ET, entry_alignment, qualifying
from zero_dte.storage import Store

from .test_alignment import bars, bias_for
from .test_backtest import write_dataset


def swings(start, count, *, symbol="SPY", drift=.025):
    """Peaks at indices 5, 17, ... and troughs at 8, 20, ..."""
    for i in range(count):
        close = 100 + drift * i
        yield Bar(symbol=symbol, timestamp=start + timedelta(minutes=i), open=close-.1, close=close,
                  high=close + (5 if i % 12 == 5 else .4),
                  low=close - (5 if i % 12 == 8 else .4), volume=100)


@pytest.mark.parametrize("extended", [True, False])
def test_pivots_need_a_whole_new_session_window_and_two_confirmed_pairs(extended):
    start = datetime(2026, 11, 19, 4 if extended else 9, 0 if extended else 30, tzinfo=ET)
    settings = Settings(extended_hours=extended, require_session_pivots=True, lookback=20)
    indicator = BiasIndicator(settings)
    prior = list(swings(start.replace(day=18, hour=14), 60))
    # This last prior-session outside bar will confirm as both extremes five bars into today.
    prior[-1] = prior[-1].model_copy(update={"high": 250, "low": 5})
    for bar in prior:
        bias = indicator.update(bar)
    assert bias.session_pivots_ready

    current = list(swings(start, 30))
    for i, bar in enumerate(current):
        if i >= 20:
            # Elapsed minutes alone do not confirm a pivot. Five observed right bars do.
            bar = bar.model_copy(update={"timestamp": bar.timestamp + timedelta(minutes=37)})
        bias = indicator.update(bar)
        if i == 4:
            assert (bias.last_pivot_high, bias.last_pivot_low) == (250, 5)
            assert bias.session_last_pivot_high is bias.session_last_pivot_low is None
        if i == 10:
            assert bias.session_last_pivot_high == current[5].high
            assert bias.session_last_pivot_low is None
        if i == 22:
            assert bias.session_last_pivot_high == current[17].high
            assert bias.session_last_pivot_low == current[8].low
        assert bias.session_pivots_ready is (i >= 25)
        assert bias.session_structure_direction == ("long" if i >= 25 else "flat")


def test_session_pivots_restore_mid_confirmation_and_legacy_starts_empty():
    settings = Settings(require_session_pivots=True)
    start = datetime(2026, 11, 19, 10, tzinfo=ET)
    sequence = list(swings(start, 65))
    original = BiasIndicator(settings)
    for bar in sequence[:22]:
        original.update(bar)
    saved = original.dump()
    restored = BiasIndicator.restore(settings, saved)
    assert original.current_bias() == restored.current_bias()
    # An old save can already have usable rolling highs/lows. They cannot seed this filter.
    legacy = BiasIndicator.restore(settings, {k: v for k, v in saved.items()
                                   if k not in ("session_highs", "session_lows", "session_pivot_window_size")})
    assert legacy.current_bias().session_last_pivot_high is None
    assert legacy.highs == original.highs
    for i, bar in enumerate(sequence[22:], start=22):
        expected = original.update(bar)
        assert restored.update(bar) == expected
        after = legacy.update(bar)
        if i < 32:
            assert after.session_last_pivot_high is after.session_last_pivot_low is None
        # i=29 and 41 are new highs; i=32 and 44 are new lows. Last confirmation is i=49.
        assert after.session_pivots_ready is (i >= 49)


@pytest.mark.parametrize("direction", ["long", "short"])
@pytest.mark.parametrize("other_checks", [True, False])
def test_enabled_filter_uses_only_unbroken_matching_session_pivots(at, direction, other_checks):
    previous, bar = bars(at, direction)
    settings = Settings(require_session_pivots=True, require_alignment=other_checks,
                        entry_preset="confirmed_transition")
    raw = bias_for(direction)
    warming = entry_alignment(raw, bar, settings)
    assert warming.status == "warming_up" and not warming.checks["session_structure"]
    assert not qualifying(settings, raw, bar, previous)
    opposite = "short" if direction == "long" else "long"
    raw.session_pivots_ready = True
    raw.session_structure_direction = opposite
    raw.session_last_pivot_low, raw.session_last_pivot_high = bar.close - 1, bar.close + 1
    assert not qualifying(settings, raw, bar, previous)
    raw.session_structure_direction = direction
    assert qualifying(settings, raw, bar, previous)
    # Unrelated requirements apply only when their filter is selected.
    raw.ema9 = raw.ema20
    assert qualifying(settings, raw, bar, previous) is (not other_checks)
    if not other_checks:
        assert entry_alignment(raw, bar, settings).checks == {"session_structure": True}
    raw.session_last_pivot_low = raw.session_last_pivot_high = bar.close
    broken = entry_alignment(raw, bar, settings)
    assert broken.status == "conflict" and not broken.checks["session_structure"]
    assert not qualifying(settings, raw, bar, previous)


async def test_session_pivots_are_independent_for_each_saved_market(tmp_path):
    engine = Engine(Store(tmp_path), ReplayBroker())
    engine.state.settings = Settings(enabled_symbols=["SPY", "QQQ", "IWM"], require_session_pivots=True)
    start = datetime(2026, 11, 19, 10, tzinfo=ET)
    for symbol, drift, count in [("SPY", .025, 40), ("QQQ", -.025, 40), ("IWM", .025, 11)]:
        for bar in swings(start, count, symbol=symbol, drift=drift):
            await engine.on_bar(bar, bar.available_at, [], {}, entries=False)
    engine.persist()
    restored = Engine(engine.store, engine.broker)
    for symbol, expected in [("SPY", "long"), ("QQQ", "short"), ("IWM", "flat")]:
        b = restored.market(symbol).bias
        assert b == engine.market(symbol).bias
        assert b.session_structure_direction == expected
        assert b.session_pivots_ready is (symbol != "IWM")


async def test_engine_and_api_show_same_pivot_only_gate(tmp_path, at, monkeypatch):
    app = create_app(tmp_path, password="test-only-session-pivots")
    engine = Engine(app.state.store, ReplayBroker())
    s = engine.state
    s.paused, s.reconciled, s.connected, s.feed_quality = False, True, True, "real"
    s.settings = Settings(require_alignment=False, require_session_pivots=True)
    prior, bar = bars(at)
    raw = bias_for()
    s.last_bar = prior
    monkeypatch.setattr(engine.indicator, "update", lambda _: raw)
    await engine.on_bar(bar, at, [], {})
    engine.persist()
    expected = entry_alignment(raw, bar, s.settings)
    assert expected.reasons[0] in s.skip_reason
    assert not engine.broker.orders
    with TestClient(app) as client:
        client.post("/api/login", json={"password": "test-only-session-pivots"}).raise_for_status()
        data = client.get("/api/status").json()
    assert data["markets"]["SPY"]["entry_alignment"] == expected.model_dump(mode="json")
    assert data["entry_alignment"]["checks"] == {"session_structure": False}


@pytest.mark.parametrize("other_checks", [True, False])
async def test_replay_reports_session_structural_blocks_after_overnight_gap(tmp_path, other_checks):
    start = datetime(2026, 11, 18, 14, tzinfo=ET)
    bars = list(swings(start, 60))
    today = start.replace(day=19, hour=9, minute=30)
    for i in range(20):
        close = 200 + .25 * i
        bars.append(Bar(timestamp=today + timedelta(minutes=i), open=close-.11,
                        high=close+.01, low=close-.125, close=close, volume=120))
    rows = [{"kind": "bar", "at": b.available_at.isoformat(), "bar": b.model_dump(mode="json"),
             "warmup": i < 60} for i, b in enumerate(bars)]
    path = write_dataset(tmp_path, rows)
    base = Settings(extended_hours=False, lookback=20, entry_preset="probable_breakout",
                    require_alignment=other_checks)
    original = await run_backtest(path, base)
    filtered = await run_backtest(path, base.model_copy(update={"require_session_pivots": True}))
    assert original["signals"] > 0
    # Twenty new bars warm VWAP; the monotonic session has zero confirmed pivot pairs.
    assert filtered["signals"] == 0
    assert filtered["alignment_blocks"] == len(bars) - 60
