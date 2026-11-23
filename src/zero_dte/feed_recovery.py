"""Bounded observation recovery. Never changes sizing, signals or order prices."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar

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

    async def load(reader, timeout):
        async with asyncio.timeout(timeout):
            books = await reader([symbol])
        quote = books.get(symbol)
        at = now_utc()
        if quote is None:
            raise MarketDataError("No held-contract quote", operation="exit_quotes", category="missing_quote")
        if quote.symbol != symbol or not quote.valid:
            raise MarketDataError("Invalid held-contract book", operation="exit_quotes", category="invalid_quote")
        if not quote.fresh(at, position.settings.quote_max_age_seconds):
            raise MarketDataError("Held-contract quote is stale or future-dated", operation="exit_quotes", category="stale_quote")
        return quote

    try:
        with exit_data_read():
            quote = await load(primary, primary_timeout)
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
            quote = await load(fallback.quotes, fallback_timeout)
            state.error = "Primary exit quotes unavailable; Alpaca quotes used only for closing management"
            engine.record_diagnostic("exit_quote_fallback", {"symbol": symbol, "at": now_utc().isoformat(),
                "quote_at": quote.timestamp.isoformat(), "quality": quote.quality, "bid": quote.bid, "ask": quote.ask})
            return {symbol: quote}
        except Exception as error:
            engine.record_diagnostic("exit_quote_failure", {"symbol": symbol, "at": now_utc().isoformat(),
                "stage": "fallback", "category": failure_category(error)})
    state.error = "Exit quote feeds unavailable; awaiting fresh executable bid"
    # Let manage() reconcile/poll working orders and retain unresolved exposure.
    return {}
