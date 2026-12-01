import uuid

import pytest
from fastapi.testclient import TestClient

from zero_dte.api import create_app
from zero_dte.models import Settings

PASSWORD = "test-password-with-24-chars"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("PI_LOW_MEMORY", "false")
    return TestClient(create_app(tmp_path, password=PASSWORD))


def login(client):
    response = client.post("/api/login", json={"password": PASSWORD})
    assert response.status_code == 200
    assert "HttpOnly" in response.headers["set-cookie"]
    assert "SameSite=strict" in response.headers["set-cookie"]
    return {"X-CSRF-Token": response.json()["csrf"]}


def test_authentication_session_cookie_and_logout(client):
    assert client.get("/api/status").status_code == 401
    assert client.post("/api/login", json={"password": "incorrect"}).status_code == 401
    headers = login(client)
    assert client.cookies.get("zdt_session")
    assert client.get("/api/session").json()["csrf"] == headers["X-CSRF-Token"]
    response = client.get("/api/status")
    assert response.status_code == 200
    assert response.json()["equity"] == 200
    assert response.json()["engine_stale"]
    assert response.json()["settings"]["require_alignment"] is True
    assert response.json()["entry_alignment"]["status"] == "warming_up"
    assert response.json()["market_bar_stale"] is True
    assert "frame-ancestors 'none'" in response.headers["Content-Security-Policy"]
    assert client.post("/api/logout", headers=headers).status_code == 200
    assert client.get("/api/status").status_code == 401


def test_optional_experiment_reader_failure_keeps_trading_status_available(client, monkeypatch):
    import zero_dte.api as api

    def broken(_directory):
        raise AttributeError("private transport diagnostics must not appear")
    monkeypatch.setattr(api, "shadow_status", broken)
    login(client)
    response = client.get("/api/status")
    assert response.status_code == 200
    assert response.json()["equity"] == 200
    assert response.json()["shadow_experiment"] == {"enabled": True, "status": "error", "stale": True}
    assert "private transport" not in response.text


def test_csrf_origin_and_body_validation(client):
    headers = login(client)
    command = {"id": str(uuid.uuid4()), "kind": "pause"}
    assert client.post("/api/commands", json=command).status_code == 403
    assert client.post("/api/commands", json=command, headers={**headers, "Origin": "https://evil.example"}).status_code == 403
    assert client.post("/api/commands", json=command, headers=headers).status_code == 202
    invalid = {"id": str(uuid.uuid4()), "expected_version": 1,
               "settings": {**Settings().model_dump(), "max_premium": 10000}}
    assert client.put("/api/settings", json=invalid, headers=headers).status_code == 422
    invalid["settings"]["max_premium"] = 60
    assert client.put("/api/settings", json=invalid, headers=headers).status_code == 202
    assert client.post("/api/commands", content="x" * 17000, headers=headers).status_code == 413


def test_command_ack_is_not_broker_execution(client):
    headers = login(client)
    body = {"id": str(uuid.uuid4()), "kind": "flatten"}
    response = client.post("/api/commands", json=body, headers=headers)
    assert response.status_code == 202
    assert response.json()["status"] == "queued"
    assert not client.get("/api/status").json()["flatten_requested"]


def test_command_lookup_is_authenticated_validated_and_read_only(client):
    identifier = str(uuid.uuid4())
    url = f"/api/commands/{identifier}"
    assert client.get(url).status_code == 401
    headers = login(client)
    assert client.get(url).status_code == 404
    assert client.get("/api/commands/not-a-uuid").status_code == 422
    assert client.post("/api/commands", headers=headers, json={
        "id": identifier, "kind": "flatten",
    }).status_code == 202
    response = client.get(url)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["status"] == "queued"
    assert response.json()["kind"] == "flatten"
    assert "payload" not in response.json()
    assert not client.get("/api/status").json()["flatten_requested"]
    assert client.app.state.store.queued()[0]["id"] == identifier


