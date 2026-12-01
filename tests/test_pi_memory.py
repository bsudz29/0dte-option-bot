import importlib.util
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("pi_memory", Path(__file__).parents[1] / "scripts/pi-memory.py")
assert spec and spec.loader
maintenance = importlib.util.module_from_spec(spec)
spec.loader.exec_module(maintenance)


def test_memory_boot_edit_preserves_root_and_adds_only_supported_parameter():
    original = "console=serial0,115200 root=PARTUUID=test-02 rootfstype=ext4 rootwait\n"
    result = maintenance.memory_cmdline(original)
    assert result == original.rstrip() + " cgroup_enable=memory\n"
    assert len(result.splitlines()) == 1


@pytest.mark.parametrize("original", [
    "", "root=PARTUUID=test\nrootwait\n", "console=tty1\n",
    "root=PARTUUID=test cgroup_disable=memory\n",
    "root=PARTUUID=test cgroup_enable=memory\n",
])
def test_refuses_ambiguous_existing_boot_configuration(original):
    with pytest.raises(AssertionError):
        maintenance.memory_cmdline(original)


@pytest.mark.parametrize(("field", "value"), [
    ("broker_flat", False), ("ledger_flat", False), ("market_closed", False),
    ("queued", 1), ("jobs", 1), ("last", 99),
])
def test_maintenance_refuses_exposure_open_market_or_new_operator_actions(monkeypatch, field, value):
    from zero_dte.models import now_utc
    report = {"broker_flat": True, "ledger_flat": True, "market_closed": True,
              "queued": 0, "jobs": 0, "last": 52,
              "state": {"paused": True, "heartbeat": now_utc().isoformat(),
                        "connected": True, "reconciled": True, "error": None}, field: value}
    monkeypatch.setattr(maintenance, "execute", lambda *args: report)
    with pytest.raises(AssertionError):
        maintenance.gate(paused=True, watermark=52)


def test_boot_apply_requires_physical_recovery_confirmation(monkeypatch):
    monkeypatch.setattr(maintenance.os, "geteuid", lambda: 0)
    with pytest.raises(AssertionError, match="Physical recovery"):
        maintenance.apply({"stage": "prepared"}, False)


def test_zero_limits_discarded_by_docker_require_container_recreation():
    containers = {service: {"HostConfig": {"Memory": 0}} for service in maintenance.LIMITS}
    assert maintenance.limits_need_recreation(containers)
    for service, limit in maintenance.LIMITS.items():
        containers[service]["HostConfig"]["Memory"] = limit
    assert not maintenance.limits_need_recreation(containers)
    containers["engine"]["HostConfig"]["Memory"] = 999
    with pytest.raises(AssertionError, match="unexpected configured limit"):
        maintenance.limits_need_recreation(containers)


def test_optional_monitor_limit_is_reapplied_without_requiring_it_to_exist():
    containers = {service: {"HostConfig": {"Memory": limit}}
                  for service, limit in maintenance.LIMITS.items() if service != "monitor"}
    assert not maintenance.limits_need_recreation(containers)
    containers["monitor"] = {"HostConfig": {"Memory": 0}}
    assert maintenance.limits_need_recreation(containers)
    containers["monitor"]["HostConfig"]["Memory"] = maintenance.LIMITS["monitor"]
    assert not maintenance.limits_need_recreation(containers)
