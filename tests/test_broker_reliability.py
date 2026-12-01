import asyncio
import uuid
from datetime import timedelta
from unittest.mock import AsyncMock

import httpx
import pytest

from tests.test_engine import filled_entry
from zero_dte.broker import AlpacaPaperBroker, ReplayBroker, definitive_refusal
from zero_dte.engine import Engine
from zero_dte.models import Order
from zero_dte.storage import Store


@pytest.mark.parametrize('value,valid', [(0, True), ('0.00', True), ('200', True),
    (None, False), ('', False), ('NaN', False), ('inf', False), (-1, False), (True, False)])
async def test_only_explicit_finite_options_buying_power(value, valid):
    broker = AlpacaPaperBroker('test', 'test', transport=httpx.MockTransport(lambda _: httpx.Response(
        200, json={'status': 'ACTIVE', 'options_buying_power': value, 'buying_power': '9999'})))
    try:
        if valid:
            assert (await broker.account())['buying_power'] == float(value)
        else:
            with pytest.raises((ValueError, TypeError)):
                await broker.account()
    finally:
        await broker.close()


@pytest.mark.parametrize('message,expected', [('limit_price must be positive', True),
    ('client_order_id must be unique', False), ('unexpected server error', False)])
def test_422_refusal_requires_validation_evidence(message, expected):
    response = httpx.Response(422, json={'code':42210000, 'message':message},
                              request=httpx.Request('POST', 'https://paper-api.alpaca.markets/v2/orders'))
    assert definitive_refusal(httpx.HTTPStatusError('test', request=response.request, response=response)) == expected


async def test_external_close_is_imported_once_and_pauses(tmp_path, contract, at):
    store, broker = Store(tmp_path), ReplayBroker()
    engine = Engine(store, broker)
    await filled_entry(engine, broker, contract, at)
    order = Order(client_id='external', symbol=contract.symbol, side='sell', limit_price=.60,
                  created_at=at + timedelta(seconds=1), updated_at=at + timedelta(seconds=1))
    await broker.submit(order)
    broker.fill(order.client_id, .60, at + timedelta(seconds=1))
    await engine.reconcile()
    assert engine.state.position is None and engine.state.realized == 9.94
    assert engine.state.paused and 'externally' in engine.state.pause_reason
    assert store.recent('trades')[0]['payload']['reason'] == 'External/broker close reconciled'
    await engine.reconcile()
    assert len(store.recent('trades')) == 1


async def test_confirmed_flat_without_fill_blocks_conflicting_sell(tmp_path, contract, at, quote):
    broker = ReplayBroker()
    engine = Engine(Store(tmp_path), broker)
    await filled_entry(engine, broker, contract, at)
    broker.held.clear()
    with pytest.raises(RuntimeError, match='positions differ'):
        await engine.reconcile()
    engine.state.flatten_requested = True
    await engine.manage({contract.symbol:quote}, at)
    assert len(broker.orders) == 1 and engine.state.position


async def test_unknown_needs_explicit_matching_recovery_and_remains_paused(tmp_path, contract, at):
    broker = ReplayBroker()
    engine = Engine(Store(tmp_path), broker)
    await engine.place(contract, 'buy', .5, at, 'entry')
    identifier = engine.state.order.client_id
    engine.state.order.status = 'unknown'
    broker.orders.clear()
    with pytest.raises(RuntimeError):
        await engine.reconcile()
    assert engine.state.order
    with pytest.raises(ValueError):
        await engine.recover_unknown('different-id')
    await engine.recover_unknown(identifier)
    assert engine.state.order is None and engine.state.paused
    assert engine.store.recent('events')[0]['kind'] == 'unknown_order_recovered'


async def test_stale_background_snapshot_cannot_clear_new_intent(tmp_path, contract, at):
    broker = ReplayBroker()
    engine = Engine(Store(tmp_path), broker)
    snapshot = await engine.observe_broker()
    await engine.place(contract, 'buy', .5, at, 'entry')
    assert await engine.apply_broker_observation(snapshot) is False
    assert engine.state.order is not None


def test_emergency_queue_priority_idempotence_and_stale_resume(tmp_path):
    store = Store(tmp_path)
    resume = str(uuid.uuid4())
    store.command(resume, 'resume', {})
    for _ in range(49):
        store.command(str(uuid.uuid4()), 'pause', {})
    assert store.command(resume, 'resume', {})['id'] == resume
    flatten = str(uuid.uuid4())
    store.command(flatten, 'flatten', {})
    assert store.queued()[0]['id'] == flatten
    assert store.resume_predates_flatten(resume)
    with pytest.raises(ValueError, match='queue full'):
        store.command(str(uuid.uuid4()), 'pause', {})


