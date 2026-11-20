from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from datetime import datetime, timedelta

import httpx

from .broker import Broker
from .indicator import BiasIndicator
from .models import (
    Bar,
    Contract,
    FormingCandle,
    Order,
    Position,
    Quote,
    Settings,
    SpotQuote,
    money,
    now_utc,
    tick_price,
)
from .rules import ET, choose_contract, entry_alignment, entry_block, exit_reason, qualifying
from .storage import Store

log = logging.getLogger(__name__)


class Engine:
    def __init__(self, store: Store, broker: Broker, *, allow_indicative: bool = False):
        self.store, self.broker = store, broker
        self.state, raw = store.load()
        self.indicator = BiasIndicator.restore(self.state.settings, raw)
        self.allow_indicative = allow_indicative
        self.state.reconciled = False
        self.state.connected = False
        self.state.live_quote = None
        self.state.forming_candle = None
        if self.indicator.bars:
            self.state.bias = self.indicator.current_bias()
        if self.state.entry_policy_version == 0:
            self.state.entry_policy_version = 1
            self.state.config_version += 1
            self.state.settings_revision += 1
            self.state.previous_qualifying = False
            self.persist()
            self.store.event("entry_policy_updated", {
                "config_version": self.state.config_version,
                "require_alignment": self.state.settings.require_alignment,
                "reason": "Separate aligned-entry filter; original Pine scoring preserved",
            })

    def persist(self, *, trade=None):
        self.store.save(self.state, self.indicator.dump(), trade=trade)

    def observe_spot(self, quote: SpotQuote, at: datetime):
        """Display-only sampled candle. Never advance indicators or evaluate an entry here."""
        s = self.state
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
            s.previous_qualifying = False
            if s.halted_date and s.halted_date != day:
                s.halted_date = None
                # Manual pause and unresolved positions survive session changes.
                if s.pause_reason == "Daily loss limit":
                    s.pause_reason = "Daily halt ended; resume to enable entries"

    async def reconcile(self):
        s = self.state
        s.reconciled = False
        if s.order:
            observed = await self.broker.lookup(s.order.client_id)
            if observed:
                observed.reason = s.order.reason
                s.order = observed
                self.apply_order(observed)
            elif s.order.status == "intent":
                # Reuse the persisted client ID after crash-before-submit.
                await self.submit_intent()
            else:
                raise RuntimeError("Order outcome unknown; entries blocked pending broker reconciliation")
        positions = await self.broker.positions()
        expected = {s.position.contract.symbol: 1} if s.position else {}
        if positions != expected:
            raise RuntimeError("Broker positions differ from the bot ledger; review paper account")
        open_orders = await self.broker.open_orders()
        expected_orders = {s.order.client_id} if s.order and not s.order.terminal else set()
        if {o.client_id for o in open_orders} != expected_orders:
            raise RuntimeError("Untracked broker orders exist; use a dedicated paper account")
        s.reconciled = True
        s.error = None
        self.persist()

    def apply_order(self, order: Order):
        s = self.state
        if order.filled_qty == 1:
            if order.filled_price <= 0:
                raise RuntimeError("Filled order has no valid fill price")
            if order.side == "buy":
                if not s.position:
                    if s.order_contract is None:
                        raise RuntimeError("Entry fill lacks persisted contract metadata")
                    s.position = Position(
                        contract=s.order_contract, entry_price=order.filled_price,
                        entry_time=order.updated_at, entry_fee=s.settings.estimated_fee_per_side,
                        settings=s.settings.model_copy(deep=True), config_version=s.config_version,
                    )
                    s.realized = money(s.realized - s.position.entry_fee)
                    s.entries_today += 1
                    s.last_entry_at = order.updated_at
                s.order = None
                s.order_contract = None
                self.persist()
            elif s.position:
                p = s.position
                fee = p.settings.estimated_fee_per_side
                pnl = money((order.filled_price - p.entry_price) * 100 - p.entry_fee - fee)
                s.realized = money(s.realized + (order.filled_price - p.entry_price) * 100 - fee)
                trade = {
                    "id": order.client_id, "symbol": p.contract.symbol, "kind": p.contract.kind,
                    "entry_time": p.entry_time.isoformat(), "exit_time": order.updated_at.isoformat(),
                    "entry_price": p.entry_price, "exit_price": order.filled_price, "qty": 1,
                    "pnl": pnl, "fees": money(p.entry_fee + fee), "reason": order.reason,
                    "config_version": p.config_version, "settings": p.settings.model_dump(),
                    "provider": s.provider, "feed_quality": s.feed_quality,
                }
                s.position, s.order, s.order_contract = None, None, None
                self.persist(trade=trade)
            return
        if order.terminal:
            self.store.event("order_terminal", order.model_dump(mode="json"))
            if order.status == "rejected":
                s.skip_reason = "Broker rejected order; check paper account permissions and buying power"
            s.order, s.order_contract = None, None
            self.persist()

    async def submit_intent(self):
        s = self.state
        order = s.order
        if order is None:
            return
        try:
            result = await self.broker.submit(order)
            result.reason = order.reason
            s.order = result
            self.apply_order(result)
        except httpx.HTTPStatusError as error:
            # Duplicate client IDs may surface as 422 after a response was lost.
            found = await self.broker.lookup(order.client_id)
            if found:
                found.reason = order.reason
                s.order = found
                self.apply_order(found)
            elif 400 <= error.response.status_code < 500 and error.response.status_code != 429:
                order.status = "rejected"
                self.apply_order(order)
            else:
                order.status = "unknown"
                s.reconciled = False
                raise
        except (httpx.TransportError, TimeoutError):
            order.status = "unknown"
            s.reconciled = False
            raise
        finally:
            self.persist()

    async def place(self, contract: Contract, side: str, price: float, at: datetime, reason: str):
        s = self.state
        if s.order:
            raise RuntimeError("Cannot place another order while an order is unresolved")
        s.order = Order(
            client_id=f"zdt-{uuid.uuid4().hex[:28]}", symbol=contract.symbol, side=side,
            limit_price=tick_price(price, contract.tick, buy=side == "buy"),
            created_at=at, updated_at=at, reason=reason,
        )
        s.order_contract = contract
        self.persist()  # Durable before the external write.
        self.store.record("order", s.order.model_dump(mode="json"))
        await self.submit_intent()

    async def poll_order(self, at: datetime):
        s = self.state
        if not s.order:
            return
        order = await self.broker.lookup(s.order.client_id)
        if order is None:
            s.reconciled = False
            s.error = "Broker order not yet found; outcome unresolved"
            return
        order.reason = s.order.reason
        s.order = order
        self.apply_order(order)
        if not s.order:
            return
        age = (at - order.created_at).total_seconds()
        # Never replace until cancellation/fill is observed terminal on a later lookup.
        if age >= (5 if order.side == "buy" else 3) or (s.flatten_requested and order.side == "buy"):
            await self.broker.cancel(order)

    def activate_pending(self):
        s = self.state
        if s.position or s.order or not s.pending_settings:
            return
        old, new = s.settings, s.pending_settings
        s.settings, s.pending_settings = new, None
        s.config_version += 1
        s.previous_qualifying = False
        if (old.lookback, old.momentum_bars, old.extended_hours) != (
            new.lookback, new.momentum_bars, new.extended_hours
        ):
            # Re-fetch historical bars rather than reseeding from only the chart buffer.
            self.indicator = BiasIndicator(new)
            s.last_bar, s.bars = None, []
            s.bias.ready = False
        else:
            self.indicator.settings = new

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
                elif kind == "resume":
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
                self.persist()
                self.store.acknowledge(command["id"], result)
            except (ValueError, KeyError) as error:
                self.store.acknowledge(command["id"], str(error), rejected=True)

    async def on_bar(self, bar: Bar, at: datetime, contracts: list[Contract],
                     quotes: dict[str, Quote], *, entries: bool = True):
        s = self.state
        if bar.available_at > at or (s.last_bar and bar.timestamp <= s.last_bar.timestamp):
            return
        local = bar.timestamp.astimezone(ET)
        clock = local.hour * 60 + local.minute
        low, high = (240, 1200) if s.settings.extended_hours else (570, 960)
        if bar.interpolated or not low <= clock < high:
            return
        previous = s.last_bar
        s.bias = self.indicator.update(bar)
        s.last_bar = bar
        if s.forming_candle and s.forming_candle.timestamp <= bar.timestamp:
            s.forming_candle = None
        s.bars = (s.bars + [bar])[-360:]
        alignment = entry_alignment(s.bias, bar)
        signal = qualifying(s.settings, s.bias, bar, previous)
        was_qualifying = s.previous_qualifying and s.previous_direction == s.bias.direction
        s.previous_qualifying = signal
        s.previous_direction = s.bias.direction
        self.store.record("bar", {**bar.model_dump(mode="json"),
                                  "bias": s.bias.model_dump(mode="json"),
                                  "entry_alignment": alignment.model_dump(mode="json"),
                                  "provider": s.provider, "quality": s.feed_quality,
                                  "config_version": s.config_version, "warmup": not entries})
        if not entries:
            return
        self.roll_session(at)
        if (at - bar.available_at).total_seconds() > 30:
            s.skip_reason = "Delayed candle; recording only"
            return
        blocked = entry_block(s, at, allow_indicative=self.allow_indicative)
        if blocked:
            s.skip_reason = blocked
            return
        if s.settings.require_alignment and alignment.status != "aligned":
            s.skip_reason = "Alignment filter: " + "; ".join(alignment.reasons)
            return
        if not signal or was_qualifying:
            s.skip_reason = "Waiting for a new qualifying signal"
            return
        if not contracts:
            s.skip_reason = "No eligible SPY 0DTE contracts returned by market-data provider"
            return
        if not quotes:
            s.skip_reason = "No option quotes returned for eligible contracts"
            return
        selected = choose_contract(contracts, quotes, direction=s.bias.direction, spot=bar.close,
                                   at=at, state=s)
        if selected is None:
            s.skip_reason = "No affordable contract meets spread, distance, liquidity, and risk filters"
            return
        contract, quote = selected
        if quote.quality != "real" and not self.allow_indicative:
            s.skip_reason = "Option quote is not real market data"
            return
        account = await self.broker.account()
        if not account["active"] or account["options_level"] < 2:
            s.skip_reason = "Paper account needs active trading and long-option approval"
            return
        if account["buying_power"] < quote.ask * 100 + 2 * s.settings.estimated_fee_per_side:
            s.skip_reason = "Broker options buying power is insufficient"
            return
        s.skip_reason = "Entry submitted"
        await self.place(contract, "buy", quote.ask, at, f"{s.settings.entry_preset}: {s.bias.direction}")

    async def manage(self, quotes: dict[str, Quote], at: datetime):
        s = self.state
        self.roll_session(at)
        await self.poll_order(at)
        p = s.position
        quote = quotes.get(p.contract.symbol) if p else None
        if p and quote and quote.valid and quote.fresh(at, p.settings.quote_max_age_seconds):
            p.last_bid, p.last_quote_at = quote.bid, quote.timestamp
        limit = p.settings.daily_loss_limit if p else s.settings.daily_loss_limit
        if s.day_pnl <= -limit:
            s.halted_date = at.astimezone(ET).date().isoformat()
            s.paused, s.pause_reason = True, "Daily loss limit"
        if p:
            reason = exit_reason(p, quote, at, s.bias, flatten=s.flatten_requested,
                                 daily_halt=s.halted_date == s.session_date)
            if reason and not s.order:
                if quote is None or not quote.valid or not quote.fresh(
                    at, p.settings.quote_max_age_seconds
                ):
                    s.error = f"{reason}: awaiting fresh executable bid; position remains open"
                else:
                    await self.place(p.contract, "sell", quote.bid, at, reason)
        if not s.position and not s.order:
            if s.flatten_requested:
                s.flatten_requested = False
                s.pause_reason = "Confirmed flat; trading remains paused"
            self.activate_pending()
        s.heartbeat = at
        self.persist()


