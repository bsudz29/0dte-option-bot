import asyncio
import uuid
from datetime import timedelta

import pytest

from zero_dte.broker import ReplayBroker
from zero_dte.cli import exclusive_role
from zero_dte.engine import Engine, run_engine
from zero_dte.models import Position, Settings, now_utc
from zero_dte.storage import Store


async def test_ack_failure_cannot_apply_configuration_twice(tmp_path, at, monkeypatch):
    store, broker = Store(tmp_path), ReplayBroker()
    engine = Engine(store, broker)
    identifier = str(uuid.uuid4())
    store.command(identifier, "settings", {"expected_version": 1,
                                           "settings": Settings(trailing_distance_pct=8).model_dump()})
    acknowledge = store.acknowledge
    def interrupted(*args, **kwargs):
        raise RuntimeError("simulate process death after state commit, before ack")
    monkeypatch.setattr(store, "acknowledge", interrupted)
    with pytest.raises(RuntimeError):
        await engine.commands(at)
    restored = Engine(store, broker)
    monkeypatch.setattr(store, "acknowledge", acknowledge)
    await restored.commands(at)
    assert restored.state.config_version == 2
    assert restored.state.settings_revision == 2
    assert store.recent("commands")[0]["status"] == "applied"


async def test_two_pending_settings_edits_use_revision_not_active_version(tmp_path, at, contract):
    store, broker = Store(tmp_path), ReplayBroker()
    engine = Engine(store, broker)
    engine.state.position = Position(contract=contract, entry_price=.5, entry_time=at,
                                     entry_fee=.03, settings=Settings(), config_version=1)
    for distance in (7, 6):
        store.command(str(uuid.uuid4()), "settings", {"expected_version": 1,
                       "settings": Settings(trailing_distance_pct=distance).model_dump()})
    await engine.commands(at)
    assert engine.state.pending_settings.trailing_distance_pct == 7
    assert engine.state.config_version == 1
    assert engine.state.settings_revision == 2
    assert {c["status"] for c in store.recent("commands")} == {"applied", "rejected"}


