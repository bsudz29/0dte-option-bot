from datetime import timedelta

import pytest

from zero_dte.broker import ReplayBroker
from zero_dte.engine import Engine
from zero_dte.models import Order, Position, Settings
from zero_dte.storage import Store

from .conftest import candle
from .test_entry_retries import FixedIndicator, prepare, signal_bar


@pytest.mark.parametrize("paused", [True, False])
async def test_missing_buy_intent_cannot_submit_on_restart(tmp_path, at, contract, quote, paused):
    store, broker = Store(tmp_path), ReplayBroker()
    engine = prepare(store, broker, at, "SPY")
    engine.state.order_contract = contract
    engine.state.order = Order(client_id="saved-before-crash", symbol=contract.symbol,
        side="buy", limit_price=.5, created_at=at-timedelta(minutes=5), updated_at=at,
        status="intent", signal_id="original-event")
    engine.state.paused = paused
    engine.persist()
    restored = Engine(store, broker)
    with pytest.raises(RuntimeError, match="Unresolved entry intent"):
        await restored.reconcile()
    assert restored.state.order.client_id == "saved-before-crash"
    assert restored.state.order.status == "unknown"
    assert restored.state.paused
    assert not broker.orders
    # Later broker visibility resolves the original identity; it never causes a new POST.
    broker.orders["saved-before-crash"] = restored.state.order.model_copy(update={"status": "canceled"})
    await restored.reconcile()
    assert restored.state.order is None and restored.state.paused


async def test_recovered_sell_intent_keeps_managing_existing_exposure(tmp_path, at, contract):
    store, broker = Store(tmp_path), ReplayBroker()
    state, _ = store.load()
    state.position = Position(contract=contract, entry_price=.5, entry_time=at,
        entry_fee=.03, settings=Settings(), config_version=1)
    state.order_contract = contract
    state.order = Order(client_id="durable-exit", symbol=contract.symbol, side="sell",
        limit_price=.49, created_at=at, updated_at=at, status="intent")
    broker.held[contract.symbol] = 1
    store.save(state, {})
    restored = Engine(store, broker)
    with pytest.raises(RuntimeError, match="Unresolved closing intent"):
        await restored.reconcile()
    assert restored.state.order.client_id == "durable-exit"
    assert restored.state.order.status == "unknown"
    assert restored.state.position.closing_reason
    assert not broker.orders


async def test_prior_day_warmup_cannot_recreate_yesterdays_signal(tmp_path, at, contract, quote):
    store, broker = Store(tmp_path), ReplayBroker()
    today = at+timedelta(days=1)
    engine = prepare(store, broker, at, "SPY")
    engine.indicator = FixedIndicator()
    engine.state.settings.entry_preset = "confirmed_transition"
    await signal_bar(engine, contract, quote, at, 0)
    previous_id = engine.state.entry_signal.id
    broker.orders.clear()
    engine.state.order, engine.state.order_contract = None, None
    engine.roll_session(today)
    assert engine.state.entry_signal is None
    # Received warmup history advances the indicator but cannot undo the session reset.
    await engine.on_bar(candle(at+timedelta(minutes=1), close=715.2), today,
                        [], {}, entries=False)
    assert engine.state.entry_signal is None
    assert not engine.state.previous_qualifying
    current = contract.model_copy(update={"expiration": today.date(),
        "symbol": f"SPY{today:%y%m%d}C00715000"})
    await signal_bar(engine, current, quote, today, 0)
    assert engine.state.order
    assert engine.state.entry_signal.id != previous_id
    assert engine.state.entry_signal.attempts == 1
