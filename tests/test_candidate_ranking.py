import asyncio
from datetime import timedelta
from unittest.mock import Mock

import pytest

from zero_dte.broker import ReplayBroker
from zero_dte.engine import Engine, EntrySetup, MinuteCoordinator
from zero_dte.models import Bias, Contract, Quote, Settings
from zero_dte.storage import Store

from .conftest import candle


async def setups_for(engine, at, scores):
    s = engine.state
    s.settings = Settings(enabled_symbols=list(scores), require_alignment=False,
                          entry_preset='probable_breakout', cooldown_minutes=0)
    s.paused, s.connected, s.reconciled, s.feed_quality = False, True, True, 'real'
    result, contracts, quotes = [], {}, {}
    for symbol, conviction in scores.items():
        engine.indicator_for(symbol).update = Mock(return_value=Bias(
            direction='long', conviction=conviction, ready=True))
        engine.market(symbol).last_bar = candle(at-timedelta(minutes=2), symbol=symbol, close=99)
        bar = candle(at-timedelta(minutes=1), symbol=symbol, close=100)
        setup = await engine.on_bar(bar, at, [], {}, defer_entry=True)
        result.append(setup)
        contract = Contract(symbol=f'{symbol}{at:%y%m%d}C00100000', underlying=symbol,
                            expiration=at.date(), strike=100, kind='call')
        contracts[symbol] = [contract]
        quotes[contract.symbol] = Quote(symbol=contract.symbol, timestamp=at,
                                        bid=.49, ask=.50, bid_size=10, ask_size=10)
    return result, contracts, quotes


@pytest.mark.parametrize('order', [('SPY','QQQ','IWM'), ('IWM','SPY','QQQ')])
async def test_conviction_and_spread_rank_independently_of_watchlist(tmp_path, at, order):
    engine = Engine(Store(tmp_path), ReplayBroker())
    # QQQ and IWM outrank SPY; IWM has the tighter spread of the two.
    scores = {'SPY': 3, 'QQQ': 4, 'IWM': 4}
    setups, contracts, quotes = await setups_for(engine, at, {s:scores[s] for s in order})
    iwm = contracts['IWM'][0].symbol
    quotes[iwm] = quotes[iwm].model_copy(update={'bid': .495})
    await engine.enter_setups(setups, at, contracts, quotes)
    assert len(engine.broker.orders) == 1
    assert engine.state.order.symbol == iwm
    assert engine.market('SPY').entry_signal.attempts == 0
    assert engine.market('IWM').entry_signal.attempts == 1
    # A second dispatch of the same batch cannot submit alongside the unresolved order.
    await engine.enter_setups(setups, at, contracts, quotes)
    assert len(engine.broker.orders) == 1


@pytest.mark.parametrize('observed_order', [('SPY','QQQ'), ('QQQ','SPY')])
@pytest.mark.parametrize('follower_delay,expected', [(.1, {'SPY','QQQ'}), (.9, {'SPY'})])
def test_window_uses_actual_arrivals_even_when_polling_observes_them_together(
    at, observed_order, follower_delay, expected
):
    coordinator = MinuteCoordinator(.75)
    setups = {}
    for symbol in observed_order:
        bar = candle(at-timedelta(minutes=1), symbol=symbol)
        setups[symbol] = EntrySetup(bar, symbol, 4, 'long', 1)
        coordinator.offer(bar, setups[symbol], 1, 10 if symbol == 'SPY' else 10+follower_delay)
    # Both results were inspected much later; only their recorded arrival times count.
    batches = coordinator.ready(12, ['SPY','QQQ','IWM'], 1)
    assert {s.bar.symbol for s in batches[0]} == expected
    assert not coordinator.offer(setups['SPY'].bar, setups['SPY'], 1, 13)


