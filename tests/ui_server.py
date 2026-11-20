"""Isolated browser fixture. Never imported by production entrypoints."""
import asyncio
import math
import tempfile
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path

from zero_dte.api import create_app
from zero_dte.broker import ReplayBroker
from zero_dte.engine import Engine
from zero_dte.models import Bar, Contract, Position, now_utc

root = Path(tempfile.mkdtemp(prefix="zero-dte-ui-"))
app = create_app(root, password="browser-test-password", frontend=Path("frontend/dist"))
broker = ReplayBroker()
engine = Engine(app.state.store, broker)
s = engine.state
s.provider, s.feed_quality = "Browser test fixture", "synthetic"
s.connected, s.reconciled = True, True
start = now_utc().replace(second=0, microsecond=0) - timedelta(minutes=240)
for i in range(200):
    c = 715 + math.sin(i / 13) * .4 + i * .003
    bar = Bar(timestamp=start + timedelta(minutes=i), open=c - .02, high=c + .04,
              low=c - .05, close=c, volume=100000)
    s.bias = engine.indicator.update(bar)
    s.bars.append(bar)
    s.last_bar = bar
s.heartbeat = now_utc()
engine.persist()
(root / "datasets").mkdir()
(root / "datasets" / "signal-fixture.jsonl").write_text(
    '{"kind":"manifest","schema_version":1,"underlying":"SPY",'
    '"source":"Browser fixture","quote_quality":"none","complete_quotes":false}\n'
)


@asynccontextmanager
async def lifespan(_):
    async def tick():
        while True:
            await engine.commands(now_utc())
            if not s.position and not s.order and s.flatten_requested:
                s.flatten_requested = False
            s.heartbeat = now_utc()
            engine.persist()
            await asyncio.sleep(.1)
    task = asyncio.create_task(tick())
    yield
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


app.router.lifespan_context = lifespan


@app.post("/__test/position")
async def open_position():
    at = now_utc()
    c = Contract(symbol=f"SPY{at:%y%m%d}C00715000", kind="call", strike=715,
                 expiration=at.date(), known_at=at)
    s.position = Position(contract=c, entry_price=.5, entry_time=at, entry_fee=.03,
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
