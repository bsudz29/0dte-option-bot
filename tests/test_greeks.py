import math
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from statistics import NormalDist
from zoneinfo import ZoneInfo

import pytest

from zero_dte import greeks
from zero_dte.greeks import estimate_greeks

AT = datetime(2026, 11, 20, 17, tzinfo=UTC)
DEFAULTS = {"spot": 100., "strike": 100., "mid": 7.965567455405804,
            "kind": "call", "at": AT, "maturity": AT + timedelta(days=365)}


@pytest.mark.parametrize(("kind", "spot", "strike", "life", "r", "q", "mid", "iv", "delta"), [
    ("call", 100, 100, timedelta(days=365), .05, 0, 10.450583572185565, .2, .6368306511756191),
    ("put", 100, 100, timedelta(days=365), .05, 0, 5.573526022256971, .2, -.3631693488243809),
    ("call", 100, 110, timedelta(days=182.5), .03, .02, 4.857811200274867, .3, .37088548560094126),
    ("put", 100, 110, timedelta(days=182.5), .03, .02, 14.21514118169496, .3, -.6191643481482269),
    ("call", 715, 716, timedelta(minutes=90), 0, 0, .8677197204479512, .35, .38099413681656413),
    ("put", 720, 713, timedelta(hours=6.5), .04, .015, .8924433665721097, .42, -.19453708702180492),
    ("put", 100, 100, timedelta(days=365), -.02, .005, 9.348014183874447, .2, -.5074290196495791),
])
def test_fixed_bsm_benchmarks(kind, spot, strike, life, r, q, mid, iv, delta):
    est = estimate_greeks(spot=spot, strike=strike, mid=mid, kind=kind, at=AT,
                          maturity=AT+life, rate=r, dividend_yield=q)
    assert est.status == "estimated" and est.reason is None
    assert est.iv == pytest.approx(iv, abs=1e-9)
    assert est.delta == pytest.approx(delta, abs=1e-8)
    assert est.model == "black_scholes_merton_european" and est.year_basis == "ACT/365F"
    assert est.rate == r and est.dividend_yield == q


@pytest.mark.parametrize(("spot", "strike", "iv", "minutes"), [
    (700, 719, .85, 360), (728, 710, .85, 360), (700, 700, .27, 1),
    (710, 711, 4.99, 2),
])
def test_round_trip_and_dividend_adjusted_call_put_parity(spot, strike, iv, minutes):
    # Independent forward formula uses NormalDist, including the ITM side directly.
    years = minutes / (365 * 24 * 60)
    r, q = .045, .015
    cdf = NormalDist().cdf
    d1 = (math.log(spot / strike) + (r - q + iv ** 2 / 2) * years) / (iv * math.sqrt(years))
    d2 = d1 - iv * math.sqrt(years)
    stock, exercise = spot * math.exp(-q * years), strike * math.exp(-r * years)
    call_mid = stock * cdf(d1) - exercise * cdf(d2)
    put_mid = call_mid + (exercise - stock)
    args = dict(spot=spot, strike=strike, at=AT, maturity=AT+timedelta(minutes=minutes),
                rate=r, dividend_yield=q)
    call = estimate_greeks(**args, kind="call", mid=call_mid)
    put = estimate_greeks(**args, kind="put", mid=put_mid)
    assert call.iv == pytest.approx(iv, abs=1e-8)
    assert put.iv == pytest.approx(iv, abs=1e-8)
    assert call.delta - put.delta == pytest.approx(math.exp(-q * years), abs=1e-8)


@pytest.mark.parametrize(("changes", "reason"), [
    ({"at": AT.replace(tzinfo=None)}, "timezone"), ({"maturity": None}, "timezone"),
    ({"maturity": AT - timedelta(hours=1)}, "expired"), ({"maturity": AT}, "expired"),
    ({"maturity": AT + timedelta(seconds=59, microseconds=999999)}, "Less than one minute"),
    ({"spot": 0}, "positive"), ({"strike": -1}, "positive"), ({"mid": 0}, "positive"),
    ({"spot": float("inf")}, "finite"), ({"mid": float("nan")}, "finite"),
    ({"strike": 10**1000}, "finite"), ({"spot": "100"}, "finite"), ({"mid": True}, "finite"),
    ({"kind": "other"}, "Option type"), ({"rate": float("nan")}, "rate"),
    ({"dividend_yield": -1}, "dividend"), ({"dividend_yield": float("inf")}, "dividend"),
    ({"kind": "put", "strike": 200, "mid": 99}, "bounds"),
    ({"spot": 200, "mid": 99}, "bounds"), ({"mid": 100}, "bounds"),
    ({"mid": 100, "dividend_yield": .01}, "bounds"),
    ({"kind": "put", "mid": 99, "rate": .05}, "bounds"),
    ({"spot": 200., "mid": 100.00005}, "Time value"),
    ({"strike": 1000., "mid": .005}, "Time value"), ({"mid": 99.9}, "500%"),
    ({"rate": -1e308}, "numeric range"), ({"dividend_yield": 1e308}, "numeric range"),
    ({"spot": 1e300, "strike": 1e300, "mid": 1e299}, "penny precision"),
])
def test_unreliable_inputs_are_unavailable(changes, reason):
    est = estimate_greeks(**(DEFAULTS | changes))
    assert est.status == "unavailable" and reason in est.reason
    assert est.delta is None and est.iv is None
    assert all(math.isfinite(v) for v in asdict(est).values() if isinstance(v, float))


def test_solve_needs_interval_convergence_and_matching_price(monkeypatch):
    monkeypatch.setattr(greeks, "_MAX_ITERATIONS", 1)
    for tolerance in [1e-10, 10.]:
        monkeypatch.setattr(greeks, "_IV_TOLERANCE", tolerance)
        est = estimate_greeks(**DEFAULTS)
        assert est.status == "unavailable" and "verify" in est.reason
        assert est.delta is None and est.iv is None


def test_elapsed_time_is_independent_of_display_timezone_across_dst():
    zone = ZoneInfo("America/New_York")
    start = datetime(2026, 11, 1, 1, 15, tzinfo=zone, fold=0)
    end = start.replace(minute=45, fold=1)
    args = {"spot": 715, "strike": 716, "mid": .8677197204479512, "kind": "call"}
    assert estimate_greeks(**args, at=start, maturity=end).iv == pytest.approx(.35, abs=1e-8)
    assert estimate_greeks(**args, at=start, maturity=end) == estimate_greeks(
        **args, at=start.astimezone(UTC), maturity=end.astimezone(UTC))
