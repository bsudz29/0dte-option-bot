from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal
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


def entry_alignment(bias: Bias, bar: Bar | None, settings: Settings | None = None) -> EntryAlignment:
    """Independent execution filter; never rewrites the original Pine conviction score."""
    session_pivots = settings is not None and settings.require_session_pivots
    # When both filters are off the dashboard still displays full alignment for reference.
    full_alignment = settings is None or settings.require_alignment or not session_pivots
    pending = {}
    if full_alignment and bias.session_vwap_samples < 11:
        pending["vwap"] = "Warming up session VWAP (insufficient same-session samples for slope)"
    if session_pivots and not bias.session_pivots_ready:
        pending["session_structure"] = (
            "Waiting for two confirmed pivot highs and two confirmed pivot lows in this session"
        )
    if pending:
        return EntryAlignment(checks=dict.fromkeys(pending, False), reasons=list(pending.values()))
    trend_values = (bias.vwap, bias.vwap_slope, bias.ema9, bias.ema20, bias.ema50, bias.regression_span)
    if not bias.ready or bar is None or (full_alignment and None in trend_values):
        return EntryAlignment(reasons=["Waiting for complete trend, VWAP, and EMA calculations"])
    if bias.direction == "flat":
        return EntryAlignment(status="no_bias", reasons=["Original indicator has no directional bias"])
    long = bias.direction == "long"
    checks = {}
    if full_alignment:
        checks["vwap"] = (bar.close > bias.vwap and bias.vwap_slope > 0) if long else (
            bar.close < bias.vwap and bias.vwap_slope < 0
        )
        checks["ema"] = (bias.ema9 > bias.ema20 > bias.ema50) if long else (
            bias.ema9 < bias.ema20 < bias.ema50)
        checks["regression"] = bias.regression_span > 0 if long else bias.regression_span < 0
    if session_pivots:
        structure_key = "session_structure"
        structure = bias.session_structure_direction
        pivot = bias.session_last_pivot_low if long else bias.session_last_pivot_high
    else:
        structure_key = "structure"
        structure = bias.structure_direction
        pivot = bias.last_pivot_low if long else bias.last_pivot_high
    checks[structure_key] = structure == bias.direction and pivot is not None and (
        bar.close > pivot if long else bar.close < pivot)
    messages = {
        "vwap": f"Price and VWAP slope are not aligned {bias.direction}",
        "ema": "EMA stack is not bullish" if long else "EMA stack is not bearish",
        "regression": "Regression slope is not rising" if long else "Regression slope is not falling",
        "structure": "Confirmed pivot structure is absent, opposing, or broken by price",
        "session_structure": "Current-session pivot structure is mixed, opposing, or broken by price",
    }
    reasons = [messages[name] for name, passed in checks.items() if not passed]
    return EntryAlignment(status="conflict" if reasons else "aligned",
                          direction=bias.direction if not reasons else "flat",
                          checks=checks, reasons=reasons)


def qualifying(config: Settings, bias: Bias, bar: Bar, previous: Bar | None) -> bool:
    minimum = 3 if config.entry_preset == "probable_breakout" else 4
    if not bias.ready or bias.direction == "flat" or bias.conviction < minimum:
        return False
    if config.require_alignment or config.require_session_pivots:
        if entry_alignment(bias, bar, config).status != "aligned":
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


def eligible_contracts(
    contracts: list[Contract], *, direction: str, spot: float,
    at: datetime, state: EngineState, symbol: str | None = None,
) -> list[Contract]:
    """The metadata-only universe shared by live selection and replay coverage."""
    c = state.settings
    kind = "call" if direction == "long" else "put"
    expiry = at.astimezone(ET).date()
    eligible = [contract for contract in contracts
                if contract.tradable and contract.multiplier == 100 and contract.kind == kind
                and contract.underlying == (symbol or c.symbol) and contract.expiration == expiry
                and (contract.known_at is None or contract.known_at <= at)
                and abs(contract.strike - spot) / spot * 100 <= c.max_strike_distance_pct]
    return sorted(eligible, key=lambda contract: (abs(contract.strike - spot), contract.symbol))


def _price_after_change(price: float, percent: float) -> float:
    return float(Decimal(str(price)) * (1 + Decimal(str(percent)) / 100))


def buffered_exit_limit(bid: float, tick: float, buffer: float) -> float:
    """Subtract dollars per option share and floor to a positive contract tick."""
    target = Decimal(str(bid)) - Decimal(str(buffer))
    return max(tick, tick_price(float(target), tick, buy=False))


def choose_contract(
    contracts: list[Contract], quotes: dict[str, Quote], *, direction: str, spot: float,
    at: datetime, state: EngineState, symbol: str | None = None,
) -> tuple[Contract, Quote] | None:
    c = state.settings
    available = 200 + state.realized
    candidates = []
    for contract in eligible_contracts(contracts, direction=direction, spot=spot, at=at,
                                       state=state, symbol=symbol):
        q = quotes.get(contract.symbol)
        if q is None or not q.valid or not q.fresh(at, c.quote_max_age_seconds):
            continue
        spread, mid = q.ask - q.bid, (q.ask + q.bid) / 2
        entry_price = tick_price(q.ask, contract.tick, buy=True)
        premium = money(entry_price * contract.multiplier)
        # Model the first quoted tick crossing the stop. A gap or unfilled exit can cost more.
        stop_bid = tick_price(_price_after_change(entry_price, -c.initial_stop_pct), contract.tick, buy=False)
        # Below the minimum tick, there is no positive bid on which to trigger the stop.
        stop_limit = buffered_exit_limit(stop_bid, contract.tick, c.exit_buffer_cents) if stop_bid > 0 else 0
        planned_loss = money((entry_price - stop_limit) * contract.multiplier) + 2 * c.estimated_fee_per_side
        if (spread > c.max_spread_absolute + 1e-9 or spread / mid * 100 > c.max_spread_pct
            or premium > c.max_premium or premium + 2 * c.estimated_fee_per_side > available
            or planned_loss > c.daily_loss_limit + state.day_pnl + 1e-9):
            continue
        candidates.append((abs(contract.strike - spot), spread, contract.symbol, contract, q))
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
    if quote.bid >= _price_after_change(position.entry_price, c.trailing_activation_pct):
        position.trailing_active = True
    if (c.break_even_activation_pct is not None
        and quote.bid >= _price_after_change(position.entry_price, c.break_even_activation_pct)):
        position.break_even_active = True
    if quote.bid <= _price_after_change(position.entry_price, -c.initial_stop_pct):
        return "Initial stop"
    if position.break_even_active:
        fees = Decimal(str(position.entry_fee)) + Decimal(str(c.estimated_fee_per_side))
        cost = Decimal(str(position.entry_price)) + fees / position.contract.multiplier
        break_even = tick_price(float(cost), position.contract.tick, buy=True)
        if buffered_exit_limit(quote.bid, position.contract.tick, c.exit_buffer_cents) <= break_even:
            return "Break-even stop"
    if position.trailing_active and quote.bid <= _price_after_change(position.high_bid, -c.trailing_distance_pct):
        return "Trailing stop"
    if c.take_profit_pct is not None and quote.bid >= _price_after_change(position.entry_price, c.take_profit_pct):
        return "Take profit"
    return None
