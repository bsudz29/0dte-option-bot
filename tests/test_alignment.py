import json
from datetime import timedelta

import pytest

from zero_dte.broker import ReplayBroker
from zero_dte.engine import Engine
from zero_dte.indicator import BiasIndicator
from zero_dte.models import Bar, Bias, Position, Settings
from zero_dte.rules import entry_alignment, exit_reason, qualifying
from zero_dte.storage import Store


def bias_for(direction="long", conviction=4):
    long = direction == "long"
    return Bias(session_vwap_samples=11, direction=direction, conviction=conviction, ready=True, trend_level=2,
                momentum_long=2 if long else 0, momentum_short=0 if long else 2,
                vwap=714 if long else 716, vwap_slope=.1 if long else -.1,
                ema9=715 if long else 713, ema20=714, ema50=713 if long else 715,
                regression_span=1 if long else -1, structure_direction=direction,
                last_pivot_low=714, last_pivot_high=716)


def bars(at, direction="long"):
    if direction == "long":
        previous = Bar(timestamp=at-timedelta(minutes=2), open=714.7, high=714.9,
                       low=714.6, close=714.8, volume=100)
    else:
        previous = Bar(timestamp=at-timedelta(minutes=2), open=715.3, high=715.4,
                       low=715.1, close=715.2, volume=100)
    return previous, Bar(timestamp=at-timedelta(minutes=1), open=714.95,
                         high=715.1, low=714.9, close=715, volume=100)


@pytest.mark.parametrize("direction", ["long", "short"])
@pytest.mark.parametrize("preset", ["confirmed_breakout", "confirmed_transition", "probable_breakout"])
def test_aligned_entries_work_in_both_directions_and_every_preset(at, direction, preset):
    previous, bar = bars(at, direction)
    bias = bias_for(direction)
    alignment = entry_alignment(bias, bar)
    assert alignment.status == "aligned"
    assert alignment.direction == direction
    assert all(alignment.checks.values())
    assert qualifying(Settings(entry_preset=preset), bias, bar, previous)


@pytest.mark.parametrize("direction", ["long", "short"])
@pytest.mark.parametrize("failure", ["vwap", "ema", "regression", "structure"])
def test_each_independent_conflict_blocks_every_entry_preset(at, direction, failure):
    previous, bar = bars(at, direction)
    bias = bias_for(direction)
    if failure == "vwap":
        bias.vwap_slope *= -1
    elif failure == "ema":
        bias.ema9 = bias.ema20  # mixed/neutral is insufficient as well as opposite alignment
    elif failure == "regression":
        bias.regression_span *= -1
    elif direction == "long":
        bias.last_pivot_low = bar.close
    else:
        bias.last_pivot_high = bar.close
    result = entry_alignment(bias, bar)
    assert result.status == "conflict"
    assert result.checks[failure] is False
    for preset in ("confirmed_breakout", "confirmed_transition", "probable_breakout"):
        assert not qualifying(Settings(entry_preset=preset), bias, bar, previous)
        assert qualifying(Settings(entry_preset=preset, require_alignment=False), bias, bar, previous)


def test_screenshot_combination_is_explicitly_blocked_without_rewriting_pine(at):
    previous, bar = bars(at)
    original = bias_for(conviction=3)
    original.vwap = 723.78
    original.vwap_slope = -.006
    original.ema9, original.ema20, original.ema50 = 714.297, 714.303, 714.642
    original.regression_span, original.last_pivot_low = -.694, 715.18
    result = entry_alignment(original, bar)
    assert result.status == "conflict"
    assert result.direction == "flat"
    assert set(result.checks.values()) == {False}
    assert len(result.reasons) == 4
    assert original.direction == "long" and original.conviction == 3
    assert not qualifying(Settings(entry_preset="probable_breakout"), original, bar, previous)
    assert qualifying(Settings(entry_preset="probable_breakout", require_alignment=False),
                      original, bar, previous)


@pytest.mark.parametrize("field", ["regression_span", "vwap", "vwap_slope", "ema9", "ema20", "ema50"])
def test_missing_calculations_fail_closed(at, field):
    _, bar = bars(at)
    original = bias_for().model_copy(update={field: None})
    assert entry_alignment(original, bar).status == "warming_up"


def test_restored_context_matches_last_calculation_without_advancing(at):
    from .test_indicator import series

    indicator = BiasIndicator(Settings())
    for bar in series():
        expected = indicator.update(bar)
    before = indicator.dump()
    restored = BiasIndicator.restore(Settings(), before)
    assert restored.current_bias() == expected
    assert restored.current_bias() == expected
    assert restored.dump() == before


