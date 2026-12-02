"""Paired, observation-time simulation. The only execution adapter is an in-memory ledger."""
from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import cast

from .backtest import ReplayStore, quote_interval_gap
from .broker import ReplayBroker
from .engine import Engine, EntrySetup, MinuteCoordinator
from .feed_recovery import EXIT_QUOTE_POLICY
from .indicator import BiasIndicator
from .models import Bar, Contract, EngineState, Quote, Symbol, money
from .rules import (
    ET,
    choose_contract,
    eligible_contracts,
    entry_alignment,
    entry_block,
    session_close,
    session_times,
)
from .shadow_models import ShadowPacket, ShadowProtocol
from .storage import Store

ARMS = ("5", "8")


@dataclass
class Score:
    """Sufficient statistics for concatenating independent session equity curves."""

    net: float = 0
    peak: float = 0
    low: float = 0
    drawdown: float = 0
    trades: int = 0
    wins: int = 0
    losses: int = 0
    profit: float = 0
    loss: float = 0
    seconds: float = 0
    giveback: float = 0
    skips: int = 0
    busy: int = 0

    def mark(self, net: float):
        self.net = net
        self.peak = max(self.peak, net)
        self.low = min(self.low, net)
        self.drawdown = max(self.drawdown, self.peak - net)

    def closed(self, trade: dict, peak_bid: float):
        pnl = trade["pnl"]
        self.trades += 1
        self.wins += pnl > 0
        self.losses += pnl < 0
        self.profit += max(0, pnl)
        self.loss += max(0, -pnl)
        self.seconds += (datetime.fromisoformat(trade["exit_time"])
                         - datetime.fromisoformat(trade["entry_time"])).total_seconds()
        # Both marked and realized proceeds include the same actual round-trip fees.
        peak_net = (max(peak_bid, trade["exit_price"]) - trade["entry_price"]) * 100 - trade["fees"]
        self.giveback += max(0, peak_net - pnl)

    def append(self, session: Score):
        self.drawdown = max(self.drawdown, session.drawdown, self.peak - (self.net + session.low))
        self.peak = max(self.peak, self.net + session.peak)
        self.low = min(self.low, self.net + session.low)
        self.net += session.net
        for name in ("trades", "wins", "losses", "profit", "loss", "seconds", "giveback", "skips", "busy"):
            setattr(self, name, getattr(self, name) + getattr(session, name))

    def metrics(self, scoreable: bool) -> dict:
        return {
            "trades": self.trades, "skipped_opportunities": self.skips, "busy_qualifying_bars": self.busy,
            "net_pnl": money(self.net) if scoreable else None,
            "max_drawdown": money(self.drawdown) if scoreable else None,
            "payoff_ratio": round((self.profit / self.wins) / (self.loss / self.losses), 4)
                if scoreable and self.wins and self.losses else None,
            "win_rate": round(100 * self.wins / self.trades, 2) if scoreable and self.trades else None,
            "average_hold_seconds": round(self.seconds / self.trades, 2) if scoreable and self.trades else None,
            "average_peak_giveback": money(self.giveback / self.trades) if scoreable and self.trades else None,
        }


@dataclass
class Session:
    day: str
    phase: str
    status: str = "scheduled"
    reasons: set[str] = field(default_factory=set)
    scores: dict[str, Score] = field(default_factory=lambda: {arm: Score() for arm in ARMS})
    minutes: dict[str, set[datetime]] = field(default_factory=lambda: defaultdict(set))

    expected_minutes: int = 0
    enabled_symbols: tuple[str, ...] = ()
    closed_coverage: dict[str, int] | None = None

    def row(self):
        coverage = self.closed_coverage if self.closed_coverage is not None else {
            symbol: len(self.minutes[symbol]) for symbol in self.enabled_symbols}
        return {"coverage": {"expected_per_symbol": self.expected_minutes,
                             "timely_candles": coverage}, "date": self.day, "phase": self.phase, "status": self.status,
                "reasons": sorted(self.reasons),
                "variants": {arm: score.metrics(self.status == "valid") for arm, score in self.scores.items()}}