def test_single_writer_lock_refuses_second_engine(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    with exclusive_role("engine"):
        with pytest.raises(RuntimeError, match="Another engine"):
            with exclusive_role("engine"):
                pass
    with exclusive_role("engine"):
        pass


async def test_slow_bar_fetch_does_not_block_closing_or_shutdown(tmp_path, at, contract, quote):
    store, broker = Store(tmp_path), ReplayBroker()
    state, _ = store.load()
    state.position = Position(contract=contract, entry_price=.5,
                              entry_time=now_utc() - timedelta(minutes=20), entry_fee=.03,
                              settings=Settings(), config_version=1)
    broker.held[contract.symbol] = 1
    store.save(state, {})
    started, stop = asyncio.Event(), asyncio.Event()
    class SlowData:
        name, quality = "test feed", "real"
        async def bars(self, *_):
            started.set()
            await asyncio.Event().wait()
        async def quotes(self, symbols):
            return {contract.symbol: quote.model_copy(update={"timestamp": now_utc()})}
        async def contracts(self, *_):
            return [contract]
    class ClosingBroker(ReplayBroker):
        pass
    original_submit = broker.submit
    async def submit(order):
        await original_submit(order)
        broker.fill(order.client_id, order.limit_price, now_utc())
        return await broker.lookup(order.client_id)
    broker.submit = submit
    task = asyncio.create_task(run_engine(store, broker, SlowData(), stop))
    await asyncio.wait_for(started.wait(), 2)
    stop.set()
    engine = await asyncio.wait_for(task, 3)
    assert engine.state.position is None
    assert any(o.side == "sell" for o in broker.orders.values())


async def test_hung_bar_request_is_cancelled_and_feed_recovers(tmp_path):
    store, broker, stop = Store(tmp_path), ReplayBroker(), asyncio.Event()
    class RecoveringData:
        name, quality = 'recovery fixture', 'real'
        reads, resets = 0, 0
        async def bars(self, *_):
            self.reads += 1
            if self.reads == 1:
                await asyncio.Event().wait()
            stop.set()
            return []
        async def reset(self):
            self.resets += 1
        async def quotes(self, *_):
            return {}
    provider = RecoveringData()
    # Advance the loop quickly; the watchdog immediately schedules a fresh read.
    import zero_dte.engine as module
    original_sleep = module.asyncio.sleep
    async def fast_sleep(_):
        await original_sleep(.01)
    from unittest.mock import patch
    with patch.object(module.asyncio, 'sleep', fast_sleep):
        engine = await asyncio.wait_for(run_engine(store, broker, provider, stop,
            bar_request_timeout_seconds=.02), 3)
    assert provider.resets == 1 and provider.reads == 2
    assert engine.state.market_data_received_at is not None
    assert not broker.orders


async def test_range_change_refreshes_discovery_and_discards_inflight_old_scan(tmp_path, at, contract, monkeypatch):
    import zero_dte.engine as module
    from zero_dte.models import Bar
    moment = at
    store, broker, stop = Store(tmp_path), ReplayBroker(), asyncio.Event()
    state, _ = store.load()
    state.settings.max_strike_distance_pct = 2
    store.save(state, {})
    scans = []
    release = asyncio.Event()
    queued = False
    class RangeData:
        name, quality = 'range fixture', 'real'
        async def bars(self, *_):
            nonlocal queued
            if scans == [2] and not queued:
                store.command(str(uuid.uuid4()), 'settings', {'expected_version': 1,
                    'settings': Settings(max_strike_distance_pct=5).model_dump()})
                queued = True
                release.set()
            return [Bar(timestamp=moment.replace(second=0, microsecond=0)-timedelta(minutes=1), open=715, high=716,
                        low=714, close=715, volume=1000)]
        async def contracts(self, spot, when, *, max_distance_pct):
            scans.append(max_distance_pct)
            if max_distance_pct == 2:
                await release.wait()
                return [contract.model_copy(update={'strike': 716})]
            # Let the loop consume this scan before exiting.
            return [contract.model_copy(update={'strike': 740})]
        async def quotes(self, *_):
            return {}
    original_sleep = asyncio.sleep
    async def advance(_):
        nonlocal moment
        moment += timedelta(seconds=11)
        with store.connection() as db:
            count = db.execute("SELECT count(*) FROM commands WHERE status='applied'").fetchone()[0]
        # A successful 5% scan is recorded before shutdown.
        import gzip
        path = tmp_path/'recordings'/f'{at.date().isoformat()}.jsonl.gz'
        if count and len(scans) >= 2 and path.exists():
            with gzip.open(path, 'rt') as stream:
                if any('"max_distance_pct":5.0' in line for line in stream):
                    stop.set()
        await original_sleep(.001)
    # Store.record uses its own clock; point it to the same deterministic session.
    import zero_dte.storage as storage
    monkeypatch.setattr(module, 'now_utc', lambda: moment)
    monkeypatch.setattr(storage, 'now_utc', lambda: moment)
    monkeypatch.setattr(module.asyncio, 'sleep', advance)
    engine = await asyncio.wait_for(run_engine(store, broker, RangeData(), stop), 3)
    assert scans[:2] == [2, 5]
    import gzip
    records = []
    with gzip.open(tmp_path/'recordings'/f'{at.date().isoformat()}.jsonl.gz', 'rt') as stream:
        import json
        records = [json.loads(line) for line in stream]
    scans_saved = [r['payload'] for r in records if r['kind']=='contracts']
    assert scans_saved and all(r['max_distance_pct'] == 5 for r in scans_saved)
    assert all(c['strike']==740 for r in scans_saved for c in r['contracts'])
    assert engine.state.settings.max_strike_distance_pct == 5
    assert not broker.orders


async def test_pruning_uses_monotonic_time_across_wall_clock_changes(tmp_path, at, monkeypatch):
    import zero_dte.engine as module

    store, broker, stop = Store(tmp_path), ReplayBroker(), asyncio.Event()
    ticks = iter([899, 900, 900, 1799, 1800])
    clock = {"mono": 0.0, "wall": at}
    pruned = []
    monkeypatch.setattr(module, "monotonic", lambda: clock["mono"])
    monkeypatch.setattr(module, "now_utc", lambda: clock["wall"])
    monkeypatch.setattr(store, "prune", lambda: pruned.append(clock["mono"]))
    class Data:
        name, quality = "prune fixture", "real"
        async def bars(self, *_):
            return []
        async def quotes(self, *_):
            return {}
    original_sleep = asyncio.sleep
    async def advance(_):
        try:
            clock["mono"] = next(ticks)
        except StopIteration:
            stop.set()
        # The wall clock repeatedly moves backward; pruning follows elapsed time.
        clock["wall"] -= timedelta(hours=1)
        await original_sleep(.001)
    monkeypatch.setattr(module.asyncio, "sleep", advance)
    await asyncio.wait_for(run_engine(store, broker, Data(), stop), 3)
    assert pruned == [900, 1800]


async def test_all_markets_restore_their_own_vwap_sample_counts(tmp_path, at):
    from zero_dte.models import Bar

    engine = Engine(Store(tmp_path), ReplayBroker())
    engine.state.settings = Settings(enabled_symbols=["SPY", "QQQ", "IWM"])
    for symbol, count in [("SPY", 12), ("QQQ", 13), ("IWM", 14)]:
        for i in range(count):
            bar = Bar(symbol=symbol, timestamp=at+timedelta(minutes=i),
                      open=100, high=101, low=99, close=100, volume=100)
            await engine.on_bar(bar, bar.available_at, [], {}, entries=False)
    engine.persist()
    restored = Engine(engine.store, engine.broker)
    for symbol, count in [("SPY", 12), ("QQQ", 13), ("IWM", 14)]:
        assert restored.indicator_for(symbol).session_vwap_samples == count
        assert restored.market(symbol).bias.session_vwap_samples == count
