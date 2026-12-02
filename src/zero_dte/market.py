from __future__ import annotations

import asyncio
import json
import os
from contextlib import AsyncExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Protocol

import httpx
from mcp import ClientSession
from mcp.client.auth import OAuthClientProvider, OAuthTokenError
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.auth import OAuthClientInformationFull, OAuthClientMetadata, OAuthToken
from pydantic import AnyUrl

from .feed_recovery import RECOVERY_POLICY, MarketDataError, exit_read_active, failure_category
from .models import (
    MAX_STRIKE_DISTANCE_PCT,
    SUPPORTED_SYMBOLS,
    Bar,
    Contract,
    Quote,
    SpotQuote,
    Symbol,
    finite_number,
    now_utc,
)
from .rules import ET


class MarketDataProvider(Protocol):
    name: str
    quality: str
    async def bars(self, since: datetime | None, at: datetime, *, symbol: Symbol = "SPY") -> list[Bar]: ...
    async def contracts(self, spot: float, at: datetime, *, max_distance_pct: float = 5,
                        symbol: Symbol = "SPY") -> list[Contract]: ...
    async def quotes(self, symbols: list[str]) -> dict[str, Quote]: ...
    async def spot_quote(self, *, symbol: Symbol = "SPY") -> SpotQuote: ...
    async def close(self) -> None: ...


def strike_bounds(spot: float, max_distance_pct: float) -> tuple[float, float]:
    if not 0 < max_distance_pct <= MAX_STRIKE_DISTANCE_PCT:
        raise ValueError("Unsupported contract strike distance")
    fraction = max_distance_pct / 100
    return spot * (1-fraction), spot * (1+fraction)


def stock_bar(raw: dict, symbol: Symbol = "SPY") -> Bar:
    return Bar(symbol=symbol, timestamp=raw["t"], open=raw["o"], high=raw["h"], low=raw["l"],
               close=raw["c"], volume=raw["v"])


class AlpacaData:
    name = "Alpaca"

    def __init__(self, key: str, secret: str, *, stock_feed="iex", option_feed="indicative",
                 transport=None):
        if stock_feed not in {"iex", "sip"} or option_feed not in {"opra", "indicative"}:
            raise ValueError("Unsupported Alpaca feed")
        self.stock_feed, self.option_feed = stock_feed, option_feed
        self.quality = "real" if stock_feed == "sip" and option_feed == "opra" else "indicative"
        self.client = httpx.AsyncClient(headers={"APCA-API-KEY-ID": key,
                                               "APCA-API-SECRET-KEY": secret},
                                        timeout=15, transport=transport)

    async def close(self):
        await self.client.aclose()

    async def spot_quote(self, *, symbol: Symbol = "SPY"):
        response = await self.client.get(f"https://data.alpaca.markets/v2/stocks/{symbol}/trades/latest",
                                         params={"feed": self.stock_feed})
        response.raise_for_status()
        trade = response.json()["trade"]
        return SpotQuote(symbol=symbol, price=trade["p"], timestamp=trade["t"], source=self.name,
                         quality="real" if self.stock_feed == "sip" else "limited")

    async def bars(self, since, at, *, symbol: Symbol = "SPY"):
        # Ten calendar days warm EMA/ATR while memory stays bounded.
        start = max(since, at - timedelta(days=10)) if since else at - timedelta(days=10)
        result: list[Bar] = []
        params = {"symbols": symbol, "timeframe": "1Min", "start": start.isoformat(),
                  "end": at.isoformat(), "feed": self.stock_feed, "adjustment": "raw",
                  "limit": 10000, "sort": "asc"}
        for _ in range(20):
            response = await self.client.get("https://data.alpaca.markets/v2/stocks/bars",
                                             params=params)
            response.raise_for_status()
            raw = response.json()
            result.extend(stock_bar(b, symbol) for b in raw.get("bars", {}).get(symbol, []))
            token = raw.get("next_page_token")
            if not token:
                return result
            params["page_token"] = token
        raise ValueError("Bar pagination exceeded safe bound")

    async def contracts(self, spot, at, *, max_distance_pct: float = 5, symbol: Symbol = "SPY"):
        lower, upper = strike_bounds(spot, max_distance_pct)
        day = at.astimezone(ET).date()
        params = {"underlying_symbols": symbol, "expiration_date": day.isoformat(),
                  "status": "active", "strike_price_gte": str(lower),
                  "strike_price_lte": str(upper), "limit": 1000}
        result = []
        for _ in range(10):
            response = await self.client.get("https://paper-api.alpaca.markets/v2/options/contracts",
                                             params=params)
            response.raise_for_status()
            raw = response.json()
            for item in raw.get("option_contracts", []):
                try:
                    if isinstance(item.get("size"), bool):
                        continue
                    size = finite_number(item.get("size"))
                    if size <= 0 or not size.is_integer():
                        continue
                except (ValueError, TypeError):
                    continue  # Unknown multiplier metadata must never be guessed.
                result.append(Contract(
                    symbol=item["symbol"], underlying=item.get("underlying_symbol", symbol),
                    expiration=item["expiration_date"],
                    strike=float(item["strike_price"]), kind=item["type"],
                    multiplier=int(size),
                    tradable=item.get("tradable", False), known_at=at,
                ))
            if not raw.get("next_page_token"):
                return result
            params["page_token"] = raw["next_page_token"]
        raise ValueError("Contract pagination exceeded safe bound")

    async def quotes(self, symbols):
        result = {}
        for offset in range(0, len(symbols), 100):
            response = await self.client.get(
                "https://data.alpaca.markets/v1beta1/options/quotes/latest",
                params={"symbols": ",".join(symbols[offset:offset + 100]), "feed": self.option_feed},
            )
            response.raise_for_status()
            for symbol, q in response.json().get("quotes", {}).items():
                try:
                    result[symbol] = Quote(symbol=symbol, timestamp=q["t"], bid=q["bp"], ask=q["ap"],
                                       bid_size=q["bs"], ask_size=q["as"],
                                       quality="real" if self.option_feed == "opra" else "indicative",
                                       source="Alpaca OPRA" if self.option_feed == "opra" else "Alpaca indicative")
                except (ValueError, TypeError, KeyError):
                    continue
        return result