class ShadowBroker(ReplayBroker):
    state: EngineState

    async def account(self):
        return {"active": True, "options_level": 2, "buying_power": money(200 + self.state.realized)}


class ShadowEngine(Engine):
    """No checkpoint writes, indicator serialization, alerts, or calls to any broker service."""

    score: Score
    peak_bid: float = 0

    def persist(self, *, trade=None, include_indicators=True):
        if trade is not None:
            self.score.closed(trade, self.peak_bid)
            self.peak_bid = 0


class Arm:
    def __init__(self, protocol: ShadowProtocol, key: str):
        broker = ShadowBroker()
        self.engine = ShadowEngine(cast(Store, ReplayStore()), broker)
        self.broker = broker
        s = broker.state = self.engine.state
        s.settings = protocol.baseline.model_copy(deep=True, update={"trailing_distance_pct": float(key)})
        self.engine.indicators = {}
        s.provider = "paired_shadow"
        self.coordinator = MinuteCoordinator(protocol.ranking_window_seconds)
        self.pending: list[EntrySetup] = []
        self.request_sequence = 0

    def open(self, session: Session, key: str, protocol: ShadowProtocol):
        s = self.engine.state
        s.realized = s.day_start_realized = money(protocol.starting_equity - 200)
        s.position = s.order = s.order_contract = s.last_entry_at = s.halted_date = None
        s.flatten_requested = False
        s.session_date = None
        s.entries_today = 0
        s.error = None
        s.paused, s.connected, s.reconciled = False, True, True
        s.feed_quality = "real"
        self.broker.held.clear()
        self.broker.orders.clear()
        self.engine.score = session.scores[key]
        self.engine.peak_bid = 0
        self.pending = []
        self.coordinator = MinuteCoordinator(protocol.ranking_window_seconds)


