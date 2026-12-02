import json
import os
import subprocess
import uuid
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest
from fastapi.testclient import TestClient

from zero_dte.api import can_backtest, create_app
from zero_dte.broker import ReplayBroker
from zero_dte.engine import Engine
from zero_dte.models import EngineState, Order, Position, Settings, now_utc
from zero_dte.monitor import Config, cycle
from zero_dte.storage import EntryCommandPending, Store

from .conftest import candle


@pytest.mark.parametrize('existing', [False, True])
def test_state_only_save_preserves_indicator_checkpoint(tmp_path, existing):
    store = Store(tmp_path)
    raw = {'bars': [{'fixture': 1}], 'markets': {'QQQ': {'vwaps': [1, 2]}}}
    if existing:
        store.save(EngineState(), raw)
    state = store.load_state()
    state.pause_reason = 'updated'
    store.save(state)
    saved, indicators = store.load()
    assert saved.pause_reason == 'updated'
    assert indicators == (raw if existing else {})


def test_state_only_save_keeps_atomic_command_admission_and_trade_rollback(tmp_path, at, contract):
    store = Store(tmp_path)
    store.save(EngineState(), {'preserve': True})
    store.command(str(uuid.uuid4()), 'pause', {})
    state = store.load_state()
    state.order = Order(client_id='fresh', symbol=contract.symbol, side='buy', limit_price=.5, created_at=at, updated_at=at)
    with pytest.raises(EntryCommandPending):
        store.save(state, trade={'id': 'not-committed'})
    assert store.load_state().order is None and not store.recent('trades')
    assert store.load()[1] == {'preserve': True}


async def test_dirty_indicators_force_checkpoint_and_survive_failed_save(tmp_path, at, monkeypatch):
    engine = Engine(Store(tmp_path), ReplayBroker())
    engine.persist()
    await engine.on_bar(candle(at-timedelta(minutes=1)), at, [], {}, entries=False)
    assert engine._indicators_dirty
    original = engine.store.save
    monkeypatch.setattr(engine.store, 'save', Mock(side_effect=OSError('fixture write failure')))
    with pytest.raises(OSError):
        engine.persist(include_indicators=False)
    assert engine._indicators_dirty
    monkeypatch.setattr(engine.store, 'save', original)
    engine.persist(include_indicators=False)
    assert not engine._indicators_dirty
    state, raw = engine.store.load()
    assert raw['bars'][-1]['timestamp'] == state.last_bar.model_dump(mode='json')['timestamp']
    restored = Engine(engine.store, ReplayBroker())
    assert restored.indicator.bars[-1].timestamp == state.last_bar.timestamp
    saved = Mock(wraps=original)
    monkeypatch.setattr(engine.store, 'save', saved)
    for index in range(10):
        await engine.manage({}, at+timedelta(seconds=index), poll=False, persist_heartbeat=False)
        engine.state.heartbeat = at+timedelta(seconds=index)
        engine.persist(include_indicators=False)
    assert saved.call_count == 10
    assert all(call.args[1] is None for call in saved.call_args_list)


def test_dashboard_bundle_is_one_consistent_read_transaction(tmp_path, monkeypatch):
    store, other = Store(tmp_path), Store(tmp_path)
    store.save(EngineState(), {})
    original = store.connection
    inserted = False
    count = 0
    @contextmanager
    def connection():
        nonlocal count
        count += 1
        with original() as db:
            def trace(sql):
                nonlocal inserted
                if 'SELECT * FROM commands' in sql and not inserted:
                    inserted = True
                    other.command(str(uuid.uuid4()), 'pause', {})
            db.set_trace_callback(trace)
            yield db
    monkeypatch.setattr(store, 'connection', connection)
    bundle = store.dashboard_bundle()
    assert count == 1 and inserted and bundle['commands'] == []
    assert len(other.queued()) == 1


def test_api_snapshot_reuses_loaded_state_and_single_clock(tmp_path, at, monkeypatch):
    import zero_dte.api as module
    app = create_app(tmp_path, password='test-password-with-24-chars')
    client = TestClient(app)
    client.post('/api/login', json={'password': 'test-password-with-24-chars'})
    state = EngineState(heartbeat=at, paused=True)
    app.state.store.save(state, {})
    monkeypatch.setattr(app.state.store, 'load_state', Mock(side_effect=AssertionError('duplicate state read')))
    clock = Mock(return_value=at)
    monkeypatch.setattr(module, 'now_utc', clock)
    original = app.state.store.connection
    count = 0
    @contextmanager
    def connection():
        nonlocal count
        count += 1
        with original() as db:
            yield db
    monkeypatch.setattr(app.state.store, 'connection', connection)
    result = client.get('/api/status')
    assert result.status_code == 200 and count == 2  # Authentication + one dashboard transaction.
    assert result.json()['server_time'] == at.isoformat()
    assert clock.call_count == 2  # Authentication expiry + one snapshot clock.
    assert can_backtest(app.state.store, True, state=state, at=at)[0] is False


