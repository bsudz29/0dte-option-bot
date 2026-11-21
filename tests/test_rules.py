from datetime import date, timedelta

import pytest
from pydantic import ValidationError

from zero_dte.models import Bar, Bias, EngineState, Position, Settings
from zero_dte.rules import (
    ET,
    buffered_exit_limit,
    choose_contract,
    eligible_contracts,
    entry_block,
    exit_reason,
    qualifying,
    session_times,
)


def position(contract, at):
    return Position(contract=contract, entry_price=.5, entry_time=at, entry_fee=.03,
                    settings=Settings(), config_version=1)


def test_closed_sessions(at):
    assert session_times(at.replace(day=26), Settings()) is None  # Thanksgiving
    assert session_times(at.replace(day=21), Settings()) is None  # Saturday


@pytest.mark.parametrize("day,saved_times,end,flatten", [
    (19, {}, "15:30", "15:45"),
    (27, {}, "12:30", "12:45"),  # Friday after Thanksgiving
    (19, {"entry_end": "15:00", "flatten_time": "15:15"}, "15:00", "15:15"),
    (27, {"entry_end": "12:00", "flatten_time": "12:15"}, "12:00", "12:15"),
])
def test_entry_and_exit_cutoffs(at, contract, day, saved_times, end, flatten):
    settings = Settings(max_hold_minutes=30, **saved_times)
    state = EngineState(paused=False, reconciled=True, connected=True,
                        feed_quality="real", settings=settings)
    local = at.astimezone(ET).replace(day=day)
    times = session_times(local, settings)
    assert times is not None
    assert [time.strftime("%H:%M") for time in times] == ["09:35", end, flatten]
    _, stop_entries, begin_closing = times
    last_entry = stop_entries - timedelta(seconds=1)
    assert entry_block(state, last_entry.astimezone(at.tzinfo)) is None
    assert entry_block(state, stop_entries.astimezone(at.tzinfo)) == "Outside entry window"

    position = Position(contract=contract.model_copy(update={"expiration": local.date()}),
                        entry_price=.5, entry_time=last_entry, entry_fee=.03,
                        settings=settings, config_version=1)
    assert exit_reason(position, None, begin_closing - timedelta(seconds=1), Bias()) is None
    assert exit_reason(position, None, begin_closing, Bias()) == "Session cutoff"


@pytest.mark.parametrize("preset,conviction,expected", [
    ("confirmed_breakout", 4, True), ("confirmed_breakout", 3, False),
    ("probable_breakout", 3, True), ("probable_breakout", 2, False),
    ("confirmed_transition", 4, True),
])
def test_entry_presets(at, preset, conviction, expected):
    prior = Bar(timestamp=at - timedelta(minutes=2), open=714, high=715, low=713, close=714, volume=100)
    bar = Bar(timestamp=at - timedelta(minutes=1), open=715, high=717, low=714, close=716, volume=100)
    assert qualifying(Settings(entry_preset=preset, require_alignment=False), Bias(direction="long", conviction=conviction,
                      ready=True), bar, prior) is expected


def test_contract_affordability_liquidity_and_budget(at, contract, quote):
    state = EngineState()
    def choose(q=quote, c=contract):
        return choose_contract([c], {q.symbol: q}, direction="long", spot=715, at=at, state=state)
    assert choose()
    assert choose(quote.model_copy(update={"ask": .61, "bid": .6})) is None
    assert choose(quote.model_copy(update={"ask_size": 0})) is None
    assert choose(quote.model_copy(update={"bid": .4})) is None
    assert choose(quote.model_copy(update={"timestamp": at - timedelta(seconds=11)})) is None
    assert choose(c=contract.model_copy(update={"multiplier": 10})) is None
    assert choose(c=contract.model_copy(update={"known_at": at + timedelta(seconds=1)})) is None
    assert choose(c=contract.model_copy(update={"expiration": date(2026, 11, 20)})) is None
    state.realized = -15
    assert choose() is None  # planned stop exceeds remaining daily loss allowance
    state.realized = -180
    state.day_start_realized = -180
    assert choose() is None  # cash budget, not just max premium


