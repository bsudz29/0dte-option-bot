import uuid
from datetime import timedelta

import httpx
import pytest

from zero_dte.broker import ReplayBroker
from zero_dte.engine import Engine
from zero_dte.models import Settings
from zero_dte.rules import ET
from zero_dte.storage import Store

from .conftest import candle
from .test_alignment import bias_for


class FixedIndicator:
    def update(self, _):
        return bias_for()

    def dump(self):
        return {}


def prepare(store, broker, at, symbol):
    engine = Engine(store, broker)
    engine.state.settings = Settings(symbol=symbol, entry_preset="probable_breakout",
                                     cooldown_minutes=0)
    engine.state.paused, engine.state.connected = False, True
    engine.state.reconciled, engine.state.feed_quality = True, "real"
    engine.state.session_date = at.astimezone(ET).date().isoformat()
    engine.indicator = FixedIndicator()
    engine.state.last_bar = candle(at-timedelta(minutes=2), close=714.8, symbol=symbol)
    return engine


async def signal_bar(engine, contract, quote, at, index, *, close=None):
    moment = at+timedelta(minutes=index)
    price = close if close is not None else 715+index*.2
    bar = candle(moment-timedelta(minutes=1), close=price, symbol=contract.underlying)
    fresh = quote.model_copy(update={"symbol": contract.symbol, "timestamp": moment})
    await engine.on_bar(bar, moment, [contract], {contract.symbol: fresh})


async def terminal(engine, status, at):
    order = engine.state.order
    engine.broker.orders[order.client_id] = order.model_copy(update={"status": status})
    await engine.poll_order(at)


@pytest.mark.parametrize("symbol", ["SPY", "QQQ", "IWM"])
@pytest.mark.parametrize("status", ["canceled", "expired"])
async def test_one_retry_survives_restart_and_third_attempt_is_blocked(
    tmp_path, at, contract, quote, symbol, status
):
    store, broker = Store(tmp_path), ReplayBroker()
    contract = contract.model_copy(update={"underlying": symbol,
                                          "symbol": symbol+contract.symbol[3:]})
    engine = prepare(store, broker, at, symbol)
    await signal_bar(engine, contract, quote, at, 0)
    original = engine.state.entry_signal.id
    assert engine.state.entry_signal.attempts == 1
    assert engine.state.order.signal_id == original
    await terminal(engine, status, at+timedelta(seconds=6))
    assert engine.state.entry_signal.retry_pending

    restored = Engine(store, broker)
    restored.indicator = FixedIndicator()
    restored.state.connected = True
    await restored.reconcile()
    assert restored.state.entry_signal.id == original
    assert restored.state.entry_signal.attempts == 1
    await signal_bar(restored, contract, quote, at, 1)
    assert len(broker.orders) == 2
    assert restored.state.order.signal_id == original
    assert restored.state.entry_signal.attempts == 2
    await terminal(restored, status, at+timedelta(minutes=1, seconds=6))

    again = Engine(store, broker)
    again.indicator = FixedIndicator()
    again.state.connected = True
    await again.reconcile()
    await signal_bar(again, contract, quote, at, 2)
    assert len(broker.orders) == 2 and again.state.order is None
    assert again.state.entry_signal.attempts == 2
    # A non-breakout candle ends the original event.
    await signal_bar(again, contract, quote, at, 3, close=715.4)
    assert again.state.entry_signal is None
    await signal_bar(again, contract, quote, at, 4)
    assert len(broker.orders) == 3
    assert again.state.entry_signal.id != original
    assert again.state.entry_signal.attempts == 1


