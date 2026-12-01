import json
from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from zero_dte.api import create_app
from zero_dte.models import now_utc
from zero_dte.monitor import Config, check, cycle, load_failures

TOKEN = "test-monitor-token-0123456789abcdef"


def test_monitor_credential_cannot_read_account_or_issue_commands(tmp_path, monkeypatch):
    monkeypatch.setenv("MONITOR_TOKEN", TOKEN)
    client = TestClient(create_app(tmp_path, password="a-long-dashboard-password"))
    headers = {"Authorization": "Bearer " + TOKEN}
    assert client.get("/api/heartbeat", headers=headers).status_code == 200
    assert client.get("/api/status", headers=headers).status_code == 401
    assert client.get("/api/session", headers=headers).status_code == 401
    assert client.post("/api/commands", headers=headers,
                       json={"id": "4155128d-25d9-4038-bb3b-344c7379d197", "kind": "resume"}).status_code == 401
    assert client.get("/api/heartbeat", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert not client.app.state.store.queued()
    monkeypatch.delenv("MONITOR_TOKEN")
    client = TestClient(create_app(tmp_path, password="a-long-dashboard-password"))
    assert client.get("/api/heartbeat", headers=headers).status_code == 401


@pytest.fixture
def config(tmp_path):
    return Config("http://api:8080", TOKEN, "https://hc-ping.com/test-secret", tmp_path / "status.json")


def heartbeat(**kwargs):
    return {"heartbeat": now_utc().isoformat(), "engine_stale": False,
            "connected": True, "reconciled": True, "error": None, "paused": True, **kwargs}


def test_reports_after_three_failures_recovers_and_retries_delivery(config):
    mode, delivered, calls = {"value": "healthy", "delivery": True}, [], []

    def handle(request):
        calls.append((request.method, request.url.path))
        if request.url.host == "hc-ping.com":
            delivered.append((request.url.path, request.content.decode()))
            return httpx.Response(200 if mode["delivery"] else 503)
        if request.url.path == "/healthz":
            return httpx.Response(200, json={"api": "ok", "mode": "PAPER"})
        assert request.headers["Authorization"] == "Bearer " + TOKEN
        return httpx.Response(200, json=heartbeat(engine_stale=mode["value"] != "healthy"))

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        healthy = cycle(client, config, 0)
        assert healthy["watchdog_delivery"] == "delivered"
        mode["value"] = "stale"
        result = healthy
        for count in range(1, 4):
            result = cycle(client, config, result["consecutive_failures"])
            assert result["consecutive_failures"] == count
            assert len(delivered) == (2 if count == 3 else 1)
        assert delivered[-1] == ("/test-secret/fail", "engine_stale")
        assert load_failures(config.state_path) == 3
        mode["value"], mode["delivery"] = "healthy", False
        assert cycle(client, config, 3)["watchdog_delivery"] == "failed"
        mode["delivery"] = True
        assert cycle(client, config, 0)["watchdog_delivery"] == "delivered"
    assert all(method == "GET" for method, path in calls if path in {"/healthz", "/api/heartbeat"})
    assert TOKEN not in config.state_path.read_text()
    assert "test-secret" not in config.state_path.read_text()


@pytest.mark.parametrize(("payload_factory", "reason"), [
    (lambda: heartbeat(heartbeat=(now_utc() - timedelta(minutes=1)).isoformat()), "engine_stale"),
    (lambda: heartbeat(heartbeat=(now_utc() + timedelta(minutes=1)).isoformat()), "engine_stale"),
    (lambda: heartbeat(heartbeat=None), "heartbeat_invalid"),
    (lambda: heartbeat(connected=False), "engine_not_ready"),
    (lambda: heartbeat(reconciled=False), "engine_not_ready"),
    (lambda: heartbeat(error="Private account diagnostics"), "engine_error"),
    (lambda: {}, "heartbeat_invalid"),
])
def test_never_reports_unhealthy_engine_as_success(config, payload_factory, reason):
    # Collection may precede execution by more than the 30-second freshness limit.
    payload = payload_factory()
    def handle(request):
        return httpx.Response(200, json={"api": "ok", "mode": "PAPER"}
                              if request.url.path == "/healthz" else payload)
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        assert check(client, config) == reason


def test_api_up_engine_auth_expired_and_host_down_are_distinct(config):
    def handle(request):
        if request.url.path == "/healthz":
            return httpx.Response(200, json={"api": "ok", "mode": "PAPER"})
        return httpx.Response(401)
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        assert check(client, config) == "monitor_auth_failed"
    def offline(request):
        raise httpx.ConnectError("secret URL must not be logged")
    with httpx.Client(transport=httpx.MockTransport(offline)) as client:
        result = cycle(client, config, 2)
        assert result["reason"] == "api_unreachable"
        assert result["watchdog_delivery"] == "failed"
        assert "secret URL" not in json.dumps(result)


def test_oversized_or_redirected_responses_cannot_mark_healthy(config):
    for response in [httpx.Response(200, content=b"x" * 20000),
                     httpx.Response(302, headers={"location": "https://evil.example"})]:
        with httpx.Client(transport=httpx.MockTransport(lambda request, value=response: value)) as client:
            assert check(client, config) == "api_unreachable"


@pytest.mark.parametrize(("api", "ping"), [
    ("http://public.example", "https://hc-ping.com/secret"),
    ("https://api.example/path", "https://hc-ping.com/secret"),
    ("http://api:8080", "http://hc-ping.com/secret"),
    ("http://api:8080", "https://user:password@hc-ping.com/secret"),
    ("http://api:8080", "https://hc-ping.com/secret?token=private"),
])
def test_rejects_insecure_monitor_configuration(tmp_path, api, ping):
    with pytest.raises(ValueError):
        Config(api, TOKEN, ping, tmp_path / "state.json")