def test_first_arrival_starts_bounded_wait_without_all_feeds(at):
    coordinator = MinuteCoordinator(.75)
    bar = candle(at-timedelta(minutes=1))
    setup = EntrySetup(bar, 'spy', 4, 'long', 1)
    coordinator.offer(bar, setup, 1, 100)
    assert coordinator.ready(100.74, ['SPY','QQQ'], 1) == []
    assert coordinator.ready(100.75, ['SPY','QQQ'], 1) == [[setup]]
    assert coordinator.ready(101, ['SPY','QQQ'], 1) == []
    coordinator = MinuteCoordinator(.75)
    coordinator.offer(bar, setup, 1, 100)
    assert coordinator.ready(100.1, ['SPY','QQQ'], 2) == []
    assert not coordinator.batches


async def test_quote_gather_expiry_promotes_fresh_peer_before_any_submission(tmp_path, at, monkeypatch):
    import zero_dte.engine as module

    engine = Engine(Store(tmp_path), ReplayBroker())
    setups, contracts, quotes = await setups_for(engine, at, {'SPY':4,'QQQ':3})
    clock = {'at': at}
    monkeypatch.setattr(module, 'now_utc', lambda: clock['at'])
    first = asyncio.Event()
    async def loader(symbols):
        if symbols[0].startswith('SPY'):
            first.set()
            return {symbols[0]: quotes[symbols[0]]}
        await first.wait()
        await asyncio.sleep(0)
        clock['at'] = at+timedelta(seconds=11)
        return {symbols[0]: quotes[symbols[0]].model_copy(update={'timestamp': clock['at']})}
    await engine.enter_setups(setups, at, contracts, {}, quote_loader=loader)
    assert engine.state.order.symbol.startswith('QQQ')
    assert len(engine.broker.orders) == 1
    assert engine.market('SPY').entry_signal.attempts == 0


async def test_order_round_trip_preserves_underlying_entry_spot_and_overlay_history(tmp_path, at):
    engine = Engine(Store(tmp_path), ReplayBroker())
    setups, contracts, quotes = await setups_for(engine, at, {'SPY':4})
    await engine.enter_setups(setups, at, contracts, quotes)
    assert engine.state.order.entry_spot == 100
    saved_id = engine.state.order.client_id
    engine.broker.fill(saved_id, .5, at)
    # Broker responses intentionally omit local-only chart metadata.
    engine.broker.orders[saved_id].entry_spot = None
    restored = Engine(engine.store, engine.broker)
    await restored.reconcile()
    assert restored.state.position.entry_spot == 100
    assert restored.state.indicator_points[-1].timestamp == setups[0].bar.timestamp
    restored.state.pending_settings = restored.state.settings.model_copy(update={'lookback': 50})
    restored.state.position = None
    restored.activate_pending()
    assert not restored.state.indicator_points


async def test_overlay_series_stays_bounded_and_survives_store_restore(tmp_path, at):
    engine = Engine(Store(tmp_path), ReplayBroker())
    start = at.replace(hour=9, minute=0)
    for index in range(370):
        bar = candle(start+timedelta(minutes=index))
        await engine.on_bar(bar, bar.available_at, [], {}, entries=False)
    engine.persist()
    restored = Engine(engine.store, engine.broker)
    assert len(restored.state.indicator_points) == 360
    assert [p.timestamp for p in restored.state.indicator_points] == [b.timestamp for b in restored.state.bars]
    assert restored.state.indicator_points[-1].vwap == restored.state.bias.vwap


async def test_broker_buying_power_covers_the_rounded_contract_tick(tmp_path, at):
    class LimitedBroker(ReplayBroker):
        async def account(self):
            return {'active': True, 'options_level': 2, 'buying_power': 53}
    engine = Engine(Store(tmp_path), LimitedBroker())
    setups, contracts, quotes = await setups_for(engine, at, {'SPY':4})
    contract = contracts['SPY'][0]
    contract.tick = .05
    quotes[contract.symbol] = quotes[contract.symbol].model_copy(update={'bid':.50,'ask':.501})
    await engine.enter_setups(setups, at, contracts, quotes)
    assert not engine.broker.orders
    assert engine.state.entry_signal.attempts == 0
    assert 'buying power' in engine.state.skip_reason
