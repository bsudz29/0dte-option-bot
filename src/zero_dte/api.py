from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
import uuid
from collections import OrderedDict
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import Field

from .backtest import dataset_path
from .http_limits import MAX_REQUEST_BODY_BYTES, SECURITY_HEADERS, RequestBodyLimitMiddleware
from .models import EngineState, MarketState, Model, Settings, now_utc
from .rules import ET, entry_alignment, session_close
from .shadow_runtime import read_status as shadow_status
from .storage import InvalidJournalCursor, Store


class Login(Model):
    password: str = Field(max_length=256)


class CommandRequest(Model):
    id: uuid.UUID
    kind: str
    client_id: str | None = Field(default=None, min_length=1, max_length=64)


class SettingsRequest(Model):
    id: uuid.UUID
    expected_version: int = Field(ge=1)
    settings: Settings


class BacktestRequest(Model):
    dataset: str = Field(max_length=200)
    settings: Settings


def can_backtest(store: Store, low_memory: bool, *, state: EngineState | None = None,
                 at: datetime | None = None) -> tuple[bool, str]:
    if not low_memory:
        return True, "Separate backtest worker"
    state = state if state is not None else store.load_state()
    if not state.paused or state.position or state.order:
        return False, "On the Pi, pause trading and confirm flat before backtesting"
    local = (at if at is not None else now_utc()).astimezone(ET)
    close = session_close(local.date())
    if close and local.replace(hour=9, minute=30, second=0, microsecond=0) <= local < close:
        return False, "On the 1 GB Pi, backtests run outside regular market hours"
    return True, "Pi off-hours backtesting available"


def compact_snapshot(payload: dict, previous: dict, journal: dict | None = None) -> dict:
    """Per-connection chart cache; every new stream starts with complete series."""
    result = {k: v for k, v in payload.items() if k not in {"bars", "indicator_points", "markets"}}
    result["stream_version"] = 2 if journal is not None else 1
    result["markets"] = {}
    for symbol, market in payload["markets"].items():
        row = dict(market)
        series = {key: market[key] for key in ("bars", "indicator_points")}
        if series == previous.get(symbol):
            for key in series:
                row.pop(key)
        else:
            previous[symbol] = series
        result["markets"][symbol] = row
    for symbol in set(previous) - set(payload["markets"]):
        del previous[symbol]
    if journal is not None:
        for key in ("notification_events", "activity_events", "operational_events", "trades", "commands", "jobs"):
            if key not in payload:
                continue
            if key in journal and payload[key] == journal[key]:
                result.pop(key)
            else:
                journal[key] = payload[key]
    return result


