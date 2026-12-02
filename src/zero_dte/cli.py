from __future__ import annotations

import argparse
import asyncio
import fcntl
import gzip
import json
import logging
import os
import queue
import signal
import sqlite3
import tempfile
import threading
import webbrowser
from contextlib import closing, contextmanager
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .alerts import WebhookAlerts
from .api import can_backtest
from .backtest import BacktestInterrupted, dataset_path, dataset_records, run_backtest, timestamp
from .broker import AlpacaPaperBroker, UnconfiguredBroker
from .engine import Engine, run_engine
from .market import AlpacaData, RobinhoodData, provider_from_env
from .models import Settings, now_utc
from .storage import Store


def directory() -> Path:
    return Path(os.getenv("DATA_DIR", "data"))


@contextmanager
def exclusive_role(role: str):
    """Refuse a second engine/worker sharing this state directory."""
    root = directory()
    root.mkdir(parents=True, exist_ok=True)
    with (root / f"{role}.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError(f"Another {role} already owns this data directory") from error
        yield


def stop_event() -> asyncio.Event:
    event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for name in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(name, event.set)
    return event


async def engine_service():
    store = Store(directory())
    stop = stop_event()
    key, secret = os.getenv("ALPACA_API_KEY", ""), os.getenv("ALPACA_SECRET_KEY", "")
    if not key or not secret:
        # Keep setup visible in the dashboard without a crashing restart loop.
        engine = Engine(store, UnconfiguredBroker())
        state = engine.state
        state.paused, state.reconciled, state.connected = True, False, False
        state.error = "Set Alpaca paper credentials in .env, then run scripts/bot start to reload"
        state.provider = os.getenv("MARKET_DATA_PROVIDER", "alpaca")
        while not stop.is_set():
            await engine.commands(now_utc())
            if state.flatten_requested and not state.position and not state.order:
                state.flatten_requested = False
                state.pause_reason = "Confirmed flat; configure credentials before resuming"
            state.heartbeat = now_utc()
            engine.persist()
            try:
                await asyncio.wait_for(stop.wait(), 2)
            except TimeoutError:
                pass
        return
    broker = AlpacaPaperBroker(key, secret)
    provider = provider_from_env(directory())
    try:
        async with WebhookAlerts.from_env() as alerts:
            await run_engine(store, broker, provider, stop, fallback=None, alerts=alerts,
                             shadow_enabled=os.getenv("SHADOW_EXPERIMENT_ENABLED", "false").lower() == "true",
                             allow_indicative=os.getenv("ALLOW_INDICATIVE_PAPER", "false").lower() == "true")
    finally:
        await provider.close()
        await broker.close()


async def robinhood_login():
    callbacks: queue.Queue = queue.Queue(maxsize=1)

    class Callback(BaseHTTPRequestHandler):
        def do_GET(self):
            parsed = urlsplit(self.path)
            values = parse_qs(parsed.query)
            if parsed.path != "/callback" or "code" not in values or "state" not in values:
                self.send_error(400, "Expected an OAuth callback")
                return
            try:
                callbacks.put_nowait((values["code"][0], values["state"][0]))
            except queue.Full:
                self.send_error(409)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"Login received. You may close this tab and return to the terminal.")

        def log_message(self, *_):
            pass  # OAuth callback codes must never appear in access logs.

    server = HTTPServer(("127.0.0.1", 8765), Callback)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    async def redirect(url):
        print("Open this official Robinhood authorization page on this computer:")
        print(url)
        webbrowser.open(url)

    async def callback():
        return await asyncio.to_thread(callbacks.get, True, 300)

    provider = RobinhoodData(directory(), redirect_handler=redirect, callback_handler=callback)
    try:
        await provider.start()
        start = asyncio.get_running_loop().time()
        raw = await provider.call("get_option_chains", {"underlying_symbol": "SPY"})
        if not raw.get("chains"):
            raise RuntimeError("Authenticated but SPY option-chain data was unavailable")
        print(f"Standalone read-only login verified ({asyncio.get_running_loop().time() - start:.2f}s).")
        print("Tokens saved privately under DATA_DIR/secrets. Market-hours freshness still needs validation.")
    finally:
        await provider.close()
        server.shutdown()
        server.server_close()


