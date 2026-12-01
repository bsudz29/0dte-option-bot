import asyncio
from datetime import timedelta

import pytest

from tests.test_engine import filled_entry
from zero_dte.broker import ReplayBroker
from zero_dte.engine import Engine
from zero_dte.models import Bias
from zero_dte.storage import Store


@pytest.mark.parametrize('reason,bid,fields,bias', [
    ('Initial stop', .40, {}, 'flat'),
    ('Trailing stop', .58, {'high_bid': .70, 'trailing_active': True}, 'flat'),
    ('Break-even stop', .50, {'break_even_active': True}, 'flat'),
    ('Take profit', .65, {}, 'flat'),
    ('Opposite bias', .50, {}, 'short'),
])
async def test_exit_survives_cancel_rebound_restart(tmp_path, contract, quote, at,
                                                  reason, bid, fields, bias):
    store, broker = Store(tmp_path), ReplayBroker()
    engine = Engine(store, broker)
    engine.state.connected = True
    await filled_entry(engine, broker, contract, at)
    p = engine.state.position
    p.settings.take_profit_pct = 20
    for key, value in fields.items():
        setattr(p, key, value)
    engine.state.bias = Bias(direction=bias)
    trigger = quote.model_copy(update={'bid': bid, 'ask': bid + .01})
    await engine.manage({contract.symbol: trigger}, at)
    assert p.closing_reason == reason
    original = engine.state.order.client_id
    await broker.cancel(engine.state.order)
    restored = Engine(store, broker)
    restored.state.bias = Bias()
    rebound = quote.model_copy(update={'bid': .55, 'ask': .56,
                                       'timestamp': at + timedelta(seconds=1)})
    await restored.manage({contract.symbol: rebound}, at + timedelta(seconds=1))
    assert restored.state.position.closing_reason == reason
    assert restored.state.order.client_id != original
    assert restored.state.order.reason == reason


async def test_rejected_sell_backoff_is_durable_and_cannot_hot_loop(tmp_path, contract, quote, at):
    class Reject(ReplayBroker):
        async def submit(self, order):
            result = await super().submit(order)
            if order.side == 'sell':
                result.status = 'rejected'
            return result
    store, broker = Store(tmp_path), Reject()
    engine = Engine(store, broker)
    await filled_entry(engine, broker, contract, at)
    engine.state.flatten_requested = True
    await engine.manage({contract.symbol: quote}, at)
    assert engine.state.position.exit_rejections == 1
    restored = Engine(store, broker)
    for delta in (.5, 1, 1.5):
        await restored.manage({contract.symbol: quote}, at + timedelta(seconds=delta))
    assert len(broker.orders) == 2
    await restored.manage({contract.symbol: quote}, at + timedelta(seconds=2))
    assert len(broker.orders) == 3
    assert restored.state.position.exit_rejections == 2
    assert restored.state.position.next_exit_retry_at == at + timedelta(seconds=6)


async def test_shutdown_guard_at_submission_prevents_broker_write(tmp_path, contract, at):
    stop, broker = asyncio.Event(), ReplayBroker()
    engine = Engine(Store(tmp_path), broker, stop=stop)
    stop.set()
    await engine.place(contract, 'buy', .5, at, 'entry')
    assert not broker.orders and engine.state.order is None


@pytest.mark.parametrize('status', ['stopped', 'suspended', 'done_for_day', 'replaced'])
async def test_inactive_order_is_retained_without_replacement(tmp_path, contract, at, status):
    broker = ReplayBroker()
    engine = Engine(Store(tmp_path), broker)
    await engine.place(contract, 'buy', .5, at, 'entry')
    engine.state.order.status = status
    broker.orders[engine.state.order.client_id].status = status
    identifier = engine.state.order.client_id
    await engine.poll_order(at + timedelta(seconds=10))
    assert engine.state.order.client_id == identifier
    assert not engine.state.order.terminal
    assert engine.state.paused


async def test_late_sell_fill_after_cancel_never_places_duplicate(tmp_path, contract, quote, at):
    broker, store = ReplayBroker(), Store(tmp_path)
    engine = Engine(store, broker)
    await filled_entry(engine, broker, contract, at)
    engine.state.flatten_requested = True
    await engine.manage({contract.symbol:quote}, at)
    identifier = engine.state.order.client_id
    await engine.poll_order(at + timedelta(seconds=3))
    # A cancel request does not authorize replacement until a later observation.
    broker.fill(identifier, .49, at + timedelta(seconds=3))
    restored = Engine(store, broker)
    await restored.manage({contract.symbol:quote}, at + timedelta(seconds=4))
    assert restored.state.position is None and restored.state.order is None
    assert len(broker.orders) == 2 and len(store.recent('trades')) == 1
    await restored.reconcile()
    assert len(store.recent('trades')) == 1


async def test_fresh_exit_quote_clears_only_the_owned_waiting_error(tmp_path, contract, quote, at):
    broker = ReplayBroker()
    engine = Engine(Store(tmp_path), broker)
    await filled_entry(engine, broker, contract, at)
    engine.state.flatten_requested = True
    await engine.manage({}, at)
    assert 'awaiting fresh' in engine.state.error
    await engine.manage({contract.symbol:quote}, at + timedelta(seconds=1))
    assert engine.state.order.side == 'sell' and engine.state.error is None
    engine.state.error = 'Broker reconciliation required'
    await engine.manage({contract.symbol:quote}, at + timedelta(seconds=2))
    assert engine.state.error == 'Broker reconciliation required'


@pytest.mark.parametrize('cooldown', [True, False], ids=['cooldown', 'unverified-exposure'])
async def test_standalone_retry_wait_persists_heartbeat_and_status(
    tmp_path, contract, quote, at, cooldown,
):
    broker, store = ReplayBroker(), Store(tmp_path)
    engine = Engine(store, broker)
    await filled_entry(engine, broker, contract, at)
    p = engine.state.position
    p.closing_reason = 'Initial stop'
    p.exit_rejections = 1
    p.next_exit_retry_at = at + timedelta(seconds=2 if cooldown else -1)
    engine.state.heartbeat = at - timedelta(seconds=5)
    engine.persist()

    await engine.manage({contract.symbol:quote}, at, poll=False)

    saved = store.load_state()
    assert saved.heartbeat == at
    assert saved.position.last_bid == quote.bid
    assert saved.position.closing_reason == 'Initial stop'
    assert saved.position.next_exit_retry_at == p.next_exit_retry_at
    assert saved.order is None and len(broker.orders) == 1
    if not cooldown:
        assert saved.reconciled is False
        assert saved.error == 'Closing retry awaiting matching broker exposure and no open orders'