async def test_slow_reconciliation_does_not_block_exit_management(tmp_path, contract, at, quote, monkeypatch):
    import zero_dte.engine as module
    broker, store, stop = ReplayBroker(), Store(tmp_path), asyncio.Event()
    setup = Engine(store, broker)
    await filled_entry(setup, broker, contract, at)
    setup.state.flatten_requested = True
    setup.persist()
    started = asyncio.Event()
    async def slow_positions():
        started.set()
        await asyncio.Future()
    broker.positions = slow_positions
    class Data:
        name, quality = 'test', 'real'
        reads = 0
        async def bars(self, *args):
            return []
        async def quotes(self, symbols):
            self.reads += 1
            if self.reads > 2:
                current = next(o for o in broker.orders.values() if o.side == 'sell')
                broker.fill(current.client_id, .49, at)
                stop.set()
            return {contract.symbol: quote}
    provider = Data()
    original_sleep = asyncio.sleep
    async def fast_sleep(_):
        await original_sleep(.001)
    monkeypatch.setattr(module.asyncio, 'sleep', fast_sleep)
    monkeypatch.setattr(module, 'now_utc', lambda:at)
    monkeypatch.setattr('zero_dte.feed_recovery.now_utc', lambda:at)
    # Position is still managed even though the initial reconciliation cannot finish.
    result = await asyncio.wait_for(module.run_engine(store, broker, provider, stop), 2)
    assert started.is_set() and provider.reads >= 3
    assert result.state.position is None


async def test_history_failure_keeps_confirmed_flat_sell_guard(tmp_path, contract, quote, at):
    broker = ReplayBroker()
    engine = Engine(Store(tmp_path), broker)
    await filled_entry(engine, broker, contract, at)
    broker.held.clear()
    broker.closed_orders = AsyncMock(side_effect=httpx.ReadTimeout('unavailable'))
    with pytest.raises(RuntimeError):
        await engine.reconcile()
    engine.state.flatten_requested = True
    await engine.manage({contract.symbol:quote}, at)
    assert engine.state.order is None
    assert engine.state.position and engine.confirmed_broker_flat
    restored = Engine(engine.store, broker)
    await restored.manage({contract.symbol:quote}, at)
    assert restored.state.order is None and restored.confirmed_broker_flat


async def test_refusal_evidence_survives_failed_lookup(tmp_path, contract, at):
    class Refused(ReplayBroker):
        async def submit(self, order):
            response = httpx.Response(422, json={'code':42210000, 'message':'limit_price must be positive'},
                request=httpx.Request('POST', 'https://paper-api.alpaca.markets/v2/orders'))
            response.raise_for_status()
        async def lookup(self, client_id):
            raise httpx.ReadTimeout('lookup unavailable')
    broker, store = Refused(), Store(tmp_path)
    engine = Engine(store, broker)
    with pytest.raises(httpx.ReadTimeout):
        await engine.place(contract, 'buy', .5, at, 'entry')
    restored = Engine(store, broker)
    assert restored.state.order.definitive_refusal
    broker.lookup = AsyncMock(return_value=None)
    await restored.reconcile()
    assert restored.state.order is None and restored.state.paused


async def test_replacement_chain_is_followed_with_identity_validation(tmp_path, contract, at):
    broker = ReplayBroker()
    engine = Engine(Store(tmp_path), broker)
    await engine.place(contract, 'buy', .5, at, 'entry')
    old = engine.state.order
    old.broker_id, old.status, old.replaced_by = 'old', 'replaced', 'new'
    replacement = old.model_copy(update={'client_id':'replacement', 'broker_id':'new',
        'replaces':'old','replaced_by':None,'status':'new'})
    broker.orders[replacement.client_id] = replacement
    await engine.poll_order(at)
    assert engine.state.order.client_id == 'replacement'
    assert engine.state.order.reason == 'entry'


