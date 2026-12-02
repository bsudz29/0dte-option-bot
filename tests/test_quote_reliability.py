from datetime import timedelta
from unittest.mock import AsyncMock

import httpx
import pytest

from tests.test_engine import filled_entry
from zero_dte.broker import ReplayBroker
from zero_dte.engine import Engine
from zero_dte.feed_recovery import exit_data_read, probe_backup_feed
from zero_dte.market import AlpacaData, RobinhoodData
from zero_dte.storage import Store


@pytest.mark.parametrize('bid,ask,size,allowed', [(.45, 0, 5, True), (.45,.46,5,True),
    (.45,.44,5,False), (0,0,5,False), (.45,.46,0,False), (.45,float('inf'),5,False)])
def test_bid_only_exit_policy(quote, bid, ask, size, allowed):
    q = quote.model_copy(update={'bid':bid, 'ask':ask, 'bid_size':size, 'ask_size':0})
    assert q.valid_for_exit is allowed
    assert not q.valid


async def test_bid_only_real_quote_can_close(tmp_path, contract, at, quote):
    broker = ReplayBroker()
    engine = Engine(Store(tmp_path), broker)
    await filled_entry(engine, broker, contract, at)
    engine.state.flatten_requested = True
    await engine.manage({contract.symbol:quote.model_copy(update={'ask':0, 'ask_size':0})}, at)
    assert engine.state.order.side == 'sell'


async def test_persisted_provider_id_avoids_discovery(tmp_path, contract, at):
    provider = RobinhoodData(tmp_path)
    contract.provider_id = 'held-id'
    # The persisted Contract is sufficient to initialize a fresh provider instance.
    broker, store = ReplayBroker(), Store(tmp_path)
    engine = Engine(store, broker)
    await filled_entry(engine, broker, contract, at)
    restored = Engine(store, broker)
    provider.seed_contract_id(restored.state.position.contract)
    provider.call = AsyncMock(return_value={'results':[{'quote':{'instrument_id':'held-id',
        'updated_at':at.isoformat(), 'bid_price':'.45','ask_price':'.46','bid_size':5,'ask_size':5}}]})
    with exit_data_read():
        result = await provider.quotes([contract.symbol])
    assert result[contract.symbol].bid == .45
    provider.call.assert_awaited_once_with('get_option_quotes', {'instrument_ids':['held-id']})


async def test_backup_entitlement_error_is_sanitized_and_informational():
    request = httpx.Request('GET', 'https://data.alpaca.markets/v1beta1/options/quotes/latest')
    response = httpx.Response(403, request=request, json={'message':'OPRA agreement is not signed',
                                                         'private':'do not expose'})
    fallback = type('Fallback', (), {'quotes':AsyncMock(side_effect=httpx.HTTPStatusError(
        'private credentials', request=request, response=response))})()
    status, error = await probe_backup_feed(fallback, 'SPY')
    assert status == 'degraded' and error == 'OPRA agreement is not signed'
    assert 'private' not in error


async def test_both_providers_clamp_long_offline_backfill(tmp_path, at):
    seen = []
    def handler(request):
        seen.append(request.url.params['start'])
        return httpx.Response(200, json={'bars':{'SPY':[]}})
    alpaca = AlpacaData('key','secret',transport=httpx.MockTransport(handler))
    await alpaca.bars(at - timedelta(days=30), at)
    assert seen == [(at - timedelta(days=10)).isoformat()]
    await alpaca.close()
    robinhood = RobinhoodData(tmp_path)
    robinhood.call = AsyncMock(return_value={'results':[]})
    await robinhood.bars(at - timedelta(days=30), at)
    assert robinhood.call.await_args_list[0].args[1]['start_time'] == seen[0]
    assert robinhood.call.await_count == 5


async def test_discovery_failure_retries_after_five_seconds_even_with_empty_bars(tmp_path, at, contract, monkeypatch):
    import asyncio

    import zero_dte.engine as module
    from zero_dte.models import Bar
    stop, store, broker = asyncio.Event(), Store(tmp_path), ReplayBroker()
    engine = Engine(store, broker)
    engine.state.last_bar = Bar(timestamp=at - timedelta(minutes=1), open=715, high=716,
                                low=714, close=715, volume=100)
    engine.state.backup_feed_status = 'degraded'
    engine.state.backup_feed_error = 'OPRA agreement is not signed'
    engine.state.backup_feed_checked_at = at
    engine.persist()
    moment = at
    scans = []
    class Data:
        name, quality = 'test', 'real'
        async def bars(self, *_):
            return []
        async def quotes(self, *_):
            return {}
        async def contracts(self, *args, **kwargs):
            scans.append(moment)
            if len(scans) == 1:
                raise RuntimeError('discovery failed')
            stop.set()
            return [contract]
    original_sleep = asyncio.sleep
    async def advance(delay):
        nonlocal moment
        moment += timedelta(seconds=delay)
        await original_sleep(.001)
    monkeypatch.setattr(module, 'now_utc', lambda:moment)
    monkeypatch.setattr(module.asyncio, 'sleep', advance)
    await asyncio.wait_for(module.run_engine(store, broker, Data(), stop), 2)
    assert len(scans) == 2
    assert 5 <= (scans[1] - scans[0]).total_seconds() <= 7
    saved = store.load_state()
    assert saved.backup_feed_status == 'disabled'
    assert saved.backup_feed_error is None and saved.backup_feed_checked_at is None


async def test_invalid_multiplier_metadata_is_skipped_without_guessing(at):
    base={'symbol':'SPY261119C00715000','underlying_symbol':'SPY','expiration_date':at.date().isoformat(),
          'strike_price':'715','type':'call','tradable':True}
    rows=[{**base,'size':size} for size in (None,True,'100.5','NaN','0','100','200')]
    provider=AlpacaData('key','secret',transport=httpx.MockTransport(
        lambda _:httpx.Response(200,json={'option_contracts':rows})))
    try:
        result=await provider.contracts(715,at)
        assert [c.multiplier for c in result] == [100,200]
    finally:
        await provider.close()


async def test_canceled_connection_start_does_not_wait_for_owner_cleanup(tmp_path,monkeypatch):
    import asyncio
    provider=RobinhoodData(tmp_path)
    release=asyncio.Event()
    async def connection(generation):
        await generation.finished.wait()
        await release.wait()
    monkeypatch.setattr(provider,'_connection',connection)
    try:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(provider.start(),.02)
        assert provider.connection_task is not None and not provider.connection_task.done()
    finally:
        release.set()
        await provider.close()
