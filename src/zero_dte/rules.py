from __future__ import annotations

from datetime import date, datetime, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

from .models import (
    Bar,
    Bias,
    Contract,
    EngineState,
    EntryAlignment,
    Position,
    Quote,
    Settings,
    money,
    tick_price,
)

ET = ZoneInfo("America/New_York")


@lru_cache(maxsize=4)
def _calendar(year: int):
    import exchange_calendars as xcals

    return xcals.get_calendar("XNYS", start=f"{year}-01-01", end=f"{year}-12-31")


def session_close(day: date) -> datetime | None:
    calendar = _calendar(day.year)
    if not calendar.is_session(day.isoformat()):
        return None
    return calendar.session_close(day.isoformat()).to_pydatetime().astimezone(ET)


def session_times(at: datetime, config: Settings) -> tuple[datetime, datetime, datetime] | None:
    local = at.astimezone(ET)
    close = session_close(local.date())
    if close is None:
        return None

    def moment(text: str) -> datetime:
        hour, minute = map(int, text.split(":"))
        return local.replace(hour=hour, minute=minute, second=0, microsecond=0)

    return (
        moment(config.entry_start),
        min(moment(config.entry_end), close - timedelta(minutes=30)),
        min(moment(config.flatten_time), close - timedelta(minutes=15)),
    )


def entry_alignment(bias: Bias, bar: Bar | None) -> EntryAlignment:
    """Independent execution filter; never rewrites the original Pine conviction score."""
    if bias.session_vwap_samples < 11:
        return EntryAlignment(checks={"vwap": False}, reasons=[
            "Warming up session VWAP (insufficient same-session samples for slope)",
        ])
    if not bias.ready or bar is None or any(value is None for value in (
        bias.vwap, bias.vwap_slope, bias.ema9, bias.ema20, bias.ema50, bias.regression_span,
    )):
        return EntryAlignment(reasons=["Waiting for complete trend, VWAP, and EMA calculations"])
    if bias.direction == "flat":
        return EntryAlignment(status="no_bias", reasons=["Original indicator has no directional bias"])
    long = bias.direction == "long"
    vwap_ok = (bar.close > bias.vwap and bias.vwap_slope > 0) if long else (
        bar.close < bias.vwap and bias.vwap_slope < 0
    )
    ema_ok = bias.ema9 > bias.ema20 > bias.ema50 if long else (
        bias.ema9 < bias.ema20 < bias.ema50
    )
    slope_ok = bias.regression_span > 0 if long else bias.regression_span < 0
    structure_ok = bias.structure_direction == bias.direction and (
        (bias.last_pivot_low is not None and bar.close > bias.last_pivot_low) if long else (
            bias.last_pivot_high is not None and bar.close < bias.last_pivot_high
        )
    )
    checks = {"vwap": vwap_ok, "ema": ema_ok, "regression": slope_ok, "structure": structure_ok}
    messages = {
        "vwap": f"Price and VWAP slope are not aligned {bias.direction}",
        "ema": "EMA stack is not bullish" if long else "EMA stack is not bearish",
        "regression": "Regression slope is not rising" if long else "Regression slope is not falling",
        "structure": "Confirmed pivot structure is absent, opposing, or broken by price",
    }
    reasons = [messages[name] for name, passed in checks.items() if not passed]
    return EntryAlignment(status="conflict" if reasons else "aligned",
                          direction=bias.direction if not reasons else "flat",
                          checks=checks, reasons=reasons)


def qualifying(config: Settings, bias: Bias, bar: Bar, previous: Bar | None) -> bool:
    minimum = 3 if config.entry_preset == "probable_breakout" else 4
    if not bias.ready or bias.direction == "flat" or bias.conviction < minimum:
        return False
    if config.require_alignment and entry_alignment(bias, bar).status != "aligned":
        return False
    if config.entry_preset == "confirmed_transition":
        return True
    return previous is not None and (
        bar.close > previous.high if bias.direction == "long" else bar.close < previous.low
    )


