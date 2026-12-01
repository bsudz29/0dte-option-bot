"""Isolated browser fixture. Never imported by production entrypoints."""
import asyncio
import json
import math
import shutil
import tempfile
import uuid
from contextlib import asynccontextmanager
from datetime import date, timedelta
from pathlib import Path

from zero_dte.api import create_app
from zero_dte.backtest import ReplayStore
from zero_dte.broker import ReplayBroker
from zero_dte.engine import Engine, EntrySetup
from zero_dte.models import (
    AlertStatus,
    Bar,
    Bias,
    ChartIndicatorPoint,
    Contract,
    EntryResearch,
    NotificationEvent,
    Position,
    Quote,
    Settings,
    SpotQuote,
    now_utc,
)
from zero_dte.rules import ET, session_close
from zero_dte.shadow import PairedShadowRunner, Score
from zero_dte.shadow_models import ShadowProtocol

root = Path(tempfile.mkdtemp(prefix="zero-dte-ui-"))
app = create_app(root, password="browser-test-password", frontend=Path("frontend/dist"))
broker = ReplayBroker()
engine = Engine(app.state.store, broker)
live_price: float | None = None
stale_heartbeat = False
s = engine.state
s.provider, s.feed_quality = "Browser test fixture", "synthetic"
s.connected, s.reconciled = True, True
start = (now_utc().astimezone(ET) - timedelta(days=1)).replace(hour=9, minute=30, second=0, microsecond=0)
while start.weekday() >= 5:
    start -= timedelta(days=1)
for i in range(200):
    c = 715 + math.sin(i / 13) * .4 + i * .003
    bar = Bar(timestamp=start + timedelta(minutes=i), open=c - .02, high=c + .04,
              low=c - .05, close=c, volume=100000)
    s.bias = engine.indicator.update(bar)
    s.indicator_points.append(ChartIndicatorPoint.from_bias(bar, s.bias))
    s.bars.append(bar)
    s.last_bar = bar
s.heartbeat = now_utc()
engine.persist()
baseline_state, baseline_indicators = app.state.store.load()
fixture_lock = asyncio.Lock()
(root / "datasets").mkdir()
(root / "datasets" / "signal-fixture.jsonl").write_text(
    '{"kind":"manifest","schema_version":1,"underlying":"SPY",'
    '"source":"Browser fixture","quote_quality":"none","complete_quotes":false}\n'
)


@asynccontextmanager
async def lifespan(_):
    async def tick():
        while True:
            async with fixture_lock:
                await engine.commands(now_utc())
                for symbol in s.settings.enabled_symbols:
                    market = engine.market(symbol)
                    if symbol != "SPY" and not market.last_bar:
                        scale = .85 if symbol == "QQQ" else .35
                        for original in s.bars:
                            bar = original.model_copy(update={"symbol": symbol,
                                **{key: getattr(original, key)*scale for key in ("open", "high", "low", "close")}})
                            await engine.on_bar(bar, now_utc(), [], {}, entries=False)
                        market.market_connected = True
                if not s.position and not s.order and s.flatten_requested:
                    s.flatten_requested = False
                if live_price is not None:
                    at = now_utc()
                    engine.observe_spot(SpotQuote(price=live_price, timestamp=at,
                                                 source="Browser fixture", quality="synthetic"), at)
                s.heartbeat = now_utc() - timedelta(seconds=20 if stale_heartbeat else 0)
                engine.persist()
            await asyncio.sleep(.1)
    task = asyncio.create_task(tick())
    yield
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


app.router.lifespan_context = lifespan


@app.post("/__test/reset")
async def reset_fixture():
    global broker, engine, s, live_price, stale_heartbeat
    async with fixture_lock:
        with app.state.store.connection() as db:
            for table in ("commands", "events", "trades", "jobs", "sessions"):
                db.execute(f"DELETE FROM {table}")
        app.state.store.save(baseline_state.model_copy(deep=True), baseline_indicators)
        broker = ReplayBroker()
        engine = Engine(app.state.store, broker)
        engine.state = baseline_state.model_copy(deep=True)
        s = engine.state
        live_price, stale_heartbeat = None, False
        shutil.rmtree(root / "shadow", ignore_errors=True)
        engine.persist()
    return {"ok": True}


