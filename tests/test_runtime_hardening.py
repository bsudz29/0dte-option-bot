import asyncio
import uuid
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from zero_dte.backtest import BacktestInterrupted, run_backtest
from zero_dte.broker import ReplayBroker
from zero_dte.engine import EntryCandidate, EntrySetup
from zero_dte.indicator import BiasIndicator
from zero_dte.market import AlpacaData, RobinhoodData
from zero_dte.models import EntrySignal, Settings
from zero_dte.storage import Store

from .conftest import candle
from .test_backtest import complete_records, write_dataset
from .test_entry_retries import prepare


def candidate_engine(tmp_path, at, contract, quote):
    engine = prepare(Store(tmp_path), ReplayBroker(), at, "SPY")
    bar = candle(at-timedelta(minutes=1))
    engine.state.last_bar = bar
    engine.state.entry_signal = EntrySignal(id="signal", direction="long", config_version=1)
    return engine, EntryCandidate(EntrySetup(bar, "signal", 4, "long", 1), contract, quote)


@pytest.mark.parametrize("attempts,retry", [(0, False), (1, True)])
@pytest.mark.parametrize("control", ["pause", "shutdown"])
async def test_fresh_unsent_intent_refunds_exact_attempt_snapshot(tmp_path, at, contract, quote, attempts, retry, control):
    engine, candidate = candidate_engine(tmp_path, at, contract, quote)
    engine.state.entry_signal.attempts = attempts
    engine.state.entry_signal.retry_pending = retry
    engine.stop = asyncio.Event()
    record = engine.store.record
    def intercept(kind, payload):
        record(kind, payload)
        if kind == "order":
            if control == "pause":
                engine.store.command(str(uuid.uuid4()), "pause", {})
            else:
                engine.stop.set()
    engine.store.record = intercept
    await engine.submit_candidate(candidate, at, live=False)
    saved = engine.store.load_state()
    assert not engine.broker.orders and saved.order is None
    assert saved.entry_signal.attempts == attempts and saved.entry_signal.retry_pending is retry
    assert "entry deferred" in saved.skip_reason
    decisions = engine.store.diagnostic_history(operational=False)
    assert any(r['payload'].get('stage') == 'entry_gate' and r['payload'].get('outcome') == 'blocked' for r in decisions)


@pytest.mark.parametrize("status", [500, 422])
async def test_lookup_failure_retains_paused_unknown_and_attempt(tmp_path, at, contract, status):
    engine = prepare(Store(tmp_path), ReplayBroker(), at, "SPY")
    engine.state.entry_signal = EntrySignal(id="signal", direction="long", config_version=1)
    request = httpx.Request("POST", "https://broker.invalid/orders")
    response = httpx.Response(status, request=request, json={"message": "refused"})
    engine.broker.submit = AsyncMock(side_effect=httpx.HTTPStatusError("failed", request=request, response=response))
    async def lookup(_):
        saved = engine.store.load_state()
        if status == 500:
            assert saved.paused and saved.order.status == 'unknown'
        raise httpx.ReadTimeout("lookup failed")
    engine.broker.lookup = lookup
    with pytest.raises(httpx.ReadTimeout):
        await engine.place(contract, "buy", .5, at, "test", signal_id="signal")
    saved = engine.store.load_state()
    assert saved.paused and saved.order.status == 'unknown'
    assert saved.order.broker_error and saved.entry_signal.attempts == 1


@pytest.mark.parametrize("invalidate", ["bar", "settings"])
async def test_stale_preparation_does_not_overwrite_new_market_state(tmp_path, at, contract, quote, monkeypatch, invalidate):
    engine, candidate = candidate_engine(tmp_path, at, contract, quote)
    entered, release = asyncio.Event(), asyncio.Event()
    async def quotes(_):
        entered.set()
        await release.wait()
        return {contract.symbol: quote}
    engine.evaluate_setup = Mock(side_effect=AssertionError("Stale setup must not be evaluated"))
    monkeypatch.setattr('zero_dte.engine.now_utc', lambda: at)
    task = asyncio.create_task(engine.prepare_candidate(candidate.setup, at, [contract], {}, quote_loader=quotes))
    await entered.wait()
    if invalidate == 'bar':
        engine.state.last_bar = candle(at)
    else:
        engine.state.config_version += 1
    engine.state.skip_reason = 'new state'
    release.set()
    assert await task is None
    assert engine.state.skip_reason == 'new state'
    engine.evaluate_setup.assert_not_called()


