import asyncio

import httpx
import pytest
from fastapi.testclient import TestClient

from zero_dte.alerts import WebhookAlerts
from zero_dte.api import create_app
from zero_dte.broker import ReplayBroker
from zero_dte.engine import Engine
from zero_dte.models import AlertStatus
from zero_dte.storage import Store


@pytest.mark.parametrize('url,provider,status,reason', [
    ('', 'auto', 'disabled', None),
    ('file:///SECRET', 'auto', 'degraded', 'Invalid configuration'),
    ('https://example.invalid/SECRET', 'bad-provider-SECRET', 'degraded', 'Invalid configuration'),
    ('https://api.telegram.org/botSECRET/sendMessage', 'auto', 'degraded', 'Invalid configuration'),
])
def test_configuration_health_is_safe_and_specific(url, provider, status, reason):
    result = WebhookAlerts(url, provider).snapshot()
    assert result.status == status and result.last_failure_reason == reason
    assert 'SECRET' not in result.model_dump_json()


async def test_health_changes_are_visible_via_authenticated_api_and_reset_on_restart(tmp_path):
    app = create_app(tmp_path, password='test-password-for-alert-health')
    started, release = asyncio.Event(), asyncio.Event()
    response_code = 200
    async def receive(_):
        started.set()
        await release.wait()
        return httpx.Response(response_code)
    async with WebhookAlerts('https://example.invalid/SECRET', transport=httpx.MockTransport(receive)) as alerts:
        engine = Engine(app.state.store, ReplayBroker(), alerts=alerts)
        engine.persist()
        assert engine.state.alert_status.status == 'untested'
        assert alerts.enqueue('private paper event')
        await started.wait()
        engine.persist()
        assert engine.state.alert_status.in_flight and engine.state.alert_status.queued == 0
        release.set()
        await asyncio.wait_for(alerts._queue.join(), 1)
        engine.persist()
        assert engine.state.alert_status.status == 'healthy'
        assert engine.state.alert_status.last_success_at
        response_code = 403
        assert alerts.enqueue('another private event')
        await asyncio.wait_for(alerts._queue.join(), 1)
        engine.persist()
        state = engine.state.alert_status
        assert state.status == 'degraded' and state.delivered == 1 and state.failed == 1
        assert state.last_failure_reason == 'Delivery failed' and state.last_failure_at
        with TestClient(app) as client:
            client.post('/api/login',json={'password':'test-password-for-alert-health'}).raise_for_status()
            snapshot = client.get('/api/status').json()
        assert snapshot['alert_status']['status'] == 'degraded'
        assert 'SECRET' not in str(snapshot) and 'private paper event' not in str(snapshot)
        response_code = 200
        assert alerts.enqueue('recovery')
        await asyncio.wait_for(alerts._queue.join(), 1)
        engine.persist()
        assert engine.state.alert_status.status == 'healthy'
        assert engine.state.alert_status.last_failure_reason == 'Delivery failed'
    async with WebhookAlerts('https://example.invalid/NEW_SECRET', transport=httpx.MockTransport(receive)) as alerts:
        restored = Engine(app.state.store, ReplayBroker(), alerts=alerts)
        assert restored.state.alert_status.status == 'untested'
        assert restored.state.alert_status.delivered == restored.state.alert_status.failed == 0
        assert restored.state.alert_status.last_success_at is None
    # A no-webhook restart cannot retain an old healthy badge.
    assert Engine(app.state.store, ReplayBroker()).state.alert_status == AlertStatus()


async def test_queue_overflow_and_transport_initialization_failure_are_exposed(monkeypatch):
    started = asyncio.Event()
    async def stall(_):
        started.set()
        await asyncio.Event().wait()
    alerts = WebhookAlerts('https://example.invalid/SECRET', capacity=1, transport=httpx.MockTransport(stall))
    alerts.drain_timeout = .01
    async with alerts:
        alerts.enqueue('first')
        await started.wait()
        alerts.enqueue('second')
        assert not alerts.enqueue('third')
        snapshot = alerts.snapshot()
        assert snapshot.status == 'degraded' and snapshot.last_failure_reason == 'Queue full'
        assert snapshot.dropped == 1 and snapshot.queued == 1 and snapshot.in_flight
    assert alerts.snapshot().dropped == 3
    def unavailable(**_):
        raise RuntimeError('SECRET transport exception')
    monkeypatch.setattr(httpx, 'AsyncHTTPTransport', unavailable)
    async with WebhookAlerts('https://example.invalid/SECRET') as alerts:
        snapshot = alerts.snapshot()
        assert snapshot.status == 'degraded' and snapshot.last_failure_reason == 'HTTP transport unavailable'
        assert 'SECRET' not in snapshot.model_dump_json()


