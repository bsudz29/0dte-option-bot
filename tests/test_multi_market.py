import asyncio
import json
from datetime import timedelta
from unittest.mock import Mock

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from zero_dte.api import create_app
from zero_dte.backtest import run_backtest
from zero_dte.broker import ReplayBroker
from zero_dte.engine import Engine, run_engine
from zero_dte.market import AlpacaData, RobinhoodData
from zero_dte.models import Bar, Bias, Contract, EngineState, Quote, Settings, SpotQuote
from zero_dte.rules import choose_contract
from zero_dte.storage import Store

MARKETS = ["SPY", "QQQ", "IWM"]


def config(**changes):
    return Settings(**{"enabled_symbols": MARKETS, **changes})


def candle(symbol, at, price):
    return Bar(symbol=symbol, timestamp=at-timedelta(minutes=1),
               open=price-.1, high=price+.2, low=price-.2, close=price, volume=100)


def option(symbol, at, strike):
    return Contract(symbol=f"{symbol}{at:%y%m%d}C{round(strike*1000):08d}",
                    underlying=symbol, strike=strike, kind="call", expiration=at.date())


def quote(contract, at):
    return Quote(symbol=contract.symbol, timestamp=at, bid=.49, ask=.5, bid_size=10, ask_size=10)


def test_watchlist_validation_and_legacy_migration():
    assert Settings().enabled_symbols == ["SPY"]
    assert Settings(symbol="QQQ").enabled_symbols == ["QQQ"]
    for changes in ({"enabled_symbols": []}, {"enabled_symbols": ["SPY", "SPY"]},
                    {"enabled_symbols": ["DIA"]}, {"enabled_symbols": ["QQQ"]}):
        with pytest.raises(ValidationError):
            Settings(**changes)


async def test_indicators_candles_and_primary_switch_survive_restart(tmp_path, at):
    store, broker = Store(tmp_path), ReplayBroker()
    engine = Engine(store, broker)
    engine.state.settings = config()
    for symbol, price in zip(MARKETS, (715, 610, 250), strict=True):
        await engine.on_bar(candle(symbol, at, price), at, [], {}, entries=False)
        engine.observe_spot(SpotQuote(symbol=symbol, price=price+1, timestamp=at, source="fixture"), at)
    engine.persist()
    restored = Engine(store, broker)
    assert [restored.market(symbol).last_bar.close for symbol in MARKETS] == [715, 610, 250]
    assert [restored.indicator_for(symbol).bars[-1].symbol for symbol in MARKETS] == MARKETS
    assert all(restored.market(symbol).live_quote is None for symbol in MARKETS)
    restored.state.pending_settings = config(symbol="QQQ", enabled_symbols=["QQQ", "IWM"])
    restored.activate_pending()
    restored.persist()
    again = Engine(store, broker)
    assert again.state.settings.symbol == "QQQ" and again.state.last_bar.close == 610
    assert again.market("SPY").last_bar.close == 715
    assert again.indicator.bars[-1].symbol == "QQQ"


async def test_only_one_global_order_and_position_and_own_bias_manages_exit(tmp_path, at):
    engine = Engine(Store(tmp_path), ReplayBroker())
    broker = engine.broker
    s = engine.state
    s.settings = config(require_alignment=False, entry_preset="probable_breakout", cooldown_minutes=0)
    s.paused, s.connected, s.reconciled = False, True, True
    s.feed_quality = "real"
    # Independent markets qualify on the same completed minute.
    for symbol, price in zip(MARKETS, (715, 610, 250), strict=True):
        market = engine.market(symbol)
        market.last_bar = candle(symbol, at-timedelta(minutes=1), price-1)
        engine.indicator_for(symbol).update = Mock(return_value=Bias(direction="long", conviction=4, ready=True))
        contract = option(symbol, at, price)
        await engine.on_bar(candle(symbol, at, price), at, [contract], {contract.symbol: quote(contract, at)})
    assert len(broker.orders) == 1 and s.order.symbol.startswith("SPY")
    broker.fill(s.order.client_id, .5, at)
    await engine.poll_order(at)
    assert s.position.contract.underlying == "SPY" and s.entries_today == 1
    engine.market("QQQ").bias = Bias(direction="short", conviction=4, ready=True)
    await engine.manage({s.position.contract.symbol: quote(s.position.contract, at)}, at)
    assert s.order is None  # QQQ's bearish signal cannot close a SPY call.
    s.realized = -21
    await engine.manage({s.position.contract.symbol: quote(s.position.contract, at)}, at)
    assert s.halted_date and s.paused and s.order.reason == "Daily loss limit"


