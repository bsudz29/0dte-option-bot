from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from time import monotonic
from types import SimpleNamespace
from typing import Literal, cast

import httpx

from .alerts import WebhookAlerts
from .broker import Broker, definitive_refusal
from .diagnostic_events import DiagnosticEvents
from .feed_recovery import failure_category, probe_backup_feed, read_exit_quotes
from .greeks import estimate_greeks
from .indicator import BiasIndicator
from .models import (
    AlertStatus,
    Bar,
    Bias,
    ChartIndicatorPoint,
    Contract,
    EntryResearch,
    EntrySignal,
    FormingCandle,
    MarketState,
    NotificationEvent,
    Order,
    Position,
    Quote,
    Settings,
    SpotQuote,
    Symbol,
    money,
    now_utc,
    tick_price,
)
from .rules import (
    ET,
    buffered_exit_limit,
    eligible_contracts,
    entry_alignment,
    entry_block,
    evaluate_contracts,
    exit_reason,
    qualifying,
    session_close,
)
from .shadow_live import LiveShadowTap
from .storage import EntryCommandPending, Store
from .timing import MAX_SETUP_AGE_SECONDS, RANKING_WINDOW_SECONDS, bar_poll_bucket

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class EntrySetup:
    bar: Bar
    signal_id: str
    conviction: int
    direction: str
    config_version: int


@dataclass(frozen=True)
class EntryCandidate:
    setup: EntrySetup
    contract: Contract
    quote: Quote
    research: EntryResearch | None = None

    @property
    def rank(self):
        q = self.quote
        return (-self.setup.conviction, (q.ask - q.bid) / ((q.ask + q.bid) / 2),
                self.setup.bar.symbol, self.contract.symbol)


@dataclass
class MinuteBatch:
    deadline: float
    revision: int
    received: set[Symbol] = field(default_factory=set)
    setups: list[EntrySetup] = field(default_factory=list)
    arrivals: dict[Symbol, float] = field(default_factory=dict)


class MinuteCoordinator:
    """Rank available markets together within a bounded observation-time window."""

    def __init__(self, window_seconds: float = RANKING_WINDOW_SECONDS):
        self.window_seconds = window_seconds
        self.batches: dict[datetime, MinuteBatch] = {}
        self.closed: datetime | None = None
        self.late: set[Symbol] = set()
        self.late_setups: list[EntrySetup] = []
        self.retry_late = window_seconds != .75

    def offer(self, bar: Bar, setup: EntrySetup | None, revision: int, now: float,
              *, expires_at: float | None = None) -> bool:
        if self.closed is not None and bar.timestamp <= self.closed:
            if setup is not None:
                self.late_setups.append(setup)
            return False
        deadline = min(now + self.window_seconds, expires_at) if expires_at is not None else now + self.window_seconds
        batch = self.batches.get(bar.timestamp)
        if batch is None or batch.revision != revision:
            batch = self.batches[bar.timestamp] = MinuteBatch(deadline, revision)
        else:
            # Tasks are inspected in watchlist order, not necessarily arrival order.
            batch.deadline = min(batch.deadline, deadline)
            excluded: set[Symbol] = {s for s, arrival in batch.arrivals.items() if arrival > batch.deadline}
            self.late.update(excluded)
            self.late_setups.extend(s for s in batch.setups if s.bar.symbol in excluded)
            batch.received -= excluded
            batch.setups = [s for s in batch.setups if s.bar.symbol not in excluded]
        if now > batch.deadline:
            self.late.add(bar.symbol)
            if setup is not None:
                self.late_setups.append(setup)
            return False
        if bar.symbol not in batch.received:
            batch.received.add(bar.symbol)
            batch.arrivals[bar.symbol] = now
            if setup is not None:
                batch.setups.append(setup)
        return True

    def ready(self, now: float, enabled: list[Symbol], revision: int) -> list[list[EntrySetup]]:
        result = []
        for minute, batch in sorted(list(self.batches.items())):
            if batch.revision != revision or (self.closed is not None and minute <= self.closed):
                del self.batches[minute]
            elif now >= batch.deadline or set(enabled) <= batch.received:
                self.closed = minute
                del self.batches[minute]
                result.append(batch.setups)
        return result

    def sleep_seconds(self, now: float) -> float:
        if not self.batches:
            return 1.0
        return min(1.0, max(.01, min(b.deadline for b in self.batches.values()) - now))


