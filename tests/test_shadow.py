from datetime import datetime, timedelta
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from zero_dte.models import Bias, Contract, Quote, Settings
from zero_dte.rules import ET, session_close
from zero_dte.shadow import PairedShadowRunner, Score
from zero_dte.shadow_models import ShadowPacket, ShadowProtocol

from .conftest import candle


@pytest.fixture
def study():
    opened = datetime(2026, 11, 19, 9, 30, tzinfo=ET)
    day = opened.date()
    days = []
    while len(days) < 20:
        if session_close(day):
            days.append(day.isoformat())
        day += timedelta(days=1)
    config = Settings(trailing_distance_pct=5, entry_start="09:35", entry_end="09:36",
                      cooldown_minutes=0, require_alignment=False, entry_preset="confirmed_transition")
    return ShadowProtocol(id="paper-study", baseline=config, created_at=opened-timedelta(days=1),
                          starting_equity=249.68, session_dates=days, ranking_window_seconds=.75)


class Feed:
    def __init__(self, study):
        self.runner = PairedShadowRunner(study)
        self.start = datetime.fromisoformat(study.session_dates[0]).replace(tzinfo=ET, hour=9, minute=35)
        self.symbol = "SPY261119C00715000"
        self.packets = []

    async def emit(self, seconds, kind, payload):
        p = ShadowPacket(run_id=self.runner.protocol.id, sequence=len(self.packets)+1,
            observed_at=self.start+timedelta(seconds=seconds), elapsed=seconds+600, kind=kind, payload=payload)
        self.packets.append(p)
        await self.runner.consume(p)
        return p

    async def open(self):
        await self.emit(-300, "control", dict(settings=self.runner.protocol.baseline.model_dump(), flat=True,
                                             paused=False, quality="real", connected=True, reconciled=True))
        c = Contract(symbol=self.symbol, expiration=self.start.date(), strike=715, kind="call")
        await self.emit(-2, "contracts", {"symbol": "SPY", "contracts": [c.model_dump(mode="json")]})
        self.bias("long")

    def bias(self, direction):
        for arm in self.runner.arms.values():
            arm.engine.indicator.update = Mock(return_value=Bias(direction=direction, conviction=4, ready=True))

    async def bar(self, seconds=0):
        bar = candle(self.start+timedelta(seconds=seconds)-timedelta(minutes=1))
        return await self.emit(seconds, "bars", {"symbol": "SPY", "bars": [bar.model_dump(mode="json")]})

    async def quote(self, seconds, bid, ask, *, age=0, size=1, quality="real"):
        q = Quote(symbol=self.symbol, timestamp=self.start+timedelta(seconds=seconds-age), bid=bid,
                  ask=ask, bid_size=size, ask_size=size, quality=quality)
        return await self.emit(seconds, "quotes", {"quotes": {self.symbol: q.model_dump(mode="json")}})

    async def complete_trades(self):
        await self.open()
        await self.bar()
        await self.quote(.1, .49, .50)
        await self.quote(.36, .49, .50)
        await self.quote(1, .60, .61)
        await self.quote(2, .57, .58)
        await self.quote(2.3, .57, .58)
        await self.quote(3, .55, .56)
        await self.quote(3.3, .55, .56)


async def test_live_setup_separate_ledgers_5_and_8_exits_and_fees(study):
    feed = Feed(study)
    await feed.open()
    await feed.quote(-.5, .49, .50)
    await feed.bar()
    assert feed.runner.needed_contracts() == {feed.symbol}
    arms = feed.runner.arms
    assert all(not arm.engine.state.order for arm in arms.values())
    await feed.quote(.1, .49, .50)
    assert all(arm.engine.state.order.side == "buy" for arm in arms.values())
    # A tick, a too-early book, a cached exchange timestamp, and an unmarketable book cannot fill.
    await feed.quote(.2, .49, .50)
    await feed.emit(.36, "tick", {})
    await feed.quote(.4, .49, .50, age=.2)
    await feed.quote(.5, .50, .51)
    assert all(arm.engine.state.position is None for arm in arms.values())
    await feed.quote(.6, .49, .50)
    assert all(arm.engine.state.position.entry_price == .50 for arm in arms.values())
    assert arms["5"].engine.state.position is not arms["8"].engine.state.position
    await feed.quote(1, .60, .61)
    await feed.quote(2, .57, .58)
    assert arms["5"].engine.state.order.reason == "Trailing stop"
    assert arms["8"].engine.state.order is None
    await feed.quote(2.3, .57, .58)
    assert arms["5"].engine.state.position is None
    assert feed.runner.held_contracts() == {feed.symbol}
    await feed.quote(3, .55, .56)
    await feed.quote(3.3, .55, .56)
    assert not feed.runner.needed_contracts()
    assert feed.runner.snapshot()["current_session"]["variants"]["5"]["net_pnl"] is None
    await feed.emit(7*3600, "tick", {})
    result = feed.runner.snapshot()
    assert result["sessions"][0]["reasons"] == []
    assert result["valid_pairs"] == 1 and result["variants"]["5"]["trades"] == 1
    assert result["variants"]["5"]["net_pnl"] == 6.94
    assert result["variants"]["8"]["net_pnl"] == 4.94
    assert result["variants"]["5"]["average_peak_giveback"] == 3
    assert result["variants"]["8"]["average_peak_giveback"] == 5
    assert result["variants"]["5"]["average_hold_seconds"] == 1.7
    assert result["variants"]["8"]["win_rate"] == 100
    assert result["variants"]["8"]["payoff_ratio"] is None