@pytest.mark.parametrize("symbol", MARKETS)
def test_contract_selection_matches_the_signal_underlying(at, symbol):
    state = EngineState(settings=config())
    contracts = [option(ticker, at, 100) for ticker in MARKETS]
    quotes = {c.symbol: quote(c, at) for c in contracts}
    selected = choose_contract(contracts, quotes, direction="long", spot=100, at=at,
                               state=state, symbol=symbol)
    assert selected[0].underlying == symbol


@pytest.mark.parametrize("symbol", ["QQQ", "IWM"])
async def test_both_providers_route_history_spot_and_contracts(tmp_path, at, symbol, monkeypatch):
    monkeypatch.setattr("zero_dte.market.now_utc", lambda: at)
    contract = option(symbol, at, 100)
    bar = candle(symbol, at, 100)
    async def handler(request):
        if request.url.path.endswith("/trades/latest"):
            assert f"/stocks/{symbol}/" in request.url.path
            return httpx.Response(200, json={"trade": {"p": 100, "t": at.isoformat()}})
        if request.url.path.endswith("/stocks/bars"):
            assert request.url.params["symbols"] == symbol
            return httpx.Response(200, json={"bars": {symbol: [{"t": bar.timestamp.isoformat(),
                "o": 99.9, "h": 100.2, "l": 99.8, "c": 100, "v": 100}]}})
        assert request.url.params["underlying_symbols"] == symbol
        return httpx.Response(200, json={"option_contracts": [{"symbol": contract.symbol,
            "underlying_symbol": symbol, "expiration_date": str(at.date()),
            "strike_price": "100", "type": "call", "tradable": True, "size": "100"}]})
    alpaca = AlpacaData("key", "secret", transport=httpx.MockTransport(handler))
    assert (await alpaca.spot_quote(symbol=symbol)).symbol == symbol
    assert (await alpaca.bars(at-timedelta(minutes=2), at, symbol=symbol))[0].symbol == symbol
    assert (await alpaca.contracts(100, at, symbol=symbol))[0].underlying == symbol
    await alpaca.close()

    robinhood = RobinhoodData(tmp_path)
    async def call(name, arguments):
        if name == "get_equity_quotes":
            assert arguments["symbols"] == [symbol]
            return {"results": [{"quote": {"symbol": symbol, "has_traded": True,
                "last_trade_price": "100", "venue_last_trade_time": at.isoformat()}}]}
        if name == "get_equity_historicals":
            assert arguments["symbols"] == [symbol]
            raw = {"begins_at": bar.timestamp.isoformat(), "open_price": 99.9,
                   "high_price": 100.2, "low_price": 99.8, "close_price": 100, "volume": 100}
            return {"results": [{"symbol": "SPY", "bars": [raw]}, {"symbol": symbol, "bars": [raw]}]}
        if name == "get_option_chains":
            assert arguments["underlying_symbol"] == symbol
            return {"chains": [{"id": symbol, "expiration_dates": [str(at.date())]}]}
        if name == "get_option_instruments":
            day = str(at.date())
            return {"instruments": [{"id": "id-"+symbol, "chain_id": symbol, "chain_symbol": symbol,
                "expiration_date": day, "state": "active", "tradability": "tradable",
                "underlying_type": "equity", "type": "call", "strike_price": "100",
                "trade_value_multiplier": "100", "min_ticks": {"above_tick": ".01", "below_tick": ".01"}}]}
        assert arguments["instrument_ids"] == ["id-"+symbol]
        return {"results": [{"quote": {"instrument_id": "id-"+symbol,
            "updated_at": at.isoformat(), "bid_price": ".49", "ask_price": ".50",
            "bid_size": 10, "ask_size": 10}}]}
    robinhood.call = call
    assert (await robinhood.spot_quote(symbol=symbol)).symbol == symbol
    assert len(await robinhood.bars(at-timedelta(minutes=2), at, symbol=symbol)) == 1
    # A restarted provider rebuilds the correct market's OCC-to-instrument mapping.
    current = option(symbol, at, 100)
    found = await robinhood.quotes([current.symbol])
    assert current.symbol in found


def test_status_exposes_separate_market_snapshots(tmp_path, at):
    app = create_app(tmp_path, password="test-password-long-enough")
    engine = Engine(app.state.store, ReplayBroker())
    engine.state.settings = config()
    for symbol, price in zip(MARKETS, (715, 610, 250), strict=True):
        engine.market(symbol).last_bar = candle(symbol, at, price)
        engine.market(symbol).bars = [candle(symbol, at, price)]
    engine.persist()
    with TestClient(app) as client:
        client.post("/api/login", json={"password": "test-password-long-enough"})
        snapshot = client.get("/api/status").json()
        assert list(snapshot["markets"]) == MARKETS
        assert [snapshot["markets"][symbol]["last_bar"]["close"] for symbol in MARKETS] == [715, 610, 250]