def entry_block(state: EngineState, at: datetime, *, allow_indicative: bool = False) -> str | None:
    c = state.settings
    if state.paused:
        return state.pause_reason or "Paused"
    if state.halted_date == at.astimezone(ET).date().isoformat():
        return "Daily loss halt"
    if not state.reconciled:
        return "Broker reconciliation required"
    if not state.connected:
        return "Market data disconnected"
    if state.position or state.order:
        return "Position or unresolved order already exists"
    if state.feed_quality != "real" and not allow_indicative:
        return "Development feed: enable ALLOW_INDICATIVE_PAPER for plumbing tests only"
    window = session_times(at, c)
    if window is None or not window[0] <= at.astimezone(ET) < window[1]:
        return "Outside entry window"
    if c.max_entries_per_day is not None and state.entries_today >= c.max_entries_per_day:
        return "Daily entry count reached"
    if state.last_entry_at and at < state.last_entry_at + timedelta(minutes=c.cooldown_minutes):
        return "Entry cooldown"
    if state.day_pnl <= -c.daily_loss_limit:
        return "Daily loss limit"
    return None


def choose_contract(
    contracts: list[Contract], quotes: dict[str, Quote], *, direction: str, spot: float,
    at: datetime, state: EngineState, symbol: str | None = None,
) -> tuple[Contract, Quote] | None:
    c = state.settings
    available = 200 + state.realized
    kind = "call" if direction == "long" else "put"
    candidates = []
    for contract in contracts:
        q = quotes.get(contract.symbol)
        if (not contract.tradable or contract.multiplier != 100 or contract.kind != kind
            or contract.underlying != (symbol or c.symbol) or contract.expiration != at.astimezone(ET).date()
            or (contract.known_at is not None and contract.known_at > at)):
            continue
        distance = abs(contract.strike - spot) / spot * 100
        if distance > c.max_strike_distance_pct or q is None or not q.valid:
            continue
        if not q.fresh(at, c.quote_max_age_seconds):
            continue
        spread, mid = q.ask - q.bid, (q.ask + q.bid) / 2
        premium = money(tick_price(q.ask, contract.tick, buy=True) * 100)
        planned_loss = premium * c.initial_stop_pct / 100 + 2 * c.estimated_fee_per_side
        if (spread > c.max_spread_absolute + 1e-9 or spread / mid * 100 > c.max_spread_pct
            or premium > c.max_premium or premium + 2 * c.estimated_fee_per_side > available
            or planned_loss > c.daily_loss_limit + state.day_pnl):
            continue
        candidates.append((distance, spread, contract.symbol, contract, q))
    return min(candidates, key=lambda item: item[:3])[3:] if candidates else None


def exit_reason(position: Position, quote: Quote | None, at: datetime, bias: Bias,
                *, flatten: bool = False, daily_halt: bool = False) -> str | None:
    c = position.settings
    if flatten:
        return "Flatten requested"
    if daily_halt:
        return "Daily loss limit"
    window = session_times(at, c)
    if window is None or at.astimezone(ET) >= window[2]:
        return "Session cutoff"
    if at >= position.entry_time + timedelta(minutes=c.max_hold_minutes):
        return "Maximum holding time"
    if (position.contract.kind == "call" and bias.direction == "short") or (
        position.contract.kind == "put" and bias.direction == "long"
    ):
        return "Opposite bias"
    if quote is None or not quote.valid or not quote.fresh(at, c.quote_max_age_seconds):
        return None
    position.high_bid = max(position.high_bid, quote.bid)
    position.last_bid = quote.bid
    position.last_quote_at = quote.timestamp
    if quote.bid >= position.entry_price * (1 + c.trailing_activation_pct / 100):
        position.trailing_active = True
    if quote.bid <= position.entry_price * (1 - c.initial_stop_pct / 100) + 1e-9:
        return "Initial stop"
    if position.trailing_active and quote.bid <= position.high_bid * (
        1 - c.trailing_distance_pct / 100
    ) + 1e-9:
        return "Trailing stop"
    return None
