"""Bounded quote recovery with explicit source-quality and clock policies."""
from __future__ import annotations

import asyncio
from asyncio import sleep as quote_clock_sleep
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Literal

import httpx

from .models import now_utc

RECOVERY_POLICY = {
    "primary_exit_timeout_seconds": 3.0,
    "fallback_exit_timeout_seconds": 3.0,
    "market_rpc_timeout_seconds": 8.0,
    "tool_error_retries": 1,
    "auxiliary_quote_batch_size": 20,
    "auxiliary_quote_timeout_seconds": .75,
    "capture_tick_clock": "observation_time",
}
EXIT_QUOTE_POLICY = {
    "real_quote_future_wait_seconds": 1.0,
    "fallback_required_quality": "real",
    "fallback_option_feed": "opra",
    "preserve_source_timestamps": True,
    "shadow_future_quotes": "defer_until_source_time",
}

_exit_read = ContextVar("exit_market_read", default=False)


class MarketDataError(RuntimeError):
    def __init__(self, message: str, *, operation: str, category: str):
        super().__init__(message)
        self.operation, self.category = operation, category


@contextmanager
def exit_data_read():
    token = _exit_read.set(True)
    try:
        yield
    finally:
        _exit_read.reset(token)


def exit_read_active():
    return _exit_read.get()


def failure_category(error):
    if isinstance(error, MarketDataError):
        return error.category
    if isinstance(error, httpx.HTTPStatusError) and error.response.status_code in {401, 403}:
        return "unauthorized" if error.response.status_code == 401 else "entitlement"
    if isinstance(error, TimeoutError) or "Timeout" in type(error).__name__:
        return "timeout"
    if type(error).__name__ in {"ConnectError", "ReadError", "WriteError", "RemoteProtocolError"}:
        return "transport"
    return "request_failed"


async def read_exit_quotes(engine, primary, fallback, shadow, *, primary_timeout=3.0, fallback_timeout=3.0):
    """Only closing management receives fallback books; missing/stale books also recover."""
    state, position = engine.state, engine.state.position
    if position is None:
        return {}
    symbol = position.contract.symbol

    async def load(reader, request_budget, stage):
        async with asyncio.timeout(request_budget):
            books = await reader([symbol])
            quote = books.get(symbol)
            at = now_utc()
            if quote is not None and quote.quality == "real":
                ahead = (quote.timestamp - at).total_seconds()
                if 0 < ahead <= EXIT_QUOTE_POLICY["real_quote_future_wait_seconds"]:
                    engine.record_diagnostic("exit_quote_clock_wait", {"symbol": symbol,
                        "stage": stage, "received_at": at.isoformat(),
                        "source_timestamp": quote.timestamp.isoformat(), "wait_seconds": ahead})
                    # Never spend a future observation before its source timestamp.
                    # Preserve it verbatim; freshness remains strict everywhere else.
                    await quote_clock_sleep(ahead)
            at = now_utc()
        if quote is None:
            raise MarketDataError("No held-contract quote", operation="exit_quotes", category="missing_quote")
        if quote.symbol != symbol or not quote.valid_for_exit:
            raise MarketDataError("Invalid held-contract book", operation="exit_quotes", category="invalid_quote")
        if quote.quality != "real" and (stage == "fallback" or not engine.allow_indicative):
            raise MarketDataError("Closing quote is not real market data", operation="exit_quotes", category="quote_quality")
        if not quote.fresh(at, position.settings.quote_max_age_seconds):
            category = "future_quote" if quote.timestamp > at else "stale_quote"
            raise MarketDataError("Held-contract quote is stale or future-dated", operation="exit_quotes", category=category)
        return quote

    try:
        with exit_data_read():
            quote = await load(primary, primary_timeout, "primary")
        if state.error and state.error.startswith(("Primary exit quotes unavailable", "Exit quote feeds unavailable")):
            state.error = None
            engine.record_diagnostic("exit_quote_recovered", {"symbol": symbol, "at": now_utc().isoformat()})
        return {symbol: quote}
    except Exception as error:
        detail = {"symbol": symbol, "at": now_utc().isoformat(), "stage": "primary", "category": failure_category(error)}
        engine.record_diagnostic("exit_quote_failure", detail)
        # Record the primary failure even when the fallback also fails.
        shadow.emit("gap", {"reason": "primary exit quote feed unavailable", **detail})
    if fallback is not None:
        try:
            quote = await load(fallback.quotes, fallback_timeout, "fallback")
            state.error = "Primary exit quotes unavailable; Alpaca quotes used only for closing management"
            engine.record_diagnostic("exit_quote_fallback", {"symbol": symbol, "at": now_utc().isoformat(),
                "quote_at": quote.timestamp.isoformat(), "quality": quote.quality, "bid": quote.bid, "ask": quote.ask})
            shadow.quotes([symbol], {symbol: quote}, now_utc())
            return {symbol: quote}
        except Exception as error:
            engine.record_diagnostic("exit_quote_failure", {"symbol": symbol, "at": now_utc().isoformat(),
                "stage": "fallback", "category": failure_category(error)})
    state.error = "Exit quote feeds unavailable; awaiting fresh real bid"
    # Let manage() reconcile/poll working orders and retain unresolved exposure.
    return {}


async def probe_backup_feed(fallback, symbol: str) -> tuple[Literal["healthy", "degraded"], str | None]:
    """Observe backup health without touching trading state or gating exposure."""
    try:
        async with asyncio.timeout(3):
            quotes = await fallback.quotes([symbol])
        quote = quotes.get(symbol)
        if (quote is None or quote.symbol != symbol or quote.quality != "real"
                or not quote.valid_for_exit or not quote.fresh(now_utc(), 10)):
            return "degraded", "No fresh executable real backup quote"
        return "healthy", None
    except httpx.HTTPStatusError as error:
        if error.response.status_code == 403:
            try:
                message = str(error.response.json().get("message", "")).lower()
            except (ValueError, AttributeError):
                message = ""
            return "degraded", ("OPRA agreement is not signed" if "agreement" in message and "signed" in message
                                else "Backup feed access denied (HTTP 403)")
        return "degraded", f"Backup feed HTTP {error.response.status_code}"
    except Exception as error:
        return "degraded", f"Backup feed {failure_category(error)}"
