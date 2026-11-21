import asyncio
import threading
import time

import pytest

from zero_dte.diagnostic_events import DiagnosticEvents
from zero_dte.storage import Store


async def test_event_writer_is_fifo_and_persists_to_activity_store(tmp_path):
    store = Store(tmp_path)
    async with DiagnosticEvents(store) as writer:
        for i in range(5):
            assert writer.emit('entry_decision', {'sequence':i})
    assert writer.failed == writer.dropped == 0
    with store.connection() as db:
        rows = db.execute('SELECT payload FROM events ORDER BY id').fetchall()
    import json
    assert [json.loads(row['payload'])['sequence'] for row in rows] == list(range(5))


async def test_slow_diagnostics_do_not_block_producer_or_grow_unbounded(tmp_path, monkeypatch):
    store = Store(tmp_path)
    entered, release = threading.Event(), threading.Event()
    def slow(*_, **__):
        entered.set()
        release.wait(1)
    monkeypatch.setattr(store, 'event', slow)
    async with DiagnosticEvents(store, capacity=1) as writer:
        assert writer.emit('entry_decision', {'sequence':0})
        await asyncio.wait_for(asyncio.to_thread(entered.wait), 1)
        start = time.perf_counter()
        assert writer.emit('entry_decision', {'sequence':1})
        assert not writer.emit('entry_decision', {'sequence':2})
        assert time.perf_counter() - start < .1
        assert writer.snapshot() == {'queued':1, 'failed':0, 'dropped':1}
        release.set()
    assert not writer.emit('entry_decision', {})
    assert writer.dropped == 2


async def test_failed_event_does_not_stop_later_events_or_log_private_data(tmp_path, monkeypatch, caplog):
    store = Store(tmp_path)
    original = store.event
    def fail_first(kind, payload, **kwargs):
        if payload['sequence'] == 0:
            raise RuntimeError('SECRET response body')
        original(kind,payload,**kwargs)
    monkeypatch.setattr(store, 'event', fail_first)
    async with DiagnosticEvents(store) as writer:
        writer.emit('entry_decision', {'sequence':0})
        writer.emit('entry_decision', {'sequence':1})
    assert writer.failed == 1
    assert store.recent('events')[0]['payload']['sequence'] == 1
    assert 'SECRET' not in caplog.text


async def test_sqlite_busy_event_fails_quickly_and_releases_lock(tmp_path):
    store = Store(tmp_path)
    # The diagnostic connection gets only 50ms to acquire the shared write lock.
    with store.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        async with DiagnosticEvents(store) as writer:
            writer.emit('entry_decision', {'reason':'fixture'})
            await asyncio.wait_for(writer._queue.join(), .5)
            assert writer.failed == 1
    store.event('entry_decision', {'reason':'recovered'})
    assert len(store.recent('events')) == 1


async def test_shutdown_bounds_queue_drain_and_discards_waiting_events(tmp_path, monkeypatch):
    store = Store(tmp_path)
    entered, release = threading.Event(), threading.Event()
    def slow(*_, **__):
        entered.set()
        release.wait(1)
    monkeypatch.setattr(store,'event',slow)
    writer = DiagnosticEvents(store, capacity=2)
    writer.drain_timeout = .01
    try:
        async with writer:
            writer.emit('entry_decision', {})
            await asyncio.wait_for(asyncio.to_thread(entered.wait), 1)
            writer.emit('entry_decision', {})
        assert writer.dropped == 2 and writer.snapshot()['queued'] == 0
    finally:
        release.set()


def test_event_storage_retention_is_shared_and_bounded(tmp_path):
    store = Store(tmp_path)
    with store.connection() as db:
        db.executemany("INSERT INTO events(kind,payload,created_at) VALUES('fixture','{}','2020-01-01T00:00:00+00:00')",
                       [()] * 5000)
    store.event('entry_decision', {'reason':'latest'})
    with store.connection() as db:
        assert db.execute('SELECT count(*) FROM events').fetchone()[0] == 5000
    assert store.recent('events')[0]['kind'] == 'entry_decision'


def test_queue_capacity_cannot_disable_the_memory_bound(tmp_path):
    with pytest.raises(ValueError):
        DiagnosticEvents(Store(tmp_path), capacity=0)


async def test_prequeue_serialization_failures_remain_in_live_health(tmp_path, at, monkeypatch):
    from zero_dte.broker import ReplayBroker
    from zero_dte.engine import Engine

    from .test_candidate_ranking import setups_for
    store = Store(tmp_path)
    async with DiagnosticEvents(store) as writer:
        engine = Engine(store, ReplayBroker(), diagnostic_events=writer)
        setups, contracts, quotes = await setups_for(engine, at, {'SPY':4})
        def broken(*_):
            raise ValueError('Could not serialize diagnostic context')
        monkeypatch.setattr(engine, 'diagnostic_context', broken)
        await engine.enter_setups(setups, at, contracts, quotes)
        assert engine.state.order and len(engine.broker.orders) == 1
        engine.persist()
        state, _ = store.load()
        assert state.entry_diagnostics_health['failed'] == writer.failed > 0