@pytest.mark.parametrize("problem", ["gap", "stale", "zero_size", "open_at_close", "future", "indicative"])
async def test_missing_coverage_suppresses_both_arms(study, problem):
    feed = Feed(study)
    await feed.open()
    await feed.bar()
    await feed.quote(.1, .49, .50)
    if problem == "gap":
        await feed.emit(.2, "gap", {"reason": "queue overflow"})
    if problem == "stale":
        await feed.quote(11, .49, .5)
    elif problem in {"zero_size", "future", "indicative"}:
        await feed.quote(.4, .49, .50, size=0 if problem == "zero_size" else 1,
                         age=-1 if problem == "future" else 0,
                         quality="indicative" if problem == "indicative" else "real")
        assert all(arm.engine.state.position is None for arm in feed.runner.arms.values())
    else:
        await feed.quote(.4, .49, .50)
    await feed.emit(7*3600, "tick", {})
    result = feed.runner.snapshot()
    assert result["sessions"][0]["status"] == "incomplete"
    assert result["variants"]["5"]["net_pnl"] is None
    assert result["heldout"]["mean_paired_net_pnl"] is None


async def test_missing_candidates_no_unobserved_fill_or_entry(study):
    feed = Feed(study)
    await feed.open()
    await feed.bar()
    await feed.emit(31, "tick", {})
    assert not feed.runner.needed_contracts()
    assert "Incomplete candidate quote coverage" in feed.runner.snapshot()["current_session"]["reasons"]
    assert all(not arm.engine.state.order for arm in feed.runner.arms.values())


async def test_session_reset_and_no_replacement_of_missing_dates(study):
    feed = Feed(study)
    await feed.complete_trades()
    day2_open = datetime.fromisoformat(study.session_dates[1]).replace(tzinfo=ET, hour=9, minute=30)
    await feed.emit((day2_open-feed.start).total_seconds(), "tick", {})
    assert feed.runner.snapshot()["valid_pairs"] == 1
    for arm in feed.runner.arms.values():
        s = arm.engine.state
        assert s.equity == study.starting_equity and not s.position and not s.order
        assert s.last_bar is not None and s.entries_today == 0
    last_close = session_close(datetime.fromisoformat(study.session_dates[-1]).date())
    await feed.emit((last_close-feed.start).total_seconds(), "tick", {})
    result = feed.runner.snapshot()
    assert result["status"] == "complete" and result["sessions_closed"] == 20
    assert result["valid_pairs"] == 1 and result["heldout"]["mean_paired_net_pnl"] is None


async def test_packet_replay_is_idempotent_and_baseline_isolated(study):
    feed = Feed(study)
    await feed.open()
    packet = await feed.bar()
    await feed.runner.consume(packet)
    assert feed.runner.snapshot()["last_sequence"] == 3
    assert all(len(arm.engine.market("SPY").bars) == 1 for arm in feed.runner.arms.values())
    with pytest.raises(ValueError, match="different run"):
        await feed.runner.consume(packet.model_copy(update={"run_id": "wrong"}))
    assert study.baseline.trailing_distance_pct == 5
    config = study.baseline.model_copy(update={"break_even_activation_pct": 10})
    with pytest.raises(ValidationError):
        ShadowProtocol.model_validate({**study.model_dump(), "baseline": config})