async def test_background_account_failure_has_entry_diagnostic(tmp_path, at, contract, quote):
    engine, candidate = candidate_engine(tmp_path, at, contract, quote)
    engine.select_candidate = AsyncMock(return_value=candidate)
    engine.broker.account = AsyncMock(side_effect=TimeoutError())
    with pytest.raises(TimeoutError):
        await engine.prepare_live_entry([candidate.setup], at, {"SPY": [contract]}, AsyncMock())
    assert engine.state.skip_reason == 'Broker account request failed'
    assert any(r['payload'].get('stage') == 'broker_gate' for r in engine.store.diagnostic_history(operational=False))


@pytest.mark.parametrize('attempts,retry,expected', [(0, False, True), (1, True, True), (1, False, False)])
def test_busy_deferral_never_grants_an_unearned_retry(tmp_path, at, contract, quote, attempts, retry, expected):
    engine, candidate = candidate_engine(tmp_path, at, contract, quote)
    engine.state.entry_signal.attempts, engine.state.entry_signal.retry_pending = attempts, retry
    engine.defer_busy_setup(candidate.setup, at)
    assert engine.state.entry_signal.retry_pending is expected
    assert engine.state.entry_signal.attempts == attempts


async def test_canceled_start_waiter_does_not_cancel_shared_handshake(tmp_path, monkeypatch):
    provider = RobinhoodData(tmp_path)
    release = asyncio.Event()
    owners = []
    async def owner(generation):
        owners.append(generation)
        await release.wait()
        generation.session = object()
        generation.ready.set()
        await generation.finished.wait()
    monkeypatch.setattr(provider, '_connection', owner)
    first = asyncio.create_task(provider.start())
    await asyncio.sleep(0)
    first.cancel()
    await asyncio.gather(first, return_exceptions=True)
    second = asyncio.create_task(provider.start())
    release.set()
    await asyncio.wait_for(second, 1)
    assert len(owners) == 1 and not owners[0].finished.is_set()
    await provider.close()
    assert provider.connection_task is None


async def test_retiring_owner_cleanup_cannot_clear_new_connection(tmp_path, monkeypatch):
    import zero_dte.market as module
    release = asyncio.Event()
    sessions = []
    @asynccontextmanager
    async def streams(*_, **__):
        yield None, None, None
    class Session:
        def __init__(self, *_, **__):
            self.first = not sessions
            sessions.append(self)
        async def __aenter__(self):
            return self
        async def __aexit__(self, *_):
            if self.first:
                await release.wait()
        async def initialize(self):
            if self.first:
                raise TimeoutError()
        async def list_tools(self, **_):
            return SimpleNamespace(tools=[SimpleNamespace(name=n) for n in RobinhoodData.ALLOWED], nextCursor=None)
    monkeypatch.setattr(module, 'streamable_http_client', streams)
    monkeypatch.setattr(module, 'ClientSession', Session)
    provider = RobinhoodData(tmp_path)
    with pytest.raises(RuntimeError):
        await provider.start()
    await provider.start()
    old = list(provider._retiring)
    release.set()
    await asyncio.gather(*old)
    assert provider.session is sessions[1]
    await provider.close()


@pytest.mark.parametrize('backend', ['robinhood', 'alpaca'])
async def test_malformed_quote_cannot_discard_valid_bid_only_peer(tmp_path, at, contract, backend):
    if backend == 'alpaca':
        provider = AlpacaData('key', 'secret', option_feed='opra', transport=httpx.MockTransport(lambda _: httpx.Response(200, json={
            'quotes': {'bad': {'t': None}, contract.symbol: {'t': at.isoformat(), 'bp': .49, 'ap': 0, 'bs': 2, 'as': 0}}})))
    else:
        provider = RobinhoodData(tmp_path)
        provider.ids = {contract.symbol: 'id'}
        provider.call = AsyncMock(return_value={'results': [None, {'quote': {'instrument_id': 'id', 'updated_at': None}},
            {'quote': {'instrument_id': 'id', 'updated_at': at.isoformat(), 'bid_price': .49, 'ask_price': 0, 'bid_size': 2, 'ask_size': 0}}]})
    result = await provider.quotes([contract.symbol])
    assert result[contract.symbol].valid_for_exit and not result[contract.symbol].valid
    await provider.close()