async def run_engine(store: Store, broker: Broker, provider, stop: asyncio.Event,
                     *, fallback=None, allow_indicative=False, bar_request_timeout_seconds=45):
    engine = Engine(store, broker, allow_indicative=allow_indicative)
    s = engine.state
    s.provider, s.feed_quality = provider.name, provider.quality
    last_bars = last_reconcile = last_contracts = now_utc() - timedelta(days=1)
    contracts: list[Contract] = []
    bars_task: asyncio.Task | None = None
    bars_revision = s.settings_revision
    contracts_task: asyncio.Task | None = None
    requested_contract_distance: float | None = None
    live_task: asyncio.Task | None = None
    last_live = now_utc()-timedelta(days=1)
    exiting = False
    shutdown_deadline = None
    engine.persist()
    while True:
        at = now_utc()
        if stop.is_set() and not exiting:
            exiting = True
            shutdown_deadline = at + timedelta(seconds=60)
            s.paused, s.pause_reason, s.flatten_requested = True, "Graceful shutdown", True
            engine.persist()
        try:
            await engine.commands(at)
            if (at - last_reconcile).total_seconds() >= 15 or not s.reconciled:
                try:
                    await engine.reconcile()
                except Exception as error:
                    s.reconciled = False
                    s.error = f"{type(error).__name__}: broker reconciliation required"
                    log.error("Broker reconciliation failed (%s)", type(error).__name__)
                last_reconcile = at
            if (bars_task and not bars_task.done() and s.market_data_requested_at
                and (at-s.market_data_requested_at).total_seconds() > bar_request_timeout_seconds):
                bars_task.cancel()
                await asyncio.gather(bars_task, return_exceptions=True)
                bars_task = None
                last_bars = at-timedelta(seconds=10)
                s.connected = False
                s.error = "Market-data request timed out; reconnecting"
                store.event("market_data_timeout", {"timeout_seconds": bar_request_timeout_seconds})
                if hasattr(provider, "reset"):
                    await provider.reset()
            symbols = [s.position.contract.symbol] if s.position else []
            quotes = {}
            # Exits never wait for a historical warmup or chain scan.
            if symbols:
                try:
                    quotes = await provider.quotes(symbols)
                except Exception:
                    if fallback is None:
                        raise
                    quotes = await fallback.quotes(symbols)
                    s.error = "Primary feed failed; Alpaca quotes used only for closing management"
                for q in quotes.values():
                    store.record("quote", q.model_dump(mode="json"))
            await engine.manage(quotes, now_utc())
            if live_task and live_task.done():
                try:
                    engine.observe_spot(live_task.result(), now_utc())
                except Exception as error:
                    s.live_quote_error = f"Live price unavailable ({type(error).__name__})"
                finally:
                    live_task = None
            local = at.astimezone(ET)
            minute = local.hour*60+local.minute
            live_session = local.weekday() < 5 and (
                240 <= minute < 1200 if s.settings.extended_hours else 570 <= minute < 960
            )
            if (not exiting and live_session and live_task is None and hasattr(provider, "spot_quote")
                and (at-last_live).total_seconds() >= 2):
                live_task = asyncio.create_task(asyncio.wait_for(provider.spot_quote(), timeout=30))
                last_live = at
            if contracts_task and contracts_task.done():
                try:
                    found = contracts_task.result()
                    if requested_contract_distance == s.settings.max_strike_distance_pct:
                        contracts = found
                        store.record("contracts", {"known_at": now_utc().isoformat(),
                            "max_distance_pct": requested_contract_distance, "contracts": [
                                c.model_dump(mode="json") for c in contracts
                            ]})
                finally:
                    contracts_task = None
            if bars_task and bars_task.done():
                try:
                    bars = bars_task.result() if bars_revision == s.settings_revision else []
                    s.market_data_received_at = now_utc()
                    s.connected = True
                    if bars:
                        spot = bars[-1].close
                        if (((at - last_contracts).total_seconds() >= 60
                             or requested_contract_distance != s.settings.max_strike_distance_pct)
                            and not s.position and contracts_task is None):
                            requested_contract_distance = s.settings.max_strike_distance_pct
                            contracts_task = asyncio.create_task(provider.contracts(
                                spot, at, max_distance_pct=requested_contract_distance
                            ))
                            last_contracts = at
                        if not s.position and not s.paused:
                            candidates = [c.symbol for c in contracts if abs(c.strike - spot) / spot
                                          <= s.settings.max_strike_distance_pct / 100]
                            quotes.update(await provider.quotes(candidates))
                            for q in quotes.values():
                                store.record("quote", q.model_dump(mode="json"))
                        completed = [b for b in bars if b.available_at <= now_utc()]
                        for index, bar in enumerate(completed):
                            await engine.on_bar(bar, now_utc(), contracts, quotes,
                                                entries=index == len(completed) - 1)
                        await engine.manage(quotes, now_utc())
                except Exception:
                    s.connected = False
                    raise
                finally:
                    bars_task = None
            if not exiting and bars_task is None and (at - last_bars).total_seconds() >= 10:
                bars_task = asyncio.create_task(provider.bars(
                    s.last_bar.timestamp if s.last_bar else None, at
                ))
                bars_revision = s.settings_revision
                s.market_data_requested_at = at
                last_bars = at
            s.heartbeat = now_utc()
            if s.error and s.reconciled and s.connected and not s.position:
                s.error = None
        except Exception as error:
            # Do not log HTTP URLs/headers or OAuth payloads, which can contain credentials.
            s.error = f"{type(error).__name__}: broker/data operation failed; entries blocked"
            s.connected = False
            log.error("Engine operation failed (%s)", type(error).__name__)
        finally:
            engine.persist()
        if exiting and not s.position and not s.order:
            break
        if shutdown_deadline and now_utc() >= shutdown_deadline:
            s.error = "Shutdown deadline: broker exposure may remain; inspect paper account"
            engine.persist()
            log.error(s.error)
            break
        if at.minute % 15 == 0:
            store.prune()
        await asyncio.sleep(1)
    for task in (bars_task, contracts_task, live_task):
        if task:
            task.cancel()
    await asyncio.gather(*(t for t in (bars_task, contracts_task, live_task) if t), return_exceptions=True)
    return engine
