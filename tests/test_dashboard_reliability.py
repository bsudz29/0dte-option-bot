import asyncio
import json

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.requests import ClientDisconnect, Request

from zero_dte.api import create_app
from zero_dte.models import EngineState
from zero_dte.storage import Store


def test_payload_only_load_preserves_legacy_policy_and_skips_indicator(tmp_path):
    store = Store(tmp_path)
    state = EngineState()
    store.save(state, {})
    payload = state.model_dump(mode='json')
    payload.pop('entry_policy_version')
    with store.connection() as db:
        db.execute('UPDATE state SET payload=?,indicator=?', (json.dumps(payload), 'invalid json'))
    assert store.load_state().entry_policy_version == 0
    with pytest.raises(json.JSONDecodeError):
        store.load()


def test_diagnostic_streams_do_not_evict_entry_records(tmp_path):
    store = Store(tmp_path)
    store.event('entry_decision', {'reason': 'test'})
    for _ in range(110):
        store.event('exit_quote_failure', {'category': 'timeout'})
    assert len(store.diagnostic_history(operational=False)) == 1
    assert len(store.diagnostic_history(operational=True)) == 100


def test_oversized_request_has_json_and_security_headers(tmp_path):
    client = TestClient(create_app(tmp_path, password='test-password-at-least-sixteen'))
    response = client.post('/api/login', content=b'x' * 20000)
    assert response.status_code == 413
    assert response.json() == {'detail': 'Request too large'}
    assert response.headers['cache-control'] == 'no-store'
    assert response.headers['x-content-type-options'] == 'nosniff'


async def test_sse_slots_reserved_before_iteration_and_released_on_send_failure(tmp_path):
    app = create_app(tmp_path, password='test-password-at-least-sixteen')
    endpoint = next(route.endpoint for route in app.routes if getattr(route, 'path', '') == '/api/events')
    scope = {'type': 'http', 'method': 'GET', 'path': '/api/events', 'headers': [],
             'asgi': {'spec_version': '2.4'}}
    request = Request(scope)
    responses = [await endpoint(request, auth=True) for _ in range(8)]
    with pytest.raises(HTTPException) as error:
        await endpoint(request, auth=True)
    assert error.value.status_code == 429

    async def send(message):
        raise OSError('client disconnected before stream startup')

    async def receive():
        await asyncio.Future()

    for response in responses:
        with pytest.raises(ClientDisconnect):
            await response(scope, receive, send)
    response = await endpoint(request, auth=True)
    with pytest.raises(ClientDisconnect):
        await response(scope, receive, send)