def test_trailing_activation_high_water_and_crossing(at, contract, quote):
    p = position(contract, at)
    bias = Bias()
    def check(bid, second):
        moment = at + timedelta(seconds=second)
        q = quote.model_copy(update={"timestamp": moment, "bid": bid, "ask": bid + .01})
        return exit_reason(p, q, moment, bias)
    assert check(.57, 1) is None
    assert not p.trailing_active
    assert check(.58, 2) is None
    assert p.trailing_active
    assert check(.65, 3) is None
    assert p.high_bid == .65
    assert check(.59, 4) is None
    assert check(.58, 5) == "Trailing stop"


def test_initial_stop_and_time_exit_ignore_stale_prices(at, contract, quote):
    p = position(contract, at)
    assert exit_reason(p, quote.model_copy(update={"bid": .42}), at, Bias()) == "Initial stop"
    p = position(contract, at)
    assert exit_reason(p, quote, at + timedelta(seconds=11), Bias()) is None
    assert exit_reason(p, None, at + timedelta(minutes=10), Bias()) == "Maximum holding time"
    assert exit_reason(p, quote, at, Bias(direction="short")) == "Opposite bias"


def test_guardrails_cannot_resume_or_trade_outside_window(at):
    s = EngineState(paused=False, reconciled=True, connected=True, feed_quality="real")
    assert entry_block(s, at) is None
    s.halted_date = at.date().isoformat()
    assert entry_block(s, at) == "Daily loss halt"
    s.halted_date = None
    s.feed_quality = "indicative"
    assert "Development" in entry_block(s, at)
    assert entry_block(s, at, allow_indicative=True) is None
    assert entry_block(s, at.replace(hour=21), allow_indicative=True) == "Outside entry window"


def test_settings_validation_and_timezone(at):
    with pytest.raises(ValidationError):
        Settings(entry_end="16:00")
    with pytest.raises(ValidationError):
        Settings(initial_stop_pct=float("nan"))
    with pytest.raises(ValidationError):
        Settings(symbol="DIA")
    assert session_times(at, Settings())[0].hour == 9


@pytest.mark.parametrize('distance', [5, 10])
@pytest.mark.parametrize('kind,direction,strike', [('call', 'long', 750), ('put', 'short', 680)])
def test_wider_range_still_requires_affordability_spread_and_freshness(at, contract, quote, distance, kind, direction, strike):
    far = contract.model_copy(update={'strike': strike, 'kind': kind})
    state = EngineState(settings=Settings(max_strike_distance_pct=distance))
    def choose(q=quote):
        return choose_contract([far], {q.symbol: q}, direction=direction, spot=715, at=at, state=state)
    assert choose()
    state.settings.max_strike_distance_pct = 2
    assert choose() is None
    state.settings.max_strike_distance_pct = distance
    assert choose(quote.model_copy(update={'bid': .60, 'ask': .61})) is None
    assert choose(quote.model_copy(update={'bid': .40})) is None
    assert choose(quote.model_copy(update={'timestamp': at-timedelta(seconds=11)})) is None
    assert choose(quote.model_copy(update={'ask_size': 0})) is None
    state.realized = -15
    assert choose() is None  # Remaining daily loss budget still applies.


def test_distance_validation_supports_ten_percent_but_bounds_the_search():
    assert Settings().max_strike_distance_pct == 5
    assert Settings(max_strike_distance_pct=10).max_strike_distance_pct == 10
    for invalid in [0, -1, 10.01, float('nan'), float('inf')]:
        with pytest.raises(ValidationError):
            Settings(max_strike_distance_pct=invalid)


