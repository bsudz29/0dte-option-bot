import asyncio
import json
import subprocess
import uuid
from datetime import timedelta
from pathlib import Path

import pytest

from zero_dte.broker import ReplayBroker
from zero_dte.engine import EntryCandidate, EntrySetup
from zero_dte.models import Bias, EntrySignal, Position, Settings
from zero_dte.rules import exit_reason
from zero_dte.storage import Store

from .conftest import candle
from .test_entry_retries import prepare, signal_bar


@pytest.mark.parametrize("command", ["pause", "flatten", "settings", None])
@pytest.mark.parametrize("stage", ["quotes", "account"])
async def test_live_loop_remains_responsive_during_entry_account_read(
    tmp_path, at, contract, quote, monkeypatch, command, stage
):
    import zero_dte.engine as module

    from .test_alignment import bias_for

    store, broker, stop = Store(tmp_path), ReplayBroker(), asyncio.Event()
    engine = prepare(store, broker, at, "SPY")
    engine.state.settings.require_alignment = False
    engine.persist()
    clock = at
    discovered = False
    started, release = asyncio.Event(), asyncio.Event()
    original_account = broker.account

    async def account():
        if stage == "account":
            started.set()
            await release.wait()
        return await original_account()

    class Data:
        name, quality = "entry delay fixture", "real"

        async def bars(self, *_):
            return [candle(at-timedelta(minutes=1))] if discovered else []

        async def contracts(self, *_args, **_kwargs):
            nonlocal discovered
            discovered = True
            return [contract]

        async def quotes(self, _):
            if stage == "quotes":
                started.set()
                await release.wait()
            return {contract.symbol: quote.model_copy(update={"timestamp": clock})}

    original_sleep = asyncio.sleep

    async def advance(_):
        nonlocal clock
        clock += timedelta(seconds=.25)
        await original_sleep(.003)

    async def until(predicate):
        async with asyncio.timeout(3):
            while not predicate():
                await original_sleep(.005)

    broker.account = account
    monkeypatch.setattr(module, "now_utc", lambda: clock)
    monkeypatch.setattr(module.asyncio, "sleep", advance)
    monkeypatch.setattr(module.BiasIndicator, "update", lambda *_: bias_for())
    task = asyncio.create_task(module.run_engine(store, broker, Data(), stop))
    try:
        await asyncio.wait_for(started.wait(), 3)
        heartbeat = store.load_state().heartbeat
        await until(lambda: store.load_state().heartbeat > heartbeat)
        assert not release.is_set() and not broker.orders
        if command:
            identifier = str(uuid.uuid4())
            payload = {"expected_version": 1,
                       "settings": engine.state.settings.model_copy(update={"max_premium": 59}).model_dump()}
            store.command(identifier, command, payload if command == "settings" else {})
            await until(lambda: store.recent("commands")[0]["status"] == "applied")
            state = store.load_state()
            assert state.config_version == 2 if command == "settings" else state.paused
            assert not release.is_set()
        release.set()
        if command:
            heartbeat = store.load_state().heartbeat
            await until(lambda: store.load_state().heartbeat >= heartbeat+timedelta(seconds=1))
            assert not broker.orders
        else:
            await until(lambda: bool(broker.orders))
            assert next(iter(broker.orders.values())).side == "buy"
    finally:
        stop.set()
        release.set()
        await asyncio.wait_for(task, 3)


@pytest.mark.parametrize("kind", ["pause", "flatten", "settings"])
async def test_operator_command_during_account_read_prevents_buy(tmp_path, at, contract, quote, monkeypatch, kind):
    engine = prepare(Store(tmp_path), ReplayBroker(), at, "SPY")
    bar = candle(at - timedelta(minutes=1))
    engine.state.last_bar = bar
    engine.state.entry_signal = EntrySignal(id="entry", direction="long", config_version=1)
    candidate = EntryCandidate(EntrySetup(bar, "entry", 4, "long", 1), contract, quote)
    entered, release = asyncio.Event(), asyncio.Event()
    async def account():
        entered.set()
        await release.wait()
        return {"active": True, "options_level": 2, "buying_power": 100}
    engine.broker.account = account
    monkeypatch.setattr("zero_dte.engine.now_utc", lambda: at)
    task = asyncio.create_task(engine.submit_candidate(candidate, at, live=True))
    await entered.wait()
    payload = {"expected_version": engine.state.settings_revision,
               "settings": engine.state.settings.model_copy(update={"max_premium": 59}).model_dump()}
    engine.store.command(str(uuid.uuid4()), kind, payload if kind == "settings" else {})
    release.set()
    await task
    assert not engine.broker.orders and engine.state.order is None
    assert not engine.store.queued()