async def test_missing_mapping_scans_distinct_strike_ranges(tmp_path, at):
    provider = RobinhoodData(tmp_path)
    symbols = [f'SPY{at:%y%m%d}C{strike*1000:08d}' for strike in [100, 101, 200]]
    async def contracts(strike, *_args, **_kwargs):
        for symbol, value in zip(symbols, [100, 101, 200], strict=True):
            if abs(value-strike) <= strike*.05:
                provider.ids[symbol] = symbol
        return []
    provider.contracts = AsyncMock(side_effect=contracts)
    provider.call = AsyncMock(return_value={'results': []})
    await provider.quotes(symbols)
    assert provider.contracts.await_count == 2
    await provider.close()


async def test_large_replay_yields_and_stops_without_partial_report(tmp_path, at, contract, quote):
    stop = asyncio.Event()
    async def interrupt():
        await asyncio.sleep(0)
        stop.set()
    records = complete_records(at, contract, quote)
    task = asyncio.create_task(interrupt())
    with pytest.raises(BacktestInterrupted):
        await run_backtest(write_dataset(tmp_path, records), Settings(), stop=stop)
    await task


def test_restored_indicator_lists_are_owned_and_vwap_is_session_only(at):
    indicator = BiasIndicator(Settings(extended_hours=False, require_alignment=False))
    for index in range(60):
        indicator.update(candle(at+timedelta(minutes=index), close=700))
    for index in range(6):
        indicator.update(candle(at+timedelta(days=1, minutes=index), close=715))
    assert indicator.current_bias().vwap_slope == pytest.approx(0)
    raw = indicator.dump()
    for key in ['tr_seed', 'highs', 'lows']:
        raw[key] = tuple(raw[key])
    restored = BiasIndicator.restore(indicator.settings, raw)
    restored.update(candle(at+timedelta(days=1, minutes=6), close=715))
    assert restored.current_bias().vwap_slope == pytest.approx(0)
    assert all(isinstance(getattr(restored, key), list) for key in ['tr_seed', 'highs', 'lows'])


async def test_canceled_replay_broker_order_cannot_fill_from_cached_new_status(tmp_path, at, contract, quote, monkeypatch):
    original = ReplayBroker.submit
    async def submit_then_cancel(self, order):
        result = await original(self, order)
        if order.side == 'buy':
            await self.cancel(result)
        return result  # Engine has not polled the terminal broker observation yet.
    monkeypatch.setattr(ReplayBroker, 'submit', submit_then_cancel)
    result = await run_backtest(write_dataset(tmp_path, complete_records(at, contract, quote)), Settings(max_entries_per_day=1))
    assert result['trade_count'] == 0 and not result['coverage']['open_exposure']


@pytest.mark.parametrize('late', [False, True])
async def test_fresh_quote_at_boundary_does_not_hide_an_elapsed_stale_interval(tmp_path, at, contract, quote, late):
    from datetime import datetime
    records = [r for r in complete_records(at, contract, quote) if r['kind'] != 'quote']
    for row in list(records):
        if row['kind'] == 'bar':
            available = datetime.fromisoformat(row['at'])
            for offset in [-.1, .5, 2, 12.1 if late else 12, 22, 32, 42, 52]:
                moment = available + timedelta(seconds=offset)
                q = quote.model_copy(update={'timestamp': moment})
                records.append({'kind': 'quote', 'at': moment.isoformat(), 'quote': q.model_dump(mode='json')})
    records.sort(key=lambda row: row['at'])
    result = await run_backtest(write_dataset(tmp_path, records), Settings(max_entries_per_day=1))
    assert result['trade_count'] == 1
    assert bool(result['coverage']['gaps']) is late
    assert result['valid_options_pnl'] is not late


