import asyncio
import json
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest

from zero_dte.market import AlpacaData, FileTokenStorage, RobinhoodData


async def test_explicit_feed_and_paginated_bars(at):
    seen = []
    async def handler(request):
        seen.append(request)
        raw = {"bars": {"SPY": [{"t": (at - timedelta(minutes=1)).isoformat(),
                                  "o": 715, "h": 716, "l": 714, "c": 715, "v": 1000}]}}
        if "page_token" not in request.url.params:
            raw["next_page_token"] = "second"
        return httpx.Response(200, json=raw)
    provider = AlpacaData("key", "secret", transport=httpx.MockTransport(handler))
    bars = await provider.bars(at - timedelta(minutes=2), at)
    assert len(bars) == 2
    assert seen[0].url.params["feed"] == "iex"
    assert seen[1].url.params["page_token"] == "second"
    assert provider.quality == "indicative"
    await provider.close()


async def test_robinhood_allowlist_prevents_any_trade_tool(tmp_path):
    provider = RobinhoodData(tmp_path)
    with pytest.raises(ValueError, match="disabled"):
        await provider.call("place_option_order", {})
    assert provider.session is None  # rejected before opening a connection


async def test_oauth_tokens_are_private_and_not_logged(tmp_path):
    from mcp.shared.auth import OAuthToken

    path = tmp_path / "secrets" / "tokens.json"
    storage = FileTokenStorage(path)
    await storage.set_tokens(OAuthToken(access_token="unit-test-token", token_type="Bearer"))
    assert (path.stat().st_mode & 0o777) == 0o600
    assert (await storage.get_tokens()).access_token == "unit-test-token"
    assert json.loads(path.read_text())["tokens"]["token_type"] == "Bearer"


async def test_mcp_contexts_exit_in_their_own_connection_task(tmp_path, monkeypatch):
    import zero_dte.market as market

    @asynccontextmanager
    async def streams(*args, **kwargs):
        owner = asyncio.current_task()
        yield None, None, None
        assert owner is asyncio.current_task()
    class Session:
        def __init__(self, *_):
            self.owner = None
        async def __aenter__(self):
            self.owner = asyncio.current_task()
            return self
        async def __aexit__(self, *_):
            assert self.owner is asyncio.current_task()
        async def initialize(self):
            pass
        async def list_tools(self, cursor=None):
            return SimpleNamespace(tools=[SimpleNamespace(name=n) for n in RobinhoodData.ALLOWED],
                                   nextCursor=None)
    monkeypatch.setattr(market, "streamable_http_client", streams)
    monkeypatch.setattr(market, "ClientSession", Session)
    provider = RobinhoodData(tmp_path)
    await asyncio.create_task(provider.start())
    assert provider.session is not None
    await provider.close()
    assert provider.connection_error is None