def create_app(directory: str | Path | None = None, *, password: str | None = None,
               frontend: Path | None = None) -> FastAPI:
    directory = Path(directory or os.getenv("DATA_DIR", "data"))
    store = Store(directory)
    password = password if password is not None else os.getenv("DASHBOARD_PASSWORD", "")
    if len(password) < 16:
        raise RuntimeError("Set DASHBOARD_PASSWORD to a unique password of at least 16 characters")
    expected_password = hashlib.sha256(password.encode()).digest()
    monitor_token = os.getenv("MONITOR_TOKEN", "")
    if monitor_token and len(monitor_token) < 32:
        raise RuntimeError("MONITOR_TOKEN must contain at least 32 characters")
    monitor_digest = hashlib.sha256(monitor_token.encode()).digest() if monitor_token else None
    app = FastAPI(title="Intraday Paper Bot", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(RequestBodyLimitMiddleware)
    app.state.store = store
    attempts: OrderedDict[str, list[float]] = OrderedDict()
    attempts_lock = threading.Lock()
    sse_clients = 0
    secure = os.getenv("COOKIE_SECURE", "false").lower() == "true"
    low_memory = os.getenv("PI_LOW_MEMORY", "true").lower() == "true"

    @app.middleware("http")
    async def security(request: Request, call_next):
        response = None
        try:
            length = int(request.headers.get("content-length", "0"))
            if length < 0:
                response = JSONResponse({"detail": "Invalid content length"}, status_code=400)
            elif length > MAX_REQUEST_BODY_BYTES:
                response = JSONResponse({"detail": "Request too large"}, status_code=413)
        except ValueError:
            response = JSONResponse({"detail": "Invalid content length"}, status_code=400)
        if response is None and request.method not in {"GET", "HEAD"}:
            origin = request.headers.get("origin")
            if origin and urlsplit(origin).netloc != request.headers.get("host"):
                response = JSONResponse({"detail": "Cross-origin request denied"}, status_code=403)
        if response is None:
            response = await call_next(request)
        response.headers.update(SECURITY_HEADERS)
        if request.url.path.startswith("/api/") or response.status_code >= 400:
            response.headers["Cache-Control"] = "no-store"
        return response

    def authenticate(request: Request) -> dict:
        token = request.cookies.get("zdt_session", "")
        digest = hashlib.sha256(token.encode()).hexdigest()
        with store.connection() as db:
            row = db.execute("SELECT * FROM sessions WHERE token_hash=? AND expires_at>?",
                             (digest, now_utc().isoformat())).fetchone()
        if row is None:
            raise HTTPException(401, "Sign in to view the bot")
        if request.method not in {"GET", "HEAD"} and not hmac.compare_digest(
            row["csrf"], request.headers.get("x-csrf-token", "")
        ):
            raise HTTPException(403, "Invalid request token; reload and try again")
        return dict(row)

    def authenticate_heartbeat(request: Request):
        # This credential grants access to heartbeat only, never sessions or commands.
        authorization = request.headers.get("authorization", "")
        if monitor_digest and authorization.startswith("Bearer ") and hmac.compare_digest(
            hashlib.sha256(authorization[7:].encode()).digest(), monitor_digest
        ):
            return
        authenticate(request)

    @app.get("/healthz")
    def health():
        return {"api": "ok", "mode": "PAPER"}

    @app.post("/api/login")
    def login(body: Login, request: Request, response: Response):
        address = request.client.host if request.client else "unknown"
        now = time.monotonic()
        with attempts_lock:
            recent = [t for t in attempts.get(address, []) if now - t < 300]
            attempts[address] = recent
            attempts.move_to_end(address)
            if len(attempts) > 1024:
                attempts.popitem(last=False)
            if len(recent) >= 10:
                raise HTTPException(429, "Too many attempts; try again in five minutes")
            if not hmac.compare_digest(hashlib.sha256(body.password.encode()).digest(), expected_password):
                attempts[address].append(now)
                raise HTTPException(401, "Incorrect password")
            attempts.pop(address, None)
        token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        with store.connection() as db:
            db.execute("DELETE FROM sessions WHERE expires_at<?", (now_utc().isoformat(),))
            if db.execute("SELECT count(*) FROM sessions").fetchone()[0] >= 100:
                raise HTTPException(429, "Session limit reached")
            db.execute("INSERT INTO sessions VALUES(?,?,?)", (
                hashlib.sha256(token.encode()).hexdigest(), csrf,
                (now_utc() + timedelta(hours=12)).isoformat(),
            ))
        response.set_cookie("zdt_session", token, max_age=43200, httponly=True,
                            secure=secure, samesite="strict")
        return {"csrf": csrf}

    @app.get("/api/session")
    def session(auth=Depends(authenticate)):
        return {"csrf": auth["csrf"]}

    @app.post("/api/logout")
    def logout(response: Response, auth=Depends(authenticate)):
        with store.connection() as db:
            db.execute("DELETE FROM sessions WHERE token_hash=?", (auth["token_hash"],))
        response.delete_cookie("zdt_session")
        return {"ok": True}

    def snapshot():
        bundle = store.dashboard_bundle()
        state = bundle["state"]
        now = now_utc()
        try:
            study = shadow_status(store.directory)
        except Exception:
            # Optional experiment corruption must not hide the trading desk or controls.
            study = {"enabled": True, "status": "error", "stale": True}
        stale = state.heartbeat is None or (now - state.heartbeat).total_seconds() > 10
        allowed, reason = can_backtest(store, low_memory, state=state, at=now)
        quote_age = (now - state.position.last_quote_at).total_seconds() if (
            state.position and state.position.last_quote_at
        ) else None
        def market_snapshot(symbol, market):
            bar_age = max(0, (now - market.last_bar.available_at).total_seconds()) if market.last_bar else None
            live_age = (now-market.live_quote.timestamp).total_seconds() if market.live_quote else None
            live_fresh = live_age is not None and 0 <= live_age <= 15
            forming = market.forming_candle
            if (not live_fresh or forming is None
                or forming.timestamp != now.replace(second=0, microsecond=0)
                or (market.last_bar and forming.timestamp <= market.last_bar.timestamp)):
                forming = None
            return {
                "symbol": symbol,
                **{name: getattr(market, name) for name in ("market_connected", "market_error", "skip_reason")},
                "bars": [bar.model_dump(mode="json") for bar in market.bars],
                "indicator_points": [point.model_dump(mode="json") for point in market.indicator_points],
                "last_bar": market.last_bar.model_dump(mode="json") if market.last_bar else None,
                "bias": market.bias.model_dump(mode="json"),
                "live_quote": market.live_quote.model_dump(mode="json") if market.live_quote else None,
                "live_quote_error": market.live_quote_error,
                "live_quote_fresh": live_fresh, "live_quote_age_seconds": live_age,
                "forming_candle": forming.model_dump(mode="json") if forming else None,
                "entry_alignment": entry_alignment(market.bias, market.last_bar, state.settings).model_dump(mode="json"),
                "entry_research": market.entry_research.model_dump(mode="json") if market.entry_research else None,
                "market_bar_age_seconds": bar_age, "market_bar_stale": bar_age is None or bar_age > 90,
            }
        markets = {symbol: market_snapshot(symbol, state if symbol == state.settings.symbol
                                          else state.markets.get(symbol, MarketState()))
                   for symbol in state.settings.enabled_symbols}
        shared = state.model_dump(mode="json", exclude={"bars", "indicator_points", "markets"})
        return {**shared, **markets[state.settings.symbol], "markets": markets,
                "shadow_experiment": study,
                "equity": state.equity, "day_pnl": state.day_pnl,
                "unrealized": state.unrealized, "engine_stale": stale,
                "server_time": now.isoformat(), "backtest_allowed": allowed,
                "backtest_reason": reason, "position_quote_age_seconds": quote_age,
                "position_quote_stale": bool(state.position and (quote_age is None or quote_age >
                    state.position.settings.quote_max_age_seconds)),
                "commands": bundle["commands"],
                "activity_events": bundle["activity_events"],
                "operational_events": bundle["operational_events"],
                "trades": bundle["trades"], "jobs": bundle["jobs"]}

    @app.get("/api/status", dependencies=[Depends(authenticate)])
    def status():
        return snapshot()

    @app.get("/api/journal", dependencies=[Depends(authenticate)])
    def journal(limit: int = Query(50, ge=1, le=100), cursor: str | None = Query(None, max_length=2048)):
        try:
            return store.journal_page(limit=limit, cursor=cursor)
        except InvalidJournalCursor:
            raise HTTPException(400, "Invalid journal cursor; refresh the latest records") from None

    @app.get("/api/heartbeat", dependencies=[Depends(authenticate_heartbeat)])
    def heartbeat():
        # Read only operational fields. Never load chart arrays, research or journals.
        with store.connection() as db:
            row = db.execute("""SELECT
                json_extract(payload,'$.heartbeat') AS heartbeat,
                json_extract(payload,'$.paused') AS paused,
                json_extract(payload,'$.pause_reason') AS pause_reason,
                json_extract(payload,'$.connected') AS connected,
                json_extract(payload,'$.reconciled') AS reconciled,
                json_extract(payload,'$.error') AS error,
                json_extract(payload,'$.order.status') AS order_status,
                json_extract(payload,'$.position.closing_reason') AS closing_reason
                FROM state WHERE id=1""").fetchone()
        value = dict(row) if row else {"heartbeat": None, "paused": True,
            "pause_reason": "Waiting for the engine", "connected": False, "reconciled": False, "error": None}
        order_status = value.pop("order_status", None)
        closing_reason = value.pop("closing_reason", None)
        critical = None
        if order_status == "unknown":
            critical = "operation_unresolved"
        elif closing_reason and value["error"] and value["error"].endswith(
            ": awaiting fresh executable bid; position remains open"):
            critical = "action_data_unavailable"
        elif value["paused"] and value["pause_reason"] in {
            "Order rejected by broker; operator review required", "Closing order rejected; entries paused"
        }:
            critical = "critical_pause"
        for key in ("paused", "connected", "reconciled"):
            value[key] = bool(value[key])
        at = now_utc()
        stamp = datetime.fromisoformat(value["heartbeat"]) if value["heartbeat"] else None
        stale = stamp is None or stamp.utcoffset() is None or not 0 <= (at - stamp).total_seconds() <= 10
        return {**value, "engine_stale": stale, "server_time": at.isoformat(), "critical_condition": critical}

    @app.get("/api/events")
    async def events(request: Request, compact: bool = False, journal_delta: bool = False, auth=Depends(authenticate)):
        nonlocal sse_clients
        if sse_clients >= 8:
            raise HTTPException(429, "Too many dashboard connections")
        sse_clients += 1
        released = False

        def release():
            nonlocal sse_clients, released
            if not released:
                released = True
                sse_clients -= 1

        class ReservedStream(StreamingResponse):
            async def __call__(self, scope, receive, send):
                try:
                    await super().__call__(scope, receive, send)
                finally:
                    release()

        async def stream():
            series_cache = {}
            journal_cache = {} if journal_delta else None
            try:
                while not await request.is_disconnected():
                    try:
                        await asyncio.to_thread(authenticate, request)
                    except HTTPException:
                        yield "event: expired\ndata: {}\n\n"
                        break
                    payload = await asyncio.to_thread(snapshot)
                    if compact:
                        payload = compact_snapshot(payload, series_cache, journal_cache)
                    yield "data: " + json.dumps(payload, allow_nan=False, separators=(",", ":")) + "\n\n"
                    await asyncio.sleep(2)
            finally:
                release()

        try:
            return ReservedStream(stream(), media_type="text/event-stream",
                                  headers={"X-Accel-Buffering": "no"})
        except BaseException:
            release()
            raise

    @app.post("/api/commands", status_code=202, dependencies=[Depends(authenticate)])
    def command(body: CommandRequest):
        if body.kind not in {"pause", "resume", "flatten", "recover_unknown"}:
            raise HTTPException(422, "Unknown command")
        if (body.kind == "recover_unknown") != (body.client_id is not None):
            raise HTTPException(422, "Only order recovery requires a client_id")
        try:
            return store.command(str(body.id), body.kind,
                                 {"client_id": body.client_id} if body.client_id else {})
        except ValueError as error:
            raise HTTPException(409, str(error)) from error

    @app.get("/api/commands/{identifier}", dependencies=[Depends(authenticate)])
    def command_status(identifier: uuid.UUID):
        # Acknowledgments must remain addressable after leaving the compact stream window.
        with store.connection() as db:
            row = db.execute(
                "SELECT id,kind,status,result,created_at,updated_at FROM commands WHERE id=?",
                (str(identifier),),
            ).fetchone()
        if row is None:
            raise HTTPException(404, "Command not found; acknowledgment cannot be confirmed")
        return dict(row)

    @app.post("/api/commands/{identifier}/withdraw", dependencies=[Depends(authenticate)])
    def withdraw_command(identifier: uuid.UUID):
        identifier_text = str(identifier)
        query = "SELECT id,kind,status,result,created_at,updated_at FROM commands WHERE id=?"
        with store.connection() as db:
            # Serialize with submission: either preserve an accepted command or reserve
            # its identity as nonqueued, preventing a delayed original from applying.
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(query, (identifier_text,)).fetchone()
            if row is None:
                stamp = now_utc().isoformat()
                db.execute(
                    "INSERT INTO commands VALUES(?,?,'{}','rejected',?,?,?)",
                    (identifier_text, "withdrawn", "Withdrawn before submission; late requests are blocked",
                     stamp, stamp),
                )
                row = db.execute(query, (identifier_text,)).fetchone()
        return {**dict(row), "withdrawn": row["kind"] == "withdrawn"}

    @app.put("/api/settings", status_code=202, dependencies=[Depends(authenticate)])
    def settings(body: SettingsRequest):
        try:
            return store.command(str(body.id), "settings", {
                "expected_version": body.expected_version, "settings": body.settings.model_dump(),
            })
        except ValueError as error:
            raise HTTPException(409, str(error)) from error

    @app.get("/api/datasets", dependencies=[Depends(authenticate)])
    def datasets():
        root = directory / "datasets"
        root.mkdir(exist_ok=True)
        return {"datasets": sorted(p.name for p in root.iterdir()
                                   if p.is_file() and p.name.endswith((".jsonl", ".jsonl.gz")))}

    @app.post("/api/backtests", status_code=202, dependencies=[Depends(authenticate)])
    def backtest(body: BacktestRequest):
        allowed, reason = can_backtest(store, low_memory)
        if not allowed:
            raise HTTPException(409, reason)
        try:
            dataset_path(directory, body.dataset)
            return {"id": store.enqueue_job(body.dataset, body.settings.model_dump())}
        except ValueError as error:
            raise HTTPException(409, str(error)) from error

    @app.post("/api/backtests/{identifier}/cancel", dependencies=[Depends(authenticate)])
    def cancel_backtest(identifier: uuid.UUID):
        with store.connection() as db:
            updated = db.execute("UPDATE jobs SET status='canceled',updated_at=? "
                                 "WHERE id=? AND status='queued'",
                                 (now_utc().isoformat(), str(identifier))).rowcount
        if not updated:
            raise HTTPException(409, "Only queued backtests can be canceled")
        return {"status": "canceled"}

    @app.get("/api/activity", dependencies=[Depends(authenticate)])
    def activity():
        return store.recent("events")

    dist = frontend or Path(os.getenv("FRONTEND_DIR", "frontend/dist"))
    if (dist / "assets").is_dir():
        app.mount("/assets", StaticFiles(directory=dist / "assets"), name="assets")

    @app.get("/")
    def index():
        if not (dist / "index.html").is_file():
            raise HTTPException(503, "Build the dashboard with pnpm --dir frontend build")
        return FileResponse(dist / "index.html", headers={"Cache-Control": "no-cache"})

    return app