@pytest.mark.parametrize("rejected", [False, True])
def test_command_lookup_survives_recent_window_and_reports_terminal_status(client, rejected):
    headers = login(client)
    identifier = str(uuid.uuid4())
    client.post("/api/commands", headers=headers, json={"id": identifier, "kind": "pause"})
    store = client.app.state.store
    for _ in range(20):
        store.command(str(uuid.uuid4()), "pause", {})
    store.acknowledge(identifier, "Rejected by engine" if rejected else "Applied by engine",
                      rejected=rejected)
    assert identifier not in {row["id"] for row in client.get("/api/status").json()["commands"]}
    result = client.get(f"/api/commands/{identifier}").json()
    assert result["id"] == identifier
    assert result["status"] == ("rejected" if rejected else "applied")
    assert result["result"] == ("Rejected by engine" if rejected else "Applied by engine")


def test_withdraw_requires_authentication_csrf_and_valid_identity(client):
    url = f"/api/commands/{uuid.uuid4()}/withdraw"
    assert client.post(url).status_code == 401
    headers = login(client)
    assert client.post(url).status_code == 403
    assert client.post("/api/commands/invalid/withdraw", headers=headers).status_code == 422
    assert client.app.state.store.recent("commands") == []


def test_withdraw_missing_command_is_idempotent_and_blocks_late_controls_and_settings(client):
    headers = login(client)
    identifier = str(uuid.uuid4())
    url = f"/api/commands/{identifier}/withdraw"
    before = client.get("/api/status").json()
    response = client.post(url, headers=headers)
    assert response.status_code == 200
    marker = response.json()
    assert marker["withdrawn"] and marker["status"] == "rejected"
    assert client.post(url, headers=headers).json() == marker
    assert client.post("/api/commands", headers=headers, json={
        "id": identifier, "kind": "resume",
    }).status_code == 409
    assert client.put("/api/settings", headers=headers, json={
        "id": identifier, "expected_version": 1, "settings": Settings().model_dump(),
    }).status_code == 409
    assert client.get(f"/api/commands/{identifier}").json()["kind"] == "withdrawn"
    assert client.app.state.store.queued() == []
    after = client.get("/api/status").json()
    for key in ("paused", "flatten_requested", "position", "order", "settings", "settings_revision"):
        assert after[key] == before[key]


@pytest.mark.parametrize("status", ["queued", "applied", "rejected"])
def test_withdraw_preserves_already_accepted_commands(client, status):
    headers = login(client)
    identifier = str(uuid.uuid4())
    store = client.app.state.store
    store.command(identifier, "pause", {})
    if status != "queued":
        store.acknowledge(identifier, "Existing result", rejected=status == "rejected")
    before = client.get(f"/api/commands/{identifier}").json()
    result = client.post(f"/api/commands/{identifier}/withdraw", headers=headers).json()
    assert not result.pop("withdrawn")
    assert result == before
    assert client.get(f"/api/commands/{identifier}").json() == before


def test_withdraw_and_submission_race_cannot_queue_a_withdrawn_identity(client):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    headers = login(client)
    store = client.app.state.store
    for _ in range(8):
        identifier, barrier = str(uuid.uuid4()), Barrier(2)

        def submit(barrier=barrier, identifier=identifier):
            barrier.wait()
            try:
                return store.command(identifier, "resume", {})
            except ValueError:
                return None

        def withdraw(barrier=barrier, identifier=identifier):
            barrier.wait()
            return client.post(f"/api/commands/{identifier}/withdraw", headers=headers).json()

        with ThreadPoolExecutor(max_workers=2) as executor:
            submission = executor.submit(submit)
            withdrawal = executor.submit(withdraw)
            submitted, withdrawn = submission.result(), withdrawal.result()
        result = client.get(f"/api/commands/{identifier}").json()
        if withdrawn["withdrawn"]:
            assert submitted is None
            assert result["kind"] == "withdrawn" and result["status"] == "rejected"
            assert identifier not in {row["id"] for row in store.queued()}
        else:
            assert submitted["id"] == identifier
            assert result["kind"] == "resume" and result["status"] == "queued"


