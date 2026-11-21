import asyncio
import json
import logging
from unittest.mock import Mock

import httpx
import pytest

from zero_dte.alerts import WebhookAlerts


@pytest.mark.parametrize(("url", "provider", "expected"), [
    ("https://discord.com/api/webhooks/1/test-key", "auto",
     {"content": "PAPER fill +$1.00", "allowed_mentions": {"parse": []}}),
    ("https://api.telegram.org/botTEST/sendMessage", "auto",
     {"text": "PAPER fill +$1.00", "chat_id": "-123456"}),
    ("https://ntfy.sh/test-key", "auto", "PAPER fill +$1.00"),
    ("https://notification.example/test-key", "ntfy", "PAPER fill +$1.00"),
    ("https://notification.example/test-key", "auto", {"text": "PAPER fill +$1.00"}),
])
async def test_webhook_formats(url, provider, expected):
    requests = []

    def receive(request):
        requests.append(request)
        return httpx.Response(204)

    async with WebhookAlerts(url, provider, "-123456", transport=httpx.MockTransport(receive)) as alerts:
        assert alerts.enqueue("PAPER fill +$1.00")
    assert alerts.delivered == 1 and alerts.failed == 0
    [sent] = requests
    assert sent.method == "POST" and str(sent.url) == url
    if isinstance(expected, str):
        assert sent.headers["Content-Type"].startswith("text/plain")
        assert sent.content.decode() == expected
    else:
        assert sent.headers["Content-Type"] == "application/json"
        assert json.loads(sent.content) == expected


@pytest.mark.parametrize(("url", "provider"), [
    ("", "auto"), ("https://api.telegram.org/botSECRET/sendMessage", "auto"),
    ("file:///private/SECRET", "generic"), ("https://example.org/SECRET", "unknown"),
])
async def test_unconfigured_or_invalid_alerts_do_not_start_http(monkeypatch, caplog, url, provider):
    monkeypatch.setenv("WEBHOOK_URL", url)
    monkeypatch.setenv("WEBHOOK_PROVIDER", provider)
    monkeypatch.delenv("WEBHOOK_TELEGRAM_CHAT_ID", raising=False)
    transport = Mock()
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", transport)
    async with WebhookAlerts.from_env() as alerts:
        assert not alerts.enqueue("test")
    transport.assert_not_called()
    assert "SECRET" not in caplog.text


async def test_transient_errors_retry_in_order_permanent_errors_do_not(caplog):
    messages = []
    secret = "credential-that-must-not-be-logged"

    def receive(request):
        text = json.loads(request.content)["text"]
        messages.append(text)
        attempts = messages.count(text)
        if text == "entry":
            if attempts == 1:
                raise httpx.ConnectError(str(request.url))
            return httpx.Response(503 if attempts == 2 else 200, text=secret)
        if text == "exit":
            return httpx.Response(429 if attempts == 1 else 200, headers={"Retry-After": "0"})
        if text == "timeout":
            raise httpx.ReadTimeout(secret)
        if text == "long cooldown":
            return httpx.Response(429, headers={"Retry-After": "3600"})
        return httpx.Response(403, text=secret)

    caplog.set_level(logging.DEBUG)
    async with WebhookAlerts(f"https://example.org/{secret}", transport=httpx.MockTransport(receive)) as alerts:
        alerts.retry_delays = (0, 0)
        for message in ("entry", "exit", "timeout", "long cooldown", secret):
            assert alerts.enqueue(message)
    assert messages == ["entry"] * 3 + ["exit"] * 2 + ["timeout"] * 3 + ["long cooldown", secret]
    assert alerts.delivered == 2 and alerts.failed == 3
    assert "Webhook delivery failed" in caplog.text and secret not in caplog.text


async def test_slow_delivery_overflow_and_bounded_shutdown(caplog):
    started = asyncio.Event()
    canceled = asyncio.Event()

    async def stalled(_):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            canceled.set()

    alerts = WebhookAlerts("https://example.org/secret", capacity=1,
                           transport=httpx.MockTransport(stalled))
    alerts.drain_timeout = .03
    async with asyncio.timeout(.5):
        async with alerts:
            assert alerts.enqueue("entry")
            await started.wait()
            assert alerts.enqueue("exit")  # The worker is still blocked on the entry.
            assert not alerts.enqueue("another fill")
            assert alerts.dropped == 1
        assert not alerts.enqueue("after shutdown")
    assert canceled.is_set()
    assert alerts.dropped == 3 and alerts.delivered == 0
    assert "queue full" in caplog.text and "shutdown deadline" in caplog.text


async def test_request_deadline_and_worker_survives_unexpected_error(caplog):
    calls = []

    async def receive(request):
        message = json.loads(request.content)["text"]
        calls.append(message)
        if message == "stalled":
            await asyncio.Event().wait()
        if message == "unexpected":
            raise RuntimeError("exception-secret")
        return httpx.Response(200)

    async with WebhookAlerts("https://example.org/secret", transport=httpx.MockTransport(receive)) as alerts:
        alerts.request_timeout = .02
        alerts.retry_delays = (0, 0)
        for text in ["stalled", "unexpected", "recovered"]:
            assert alerts.enqueue(text)
    assert calls == ["stalled"] * 3 + ["unexpected", "recovered"]
    assert alerts.failed == 2 and alerts.delivered == 1
    assert "exception-secret" not in caplog.text
