"""Operator-run, broker-flat memory-controller maintenance for Raspberry Pi OS.

Run prepare as the normal Docker operator; apply/reboot require sudo. No passwords
are accepted by this script. Finish verifies the running cgroups before restoring
the prior entry-pause state. Nothing starts a study or changes trading settings.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATE = ROOT / "backups/host-memory.json"
BOOT = Path("/boot/firmware/cmdline.txt")
LIMITS = {"api": 160 * 1024**2, "engine": 224 * 1024**2, "monitor": 64 * 1024**2}


def run(*args, code=None):
    result = subprocess.run(args, input=code, capture_output=True, text=True, timeout=120)
    if result.returncode:
        raise RuntimeError(f"{args[0]} failed; inspect locally without sharing secrets")
    return result.stdout.strip()


def write(path, value):
    previous = path.stat() if path.exists() else None
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, indent=2) + "\n")
    temporary.chmod(0o600)
    if previous and os.geteuid() == 0:
        os.chown(temporary, previous.st_uid, previous.st_gid)
    temporary.replace(path)


def execute(service, code):
    return json.loads(run("docker", "compose", "exec", "-T", service, "python", "-", code=code))


GATE = '''
import asyncio,json,os,sqlite3
from zero_dte.broker import AlpacaPaperBroker
async def main():
    broker=AlpacaPaperBroker(os.environ['ALPACA_API_KEY'],os.environ['ALPACA_SECRET_KEY'])
    try:
        positions=await broker.positions();orders=await broker.open_orders()
        clock=await broker.client.get('/v2/clock');clock.raise_for_status()
        closed=clock.json().get('is_open') is False
    finally:await broker.close()
    with sqlite3.connect('file:/data/bot.sqlite3?mode=ro',uri=True) as db:
        s=json.loads(db.execute('SELECT payload FROM state WHERE id=1').fetchone()[0])
        queued=db.execute("SELECT count(*) FROM commands WHERE status='queued'").fetchone()[0]
        last=db.execute('SELECT coalesce(max(rowid),0) FROM commands').fetchone()[0]
        jobs=db.execute("SELECT count(*) FROM jobs WHERE status IN ('queued','running')").fetchone()[0]
    print(json.dumps({'broker_flat':not positions and not orders,'market_closed':closed,
        'ledger_flat':not s.get('position') and not s.get('order'),'queued':queued,'last':last,'jobs':jobs,
        'state':{k:s.get(k) for k in ['paused','heartbeat','connected','reconciled','error','settings',
        'settings_revision','config_version','realized','session_date','day_start_realized']}}))
asyncio.run(main())
'''


def gate(service="engine", *, paused=None, watermark=None, fresh=True):
    report = execute(service, GATE)
    assert report["market_closed"], "Use an off-hours maintenance window"
    assert report["broker_flat"] and report["ledger_flat"], "Exposure exists; leave engine managing it"
    assert report["queued"] == 0 and report["jobs"] == 0, "Operator commands/research jobs pending"
    state = report["state"]
    if fresh:
        age = (datetime.now(UTC) - datetime.fromisoformat(state["heartbeat"])).total_seconds()
        assert 0 <= age <= 15 and state["connected"] and state["reconciled"] and not state["error"], "Engine not ready"
    if paused is not None:
        assert state["paused"] is paused, "Pause state changed"
    if watermark is not None:
        assert report["last"] == watermark, "New operator command; do not automatically restore entries"
    return report


def memory_cmdline(original):
    lines = original.splitlines()
    assert len(lines) == 1 and lines[0].strip(), "Boot cmdline must contain exactly one nonempty line"
    tokens = lines[0].split()
    assert any(t.startswith("root=") for t in tokens), "Expected root parameter missing"
    assert not any(t.startswith(("cgroup_enable=", "cgroup_disable=")) for t in tokens), "Existing cgroup overrides require review"
    return lines[0].rstrip() + " cgroup_enable=memory\n"


def acknowledge(identifier):
    for _ in range(40):
        with sqlite3.connect(ROOT / "data/bot.sqlite3") as db:
            row = db.execute("SELECT status FROM commands WHERE id=?", (identifier,)).fetchone()
        if row and row[0] != "queued":
            assert row[0] == "applied", "Engine rejected maintenance command"
            return
        time.sleep(.5)
    raise RuntimeError("Command not acknowledged; do not submit a second ID")


def prepare():
    assert os.geteuid() != 0, "Run prepare as the normal Docker operator"
    assert not STATE.exists(), "Existing maintenance state requires inspection"
    before = gate()
    original = BOOT.read_text()
    memory_cmdline(original)
    kernel = run("uname", "-r")
    assert "rpt-rpi" in kernel and "CONFIG_MEMCG=y" in Path("/boot/config-" + kernel).read_text()
    assert "memory" not in Path("/sys/fs/cgroup/cgroup.controllers").read_text().split(), "Memory controller already enabled"
    STATE.parent.mkdir(mode=0o700, exist_ok=True)
    meta = {"stage": "preparing", "pre_state": before["state"], "kernel": kernel,
            "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
            "boot_sha256": hashlib.sha256(original.encode()).hexdigest(),
            "prepared_at": datetime.now(UTC).isoformat(), "pause_id": str(uuid.uuid4())}
    write(STATE, meta)
    if not before["state"]["paused"]:
        identifier = meta["pause_id"]
        code = f"import json; from zero_dte.storage import Store; print(json.dumps(Store('/data').command({identifier!r},'pause',{{}})))"
        execute("engine", code)
        acknowledge(identifier)
    current = gate(paused=True)
    meta.update(stage="prepared", watermark=current["last"])
    # A rollback aid only. Never restore over later commands, fills or accounting changes.
    source = sqlite3.connect(ROOT / "data/bot.sqlite3")
    target = sqlite3.connect(STATE.with_suffix(".sqlite3"))
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()
    write(STATE, meta)
    print("Prepared: entries paused and acknowledged; broker/ledger flat; settings saved.")


def apply(meta, console_available):
    assert os.geteuid() == 0, "Use sudo for apply"
    assert console_available, "Physical recovery access must be available for this maintenance"
    assert meta["stage"] == "prepared"
    gate(paused=True, watermark=meta["watermark"])
    original = BOOT.read_text()
    assert hashlib.sha256(original.encode()).hexdigest() == meta["boot_sha256"], "Boot file changed"
    replacement = memory_cmdline(original)
    backup = BOOT.with_name("cmdline.before-bot-memory.txt")
    assert not backup.exists(), "Existing boot backup requires inspection"
    shutil.copy2(BOOT, backup)
    # Save the exact bytes before modifying the single boot argument.
    assert backup.read_bytes() == BOOT.read_bytes()
    temporary = BOOT.with_suffix(".bot-memory.tmp")
    temporary.write_text(replacement)
    temporary.replace(BOOT)
    os.sync()
    meta.update(stage="configured", boot_backup=str(backup),
                configured_sha256=hashlib.sha256(BOOT.read_bytes()).hexdigest())
    write(STATE, meta)
    print("Configured cgroup_enable=memory. Exact boot backup saved. Reboot still required.")


def reboot(meta):
    assert os.geteuid() == 0 and meta["stage"] == "configured", "Use sudo after apply"
    assert hashlib.sha256(BOOT.read_bytes()).hexdigest() == meta["configured_sha256"], "Boot file changed"
    gate(paused=True, watermark=meta["watermark"])
    run("docker", "compose", "stop", "engine")
    gate("api", fresh=False, paused=True, watermark=meta["watermark"])
    meta["stage"] = "reboot_requested"
    write(STATE, meta)
    os.sync()
    run("systemctl", "reboot")


def limits_need_recreation(containers):
    assert {"api", "engine"} <= containers.keys(), "Required trading services missing"
    assert containers.keys() <= LIMITS.keys(), "Unexpected service in maintenance scope"
    for service, obj in containers.items():
        expected = LIMITS[service]
        actual = obj["HostConfig"]["Memory"]
        assert actual in {0, expected}, f"{service} unexpected configured limit; review Compose configuration"
    return any(obj["HostConfig"]["Memory"] == 0 for obj in containers.values())


def finish(meta):
    assert meta["stage"] == "reboot_requested"
    assert Path("/proc/sys/kernel/random/boot_id").read_text().strip() != meta["boot_id"], "Pi has not rebooted"
    info = json.loads(run("docker", "info", "--format", "{{json .}}"))
    assert info["MemoryLimit"] and info["SwapLimit"], "Docker memory/swap controllers unavailable"
    # Reboot deliberately stopped the engine. With unless-stopped it stays stopped
    # across daemon restart; use the API for fresh broker evidence before activation.
    report = gate("api", fresh=False, paused=True, watermark=meta["watermark"])
    for key in ["settings", "settings_revision", "config_version", "realized", "session_date", "day_start_realized"]:
        assert report["state"][key] == meta["pre_state"][key], f"{key} changed; review before resuming"
    containers = {}
    for service in LIMITS:
        flags = ("--all",) if service != "monitor" else ()
        cid = run("docker", "compose", "--profile", "monitoring", "ps", *flags, "-q", service)
        if service == "monitor" and not cid:
            continue
        containers[service] = json.loads(run("docker", "inspect", cid))[0]
    # Docker discarded the requested limits when these containers were created without
    # controller support. A host reboot alone does not put them back in HostConfig.
    if limits_need_recreation(containers) or any(
        not containers[service]["State"]["Running"] for service in ("api", "engine")
    ):
        assert not meta.get("containers_recreated"), "Already activated containers; inspect startup/limits before retrying"
        run("docker", "compose", "--profile", "monitoring", "up", "-d", "--no-deps",
            "--no-build", "--force-recreate", *containers)
        meta["containers_recreated"] = True
        write(STATE, meta)
        print("Applied configured limits to new containers. Entries remain paused. Wait for health/reconciliation, then run finish again.")
        return
    gate(paused=True, watermark=meta["watermark"])
    limits = {}
    for service, obj in containers.items():
        expected = LIMITS[service]
        assert obj["State"]["Running"], f"{service} stopped during verification"
        if service != "monitor":
            assert obj["State"]["Health"]["Status"] == "healthy", f"{service} not healthy"
        relative = Path("/proc", str(obj["State"]["Pid"]), "cgroup").read_text().strip().split("::", 1)[1]
        assert ".." not in Path(relative).parts
        cgroup = Path("/sys/fs/cgroup") / relative.lstrip("/")
        actual = (cgroup / "memory.max").read_text().strip()
        swap = (cgroup / "memory.swap.max").read_text().strip()
        assert actual == str(expected), f"{service} actual memory limit differs"
        assert swap != "max", f"{service} swap unbounded"
        limits[service] = {"memory_max": actual, "swap_max": swap}
    if not meta["pre_state"]["paused"]:
        # Check the watermark and insert Resume in one transaction, preserving any newer pause.
        identifier = str(uuid.uuid4())
        meta["resume_id"] = identifier
        write(STATE, meta)
        code = f'''
import json,sqlite3
from datetime import datetime,UTC
with sqlite3.connect('/data/bot.sqlite3',timeout=5) as db:
    db.execute('BEGIN IMMEDIATE')
    assert db.execute('SELECT coalesce(max(rowid),0) FROM commands').fetchone()[0]=={meta['watermark']}
    s=json.loads(db.execute('SELECT payload FROM state WHERE id=1').fetchone()[0])
    assert s['paused'] and not s.get('order') and not s.get('position') and s['connected'] and s['reconciled']
    stamp=datetime.now(UTC).isoformat()
    db.execute("INSERT INTO commands VALUES(?, 'resume', '{{}}', 'queued', NULL, ?, ?)",({identifier!r},stamp,stamp))
print(json.dumps({{'queued':True}}))
'''
        execute("engine", code)
        acknowledge(identifier)
        gate(paused=False, watermark=meta["watermark"] + 1)
    meta.update(stage="verified", limits=limits, finished_at=datetime.now(UTC).isoformat())
    write(STATE, meta)
    print(json.dumps({"stage": "verified", "limits": limits, "paused": meta["pre_state"]["paused"]}))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=["prepare", "apply", "reboot", "finish"])
    parser.add_argument("--console-available", action="store_true")
    args = parser.parse_args()
    os.chdir(ROOT)
    os.umask(0o077)
    if args.phase == "prepare":
        prepare()
    else:
        meta = json.loads(STATE.read_text())
        if args.phase == "apply":
            apply(meta, args.console_available)
        elif args.phase == "reboot":
            reboot(meta)
        else:
            finish(meta)


if __name__ == "__main__":
    main()
