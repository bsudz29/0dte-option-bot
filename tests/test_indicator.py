import math
from datetime import datetime, timedelta

import pytest

from zero_dte.indicator import BiasIndicator
from zero_dte.models import Bar, Settings


def series(count=180):
    start = datetime.fromisoformat("2026-11-19T09:00:00+00:00")
    for i in range(count):
        value = 710 + i * .015 + math.sin(i / 4) * .2
        yield Bar(timestamp=start + timedelta(minutes=i), open=value - .04,
                  high=value + .05, low=value - .06, close=value, volume=1000 + i * 5)


def test_whole_window_regression_against_independent_covariance():
    indicator = BiasIndicator(Settings())
    bars = list(series())
    result = None
    for bar in bars:
        result = indicator.update(bar)
    closes = [b.close for b in bars[-90:]]
    mean = sum(closes) / len(closes)
    regression = sum((i - 44.5) * (p - mean) for i, p in enumerate(closes)) / sum(
        (i - 44.5) ** 2 for i in range(90)
    )
    assert result.strength_ratio == pytest.approx(abs(regression * 89) / indicator.atr)
    assert result.ready


def test_ema_rma_vwap_initialization_and_zero_range():
    indicator = BiasIndicator(Settings())
    bar = next(series())
    first = indicator.update(bar)
    assert first.ema50 == bar.close
    assert first.vwap == pytest.approx((bar.high + bar.low + bar.close) / 3)
    assert first.vwap_slope is None
    for i in range(1, 14):
        indicator.update(bar.model_copy(update={"timestamp": bar.timestamp + timedelta(minutes=i)}))
    assert indicator.atr == pytest.approx(.11)
    assert first.ready is False
    flat = Bar(timestamp=bar.timestamp + timedelta(minutes=14), open=bar.close, high=bar.close,
               low=bar.close, close=bar.close, volume=0)
    result = indicator.update(flat)
    assert math.isfinite(result.strength_ratio)


def test_pivots_are_delayed_and_choose_rightmost_plateau():
    indicator = BiasIndicator(Settings())
    bar = next(series())
    highs = [10, 11, 12, 13, 14, 20, 20, 14, 13, 12, 11, 10]
    for i, high in enumerate(highs):
        indicator.update(Bar(timestamp=bar.timestamp + timedelta(minutes=i),
                             open=9, high=high, low=8, close=9, volume=100))
        if i < 11:
            assert indicator.highs == []
    assert indicator.highs == [20]


def test_restore_has_identical_incremental_results():
    config = Settings()
    original = BiasIndicator(config)
    bars = list(series(200))
    for bar in bars[:111]:
        original.update(bar)
    restored = BiasIndicator.restore(config, original.dump())
    for bar in bars[111:]:
        assert original.update(bar) == restored.update(bar)


def test_vwap_resets_at_4am_but_ema_and_pivots_carry():
    config = Settings()
    indicator = BiasIndicator(config)
    at = datetime.fromisoformat("2026-11-18T19:59:00-05:00")
    one = Bar(timestamp=at, open=10, high=11, low=9, close=10, volume=100)
    indicator.update(one)
    two = Bar(timestamp=at + timedelta(hours=8, minutes=1), open=20, high=21, low=19,
              close=20, volume=100)
    result = indicator.update(two)
    assert result.vwap == 20
    assert 10 < result.ema9 < 20
    assert indicator.seen == 2


def test_duplicate_and_interpolated_bars_rejected():
    indicator = BiasIndicator(Settings())
    bar = next(series())
    indicator.update(bar)
    with pytest.raises(ValueError):
        indicator.update(bar)
    with pytest.raises(ValueError):
        indicator.update(bar.model_copy(update={"interpolated": True}))


def test_single_vote_can_produce_weak_bias_without_pivots():
    indicator = BiasIndicator(Settings())
    for i, bar in enumerate(series(8)):
        # This is a source quirk: adjustments are not gated on trend structure.
        result = indicator.update(bar)
    assert indicator.highs == []
    assert result.conviction in {0, 1}


def test_pine_na_slope_still_allows_price_side_veto_during_warmup():
    indicator = BiasIndicator(Settings())
    start = next(series()).timestamp
    for i, (price, volume) in enumerate([(1, 1), (100, 10000), (99, 1)]):
        result = indicator.update(Bar(timestamp=start + timedelta(minutes=i), open=price,
                                      high=price + .1, low=price - .1, close=price, volume=volume))
    assert result.vwap_slope is None
    assert result.ema_stack.startswith("Bull")
    assert result.vwap > 99
    # Pine v6 na comparisons are false, but close < VWAP is already true: -1 + EMA(+1) = 0.
    assert result.direction == "flat"