@pytest.mark.parametrize('entries', [50, 500])
def test_unlimited_count_does_not_block_but_loss_and_cooldown_still_do(at, entries):
    state = EngineState(settings=Settings(max_entries_per_day=None), paused=False,
        reconciled=True, connected=True, feed_quality='real', entries_today=entries)
    assert entry_block(state, at) is None
    state.last_entry_at = at
    assert entry_block(state, at) == 'Entry cooldown'
    state.last_entry_at = None
    state.realized = -20
    assert entry_block(state, at) == 'Daily loss limit'
    state.realized = 0
    state.settings.max_entries_per_day = 5
    assert entry_block(state, at) == 'Daily entry count reached'


def test_daily_count_defaults_to_unlimited_and_old_caps_still_load():
    assert Settings().max_entries_per_day is None
    assert Settings(max_entries_per_day=50).max_entries_per_day == 50
    for invalid in [-1, 0, 51]:
        with pytest.raises(ValidationError):
            Settings(max_entries_per_day=invalid)


def test_optional_exit_settings_default_off_for_existing_positions(contract, at):
    raw = position(contract, at).model_dump()
    raw.pop("break_even_active")
    for key in ("exit_buffer_cents", "take_profit_pct", "break_even_activation_pct"):
        raw["settings"].pop(key)
    legacy = Position.model_validate(raw)
    assert not legacy.break_even_active
    assert legacy.settings.exit_buffer_cents == 0
    assert legacy.settings.take_profit_pct is None
    assert legacy.settings.break_even_activation_pct is None


@pytest.mark.parametrize("field,low,high", [("exit_buffer_cents", 0, .05),
                                             ("break_even_activation_pct", 5, 50),
                                             ("take_profit_pct", 5, 200)])
def test_exit_settings_validate_boundaries(field, low, high):
    assert getattr(Settings(**{field: low}), field) == low
    assert getattr(Settings(**{field: high}), field) == high
    for invalid in (low - .001, high + .001):
        with pytest.raises(ValidationError):
            Settings(**{field: invalid})


@pytest.mark.parametrize("bid,tick,buffer,target", [(.29, .01, .01, .28), (.49, .01, 0, .49),
                                                    (.55, .05, .01, .50), (.01, .01, .05, .01)])
def test_sell_buffer_is_subtracted_before_tick_rounding(bid, tick, buffer, target):
    assert buffered_exit_limit(bid, tick, buffer) == target


@pytest.mark.parametrize("ask,bid,tick,buffer,loss", [
    (.50, .49, .01, 0, 8.06),       # First stop tick at or below .425 is .42.
    (.50, .49, .01, .02, 10.06),    # Buffered modeled sale at .40.
    (.501, .50, .05, .02, 15.06),   # Pay up to .55. Stop bid .45, buffered limit .40.
    (.05, .05, .05, .02, 5.06),     # Below the one-tick entry there is no executable bid.
])
def test_entry_risk_uses_executable_ticks_and_fees(at, contract, quote, ask, bid, tick, buffer, loss):
    contract = contract.model_copy(update={"tick": tick})
    quote = quote.model_copy(update={"ask": ask, "bid": bid})
    state = EngineState(settings=Settings(exit_buffer_cents=buffer, daily_loss_limit=loss))
    args = dict(direction="long", spot=715, at=at, state=state)
    assert choose_contract([contract], {contract.symbol: quote}, **args)
    state.realized = -.01
    assert choose_contract([contract], {contract.symbol: quote}, **args) is None


def test_metadata_universe_orders_equidistant_strikes_without_requiring_quotes(at, contract):
    def variant(symbol, strike, **updates):
        return contract.model_copy(update={"symbol": symbol, "strike": strike, **updates})
    contracts = [variant("Z", 714), variant("Far", 750), variant("A", 716), contract,
                 variant("Unknown", 715, known_at=at+timedelta(seconds=1)),
                 variant("Wrong market", 715, underlying="IWM"), variant("Other side", 715, kind="put")]
    result = eligible_contracts(contracts, direction="long", spot=715, at=at,
                                state=EngineState(settings=Settings(max_strike_distance_pct=2)))
    assert [c.symbol for c in result] == [contract.symbol, "A", "Z"]