async def test_resume_in_later_batch_cannot_undo_flatten(tmp_path, at):
    store, broker = Store(tmp_path), ReplayBroker()
    engine = Engine(store, broker)
    engine.state.connected = engine.state.reconciled = True
    engine.state.paused = False
    for _ in range(20):
        store.command(str(uuid.uuid4()), 'pause', {})
    resume = str(uuid.uuid4())
    store.command(resume, 'resume', {})
    for _ in range(29):
        store.command(str(uuid.uuid4()), 'pause', {})
    store.command(str(uuid.uuid4()), 'flatten', {})
    await engine.commands(at)
    await engine.manage({}, at)  # Already flat: the Flatten flag can now clear.
    assert not engine.state.flatten_requested
    await engine.commands(at)
    assert engine.state.paused
    with store.connection() as db:
        row = db.execute('SELECT status,result FROM commands WHERE id=?', (resume,)).fetchone()
    assert row['status'] == 'rejected' and 'predates' in row['result']


async def test_conflicting_observation_revokes_retry_approval(tmp_path, contract, quote, at):
    broker = ReplayBroker()
    engine = Engine(Store(tmp_path), broker)
    await filled_entry(engine, broker, contract, at)
    p = engine.state.position
    p.closing_reason, p.exit_rejections = 'Initial stop', 1
    p.next_exit_retry_at = at + timedelta(seconds=2)
    await engine.reconcile()
    assert engine.retry_verified is not None
    await broker.submit(Order(client_id='manual-close',symbol=contract.symbol,side='sell',
        limit_price=.49,created_at=at,updated_at=at))
    with pytest.raises(RuntimeError, match='Untracked'):
        await engine.reconcile()
    await engine.manage({contract.symbol:quote},at+timedelta(seconds=3),poll=False)
    assert engine.state.order is None
    assert len(await broker.open_orders()) == 1
    assert engine.retry_verified is None


async def test_retry_approval_expires_and_is_consumed(tmp_path, contract, quote, at, monkeypatch):
    import zero_dte.engine as module
    clock = 100.0
    monkeypatch.setattr(module, 'monotonic', lambda:clock)
    broker = ReplayBroker()
    engine = Engine(Store(tmp_path), broker)
    await filled_entry(engine, broker, contract, at)
    p = engine.state.position
    p.closing_reason, p.exit_rejections = 'Initial stop', 1
    p.next_exit_retry_at = at
    await engine.reconcile()
    clock += 6
    await engine.manage({contract.symbol:quote},at,poll=False)
    assert engine.state.order is None and engine.retry_verified is None
    await engine.reconcile()
    await engine.manage({contract.symbol:quote},at,poll=False)
    assert engine.state.order.side == 'sell' and engine.retry_verified is None


async def test_malformed_submit_response_is_recoverable_unknown(tmp_path, contract, at):
    class InvalidResponse(ReplayBroker):
        async def submit(self, order):
            raise ValueError('Invalid JSON in success response')
    broker = InvalidResponse()
    engine = Engine(Store(tmp_path),broker)
    with pytest.raises(ValueError):
        await engine.place(contract,'buy',.5,at,'entry')
    identifier = engine.state.order.client_id
    assert engine.state.order.status == 'unknown' and engine.state.paused
    await engine.recover_unknown(identifier)
    assert engine.state.order is None and engine.state.paused


@pytest.mark.parametrize('side',['buy','sell'])
async def test_live_restart_missing_intent_becomes_recoverable_unknown(tmp_path, contract, at, monkeypatch, side):
    import zero_dte.engine as module
    from zero_dte.models import Position, Settings
    clock = at
    broker, store, stop = ReplayBroker(), Store(tmp_path), asyncio.Event()
    state = store.load_state()
    state.order_contract = contract
    state.order = Order(client_id='saved-intent',symbol=contract.symbol,side=side,
        limit_price=.5,created_at=at,updated_at=at)
    if side == 'sell':
        state.position = Position(contract=contract,entry_price=.5,entry_time=at,
            entry_fee=.03,settings=Settings(),config_version=1)
        broker.held[contract.symbol] = 1
    store.save(state,{})
    class Data:
        name,quality='test','real'
        async def bars(self,*args):
            stop.set()
            return []
        async def quotes(self,*args):
            return {}
    original_sleep = asyncio.sleep
    async def advance(_):
        nonlocal clock
        clock += timedelta(seconds=20)
        await original_sleep(.001)
    monkeypatch.setattr(module,'now_utc',lambda:clock)
    monkeypatch.setattr(module.asyncio,'sleep',advance)
    result = await asyncio.wait_for(module.run_engine(store,broker,Data(),stop),2)
    assert result.state.order.status == 'unknown' and result.state.paused
    assert result.state.order.client_id == 'saved-intent' and not broker.orders
    await result.recover_unknown('saved-intent')
    assert result.state.order is None