async def test_attempt_and_order_identity_are_durable_before_external_submission(tmp_path, at, contract, quote):
    class CrashBeforeSubmit(ReplayBroker):
        crashed = False
        async def submit(self, order):
            if not self.crashed:
                self.crashed = True
                raise RuntimeError("Process stopped before submission")
            return await super().submit(order)
    store, broker = Store(tmp_path), CrashBeforeSubmit()
    engine = prepare(store, broker, at, "SPY")
    with pytest.raises(RuntimeError, match="Process stopped"):
        await signal_bar(engine, contract, quote, at, 0)
    saved, _ = store.load()
    assert saved.order.status == "unknown"
    assert saved.entry_signal.attempts == 1
    assert saved.order.signal_id == saved.entry_signal.id
    original_id = saved.order.client_id
    for _ in range(2):
        restored = Engine(store, broker)
        with pytest.raises(RuntimeError, match="reconciliation"):
            await restored.reconcile()
        assert restored.state.paused and not restored.state.reconciled
        assert restored.state.order.status == "unknown"
        assert restored.state.order.client_id == original_id
        assert restored.state.order.signal_id == saved.entry_signal.id
        assert restored.state.entry_signal.attempts == 1
        assert not broker.orders


async def test_unknown_submission_and_late_fill_cannot_create_a_retry(tmp_path, at, contract, quote):
    class LostResponse(ReplayBroker):
        async def submit(self, order):
            await super().submit(order)
            raise httpx.ReadTimeout("Response lost")
    store, broker = Store(tmp_path), LostResponse()
    engine = prepare(store, broker, at, "SPY")
    with pytest.raises(httpx.ReadTimeout):
        await signal_bar(engine, contract, quote, at, 0)
    assert engine.state.order.status == "unknown"
    original_id = engine.state.order.client_id
    signal_id = engine.state.entry_signal.id
    restored = Engine(store, broker)
    restored.indicator = FixedIndicator()
    restored.state.connected = True
    await restored.reconcile()
    assert restored.state.order.client_id == original_id
    assert restored.state.order.signal_id == signal_id
    # Cancellation request is followed by a fill before terminal confirmation.
    await restored.poll_order(at+timedelta(seconds=6))
    assert restored.state.order is not None
    broker.fill(original_id, .5, at+timedelta(seconds=6))
    await restored.poll_order(at+timedelta(seconds=7))
    assert restored.state.position and restored.state.entries_today == 1
    await signal_bar(restored, contract, quote, at, 1)
    assert len(broker.orders) == 1
    assert not restored.state.entry_signal.retry_pending


async def test_rejection_pauses_until_explicit_resume_after_reconciliation(tmp_path, at, contract, quote):
    store, broker = Store(tmp_path), ReplayBroker()
    engine = prepare(store, broker, at, "SPY")
    await signal_bar(engine, contract, quote, at, 0)
    await terminal(engine, "rejected", at+timedelta(seconds=1))
    assert engine.state.paused and not engine.state.reconciled
    assert "operator review" in engine.state.pause_reason

    restored = Engine(store, broker)
    restored.indicator = FixedIndicator()
    restored.state.connected = True
    await signal_bar(restored, contract, quote, at, 1, close=715)
    await signal_bar(restored, contract, quote, at, 2)
    assert restored.state.paused and len(broker.orders) == 1
    # Reconciliation on its own does not clear the operator pause.
    await restored.reconcile()
    assert restored.state.paused
    store.command(str(uuid.uuid4()), "resume", {})
    await restored.commands(at+timedelta(minutes=2))
    assert not restored.state.paused


@pytest.mark.parametrize("block", ["paused", "daily_halt", "stale_quote", "cutoff"])
async def test_retry_retains_all_normal_entry_checks(tmp_path, at, contract, quote, block):
    engine = prepare(Store(tmp_path), ReplayBroker(), at, "SPY")
    await signal_bar(engine, contract, quote, at, 0)
    await terminal(engine, "canceled", at+timedelta(seconds=6))
    if block == "paused":
        engine.state.paused = True
    elif block == "daily_halt":
        engine.state.halted_date = at.astimezone(ET).date().isoformat()
    moment = at+timedelta(minutes=1)
    if block == "cutoff":
        moment = at.astimezone(ET).replace(hour=15, minute=30)
    q = quote.model_copy(update={"timestamp": moment-timedelta(seconds=11)
                                if block == "stale_quote" else moment})
    await engine.on_bar(candle(moment-timedelta(minutes=1), close=715.2), moment,
                        [contract], {q.symbol: q})
    assert len(engine.broker.orders) == 1
    assert engine.state.entry_signal.attempts == 1