@pytest.mark.parametrize("flatten,daily,hours,minutes,side,bid,reason", [
    (True, True, 6, 0, "short", .42, "Flatten requested"),
    (False, True, 6, 0, "short", .42, "Daily loss limit"),
    (False, False, 6, 0, "short", .42, "Session cutoff"),
    (False, False, 0, 10, "short", .42, "Maximum holding time"),
    (False, False, 0, 1, "short", .42, "Opposite bias"),
    (False, False, 0, 1, "flat", .42, "Initial stop"),
    (False, False, 0, 1, "flat", .53, "Break-even stop"),
    (False, False, 0, 1, "flat", .60, "Trailing stop"),
    (False, False, 0, 1, "flat", .73, "Take profit"),
])
def test_exit_precedence(at, contract, quote, flatten, daily, hours, minutes, side, bid, reason):
    p = position(contract, at)
    p.settings = Settings(break_even_activation_pct=10, take_profit_pct=10, exit_buffer_cents=.02)
    p.break_even_active = p.trailing_active = True
    p.high_bid = .80
    now = at + timedelta(hours=hours, minutes=minutes)
    quote = quote.model_copy(update={"bid": bid, "ask": bid + .01, "timestamp": now})
    assert exit_reason(p, quote, now, Bias(direction=side), flatten=flatten, daily_halt=daily) == reason


def test_take_profit_uses_fresh_bid_at_configured_gain(at, contract, quote):
    p = position(contract, at)
    p.settings = Settings(take_profit_pct=12)
    q = quote.model_copy(update={"bid": .55, "ask": .60})
    assert exit_reason(p, q, at, Bias()) is None
    q = q.model_copy(update={"bid": .56})
    assert exit_reason(p, q, at+timedelta(seconds=11), Bias()) is None
    assert exit_reason(p, q, at, Bias()) == "Take profit"
    assert exit_reason(position(contract, at), q, at, Bias()) is None


async def test_persisted_break_even_prices_exit_using_position_fees_and_buffer(tmp_path, at, contract, quote):
    from zero_dte.broker import ReplayBroker
    from zero_dte.engine import Engine
    from zero_dte.storage import Store

    broker, store = ReplayBroker(), Store(tmp_path)
    engine = Engine(store, broker)
    p = position(contract, at)
    p.settings = Settings(break_even_activation_pct=16, estimated_fee_per_side=.46, exit_buffer_cents=.02)
    p.entry_fee = .57
    engine.state.position = p
    broker.held[contract.symbol] = 1
    # A stale quote cannot arm either stop. A fresh bid at exactly +16% can.
    q = quote.model_copy(update={"bid": .58, "ask": .59})
    await engine.manage({contract.symbol: q}, at+timedelta(seconds=11))
    assert not p.break_even_active
    now = at + timedelta(seconds=12)
    await engine.manage({contract.symbol: q.model_copy(update={"timestamp": now})}, now)
    assert p.break_even_active and not engine.state.order

    restored = Engine(store, broker)
    assert restored.state.position.break_even_active
    await restored.reconcile()
    # Entry .50 plus $1.03 in round-trip fees ($.0103/share) rounds UP to .52.
    # A .02 buffer moves the protective bid trigger to .54.
    await restored.manage({contract.symbol: q.model_copy(update={"bid": .55, "timestamp": now})}, now)
    assert restored.state.order is None
    await restored.manage({contract.symbol: q.model_copy(update={"bid": .54, "timestamp": now})}, now)
    order = restored.state.order
    assert (order.side, order.reason, order.limit_price) == ("sell", "Break-even stop", .52)