async def test_engine_blocks_actual_order_submission_then_accepts_alignment(tmp_path, at, contract, quote):
    store, broker = Store(tmp_path), ReplayBroker()
    engine = Engine(store, broker)
    s = engine.state
    s.paused, s.reconciled, s.connected, s.feed_quality = False, True, True, "real"
    previous, bar = bars(at)
    s.last_bar = previous
    result = bias_for()
    result.ema9 = result.ema20
    class Indicator:
        def update(self, _):
            return result
        def dump(self):
            return {}
    engine.indicator = Indicator()
    await engine.on_bar(bar, at, [contract], {contract.symbol: quote})
    assert not broker.orders
    assert "Alignment filter" in s.skip_reason
    assert "EMA" in s.skip_reason
    # A later qualifying candle with recovered alignment is a fresh setup.
    result.ema9 = 715
    next_bar = bar.model_copy(update={"timestamp": bar.timestamp+timedelta(minutes=1),
                                      "high": 715.3, "close": 715.2})
    fresh = quote.model_copy(update={"timestamp": at+timedelta(minutes=1)})
    await engine.on_bar(next_bar, at+timedelta(minutes=1), [contract], {contract.symbol: fresh})
    assert len(broker.orders) == 1


def test_alignment_never_disables_existing_stop_or_opposite_bias_exit(at, contract, quote):
    p = Position(contract=contract, entry_price=.5, entry_time=at, entry_fee=.03,
                 settings=Settings(require_alignment=True), config_version=1)
    conflicted = bias_for()
    conflicted.ema9 = conflicted.ema20
    assert exit_reason(p, quote.model_copy(update={"bid": .42}), at, conflicted) == "Initial stop"
    assert exit_reason(p, quote, at, bias_for("short")) == "Opposite bias"


def test_existing_state_migrates_once_preserving_budget_and_open_position(tmp_path, at, contract):
    store = Store(tmp_path)
    state, _ = store.load()
    state.realized, state.entries_today, state.paused = -3.25, 2, False
    state.position = Position(contract=contract, entry_price=.5, entry_time=at, entry_fee=.03,
                              settings=Settings(trailing_distance_pct=7), config_version=1,
                              high_bid=.65, trailing_active=True)
    raw = state.model_dump(mode="json")
    raw.pop("entry_policy_version")
    raw["settings"].pop("require_alignment")
    raw["position"]["settings"].pop("require_alignment")
    with store.connection() as db:
        db.execute("INSERT INTO state VALUES(1,?,?,?)", (json.dumps(raw), "{}", at.isoformat()))
    migrated = Engine(store, ReplayBroker())
    assert migrated.state.settings.require_alignment
    assert migrated.state.config_version == migrated.state.settings_revision == 2
    assert migrated.state.position.settings.require_alignment is False
    assert migrated.state.position.settings.trailing_distance_pct == 7
    assert migrated.state.position.high_bid == .65
    assert migrated.state.position.trailing_active
    assert migrated.state.position.config_version == 1
    assert migrated.state.realized == -3.25 and migrated.state.entries_today == 2
    assert migrated.state.paused is False
    again = Engine(store, ReplayBroker())
    assert again.state.config_version == 2


async def test_entry_after_fifty_fills_reaches_broker_with_unlimited_count(tmp_path, at, contract, quote):
    store, broker = Store(tmp_path), ReplayBroker()
    engine = Engine(store, broker)
    s = engine.state
    s.paused, s.reconciled, s.connected, s.feed_quality = False, True, True, 'real'
    s.session_date = at.date().isoformat()
    s.entries_today = 50
    s.settings.max_entries_per_day = None
    previous, bar = bars(at)
    s.last_bar = previous
    class Indicator:
        def update(self, _):
            return bias_for()
        def dump(self):
            return {}
    engine.indicator = Indicator()
    await engine.on_bar(bar, at, [contract], {contract.symbol: quote})
    assert len(broker.orders) == 1
    broker.fill(s.order.client_id, .5, at)
    await engine.poll_order(at)
    assert s.entries_today == 51
    assert s.position is not None
    restored = Engine(store, broker)
    assert restored.state.entries_today == 51
    assert restored.state.settings.max_entries_per_day is None


@pytest.mark.parametrize("samples", [0, 1, 10, 11])
def test_session_vwap_guard_is_identical_in_rules_and_dashboard(tmp_path, at, samples):
    from fastapi.testclient import TestClient

    from zero_dte.api import create_app

    app = create_app(tmp_path, password="test-password-for-vwap")
    state, _ = app.state.store.load()
    prior, bar = bars(at)
    bias = bias_for().model_copy(update={"session_vwap_samples": samples})
    state.bias, state.last_bar = bias, bar
    app.state.store.save(state, {})
    expected = entry_alignment(bias, bar)
    assert qualifying(state.settings, bias, bar, prior) is (samples >= 11)
    with TestClient(app) as client:
        client.post("/api/login", json={"password": "test-password-for-vwap"}).raise_for_status()
        status = client.get("/api/status").json()
    assert status["bias"]["session_vwap_samples"] == samples
    assert status["entry_alignment"] == expected.model_dump(mode="json")
    if samples < 11:
        assert expected.status == "warming_up"
        assert expected.checks["vwap"] is False
        assert "same-session samples" in expected.reasons[0]


def test_indicator_setting_change_clears_all_bias_state(tmp_path):
    engine=Engine(Store(tmp_path),ReplayBroker())
    engine.state.bias=bias_for()
    engine.state.pending_settings=engine.state.settings.model_copy(update={'lookback':99})
    engine.activate_pending()
    assert engine.state.bias == Bias()
    assert engine.state.skip_reason == 'Indicator settings changed; waiting for warm-up'