async def test_three_symbol_arrivals_rank_together_and_share_one_position(study):
    config = study.baseline.model_copy(update={"enabled_symbols": ("SPY", "QQQ", "IWM")})
    feed = Feed(study.model_copy(update={"baseline": config}))
    await feed.open()
    contracts = {"SPY": feed.symbol, "QQQ": "QQQ261119C00500000", "IWM": "IWM261119C00200000"}
    spots = {"SPY": 715, "QQQ": 500, "IWM": 200}
    for symbol in ("QQQ", "IWM"):
        c = Contract(symbol=contracts[symbol], underlying=symbol, expiration=feed.start.date(),
                     strike=spots[symbol], kind="call")
        await feed.emit(-1, "contracts", {"symbol": symbol, "contracts": [c.model_dump(mode="json")]})
        for arm in feed.runner.arms.values():
            arm.engine.indicator_for(symbol).update = Mock(return_value=Bias(direction="long", conviction=4, ready=True))
    await feed.bar()
    bar = candle(feed.start-timedelta(minutes=1), close=500, symbol="QQQ")
    await feed.emit(.1, "bars", {"symbol": "QQQ", "bars": [bar.model_dump(mode="json")]})
    assert not feed.runner.needed_contracts()  # Wait for third ticker or the deadline.
    await feed.emit(.8, "tick", {})
    assert feed.runner.needed_contracts() == {contracts["SPY"], contracts["QQQ"]}
    quotes = {occ: Quote(symbol=occ, timestamp=feed.start+timedelta(seconds=.9),
                        bid=.48 if ticker == "SPY" else .49, ask=.5, bid_size=10, ask_size=10).model_dump(mode="json")
              for ticker, occ in contracts.items()}
    await feed.emit(.9, "quotes", {"quotes": quotes})
    assert all(arm.engine.state.order.symbol == contracts["QQQ"] for arm in feed.runner.arms.values())
    late = candle(feed.start-timedelta(minutes=1), close=200, symbol="IWM")
    await feed.emit(1, "bars", {"symbol": "IWM", "bars": [late.model_dump(mode="json")]})
    for q in quotes.values():
        q["timestamp"] = (feed.start+timedelta(seconds=1.2)).isoformat()
    await feed.emit(1.2, "quotes", {"quotes": quotes})
    for arm in feed.runner.arms.values():
        assert arm.broker.held == {contracts["QQQ"]: 1}
        assert arm.engine.state.entries_today == 1


async def test_known_empty_universe_is_a_valid_no_trade_session(study):
    feed = Feed(study)
    await feed.open()
    await feed.emit(-1, "contracts", {"symbol": "SPY", "contracts": []})
    await feed.bar()
    await feed.emit(7*3600, "tick", {})
    result = feed.runner.snapshot()
    assert result["valid_pairs"] == 1
    assert result["variants"]["5"]["trades"] == 0
    assert result["variants"]["5"]["net_pnl"] == 0


async def test_actual_daily_halt_does_not_override_independent_shadow_risk(study):
    feed = Feed(study)
    await feed.open()
    feed.runner.arms["5"].engine.state.realized -= 21
    await feed.emit(0, "control", {"paused": True, "pause_reason": "Daily loss limit"})
    assert not feed.runner.paused
    assert feed.runner.arms["5"].engine.state.paused
    assert not feed.runner.arms["8"].engine.state.paused
    assert not any("Paper entries paused" in s for s in feed.runner.active.reasons)
    await feed.emit(1, "control", {"paused": True, "pause_reason": "Operator pause"})
    assert all(arm.engine.state.paused for arm in feed.runner.arms.values())
    assert any("Paper entries paused" in s for s in feed.runner.active.reasons)


def test_aggregate_equity_drawdown_hold_payoff_and_wins():
    first, second = Score(), Score()
    for net in (5, 2, 8, 6):
        first.mark(net)
    for net in (-5, 1):
        second.mark(net)
    first.wins, first.trades, first.profit, first.seconds = 1, 1, 6, 20
    second.losses, second.trades, second.loss, second.seconds = 1, 1, 2, 40
    total = Score()
    total.append(first)
    total.append(second)
    assert total.metrics(True) == {"net_pnl": 7, "max_drawdown": 7, "payoff_ratio": 3,
        "win_rate": 50, "average_hold_seconds": 30, "average_peak_giveback": 0,
        "trades": 2, "skipped_opportunities": 0, "busy_qualifying_bars": 0}


async def test_frozen_control_seed_restores_independent_mutable_indicator_state(study):
    import json
    import math

    from zero_dte.indicator import BiasIndicator

    feed = Feed(study)
    seed = BiasIndicator(study.baseline)
    start = feed.start - timedelta(minutes=85)
    for i in range(80):
        seed.update(candle(start + timedelta(minutes=i), close=715 + math.sin(i / 3)))
    raw = json.loads(json.dumps(seed.dump()))
    expected = BiasIndicator.restore(study.baseline, json.loads(json.dumps(raw)))
    packet = await feed.emit(-300, "control", {
        "settings": study.baseline.model_dump(mode="json"), "flat": True,
        "paused": False, "connected": True, "reconciled": True, "quality": "real",
        "indicators": {"SPY": raw},
    })
    assert isinstance(packet.payload["indicators"]["SPY"]["lows"], tuple)
    left, right = [arm.engine.indicator_for("SPY") for arm in feed.runner.arms.values()]
    for name in ("highs", "lows", "tr_seed", "session_highs", "session_lows"):
        assert isinstance(getattr(left, name), list)
        assert getattr(left, name) is not getattr(right, name)
    for i in range(30):
        bar = candle(feed.start - timedelta(minutes=5) + timedelta(minutes=i),
                     close=715 + math.sin((80 + i) / 3))
        expected.update(bar)
        await feed.emit(-240 + 60*i, "bars", {
            "symbol": "SPY", "bars": [bar.model_dump(mode="json")], "entries": False,
        })
    assert left.dump() == expected.dump()
    assert right.dump() == expected.dump()
    assert raw == json.loads(json.dumps(packet.payload["indicators"]["SPY"]))