async def test_worker_records_interruption_and_exits(tmp_path, monkeypatch):
    import zero_dte.cli as module
    store, stop, started = Store(tmp_path), asyncio.Event(), asyncio.Event()
    store.enqueue_job('fixture.jsonl', Settings().model_dump())
    async def backtest(*_, **kwargs):
        assert kwargs['stop'] is stop
        started.set()
        await stop.wait()
        raise BacktestInterrupted()
    monkeypatch.setattr(module, 'directory', lambda: tmp_path)
    monkeypatch.setattr(module, 'stop_event', lambda: stop)
    monkeypatch.setattr(module, 'can_backtest', lambda *_: (True, 'fixture'))
    monkeypatch.setattr(module, 'dataset_path', lambda *_: tmp_path/'fixture.jsonl')
    monkeypatch.setattr(module, 'run_backtest', backtest)
    task = asyncio.create_task(module.worker())
    await asyncio.wait_for(started.wait(), 1)
    stop.set()
    await asyncio.wait_for(task, 1)
    job = store.recent('jobs')[0]
    assert job['status'] == 'failed' and 'interrupted' in job['result']['error']


@pytest.mark.parametrize('header', ['NaN', 'Infinity', '-Infinity', '-1', '6'])
async def test_invalid_retry_after_never_sleeps_or_retries(header):
    from zero_dte.alerts import WebhookAlerts
    calls = []
    def receive(request):
        calls.append(request)
        return httpx.Response(429, headers={'Retry-After': header})
    async with WebhookAlerts('https://example.org/test', transport=httpx.MockTransport(receive)) as alerts:
        alerts.enqueue('fixture')
    assert len(calls) == 1 and alerts.failed == 1


async def test_historical_chunks_with_nonminute_start_do_not_drop_boundary_bar(tmp_path, at, monkeypatch):
    import gzip
    import json

    from zero_dte import cli
    start = at-timedelta(days=4)+timedelta(seconds=15)
    calls = []
    class Data:
        stock_feed = 'fixture'
        async def bars(self, low, high, **_):
            calls.append((low, high))
            first = low.replace(second=0, microsecond=0)
            result = []
            while first < high:
                result.append(candle(first))
                first += timedelta(minutes=1)
            return result
        async def close(self):
            pass
    monkeypatch.setattr(cli, 'AlpacaData', lambda *_args, **_kwargs: Data())
    monkeypatch.setattr(cli, 'directory', lambda: tmp_path)
    monkeypatch.setattr(cli, 'now_utc', lambda: at)
    await cli.fetch_bars(SimpleNamespace(start=start.isoformat(), end=at.isoformat(), symbol='SPY', output='bars.jsonl.gz'))
    with gzip.open(tmp_path/'datasets/bars.jsonl.gz', 'rt') as stream:
        rows = [json.loads(line) for line in stream][1:]
    assert len(rows) == 4*24*60-1
    assert len({r['bar']['timestamp'] for r in rows}) == len(rows)
    assert len(calls) == 2 and calls[0][1].second == 0


async def test_reconciliation_preserves_unpriceable_exit_until_fresh_book(tmp_path, at, contract, quote):
    from zero_dte.models import Position
    engine = prepare(Store(tmp_path), ReplayBroker(), at, 'SPY')
    engine.state.position = Position(contract=contract, entry_price=.5, entry_time=at,
        entry_fee=.03, settings=engine.state.settings.model_copy(deep=True), config_version=1,
        closing_reason='Initial stop')
    engine.broker.held[contract.symbol] = 1
    engine.state.error = 'Initial stop: awaiting fresh executable bid; position remains open'
    await engine.reconcile()
    assert engine.state.error.endswith('position remains open')
    await engine.manage({contract.symbol: quote}, at, poll=False)
    assert engine.state.error is None and engine.state.order.side == 'sell'


async def test_explicit_unknown_recovery_requests_next_tick_reconciliation(tmp_path, at, contract):
    engine = prepare(Store(tmp_path), ReplayBroker(), at, 'SPY')
    await engine.place(contract, 'buy', .5, at, 'fixture')
    client_id = engine.state.order.client_id
    engine.mark_order_unknown()
    engine.broker.orders.clear()
    await engine.recover_unknown(client_id)
    assert engine.state.order is None and engine.retry_needs_reconcile
    assert engine.store.load_state().paused