async def test_notifications_are_atomic_with_fills_and_survive_restart(tmp_path, at, contract):
    store, broker = Store(tmp_path), ReplayBroker()
    engine = Engine(store, broker)
    await engine.place(contract, 'buy', .5, at, 'fixture')
    buy_id = engine.state.order.client_id
    broker.fill(buy_id, .5, at)
    await engine.poll_order(at)
    saved, _ = store.load()
    assert saved.position and saved.notification_events[-1].id == buy_id+':entry_fill'
    restored = Engine(store, broker)
    await restored.reconcile()
    assert len(restored.state.notification_events) == 1
    await restored.place(contract, 'sell', .6, at, 'Take profit')
    sell_id = restored.state.order.client_id
    broker.fill(sell_id, .6, at)
    await restored.poll_order(at)
    saved, _ = store.load()
    assert not saved.position and saved.notification_events[-1].id == sell_id+':exit_fill'
    assert store.recent('trades')[0]['id'] == sell_id
    assert not restored.record_notification(sell_id+':exit_fill', 'exit_fill', at, 'duplicate')
    for i in range(140):
        restored.record_notification(f'event-{i}', 'entry_fill', at, 'fixture')
    restored.persist()
    assert len(Engine(store, broker).state.notification_events) == 100


async def test_alert_telemetry_failure_cannot_block_financial_persistence(tmp_path, at, contract, monkeypatch):
    alerts = WebhookAlerts()
    def fail():
        raise RuntimeError('SECRET status failure')
    monkeypatch.setattr(alerts, 'snapshot', fail)
    store, broker = Store(tmp_path), ReplayBroker()
    engine = Engine(store, broker, alerts=alerts)
    await engine.place(contract, 'buy', .5, at, 'fixture')
    broker.fill(engine.state.order.client_id, .5, at)
    await engine.poll_order(at)
    saved, _ = store.load()
    assert saved.position and saved.realized == -.03
    assert saved.alert_status.status == 'degraded'
    assert saved.alert_status.last_failure_reason == 'Status unavailable'
    assert 'SECRET' not in saved.model_dump_json()


async def test_exit_trade_and_sound_event_stay_atomic_after_transient_save_failure(tmp_path, at, contract, monkeypatch):
    store, broker = Store(tmp_path), ReplayBroker()
    engine = Engine(store, broker)
    await engine.place(contract, 'buy', .5, at, 'fixture')
    broker.fill(engine.state.order.client_id, .5, at)
    await engine.poll_order(at)
    await engine.place(contract, 'sell', .6, at, 'Take profit')
    sell_id = engine.state.order.client_id
    broker.fill(sell_id, .6, at)
    original_save = store.save
    failures = []
    def fail_once(state, indicator, *, trade=None):
        if trade is not None and not failures:
            failures.append(True)
            raise OSError('Transient database failure')
        original_save(state, indicator, trade=trade)
    monkeypatch.setattr(store, 'save', fail_once)
    with pytest.raises(OSError):
        await engine.poll_order(at)
    saved, _ = store.load()
    assert saved.position is not None and not store.recent('trades')
    assert not any(e.kind == 'exit_fill' for e in saved.notification_events)
    # The runtime's state-only retry must carry the pending trade, not lose it.
    engine.persist()
    restored = Engine(store, broker)
    assert restored.state.position is None and restored.state.realized == 9.94
    assert len(store.recent('trades')) == 1 and store.recent('trades')[0]['id'] == sell_id
    assert restored.state.notification_events[-1].id == sell_id+':exit_fill'
    restored.persist()
    assert len(store.recent('trades')) == 1
