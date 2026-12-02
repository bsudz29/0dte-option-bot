import copy
import json
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient

from zero_dte.api import compact_snapshot, create_app
from zero_dte.models import EngineState


def test_compact_stream_keeps_history_until_change_and_reconnect_starts_full():
    market = {
        "bars": [{"timestamp": i, "close": 100 + i} for i in range(360)],
        "indicator_points": [{"timestamp": i, "ema9": 100 + i} for i in range(360)],
        "live_quote": {"price": 500},
    }
    full = {
        "bars": market["bars"],
        "indicator_points": market["indicator_points"],
        "markets": {"SPY": copy.deepcopy(market), "QQQ": copy.deepcopy(market)},
    }
    cache = {}
    first = compact_snapshot(full, cache)
    assert first["markets"]["SPY"]["bars"] == full["bars"]
    assert "bars" not in first and "indicator_points" not in first
    following = copy.deepcopy(full)
    following["markets"]["SPY"]["live_quote"]["price"] = 501
    delta = compact_snapshot(following, cache)
    assert delta["markets"]["SPY"] == {"live_quote": {"price": 501}}
    assert len(json.dumps(delta)) < len(json.dumps(first)) / 20
    # Corrections inside the existing history must not be lost, even with unchanged length/timestamps.
    following["markets"]["SPY"]["bars"][-2]["close"] = 999
    changed = compact_snapshot(following, cache)
    assert changed["markets"]["SPY"]["bars"][-2]["close"] == 999
    assert "bars" not in changed["markets"]["QQQ"]
    del following["markets"]["QQQ"]
    compact_snapshot(following, cache)
    following["markets"]["QQQ"] = copy.deepcopy(market)
    assert "bars" in compact_snapshot(following, cache)["markets"]["QQQ"]
    assert "bars" in compact_snapshot(following, {})["markets"]["SPY"]
    assert full["markets"]["SPY"]["bars"][-2]["close"] != 999


def test_authenticated_heartbeat_reads_current_state_without_loading_dashboard(
    tmp_path, monkeypatch
):
    import zero_dte.api as api

    at = datetime(2026, 11, 23, 15, 30, tzinfo=UTC)
    monkeypatch.setattr(api, "now_utc", lambda: at)
    app = create_app(tmp_path, password="test-password-with-24-chars")
    client = TestClient(app)
    assert client.get("/api/heartbeat").status_code == 401
    client.post("/api/login", json={"password": "test-password-with-24-chars"})
    state = EngineState(heartbeat=at, paused=False, connected=True, reconciled=True)
    app.state.store.save(state, {})

    def forbid_load():
        raise AssertionError("Heartbeat must not parse chart history or experiment state")

    monkeypatch.setattr(app.state.store, "load", forbid_load)
    response = client.get("/api/heartbeat")
    data = response.json()
    assert response.status_code == 200 and len(response.content) < 600
    assert response.headers["cache-control"] == "no-store"
    assert data["engine_stale"] is False and data["paused"] is False
    assert data["connected"] is True and data["reconciled"] is True
    assert set(data) == {
        "server_time",
        "heartbeat",
        "paused",
        "pause_reason",
        "connected",
        "reconciled",
        "error",
        "critical_condition",
        "engine_stale",
    }
    for stamp in [None, at - timedelta(seconds=11), at + timedelta(seconds=1)]:
        state.heartbeat = stamp
        app.state.store.save(state, {})
        assert client.get("/api/heartbeat").json()["engine_stale"] is True
    state.heartbeat, state.paused, state.pause_reason = at, True, "Paused by operator"
    app.state.store.save(state, {})
    assert client.get("/api/heartbeat").json()["pause_reason"] == "Paused by operator"


def test_journal_deltas_send_changes_and_empty_lists_without_losing_reconnect_history():
    market = {
        "bars": [{"timestamp": 1, "close": 100}],
        "indicator_points": [{"timestamp": 1, "ema9": 100}],
    }
    keys = ("notification_events", "activity_events", "trades", "commands", "jobs")
    full = {
        "markets": {"SPY": market},
        "heartbeat": "first",
        **{k: [{"id": i, "payload": "x" * 500} for i in range(20)] for k in keys},
    }
    charts, journal = {}, {}
    first = compact_snapshot(full, charts, journal)
    assert first["stream_version"] == 2 and all(k in first for k in keys)
    delta = compact_snapshot({**full, "heartbeat": "second"}, charts, journal)
    assert all(k not in delta for k in keys) and delta["heartbeat"] == "second"
    assert len(json.dumps(delta)) < len(json.dumps(first)) / 50
    changed = compact_snapshot(
        {**full, "trades": [], "commands": [{"id": "new", "status": "applied"}]}, charts, journal
    )
    assert changed["trades"] == [] and changed["commands"][0]["status"] == "applied"
    assert "notification_events" not in changed
    reconnect = compact_snapshot(full, {}, {})
    assert all(k in reconnect for k in keys) and "bars" in reconnect["markets"]["SPY"]
    legacy = compact_snapshot(full, {})
    assert legacy["stream_version"] == 1 and all(k in legacy for k in keys)