class Engine:
    def __init__(self, store: Store, broker: Broker, *, allow_indicative: bool = False,
                 alerts: WebhookAlerts | None = None, diagnostic_events: DiagnosticEvents | None = None,
                 stop: asyncio.Event | None = None):
        self._indicators_dirty = True
        self.store, self.broker = store, broker
        self.alerts = alerts
        self.diagnostic_events = diagnostic_events
        self._pending_trade: dict | None = None
        self.stop = stop
        self.confirmed_broker_flat = False
        self.retry_verified = None
        self.retry_verified_at = 0.0
        self.retry_needs_reconcile = False
        self.state, raw = store.load()
        self.confirmed_broker_flat = bool(self.state.position and self.state.position.broker_flat_confirmed)
        self.state.alert_status = AlertStatus()
        self.state.entry_diagnostics_health = {"queued": 0, "failed": 0, "dropped": 0}
        self.refresh_alert_status()
        self.indicators = {
            self.state.settings.symbol: BiasIndicator.restore(self.state.settings, raw),
            **{symbol: BiasIndicator.restore(self.state.settings, data)
               for symbol, data in raw.get("markets", {}).items()},
        }
        for market in [self.state, *self.state.markets.values()]:
            market.market_connected = False
            market.live_quote = None
            market.forming_candle = None
        self.allow_indicative = allow_indicative
        self.state.reconciled = False
        self.state.connected = False
        self.state.live_quote = None
        self.state.forming_candle = None
        for symbol, indicator in self.indicators.items():
            if indicator.bars:
                self.market(symbol).bias = indicator.current_bias()
        if self.state.entry_policy_version == 0:
            self.state.entry_policy_version = 1
            self.state.config_version += 1
            self.state.settings_revision += 1
            self.state.previous_qualifying = False
            self.persist(include_indicators=False)
            self.record_diagnostic("entry_policy_updated", {
                "config_version": self.state.config_version,
                "require_alignment": self.state.settings.require_alignment,
                "reason": "Separate aligned-entry filter; original Pine scoring preserved",
            })

    @property
    def indicator(self) -> BiasIndicator:
        return self.indicator_for(self.state.settings.symbol)

    @indicator.setter
    def indicator(self, indicator: BiasIndicator):
        self.indicators[self.state.settings.symbol] = indicator
        self._indicators_dirty = True

    def indicator_for(self, symbol: Symbol) -> BiasIndicator:
        if symbol not in self.indicators:
            self.indicators[symbol] = BiasIndicator(self.state.settings)
            self._indicators_dirty = True
        return self.indicators[symbol]

    def market(self, symbol: Symbol) -> MarketState:
        if symbol == self.state.settings.symbol:
            return self.state
        if symbol not in self.state.markets:
            self.state.markets[symbol] = MarketState()
        return self.state.markets[symbol]

    def persist(self, *, trade=None, include_indicators=True):
        self.refresh_alert_status()
        if self.diagnostic_events is not None:
            try:
                self.state.entry_diagnostics_health = self.diagnostic_events.snapshot()
            except Exception:
                log.warning("Could not sample entry diagnostics status")
        if trade is not None:
            if self._pending_trade is not None and self._pending_trade["id"] != trade["id"]:
                raise RuntimeError("A prior fill must be saved before another trade")
            self._pending_trade = trade
        raw = None
        if include_indicators or self._indicators_dirty:
            raw = self.indicator.dump()
            raw["markets"] = {symbol: indicator.dump() for symbol, indicator in self.indicators.items()
                              if symbol != self.state.settings.symbol}
        self.store.save(self.state, raw, trade=self._pending_trade)
        if raw is not None:
            self._indicators_dirty = False
        self._pending_trade = None

    def refresh_alert_status(self):
        if isinstance(self.alerts, WebhookAlerts):
            try:
                self.state.alert_status = self.alerts.snapshot()
            except Exception:
                self.state.alert_status = AlertStatus(status="degraded",
                    last_failure_reason="Status unavailable", last_failure_at=now_utc())
                log.warning("Could not sample webhook status")

    def notify(self, message: str):
        if self.alerts is not None:
            try:
                self.alerts.enqueue(message)
            except Exception:
                log.warning("Could not enqueue webhook alert")

    def record_diagnostic(self, kind: str, payload: dict):
        try:
            if self.diagnostic_events is not None:
                self.diagnostic_events.emit(kind, payload)
            else:
                self.store.event(kind, payload)
        except Exception:
            self.diagnostic_failure()
            log.warning("Could not save entry diagnostics")

    def diagnostic_failure(self):
        if self.diagnostic_events is not None:
            self.diagnostic_events.failed += 1
        else:
            self.state.entry_diagnostics_health["failed"] += 1

    def diagnostic_context(self, setup: EntrySetup, at: datetime) -> dict:
        return {"attempt_id": f"{setup.signal_id}:{setup.bar.timestamp.isoformat()}",
                "symbol": setup.bar.symbol, "direction": setup.direction,
                "candle_time": setup.bar.timestamp.isoformat(), "evaluated_at": at.isoformat(),
                "config_version": setup.config_version, "provider": self.state.provider,
                "feed_quality": self.state.feed_quality}

    def entry_decision(self, setup: EntrySetup, at: datetime, stage: str, outcome: str,
                       reason: str, contract_symbol: str | None = None):
        try:
            self.record_diagnostic("entry_decision", {**self.diagnostic_context(setup, at),
                "stage": stage, "outcome": outcome, "reason": reason, "contract_symbol": contract_symbol})
        except Exception:
            self.diagnostic_failure()
            log.warning("Could not build entry diagnostics")

    def evaluate_setup(self, setup: EntrySetup, at: datetime,
                       contracts: list[Contract], quotes: dict[str, Quote]):
        selected, summary = evaluate_contracts(contracts, quotes, direction=setup.direction,
            spot=setup.bar.close, at=at, state=self.state, symbol=setup.bar.symbol)
        try:
            self.record_diagnostic("contract_evaluation", {**self.diagnostic_context(setup, at),
                "stage": "contract_selection", "outcome": "selected" if selected else "rejected",
                "summary": summary.model_dump(mode="json")})
        except Exception:
            self.diagnostic_failure()
            log.warning("Could not build contract diagnostics")
        return selected, summary

    def record_notification(self, identifier: str, kind: Literal["entry_fill", "exit_fill", "daily_halt"], at: datetime, message: str) -> bool:
        if any(event.id == identifier for event in self.state.notification_events):
            return False
        self.state.notification_events = (self.state.notification_events + [NotificationEvent(
            id=identifier, kind=kind, timestamp=at, message=message,
        )])[-100:]
        return True

    def observe_spot(self, quote: SpotQuote, at: datetime):
        """Display-only sampled candle. Never advance indicators or evaluate an entry here."""
        if quote.symbol not in self.state.settings.enabled_symbols:
            return
        s = self.market(quote.symbol)
        age = (at-quote.timestamp).total_seconds()
        if not 0 <= age <= 15:
            s.live_quote_error = "Underlying last trade is stale or future-dated"
            return
        if s.live_quote and quote.timestamp < s.live_quote.timestamp:
            return
        if s.live_quote and quote == s.live_quote:
            s.live_quote_error = None
            return
        s.live_quote, s.live_quote_error = quote, None
        minute = quote.timestamp.replace(second=0, microsecond=0)
        if s.last_bar and minute <= s.last_bar.timestamp:
            return
        candle = s.forming_candle
        if candle and candle.timestamp == minute:
            candle.high, candle.low = max(candle.high, quote.price), min(candle.low, quote.price)
            candle.close, candle.updated_at = quote.price, quote.timestamp
            candle.observations += 1
        else:
            s.forming_candle = FormingCandle(timestamp=minute, open=quote.price, high=quote.price,
                                            low=quote.price, close=quote.price,
                                            updated_at=quote.timestamp)

    def roll_session(self, at: datetime):
        day = at.astimezone(ET).date().isoformat()
        s = self.state
        if day != s.session_date:
            s.session_date = day
            s.entries_today = 0
            s.day_start_realized = s.realized
            for market in [s, *s.markets.values()]:
                market.previous_qualifying = False
                market.entry_signal = None
            if s.halted_date and s.halted_date != day:
                s.halted_date = None
                # Manual pause and unresolved positions survive session changes.
                if s.pause_reason == "Daily loss limit":
                    s.pause_reason = "Daily halt ended; resume to enable entries"

    def broker_token(self):
        s = self.state
        return (s.position.contract.symbol if s.position else None,
                s.position.entry_time if s.position else None,
                s.order.client_id if s.order else None,
                s.order.status if s.order else None, s.realized)

    async def observe_order(self, client_id):
        observed = await self.broker.lookup(client_id)
        if observed and observed.client_id != client_id:
            raise RuntimeError("Broker returned a different client order ID")
        for _ in range(5):
            if observed is None or observed.status != "replaced" or not observed.replaced_by:
                return observed
            replacement = await self.broker.lookup_id(observed.replaced_by)
            if (replacement.symbol != observed.symbol or replacement.side != observed.side
                    or not observed.broker_id or replacement.replaces != observed.broker_id):
                raise RuntimeError("Replacement order identity is inconsistent")
            observed = replacement
        raise RuntimeError("Replacement order chain exceeds safety bound")

    async def observe_broker(self, *, lookup_order=True, include_history=True):
        """Read-only observation; only the engine loop applies the returned snapshot."""
        token = self.broker_token()
        order = self.state.order.model_copy(deep=True) if self.state.order else None
        position = self.state.position.model_copy(deep=True) if self.state.position else None
        observed = await self.observe_order(order.client_id) if order and lookup_order else None
        positions = await self.broker.positions()
        open_orders = await self.broker.open_orders()
        closed = []
        if include_history and position and position.contract.symbol not in positions and not open_orders:
            try:
                async with asyncio.timeout(2):
                    closed = await self.broker.closed_orders(position.contract.symbol, position.entry_time)
            except (httpx.HTTPError, TimeoutError, ValueError):
                # Preserve confirmed-flat exposure evidence even when history is
                # unavailable. The mismatch remains unresolved; no price is guessed.
                closed = []
        return token, observed, positions, open_orders, closed, lookup_order

    async def apply_broker_observation(self, snapshot):
        token, observed, positions, open_orders, closed, lookup_order = snapshot
        if token != self.broker_token():
            return False
        s = self.state
        s.reconciled = False
        self.retry_verified = None
        if s.position:
            symbol = s.position.contract.symbol
            self.confirmed_broker_flat = (positions.get(symbol, 0) == 0
                                         and not any(o.symbol == symbol for o in open_orders))
            s.position.broker_flat_confirmed = self.confirmed_broker_flat
            self.persist(include_indicators=False)
        if s.order and lookup_order:
            if observed:
                if observed.symbol != s.order.symbol or observed.side != s.order.side:
                    raise RuntimeError("Broker order identity mismatch")
                for name in ("reason", "signal_id", "entry_spot", "entry_research", "execution_quote"):
                    setattr(observed, name, getattr(s.order, name))
                s.order = observed
                self.apply_order(observed)
            elif s.order.definitive_refusal:
                s.order.status = "rejected"
                self.apply_order(s.order)
            else:
                self.mark_order_unknown()
                raise RuntimeError(s.pause_reason)
        if s.order and s.order.status in {"stopped", "suspended", "done_for_day", "replaced"}:
            s.paused = True
            raise RuntimeError(f"Broker order {s.order.status}; operator review required")
        expected = {s.position.contract.symbol: 1} if s.position else {}
        if positions != expected:
            p = s.position
            candidates = [o for o in closed if p and o.symbol == p.contract.symbol
                          and o.side == "sell" and o.terminal and o.filled_qty == 1
                          and o.filled_price > 0 and o.updated_at >= p.entry_time]
            if p and not positions and not open_orders and not s.order and len(candidates) == 1:
                imported = candidates[0].model_copy(update={"reason": "External/broker close reconciled"})
                s.paused = True
                s.pause_reason = "Position closed externally and imported; review before resuming"
                self.apply_order(imported)
                self.record_diagnostic("external_close_imported", {
                    "client_id": imported.client_id, "broker_id": imported.broker_id,
                    "fees": "estimated from pinned position settings"})
            else:
                raise RuntimeError("Broker positions differ from the bot ledger; review paper account")
        expected_orders = {s.order.client_id} if s.order and not s.order.terminal else set()
        if {o.client_id for o in open_orders} != expected_orders:
            raise RuntimeError("Untracked broker orders exist; use a dedicated paper account")
        s.reconciled = True
        if s.position and not open_orders:
            self.retry_verified = (s.position.entry_time, s.position.exit_rejections)
            self.retry_verified_at = monotonic()
        if s.error and not s.error.startswith(("Primary exit quotes unavailable", "Exit quote feeds unavailable",
                                              "Closing order rejected")) and not s.error.endswith(
                                                  ": awaiting fresh executable bid; position remains open"):
            s.error = None
        self.persist(include_indicators=False)
        return True

    async def reconcile(self):
        self.state.reconciled = False
        self.retry_verified = None
        async with asyncio.timeout(6):
            return await self.apply_broker_observation(await self.observe_broker())

    def mark_order_unknown(self):
        s = self.state
        if s.order is None:
            return
        s.order.status = "unknown"
        s.order.unknown_since = s.order.unknown_since or now_utc()
        s.paused, s.reconciled = True, False
        self.retry_verified = None
        s.pause_reason = ("Unresolved entry intent; broker reconciliation required" if s.order.side == "buy"
                          else "Unresolved closing intent; broker reconciliation required")
        if s.order.side == "sell" and s.position:
            s.position.closing_reason = s.position.closing_reason or s.order.reason or "Closing intent unresolved"
        self.persist(include_indicators=False)

    async def recover_unknown(self, client_id: str):
        s = self.state
        s.paused = True
        s.pause_reason = "Order recovery; review before resuming"
        self.persist(include_indicators=False)
        if not s.order or s.order.client_id != client_id or s.order.status != "unknown":
            raise ValueError("Recovery requires the current unknown client ID")
        async with asyncio.timeout(6):
            observed = await self.broker.lookup(client_id)
            positions = await self.broker.positions()
            orders = await self.broker.open_orders()
            # A second lookup closes the observation window without ever submitting.
            confirmed = await self.broker.lookup(client_id)
        if observed or confirmed or orders or positions != ({s.position.contract.symbol: 1} if s.position else {}):
            raise ValueError("Broker evidence does not permit clearing this intent")
        self.record_diagnostic("unknown_order_recovered", {"client_id": client_id,
                               "action": "operator verified absence; entries remain paused"})
        s.order, s.order_contract = None, None
        s.reconciled = False
        self.retry_needs_reconcile = True
        self.persist(include_indicators=False)

    def apply_order(self, order: Order):
        s = self.state
        if order.filled_qty == 1:
            if not math.isfinite(order.filled_price) or order.filled_price <= 0:
                raise RuntimeError("Filled order has no valid fill price")
            if order.side == "buy":
                if not s.position:
                    if s.order_contract is None:
                        raise RuntimeError("Entry fill lacks persisted contract metadata")
                    s.position = Position(
                        entry_quote=order.execution_quote,
                        contract=s.order_contract, entry_price=order.filled_price,
                        entry_time=order.updated_at, entry_fee=s.settings.estimated_fee_per_side,
                        settings=s.settings.model_copy(deep=True), config_version=s.config_version,
                        entry_spot=order.entry_spot,
                        entry_research=order.entry_research,
                    )
                    self.confirmed_broker_flat = False
                    s.realized = money(s.realized - s.position.entry_fee)
                    s.entries_today += 1
                    s.last_entry_at = order.updated_at
                    new_fill = True
                else:
                    new_fill = False
                s.order = None
                s.order_contract = None
                message = f"PAPER entry filled: {order.symbol}, 1 contract at ${order.filled_price:.2f}."
                if new_fill:
                    self.record_notification(f"{order.client_id}:entry_fill", "entry_fill", order.updated_at, message)
                self.persist(include_indicators=False)
                if new_fill:
                    self.notify(message)
            elif s.position:
                if order.symbol != s.position.contract.symbol:
                    raise RuntimeError("Closing fill does not match held contract")
                p = s.position
                fee = p.settings.estimated_fee_per_side
                pnl = money((order.filled_price - p.entry_price) * 100 - p.entry_fee - fee)
                s.realized = money(s.realized + (order.filled_price - p.entry_price) * 100 - fee)
                trade = {
                    "id": order.client_id, "symbol": p.contract.symbol, "kind": p.contract.kind,
                    "entry_time": p.entry_time.isoformat(), "exit_time": order.updated_at.isoformat(),
                    "entry_price": p.entry_price, "exit_price": order.filled_price, "qty": 1,
                    "pnl": pnl, "fees": money(p.entry_fee + fee), "reason": order.reason,
                    "broker_order_id": order.broker_id, "fees_basis": "estimated",
                    "config_version": p.config_version, "settings": p.settings.model_dump(),
                    "provider": s.provider, "feed_quality": s.feed_quality,
                    "entry_quote": p.entry_quote.model_dump(mode="json") if p.entry_quote else None,
                    "exit_quote": order.execution_quote.model_dump(mode="json") if order.execution_quote else None,
                    "entry_research": p.entry_research.model_dump(mode="json") if p.entry_research else None,
                }
                s.position, s.order, s.order_contract = None, None, None
                message = (f"PAPER exit filled: {order.symbol} at ${order.filled_price:.2f}; "
                           f"net P&L ${pnl:+.2f}. {order.reason}.")
                self.record_notification(f"{order.client_id}:exit_fill", "exit_fill", order.updated_at, message)
                self.persist(trade=trade, include_indicators=False)
                self.notify(message)
            return
        if order.terminal:
            if order.side == "sell":
                self.retry_verified = None
                self.retry_needs_reconcile = True
            notify_rejection = False
            self.record_diagnostic("order_terminal", order.model_dump(mode="json"))
            if order.side == "buy":
                market = self.market(s.order_contract.underlying) if s.order_contract else None
                signal = market.entry_signal if market else None
                if order.status == "rejected":
                    s.paused, s.pause_reason = True, "Order rejected by broker; operator review required"
                    s.reconciled = False
                    if market:
                        market.skip_reason = s.pause_reason
                        market.previous_qualifying = True
                        if signal:
                            signal.retry_pending = False
                elif (order.status in {"canceled", "expired"} and order.filled_qty == 0
                      and signal and market is not None and signal.id == order.signal_id and signal.attempts < 2):
                    signal.retry_pending = True
                    market.previous_qualifying = False
            elif order.status == "rejected" and s.position:
                p = s.position
                p.closing_reason = p.closing_reason or order.reason
                p.exit_rejections += 1
                self.retry_needs_reconcile = True
                self.retry_verified = None
                p.next_exit_retry_at = max(order.created_at, order.updated_at, s.heartbeat or order.updated_at) + timedelta(
                    seconds=min(15, 2 ** min(p.exit_rejections, 4)))
                s.paused, s.reconciled = True, False
                s.pause_reason = "Closing order rejected; entries paused"
                s.error = "Closing order rejected; broker-checked retry pending"
                if p.exit_rejections == 1:
                    notify_rejection = True
            s.order, s.order_contract = None, None
            self.persist(include_indicators=False)
            if notify_rejection:
                self.notify("PAPER closing order rejected; entries paused, bounded retries active.")

    async def submit_intent(self):
        s = self.state
        order = s.order
        if order is None:
            return False
        if order.side == "buy" and (
            (self.stop is not None and self.stop.is_set())
            or (isinstance(self.store, Store) and self.store.has_pending_commands())
        ):
            # No POST has started for this durable intent: local cancellation is certain.
            market = self.market(s.order_contract.underlying) if s.order_contract else s
            market.skip_reason = (
                "Shutdown in progress; entry deferred" if self.stop is not None and self.stop.is_set()
                else "Operator command pending; entry deferred")
            return False
        try:
            result = await self.broker.submit(order)
            result.reason, result.signal_id = order.reason, order.signal_id
            result.entry_spot = order.entry_spot
            result.entry_research = order.entry_research
            result.execution_quote = order.execution_quote
            s.order = result
            self.apply_order(result)
        except httpx.HTTPStatusError as error:
            # A failed lookup (or a crash during it) cannot prove the POST failed.
            order.status = "unknown"
            order.unknown_since = order.unknown_since or now_utc()
            order.definitive_refusal = definitive_refusal(error)
            order.broker_error = f"Broker HTTP {error.response.status_code} on order submission"
            s.reconciled = False
            self.persist(include_indicators=False)
            if not order.definitive_refusal:
                self.mark_order_unknown()
            try:
                found = await self.broker.lookup(order.client_id)
            except Exception:
                self.mark_order_unknown()
                raise
            if found:
                found.reason, found.signal_id = order.reason, order.signal_id
                found.entry_spot = order.entry_spot
                found.entry_research = order.entry_research
                found.execution_quote = order.execution_quote
                s.order = found
                self.apply_order(found)
            elif order.definitive_refusal:
                order.status = "rejected"
                self.apply_order(order)
            else:
                # A timeout or duplicate-client-ID response may precede lookup visibility.
                raise
        except Exception:
            # A malformed success response is just as ambiguous as a timeout.
            # Keep the durable identity and make operator recovery reachable.
            if s.order is not None and s.order.client_id == order.client_id:
                self.mark_order_unknown()
            raise
        finally:
            self.persist(include_indicators=False)
        return True

    async def place(self, contract: Contract, side: Literal["buy", "sell"], price: float, at: datetime, reason: str,
                    *, signal_id: str | None = None, entry_spot: float | None = None,
                    entry_research: EntryResearch | None = None, execution_quote: Quote | None = None):
        s = self.state
        if s.order:
            raise RuntimeError("Cannot place another order while an order is unresolved")
        original_retry = False
        signal = None
        if side == "buy" and signal_id is not None:
            signal = self.market(contract.underlying).entry_signal
            if signal is None or signal.id != signal_id or signal.attempts >= 2:
                raise ValueError("Entry signal has changed or exhausted its attempt budget")
            signal.attempts += 1
            original_retry = signal.retry_pending
            signal.retry_pending = False
        if side == "sell":
            self.retry_verified = None  # Each approval is consumed by one submission.
        s.order = Order(
            signal_id=signal_id, entry_spot=entry_spot, entry_research=entry_research,
            execution_quote=execution_quote,
            client_id=f"zdt-{uuid.uuid4().hex[:28]}", symbol=contract.symbol, side=side,
            limit_price=tick_price(price, contract.tick, buy=side == "buy"),
            created_at=at, updated_at=at, reason=reason,
        )
        s.order_contract = contract
        try:
            self.persist(include_indicators=False)  # Durable before the external write; commands win the DB claim.
        except EntryCommandPending:
            s.order, s.order_contract = None, None
            if signal is not None:
                signal.attempts -= 1
                signal.retry_pending = original_retry
            self.market(contract.underlying).skip_reason = "Operator command pending; entry deferred"
            self.persist(include_indicators=False)
            return False
        self.store.record("order", s.order.model_dump(mode="json"))
        submitted = await self.submit_intent()
        if not submitted:
            # This invocation owns a fresh intent and knows no broker POST started.
            order = s.order
            if order is not None:
                order.status = "canceled"
                self.record_diagnostic("order_terminal", order.model_dump(mode="json"))
            s.order, s.order_contract = None, None
            if signal is not None:
                signal.attempts -= 1
                signal.retry_pending = original_retry
            self.persist(include_indicators=False)
        return submitted

    async def poll_order(self, at: datetime):
        if self.state.order:
            client_id = self.state.order.client_id
            order = await self.observe_order(client_id)
            await self.apply_order_observation(client_id, order, at)

    async def apply_order_observation(self, client_id, order, at: datetime, *, cancel=True):
        s = self.state
        if not s.order or s.order.client_id != client_id:
            return
        if order is None:
            if s.order.definitive_refusal:
                s.order.status = "rejected"
                self.apply_order(s.order)
                return
            self.mark_order_unknown()
            s.error = "Broker order not yet found; outcome unresolved"
            self.persist(include_indicators=False)
            return
        if order.symbol != s.order.symbol or order.side != s.order.side:
            raise RuntimeError("Broker order identity mismatch")
        order.reason, order.signal_id = s.order.reason, s.order.signal_id
        order.entry_spot = s.order.entry_spot
        order.entry_research = s.order.entry_research
        order.execution_quote = s.order.execution_quote
        s.order = order
        self.apply_order(order)
        if not s.order:
            return
        if s.order.status in {"stopped", "suspended", "done_for_day", "replaced"}:
            s.paused, s.reconciled = True, False
            s.error = f"Broker order {s.order.status}; reconciliation required"
            return
        age = (at - order.created_at).total_seconds()
        # Never replace until cancellation/fill is observed terminal on a later lookup.
        if order.status not in {"pending_cancel", "pending_replace"} and (
            age >= (5 if order.side == "buy" else 3) or (s.flatten_requested and order.side == "buy")
        ):
            if cancel:
                await self.broker.cancel(order)
            else:
                return order.model_copy(deep=True)

    def activate_pending(self):
        s = self.state
        if s.position or s.order or not s.pending_settings:
            return
        self._indicators_dirty = True
        old, new = s.settings, s.pending_settings
        if old.symbol != new.symbol:
            previous = MarketState.model_validate({
                name: getattr(s, name) for name in MarketState.model_fields
            })
            selected = s.markets.pop(new.symbol, MarketState())
            s.markets[old.symbol] = previous
            for name in MarketState.model_fields:
                setattr(s, name, getattr(selected, name))
        s.settings, s.pending_settings = new, None
        s.config_version += 1
        reset = (old.lookback, old.momentum_bars, old.extended_hours) != (
            new.lookback, new.momentum_bars, new.extended_hours
        )
        for symbol in set(self.indicators) | set(new.enabled_symbols):
            market = self.market(symbol)
            market.previous_qualifying = False
            market.entry_signal = None
            if reset:
                self.indicators[symbol] = BiasIndicator(new)
                market.last_bar, market.bars, market.indicator_points = None, [], []
                market.bias = Bias()
                market.skip_reason = "Indicator settings changed; waiting for warm-up"
                market.entry_research = None
                market.forming_candle, market.live_quote = None, None
            else:
                self.indicator_for(symbol).settings = new

    async def commands(self, at: datetime):
        s = self.state
        for command in self.store.queued():
            try:
                if command["id"] in s.applied_commands:
                    self.store.acknowledge(command["id"], s.applied_commands[command["id"]])
                    continue
                kind = command["kind"]
                if kind == "pause":
                    s.paused, s.pause_reason = True, "Paused by operator"
                elif kind == "flatten":
                    s.paused, s.pause_reason, s.flatten_requested = True, "Flatten requested", True
                elif kind == "recover_unknown":
                    await self.recover_unknown(json.loads(command["payload"])["client_id"])
                elif kind == "resume":
                    if self.store.resume_predates_flatten(command["id"]):
                        raise ValueError("Resume predates emergency Flatten; submit a new Resume after review")
                    if (os.getenv("PI_LOW_MEMORY", "true").lower() == "true"
                        and self.store.active_jobs()):
                        raise ValueError("Finish or cancel the Pi backtest before resuming trading")
                    if s.halted_date == at.astimezone(ET).date().isoformat():
                        raise ValueError("Daily loss halt remains active until the next session")
                    if not s.reconciled or not s.connected:
                        raise ValueError("Connect data and reconcile the broker before resuming")
                    if s.flatten_requested or s.order:
                        raise ValueError("Resolve closing/orders before resuming")
                    s.paused, s.pause_reason = False, ""
                elif kind == "settings":
                    payload = json.loads(command["payload"])
                    if payload["expected_version"] != s.settings_revision:
                        raise ValueError("Settings changed elsewhere; reload before saving")
                    s.pending_settings = Settings.model_validate(payload["settings"])
                    s.settings_revision += 1
                    self.activate_pending()
                else:
                    raise ValueError("Unknown command")
                result = "Settings saved for next position" if (
                    kind == "settings" and s.pending_settings
                ) else "Applied by engine"
                s.applied_commands[command["id"]] = result
                s.applied_commands = dict(list(s.applied_commands.items())[-50:])
                self.persist(include_indicators=False)
                self.store.acknowledge(command["id"], result)
            except (ValueError, KeyError, RuntimeError, httpx.HTTPError, TimeoutError) as error:
                self.store.acknowledge(command["id"], str(error), rejected=True)

    async def on_bar(self, bar: Bar, at: datetime, contracts: list[Contract],
                     quotes: dict[str, Quote], *, entries: bool = True, quote_loader=None,
                     defer_entry: bool = False):
        s = self.state
        if bar.symbol not in s.settings.enabled_symbols:
            return
        if entries:
            self.roll_session(at)
        market = self.market(bar.symbol)
        if bar.available_at > at or (market.last_bar and bar.timestamp <= market.last_bar.timestamp):
            return
        local = bar.timestamp.astimezone(ET)
        clock = local.hour * 60 + local.minute
        low, high = (240, 1200) if s.settings.extended_hours else (570, 960)
        if bar.interpolated or not low <= clock < high:
            return
        previous = market.last_bar
        market.bias = self.indicator_for(bar.symbol).update(bar)
        self._indicators_dirty = True
        market.last_bar = bar
        if market.forming_candle and market.forming_candle.timestamp <= bar.timestamp:
            market.forming_candle = None
        market.bars = (market.bars + [bar])[-360:]
        market.indicator_points = (market.indicator_points + [
            ChartIndicatorPoint.from_bias(bar, market.bias)
        ])[-360:]
        alignment = entry_alignment(market.bias, bar, s.settings)
        signal = qualifying(s.settings, market.bias, bar, previous)
        was_qualifying = market.previous_qualifying and market.previous_direction == market.bias.direction
        if local.date().isoformat() == s.session_date:
            if not signal:
                market.entry_signal = None
            elif (market.entry_signal is None or market.entry_signal.direction != market.bias.direction
                  or market.entry_signal.config_version != s.config_version):
                market.entry_signal = EntrySignal(
                    id=f"{bar.symbol}:{market.bias.direction}:{s.config_version}:{bar.timestamp.isoformat()}",
                    direction=cast(Literal["long", "short"], market.bias.direction), config_version=s.config_version,
                )
            market.previous_qualifying = signal
            market.previous_direction = market.bias.direction
        self.store.record("bar", {**bar.model_dump(mode="json"),
                                  "bias": market.bias.model_dump(mode="json"),
                                  "entry_alignment": alignment.model_dump(mode="json"),
                                  "provider": s.provider, "quality": s.feed_quality,
                                  "config_version": s.config_version, "warmup": not entries})
        if not entries:
            return
        tracking = market.entry_signal
        tracked_setup = EntrySetup(bar, tracking.id, market.bias.conviction,
            market.bias.direction, s.config_version) if (
                signal and tracking and tracking.attempts < 2
                and (not was_qualifying or tracking.attempts == 0 or tracking.retry_pending)) else None
        if (at - bar.available_at).total_seconds() > 30:
            market.skip_reason = "Delayed candle; recording only"
            if tracked_setup:
                self.entry_decision(tracked_setup, at, "entry_gate", "blocked", market.skip_reason)
            return
        blocked = entry_block(s, at, allow_indicative=self.allow_indicative)
        if blocked:
            market.skip_reason = blocked
            if tracked_setup:
                self.entry_decision(tracked_setup, at, "entry_gate", "blocked", blocked)
            return
        if (s.settings.require_alignment or s.settings.require_session_pivots) and alignment.status != "aligned":
            market.skip_reason = "Alignment filter: " + "; ".join(alignment.reasons)
            return
        entry_signal = market.entry_signal
        if (not signal or entry_signal is None
            or (was_qualifying and entry_signal.attempts > 0 and not entry_signal.retry_pending)):
            market.skip_reason = "Waiting for a new qualifying signal"
            return
        if entry_signal.attempts >= 2:
            market.skip_reason = "Entry attempt limit reached for this signal"
            return
        setup = EntrySetup(bar, entry_signal.id, market.bias.conviction,
                           market.bias.direction, s.config_version)
        if defer_entry:
            market.skip_reason = "Waiting for minute setup ranking"
            return setup
        await self.enter_setups([setup], at, {bar.symbol: contracts}, quotes,
                                quote_loader=quote_loader)

    def setup_current(self, setup: EntrySetup) -> bool:
        market = self.market(setup.bar.symbol)
        return (setup.config_version == self.state.config_version
                and setup.bar.symbol in self.state.settings.enabled_symbols
                and market.last_bar is not None and market.last_bar.timestamp == setup.bar.timestamp
                and market.entry_signal is not None and market.entry_signal.id == setup.signal_id
                and market.entry_signal.attempts < 2)

    def defer_late_setup(self, setup: EntrySetup, at: datetime):
        """Preserve the attempt budget; reconsider only on a fresh qualifying candle."""
        if not self.setup_current(setup):
            return
        market = self.market(setup.bar.symbol)
        if market.entry_signal is None:
            return
        market.entry_signal.retry_pending = True
        market.skip_reason = "Ranking deadline missed; waiting for next qualifying candle"
        self.entry_decision(setup, at, "ranking", "blocked", market.skip_reason)

    def defer_busy_setup(self, setup: EntrySetup, at: datetime):
        if not self.setup_current(setup):
            return
        market = self.market(setup.bar.symbol)
        signal = market.entry_signal
        if signal is not None and (signal.attempts == 0 or signal.retry_pending):
            signal.retry_pending = True
        market.skip_reason = "Previous entry check still in progress; waiting for next qualifying candle"
        self.entry_decision(setup, at, "entry_gate", "blocked", market.skip_reason)

    async def prepare_candidate(self, setup: EntrySetup, at: datetime,
                                contracts: list[Contract], quotes: dict[str, Quote],
                                *, quote_loader=None) -> EntryCandidate | None:
        s, bar = self.state, setup.bar
        market = self.market(bar.symbol)
        if not self.setup_current(setup):
            self.entry_decision(setup, at, "entry_gate", "blocked", "Signal changed or attempt budget exhausted")
            return None
        contracts = [contract for contract in contracts if contract.underlying == bar.symbol]
        if not contracts:
            market.skip_reason = f"No eligible {bar.symbol} 0DTE contracts returned by market-data provider"
            self.evaluate_setup(setup, at, [], {})
            self.entry_decision(setup, at, "discovery", "unavailable", market.skip_reason)
            return
        if self.stop is not None and self.stop.is_set():
            return None
        if quote_loader is not None:
            try:
                eligible = eligible_contracts(contracts, direction=setup.direction, spot=bar.close,
                                              at=at, state=s, symbol=bar.symbol)
                quotes = await quote_loader([contract.symbol for contract in eligible]) if eligible else {}
            except Exception:
                self.entry_decision(setup, now_utc(), "quote_fetch", "unavailable",
                                    "Provider quote request failed")
                raise
            at = now_utc()
            if not self.setup_current(setup):
                self.entry_decision(setup, at, "entry_gate", "blocked", "Signal changed during quote request")
                return None
            if (at - bar.available_at).total_seconds() > 30:
                market.skip_reason = "Delayed candle; recording only"
                self.entry_decision(setup, at, "entry_gate", "blocked", market.skip_reason)
                return
            blocked = entry_block(s, at, allow_indicative=self.allow_indicative)
            if blocked:
                market.skip_reason = blocked
                self.entry_decision(setup, at, "entry_gate", "blocked", blocked)
                return
        if not quotes:
            self.entry_decision(setup, at, "quote_fetch", "unavailable",
                                "No option quotes returned for eligible contracts")
        selected, summary = self.evaluate_setup(setup, at, contracts, quotes)
        if selected is None:
            market.skip_reason = summary.message()
            return
        contract, quote = selected
        if quote.quality != "real" and not self.allow_indicative:
            market.skip_reason = "Option quote is not real market data"
            self.entry_decision(setup, at, "entry_gate", "blocked", market.skip_reason, contract.symbol)
            return
        # Diagnostics use explicit sampled inputs and never affect candidate eligibility.
        try:
            research = self.record_research(setup, contract, quote, at)
        except Exception:
            research = None
            market.entry_research = None
            log.warning("Option research unavailable")
        return EntryCandidate(setup, contract, quote, research)

    def record_research(self, setup: EntrySetup, contract: Contract, quote: Quote, at: datetime):
        maturity = None
        mid = (quote.bid + quote.ask) / 2
        try:
            maturity = session_close(contract.expiration)
            estimate = estimate_greeks(spot=setup.bar.close, strike=contract.strike,
                mid=mid, kind=contract.kind, at=at, maturity=maturity)
            if estimate.rate is None or estimate.dividend_yield is None:
                raise ValueError("Research assumptions unavailable")
            result = EntryResearch(at=at, contract_symbol=contract.symbol, spot=setup.bar.close,
                strike=contract.strike, kind=contract.kind,
                spot_at=setup.bar.available_at, quote_at=quote.timestamp, mid=mid, maturity=maturity,
                status=estimate.status, delta=estimate.delta, iv=estimate.iv, reason=estimate.reason,
                model=estimate.model, rate=estimate.rate, dividend_yield=estimate.dividend_yield,
                year_basis=estimate.year_basis)
        except Exception:
            result = EntryResearch(at=at, contract_symbol=contract.symbol, spot=setup.bar.close,
                strike=contract.strike, kind=contract.kind,
                spot_at=setup.bar.available_at, quote_at=quote.timestamp, mid=mid, maturity=maturity,
                status="unavailable", reason="Calculation unavailable")
        self.market(setup.bar.symbol).entry_research = result
        try:
            self.store.record("greeks_research", {"underlying": setup.bar.symbol,
                "config_version": self.state.config_version, **result.model_dump(mode="json")})
        except Exception:
            log.warning("Could not record option research")
        return result

    async def enter_setups(self, setups: list[EntrySetup], at: datetime,
                           contracts: dict[Symbol, list[Contract]], quotes: dict[str, Quote],
                           *, quote_loader=None):
        winner = await self.select_candidate(setups, at, contracts, quotes, quote_loader=quote_loader)
        if winner is not None:
            await self.submit_candidate(winner, now_utc() if quote_loader is not None else at,
                                        live=quote_loader is not None)

    async def select_candidate(self, setups: list[EntrySetup], at: datetime,
                               contracts: dict[Symbol, list[Contract]], quotes: dict[str, Quote],
                               *, quote_loader=None) -> EntryCandidate | None:
        # Fetch all candidates before selection so provider completion order cannot win.
        prepared = await asyncio.gather(*(self.prepare_candidate(
            setup, at, contracts.get(setup.bar.symbol, []), quotes, quote_loader=quote_loader
        ) for setup in setups), return_exceptions=True)
        candidates = []
        decision_at = now_utc() if quote_loader is not None else at
        for setup, result in zip(setups, prepared, strict=True):
            if isinstance(result, BaseException):
                if self.setup_current(setup):
                    self.market(setup.bar.symbol).skip_reason = "Option quotes unavailable for ranking"
                log.error("%s candidate unavailable (%s)", setup.bar.symbol, type(result).__name__)
            elif result is not None:
                if (self.setup_current(setup) and result.quote.fresh(
                    decision_at, self.state.settings.quote_max_age_seconds
                ) and 0 <= (decision_at - setup.bar.available_at).total_seconds() <= 30):
                    candidates.append(result)
                else:
                    if self.setup_current(setup):
                        self.market(setup.bar.symbol).skip_reason = "Candidate expired before ranking"
                    self.entry_decision(setup, decision_at, "entry_gate", "blocked",
                                        "Candidate expired before ranking", result.contract.symbol)
        if not candidates:
            return
        candidates.sort(key=lambda candidate: candidate.rank)
        winner = candidates[0]
        for candidate in candidates[1:]:
            self.market(candidate.setup.bar.symbol).skip_reason = (
                f"Higher-ranked setup selected: {winner.setup.bar.symbol}")
            self.entry_decision(candidate.setup, decision_at, "ranking", "blocked",
                self.market(candidate.setup.bar.symbol).skip_reason, candidate.contract.symbol)
        self.entry_decision(winner.setup, decision_at, "ranking", "selected",
                            "Highest-ranked eligible setup", winner.contract.symbol)
        if len(setups) > 1:
            self.record_diagnostic("setup_ranking", {
                "minute": winner.setup.bar.timestamp.isoformat(),
                "selected": winner.setup.bar.symbol,
                "candidates": [{"symbol": c.setup.bar.symbol, "conviction": c.setup.conviction,
                                "spread_pct": c.rank[1] * 100} for c in candidates],
            })
        return winner

    async def prepare_live_entry(self, setups: list[EntrySetup], at: datetime,
                                 contracts: dict[Symbol, list[Contract]], quote_loader):
        # Only reads run in the background. The loop owns reconciliation and all POSTs.
        async with asyncio.timeout(MAX_SETUP_AGE_SECONDS):
            winner = await self.select_candidate(setups, at, contracts, {}, quote_loader=quote_loader)
            if winner is None:
                return None
            try:
                async with asyncio.timeout(6):
                    account = await self.broker.account()
            except Exception:
                reason = "Broker account request failed"
                if self.setup_current(winner.setup):
                    self.market(winner.setup.bar.symbol).skip_reason = reason
                self.entry_decision(winner.setup, now_utc(), "broker_gate", "unavailable", reason, winner.contract.symbol)
                raise
            return winner, account

    async def submit_candidate(self, candidate: EntryCandidate, at: datetime, *, live: bool,
                               account: dict | None = None):
        s, setup, contract, quote = self.state, candidate.setup, candidate.contract, candidate.quote
        bar, market = setup.bar, self.market(setup.bar.symbol)
        if live:
            await self.commands(now_utc())
            at = now_utc()
        if not self.setup_current(setup):
            self.entry_decision(setup, at, "entry_gate", "blocked", "Signal changed or attempt budget exhausted", contract.symbol)
            return
        blocked = entry_block(s, at, allow_indicative=self.allow_indicative)
        if blocked:
            market.skip_reason = blocked
            self.entry_decision(setup, at, "entry_gate", "blocked", blocked, contract.symbol)
            return
        if not 0 <= (at - bar.available_at).total_seconds() <= 30:
            market.skip_reason = "Delayed candle; recording only"
            self.entry_decision(setup, at, "entry_gate", "blocked", market.skip_reason, contract.symbol)
            return
        if not quote.fresh(at, s.settings.quote_max_age_seconds):
            market.skip_reason = "Option quote expired before submission"
            self.entry_decision(setup, at, "entry_gate", "blocked", market.skip_reason, contract.symbol)
            return
        try:
            if account is None:
                async with asyncio.timeout(6):
                    account = await self.broker.account()
        except Exception:
            self.entry_decision(setup, now_utc() if live else at, "broker_gate", "unavailable",
                                "Broker account request failed", contract.symbol)
            raise
        if live:
            at = now_utc()
        if not account["active"] or account["options_level"] < 2:
            market.skip_reason = "Paper account needs active trading and long-option approval"
            self.entry_decision(setup, at, "broker_gate", "blocked", market.skip_reason, contract.symbol)
            return
        if account["buying_power"] < (tick_price(quote.ask, contract.tick, buy=True)
                                      * contract.multiplier + 2 * s.settings.estimated_fee_per_side):
            market.skip_reason = "Broker options buying power is insufficient"
            self.entry_decision(setup, at, "broker_gate", "blocked", market.skip_reason, contract.symbol)
            return
        if live:
            # The live account request can cross the cutoff or outlast a quote or bar.
            await self.commands(now_utc())
            at = now_utc()
            blocked = entry_block(s, at, allow_indicative=self.allow_indicative)
            if blocked:
                market.skip_reason = blocked
                self.entry_decision(setup, at, "entry_gate", "blocked", blocked, contract.symbol)
                return
            if not 0 <= (at - bar.available_at).total_seconds() <= 30:
                market.skip_reason = "Delayed candle; recording only"
                self.entry_decision(setup, at, "entry_gate", "blocked", market.skip_reason, contract.symbol)
                return
            if not quote.fresh(at, s.settings.quote_max_age_seconds):
                market.skip_reason = "Option quote expired before submission"
                self.entry_decision(setup, at, "entry_gate", "blocked", market.skip_reason, contract.symbol)
                return
        market.skip_reason = "Entry submitted"
        if not self.setup_current(setup):
            self.entry_decision(setup, at, "entry_gate", "blocked", "Signal changed or attempt budget exhausted", contract.symbol)
            return
        try:
            placed = await self.place(contract, "buy", quote.ask, at,
                             f"{s.settings.entry_preset}: {setup.direction}",
                             signal_id=setup.signal_id, entry_spot=bar.close,
                             entry_research=candidate.research, execution_quote=quote)
            if placed is False:
                self.entry_decision(setup, now_utc() if live else at, "entry_gate", "blocked",
                                    market.skip_reason, contract.symbol)
                return
        except Exception:
            self.entry_decision(setup, now_utc() if live else at, "submission", "unavailable",
                                "Order submission requires reconciliation", contract.symbol)
            raise
        self.entry_decision(setup, now_utc() if live else at, "submission", "submitted",
                            "Entry intent submitted; see broker order outcome", contract.symbol)

    def _persist_heartbeat(self, at: datetime):
        self.state.heartbeat = at
        self.persist(include_indicators=False)

    async def manage(self, quotes: dict[str, Quote], at: datetime, *, poll=True, persist_heartbeat=True):
        s = self.state
        self.roll_session(at)
        if poll:
            await self.poll_order(at)
        p = s.position
        quote = quotes.get(p.contract.symbol) if p else None
        if quote and quote.quality != "real" and not self.allow_indicative:
            # Defense in depth: indicative books cannot mark real-feed positions,
            # arm trailing stops, consume loss budget, or price closing orders.
            quote = None
        if p and quote and quote.valid_for_exit and quote.fresh(at, p.settings.quote_max_age_seconds):
            p.last_bid, p.last_quote_at = quote.bid, quote.timestamp
            if s.error and s.error.endswith(": awaiting fresh executable bid; position remains open"):
                s.error = None
        limit = p.settings.daily_loss_limit if p else s.settings.daily_loss_limit
        if s.day_pnl <= -limit:
            new_halt = s.halted_date != at.astimezone(ET).date().isoformat()
            s.halted_date = at.astimezone(ET).date().isoformat()
            s.paused, s.pause_reason = True, "Daily loss limit"
            if new_halt:
                message = f"PAPER daily loss halt: day P&L ${s.day_pnl:+.2f}; entries paused."
                self.record_notification(f"{s.halted_date}:daily_halt", "daily_halt", at, message)
                self.persist(include_indicators=False)
                self.notify(message)
        if p:
            reason = exit_reason(p, quote, at, self.market(p.contract.underlying).bias, flatten=s.flatten_requested,
                                 daily_halt=s.halted_date == s.session_date)
            if reason:
                priority = {"Flatten requested": 0, "Daily loss limit": 1, "Session cutoff": 2}
                if (p.closing_reason is None
                    or priority.get(reason, 99) < priority.get(p.closing_reason, 99)):
                    p.closing_reason = reason
                    self.persist(include_indicators=False)
                reason = p.closing_reason
            if reason and not s.order and not self.confirmed_broker_flat:
                if p.next_exit_retry_at is not None:
                    if at < p.next_exit_retry_at:
                        if persist_heartbeat:
                            self._persist_heartbeat(at)
                        return
                    if poll:
                        self.retry_verified = None
                        async with asyncio.timeout(6):
                            positions = await self.broker.positions()
                            orders = await self.broker.open_orders()
                        if positions == {p.contract.symbol: 1} and not orders:
                            self.retry_verified = (p.entry_time, p.exit_rejections)
                            self.retry_verified_at = monotonic()
                    if self.retry_verified is not None and monotonic() - self.retry_verified_at > 5:
                        self.retry_verified = None
                        self.retry_needs_reconcile = True
                    if self.retry_verified != (p.entry_time, p.exit_rejections):
                        s.reconciled = False
                        s.error = "Closing retry awaiting matching broker exposure and no open orders"
                        if persist_heartbeat:
                            self._persist_heartbeat(at)
                        return
                if quote is None or not quote.valid_for_exit or not quote.fresh(
                    at, p.settings.quote_max_age_seconds
                ):
                    s.error = f"{reason}: awaiting fresh executable bid; position remains open"
                else:
                    limit_price = buffered_exit_limit(quote.bid, p.contract.tick, p.settings.exit_buffer_cents)
                    await self.place(p.contract, "sell", limit_price, at, reason, execution_quote=quote)
        if not s.position and not s.order:
            if s.flatten_requested:
                s.flatten_requested = False
                s.pause_reason = "Confirmed flat; trading remains paused"
            self.activate_pending()
        if persist_heartbeat:
            self._persist_heartbeat(at)