class FileTokenStorage:
    """User-authorized standalone OAuth tokens, never inherited from Codex."""

    def __init__(self, path: Path):
        self.path = path

    def read(self) -> dict:
        if not self.path.exists():
            return {}
        return json.loads(self.path.read_text())

    def write(self, field: str, value):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        content = self.read()
        content[field] = value.model_dump(mode="json")
        temporary = self.path.with_suffix(".tmp")
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as stream:
            json.dump(content, stream)
        os.replace(temporary, self.path)
        os.chmod(self.path, 0o600)

    async def get_tokens(self):
        raw = self.read().get("tokens")
        return OAuthToken.model_validate(raw) if raw else None

    async def set_tokens(self, tokens):
        self.write("tokens", tokens)

    async def get_client_info(self):
        raw = self.read().get("client")
        return OAuthClientInformationFull.model_validate(raw) if raw else None

    async def set_client_info(self, client_info: OAuthClientInformationFull):
        self.write("client", client_info)


class RobinhoodOAuthClient(OAuthClientProvider):
    """Renew persisted grants on a 401 after the SDK discovers the trusted issuer.

    The pinned SDK does not restore expiry when loading saved tokens, and its 401
    path otherwise starts a browser grant even when a refresh token is available.
    Keep discovery/issuer validation in the SDK; explicit login remains interactive.
    """

    interactive = False
    _challenge_refresh: str | None = None

    async def _perform_authorization(self) -> httpx.Request:
        context, tokens = self.context, self.context.current_tokens
        if (not self.interactive and context.can_refresh_token() and tokens is not None
            and context.client_metadata.scope in {None, tokens.scope}):
            metadata = context.oauth_metadata
            if (metadata is None or str(metadata.issuer) != context.server_url
                or str(metadata.token_endpoint) != "https://api.robinhood.com/oauth2/token/"):
                raise OAuthTokenError("Robinhood refresh metadata is not trusted; login required")
            self._challenge_refresh = tokens.refresh_token
            return await self._refresh_token()
        return await super()._perform_authorization()

    async def _accept_refresh(self, response: httpx.Response):
        if response.status_code != 200:
            # OAuth error bodies can contain credentials; never include them in logs.
            raise OAuthTokenError(f"Robinhood renewal failed (HTTP {response.status_code}); login may be required")
        try:
            tokens = OAuthToken.model_validate_json(await response.aread())
        except ValueError:
            raise OAuthTokenError("Robinhood returned an invalid renewal response") from None
        if not tokens.access_token or (tokens.expires_in is not None and tokens.expires_in <= 0):
            raise OAuthTokenError("Robinhood returned an unusable renewal token")
        previous = self.context.current_tokens
        if previous is not None:
            # A refresh response need not rotate the refresh token or repeat scope.
            tokens.refresh_token = tokens.refresh_token or previous.refresh_token
            tokens.scope = tokens.scope if tokens.scope is not None else previous.scope
        await self.context.storage.set_tokens(tokens)
        self.context.current_tokens = tokens
        self.context.update_token_expiry(tokens)

    async def _handle_token_response(self, response: httpx.Response) -> None:
        if self._challenge_refresh is None:
            await super()._handle_token_response(response)
            return
        try:
            await self._accept_refresh(response)
        finally:
            self._challenge_refresh = None

    async def _handle_refresh_response(self, response: httpx.Response) -> bool:
        if response.status_code != 200:
            return await super()._handle_refresh_response(response)
        await self._accept_refresh(response)
        return True