@pytest.mark.parametrize("symbol", ["QQQ", "IWM"])
async def test_replay_uses_manifest_market_and_rejects_mixed_bars(tmp_path, at, symbol):
    path = tmp_path / "replay.jsonl"
    manifest = {"kind": "manifest", "schema_version": 1, "underlying": symbol,
                "source": "multi-market fixture", "quote_quality": "none"}
    bar = candle(symbol, at, 100)
    record = {"kind": "bar", "at": at.isoformat(), "bar": bar.model_dump(mode="json")}
    path.write_text("\n".join(json.dumps(row) for row in [manifest, record]))
    result = await run_backtest(path, config())
    assert result["settings"]["symbol"] == symbol
    assert result["coverage"]["bars"] == 1
    record["bar"]["symbol"] = "SPY"
    path.write_text("\n".join(json.dumps(row) for row in [manifest, record]))
    with pytest.raises(ValueError, match="Bar underlying"):
        await run_backtest(path, config())


async def test_runtime_polls_all_markets_even_when_one_feed_fails(tmp_path, at, monkeypatch):
    monkeypatch.setattr("zero_dte.engine.now_utc", lambda: at)
    store, broker, stop = Store(tmp_path), ReplayBroker(), asyncio.Event()
    state, _ = store.load()
    state.settings = config()
    store.save(state, {})
    reads = set()
    class Data:
        name, quality = "multi fixture", "real"
        async def bars(self, since, at, *, symbol="SPY"):
            reads.add(symbol)
            if symbol == "QQQ":
                raise RuntimeError("QQQ unavailable")
            if len(reads) == 3:
                stop.set()
            return [candle(symbol, at.replace(second=0, microsecond=0), 100)]
        async def contracts(self, *args, **kwargs):
            return []
        async def quotes(self, symbols):
            return {}
    engine = await asyncio.wait_for(run_engine(store, broker, Data(), stop), 5)
    assert reads == set(MARKETS)
    assert engine.market("QQQ").market_error
    assert engine.market("IWM").last_bar.symbol == "IWM"
    assert not broker.orders


@pytest.mark.parametrize("symbol", ["QQQ", "IWM"])
async def test_new_market_entry_fill_and_exit_use_its_own_bias(tmp_path, at, symbol):
    engine = Engine(Store(tmp_path), ReplayBroker())
    s = engine.state
    s.settings = config(require_alignment=False, entry_preset="probable_breakout")
    s.connected, s.reconciled, s.paused, s.feed_quality = True, True, False, "real"
    market = engine.market(symbol)
    market.last_bar = candle(symbol, at-timedelta(minutes=1), 99)
    engine.indicator_for(symbol).update = Mock(return_value=Bias(direction="long", conviction=4, ready=True))
    contract = option(symbol, at, 100)
    quotes = {contract.symbol: quote(contract, at)}
    await engine.on_bar(candle(symbol, at, 100), at, [contract], quotes)
    assert s.order and s.order.symbol == contract.symbol
    engine.broker.fill(s.order.client_id, .5, at)
    await engine.poll_order(at)
    assert s.position.contract.underlying == symbol and s.entries_today == 1
    s.bias = Bias(direction="short", conviction=4, ready=True)
    await engine.manage(quotes, at)
    assert s.order is None
    market.bias = Bias(direction="short", conviction=4, ready=True)
    await engine.manage(quotes, at)
    assert s.order.side == "sell" and s.order.symbol == contract.symbol
    assert s.order.reason == "Opposite bias"


def test_recording_export_filters_each_underlying(tmp_path, at, monkeypatch):
    from types import SimpleNamespace

    from zero_dte.backtest import dataset_records
    from zero_dte.cli import export_recordings

    store = Store(tmp_path)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    for symbol in MARKETS:
        contract = option(symbol, at, 100)
        store.record("contracts", {"known_at": at.isoformat(),
                                   "contracts": [contract.model_dump(mode="json")]})
        store.record("quote", quote(contract, at).model_dump(mode="json"))
        store.record("bar", {**candle(symbol, at, 100).model_dump(mode="json"), "warmup": True})
    for symbol in MARKETS:
        name = symbol + ".jsonl.gz"
        export_recordings(SimpleNamespace(symbol=symbol, output=name))
        records = [record for _, record in dataset_records(tmp_path / "datasets" / name)]
        assert records[0]["underlying"] == symbol
        assert len(records) == 4
        assert records[1]["contract"]["underlying"] == symbol
        assert records[2]["quote"]["symbol"].startswith(symbol)
        assert records[3]["bar"]["symbol"] == symbol