class PairedShadowRunner:
    def __init__(self, protocol: ShadowProtocol, initial_state: EngineState | dict | None = None,
                 indicators: dict | None = None):
        self.protocol = protocol.model_copy(deep=True)
        self.arms = {key: Arm(self.protocol, key) for key in ARMS}
        self.sessions = {day: Session(day, "initial" if i < 10 else "heldout")
                         for i, day in enumerate(protocol.session_dates)}
        for session in self.sessions.values():
            start, end, _ = self._window(datetime.fromisoformat(session.day).replace(tzinfo=ET))
            session.expected_minutes = max(0, int((end - start).total_seconds() // 60))
            session.enabled_symbols = tuple(protocol.baseline.enabled_symbols)
        self.active: Session | None = None
        self.contracts: dict[Symbol, list[Contract]] = {}
        self.contract_dates: dict[str, str] = {}
        self.quotes: dict[str, Quote] = {}
        self.quote_sequence: dict[str, int] = {}
        self.last_sequence = 0
        self.observed_at: datetime | None = None
        self.elapsed = 0.0
        self.control_seen = False
        self.paused = True
        self.ready = False
        self.quality = ""
        self.config_matches = False
        self.initialized = False
        self.start_flat = False
        self.timing_amended_dates: set[str] = set()
        self.exit_quote_policy_active = False
        self.exit_quote_amended_dates: set[str] = set()
        self.pending_future_quotes: dict[str, tuple[Quote, int]] = {}
        if indicators is not None or initial_state is not None:
            self._seed(indicators or {}, initial_state)

    def amend_ranking(self, seconds: float, at: datetime):
        self.protocol = self.protocol.model_copy(update={"ranking_window_seconds": seconds})
        day = at.astimezone(ET).date().isoformat()
        self.timing_amended_dates.add(day)
        for arm in self.arms.values():
            prior = arm.coordinator
            if self.active:
                for setup in arm.pending + [s for batch in prior.batches.values() for s in batch.setups]:
                    arm.engine.defer_late_setup(setup, at)
            arm.pending = []
            arm.coordinator = MinuteCoordinator(seconds)
            arm.coordinator.closed = prior.closed
        if self.active and self.active.day == day:
            self.active.reasons.add("Entry timing amended during this session; original comparison withheld")

    def amend_exit_quotes(self, at: datetime):
        self.exit_quote_policy_active = True
        day = at.astimezone(ET).date().isoformat()
        self.exit_quote_amended_dates.add(day)
        if self.active and self.active.day == day:
            self.active.reasons.add("Exit quote policy amended during this session; comparison withheld")

    def _seed(self, raw: dict, initial_state: EngineState | dict | None):
        state = initial_state if isinstance(initial_state, EngineState) else EngineState.model_validate(initial_state or {})
        for arm in self.arms.values():
            engine = arm.engine
            for symbol in engine.state.settings.enabled_symbols:
                if symbol in raw:
                    data = raw[symbol]
                else:
                    data = raw if symbol == state.settings.symbol else raw.get("markets", {}).get(symbol, {})
                if not data or not data.get("bars"):
                    continue
                # Captured packet payloads are recursively immutable. Each arm needs
                # its own mutable restoration state for pivot and ATR accumulation.
                data = json.loads(json.dumps(data, allow_nan=False))
                indicator = BiasIndicator.restore(engine.state.settings, data)
                if self.observed_at and indicator.bars[-1].available_at > self.observed_at:
                    raise ValueError("Shadow initializer contains a future candle")
                engine.indicators[symbol] = indicator
                market = engine.market(symbol)
                market.last_bar = indicator.bars[-1]
                market.bias = indicator.current_bias()
        self.initialized = True

    def _control(self, payload: dict):
        raw_state = payload.get("state", {})
        if not self.control_seen:
            self.start_flat = payload.get("flat", not (raw_state.get("position") or raw_state.get("order")))
        if not self.initialized and payload.get("indicators"):
            self._seed(payload["indicators"], raw_state)
        self.control_seen = True
        paused = payload.get("paused", raw_state.get("paused", self.paused))
        reason = payload.get("pause_reason", raw_state.get("pause_reason"))
        # Each arm enforces its own loss ledger; actual Alpaca fills differ.
        self.paused = paused and reason != "Daily loss limit"
        self.ready = payload.get("connected", raw_state.get("connected", self.ready)) and payload.get(
            "reconciled", raw_state.get("reconciled", self.ready))
        self.quality = payload.get("quality", raw_state.get("feed_quality", self.quality))
        settings = payload.get("settings", raw_state.get("settings"))
        if settings is not None:
            self.config_matches = self.protocol.baseline == type(self.protocol.baseline).model_validate(settings)
        if self.active and payload.get("flatten_requested", raw_state.get("flatten_requested", False)):
            for arm in self.arms.values():
                arm.engine.state.flatten_requested = True

    def _controls_for_session(self):
        session = self.active
        if session is None:
            return
        if not self.control_seen or not self.start_flat:
            session.reasons.add("Flat starting ledger and initial control were not verified")
        if not self.config_matches:
            session.reasons.add("Paper settings and frozen baseline differ")
        if self.quality != "real" or not self.ready:
            session.reasons.add("Real market feed or reconciliation unavailable")
        if self.paused:
            session.reasons.add("Paper entries paused during the decision window")
        for arm in self.arms.values():
            s = arm.engine.state
            s.paused = self.paused or not self.config_matches or s.halted_date == session.day
            s.connected, s.reconciled = self.ready, True
            s.feed_quality = self.quality

    def _window(self, at: datetime):
        window = session_times(at, self.protocol.baseline)
        if window is None:
            raise ValueError("Scheduled study day has no exchange session")
        return window

    def _finish(self, session: Session):
        if session.status == "scheduled":
            session.reasons.add("No observations for this scheduled session")
        else:
            start, end, _ = self._window(datetime.fromisoformat(session.day).replace(tzinfo=ET))
            expected = max(0, int((end - start).total_seconds() // 60))
            for symbol in self.protocol.baseline.enabled_symbols:
                if len(session.minutes[symbol]) != expected:
                    session.reasons.add(f"{symbol} decision candles missing, late, or not warmed")
            for arm in self.arms.values():
                s = arm.engine.state
                if s.position or s.order:
                    session.reasons.add("Unresolved shadow exposure at session close")
                if arm.pending or any(b.setups for b in arm.coordinator.batches.values()):
                    session.reasons.add("Incomplete candidate quote coverage")
                arm.pending.clear()
        session.closed_coverage = {symbol: len(session.minutes[symbol])
                                   for symbol in session.enabled_symbols}
        session.status = "incomplete" if session.reasons else "valid"
        session.minutes.clear()
        self.active = None

    def _calendar(self, at: datetime):
        today = at.astimezone(ET).date().isoformat()
        for day, session in self.sessions.items():
            if day > today or session.status not in {"scheduled", "active"}:
                continue
            close = session_close(date.fromisoformat(day))
            if close is None:
                raise ValueError("Scheduled study day has no exchange session")
            if day < today or at >= close:
                self._finish(session)
                continue
            opened = datetime.combine(date.fromisoformat(day), time(9, 30), ET)
            if session.status == "scheduled" and at >= opened:
                self.active = session
                session.status = "active"
                start, end, _ = self._window(opened)
                session.expected_minutes = max(0, int((end - start).total_seconds() // 60))
                session.enabled_symbols = tuple(self.protocol.baseline.enabled_symbols)
                if day in self.exit_quote_amended_dates:
                    session.reasons.add("Exit quote policy amended during this session; comparison withheld")
                if day in self.timing_amended_dates:
                    session.reasons.add("Entry timing amended during this session; original comparison withheld")
                for key, arm in self.arms.items():
                    arm.open(session, key, self.protocol)
                self.contracts = {k: [c for c in values if c.expiration >= opened.date()]
                                  for k, values in self.contracts.items()}
                self.quotes.clear()
                self.quote_sequence.clear()
                self.pending_future_quotes.clear()

    def _eligible(self, arm: Arm, setup: EntrySetup, at: datetime):
        return eligible_contracts(self.contracts.get(setup.bar.symbol, []), direction=setup.direction,
                                  spot=setup.bar.close, at=at, state=arm.engine.state, symbol=setup.bar.symbol)

    def held_contracts(self) -> set[str]:
        result = set()
        if self.active:
            for arm in self.arms.values():
                s = arm.engine.state
                if s.position:
                    result.add(s.position.contract.symbol)
                if s.order:
                    result.add(s.order.symbol)
        return result

    def needed_contracts(self) -> set[str]:
        result = self.held_contracts()
        if self.active and self.observed_at:
            for arm in self.arms.values():
                for setup in arm.pending:
                    result.update(c.symbol for c in self._eligible(arm, setup, self.observed_at))
        return result

    def ordered_needed_contracts(self) -> list[str]:
        held = self.held_contracts()
        distances = {}
        if self.active and self.observed_at:
            for arm in self.arms.values():
                for setup in arm.pending:
                    for contract in self._eligible(arm, setup, self.observed_at):
                        distance = abs(contract.strike / setup.bar.close - 1)
                        distances[contract.symbol] = min(distances.get(contract.symbol, float("inf")), distance)
        return sorted(held) + sorted(self.needed_contracts() - held,
                                     key=lambda symbol: (distances.get(symbol, float("inf")), symbol))

    def _real_book(self, quote: Quote | None, at: datetime, *, for_exit=False) -> bool:
        return bool(quote and quote.quality == "real"
                    and (quote.valid_for_exit if for_exit else quote.valid)
                    and quote.fresh(at, self.protocol.baseline.quote_max_age_seconds))

    def _coverage(self, arm: Arm, setup: EntrySetup, books: dict[str, Quote], at: datetime) -> bool:
        candidates = self._eligible(arm, setup, at)
        chosen = choose_contract(candidates, books, direction=setup.direction, spot=setup.bar.close, at=at,
                                 state=arm.engine.state, symbol=setup.bar.symbol)
        if chosen:
            distance = abs(chosen[0].strike - setup.bar.close)
            candidates = [c for c in candidates if abs(c.strike - setup.bar.close) <= distance + 1e-9]
        known = self.contract_dates.get(setup.bar.symbol) == at.astimezone(ET).date().isoformat()
        return known and all(self._real_book(books.get(c.symbol), at) for c in candidates)

    async def _rank(self, arm: Arm, packet: ShadowPacket):
        engine, s = arm.engine, arm.engine.state
        if self.active is None:
            return
        at = packet.observed_at
        for batch in arm.coordinator.ready(packet.elapsed, s.settings.enabled_symbols, s.settings_revision):
            if batch:
                if arm.pending:
                    self.active.reasons.add("Incomplete candidate quote coverage")
                arm.pending = batch
                arm.request_sequence = packet.sequence
        if arm.coordinator.retry_late:
            for setup in arm.coordinator.late_setups:
                engine.defer_late_setup(setup, at)
        arm.coordinator.late_setups.clear()
        arm.coordinator.late.clear()
        if not arm.pending:
            return
        if any((at - setup.bar.available_at).total_seconds() > 30 for setup in arm.pending):
            self.active.reasons.add("Incomplete candidate quote coverage")
            arm.pending = []
            return
        books = {symbol: quote for symbol, quote in self.quotes.items()
                 if self.quote_sequence[symbol] > arm.request_sequence}
        if not all(self._coverage(arm, setup, books, at) for setup in arm.pending):
            return
        setups, arm.pending = arm.pending, []
        await engine.enter_setups(setups, at, self.contracts, books)

    async def _bars(self, packet: ShadowPacket):
        symbol = packet.payload["symbol"]
        at = packet.observed_at
        completed = []
        for value in packet.payload["bars"]:
            bar = Bar.model_validate(value)
            if bar.symbol != symbol:
                raise ValueError("Shadow bar symbol disagrees with the observation")
            if bar.available_at <= at:
                completed.append(bar)
        if symbol not in self.protocol.baseline.enabled_symbols:
            return
        window = self._window(at) if self.active else None
        for index, bar in enumerate(completed):
            entries = (self.active is not None and index == len(completed) - 1 and
                       packet.payload.get("entries", True) and bar.timestamp.astimezone(ET).date()
                       == at.astimezone(ET).date())
            for arm in self.arms.values():
                engine, s = arm.engine, arm.engine.state
                market = engine.market(symbol)
                prev = market.last_bar
                previous_id = market.entry_signal.id if market.entry_signal else None
                setup = await engine.on_bar(bar, at, [], {}, entries=entries, defer_entry=True)
                if not entries or market.last_bar is prev:
                    continue
                if (self.active is not None and window is not None and market.bias.ready and window[0] <= bar.available_at < window[1]
                    and 0 <= (at - bar.available_at).total_seconds() <= 30):
                    self.active.minutes[symbol].add(bar.available_at)
                if ((s.position or s.order) and market.previous_qualifying and market.entry_signal
                        and window is not None and window[0] <= at < window[1] and (at - bar.available_at).total_seconds() <= 30):
                    engine.score.busy += 1
                    # Test all other entry gates against an otherwise identical unoccupied lane.
                    idle = s.model_copy(update={"order": None, "position": None})
                    aligned = (not (s.settings.require_alignment or s.settings.require_session_pivots)
                               or entry_alignment(market.bias, bar, s.settings).status == "aligned")
                    if (market.entry_signal.id != previous_id and not entry_block(idle, at)
                            and aligned and s.day_pnl > -s.settings.daily_loss_limit):
                        engine.score.skips += 1
                expires = (packet.elapsed + max(0, 30 - (at - bar.available_at).total_seconds())
                           if arm.coordinator.retry_late else None)
                arm.coordinator.offer(bar, setup, s.settings_revision,
                    packet.payload.get("arrival_elapsed", packet.elapsed), expires_at=expires)

    def _contracts(self, packet: ShadowPacket):
        symbol = packet.payload["symbol"]
        if symbol not in self.protocol.baseline.enabled_symbols:
            return
        found = []
        for raw in packet.payload["contracts"]:
            c = Contract.model_validate(raw)
            if c.underlying != symbol or c.symbol[:-15] != symbol:
                raise ValueError("Shadow contract underlying disagrees with the observation")
            if c.known_at and c.known_at > packet.observed_at:
                raise ValueError("Shadow contract metadata is future-dated")
            found.append(c if c.known_at else c.model_copy(update={"known_at": packet.observed_at}))
        self.contracts[symbol] = found
        self.contract_dates[symbol] = packet.observed_at.astimezone(ET).date().isoformat()

    def _quotes(self, packet: ShadowPacket) -> dict[str, Quote]:
        updates = {}
        for symbol, raw in packet.payload["quotes"].items():
            q = Quote.model_validate(raw)
            if q.symbol != symbol:
                raise ValueError("Shadow quote symbol disagrees with its observation")
            # Never replace a newer book with an older update. Historical policy
            # discards future observations; the amended policy defers bounded real
            # observations until their original source time, without early use.
            if q.timestamp > packet.observed_at:
                ahead = (q.timestamp - packet.observed_at).total_seconds()
                if (self.exit_quote_policy_active and q.quality == "real"
                        and ahead <= EXIT_QUOTE_POLICY["real_quote_future_wait_seconds"]
                        and (symbol not in self.pending_future_quotes
                             or q.timestamp >= self.pending_future_quotes[symbol][0].timestamp)):
                    self.pending_future_quotes[symbol] = (q, packet.sequence)
                continue
            if symbol in self.quotes and q.timestamp < self.quotes[symbol].timestamp:
                continue
            self.quotes[symbol] = updates[symbol] = q
            self.quote_sequence[symbol] = packet.sequence
        return updates

    def _promote_quotes(self, at: datetime) -> dict[str, Quote]:
        updates = {}
        for symbol, (quote, sequence) in list(self.pending_future_quotes.items()):
            if quote.timestamp <= at:
                del self.pending_future_quotes[symbol]
                if symbol not in self.quotes or quote.timestamp >= self.quotes[symbol].timestamp:
                    self.quotes[symbol] = updates[symbol] = quote
                    self.quote_sequence[symbol] = sequence
        return updates

    def _held_quote_coverage(self, at: datetime):
        if self.active:
            for arm in self.arms.values():
                state = arm.engine.state
                symbol = state.position.contract.symbol if state.position else state.order.symbol if state.order else None
                for_exit = not (state.order and state.order.side == "buy")
                if symbol and not self._real_book(self.quotes.get(symbol), at, for_exit=for_exit):
                    self.active.reasons.add("Held contract or working order lacked a fresh executable quote")

    def _held_interval_coverage(self, at: datetime):
        if self.active:
            for arm in self.arms.values():
                state = arm.engine.state
                symbol = state.position.contract.symbol if state.position else state.order.symbol if state.order else None
                settings = state.position.settings if state.position else state.settings
                if symbol and quote_interval_gap(self.quotes.get(symbol), self.observed_at, at,
                    settings.quote_max_age_seconds, for_exit=not (state.order and state.order.side == "buy")):
                    self.active.reasons.add("Held contract or working order lacked a fresh executable quote")

    async def _manage(self, arm: Arm, packet: ShadowPacket, updates: dict[str, Quote]):
        at = packet.observed_at
        engine, s = arm.engine, arm.engine.state
        order = s.order
        if order and (quote := updates.get(order.symbol)) and self._real_book(quote, at, for_exit=order.side == "sell"):
            limit_at = order.created_at + timedelta(milliseconds=self.protocol.latency_ms)
            working = arm.broker.orders.get(order.client_id)
            if working and not working.terminal and at >= limit_at and quote.timestamp >= limit_at:
                fill = quote.ask if order.side == "buy" else quote.bid
                marketable = fill <= order.limit_price + 1e-9 if order.side == "buy" else fill >= order.limit_price - 1e-9
                if marketable:
                    arm.broker.fill(order.client_id, fill, at)
        asset = s.position.contract.symbol if s.position else (order.symbol if order else None)
        book = self.quotes.get(asset) if asset is not None else None
        valid = self._real_book(book, at, for_exit=bool(s.position or (order and order.side == "sell")))
        if asset and book and valid:
            if s.position or (order and arm.broker.orders[order.client_id].filled_qty):
                engine.peak_bid = max(engine.peak_bid, book.bid)
        await engine.manage({asset: book} if valid and asset is not None and book is not None else {}, at)
        engine.score.mark(money(s.equity - self.protocol.starting_equity))
        if len(arm.broker.orders) > 64:
            arm.broker.orders = {key: o for key, o in arm.broker.orders.items()
                                 if not o.terminal or (s.order and key == s.order.client_id)}

    async def consume(self, packet: ShadowPacket):
        if packet.run_id != self.protocol.id:
            raise ValueError("Shadow packet belongs to a different run")
        if packet.sequence <= self.last_sequence:
            return
        at = packet.observed_at
        if self.observed_at and at < self.observed_at:
            raise ValueError("Shadow observation clock regressed")
        self._held_interval_coverage(at)
        gap = packet.sequence != self.last_sequence + 1 or packet.elapsed < self.elapsed
        self._calendar(at)
        self.observed_at, self.last_sequence, self.elapsed = at, packet.sequence, packet.elapsed
        if self.active:
            if gap:
                self.active.reasons.add("Recorder sequence or elapsed clock gap")
            if packet.kind == "gap":
                self.active.reasons.add("Recorder gap: " + str(packet.payload.get("reason", "missing observations"))[:160])
            if not self.exit_quote_policy_active:
                self._held_quote_coverage(at)
        if packet.kind == "control":
            self._control(packet.payload)
        if self.active:
            window = self._window(at)
            if window[0] <= at < window[1] or self.held_contracts():
                self._controls_for_session()
        updates = self._promote_quotes(at)
        if packet.kind == "contracts":
            self._contracts(packet)
        elif packet.kind == "quotes":
            updates.update(self._quotes(packet))
        elif packet.kind == "bars":
            await self._bars(packet)
        if self.active:
            if self.exit_quote_policy_active:
                self._held_quote_coverage(at)
            for arm in self.arms.values():
                await self._manage(arm, packet, updates)
                await self._rank(arm, packet)
            if len(self.needed_contracts()) > 256:
                self.active.reasons.add("Quote demand exceeds capture budget")

    def snapshot(self) -> dict:
        rows = [s.row() for s in self.sessions.values()]
        valid = [s for s in self.sessions.values() if s.status == "valid"]
        heldout = [s for s in valid if s.phase == "heldout"]

        def aggregate(group):
            result = {key: Score() for key in ARMS}
            for session in group:
                for key in ARMS:
                    result[key].append(session.scores[key])
            return result

        all_scores, held_scores = aggregate(valid), aggregate(heldout)
        closed = sum(s.status in {"valid", "incomplete"} for s in self.sessions.values())
        held_complete = len(heldout) == 10
        return {
            "schema_version": 1, "run_id": self.protocol.id, "capital_model": "independent_sessions",
            "effective_ranking_window_seconds": self.protocol.ranking_window_seconds,
            "status": "complete" if closed == 20 else "running" if closed or self.active else "scheduled",
            "last_sequence": self.last_sequence, "observed_at": self.observed_at.isoformat() if self.observed_at else None,
            "sessions_closed": closed, "valid_pairs": len(valid), "sessions": rows,
            "current_session": self.active.row() if self.active else None,
            "variants": {key: score.metrics(bool(valid)) for key, score in all_scores.items()},
            "held_contracts": sorted(self.held_contracts()), "needed_contracts": sorted(self.needed_contracts()),
            "heldout": {"valid_pairs": len(heldout), "required_pairs": 10,
                        "mean_paired_net_pnl": round((held_scores["8"].net - held_scores["5"].net) / 10, 4)
                            if held_complete else None,
                        "no_worse_max_drawdown": money(held_scores["8"].drawdown) <= money(held_scores["5"].drawdown)
                            if held_complete else None},
        }
