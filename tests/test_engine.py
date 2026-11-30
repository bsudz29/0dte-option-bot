import uuid
from datetime import timedelta

import httpx
import pytest

from zero_dte.broker import AlpacaPaperBroker, ReplayBroker
from zero_dte.engine import Engine
from zero_dte.models import Settings
from zero_dte.storage import Store


@pytest.fixture
def setup(tmp_path):
    store, broker = Store(tmp_path), ReplayBroker()
    engine = Engine(store, broker)
    engine.state.connected = True
    return store, broker, engine


async def filled_entry(engine, broker, contract, at):
    await engine.place(contract, "buy", .5, at, "test entry")
    identifier = engine.state.order.client_id
    broker.fill(identifier, .5, at)
    await engine.poll_order(at)


async def test_fill_accounting_and_restart_preserve_exit_state(setup, contract, at, quote):
    store, broker, engine = setup
    await engine.reconcile()
    await filled_entry(engine, broker, contract, at)
    assert engine.state.realized == -.03
    assert engine.state.entries_today == 1
    engine.state.position.high_bid = .65
    engine.state.position.trailing_active = True
    engine.persist()
    restored = Engine(store, broker)
    assert restored.state.position.high_bid == .65
    assert restored.state.position.trailing_active
    await restored.reconcile()
    assert restored.state.reconciled
    await restored.place(contract, "sell", .6, at + timedelta(minutes=1), "test exit")
    identifier = restored.state.order.client_id
    broker.fill(identifier, .6, at + timedelta(minutes=1))
    await restored.poll_order(at + timedelta(minutes=1))
    assert restored.state.realized == 9.94
    assert store.recent("trades")[0]["payload"]["pnl"] == 9.94
    assert restored.state.position is None
    await restored.reconcile()
    assert len(store.recent("trades")) == 1


async def test_timeout_keeps_client_id_and_recovers_without_duplicate(tmp_path, contract, at):
    class LostResponse(ReplayBroker):
        async def submit(self, order):
            await super().submit(order)
            raise httpx.ReadTimeout("lost response")
    broker, store = LostResponse(), Store(tmp_path)
    engine = Engine(store, broker)
    with pytest.raises(httpx.ReadTimeout):
        await engine.place(contract, "buy", .5, at, "entry")
    identifier = engine.state.order.client_id
    assert engine.state.order.status == "unknown"
    recovered = Engine(store, broker)
    await recovered.reconcile()
    assert recovered.state.order.client_id == identifier
    assert len(broker.orders) == 1


async def test_cancellation_race_applies_fill_before_replacement(setup, contract, at):
    _, broker, engine = setup
    await engine.place(contract, "buy", .5, at, "entry")
    identifier = engine.state.order.client_id
    await engine.poll_order(at + timedelta(seconds=6))
    assert engine.state.order is not None  # cancellation request is not final confirmation
    broker.fill(identifier, .5, at + timedelta(seconds=6))  # late exchange fill
    await engine.poll_order(at + timedelta(seconds=7))
    assert engine.state.position is not None
    assert engine.state.order is None
    assert len(broker.orders) == 1


async def test_daily_halt_persists_and_resume_rejected(setup, at):
    store, broker, engine = setup
    engine.state.paused = False
    engine.state.session_date = at.date().isoformat()
    engine.state.realized = -20
    await engine.manage({}, at)
    assert engine.state.halted_date == at.date().isoformat()
    restored = Engine(store, broker)
    store.command(str(uuid.uuid4()), "resume", {})
    await restored.commands(at)
    assert store.recent("commands")[0]["status"] == "rejected"
    assert restored.state.paused


async def test_settings_are_pinned_and_only_activate_flat(setup, contract, at):
    store, broker, engine = setup
    await filled_entry(engine, broker, contract, at)
    changed = Settings(trailing_distance_pct=5)
    store.command(str(uuid.uuid4()), "settings", {"expected_version": 1,
                                                 "settings": changed.model_dump()})
    await engine.commands(at)
    assert engine.state.settings.trailing_distance_pct == 10
    assert engine.state.position.settings.trailing_distance_pct == 10
    assert engine.state.pending_settings.trailing_distance_pct == 5
    engine.state.position = None
    broker.held.clear()
    engine.activate_pending()
    assert engine.state.config_version == 2
    assert engine.state.settings.trailing_distance_pct == 5


