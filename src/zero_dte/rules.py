from __future__ import annotations

from collections import Counter
from datetime import date, datetime, timedelta
from decimal import Decimal
from functools import lru_cache
from typing import cast
from zoneinfo import ZoneInfo

from .diagnostics import ContractEvaluationSummary, ContractSample, ContractThresholds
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
        vwap, slope, ema9, ema20, ema50, regression = cast(tuple[float, float, float, float, float, float], trend_values)
        checks["vwap"] = (bar.close > vwap and slope > 0) if long else (
            bar.close < vwap and slope < 0
        )
        checks["ema"] = (ema9 > ema20 > ema50) if long else (
            ema9 < ema20 < ema50)
        checks["regression"] = regression > 0 if long else regression < 0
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


def _contract_universe(
    contracts: list[Contract], *, direction: str, spot: float,
    at: datetime, state: EngineState, symbol: str | None = None,
) -> tuple[list[Contract], Counter[str]]:
    c = state.settings
    kind = "call" if direction == "long" else "put"
    expiry = at.astimezone(ET).date()
    excluded: Counter[str] = Counter()
    eligible = []
    seen: set[str] = set()
    for contract in contracts:
        identity = contract.model_dump_json()
        if identity in seen:
            excluded["duplicate_record"] += 1
            continue
        seen.add(identity)
        if not contract.tradable:
            reason = "not_tradable"
        elif contract.multiplier != 100:
            reason = "multiplier"
        elif contract.underlying != (symbol or c.symbol):
            reason = "underlying"
        elif contract.kind != kind:
            reason = "kind"
        elif contract.expiration != expiry:
            reason = "expiration"
        elif contract.known_at is not None and contract.known_at > at:
            reason = "future_known"
        elif abs(contract.strike - spot) / spot * 100 > c.max_strike_distance_pct:
            reason = "strike_distance"
        else:
            eligible.append(contract)
            continue
        excluded[reason] += 1
    eligible.sort(key=lambda contract: (abs(contract.strike - spot), contract.symbol))
    return eligible, excluded


def eligible_contracts(
    contracts: list[Contract], *, direction: str, spot: float,
    at: datetime, state: EngineState, symbol: str | None = None,
) -> list[Contract]:
    """The metadata-only universe shared by live selection and replay coverage."""
    eligible, _ = _contract_universe(contracts, direction=direction, spot=spot, at=at,
                                     state=state, symbol=symbol)
    return eligible


def _price_after_change(price: float, percent: float) -> float:
    return float(Decimal(str(price)) * (1 + Decimal(str(percent)) / 100))


def buffered_exit_limit(bid: float, tick: float, buffer: float) -> float:
    """Subtract dollars per option share and floor to a positive contract tick."""
    target = Decimal(str(bid)) - Decimal(str(buffer))
    return max(tick, tick_price(float(target), tick, buy=False))


def _assess_quote(contract: Contract, q: Quote | None, at: datetime,
                  limits: ContractThresholds) -> ContractSample:
    sample = ContractSample(symbol=contract.symbol, strike=contract.strike)
    failures = sample.rejection_reasons
    if q is None:
        failures.append("missing_quote")
        return sample
    age = (at - q.timestamp).total_seconds()
    sample.bid, sample.ask = q.bid, q.ask
    sample.bid_size, sample.ask_size = q.bid_size, q.ask_size
    sample.quote_age_seconds = age
    if age < 0:
        failures.append("future_quote")
    elif age > limits.quote_max_age_seconds:
        failures.append("stale_quote")
    if q.ask < q.bid:
        failures.append("crossed_quote")
    if q.bid <= 0:
        failures.append("zero_bid")
    if q.bid_size <= 0:
        failures.append("zero_bid_size")
    if q.ask_size <= 0:
        failures.append("zero_ask_size")
    if failures:
        return sample

    spread, mid = q.ask - q.bid, (q.ask + q.bid) / 2
    entry = tick_price(q.ask, contract.tick, buy=True)
    premium = money(entry * contract.multiplier)
    # Model the first positive tick at or below the stop, with the same buffer as live exits.
    stop_bid = tick_price(_price_after_change(entry, -limits.initial_stop_pct), contract.tick, buy=False)
    stop_limit = buffered_exit_limit(stop_bid, contract.tick, limits.exit_buffer_cents) if stop_bid > 0 else 0
    fees = 2 * limits.estimated_fee_per_side
    planned_loss = money((entry - stop_limit) * contract.multiplier) + fees
    sample.spread_absolute, sample.spread_pct = spread, spread / mid * 100
    sample.premium, sample.planned_loss = premium, planned_loss
    if spread > limits.max_spread_absolute + 1e-9:
        failures.append("spread_absolute")
    if sample.spread_pct > limits.max_spread_pct + 1e-9:
        failures.append("spread_pct")
    if Decimal(str(premium)) > Decimal(str(limits.max_premium)):
        failures.append("premium_cap")
    if Decimal(str(premium)) + Decimal(str(fees)) > Decimal(str(limits.available_cash)):
        failures.append("cash_exhausted")
    if planned_loss > limits.remaining_loss_budget + 1e-9:
        failures.append("loss_budget")
    return sample