@app.post("/__test/shadow")
def shadow(body: dict):
    directory = root / "shadow"
    directory.mkdir(exist_ok=True)
    protocol_file, status_file = directory / "protocol.json", directory / "status.json"
    mode = body["mode"]
    if mode == "disabled":
        protocol_file.unlink(missing_ok=True)
        status_file.unlink(missing_ok=True)
        return {}
    at = now_utc()
    day = date(2026, 11, 23)
    dates = []
    while len(dates) < 20:
        if session_close(day):
            dates.append(day.isoformat())
        day += timedelta(days=1)
    protocol = ShadowProtocol(id="browser-shadow-fixture", created_at=at - timedelta(days=1),
        baseline=Settings(trailing_distance_pct=5, enabled_symbols=["SPY", "QQQ"]),
        starting_equity=249.68, session_dates=tuple(dates))
    protocol_file.write_text(protocol.model_dump_json())
    runner = PairedShadowRunner(protocol)
    rows = list(runner.sessions.values())
    if mode in {"collecting", "stale", "amended", "recovery", "quote_recovery"}:
        rows[0].status = "active"
        runner.active = rows[0]
    if mode == "incomplete":
        rows[0].status = "incomplete"
        rows[0].reasons.add("Missing opening bars for QQQ")
    if mode in {"completed", "partial_final"}:
        for row in rows:
            row.status = "valid"
            row.scores = {
                "5": Score(net=2, peak=3, drawdown=1, trades=2, wins=1, losses=1,
                           profit=3, loss=1, seconds=140, giveback=1, skips=1, busy=2),
                "8": Score(net=-1, peak=1, low=-1, drawdown=2, trades=3, wins=1, losses=2,
                           profit=3, loss=4, seconds=390, giveback=3, skips=2, busy=4),
            }
        if mode == "partial_final":
            rows[-1].status = "incomplete"
            rows[-1].reasons.add("Missing closing quote")
    heartbeat = at - timedelta(minutes=5) if mode == "stale" else at
    result = {**runner.snapshot(), "protocol_id": protocol.id, "heartbeat": heartbeat.isoformat()}
    amendment = {"kind": "minute_ranking_timing", "approved_at": at.isoformat(),
        "effective_at": at.isoformat(), "ranking_window_seconds_before": .75,
        "ranking_window_seconds_after": 10} if mode in {"amended", "recovery", "quote_recovery"} else None
    if mode in {"recovery", "quote_recovery"}:
        amendment = {"kind":"feed_capture_recovery", "approved_at":at.isoformat(),
            "effective_at":at.isoformat(), "prior_amendment":amendment}
    if mode == "quote_recovery":
        amendment = {"kind": "exit_quote_quality", "approved_at": at.isoformat(),
            "effective_at": at.isoformat(), "prior_amendment": amendment}
        result["capture_healthy"] = True
        result["observed_at"] = at.isoformat()
        result["capture"] = {"updated_at": at.isoformat(), "queued": 0, "dropped": 0,
            "failed": 0, "storage_full": False, "closed": False}
        row = result["sessions"][0]
        row["reasons"] = ["Primary feed gap earlier in this session"]
        row["coverage"] = {"expected_per_symbol": 355, "timely_candles": {"SPY": 198, "QQQ": 197}}
        row["variants"]["5"]["trades"] = 12
        row["variants"]["8"]["trades"] = 10
        result["current_session"] = row
    result["implementation_amendment"] = amendment
    status_file.write_text(json.dumps(result))
    return {"dates": dates}


@app.post("/__test/entry-activity")
async def entry_activity(body: dict):
    store = app.state.store
    with store.connection() as db:
        db.execute("DELETE FROM events WHERE kind IN ('contract_evaluation','entry_decision')")
        db.execute("DELETE FROM jobs WHERE id='evaluation-fixture'")
    s.entry_diagnostics_health = {"queued": 0, "failed": 0, "dropped": 0}
    if not body["seed"]:
        engine.persist()
        return {}
    at = now_utc()
    day = at.astimezone(ET).date()
    def setup(symbol):
        bar = Bar(symbol=symbol, timestamp=at.replace(second=0,microsecond=0)-timedelta(minutes=1),
                  open=100, high=101, low=99, close=100, volume=200)
        return EntrySetup(bar=bar, signal_id=f"fixture-{symbol}", conviction=4,
                          direction="long", config_version=s.config_version)
    contracts = [Contract(underlying="SPY", kind="call", expiration=day, strike=strike,
        symbol=f"SPY{day:%y%m%d}C{int(strike*1000):08d}") for strike in (100,101,102,125)]
    quotes = {c.symbol: Quote(symbol=c.symbol, timestamp=at-timedelta(seconds=2),
        bid=bid, ask=ask, bid_size=4, ask_size=3) for c,bid,ask in
        [(contracts[0],.03,.10),(contracts[1],.49,.50)]}
    spy = setup("SPY")
    engine.evaluate_setup(spy, at, contracts, quotes)
    engine.entry_decision(spy, at, "ranking", "blocked", "Another market ranked first for this minute.", contracts[1].symbol)
    qqq = contracts[0].model_copy(update={"symbol":contracts[0].symbol.replace("SPY","QQQ"), "underlying":"QQQ"})
    engine.evaluate_setup(setup("QQQ"), at, [qqq], {})
    engine.entry_decision(setup("IWM"), at, "quote_fetch", "unavailable", "Option quotes were unavailable.")
    s.entry_diagnostics_health = {"queued":0,"failed":1,"dropped":2}
    engine.persist()
    replay = ReplayStore()
    for event in store.recent("events",100):
        replay.event(event["kind"], event["payload"])
    report = {"mode":"SIGNALS_ONLY", "source":"Replay fixture", "note":"Browser test inputs.",
        "signals":3,"trade_count":0,"pnl":None,"max_drawdown":None,"win_rate":None,
        "coverage":{"bars":3,"quotes":2,"gaps":1},"contract_evaluations":replay.contract_evaluations}
    with store.connection() as db:
        db.execute("INSERT INTO jobs VALUES(?,?,?,'completed',?,?,?)", ("evaluation-fixture",
            "evaluation-fixture.jsonl", "{}", json.dumps(report), at.isoformat(), at.isoformat()))
    return {"cheapest":contracts[0].symbol,"tightest":contracts[1].symbol}