async def test_command_committed_before_durable_entry_claim_preserves_attempt(tmp_path, at, contract):
    engine = prepare(Store(tmp_path), ReplayBroker(), at, "SPY")
    engine.state.entry_signal = EntrySignal(id="entry", direction="long", config_version=1)
    engine.persist()
    engine.store.command(str(uuid.uuid4()), "pause", {})
    assert await engine.place(contract, "buy", .5, at, "test", signal_id="entry") is False
    assert not engine.broker.orders and engine.state.order is None
    assert engine.state.entry_signal.attempts == 0
    assert engine.store.load_state().order is None


async def test_control_arriving_after_intent_commit_but_before_post_cancels_locally(tmp_path, at, contract, monkeypatch):
    engine = prepare(Store(tmp_path), ReplayBroker(), at, "SPY")
    record = engine.store.record
    def record_and_pause(kind, payload):
        record(kind, payload)
        if kind == "order":
            engine.store.command(str(uuid.uuid4()), "flatten", {})
    monkeypatch.setattr(engine.store, "record", record_and_pause)
    await engine.place(contract, "buy", .5, at, "test")
    assert not engine.broker.orders and engine.state.order is None
    assert engine.store.queued()[0]["kind"] == "flatten"


@pytest.mark.parametrize("blocked", ["warmup", "paused", "cooldown", "other_position"])
async def test_unattempted_qualifying_signal_survives_temporary_block(tmp_path, at, contract, quote, blocked):
    engine = prepare(Store(tmp_path), ReplayBroker(), at, "SPY")
    if blocked == "paused":
        engine.state.paused = True
    elif blocked == "cooldown":
        engine.state.settings.cooldown_minutes = 1
        engine.state.last_entry_at = at
    elif blocked == "other_position":
        engine.state.position = Position(contract=contract, entry_price=.5, entry_time=at,
            entry_fee=.03, settings=engine.state.settings.model_copy(deep=True), config_version=1)
    bar = candle(at - timedelta(minutes=1))
    await engine.on_bar(bar, at, [contract], {quote.symbol: quote}, entries=blocked != "warmup")
    assert engine.state.entry_signal.attempts == 0
    signal = engine.state.entry_signal.id
    engine.state.paused, engine.state.position = False, None
    await signal_bar(engine, contract, quote, at, 1)
    assert len(engine.broker.orders) == 1
    assert engine.state.order.signal_id == signal
    assert engine.state.entry_signal.attempts == 1


@pytest.mark.parametrize("buffer", [0, .01, .02])
def test_break_even_needs_executable_profit_before_arming(at, contract, quote, buffer):
    settings = Settings(break_even_activation_pct=5, exit_buffer_cents=buffer,
                        trailing_activation_pct=50)
    position = Position(contract=contract, entry_price=.20, entry_time=at-timedelta(minutes=1),
        entry_fee=.03, settings=settings, config_version=1)
    def book(bid):
        return quote.model_copy(update={"bid": bid, "ask": bid+.01})
    assert exit_reason(position, book(.21), at, Bias(direction="long")) is None
    assert not position.break_even_active
    assert exit_reason(position, book(round(.22+buffer, 2)), at, Bias(direction="long")) is None
    assert position.break_even_active
    restored = Position.model_validate_json(position.model_dump_json())
    assert exit_reason(restored, book(round(.21+buffer, 2)), at, Bias(direction="long")) == "Break-even stop"


@pytest.mark.parametrize("configured", [False, True])
def test_bot_start_restores_configured_monitor_after_stop(tmp_path, configured):
    root = Path(__file__).parents[1]
    (tmp_path/"scripts").mkdir()
    (tmp_path/"scripts/bot").write_bytes((root/"scripts/bot").read_bytes())
    (tmp_path/".env").write_text('export MONITOR_TOKEN="test-token"\nMONITOR_PING_URL="https://hc-ping.com/test"\n'
                               if configured else "MONITOR_TOKEN=\nMONITOR_PING_URL=\n")
    commands = tmp_path/"commands.jsonl"
    docker = tmp_path/"docker"
    docker.write_text('#!/usr/bin/env python3\nimport json,sys\nfrom pathlib import Path\np=Path(__file__).with_name("commands.jsonl")\nwith p.open("a") as f:f.write(json.dumps(sys.argv[1:])+"\\n")\n')
    docker.chmod(0o755)
    import os
    environment = {**os.environ, "PATH": str(tmp_path)+os.pathsep+os.environ["PATH"]}
    for action in ["stop", "start"]:
        subprocess.run(["bash", str(tmp_path/"scripts/bot"), action], env=environment,
                       check=True, capture_output=True, text=True)
    calls = [json.loads(line) for line in commands.read_text().splitlines()]
    assert (tmp_path/"data/monitor").stat().st_mode & 0o777 == 0o700
    assert ["compose", "up", "-d", "--build", "api", "engine"] in calls
    assert (["compose", "--profile", "monitoring", "up", "-d", "--no-build", "monitor"] in calls) is configured