async def worker():
    store = Store(directory())
    stop = stop_event()
    low_memory = os.getenv("PI_LOW_MEMORY", "true").lower() == "true"
    with store.connection() as db:
        db.execute("UPDATE jobs SET status='failed',result=?,updated_at=? WHERE status='running'",
                   (json.dumps({"error": "Worker interrupted; re-run the backtest"}),
                    now_utc().isoformat()))
    while not stop.is_set():
        with store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM jobs WHERE status='queued' ORDER BY created_at LIMIT 1").fetchone()
            if row:
                db.execute("UPDATE jobs SET status='running',updated_at=? WHERE id=?",
                           (now_utc().isoformat(), row["id"]))
        if row:
            try:
                allowed, reason = can_backtest(store, low_memory)
                if not allowed:
                    raise ValueError(reason)
                config = Settings.model_validate_json(row["settings"])
                result = await run_backtest(dataset_path(directory(), row["dataset"]), config, stop=stop)
                status = "completed"
            except BacktestInterrupted:
                result, status = {"error": "Worker interrupted; re-run the backtest"}, "failed"
            except Exception as error:
                result, status = {"error": str(error) if isinstance(error, ValueError) else (
                    f"{type(error).__name__}: backtest failed; check dataset schema"
                )}, "failed"
            with store.connection() as db:
                db.execute("UPDATE jobs SET status=?,result=?,updated_at=? WHERE id=?",
                           (status, json.dumps(result, allow_nan=False), now_utc().isoformat(), row["id"]))
        else:
            try:
                await asyncio.wait_for(stop.wait(), 2)
            except TimeoutError:
                pass


@contextmanager
def atomic_dataset(target: Path):
    """Publish a complete gzip file without overwriting an existing dataset."""
    if target.exists():
        raise FileExistsError(target)
    descriptor, filename = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
    temporary = Path(filename)
    try:
        with os.fdopen(descriptor, "wb") as raw:
            with gzip.open(raw, "wt", encoding="utf-8") as stream:
                yield stream
            raw.flush()
            os.fsync(raw.fileno())
        os.link(temporary, target)  # Atomic, and refuses a concurrent publisher.
    finally:
        temporary.unlink(missing_ok=True)


async def fetch_bars(args):
    provider = AlpacaData(os.getenv("ALPACA_API_KEY", ""), os.getenv("ALPACA_SECRET_KEY", ""),
                          stock_feed=os.getenv("ALPACA_STOCK_FEED", "iex"))
    start, end = timestamp(args.start), timestamp(args.end)
    if not start < end <= now_utc():
        raise ValueError("Require start < end <= now, with explicit timezone offsets")
    output = directory() / "datasets" / args.output
    if output.name != args.output or not output.name.endswith(".jsonl.gz"):
        raise ValueError("Output must be a .jsonl.gz filename")
    output.parent.mkdir(parents=True, exist_ok=True)
    requested_start, last_written = start, None
    try:
        with atomic_dataset(output) as stream:
            stream.write(json.dumps({"kind": "manifest", "schema_version": 1, "underlying": args.symbol,
                                     "source": f"Alpaca {provider.stock_feed}",
                                     "quote_quality": "none", "complete_quotes": False}) + "\n")
            while start < end:
                chunk_end = min(start + timedelta(days=2), end)
                if chunk_end < end:
                    chunk_end = chunk_end.replace(second=0, microsecond=0)
                bars = await provider.bars(start, chunk_end, symbol=args.symbol)
                for bar in sorted(bars, key=lambda item: item.timestamp):
                    if (requested_start <= bar.timestamp and bar.available_at <= end
                        and (last_written is None or bar.timestamp > last_written)):
                        stream.write(json.dumps({"kind": "bar", "at": bar.available_at.isoformat(),
                                                 "bar": bar.model_dump(mode="json")}) + "\n")
                        last_written = bar.timestamp
                start = chunk_end
        print(f"Saved signal-analysis dataset: {output}")
    finally:
        await provider.close()


def export_recordings(args):
    """Disk-backed sort, since quote event time can precede receipt of a completed bar."""
    root = directory()
    target = root / "datasets" / args.output
    if target.name != args.output or not target.name.endswith(".jsonl.gz"):
        raise ValueError("Output must be a .jsonl.gz filename")
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, filename = tempfile.mkstemp(prefix=".recording-sort-", suffix=".sqlite3", dir=target.parent)
    os.close(descriptor)
    temporary = Path(filename)
    try:
        with closing(sqlite3.connect(temporary)) as db, db:
            db.execute("PRAGMA cache_size=-4096")
            db.execute("CREATE TABLE records(at TEXT, precedence INTEGER, payload TEXT)")
            for path in sorted((root / "recordings").glob("*.jsonl.gz")):
                for _, raw in dataset_records(path):
                    payload = raw["payload"]
                    if raw["kind"] == "contracts":
                        for c in payload["contracts"]:
                            if c.get("underlying", "SPY") != args.symbol:
                                continue
                            record = {"kind": "contract", "at": payload["known_at"], "contract": c}
                            record["at"] = timestamp(record["at"]).isoformat()
                            db.execute("INSERT INTO records VALUES(?,?,?)",
                                       (record["at"], 0, json.dumps(record)))
                        continue
                    if raw["kind"] == "quote":
                        if payload["symbol"][:-15] != args.symbol:
                            continue
                        record = {"kind": "quote", "at": payload["timestamp"], "quote": payload}
                    elif raw["kind"] == "bar":
                        from .models import Bar

                        bar = Bar.model_validate({k: v for k, v in payload.items() if k in Bar.model_fields})
                        if bar.symbol != args.symbol:
                            continue
                        record = {"kind": "bar", "at": bar.available_at.isoformat(),
                                  "bar": bar.model_dump(mode="json"), "warmup": payload["warmup"]}
                    else:
                        continue
                    record["at"] = timestamp(record["at"]).isoformat()
                    db.execute("INSERT INTO records VALUES(?,?,?)",
                               (record["at"], 1 if record["kind"] == "quote" else 2,
                                json.dumps(record)))
            with atomic_dataset(target) as stream:
                stream.write(json.dumps({"kind": "manifest", "schema_version": 1,
                                         "underlying": args.symbol, "source": "Bot sampled recordings",
                                         "quote_quality": "real", "complete_quotes": False}) + "\n")
                known = set()
                last_bar = None
                for (payload,) in db.execute("SELECT payload FROM records ORDER BY at,precedence,rowid"):
                    record = json.loads(payload)
                    if record["kind"] == "contract":
                        known.add(record["contract"]["symbol"])
                    elif record["kind"] == "quote" and record["quote"]["symbol"] not in known:
                        continue  # Do not move later-known metadata backward to accommodate old quotes.
                    elif record["kind"] == "bar":
                        if record["at"] == last_bar:
                            continue
                        last_bar = record["at"]
                    stream.write(payload + "\n")
        print(f"Exported sampled replay: {target}. Quote coverage is not declared complete.")
    finally:
        temporary.unlink(missing_ok=True)