async def test_flatten_waits_for_exit_fill(setup, contract, quote, at):
    store, broker, engine = setup
    await filled_entry(engine, broker, contract, at)
    store.command(str(uuid.uuid4()), "flatten", {})
    await engine.commands(at)
    await engine.manage({contract.symbol: quote}, at)
    assert engine.state.position
    assert engine.state.order.side == "sell"
    broker.fill(engine.state.order.client_id, .49, at + timedelta(seconds=1))
    await engine.manage({contract.symbol: quote}, at + timedelta(seconds=1))
    assert engine.state.position is None
    assert engine.state.paused
    assert engine.state.flatten_requested is False


async def test_unknown_broker_position_blocks_entries(setup, at):
    _, broker, engine = setup
    broker.held["external"] = 1
    with pytest.raises(RuntimeError, match="positions differ"):
        await engine.reconcile()
    assert not engine.state.reconciled


async def test_broker_cannot_target_live_endpoint(at, contract):
    observed = []
    async def handler(request):
        observed.append(str(request.url))
        return httpx.Response(200, json={"status":"ACTIVE", "trading_blocked":False,
                                         "options_trading_level":2, "options_buying_power":"200"})
    broker = AlpacaPaperBroker("test", "secret", transport=httpx.MockTransport(handler))
    assert (await broker.account())["active"]
    assert observed == ["https://paper-api.alpaca.markets/v2/account"]
    await broker.close()


async def test_stale_quote_prevents_exit_order_but_keeps_exit_requested(setup, contract, quote, at):
    _, broker, engine = setup
    await filled_entry(engine, broker, contract, at)
    engine.state.flatten_requested = True
    await engine.manage({contract.symbol: quote}, at + timedelta(seconds=30))
    assert engine.state.position
    assert engine.state.order is None
    assert "awaiting fresh" in engine.state.error


def test_command_ids_are_idempotent_and_conflicts_fail(tmp_path):
    store, identifier = Store(tmp_path), str(uuid.uuid4())
    assert store.command(identifier, "pause", {})["id"] == identifier
    assert store.command(identifier, "pause", {})["id"] == identifier
    with pytest.raises(ValueError):
        store.command(identifier, "resume", {})


async def test_alerts_follow_durable_fills_and_halt_transitions(setup, contract, at, quote):
    store, broker, engine = setup
    class Sink:
        def __init__(self):
            self.messages = []
        def enqueue(self, message):
            # The notification observes the already-committed ledger.
            saved, _ = store.load()
            self.messages.append((message, saved.position is not None, saved.realized))
    sink = Sink()
    engine.alerts = sink
    await filled_entry(engine, broker, contract, at)
    assert len(sink.messages) == 1 and sink.messages[0][1]
    await engine.poll_order(at)
    assert len(sink.messages) == 1
    await engine.place(contract, 'sell', .6, at, 'Take profit')
    broker.fill(engine.state.order.client_id, .6, at+timedelta(seconds=1))
    await engine.poll_order(at+timedelta(seconds=1))
    assert len(sink.messages) == 2 and not sink.messages[-1][1]
    assert '+9.94' in sink.messages[-1][0]
    engine.state.session_date = at.date().isoformat()
    engine.state.realized = -21
    await engine.manage({}, at)
    await engine.manage({}, at+timedelta(seconds=1))
    assert len(sink.messages) == 3
    assert 'daily loss halt' in sink.messages[-1][0]
    class BrokenSink:
        def enqueue(self, _):
            raise RuntimeError('unavailable')
    engine.alerts = BrokenSink()
    engine.notify('A failed notification cannot break broker management')


async def test_reconciliation_alerts_once_per_failure_episode(tmp_path, at, monkeypatch):
    import asyncio

    from zero_dte.engine import run_engine
    stop = asyncio.Event()
    class FailedBroker(ReplayBroker):
        attempts = 0
        async def positions(self):
            self.attempts += 1
            if self.attempts >= 3:
                stop.set()
            raise RuntimeError('sensitive broker response')
    class Sink:
        messages = []
        def enqueue(self, message):
            self.messages.append(message)
    class Data:
        name, quality = 'notification fixture', 'real'
        async def bars(self, *_):
            return []
        async def quotes(self, *_):
            return {}
    sink = Sink()
    clock = 0.0
    original_sleep = asyncio.sleep
    async def advance(delay):
        nonlocal clock
        clock += delay
        await original_sleep(.001)
    monkeypatch.setattr('zero_dte.engine.now_utc', lambda: at)
    monkeypatch.setattr('zero_dte.engine.monotonic', lambda: clock)
    monkeypatch.setattr(asyncio, 'sleep', advance)
    await asyncio.wait_for(run_engine(Store(tmp_path), FailedBroker(), Data(), stop, alerts=sink), 6)
    assert len(sink.messages) == 1
    assert 'reconciliation failed' in sink.messages[0]
    assert 'sensitive' not in sink.messages[0]
