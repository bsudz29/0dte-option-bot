import base64
import json

import pytest
from fastapi.testclient import TestClient

from zero_dte.api import create_app
from zero_dte.http_limits import MAX_REQUEST_BODY_BYTES, RequestBodyLimitMiddleware
from zero_dte.storage import Store

PASSWORD = "isolated-dashboard-test-password"


@pytest.fixture
def client(tmp_path):
    return TestClient(create_app(tmp_path, password=PASSWORD))


def test_actual_body_limit_applies_to_chunked_and_understated_requests(client):
    large = json.dumps({"password": "x" * 20000}).encode()
    assert client.post("/api/login", content=large).status_code == 413
    response = client.post(
        "/api/login",
        content=iter([large[:8000], large[8000:]]),
        headers={"Content-Type": "application/json"},
    )
    assert response.request.headers.get("content-length") is None
    assert response.status_code == 413
    assert (
        client.post(
            "/api/login",
            content=large,
            headers={"Content-Length": "0", "Content-Type": "application/json"},
        ).status_code
        == 413
    )
    assert (
        client.post("/api/login", content=b"{}", headers={"Content-Length": "-1"}).status_code
        == 400
    )


def test_valid_chunked_json_and_exact_body_boundary_are_replayed_to_parser(client):
    small = json.dumps({"password": PASSWORD}).encode()
    response = client.post(
        "/api/login",
        content=iter([small[:7], small[7:]]),
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 200 and response.json()["csrf"]
    exact = small + b" " * (MAX_REQUEST_BODY_BYTES - len(small))
    assert (
        client.post(
            "/api/login", content=iter([exact]), headers={"Content-Type": "application/json"}
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/api/login", content=iter([exact, b" "]), headers={"Content-Type": "application/json"}
        ).status_code
        == 413
    )


async def test_oversized_body_stops_reading_before_downstream_app_runs():
    calls, sent = [], []

    async def downstream(*args):
        raise AssertionError("Oversized request reached parser")

    async def receive():
        calls.append(1)
        return {"type": "http.request", "body": b"x" * 4096, "more_body": True}

    async def send(message):
        sent.append(message)

    app = RequestBodyLimitMiddleware(downstream)
    await app({"type": "http"}, receive, send)
    assert len(calls) == 5 and sent[0]["status"] == 413


def seed(store, count, *, prefix="record", timestamp="2026-11-24T12:00:00+00:00"):
    with store.connection() as db:
        for i in range(count):
            identifier = f"{prefix}-{i:03}"
            db.execute(
                "INSERT INTO trades VALUES(?,?,?)",
                (identifier, json.dumps({"id": identifier}), timestamp),
            )


def test_journal_pages_reach_all_rows_with_tied_times_and_concurrent_inserts(tmp_path):
    store = Store(tmp_path)
    seed(store, 125)
    first = store.journal_page(limit=50)
    assert first["total"] == 125 and len(first["items"]) == 50
    seed(store, 2, prefix="new", timestamp="2026-11-23T12:00:00+00:00")
    # Even a late/backfilled insert must not change membership while paging.
    pages = [first]
    while pages[-1]["next_cursor"]:
        pages.append(store.journal_page(limit=50, cursor=pages[-1]["next_cursor"]))
    ids = [row["id"] for page in pages for row in page["items"]]
    assert len(ids) == len(set(ids)) == 125
    assert all(page["total"] == 125 for page in pages)
    assert store.journal_page(cursor=first["cursor"])["items"] == first["items"]
    assert store.journal_page()["total"] == 127


def test_journal_requires_auth_and_validates_page_parameters(client):
    assert client.get("/api/journal").status_code == 401
    assert client.post("/api/login", json={"password": PASSWORD}).status_code == 200
    seed(client.app.state.store, 125)
    first = client.get("/api/journal?limit=50").json()
    assert first["total"] == 125 and len(first["items"]) == 50
    last = client.get("/api/journal", params={"cursor": first["next_cursor"], "limit": 100}).json()
    assert len(last["items"]) == 75 and last["next_cursor"] is None
    assert client.get("/api/journal?limit=101").status_code == 422
    assert client.get("/api/journal?limit=0").status_code == 422
    for value in [
        "invalid",
        base64.urlsafe_b64encode(b'{"v":1,"anchor":true,"before":null}').decode(),
        base64.urlsafe_b64encode(b'{"v":1,"anchor":1,"before":[1,2]}').decode(),
    ]:
        assert client.get("/api/journal", params={"cursor": value}).status_code == 400


def test_empty_journal_has_explicit_total_and_no_older_page(tmp_path):
    page = Store(tmp_path).journal_page()
    assert page["total"] == 0 and page["items"] == [] and page["next_cursor"] is None