@pytest.mark.parametrize('condition', ['operation_unresolved', 'critical_pause', 'action_data_unavailable', None])
def test_scoped_heartbeat_derives_only_generic_critical_condition(tmp_path, at, contract, monkeypatch, condition):
    token = 'test-monitor-token-0123456789abcdef'
    monkeypatch.setenv('MONITOR_TOKEN', token)
    app = create_app(tmp_path, password='test-password-with-24-chars')
    state = EngineState(heartbeat=now_utc(), paused=True, connected=True, reconciled=True)
    if condition == 'operation_unresolved':
        state.order = Order(client_id='private-client-identity', symbol=contract.symbol, side='buy',
            status='unknown', limit_price=.5, created_at=at, updated_at=at)
        state.reconciled = False
    elif condition == 'critical_pause':
        state.pause_reason = 'Order rejected by broker; operator review required'
    elif condition == 'action_data_unavailable':
        state.position = Position(contract=contract, entry_price=.5, entry_time=at, entry_fee=.03,
            settings=Settings(), config_version=1, closing_reason='Initial stop')
        state.error = 'Initial stop: awaiting fresh executable bid; position remains open'
    else:
        state.pause_reason = 'Paused by operator'
    app.state.store.save(state, {})
    client = TestClient(app)
    response = client.get('/api/heartbeat', headers={'Authorization': 'Bearer '+token})
    assert response.status_code == 200 and response.json()['critical_condition'] == condition
    assert contract.symbol not in response.text and 'private-client-identity' not in response.text
    assert 'closing_reason' not in response.json() and 'order_status' not in response.json()


@pytest.mark.parametrize('code,threshold', [('operation_unresolved', 1), ('critical_pause', 1), ('action_data_unavailable', 2)])
def test_critical_monitor_timing_privacy_and_recovery(tmp_path, code, threshold):
    config = Config('http://api:8080', 'test-monitor-token-0123456789abcdef', 'https://hc-ping.com/test-private', tmp_path/'monitor.json')
    current = {'code': code}
    delivered = []
    def handle(request):
        if request.url.host == 'hc-ping.com':
            delivered.append((request.url.path, request.content.decode()))
            assert 'authorization' not in request.headers
            return httpx.Response(200)
        if request.url.path == '/healthz':
            return httpx.Response(200, json={'api': 'ok', 'mode': 'PAPER'})
        return httpx.Response(200, json={'heartbeat': now_utc().isoformat(), 'engine_stale': False,
            'connected': True, 'reconciled': current['code'] is None, 'error': None,
            'paused': True, 'critical_condition': current['code']})
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        result = cycle(client, config, 0)
        assert len(delivered) == (1 if threshold == 1 else 0)
        # Reloading state retains the critical streak without containing a token/URL.
        if threshold == 2:
            result = cycle(client, config, result['consecutive_failures'])
        assert delivered[-1] == ('/test-private/fail', code)
        current['code'] = None
        result = cycle(client, config, result['consecutive_failures'])
        assert result['reason'] == 'healthy' and delivered[-1] == ('/test-private', 'healthy')
        assert result['critical_observations'] == 0
    assert 'test-private' not in config.state_path.read_text() and config.token not in config.state_path.read_text()


def test_stale_or_interrupted_critical_streak_must_start_again(tmp_path):
    from zero_dte.monitor import critical_streak
    path = tmp_path/'state.json'
    path.write_text(json.dumps({'checked_at': (now_utc()-timedelta(seconds=61)).isoformat(),
        'critical_condition': 'action_data_unavailable', 'critical_observations': 1}))
    assert critical_streak(path, 'action_data_unavailable') == 1
    assert critical_streak(path, 'healthy') == 0


@pytest.mark.parametrize('failure', ['copy', 'chmod', None])
def test_backup_cleans_remote_and_failed_local_copy(tmp_path, failure):
    root = Path(__file__).parents[1]
    (tmp_path/'scripts').mkdir()
    (tmp_path/'scripts/bot').write_bytes((root/'scripts/bot').read_bytes())
    docker = tmp_path/'docker'
    docker.write_text('''#!/usr/bin/env python3
import json,sys
from pathlib import Path
with Path('calls.jsonl').open('a') as f:f.write(json.dumps(sys.argv[1:])+'\\n')
if 'cp' in sys.argv:
 Path(sys.argv[-1]).write_text('fixture')
 if '''+repr(failure == 'copy')+''':sys.exit(21)
''')
    docker.chmod(0o755)
    if failure == 'chmod':
        chmod = tmp_path/'chmod'
        chmod.write_text('#!/bin/sh\nexit 22\n')
        chmod.chmod(0o755)
    environment = {**os.environ, 'PATH': str(tmp_path)+os.pathsep+os.environ['PATH']}
    result = subprocess.run(['bash', str(tmp_path/'scripts/bot'), 'backup'], env=environment, capture_output=True)
    assert (result.returncode != 0) is (failure is not None)
    calls = [json.loads(line) for line in (tmp_path/'calls.jsonl').read_text().splitlines()]
    assert calls[-1][:6] == ['compose', 'exec', '-T', 'api', 'rm', '-f']
    assert bool(list((tmp_path/'backups').glob('*.sqlite3'))) is (failure is None)
