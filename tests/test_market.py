import asyncio
import json
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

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
        def __init__(self, *_, **kwargs):
            assert kwargs["read_timeout_seconds"].total_seconds() > 0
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


async def test_latest_trade_uses_explicit_alpaca_feed(at):
    async def handler(request):
        assert request.url.path.endswith('/stocks/SPY/trades/latest')
        assert request.url.params['feed'] == 'iex'
        return httpx.Response(200, json={'trade': {'p': 715.2, 't': at.isoformat()}})
    provider = AlpacaData('key', 'secret', transport=httpx.MockTransport(handler))
    quote = await provider.spot_quote()
    assert quote.price == 715.2 and quote.timestamp == at and quote.quality == 'limited'
    await provider.close()


async def test_robinhood_latest_trade_selects_newest_regular_or_extended_timestamp(tmp_path, at):
    provider = RobinhoodData(tmp_path)
    async def call(name, arguments):
        assert name == 'get_equity_quotes' and arguments == {'symbols': ['SPY']}
        return {'results': [{'quote': {'symbol': 'SPY', 'has_traded': True,
            'last_trade_price': '715', 'venue_last_trade_time': (at-timedelta(hours=1)).isoformat(),
            'last_non_reg_trade_price': '716', 'venue_last_non_reg_trade_time': at.isoformat()}}]}
    provider.call = call
    quote = await provider.spot_quote()
    assert quote.price == 716 and quote.timestamp == at


async def test_rpc_timeout_discards_session_and_next_read_reconnects(tmp_path, monkeypatch):
    import zero_dte.market as market
    sessions = []
    @asynccontextmanager
    async def streams(*args, **kwargs):
        yield None, None, None
    class Session:
        def __init__(self, *args, **kwargs):
            sessions.append(self)
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass
        async def initialize(self):
            pass
        async def list_tools(self, cursor=None):
            return SimpleNamespace(tools=[SimpleNamespace(name=n) for n in RobinhoodData.ALLOWED], nextCursor=None)
        async def call_tool(self, name, arguments, **kwargs):
            assert kwargs['read_timeout_seconds'].total_seconds() == .02
            if self is sessions[0]:
                await asyncio.Event().wait()
            return SimpleNamespace(isError=False, structuredContent={'data': {'results': []}})
    monkeypatch.setattr(market, 'streamable_http_client', streams)
    monkeypatch.setattr(market, 'ClientSession', Session)
    provider = RobinhoodData(tmp_path)
    provider.RPC_TIMEOUT = .02
    with pytest.raises(RuntimeError, match='TimeoutError.*reconnecting'):
        await provider.call('get_equity_quotes', {})
    assert provider.session is None
    assert await provider.call('get_equity_quotes', {}) == {'results': []}
    assert len(sessions) == 2
    await provider._invalidate(sessions[0])
    assert provider.session is sessions[1]
    await provider.close()


async def test_initial_connection_failure_can_be_retried(tmp_path, monkeypatch):
    provider = RobinhoodData(tmp_path)
    count = 0
    async def connection(generation):
        nonlocal count
        count += 1
        if count == 1:
            generation.error = 'simulated startup failure'
            generation.ready.set()
            return
        generation.session = object()
        generation.ready.set()
        await generation.finished.wait()
    monkeypatch.setattr(provider, '_connection', connection)
    with pytest.raises(RuntimeError, match='startup failure'):
        await provider.start()
    await provider.start()
    assert count == 2 and provider.session is not None
    await provider.close()


async def test_contract_discovery_filters_locally_and_keeps_pagination(tmp_path, at):
    provider = RobinhoodData(tmp_path)
    day = at.astimezone(ZoneInfo('America/New_York')).date().isoformat()
    base = {'id': 'call-id', 'chain_id': 'chain-id', 'chain_symbol': 'SPY',
            'expiration_date': day, 'state': 'active', 'tradability': 'tradable',
            'underlying_type': 'equity', 'strike_price': '715.0000', 'type': 'call',
            'trade_value_multiplier': '100',
            'min_ticks': {'above_tick': '.01', 'below_tick': '.01', 'cutoff_price': '0'}}
    calls = []
    async def call(name, arguments):
        calls.append((name, dict(arguments)))
        if name == 'get_option_chains':
            return {'chains': [{'id': 'chain-id', 'expiration_dates': [day]}]}
        # Reproduces the provider behavior that silently emptied the bot's universe.
        if 'tradability' in arguments:
            return {'instruments': []}
        assert arguments['state'] == 'active'
        if arguments.get('cursor'):
            assert arguments['cursor'] == 'opaque-next-page'
            return {'instruments': [{**base, 'id': 'put-id', 'type': 'put'}]}
        invalid = [None]
        for field, value in [('tradability', 'untradable'), ('state', 'inactive'),
                             ('chain_symbol', 'QQQ'), ('expiration_date', '2000-01-01'),
                             ('chain_id', 'other'), ('underlying_type', 'index'), ('type', 'unknown')]:
            invalid.append({**base, field: value})
        return {'instruments': [base, *invalid], 'next': 'opaque-next-page'}
    provider.call = call
    contracts = await provider.contracts(715, at)
    assert len(contracts) == 2
    assert {c.kind for c in contracts} == {'call', 'put'}
    assert all(c.tradable and c.multiplier == 100 for c in contracts)
    assert all('tradability' not in args for name, args in calls if name == 'get_option_instruments')
    assert len(provider.ids) == 2


@pytest.mark.parametrize('distance', [2, 5, 10])
async def test_alpaca_discovery_uses_requested_strike_range(at, distance):
    async def handler(request):
        assert request.url.path.endswith('/options/contracts')
        assert float(request.url.params['strike_price_gte']) == pytest.approx(100*(1-distance/100))
        assert float(request.url.params['strike_price_lte']) == pytest.approx(100*(1+distance/100))
        assert request.url.params['expiration_date'] == at.date().isoformat()
        return httpx.Response(200, json={'option_contracts': []})
    provider = AlpacaData('key', 'secret', transport=httpx.MockTransport(handler))
    assert await provider.contracts(100, at, max_distance_pct=distance) == []
    await provider.close()


@pytest.mark.parametrize('distance,expected', [
    (2, {100}), (5, {95, 97, 100, 103, 105}),
    (10, {90, 94.99, 95, 97, 100, 103, 105, 105.01, 110}),
])
async def test_robinhood_range_expands_discovery_and_preserves_boundaries(tmp_path, at, distance, expected):
    provider = RobinhoodData(tmp_path)
    day = at.date().isoformat()
    strikes = [90, 94.99, 95, 97, 100, 103, 105, 105.01, 110, 111]
    async def call(name, arguments):
        if name == 'get_option_chains':
            return {'chains': [{'id': 'spy-chain', 'expiration_dates': [day]}]}
        return {'instruments': [{'id': str(strike), 'chain_id': 'spy-chain',
            'chain_symbol': 'SPY', 'expiration_date': day, 'state': 'active',
            'tradability': 'tradable', 'underlying_type': 'equity', 'type': 'call',
            'strike_price': str(strike), 'trade_value_multiplier': '100',
            'min_ticks': {'above_tick': '.01', 'below_tick': '.01', 'cutoff_price': '0'}}
            for strike in strikes]}
    provider.call = call
    found = await provider.contracts(100, at, max_distance_pct=distance)
    assert {c.strike for c in found} == expected