@dataclass
class MarketPoll:
    bars_task: asyncio.Task | None = None
    contracts_task: asyncio.Task | None = None
    live_task: asyncio.Task | None = None
    last_bars: datetime | None = None
    last_bars_bucket: int | None = None
    bar_arrived_mono: float | None = None
    last_contracts: datetime | None = None
    contracts_retry_at: datetime | None = None
    contracts_distance: float | None = None
    last_live: datetime | None = None
    revision: int = 0
    distance: float | None = None
    contracts: list[Contract] = field(default_factory=list)


async def run_engine(store: Store, broker: Broker, provider, stop: asyncio.Event,
                     *, shadow_enabled=False, **kwargs):
    async with DiagnosticEvents(store) as diagnostic_events, LiveShadowTap(
        store.directory, shadow_enabled
    ) as shadow:
        background_tasks = set()
        try:
            return await _run_engine(store, broker, provider, stop,
                diagnostic_events=diagnostic_events, shadow=shadow,
                background_tasks=background_tasks, **kwargs)
        finally:
            for task in background_tasks:
                task.cancel()
            await asyncio.gather(*background_tasks, return_exceptions=True)


async def _run_engine(store: Store, broker: Broker, provider, stop: asyncio.Event,
                     *, fallback=None, allow_indicative=False, bar_request_timeout_seconds=45,
                     exit_quote_timeout_seconds=3.0, fallback_quote_timeout_seconds=3.0,
                     alerts: WebhookAlerts | None = None, diagnostic_events: DiagnosticEvents,
                     shadow: LiveShadowTap, background_tasks: set):
    def launch(coroutine):
        task = asyncio.create_task(coroutine)
        background_tasks.add(task)
        task.add_done_callback(background_tasks.discard)
        return task

    engine = Engine(store, broker, allow_indicative=allow_indicative, alerts=alerts,
                    diagnostic_events=diagnostic_events, stop=stop)
    s = engine.state
    s.provider, s.feed_quality = provider.name, provider.quality
    polls: dict[Symbol, MarketPoll] = {}
    reconcile_task = None
    poll_task = None
    cancel_task = None
    next_reconcile = 0.0
    quote_task = None
    entry_task = None
    quote_cache = {}
    quote_key = None
    mapping_task = None
    mapping_retry_at = 0.0
    backup_task = None
    next_backup_probe = 0.0
    backup_alerted = False
    reconcile_failures = 0

    async def observe_bounded():
        async with asyncio.timeout(6):
            return await engine.observe_broker(lookup_order=False,
                include_history=engine.confirmed_broker_flat)

    async def poll_bounded(identifier):
        async with asyncio.timeout(5):
            return identifier, await engine.observe_order(identifier)

    async def cancel_bounded(order):
        async with asyncio.timeout(5):
            await broker.cancel(order)

    shutdown_deadline = None
    last_prune_mono = monotonic()
    coordinator = MinuteCoordinator()
    reconciliation_alerted = False
    engine.persist()
    shadow.control(engine)

    async def read_quotes(symbols):
        quotes = await provider.quotes(symbols)
        shadow.quotes(symbols, quotes, now_utc())
        for quote in quotes.values():
            store.record("quote", quote.model_dump(mode="json"))
        return quotes

    async def read_bars(poll, since, at, kwargs):
        result = await provider.bars(since, at, **kwargs)
        poll.bar_arrived_mono = monotonic()
        shadow.bars(kwargs.get("symbol", "SPY"), result, now_utc())
        return result

    async def read_contracts(spot, at, distance, kwargs):
        result = await provider.contracts(spot, at, max_distance_pct=distance, **kwargs)
        shadow.contracts(kwargs.get("symbol", "SPY"), result, now_utc())
        return result

    def schedule_discovery(poll, spot_bar, at, kwargs):
        if (spot_bar and not s.position and not stop.is_set() and poll.contracts_task is None
            and (poll.contracts_retry_at is None or at >= poll.contracts_retry_at)
            and (poll.last_contracts is None or (at-poll.last_contracts).total_seconds() >= 60
                 or poll.contracts_distance != s.settings.max_strike_distance_pct)):
            poll.distance = s.settings.max_strike_distance_pct
            poll.contracts_task = launch(asyncio.wait_for(read_contracts(
                spot_bar.close, at, poll.distance, kwargs), timeout=30))

    while True:
        shadow.preempt()
        at = now_utc()
        if stop.is_set() and shutdown_deadline is None:
            shutdown_deadline = at + timedelta(seconds=60)
            s.paused, s.pause_reason, s.flatten_requested = True, "Graceful shutdown", True
            engine.persist()
        try:
            await engine.commands(at)
            if cancel_task is not None and cancel_task.done():
                try:
                    cancel_task.result()
                except Exception as error:
                    engine.record_diagnostic("order_cancel_failure", {"category": failure_category(error)})
                cancel_task = None
            if poll_task is not None and poll_task.done():
                try:
                    identifier, observed = poll_task.result()
                    cancel = await engine.apply_order_observation(identifier, observed, now_utc(), cancel=False)
                    if cancel is not None and cancel_task is None:
                        cancel_task = launch(cancel_bounded(cancel))
                except Exception as error:
                    s.reconciled = False
                    engine.retry_verified = None
                    engine.record_diagnostic("order_poll_failure", {"category": failure_category(error)})
                poll_task = None
            if reconcile_task is not None and reconcile_task.done():
                try:
                    applied = await engine.apply_broker_observation(reconcile_task.result())
                    reconciliation_alerted = False
                    reconcile_failures = 0
                    next_reconcile = monotonic() + (15 if applied else .5)
                except Exception as error:
                    s.reconciled = False
                    if not s.error or not s.error.startswith(("Primary exit quotes", "Exit quote feeds")):
                        s.error = f"{type(error).__name__}: broker reconciliation required"
                    engine.retry_verified = None
                    reconcile_failures += 1
                    next_reconcile = monotonic() + min(15, 2 ** min(reconcile_failures, 4))
                    engine.record_diagnostic("reconciliation_failure", {"category": failure_category(error)})
                    if not reconciliation_alerted:
                        engine.notify("PAPER broker reconciliation failed; entries blocked. Review paper account.")
                        reconciliation_alerted = True
                reconcile_task = None
            if engine.retry_needs_reconcile:
                next_reconcile = min(next_reconcile, monotonic())
                engine.retry_needs_reconcile = False
            # Reconciliation reads positions/history only; the order poll owns
            # client-ID lookups so a slow positions request cannot starve fills.
            if reconcile_task is None and monotonic() >= next_reconcile:
                reconcile_task = launch(observe_bounded())
            if poll_task is None and cancel_task is None and s.order:
                poll_task = launch(poll_bounded(s.order.client_id))
            shadow.control(engine)
            # Existing exposure always gets the first quote read of the loop.
            quotes = {}
            if mapping_task is not None and mapping_task.done():
                try:
                    held_symbol, found = mapping_task.result()
                    if s.position and s.position.contract.symbol == held_symbol:
                        match = next((c for c in found if c.symbol == held_symbol), None)
                        if match and match.provider_id:
                            s.position.contract.provider_id = match.provider_id
                except Exception as error:
                    engine.record_diagnostic("held_mapping_failure", {"category": failure_category(error)})
                mapping_task = None
                mapping_retry_at = monotonic() + 5
            if hasattr(provider, "seed_contract_id"):
                for contract in (s.position.contract if s.position else None, s.order_contract):
                    if contract:
                        provider.seed_contract_id(contract)
                if (s.position and not s.position.contract.provider_id and mapping_task is None
                        and monotonic() >= mapping_retry_at):
                    held = s.position.contract.model_copy(deep=True)
                    async def warm_mapping(contract=held):
                        async with asyncio.timeout(30):
                            found = await provider.contracts(contract.strike, now_utc(),
                                                             symbol=contract.underlying)
                        return contract.symbol, found
                    mapping_task = launch(warm_mapping())
            if backup_task is not None and backup_task.done():
                status, error = backup_task.result()
                s.backup_feed_status, s.backup_feed_error = status, error
                s.backup_feed_checked_at = now_utc()
                if status == "degraded" and not backup_alerted:
                    engine.notify(f"PAPER backup option feed unavailable: {error}. Closing management remains enabled.")
                    backup_alerted = True
                elif status == "healthy":
                    backup_alerted = False
                backup_task = None
                next_backup_probe = monotonic() + 600
            if fallback is None:
                s.backup_feed_status = "disabled"
                s.backup_feed_error = None
                s.backup_feed_checked_at = None
            elif not s.position and backup_task is None:
                known = next((c.symbol for poll in polls.values() for c in poll.contracts), None)
                if known and (monotonic() >= next_backup_probe or s.backup_feed_status == "unknown"):
                    backup_task = launch(probe_backup_feed(fallback, known))
            if quote_task is not None and quote_task.done():
                try:
                    key, found, quote_error, original_error, diagnostics = quote_task.result()
                    current_key = (s.position.contract.symbol, s.position.entry_time) if s.position else None
                    if current_key == key:
                        quote_key, quote_cache = key, found
                        if (not (s.position and s.position.closing_reason) and
                            (s.error == original_error or (s.error and s.error.startswith(
                                ("Primary exit quotes unavailable", "Exit quote feeds unavailable"))))):
                            s.error = quote_error
                        for kind, detail in diagnostics:
                            engine.record_diagnostic(kind, detail)
                except Exception as error:
                    engine.record_diagnostic("exit_quote_failure", {"category": failure_category(error)})
                quote_task = None
            if s.position:
                current_key = (s.position.contract.symbol, s.position.entry_time)
                if quote_key == current_key:
                    quotes = quote_cache
                if quote_task is None:
                    held = s.position.model_copy(deep=True)
                    original_error = s.error
                    async def collect_exit_quotes(position=held, prior_error=original_error):
                        diagnostics = []
                        proxy = SimpleNamespace(state=SimpleNamespace(position=position, error=prior_error),
                            allow_indicative=engine.allow_indicative,
                            record_diagnostic=lambda event_kind, event_detail: diagnostics.append((event_kind, event_detail)))
                        found = await read_exit_quotes(proxy, read_quotes, fallback, shadow,
                            primary_timeout=exit_quote_timeout_seconds,
                            fallback_timeout=fallback_quote_timeout_seconds)
                        return ((position.contract.symbol, position.entry_time), found,
                                proxy.state.error, prior_error, diagnostics)
                    quote_task = launch(collect_exit_quotes())
            try:
                await engine.manage(quotes, now_utc(), poll=False, persist_heartbeat=False)
            except Exception as error:
                s.reconciled = False
                s.error = f"{type(error).__name__}: order management requires reconciliation"
                engine.record_diagnostic("order_management_failure", {"category": failure_category(error)})
            enabled = s.settings.enabled_symbols
            bar_requests = []
            for symbol in list(polls):
                if symbol not in enabled:
                    removed = polls.pop(symbol)
                    tasks = [task for task in (removed.bars_task, removed.contracts_task,
                                               removed.live_task) if task]
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    engine.market(symbol).market_connected = False
            for symbol in enabled:
                market = engine.market(symbol)
                poll = polls.setdefault(symbol, MarketPoll())
                # Preserve the default provider call signature for existing SPY integrations.
                kwargs = {} if symbol == "SPY" else {"symbol": symbol}
                try:
                    # Discovery retries have their own clock, independent of a
                    # slow or empty ten-second bar poll.
                    schedule_discovery(poll, market.last_bar, at, kwargs)
                    if (poll.bars_task and not poll.bars_task.done()
                        and market.market_data_requested_at
                        and (at-market.market_data_requested_at).total_seconds()
                        > bar_request_timeout_seconds):
                        poll.bars_task.cancel()
                        await asyncio.gather(poll.bars_task, return_exceptions=True)
                        poll.bars_task = None
                        poll.last_bars = at-timedelta(seconds=10)
                        poll.last_bars_bucket = None
                        market.market_connected = False
                        market.market_error = "Market-data request timed out; reconnecting"
                        engine.record_diagnostic("market_data_timeout", {
                            "symbol": symbol, "timeout_seconds": bar_request_timeout_seconds})
                        if hasattr(provider, "reset"):
                            await provider.reset()
                    if poll.live_task and poll.live_task.done():
                        try:
                            engine.observe_spot(poll.live_task.result(), now_utc())
                        except Exception as error:
                            market.live_quote_error = f"Live price unavailable ({type(error).__name__})"
                        finally:
                            poll.live_task = None
                    local = at.astimezone(ET)
                    minute = local.hour*60+local.minute
                    live_session = local.weekday() < 5 and (
                        240 <= minute < 1200 if s.settings.extended_hours else 570 <= minute < 960
                    )
                    if (shutdown_deadline is None and live_session and poll.live_task is None
                        and hasattr(provider, "spot_quote")
                        and (poll.last_live is None or (at-poll.last_live).total_seconds() >= 2)):
                        poll.live_task = launch(asyncio.wait_for(
                            provider.spot_quote(**kwargs), timeout=30))
                        poll.last_live = at
                    if poll.contracts_task and poll.contracts_task.done():
                        try:
                            found = poll.contracts_task.result()
                            if poll.distance == s.settings.max_strike_distance_pct:
                                poll.contracts = [c for c in found if c.underlying == symbol]
                                poll.last_contracts = now_utc()
                                poll.contracts_distance = poll.distance
                                poll.contracts_retry_at = None
                                store.record("contracts", {"known_at": now_utc().isoformat(),
                                    "symbol": symbol, "max_distance_pct": poll.distance,
                                    "contracts": [c.model_dump(mode="json") for c in poll.contracts]})
                        except Exception:
                            poll.contracts_retry_at = now_utc() + timedelta(seconds=5)
                            raise
                        finally:
                            poll.contracts_task = None
                    if poll.bars_task and poll.bars_task.done():
                        try:
                            bars = poll.bars_task.result() if poll.revision == s.settings_revision else []
                            if any(bar.symbol != symbol for bar in bars):
                                raise ValueError("Market data returned a different underlying")
                            market.market_data_received_at = now_utc()
                            market.market_connected, market.market_error = True, None
                            s.connected = any(engine.market(ticker).market_connected for ticker in enabled)
                            spot_bar = bars[-1] if bars else market.last_bar
                            schedule_discovery(poll, spot_bar, at, kwargs)
                            if bars:
                                completed = [bar for bar in bars if bar.available_at <= now_utc()]
                                for index, bar in enumerate(completed):
                                    setup = await engine.on_bar(
                                        bar, now_utc(), poll.contracts, {},
                                        entries=(not stop.is_set() and poll.last_contracts is not None
                                                 and poll.contracts_distance == s.settings.max_strike_distance_pct
                                                 and index == len(completed)-1),
                                        defer_entry=True)
                                    if index == len(completed)-1 and market.last_bar is bar:
                                        arrival = poll.bar_arrived_mono
                                        expires = monotonic() + max(0, MAX_SETUP_AGE_SECONDS -
                                            (now_utc() - bar.available_at).total_seconds())
                                        coordinator.offer(bar, setup, s.settings_revision,
                                            arrival if arrival is not None else monotonic(), expires_at=expires)
                                await engine.manage(quotes, now_utc(), poll=False, persist_heartbeat=False)
                        finally:
                            poll.bars_task = None
                    bucket = bar_poll_bucket(at.timestamp())
                    if (shutdown_deadline is None and poll.bars_task is None
                        and (poll.last_bars is None or poll.last_bars_bucket != bucket)):
                        bar_requests.append((symbol, poll, kwargs, bucket))
                except Exception as error:
                    shadow.emit("gap", {"reason": f"{symbol} market observation unavailable"})
                    market.market_connected = False
                    market.market_error = f"{type(error).__name__}: market data unavailable"
                    engine.record_diagnostic("market_data_failure", {"symbol": symbol,
                        "at": now_utc().isoformat(), "category": failure_category(error),
                        "operation": getattr(error, "operation", "market_poll")})
                    log.error("%s data operation failed (%s)", symbol, type(error).__name__)
            # Launch the due watchlist reads as one batch, after per-market processing.
            # Slow requests stay independent; existing exposure was managed first.
            launch_at = now_utc()
            for symbol, poll, kwargs, _bucket in bar_requests:
                market = engine.market(symbol)
                poll.bar_arrived_mono = None
                poll.bars_task = launch(read_bars(poll,
                    market.last_bar.timestamp if market.last_bar else None, launch_at, kwargs))
                poll.revision = s.settings_revision
                market.market_data_requested_at = poll.last_bars = launch_at
                poll.last_bars_bucket = bar_poll_bucket(launch_at.timestamp())
            s.connected = any(engine.market(symbol).market_connected for symbol in enabled)
            for setup in coordinator.late_setups:
                engine.defer_late_setup(setup, now_utc())
            coordinator.late_setups.clear()
            coordinator.late.clear()
            # Consume completed reads only after broker observations, exits and new bars.
            if entry_task is not None and entry_task.done():
                try:
                    prepared_entry = entry_task.result()
                    if prepared_entry is not None and not stop.is_set():
                        candidate, account = prepared_entry
                        await engine.submit_candidate(candidate, now_utc(), live=True, account=account)
                except asyncio.CancelledError:
                    engine.record_diagnostic("entry_preparation_failure", {"category": "canceled"})
                except Exception as error:
                    engine.record_diagnostic("entry_preparation_failure", {"category": failure_category(error)})
                    log.error("Entry preparation/submission failed (%s)", type(error).__name__)
                entry_task = None
            if stop.is_set():
                coordinator.batches.clear()
            for setups in coordinator.ready(monotonic(), enabled, s.settings_revision):
                setups = [setup for setup in setups if (
                    polls[setup.bar.symbol].last_contracts is not None
                    and polls[setup.bar.symbol].contracts_distance == s.settings.max_strike_distance_pct)]
                if setups and not stop.is_set() and entry_task is None:
                    entry_task = launch(engine.prepare_live_entry(setups, now_utc(),
                        {symbol: list(poll.contracts) for symbol, poll in polls.items()}, read_quotes))
                elif setups and not stop.is_set():
                    for setup in setups:
                        engine.defer_busy_setup(setup, now_utc())
            if not s.connected:
                if not s.position or not s.error:
                    s.error = "Market data unavailable for all enabled markets; entries blocked"
            elif s.error and s.error.startswith("Market data unavailable for all enabled markets"):
                s.error = None
            elif s.error and s.reconciled and not s.position:
                s.error = None
        except Exception as error:
            shadow.emit("gap", {"reason": "primary broker or data operation unavailable"})
            s.error = f"{type(error).__name__}: broker/data operation failed; entries blocked"
            s.connected = False
            log.error("Engine operation failed (%s)", type(error).__name__)
        finally:
            s.heartbeat = now_utc()
            engine.persist(include_indicators=False)
            shadow.control(engine)
            shadow.tick(now_utc())
        if shutdown_deadline and not s.position and not s.order:
            break
        if shutdown_deadline and now_utc() >= shutdown_deadline:
            s.error = "Shutdown deadline: broker exposure may remain; inspect paper account"
            engine.persist()
            log.error(s.error)
            break
        now_mono = monotonic()
        if now_mono - last_prune_mono >= 900:
            store.prune()
            last_prune_mono = now_mono
        shadow.schedule(provider, deadline_seconds=coordinator.sleep_seconds(monotonic()))
        delay = coordinator.sleep_seconds(monotonic())
        if s.order and s.order.side == "sell":
            delay = min(delay, .5)
        if entry_task is not None:
            sleeper = launch(asyncio.sleep(delay))
            try:
                await asyncio.wait({entry_task, sleeper}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                sleeper.cancel()
                await asyncio.gather(sleeper, return_exceptions=True)
        else:
            await asyncio.sleep(delay)
    tasks = [task for poll in polls.values()
             for task in (poll.bars_task, poll.contracts_task, poll.live_task) if task]
    tasks.extend(task for task in (reconcile_task, poll_task, cancel_task, mapping_task, backup_task,
                                  quote_task, entry_task) if task is not None)
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    return engine