def test_login_rate_limit_and_minimum_password(tmp_path, client):
    for _ in range(10):
        assert client.post("/api/login", json={"password": "wrong"}).status_code == 401
    assert client.post("/api/login", json={"password": PASSWORD}).status_code == 429
    with pytest.raises(RuntimeError, match="16 characters"):
        create_app(tmp_path, password="weak")


def test_backtests_reject_traversal_and_bound_queue(client, tmp_path):
    headers = login(client)
    body = {"dataset": "../secret.jsonl", "settings": Settings().model_dump()}
    assert client.post("/api/backtests", json=body, headers=headers).status_code == 409
    folder = tmp_path / "datasets"
    folder.mkdir(exist_ok=True)
    (folder / "history.jsonl").write_text("{}\n")
    body["dataset"] = "history.jsonl"
    queued = client.post("/api/backtests", json=body, headers=headers)
    assert queued.status_code == 202
    assert client.post("/api/backtests", json=body, headers=headers).status_code == 409
    identifier = queued.json()["id"]
    assert client.post(f"/api/backtests/{identifier}/cancel", headers=headers).status_code == 200
    assert client.post("/api/backtests", json=body, headers=headers).status_code == 202


def test_wider_range_can_be_saved_without_loosening_other_limits(client):
    headers = login(client)
    body = {'id': str(uuid.uuid4()), 'expected_version': 1,
            'settings': Settings(max_strike_distance_pct=10).model_dump()}
    assert client.put('/api/settings', json=body, headers=headers).status_code == 202
    queued = client.app.state.store.queued()[0]
    import json
    saved = json.loads(queued['payload'])['settings']
    assert saved['max_strike_distance_pct'] == 10
    assert saved['max_premium'] == 60 and saved['daily_loss_limit'] == 20
    body['id'] = str(uuid.uuid4())
    body['settings']['max_strike_distance_pct'] = 10.01
    assert client.put('/api/settings', json=body, headers=headers).status_code == 422


def test_unlimited_daily_count_is_accepted_and_loss_limit_is_retained(client):
    headers = login(client)
    settings = Settings(max_entries_per_day=None).model_dump()
    response = client.put('/api/settings', headers=headers, json={
        'id': str(uuid.uuid4()), 'expected_version': 1, 'settings': settings})
    assert response.status_code == 202
    import json
    saved = json.loads(client.app.state.store.queued()[0]['payload'])['settings']
    assert saved['max_entries_per_day'] is None
    assert saved['daily_loss_limit'] == 20


def test_session_cutoffs_are_exposed_and_validated_on_save(client):
    headers = login(client)
    settings = client.get("/api/status").json()["settings"]
    assert (settings["entry_end"], settings["flatten_time"]) == ("15:30", "15:45")

    def save(**clocks):
        return client.put("/api/settings", headers=headers, json={
            "id": str(uuid.uuid4()), "expected_version": 1, "settings": {**settings, **clocks},
        })

    for clocks in [
        {"entry_end": "15:31"}, {"flatten_time": "15:46"},
        {"flatten_time": "15:30"}, {"flatten_time": "15:20"}, {"entry_start": "15:30"},
    ]:
        assert save(**clocks).status_code == 422
    assert client.app.state.store.queued() == []
    assert save(entry_end="15:30", flatten_time="15:45").status_code == 202


def test_recovery_command_requires_auth_csrf_and_exact_client_id(client):
    identifier = str(uuid.uuid4())
    body = {'id':identifier,'kind':'recover_unknown','client_id':'zdt-unresolved'}
    assert client.post('/api/commands', json=body).status_code == 401
    headers = login(client)
    assert client.post('/api/commands', json=body).status_code == 403
    response = client.post('/api/commands', json=body, headers=headers)
    assert response.status_code == 202
    assert response.json()['payload'] == '{"client_id":"zdt-unresolved"}'
    assert client.post('/api/commands', json=body, headers=headers).status_code == 202
    assert client.post('/api/commands', json={**body,'client_id':'different'},headers=headers).status_code == 409
    assert client.post('/api/commands', json={'id':str(uuid.uuid4()),'kind':'recover_unknown'},headers=headers).status_code == 422
