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