async def test_old_order_cancellation_cannot_rearm_a_different_signal(tmp_path, at, contract, quote):
    engine = prepare(Store(tmp_path), ReplayBroker(), at, "SPY")
    await signal_bar(engine, contract, quote, at, 0)
    original = engine.state.entry_signal.id
    await signal_bar(engine, contract, quote, at, 1, close=715)
    await signal_bar(engine, contract, quote, at, 2)
    current = engine.state.entry_signal
    assert current.id != original and current.attempts == 0
    await terminal(engine, "canceled", at+timedelta(minutes=2, seconds=1))
    assert not current.retry_pending


async def test_settings_and_session_changes_reset_the_signal_identity(tmp_path, at, contract, quote):
    engine = prepare(Store(tmp_path), ReplayBroker(), at, "SPY")
    await signal_bar(engine, contract, quote, at, 0)
    await terminal(engine, "canceled", at+timedelta(seconds=6))
    original = engine.state.entry_signal.id
    engine.state.pending_settings = engine.state.settings.model_copy(update={"max_premium": 59})
    engine.activate_pending()
    assert engine.state.entry_signal is None
    await signal_bar(engine, contract, quote, at, 1)
    assert engine.state.entry_signal.id != original
    engine.roll_session(at+timedelta(days=1))
    assert engine.state.entry_signal is None


async def test_canceling_an_exit_does_not_rearm_an_entry(tmp_path, at, contract, quote):
    engine = prepare(Store(tmp_path), ReplayBroker(), at, "SPY")
    await signal_bar(engine, contract, quote, at, 0)
    engine.broker.fill(engine.state.order.client_id, .5, at)
    await engine.poll_order(at)
    await engine.place(contract, "sell", .49, at, "Initial stop")
    await terminal(engine, "canceled", at+timedelta(seconds=4))
    assert engine.state.position
    assert not engine.state.entry_signal.retry_pending
    assert engine.state.entry_signal.attempts == 1


@pytest.mark.parametrize("status", [408, 409, 422])
@pytest.mark.parametrize("lookup_fails", [False, True])
async def test_ambiguous_http_response_keeps_accepted_order_until_visible(
    tmp_path, at, contract, quote, status, lookup_fails
):
    class EventuallyVisible(ReplayBroker):
        visible = False

        async def submit(self, order):
            await super().submit(order)
            request = httpx.Request("POST", "https://broker.invalid/orders")
            httpx.Response(status, request=request).raise_for_status()

        async def lookup(self, client_id):
            if self.visible:
                return await super().lookup(client_id)
            if lookup_fails:
                raise httpx.ReadTimeout("Lookup timed out")
            return None

    store, broker = Store(tmp_path), EventuallyVisible()
    engine = prepare(store, broker, at, "SPY")
    with pytest.raises(httpx.ReadTimeout if lookup_fails else httpx.HTTPStatusError):
        await signal_bar(engine, contract, quote, at, 0)
    saved, _ = store.load()
    assert saved.order.status == "unknown" and not saved.reconciled
    assert not saved.paused and not saved.entry_signal.retry_pending
    assert saved.order.client_id in broker.orders
    assert saved.order.signal_id == saved.entry_signal.id

    restored = Engine(store, broker)
    with pytest.raises(httpx.ReadTimeout if lookup_fails else RuntimeError):
        await restored.reconcile()
    assert restored.state.entry_signal.attempts == 1
    broker.fill(saved.order.client_id, .5, at)
    broker.visible = True
    await restored.reconcile()
    assert restored.state.position and restored.state.order is None
    assert restored.state.entries_today == 1 and len(broker.orders) == 1