@pytest.mark.parametrize("extended_hours", [True, False])
def test_session_vwap_counter_survives_restore_and_guards_cross_session_slope(extended_hours):
    from zero_dte.rules import entry_alignment

    settings = Settings(lookback=20, extended_hours=extended_hours)
    indicator = BiasIndicator(settings)
    previous_start = datetime.fromisoformat(
        "2026-11-18T19:00:00-05:00" if extended_hours else "2026-11-18T15:00:00-05:00"
    )
    for i in range(60):
        indicator.update(Bar(timestamp=previous_start+timedelta(minutes=i), open=100,
                             high=100, low=100, close=100, volume=100))
    start = datetime.fromisoformat(
        "2026-11-19T04:00:00-05:00" if extended_hours else "2026-11-19T09:30:00-05:00"
    )
    def current_bar(index, volume=100):
        return Bar(timestamp=start+timedelta(minutes=index), open=200-index,
                   high=200-index, low=200-index, close=200-index, volume=volume)
    # Initial zero-volume bars do not append a VWAP sample.
    first = indicator.update(current_bar(0, volume=0))
    assert first.session_vwap_samples == 0
    assert entry_alignment(first, current_bar(0)).checks == {"vwap": False}
    for i in range(1, 7):
        bias = indicator.update(current_bar(i))
        assert bias.session_vwap_samples == i
        assert entry_alignment(bias, current_bar(i)).status == "warming_up"
    assert indicator.dump()["session_vwap_samples"] == 6
    restored = BiasIndicator.restore(settings, indicator.dump())
    assert restored.session_vwap_samples == 6
    for i in range(7, 12):
        original = indicator.update(current_bar(i))
        bias = restored.update(current_bar(i))
        assert original == bias
        assert bias.ready
        if i < 11:
            # The raw source calculation still compares with the prior session here.
            assert bias.vwap_slope > 0
            assert entry_alignment(bias, current_bar(i)).status == "warming_up"
        else:
            assert bias.vwap_slope < 0
            assert entry_alignment(bias, current_bar(i)).status != "warming_up"
    # Later zero-volume bars still have a valid cumulative VWAP sample.
    bias = restored.update(current_bar(12, volume=0))
    assert bias.session_vwap_samples == 12
    tomorrow = current_bar(13).model_copy(update={"timestamp": start+timedelta(days=1)})
    assert restored.update(tomorrow).session_vwap_samples == 1


def test_legacy_indicator_snapshot_warms_counter_conservatively():
    from zero_dte.rules import entry_alignment

    settings = Settings(lookback=20)
    original = BiasIndicator(settings)
    bars = list(series(100))
    for bar in bars[:80]:
        original.update(bar)
    legacy = original.dump()
    del legacy["session_vwap_samples"]
    restored = BiasIndicator.restore(settings, legacy)
    assert restored.session_vwap_samples == 0
    assert restored.current_bias().session_vwap_samples == 0
    for i, bar in enumerate(bars[80:91], start=1):
        bias = restored.update(bar)
        assert bias.session_vwap_samples == i
        if i < 11:
            assert entry_alignment(bias, bar).status == "warming_up"
    assert entry_alignment(bias, bar).status != "warming_up"


@pytest.mark.parametrize("lookback,minimum", [(20, 50), (50, 50), (90, 90)])
def test_readiness_has_a_fifty_bar_floor(lookback, minimum):
    indicator = BiasIndicator(Settings(lookback=lookback))
    for i, bar in enumerate(series(minimum), start=1):
        bias = indicator.update(bar)
        assert bias.ready is (i >= minimum)


@pytest.mark.parametrize("session_filter", [False, True])
def test_pine_reference_survives_session_pivot_reset(session_filter):
    indicator = BiasIndicator(Settings(require_session_pivots=session_filter))
    history = list(series(180))
    for bar in history:
        result = indicator.update(bar)
    # Reference values from the rolling Pine port before the session filter was added.
    assert (result.direction, result.conviction, result.structure_direction) == ("long", 3, "long")
    today = [b.model_copy(update={"timestamp": b.timestamp + timedelta(days=1)}) for b in history[:20]]
    first = indicator.update(today[0])
    assert not first.session_pivots_ready
    assert (first.direction, first.conviction, first.structure_direction) == ("long", 1, "long")
    assert (first.vwap_slope, first.last_pivot_low, first.last_pivot_high) == pytest.approx(
        (-1.4051555615428697, 712.2766956904169, 712.614729091139), abs=1e-9, rel=0)
    for bar in today[1:]:
        result = indicator.update(bar)
    assert (result.direction, result.conviction, result.structure_direction) == ("short", 3, "short")
    assert (result.strength_ratio, result.regression_span, result.vwap, result.ema50) == pytest.approx(
        (8.838281833897145, -1.4032216664883586, 710.1719801014714, 711.1278682958102), abs=1e-9, rel=0)