_auxiliary_read = ContextVar("auxiliary_market_read", default=False)


@contextmanager
def auxiliary_data_read():
    """An optional read must not tear down the active trader's shared transport."""
    token = _auxiliary_read.set(True)
    try:
        yield
    finally:
        _auxiliary_read.reset(token)


@dataclass(eq=False)
class ConnectionGeneration:
    stack: AsyncExitStack = field(default_factory=AsyncExitStack)
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    finished: asyncio.Event = field(default_factory=asyncio.Event)
    session: ClientSession | None = None
    task: asyncio.Task | None = None
    error: str | None = None


class RobinhoodData:
    name, quality = "Robinhood MCP", "real"
    ALLOWED = frozenset({"get_equity_historicals", "get_option_chains",
                         "get_option_instruments", "get_option_quotes", "get_equity_quotes"})
    RPC_TIMEOUT = RECOVERY_POLICY["market_rpc_timeout_seconds"]
    CLOSE_TIMEOUT = 3.0

    def __init__(self, directory: Path, *, redirect_handler=None, callback_handler=None):
        self.directory = directory
        self.stack = AsyncExitStack()
        self.session: ClientSession | None = None
        self.ids: dict[str, str] = {}
        self.ready = asyncio.Event()
        self.finished = asyncio.Event()
        self.connection_task: asyncio.Task | None = None
        self.connection_error: str | None = None
        self.connection_lock = asyncio.Lock()
        self._generation: ConnectionGeneration | None = None
        self._retiring: set[asyncio.Task] = set()
        self._exit_reads = 0
        self._pending_reconnect = None
        self.closed = False
        self.interactive = redirect_handler is not None or callback_handler is not None

        async def login_required(*_):
            raise RuntimeError("Robinhood needs its own login: run zero-dte robinhood-login")

        # Only this official server is permitted; avoid sending tokens to configurable hosts.
        self.url = "https://agent.robinhood.com/mcp/trading"
        self.auth = RobinhoodOAuthClient(
            server_url=self.url,
            client_metadata=OAuthClientMetadata(
                client_name="SPY paper bot market data", redirect_uris=[AnyUrl("http://localhost:8765/callback")],
                grant_types=["authorization_code", "refresh_token"], response_types=["code"],
                token_endpoint_auth_method="none", scope="internal",
            ),
            storage=FileTokenStorage(directory / "secrets" / "robinhood-oauth.json"),
            redirect_handler=redirect_handler or login_required,
            callback_handler=callback_handler or login_required,
        )
        self.auth.interactive = self.interactive

    async def start(self):
        while True:
            async with self.connection_lock:
                if self.closed:
                    raise RuntimeError("Robinhood provider is closed")
                if self._pending_reconnect is self.session and self.session is not None and not self._exit_reads:
                    await self._disconnect_locked()
                generation = self._generation
                if generation is None or generation.task is None or generation.task.done():
                    self._retire_locked()
                    generation = ConnectionGeneration()
                    self._generation = generation
                    self.stack, self.ready, self.finished = generation.stack, generation.ready, generation.finished
                    self.connection_error, self._pending_reconnect = None, None
                    generation.task = self.connection_task = asyncio.create_task(self._connection(generation))
            # Only the owner has a handshake deadline. Caller cancellation cannot poison
            # shared startup, and no connection lock is held across this wait.
            await generation.ready.wait()
            async with self.connection_lock:
                if self.closed:
                    raise RuntimeError("Robinhood provider is closed")
                if self._generation is not generation:
                    continue
                if generation.error or generation.session is None:
                    message = generation.error or "Robinhood connection unavailable"
                    self._retire_locked()
                    raise RuntimeError(message)
                self.session = generation.session
                return

    async def _connection(self, generation: ConnectionGeneration):
        # Each owner captures its own resources. Old cleanup never mutates a new session.
        try:
            async with generation.stack:
                try:
                    async with asyncio.timeout(380 if self.interactive else self.RPC_TIMEOUT + 10):
                        client = await generation.stack.enter_async_context(
                            httpx.AsyncClient(auth=self.auth, timeout=20))
                        streams = await generation.stack.enter_async_context(
                            streamable_http_client(self.url, http_client=client))
                        generation.session = await generation.stack.enter_async_context(
                            ClientSession(streams[0], streams[1], read_timeout_seconds=timedelta(
                                seconds=360 if self.interactive else self.RPC_TIMEOUT)))
                        await generation.session.initialize()
                        names, cursor = set(), None
                        for _ in range(10):
                            listing = await generation.session.list_tools(cursor=cursor)
                            names.update(t.name for t in listing.tools)
                            cursor = listing.nextCursor
                            if not cursor:
                                break
                        if not self.ALLOWED <= names:
                            raise RuntimeError("Robinhood server lacks required read-only data tools")
                except Exception as error:
                    generation.error = f"Robinhood standalone connection failed ({type(error).__name__}); run robinhood-login"
                    generation.ready.set()  # Publish failure before potentially slow cleanup.
                    raise
                if self._generation is generation:
                    self.session = generation.session
                generation.ready.set()
                await generation.finished.wait()
        except Exception as error:
            generation.error = generation.error or f"Robinhood standalone connection failed ({type(error).__name__}); run robinhood-login"
        finally:
            generation.session = None
            generation.ready.set()
            if self._generation is generation:
                self.session, self.connection_error = None, generation.error

    def _retire_locked(self):
        generation = self._generation
        if generation is not None:
            generation.finished.set()
            generation.ready.set()
            if generation.task is not None:
                self._retiring.add(generation.task)
                generation.task.add_done_callback(self._retiring.discard)
                timer = asyncio.get_running_loop().call_later(self.CLOSE_TIMEOUT, generation.task.cancel)
                generation.task.add_done_callback(lambda _task: timer.cancel())
            self._generation = None
        self.session, self.connection_task, self._pending_reconnect = None, None, None

    async def close(self):
        async with self.connection_lock:
            self.closed = True
            self._retire_locked()
            tasks = set(self._retiring)
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=self.CLOSE_TIMEOUT)
            for task in pending:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _disconnect_locked(self):
        self._retire_locked()

    async def reset(self):
        """Recover a failed transport without interrupting an in-flight held-book read."""
        async with self.connection_lock:
            if self._exit_reads and self.session is not None:
                self._pending_reconnect = self.session
                return
            await self._disconnect_locked()

    async def _invalidate(self, session):
        async with self.connection_lock:
            # An older failed read must not close a connection already replaced by another caller.
            if session is not None and self.session is session:
                if self._exit_reads:
                    self._pending_reconnect = session
                    return
                await self._disconnect_locked()

    async def call(self, name: str, arguments: dict) -> dict:
        if name not in self.ALLOWED:
            raise ValueError("Robinhood trading/account tools are disabled in this adapter")
        if _auxiliary_read.get():
            if self.session is None:
                raise RuntimeError("Optional market read requires an existing connection")
        else:
            await self.start()
        session = self.session
        if session is None:
            raise MarketDataError("Market session unavailable", operation=name, category="transport")
        critical = exit_read_active() and not _auxiliary_read.get()
        if critical:
            self._exit_reads += 1
        try:
            retries = 0 if _auxiliary_read.get() else RECOVERY_POLICY["tool_error_retries"]
            for attempt in range(retries + 1):
                try:
                    async with asyncio.timeout(self.RPC_TIMEOUT):
                        result = await session.call_tool(name, arguments, read_timeout_seconds=timedelta(
                            seconds=self.RPC_TIMEOUT
                        ))
                except asyncio.CancelledError:
                    if critical and session is self.session:
                        self._pending_reconnect = session
                    raise
                except Exception as error:
                    if not _auxiliary_read.get():
                        await self._invalidate(session)
                    raise MarketDataError(f"Robinhood data request failed ({type(error).__name__}); reconnecting",
                        operation=name, category=failure_category(error)) from None
                if not result.isError:
                    break
                if attempt == retries:
                    raise MarketDataError(f"Robinhood read-only tool failed: {name}",
                        operation=name, category="tool_error")
                await asyncio.sleep(.05)
            try:
                raw = result.structuredContent
                if raw is None:
                    raw = next(json.loads(c.text) for c in result.content if c.type == "text")
                if not isinstance(raw, dict) or not isinstance(raw.get("data", raw), dict):
                    raise ValueError
            except (ValueError, StopIteration, AttributeError, TypeError):
                raise MarketDataError("Robinhood returned an invalid data object",
                    operation=name, category="response_shape") from None
            if critical and self._pending_reconnect is session:
                # A successful priority request proves this transport is still usable.
                self._pending_reconnect = None
            return raw.get("data", raw)
        finally:
            if critical:
                self._exit_reads -= 1

    async def bars(self, since, at, *, symbol: Symbol = "SPY"):
        # Respect the server's 5000-bar cap: request chunks of <= 2 extended-hours days.
        start = max(since, at - timedelta(days=10)) if since else at - timedelta(days=10)
        result = []
        while start < at:
            end = min(start + timedelta(days=2), at)
            raw = await self.call("get_equity_historicals", {
                "symbols": [symbol], "start_time": start.isoformat(), "end_time": end.isoformat(),
                "interval": "minute", "bounds": "extended", "adjustment_type": "none",
            })
            for item in raw.get("results") or []:
                if not item or item.get("symbol", symbol) != symbol:
                    continue
                for b in item.get("bars") or []:
                    if b and not b.get("interpolated"):
                        result.append(Bar(symbol=symbol, timestamp=b["begins_at"], open=b["open_price"],
                                          high=b["high_price"], low=b["low_price"],
                                          close=b["close_price"], volume=b["volume"]))
            start = end
        return sorted({b.timestamp: b for b in result}.values(), key=lambda b: b.timestamp)

    async def spot_quote(self, *, symbol: Symbol = "SPY"):
        raw = await self.call("get_equity_quotes", {"symbols": [symbol]})
        candidates = []
        for result in raw.get("results") or []:
            quote = result.get("quote") if result else None
            if not quote or quote.get("symbol") != symbol or not quote.get("has_traded"):
                continue
            for price_field, time_field in (
                ("last_trade_price", "venue_last_trade_time"),
                ("last_non_reg_trade_price", "venue_last_non_reg_trade_time"),
            ):
                if quote.get(price_field) and quote.get(time_field) and float(quote[price_field]) > 0:
                    candidates.append(SpotQuote(symbol=symbol, price=quote[price_field], timestamp=quote[time_field],
                                                 source=self.name))
        if not candidates:
            raise RuntimeError(f"No timestamped {symbol} trade is available")
        return max(candidates, key=lambda quote: quote.timestamp)

    async def contracts(self, spot, at, *, max_distance_pct: float = 5, symbol: Symbol = "SPY"):
        lower, upper = strike_bounds(spot, max_distance_pct)
        day = at.astimezone(ET).date()
        chains = await self.call("get_option_chains", {"underlying_symbol": symbol})
        result = []
        for chain in chains.get("chains") or []:
            if day.isoformat() not in (chain.get("expiration_dates") or []):
                continue
            params = {"chain_id": chain["id"], "expiration_dates": day.isoformat(),
                      "state": "active"}
            for _ in range(20):
                raw = await self.call("get_option_instruments", params)
                for item in raw.get("instruments") or []:
                    # The upstream tradability query filter can return an empty chain.
                    # Enforce eligibility locally on every returned instrument instead.
                    if (not item or item.get("state") != "active"
                        or item.get("tradability") != "tradable"
                        or item.get("chain_id") != chain["id"]
                        or item.get("chain_symbol") != symbol
                        or item.get("expiration_date") != day.isoformat()
                        or item.get("underlying_type") != "equity"
                        or item.get("type") not in {"call", "put"}):
                        continue
                    strike = float(item["strike_price"])
                    if not lower <= strike <= upper:
                        continue
                    letter = "C" if item["type"] == "call" else "P"
                    option = f"{symbol}{day:%y%m%d}{letter}{round(strike * 1000):08d}"
                    self.ids[option] = item["id"]
                    ticks = item["min_ticks"]
                    # Reject unfamiliar tiered tick schedules rather than round incorrectly.
                    if ticks["above_tick"] != ticks["below_tick"]:
                        continue
                    result.append(Contract(
                        provider_id=item["id"], symbol=option, underlying=symbol, expiration=day, strike=strike, kind=item["type"],
                        multiplier=int(float(item["trade_value_multiplier"])),
                        tick=float(ticks["below_tick"]),
                        tradable=item["tradability"] == "tradable", known_at=at,
                    ))
                if not raw.get("next"):
                    break
                params["cursor"] = raw["next"]
            else:
                raise ValueError("Robinhood contract pagination exceeded safe bound")
        return result

    def seed_contract_id(self, contract: Contract):
        if contract.provider_id:
            self.ids[contract.symbol] = contract.provider_id

    async def quotes(self, symbols):
        missing = [s for s in symbols if s not in self.ids]
        if missing and (_auxiliary_read.get() or exit_read_active()):
            raise MarketDataError("Optional quote mapping is not ready",
                operation="get_option_quotes", category="mapping_unavailable")
        if missing:
            # Rebuild mapping after engine restart using OCC strikes from known bot contracts.
            discovered: list[tuple[str, float, float]] = []
            for symbol in missing:
                underlying = symbol[:-15]
                if underlying not in SUPPORTED_SYMBOLS:
                    raise ValueError("Unsupported option underlying")
                strike = int(symbol[-8:]) / 1000
                if symbol in self.ids or any(t == underlying and lo <= strike <= hi for t, lo, hi in discovered):
                    continue
                await self.contracts(strike, now_utc(), symbol=underlying)
                discovered.append((underlying, *strike_bounds(strike, 5)))
        ids = {self.ids[s]: s for s in symbols if s in self.ids}
        result = {}
        identifiers = list(ids)
        for offset in range(0, len(identifiers), 20):
            raw = await self.call("get_option_quotes", {
                "instrument_ids": identifiers[offset:offset + 20],
            })
            for item in raw.get("results") or []:
                try:
                    q = item.get("quote") if isinstance(item, dict) else None
                    if not q or q["instrument_id"] not in ids:
                        continue
                    symbol = ids[q["instrument_id"]]
                    result[symbol] = Quote(symbol=symbol, timestamp=q["updated_at"], bid=q["bid_price"],
                                           ask=q["ask_price"], bid_size=q["bid_size"],
                                           ask_size=q["ask_size"], quality="real", source=self.name)
                except (ValueError, TypeError, KeyError):
                    continue
        return result


def provider_from_env(directory: Path) -> MarketDataProvider:
    name = os.getenv("MARKET_DATA_PROVIDER", "alpaca")
    if name == "robinhood":
        return RobinhoodData(directory)
    if name != "alpaca":
        raise ValueError("MARKET_DATA_PROVIDER must be alpaca or robinhood")
    return AlpacaData(os.getenv("ALPACA_API_KEY", ""), os.getenv("ALPACA_SECRET_KEY", ""),
                      stock_feed=os.getenv("ALPACA_STOCK_FEED", "iex"),
                      option_feed=os.getenv("ALPACA_OPTION_FEED", "indicative"))