async def test_definitive_submission_refusal_pauses_entries(tmp_path, at, contract, quote):
    class Refused(ReplayBroker):
        async def submit(self, order):
            request = httpx.Request("POST", "https://broker.invalid/orders")
            httpx.Response(403, request=request).raise_for_status()

    store, broker = Store(tmp_path), Refused()
    engine = prepare(store, broker, at, "SPY")
    await signal_bar(engine, contract, quote, at, 0)
    saved, _ = store.load()
    assert saved.paused and not saved.reconciled
    assert "operator review" in saved.pause_reason
    assert saved.order is None and not saved.entry_signal.retry_pending
    assert not broker.orders


@pytest.mark.parametrize(("case", "expected"), [
    ("quote", "Option quote expired before submission"),
    ("bar", "Delayed candle; recording only"),
    ("cutoff", "Outside entry window"),
    ("fresh", "Entry submitted"),
])
async def test_live_retry_checks_time_again_after_account_request(
    tmp_path, at, contract, quote, monkeypatch, case, expected
):
    base = at.astimezone(ET).replace(hour=15, minute=29) if case == "cutoff" else at
    engine = prepare(Store(tmp_path), ReplayBroker(), base-timedelta(minutes=1), "SPY")
    await signal_bar(engine, contract, quote, base-timedelta(minutes=1), 0)
    await terminal(engine, "canceled", base-timedelta(seconds=54))
    current = base + timedelta(seconds=29 if case in {"bar", "cutoff"} else 0)
    monkeypatch.setattr("zero_dte.engine.now_utc", lambda: current)
    q = quote.model_copy(update={"timestamp": current-timedelta(seconds=9 if case == "quote" else 0)})

    async def quotes(_):
        return {q.symbol: q}

    async def account():
        nonlocal current
        current += timedelta(seconds=31 if case == "cutoff" else 2)
        return {"active": True, "options_level": 2, "buying_power": 200}

    monkeypatch.setattr(engine.broker, "account", account)
    await engine.on_bar(candle(base-timedelta(minutes=1), close=715.2), current,
                        [contract], {}, quote_loader=quotes)
    assert engine.state.skip_reason == expected
    if case == "fresh":
        assert engine.state.order.created_at == current and engine.state.entry_signal.attempts == 2
    else:
        assert engine.state.order is None and len(engine.broker.orders) == 1
        assert engine.state.entry_signal.retry_pending and engine.state.entry_signal.attempts == 1


async def test_secondary_market_cancel_rearms_only_that_market_across_restart(tmp_path, at, contract, quote):
    store, broker = Store(tmp_path), ReplayBroker()
    engine = prepare(store, broker, at, "SPY")
    symbols = ["SPY", "QQQ", "IWM"]
    engine.state.settings = engine.state.settings.model_copy(update={"enabled_symbols": symbols})
    contracts = {symbol: contract.model_copy(update={
        "underlying": symbol, "symbol": symbol+contract.symbol[3:],
    }) for symbol in symbols}
    for symbol in symbols:
        engine.indicators[symbol] = FixedIndicator()
        engine.market(symbol).last_bar = candle(at-timedelta(minutes=2), close=714.8, symbol=symbol)

    await signal_bar(engine, contracts["QQQ"], quote, at, 0)
    for symbol in ("SPY", "IWM"):
        await signal_bar(engine, contracts[symbol], quote, at, 0)
    signals = {symbol: engine.market(symbol).entry_signal.id for symbol in symbols}
    assert len(set(signals.values())) == 3
    await terminal(engine, "canceled", at+timedelta(seconds=6))

    restored = Engine(store, broker)
    await restored.reconcile()
    restored.state.connected = True
    # Exercise QQQ's retry first; other unattempted setups remain blocked by its
    # working order rather than being permanently suppressed by their prior candle.
    for symbol in ("QQQ", "SPY", "IWM"):
        signal = restored.market(symbol).entry_signal
        assert signal.id == signals[symbol]
        assert signal.retry_pending == (symbol == "QQQ")
        restored.indicators[symbol] = FixedIndicator()
        await signal_bar(restored, contracts[symbol], quote, at, 1)
        assert signal.attempts == (2 if symbol == "QQQ" else 0)
    assert len(broker.orders) == 2
    assert {o.signal_id for o in broker.orders.values()} == {signals["QQQ"]}
