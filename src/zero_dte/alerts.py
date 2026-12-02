"""Best-effort notifications from the paper engine. The broker never waits for delivery."""
from __future__ import annotations

import asyncio
import logging
import math
import os
from typing import Literal, cast

import httpx

from .models import AlertStatus, now_utc

log = logging.getLogger(__name__)


class WebhookAlerts:
    request_timeout = 3.0
    drain_timeout = 2.0
    retry_delays = (0.5, 1.0)

    def __init__(self, url: str = "", provider: str = "auto", chat_id: str = "", *,
                 transport: httpx.AsyncBaseTransport | None = None, capacity: int = 64):
        if capacity < 1:
            raise ValueError("Alert queue capacity must be positive")
        self._url = None
        self._chat_id = chat_id
        self._transport = transport
        self._queue: asyncio.Queue[str] = asyncio.Queue(maxsize=capacity)
        self._worker: asyncio.Task[None] | None = None
        self._accepting = False
        self._warned_full = False
        self._configured = bool(url)
        self._provider = None
        self._started_at = None
        self._last_success_at = self._last_failure_at = None
        self._last_failure_reason: Literal["Invalid configuration", "HTTP transport unavailable", "Delivery failed",
            "Queue full", "Shutdown deadline", "Worker stopped", "Status unavailable"] | None = None
        self._degraded = False
        self._in_flight = False
        self.delivered = self.failed = self.dropped = 0
        if not url:
            return
        try:
            endpoint = httpx.URL(url)
            if endpoint.scheme not in {"https", "http"} or not endpoint.host:
                raise ValueError
            if provider == "auto":
                if endpoint.host in {"discord.com", "discordapp.com",
                                     "canary.discord.com", "ptb.discord.com"}:
                    provider = "discord"
                elif endpoint.host == "api.telegram.org":
                    provider = "telegram"
                elif endpoint.host == "ntfy.sh":
                    provider = "ntfy"
                else:
                    provider = "generic"
            if provider not in {"discord", "telegram", "ntfy", "generic"}:
                raise ValueError
            if provider == "telegram" and not chat_id:
                raise ValueError
        except (httpx.InvalidURL, ValueError):
            self._failure("Invalid configuration")
            log.warning("Webhook alerts disabled: check URL, provider, and Telegram chat ID")
            return
        self._url, self._provider = endpoint, provider

    @classmethod
    def from_env(cls) -> WebhookAlerts:
        return cls(os.getenv("WEBHOOK_URL", "").strip(),
                   os.getenv("WEBHOOK_PROVIDER", "auto").strip().lower(),
                   os.getenv("WEBHOOK_TELEGRAM_CHAT_ID", "").strip())

    async def __aenter__(self) -> WebhookAlerts:
        self._started_at = now_utc()
        if self._url is not None:
            try:
                if self._transport is None:
                    self._transport = httpx.AsyncHTTPTransport(retries=0)
                self._worker = asyncio.create_task(self._run(), name="webhook-alerts")
                self._accepting = True
            except Exception:
                self._failure("HTTP transport unavailable")
                # Errors may contain a credential-bearing URL or a TLS configuration path.
                log.warning("Webhook alerts disabled: HTTP transport unavailable")
        return self

    def _failure(self, reason: Literal["Invalid configuration", "HTTP transport unavailable", "Delivery failed",
        "Queue full", "Shutdown deadline", "Worker stopped", "Status unavailable"]):
        self._last_failure_at = now_utc()
        self._last_failure_reason = reason
        self._degraded = True

    def snapshot(self) -> AlertStatus:
        stopped = self._worker is not None and self._worker.done()
        status = "disabled" if not self._configured else (
            "degraded" if self._degraded or stopped else "healthy" if self.delivered else "untested")
        return AlertStatus(status=status, provider=cast(Literal["discord", "telegram", "ntfy", "generic"] | None, self._provider), started_at=self._started_at,
            last_success_at=self._last_success_at, last_failure_at=self._last_failure_at,
            last_failure_reason="Worker stopped" if stopped else self._last_failure_reason,
            delivered=self.delivered, failed=self.failed, dropped=self.dropped,
            queued=self._queue.qsize(), in_flight=self._in_flight)

    def enqueue(self, message: str) -> bool:
        if not self._accepting:
            return False
        try:
            self._queue.put_nowait(message[:1000])
        except asyncio.QueueFull:
            self.dropped += 1
            self._failure("Queue full")
            if not self._warned_full:
                self._warned_full = True
                log.warning("Webhook queue full: dropping alerts")
            return False
        self._warned_full = False
        return True

    def _request(self, message: str) -> httpx.Request:
        assert self._url is not None
        if self._provider == "ntfy":
            return httpx.Request("POST", self._url, content=message.encode(),
                                 headers={"Content-Type": "text/plain; charset=utf-8"})
        if self._provider == "discord":
            payload = {"content": message, "allowed_mentions": {"parse": []}}
        elif self._provider == "telegram":
            payload = {"chat_id": self._chat_id, "text": message}
        else:
            payload = {"text": message}
        return httpx.Request("POST", self._url, json=payload)

    async def _deliver(self, message: str) -> bool:
        assert self._transport is not None
        for attempt in range(len(self.retry_delays) + 1):
            retry_after = 0.0
            try:
                # Use the transport directly: HTTPX's client access log includes webhook tokens.
                # One absolute deadline covers connecting, sending, receiving headers, and closing.
                async with asyncio.timeout(self.request_timeout):
                    response = await self._transport.handle_async_request(self._request(message))
                    try:
                        if response.is_success:
                            return True
                        if response.status_code not in {408, 429} and not response.is_server_error:
                            return False
                        retry_header = response.headers.get("Retry-After")
                        if retry_header:
                            try:
                                retry_after = float(retry_header)
                            except ValueError:
                                # HTTP-date or unsupported format: avoid an early retry.
                                return False
                    finally:
                        await response.aclose()
            except (httpx.TransportError, TimeoutError):
                pass
            if (attempt == len(self.retry_delays) or not math.isfinite(retry_after)
                or not 0 <= retry_after <= 5):
                return False
            await asyncio.sleep(max(self.retry_delays[attempt], retry_after))
        return False

    async def _run(self):
        while True:
            message = await self._queue.get()
            self._in_flight = True
            try:
                delivered = await self._deliver(message)
            except asyncio.CancelledError:
                self.dropped += 1
                raise
            except Exception:
                # Keep the worker alive; never log response bodies, messages, or URLs.
                delivered = False
            finally:
                self._in_flight = False
                self._queue.task_done()
            if delivered:
                self.delivered += 1
                self._last_success_at = now_utc()
                self._degraded = False
            else:
                self.failed += 1
                self._failure("Delivery failed")
                log.warning("Webhook delivery failed")

    async def __aexit__(self, *_):
        self._accepting = False
        if self._worker is None:
            return
        try:
            async with asyncio.timeout(self.drain_timeout):
                await self._queue.join()
        except TimeoutError:
            self._failure("Shutdown deadline")
            log.warning("Webhook shutdown deadline reached: dropping pending alerts")
        finally:
            self._worker.cancel()
            await asyncio.gather(self._worker, return_exceptions=True)
            while not self._queue.empty():
                self._queue.get_nowait()
                self.dropped += 1
                self._queue.task_done()
            try:
                async with asyncio.timeout(1):
                    if self._transport is not None:
                        await self._transport.aclose()
            except Exception:
                log.warning("Webhook transport close failed")