def evaluate_contracts(
    contracts: list[Contract], quotes: dict[str, Quote], *, direction: str, spot: float,
    at: datetime, state: EngineState, symbol: str | None = None,
) -> tuple[tuple[Contract, Quote] | None, ContractEvaluationSummary]:
    """Rank eligible contracts and explain the decision at the supplied market timestamp."""
    c = state.settings
    limits = ContractThresholds(
        max_premium=c.max_premium, max_spread_absolute=c.max_spread_absolute,
        max_spread_pct=c.max_spread_pct, max_strike_distance_pct=c.max_strike_distance_pct,
        quote_max_age_seconds=c.quote_max_age_seconds, estimated_fee_per_side=c.estimated_fee_per_side,
        initial_stop_pct=c.initial_stop_pct, exit_buffer_cents=c.exit_buffer_cents,
        available_cash=money(200 + state.realized), remaining_loss_budget=c.daily_loss_limit + state.day_pnl,
    )
    eligible, exclusions = _contract_universe(contracts, direction=direction, spot=spot, at=at,
                                               state=state, symbol=symbol)
    summary = ContractEvaluationSummary(
        symbol=symbol or c.symbol, direction=direction, evaluated_at=at, spot=spot,
        config_version=state.config_version, thresholds=limits, universe_count=len(contracts),
        eligible_count=len(eligible), metadata_exclusion_counts=dict(exclusions),
    )
    failures: Counter[str] = Counter()
    selected: tuple[Contract, Quote] | None = None
    best_key: tuple[float, float, str] | None = None
    for contract in eligible:
        sample = _assess_quote(contract, quotes.get(contract.symbol), at, limits)
        # The nearest three examples and both minima follow the same stable metadata order.
        if len(summary.examples) < 3:
            summary.examples.append(sample)
        failures.update(sample.rejection_reasons)
        if sample.premium is None or sample.spread_absolute is None:
            continue
        summary.fresh_executable_count += 1
        cheapest = summary.cheapest_executable
        if cheapest is None or sample.premium < (cheapest.premium if cheapest.premium is not None else float("inf")):
            summary.cheapest_executable = sample
        if "premium_cap" not in sample.rejection_reasons and "cash_exhausted" not in sample.rejection_reasons:
            tightest = summary.tightest_spread_within_budget
            if tightest is None or sample.spread_absolute < (tightest.spread_absolute if tightest.spread_absolute is not None else float("inf")):
                summary.tightest_spread_within_budget = sample
        if not sample.rejection_reasons:
            summary.accepted_count += 1
            key = (abs(contract.strike - spot), sample.spread_absolute, contract.symbol)
            if best_key is None or key < best_key:
                selected = (contract, quotes[contract.symbol])
                best_key = key
                summary.selected_symbol = contract.symbol
    summary.rejected_count = summary.eligible_count - summary.accepted_count
    summary.rejection_counts = dict(failures)
    return selected, summary


def choose_contract(
    contracts: list[Contract], quotes: dict[str, Quote], *, direction: str, spot: float,
    at: datetime, state: EngineState, symbol: str | None = None,
) -> tuple[Contract, Quote] | None:
    selected, _ = evaluate_contracts(contracts, quotes, direction=direction, spot=spot, at=at,
                                     state=state, symbol=symbol)
    return selected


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
    if quote is None or not quote.valid_for_exit or not quote.fresh(at, c.quote_max_age_seconds):
        return position.closing_reason
    position.high_bid = max(position.high_bid, quote.bid)
    position.last_bid = quote.bid
    position.last_quote_at = quote.timestamp
    if quote.bid >= _price_after_change(position.entry_price, c.trailing_activation_pct):
        position.trailing_active = True
    fees = Decimal(str(position.entry_fee)) + Decimal(str(c.estimated_fee_per_side))
    cost = Decimal(str(position.entry_price)) + fees / position.contract.multiplier
    break_even = tick_price(float(cost), position.contract.tick, buy=True)
    executable = buffered_exit_limit(quote.bid, position.contract.tick, c.exit_buffer_cents)
    if (c.break_even_activation_pct is not None
        and quote.bid >= _price_after_change(position.entry_price, c.break_even_activation_pct)
        and executable > break_even):
        position.break_even_active = True
    if quote.bid <= _price_after_change(position.entry_price, -c.initial_stop_pct):
        return "Initial stop"
    if position.break_even_active:
        if executable <= break_even:
            return "Break-even stop"
    if position.trailing_active and quote.bid <= _price_after_change(position.high_bid, -c.trailing_distance_pct):
        return "Trailing stop"
    if c.take_profit_pct is not None and quote.bid >= _price_after_change(position.entry_price, c.take_profit_pct):
        return "Take profit"
    return position.closing_reason