def main():
    from dotenv import load_dotenv

    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    # HTTP debug logs can reveal account IDs and OAuth callback query strings.
    for name in ("httpx", "httpcore", "mcp"):
        logging.getLogger(name).setLevel(logging.WARNING)
    parser = argparse.ArgumentParser(description="ETF paper-only options bot")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("engine", "api", "worker", "robinhood-login", "shadow", "shadow-register"):
        commands.add_parser(name)
    shadow_replay = commands.add_parser("shadow-replay")
    shadow_replay.add_argument("--output", type=Path)
    replay = commands.add_parser("backtest")
    replay.add_argument("dataset", type=Path)
    replay.add_argument("--latency-ms", type=int, default=250)
    replay.add_argument("--slippage", type=float, default=0)
    replay.add_argument("--output", type=Path)
    replay.add_argument("--symbol", choices=["SPY", "QQQ", "IWM"], default="SPY")
    backup = commands.add_parser("backup")
    backup.add_argument("destination", type=Path)
    fetch = commands.add_parser("fetch-bars")
    fetch.add_argument("--symbol", choices=["SPY", "QQQ", "IWM"], default="SPY")
    fetch.add_argument("--start", required=True)
    fetch.add_argument("--end", required=True)
    fetch.add_argument("--output", required=True)
    export = commands.add_parser("export-recordings")
    export.add_argument("--output", required=True)
    export.add_argument("--symbol", choices=["SPY", "QQQ", "IWM"], default="SPY")
    args = parser.parse_args()
    if args.command == "api":
        import uvicorn

        uvicorn.run("zero_dte.api:create_app", factory=True, host=os.getenv("API_HOST", "127.0.0.1"), port=8080,
                    access_log=False, proxy_headers=False)
    elif args.command == "engine":
        with exclusive_role("engine"):
            asyncio.run(engine_service())
    elif args.command == "worker":
        with exclusive_role("worker"):
            asyncio.run(worker())
    elif args.command == "robinhood-login":
        asyncio.run(robinhood_login())
    elif args.command == "shadow-register":
        from .shadow_runtime import register

        protocol = register(directory())
        print(f"Registered {protocol.id}: {protocol.session_dates[0]} to {protocol.session_dates[-1]} "
              "(10 initial + 10 held-out sessions); active settings unchanged")
    elif args.command == "shadow":
        from .shadow_runtime import worker as shadow_worker

        async def serve_shadow():
            await shadow_worker(directory(), stop_event())
        asyncio.run(serve_shadow())
    elif args.command == "shadow-replay":
        from .shadow_runtime import replay as shadow_replay_run

        result = asyncio.run(shadow_replay_run(directory()))
        rendered = json.dumps(result, allow_nan=False, indent=2) + "\n"
        if args.output:
            args.output.write_text(rendered)
        else:
            print(rendered)
    elif args.command == "backtest":
        result = asyncio.run(run_backtest(args.dataset, Settings(symbol=args.symbol), latency_ms=args.latency_ms,
                                          slippage=args.slippage))
        rendered = json.dumps(result, indent=2, allow_nan=False)
        if args.output:
            args.output.write_text(rendered + "\n")
        else:
            print(rendered)
    elif args.command == "backup":
        Store(directory()).backup(args.destination)
        print(f"Consistent SQLite backup saved to {args.destination}")
    elif args.command == "fetch-bars":
        asyncio.run(fetch_bars(args))
    elif args.command == "export-recordings":
        export_recordings(args)


if __name__ == "__main__":
    main()