@app.post("/__test/delivery")
async def delivery(body: dict):
    global stale_heartbeat
    stale_heartbeat = body.get("stale", False)
    at = now_utc()
    s.alert_status = AlertStatus(status="degraded", provider="telegram", failed=1, delivered=3,
        dropped=2, queued=1, in_flight=True, started_at=at-timedelta(minutes=4),
        last_success_at=at-timedelta(minutes=2), last_failure_at=at,
        last_failure_reason="Delivery failed") if body["state"] == "degraded" else AlertStatus()
    engine.persist()
    return {"ok": True}


@app.post("/__test/notification")
async def notification(body: dict):
    event = NotificationEvent(id=str(uuid.uuid4()), timestamp=now_utc(), kind=body["kind"],
                              message="Browser test fixture")
    s.notification_events = (s.notification_events + [event])[-100:]
    engine.persist()
    return {"id": event.id}


@app.post("/__test/research")
async def research(body: dict):
    at = now_utc()
    s.entry_research = EntryResearch(at=at, spot_at=at-timedelta(seconds=2), quote_at=at,
        contract_symbol="SPY261120C00715000", kind="call", strike=715, spot=715.1234, mid=.495,
        maturity=at+timedelta(minutes=180), status="estimated", delta=.502, iv=.204) if body["enabled"] else None
    engine.persist()
    return {"ok": True}


@app.post("/__test/position")
async def open_position():
    at = now_utc()
    c = Contract(symbol=f"SPY{at:%y%m%d}C00715000", kind="call", strike=715,
                 expiration=at.date(), known_at=at)
    s.position = Position(contract=c, entry_price=.5, entry_spot=715.125, entry_time=at, entry_fee=.03,
                          settings=s.settings.model_copy(deep=True),
                          config_version=s.config_version, high_bid=.55, last_bid=.54)
    broker.held[c.symbol] = 1
    engine.persist()
    return {"ok": True}


@app.post("/__test/close")
async def close_position():
    s.position, s.order, s.order_contract = None, None, None
    broker.held.clear()
    engine.activate_pending()
    engine.persist()
    return {"ok": True}


@app.post("/__test/bias-case")
async def bias_case(body: dict):
    moment = now_utc().replace(second=0, microsecond=0)-timedelta(minutes=1)
    name = body["case"]
    s.settings.require_alignment = True
    s.settings.require_session_pivots = False
    s.last_bar = Bar(timestamp=moment, open=714.9, high=715.2, low=714.8,
                     close=715, volume=100000)
    s.bias = Bias(session_vwap_samples=11, direction="long", conviction=3, trend_level=2, momentum_long=2,
                  ready=True, vwap=714, vwap_slope=.1, ema9=715, ema20=714,
                  ema50=713, ema_stack="Bull 9>20>50", vwap_label="Above · Rising",
                  momentum_label="Strong Long", regression_span=1,
                  structure_direction="long", last_pivot_low=714, last_pivot_high=716)
    if name == "vwap_warming":
        s.bias.session_vwap_samples = 10
    if name in {"conflict", "stale"}:
        s.bias.vwap, s.bias.vwap_slope = 723.78, -.006
        s.bias.ema9, s.bias.ema20, s.bias.ema50 = 714.297, 714.303, 714.642
        s.bias.ema_stack, s.bias.vwap_label = "Bear 9<20<50", "Below · Falling"
        s.bias.regression_span, s.bias.last_pivot_low = -.694, 715.18
    if name == "stale":
        s.last_bar.timestamp -= timedelta(minutes=5)
    engine.persist()
    return {"ok": True}


@app.post("/__test/live-quote")
async def live_quote(body: dict):
    global live_price
    live_price = body["price"]
    at = now_utc()
    engine.observe_spot(SpotQuote(price=body["price"], timestamp=at,
                                 source="Browser fixture", quality="synthetic"), at)
    engine.persist()
    return {"ok": True}
