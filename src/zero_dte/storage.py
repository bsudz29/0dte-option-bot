from __future__ import annotations

import base64
import gzip
import json
import os
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path

from .models import EngineState, now_utc


def json_text(value: object) -> str:
    return json.dumps(value, separators=(",", ":"), allow_nan=False)


class InvalidJournalCursor(ValueError):
    pass


class EntryCommandPending(RuntimeError):
    """An operator command committed before a new buy intent could be claimed."""


class Store:
    """Short WAL transactions. Engine is the only writer of trading state."""

    def __init__(self, directory: str | Path):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.path = self.directory / "bot.sqlite3"
        with self.connection() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS state (
                    id INTEGER PRIMARY KEY CHECK(id=1), payload TEXT NOT NULL,
                    indicator TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS commands (
                    id TEXT PRIMARY KEY, kind TEXT NOT NULL, payload TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued', result TEXT,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY, kind TEXT NOT NULL, payload TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS trades (
                    id TEXT PRIMARY KEY, payload TEXT NOT NULL, created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY, dataset TEXT NOT NULL, settings TEXT NOT NULL,
                    status TEXT NOT NULL, result TEXT, created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sessions (
                    token_hash TEXT PRIMARY KEY, csrf TEXT NOT NULL, expires_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS events_created ON events(created_at);
            """)

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=5)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA busy_timeout=5000")
            with db:
                yield db
        finally:
            db.close()

    def load(self) -> tuple[EngineState, dict]:
        with self.connection() as db:
            row = db.execute("SELECT payload, indicator FROM state WHERE id=1").fetchone()
        if row is None:
            return EngineState(), {}
        return self._state(row["payload"]), json.loads(row["indicator"])

    def load_state(self) -> EngineState:
        """Load the ledger without decoding the separate indicator history."""
        with self.connection() as db:
            row = db.execute("SELECT payload FROM state WHERE id=1").fetchone()
        return self._state(row["payload"]) if row else EngineState()

    @staticmethod
    def _state(raw: str) -> EngineState:
        payload = json.loads(raw)
        if "entry_policy_version" not in payload:
            payload["entry_policy_version"] = 0
            # A pre-update position was entered with the original policy. Retain that audit fact.
            if payload.get("position"):
                payload["position"]["settings"].setdefault("require_alignment", False)
        return EngineState.model_validate(payload)

    def save(self, state: EngineState, indicator: dict | None = None, *, trade: dict | None = None):
        stamp = now_utc().isoformat()
        payload = state.model_dump_json()
        indicators = json_text(indicator) if indicator is not None else None
        with self.connection() as db:
            if state.order and state.order.side == "buy" and state.order.status == "intent":
                db.execute("BEGIN IMMEDIATE")
                row = db.execute("SELECT json_extract(payload,'$.order.client_id') FROM state WHERE id=1").fetchone()
                if (not row or row[0] != state.order.client_id) and db.execute(
                    "SELECT 1 FROM commands WHERE status='queued' LIMIT 1"
                ).fetchone():
                    raise EntryCommandPending("Operator command takes precedence over new entry")
            db.execute(
                "INSERT INTO state VALUES(1,?,?,?) ON CONFLICT(id) DO UPDATE SET "
                "payload=excluded.payload,indicator=coalesce(?,state.indicator),updated_at=excluded.updated_at",
                (payload, indicators if indicators is not None else "{}", stamp, indicators),
            )
            if trade:
                db.execute("INSERT OR IGNORE INTO trades VALUES(?,?,?)",
                           (trade["id"], json_text(trade), stamp))

    def event(self, kind: str, payload: dict, *, busy_timeout_ms: int = 5000):
        if not 0 <= busy_timeout_ms <= 5000:
            raise ValueError("Event busy timeout must be between 0 and 5000 milliseconds")
        with self.connection() as db:
            db.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
            db.execute("INSERT INTO events(kind,payload,created_at) VALUES(?,?,?)",
                       (kind, json_text(payload), now_utc().isoformat()))
            db.execute("DELETE FROM events WHERE id <= (SELECT max(id)-5000 FROM events)")

    def command(self, identifier: str, kind: str, payload: dict) -> dict:
        stamp = now_utc().isoformat()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute("SELECT * FROM commands WHERE id=?", (identifier,)).fetchone()
            if existing is not None:
                if existing["kind"] != kind or existing["payload"] != json_text(payload):
                    raise ValueError("Command identifier already belongs to a different request")
                return dict(existing)
            if (kind != "flatten" and db.execute(
                    "SELECT count(*) FROM commands WHERE status='queued'").fetchone()[0] >= 50):
                raise ValueError("Command queue full; check engine health")
            db.execute("INSERT OR IGNORE INTO commands VALUES(?,?,?,'queued',NULL,?,?)",
                       (identifier, kind, json_text(payload), stamp, stamp))
            row = db.execute("SELECT * FROM commands WHERE id=?", (identifier,)).fetchone()
            if row["kind"] != kind or row["payload"] != json_text(payload):
                raise ValueError("Command identifier already belongs to a different request")
        return dict(row)

    def queued(self) -> list[dict]:
        with self.connection() as db:
            return [dict(r) for r in db.execute(
                "SELECT * FROM commands WHERE status='queued' "
                "ORDER BY CASE WHEN kind='flatten' THEN 0 ELSE 1 END, created_at, rowid LIMIT 20"
            )]

    def has_pending_commands(self) -> bool:
        with self.connection() as db:
            return db.execute("SELECT 1 FROM commands WHERE status='queued' LIMIT 1").fetchone() is not None

    def resume_predates_flatten(self, identifier: str) -> bool:
        with self.connection() as db:
            row = db.execute("SELECT rowid FROM commands WHERE id=?", (identifier,)).fetchone()
            return bool(row and db.execute(
                "SELECT 1 FROM commands WHERE kind='flatten' AND rowid>? "
                "AND status IN ('queued','applied') LIMIT 1", (row[0],),
            ).fetchone())

    def acknowledge(self, identifier: str, result: str, *, rejected: bool = False):
        with self.connection() as db:
            db.execute("UPDATE commands SET status=?,result=?,updated_at=? WHERE id=?",
                       ("rejected" if rejected else "applied", result,
                        now_utc().isoformat(), identifier))

    def recent(self, table: str, limit: int = 100) -> list[dict]:
        if table not in {"commands", "events", "trades", "jobs"}:
            raise ValueError("Invalid table")
        with self.connection() as db:
            order = "id DESC" if table == "events" else "created_at DESC, rowid DESC"
            rows = db.execute(f"SELECT * FROM {table} ORDER BY {order} LIMIT ?",
                              (min(limit, 200),)).fetchall()
        return self._decode_rows(rows)

    @staticmethod
    def _decode_rows(rows) -> list[dict]:
        result = []
        for row in rows:
            item = dict(row)
            for field in ("payload", "settings", "result"):
                if item.get(field):
                    try:
                        item[field] = json.loads(item[field])
                    except json.JSONDecodeError:
                        pass
            result.append(item)
        return result

    def dashboard_bundle(self) -> dict:
        """One short WAL snapshot; decode and build responses after releasing it."""
        with self.connection() as db:
            db.execute("BEGIN")
            row = db.execute("SELECT payload FROM state WHERE id=1").fetchone()
            raw = {}
            for table, limit in [("commands", 12), ("trades", 100), ("jobs", 10)]:
                raw[table] = db.execute(f"SELECT * FROM {table} ORDER BY created_at DESC,rowid DESC LIMIT ?", (limit,)).fetchall()
            for key, comparison in [("activity_events", "IN"), ("operational_events", "NOT IN")]:
                raw[key] = db.execute(f"SELECT * FROM events WHERE kind {comparison} "
                    "('entry_decision','contract_evaluation') ORDER BY id DESC LIMIT 100").fetchall()
        return {"state": self._state(row["payload"]) if row else EngineState(),
                **{key: self._decode_rows(rows) for key, rows in raw.items()}}

    def diagnostic_history(self, *, operational: bool, limit: int = 100) -> list[dict]:
        comparison = "NOT IN" if operational else "IN"
        with self.connection() as db:
            rows = db.execute(
                f"SELECT * FROM events WHERE kind {comparison} "
                "('entry_decision','contract_evaluation') ORDER BY id DESC LIMIT ?",
                (min(limit, 100),),
            ).fetchall()
        return [{**dict(row), "payload": json.loads(row["payload"])} for row in rows]

    def journal_page(self, *, limit: int = 50, cursor: str | None = None) -> dict:
        """Read a bounded page from a fixed insertion snapshot, with stable tie ordering."""
        if not 1 <= limit <= 100:
            raise ValueError("Invalid journal page size")
        anchor, before = None, None
        if cursor is not None:
            try:
                if len(cursor) > 2048:
                    raise ValueError
                raw = json.loads(base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True))
                anchor, before = raw["anchor"], raw["before"]
                if (raw.get("v") != 1 or type(anchor) is not int or not 0 <= anchor <= 2**63 - 1
                    or (before is not None and (not isinstance(before, list) or len(before) != 2
                        or not all(isinstance(x, str) for x in before)
                        or not 0 < len(before[0]) <= 80 or not 0 < len(before[1]) <= 128))):
                    raise ValueError
            except (ValueError, TypeError, KeyError, UnicodeError):
                raise InvalidJournalCursor("Invalid journal cursor") from None
        with self.connection() as db:
            db.execute("BEGIN")
            if anchor is None:
                anchor = db.execute("SELECT coalesce(max(rowid),0) FROM trades").fetchone()[0]
            total = db.execute("SELECT count(*) FROM trades WHERE rowid<=?", (anchor,)).fetchone()[0]
            where, params = "rowid<=?", [anchor]
            if before:
                where += " AND (created_at,id)<(?,?)"
                params.extend(before)
            rows = db.execute(f"SELECT id,payload,created_at FROM trades WHERE {where} "
                              "ORDER BY created_at DESC,id DESC LIMIT ?", (*params, limit + 1)).fetchall()
        has_more, rows = len(rows) > limit, rows[:limit]
        def encode(before):
            value = {"v": 1, "anchor": anchor, "before": before}
            return base64.urlsafe_b64encode(json_text(value).encode()).decode().rstrip("=")

        current_cursor = encode(before)
        next_cursor = None
        if has_more:
            last = rows[-1]
            next_cursor = encode([last["created_at"], last["id"]])
        return {"items": [{**dict(row), "payload": json.loads(row["payload"])} for row in rows],
                "total": total, "cursor": current_cursor, "next_cursor": next_cursor, "limit": limit}

    def enqueue_job(self, dataset: str, settings: dict) -> str:
        identifier, stamp = str(uuid.uuid4()), now_utc().isoformat()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT count(*) FROM jobs WHERE status IN ('queued','running')").fetchone()[0]:
                raise ValueError("A backtest is already queued or running")
            db.execute("INSERT INTO jobs VALUES(?,?,?,'queued',NULL,?,?)",
                       (identifier, dataset, json_text(settings), stamp, stamp))
        return identifier

    def active_jobs(self) -> bool:
        with self.connection() as db:
            return bool(db.execute(
                "SELECT count(*) FROM jobs WHERE status IN ('queued','running')"
            ).fetchone()[0])

    def record(self, kind: str, payload: dict):
        folder = self.directory / "recordings"
        folder.mkdir(exist_ok=True)
        with gzip.open(folder / f"{now_utc().date().isoformat()}.jsonl.gz", "at") as stream:
            stream.write(json_text({"kind": kind, "recorded_at": now_utc().isoformat(),
                                    "payload": payload}) + "\n")

    def prune(self, retention_days: int = 14, max_bytes: int = 256 * 1024 * 1024):
        files = sorted((self.directory / "recordings").glob("*.jsonl.gz"))
        total = sum(p.stat().st_size for p in files)
        cutoff = (now_utc() - timedelta(days=retention_days)).timestamp()
        for path in files:
            size = path.stat().st_size
            if path.stat().st_mtime < cutoff or total > max_bytes:
                path.unlink()
                total -= size

    def backup(self, destination: Path):
        destination.parent.mkdir(parents=True, exist_ok=True)
        target = sqlite3.connect(destination)
        try:
            with target, self.connection() as source:
                source.backup(target)
        finally:
            target.close()
        os.chmod(destination, 0o600)
