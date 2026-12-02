"""Read-only health reporter for an independent, hosted dead man's switch.

No broker credentials, dashboard session or trading commands belong in this process.
Only fixed reason codes leave the device; URLs and credentials are never logged.
"""
from __future__ import annotations

import json
import os
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import httpx

CRITICAL_CONDITIONS = frozenset({"operation_unresolved", "critical_pause", "action_data_unavailable"})
IMMEDIATE_CONDITIONS = frozenset({"operation_unresolved", "critical_pause"})


@dataclass(frozen=True)
class Config:
    api_url: str
    token: str
    ping_url: str
    state_path: Path

    def __post_init__(self):
        api, ping = httpx.URL(self.api_url), httpx.URL(self.ping_url)
        for url in (api, ping):
            if not url.host or url.userinfo or url.query or url.fragment:
                raise ValueError("Monitor URLs must not contain credentials, queries or fragments")
        if api.scheme != "https" and not (
            api.scheme == "http" and api.host in {"api", "localhost", "127.0.0.1", "::1"}
        ):
            raise ValueError("Remote monitor API requires HTTPS")
        if api.path not in {"", "/"}:
            raise ValueError("Monitor API URL must be an origin")
        if ping.scheme != "https" or ping.path in {"", "/"}:
            raise ValueError("Hosted watchdog requires a private HTTPS ping URL")
        if len(self.token) < 32:
            raise ValueError("Monitor token must contain at least 32 characters")

    @classmethod
    def from_env(cls):
        return cls(os.getenv("MONITOR_API_URL", "http://api:8080").rstrip("/"),
                   os.environ["MONITOR_TOKEN"], os.environ["MONITOR_PING_URL"].rstrip("/"),
                   Path(os.getenv("MONITOR_STATE_PATH", "/monitor/status.json")))


def read_json(client: httpx.Client, url: str, headers: dict | None = None) -> dict:
    with client.stream("GET", url, headers=headers) as response:
        response.raise_for_status()
        body = bytearray()
        for chunk in response.iter_bytes():
            body.extend(chunk)
            if len(body) > 16384:
                raise ValueError("Oversized health response")
    value = json.loads(body)
    if not isinstance(value, dict):
        raise ValueError("Invalid health response")
    return value


def check(client: httpx.Client, config: Config) -> str:
    try:
        health = read_json(client, config.api_url + "/healthz")
        if health != {"api": "ok", "mode": "PAPER"}:
            return "api_invalid_health"
    except (httpx.HTTPError, ValueError):
        return "api_unreachable"
    try:
        heartbeat = read_json(client, config.api_url + "/api/heartbeat",
                              {"Authorization": "Bearer " + config.token})
    except httpx.HTTPStatusError as exc:
        return "monitor_auth_failed" if exc.response.status_code in {401, 403} else "heartbeat_failed"
    except (httpx.HTTPError, ValueError):
        return "heartbeat_failed"
    try:
        stamp = datetime.fromisoformat(heartbeat["heartbeat"])
        age = (datetime.now(UTC) - stamp).total_seconds()
        if heartbeat["engine_stale"] is not False or not 0 <= age <= 30:
            return "engine_stale"
        critical = heartbeat.get("critical_condition")
        if critical is not None:
            if critical not in CRITICAL_CONDITIONS:
                return "heartbeat_invalid"
            return critical
        if heartbeat["connected"] is not True or heartbeat["reconciled"] is not True:
            return "engine_not_ready"
        if heartbeat["error"] is not None:
            return "engine_error"
    except (KeyError, TypeError, ValueError):
        return "heartbeat_invalid"
    return "healthy"


def load_failures(path: Path) -> int:
    try:
        count = json.loads(path.read_text())["consecutive_failures"]
        if type(count) is int and 0 <= count <= 3:
            return count
    except (OSError, KeyError, TypeError, ValueError):
        pass
    # Corrupt/missing state cannot manufacture a healthy ping; observations still run.
    return 0


def critical_streak(path: Path, reason: str) -> int:
    if reason not in CRITICAL_CONDITIONS:
        return 0
    try:
        previous = json.loads(path.read_text())
        age = (datetime.now(UTC)-datetime.fromisoformat(previous["checked_at"])).total_seconds()
        count = previous["critical_observations"]
        if (previous["critical_condition"] == reason and type(count) is int
            and 1 <= count <= 2 and 0 <= age <= 60):
            return min(2, count+1)
    except (OSError, KeyError, TypeError, ValueError):
        pass
    return 1


def cycle(client: httpx.Client, config: Config, failures: int) -> dict:
    reason = check(client, config)
    failures = 0 if reason == "healthy" else min(failures + 1, 3)
    observations = critical_streak(config.state_path, reason)
    report_failure = (reason in IMMEDIATE_CONDITIONS
        or (reason == "action_data_unavailable" and observations >= 2)
        or (reason not in CRITICAL_CONDITIONS and failures >= 3))
    delivery = "pending"
    if reason == "healthy" or report_failure:
        suffix = "" if reason == "healthy" else "/fail"
        try:
            # Fixed, non-sensitive codes only. The hosted provider deduplicates down/up alerts.
            with client.stream("POST", config.ping_url + suffix, content=reason.encode()) as response:
                response.raise_for_status()
            delivery = "delivered"
        except httpx.HTTPError:
            delivery = "failed"
    result = {"checked_at": datetime.now(UTC).isoformat(), "reason": reason,
              "consecutive_failures": failures, "watchdog_delivery": delivery,
              "critical_condition": reason if reason in CRITICAL_CONDITIONS else None,
              "critical_observations": observations}
    config.state_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = config.state_path.with_suffix(".tmp")
    temporary.write_text(json.dumps(result) + "\n")
    temporary.chmod(0o600)
    temporary.replace(config.state_path)
    return result


def main():
    os.umask(0o077)
    try:
        config = Config.from_env()
    except (KeyError, ValueError, httpx.InvalidURL):
        print("Monitor configuration invalid; check private environment", file=sys.stderr)
        return 2
    failures = load_failures(config.state_path)
    # Do not enable HTTPX request logging: ping URLs are bearer secrets.
    with httpx.Client(timeout=httpx.Timeout(3), follow_redirects=False, trust_env=False) as client:
        while True:
            started = time.monotonic()
            result = cycle(client, config, failures)
            failures = result["consecutive_failures"]
            print(json.dumps(result), flush=True)
            time.sleep(max(0, 30 - (time.monotonic() - started)))


if __name__ == "__main__":
    raise SystemExit(main())
