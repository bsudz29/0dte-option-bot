"""Diagnostic European spot delta and implied volatility for a selected option quote."""
from __future__ import annotations

import math
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Literal

_MAX_IV = 5.0
_MAX_ITERATIONS = 80
_IV_TOLERANCE = 1e-10
_MIN_TIME_VALUE = .005  # Dollars per share, half of a penny quote increment.


@dataclass(frozen=True)
class GreekEstimate:
    status: Literal["estimated", "unavailable"] = "unavailable"
    reason: str | None = None
    iv: float | None = None
    delta: float | None = None
    model: str = "black_scholes_merton_european"
    year_basis: str = "ACT/365F"
    rate: float | None = 0.0
    dividend_yield: float | None = 0.0


def _finite(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (float, int)):
        return None
    try:
        return float(value) if math.isfinite(value) else None
    except OverflowError:
        return None


def _cdf(value: float) -> float:
    # erfc retains precision in the normal distribution's lower tail.
    return .5 * math.erfc(-value / math.sqrt(2))


def estimate_greeks(*, spot: float, strike: float, mid: float, kind: str, at: datetime,
                    maturity: datetime | None, rate: float = 0.,
                    dividend_yield: float = 0.) -> GreekEstimate:
    """Invert the quoted midpoint, then report signed delta at that annualized IV."""
    checked_rate, checked_yield = _finite(rate), _finite(dividend_yield)
    assumptions = GreekEstimate(rate=checked_rate, dividend_yield=checked_yield)
    checked_spot, checked_strike, checked_mid = _finite(spot), _finite(strike), _finite(mid)
    if (checked_spot is None or checked_strike is None or checked_mid is None
        or min(checked_spot, checked_strike, checked_mid) <= 0):
        return replace(assumptions, reason="Spot, strike and midpoint must be finite and positive")
    if kind not in ("call", "put"):
        return replace(assumptions, reason="Option type must be call or put")
    spot, strike, mid = checked_spot, checked_strike, checked_mid
    if checked_rate is None or checked_yield is None or checked_yield < 0:
        return replace(assumptions, reason="Invalid rate or dividend yield")
    rate, dividend_yield = checked_rate, checked_yield
    if (not isinstance(at, datetime) or not isinstance(maturity, datetime)
        or at.utcoffset() is None or maturity.utcoffset() is None):
        return replace(assumptions, reason="Valuation and maturity need timezone-aware timestamps")

    remaining = (maturity.astimezone(UTC) - at.astimezone(UTC)).total_seconds()
    if remaining <= 0:
        return replace(assumptions, reason="Option has expired")
    if remaining < 60:
        return replace(assumptions, reason="Less than one minute to maturity")
    years = remaining / (365 * 24 * 3600)
    try:
        yield_discount = math.exp(-dividend_yield * years)
        stock = spot * yield_discount
        exercise = strike * math.exp(-rate * years)
    except OverflowError:
        return replace(assumptions, reason="Discount factors outside numeric range")
    if not 0 < stock < math.inf or not 0 < exercise < math.inf:
        return replace(assumptions, reason="Discounted prices outside numeric range")

    is_call = kind == "call"
    lower = max(0., stock - exercise if is_call else exercise - stock)
    upper = stock if is_call else exercise
    if mid < lower or mid >= upper:
        return replace(assumptions, reason="Midpoint outside European model bounds")
    time_value = mid - lower
    if time_value <= _MIN_TIME_VALUE + math.ulp(max(mid, lower)):
        return replace(assumptions, reason="Time value too small to identify IV from a penny quote")
    log_forward = math.log(stock) - math.log(exercise)
    root_time = math.sqrt(years)

    def price_time_value(volatility: float) -> tuple[float, float]:
        width = volatility * root_time
        d1 = log_forward / width + width / 2
        d2 = d1 - width
        # Price the OTM side directly. Put-call parity gives either side the same time value.
        if stock <= exercise:
            value = stock * _cdf(d1) - exercise * _cdf(d2)
        else:
            value = exercise * _cdf(-d2) - stock * _cdf(-d1)
        return value, d1

    max_time_value, _ = price_time_value(_MAX_IV)
    # Even at large magnitudes require that the input can resolve sub-cent differences.
    roundoff = 16 * math.ulp(max(stock, exercise))
    if roundoff >= _MIN_TIME_VALUE:
        return replace(assumptions, reason="Prices too large for penny precision")
    price_tolerance = max(1e-8, roundoff)
    if time_value > max_time_value + price_tolerance:
        return replace(assumptions, reason="Required IV exceeds the 500% model bracket")

    low, high = 0., _MAX_IV
    for _ in range(_MAX_ITERATIONS):
        iv = (low + high) / 2
        modeled, d1 = price_time_value(iv)
        error = modeled - time_value
        if high - low <= _IV_TOLERANCE and abs(error) <= price_tolerance:
            delta = yield_discount * (_cdf(d1) if is_call else -_cdf(-d1))
            return replace(assumptions, status="estimated", iv=iv, delta=delta)
        if error < 0:
            low = iv
        else:
            high = iv
    return replace(assumptions, reason="IV solver could not verify the midpoint within tolerance")
