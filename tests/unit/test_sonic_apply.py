"""Write-path semantics with MockTransport: no-op, warning, RECOVERY_REQUIRED, readiness."""

from __future__ import annotations

import copy
import json
from typing import Any

import pytest

from netops360.errors import CapabilityError, ReadinessError, RecoveryRequiredError
from netops360.sonic.apply import (
    APPLIED,
    APPLIED_WITH_WARNING,
    NOOP,
    apply_config_db,
    apply_frr,
    normalize_switch_type,
    start_bgpd,
)
from netops360.sonic.client import SonicClient
from netops360.transports.mock import MockTransport

from contract_fixtures import GENERATED_MINIMAL, candidate_frr_as_of_capture, fixture_text

pytestmark = [pytest.mark.unit, pytest.mark.offline]

CFG = ("sonic-cfggen", "-d", "--print-data")
RUNCFG = ("vtysh", "-c", "show running-config")


def _running() -> dict[str, Any]:
    data: dict[str, Any] = json.loads(fixture_text("config_db.leaf1.json"))
    return data


def _candidate() -> dict[str, Any]:
    data: dict[str, Any] = json.loads(
        (GENERATED_MINIMAL / "sonic" / "leaf1" / "config_db.base.json").read_text()
    )
    return data


def _fresh() -> dict[str, Any]:
    fresh = copy.deepcopy(_running())
    del fresh["INTERFACE"], fresh["LOOPBACK_INTERFACE"]
    return fresh


def _apply_calls(m: MockTransport, verb: str) -> list[tuple[str, ...]]:
    return [c for c, _ in m.calls if c[:2] == ("config", verb) and "-d" not in c]


def test_config_db_noop_when_diff_empty() -> None:
    m = MockTransport("leaf1", {CFG: (0, json.dumps(_running()))})
    out = apply_config_db(SonicClient(m), _candidate(), "run1")
    assert out.status == NOOP and out.detail["patch"] == []
    assert not _apply_calls(m, "apply-patch")


def test_config_db_rc2_but_postconditions_met_is_warning() -> None:
    m = MockTransport("leaf1", {CFG: [(0, json.dumps(_fresh())), (0, json.dumps(_running()))]})
    m.add(("config", "apply-patch", "-d", "/tmp/netops360/configdb-run1.json"), (0, "dry ok"))
    m.add(("config", "checkpoint", "netops360-pre-run1"), (0, "Checkpoint created"))
    m.add(("config", "apply-patch", "/tmp/netops360/configdb-run1.json"), (2, "", "verifying"))
    out = apply_config_db(SonicClient(m), _candidate(), "run1")
    assert out.status == APPLIED_WITH_WARNING
    assert "rc=2" in out.warnings[0]
    assert out.detail["checkpoint"] == "netops360-pre-run1"
    staged = next(s for c, s in m.calls if c[0] == "tee")
    assert staged is not None and json.loads(staged)[0]["path"] == "/LOOPBACK_INTERFACE"


def test_config_db_postconditions_unmet_is_recovery_required_and_not_retried() -> None:
    m = MockTransport("leaf1", {CFG: (0, json.dumps(_fresh()))})  # never changes
    m.add(("config", "apply-patch", "-d", "/tmp/netops360/configdb-r2.json"), (0, ""))
    m.add(("config", "checkpoint", "netops360-pre-r2"), (0, ""))
    m.add(("config", "apply-patch", "/tmp/netops360/configdb-r2.json"), (0, "applied"))
    with pytest.raises(RecoveryRequiredError):
        apply_config_db(SonicClient(m), _candidate(), "r2")
    assert len(_apply_calls(m, "apply-patch")) == 1


def test_config_db_dry_run_failure_writes_nothing() -> None:
    from netops360.errors import CommandError

    m = MockTransport("leaf1", {CFG: (0, json.dumps(_fresh()))})
    m.add(("config", "apply-patch", "-d", "/tmp/netops360/configdb-r3.json"), (1, "", "yang"))
    with pytest.raises(CommandError):
        apply_config_db(SonicClient(m), _candidate(), "r3")
    assert not _apply_calls(m, "apply-patch")
    assert not _apply_calls(m, "checkpoint")


def test_normalize_skipped_when_field_absent() -> None:
    m = MockTransport("leaf1", {CFG: (0, json.dumps(_running()))})
    assert normalize_switch_type(SonicClient(m), "r").status == NOOP


def test_normalize_removes_switch_type() -> None:
    before = _running()
    before["DEVICE_METADATA"]["localhost"]["switch_type"] = "switch"
    m = MockTransport("leaf1", {CFG: [(0, json.dumps(before)), (0, json.dumps(_running()))]})
    argv = (
        "config",
        "apply-patch",
        "-i",
        "/DEVICE_METADATA/localhost/switch_type",
        "/tmp/netops360/normalize-r.json",
    )
    m.add(argv, (0, "Patch applied successfully."))
    out = normalize_switch_type(SonicClient(m), "r")
    assert out.status == APPLIED and out.detail["removed_value"] == "switch"


def test_frr_noop_and_apply() -> None:
    cand = candidate_frr_as_of_capture("leaf1")
    running = fixture_text("frr_running_config.leaf1.txt")
    m = MockTransport("leaf1", {RUNCFG: (0, running)})
    assert apply_frr(SonicClient(m), cand, "r").status == NOOP

    drifted = running.replace("  maximum-paths 8\n", "")
    m2 = MockTransport("leaf1", {RUNCFG: [(0, drifted), (0, running)]})
    m2.add(("vtysh", "-f", "/tmp/netops360/frr-delta-r.conf"), (0, "done"))
    out = apply_frr(SonicClient(m2), cand, "r")
    assert out.status == APPLIED
    assert "  maximum-paths 8" in out.detail["delta"]

    m3 = MockTransport("leaf1", {RUNCFG: (0, drifted)})
    m3.add(("vtysh", "-f", "/tmp/netops360/frr-delta-r.conf"), (0, "done"))
    with pytest.raises(RecoveryRequiredError):
        apply_frr(SonicClient(m3), cand, "r")


def test_invalid_run_id_rejected() -> None:
    m = MockTransport("leaf1", {CFG: (0, json.dumps(_fresh()))})
    with pytest.raises(ValueError):
        apply_config_db(SonicClient(m), _candidate(), "../evil")


STATUS = ("supervisorctl", "status")


def _sup(bgpd: str) -> tuple[int, str]:
    text = fixture_text("supervisorctl_status.leaf1.txt")
    lines = [
        f"bgpd                             {bgpd}" if ln.startswith("bgpd ") else ln
        for ln in text.splitlines()
    ]
    return (3, "\n".join(lines) + "\n")


def test_start_bgpd() -> None:
    m = MockTransport("leaf1", {STATUS: [_sup("STOPPED   Not started"), _sup("RUNNING   pid 1")]})
    m.add(("supervisorctl", "start", "bgpd"), (0, "bgpd: started"))
    assert start_bgpd(SonicClient(m), sleep=lambda _: None).status == APPLIED
    m2 = MockTransport("leaf1", {STATUS: _sup("RUNNING   pid 1")})
    assert start_bgpd(SonicClient(m2), sleep=lambda _: None).status == NOOP
    m3 = MockTransport("leaf1", {STATUS: _sup("FATAL     Exited too quickly")})
    m3.add(("supervisorctl", "start", "bgpd"), (1, "ERROR"))
    with pytest.raises(ReadinessError):
        start_bgpd(SonicClient(m3), sleep=lambda _: None, attempts=2)


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, s: float) -> None:
        self.sleeps.append(s)
        self.now += s


FEATURE_ARGV = ("sonic-cfggen", "-d", "--var-json", "FEATURE")
TEAMD_TEMPLATE = (
    "{% if not DEVICE_RUNTIME_METADATA['ETHERNET_PORTS_PRESENT'] %}disabled"
    "{% else %}enabled{% endif %}"
)


def _ready_mock(
    port_keys: str, init_done: str, features: dict[str, Any] | None = None
) -> MockTransport:
    m = MockTransport("leaf1", {STATUS: (3, fixture_text("supervisorctl_status.leaf1.txt"))})
    m.add(("redis-cli", "-n", "4", "KEYS", "PORT|*"), (0, port_keys))
    m.add(("redis-cli", "-n", "0", "KEYS", "PORT_TABLE:PortInitDone"), (0, init_done))
    m.add(FEATURE_ARGV, (0, json.dumps(features or {"teamd": {"state": "enabled"}})))
    return m


def test_readiness_waits_for_feature_templates_to_render() -> None:
    """Fresh sonic-vm boot (redeploy-node leaf3, 2026-11-30): a templated FEATURE
    state is rendered moments later, so saving before that fails persist."""
    m = _ready_mock(
        "PORT|Ethernet0\n", "PORT_TABLE:PortInitDone\n",
        {"teamd": {"state": TEAMD_TEMPLATE}, "bgp": {"state": "enabled"}},
    )  # fmt: skip
    state = SonicClient(m).readiness(["Ethernet0"])
    assert not state["ready"]
    assert state["features_unrendered"] == ["teamd"]


def test_readiness_ready_once_features_rendered() -> None:
    m = _ready_mock("PORT|Ethernet0\n", "PORT_TABLE:PortInitDone\n")
    state = SonicClient(m).readiness(["Ethernet0"])
    assert state["ready"] and state["features_unrendered"] == []


def test_wait_ready_settles_after_gate() -> None:
    clock = FakeClock()
    m = _ready_mock("PORT|Ethernet0\nPORT|Ethernet8\n", "PORT_TABLE:PortInitDone\n")
    c = SonicClient(m, sleep=clock.sleep, clock=clock)
    state = c.wait_ready(["Ethernet0", "Ethernet8"], settle_s=10)
    assert state["ready"] and clock.sleeps == [10]


def test_wait_ready_times_out_without_port_init_done() -> None:
    clock = FakeClock()
    m = _ready_mock("PORT|Ethernet0\nPORT|Ethernet8\n", "\n")
    c = SonicClient(m, sleep=clock.sleep, clock=clock)
    with pytest.raises(ReadinessError, match="port_init_done"):
        c.wait_ready(["Ethernet0"], timeout_s=9, interval_s=3)


def test_verify_identity_fails_closed() -> None:
    other = fixture_text("sonic_version.yml").replace("1290417", "1290000")
    m = MockTransport("leaf1", {("cat", "/etc/sonic/sonic_version.yml"): (0, other)})
    with pytest.raises(CapabilityError, match="pinned"):
        SonicClient(m).verify_identity()


SAVED_CFG = ("cat", "/etc/sonic/config_db.json")
SAVED_FRR = ("cat", "/etc/frr/frr.conf")
DIGESTS = ("sha256sum", "/etc/sonic/config_db.json", "/etc/frr/frr.conf")


def _persist_mock(saved_frr: list[tuple[int, str]]) -> MockTransport:
    running_cfg = json.dumps(_running())
    m = MockTransport(
        "leaf1",
        {
            CFG: (0, running_cfg),
            SAVED_CFG: (0, running_cfg),
            RUNCFG: (0, fixture_text("frr_running_config.leaf1.txt")),
            DIGESTS: (0, fixture_text("sha256sum.leaf1.txt")),
        },
    )
    m.add(SAVED_FRR, saved_frr)  # type: ignore[arg-type]
    m.add(("vtysh", "-c", "write memory"), (0, "[OK]"))
    return m


def test_persist_noop_when_already_saved() -> None:
    from netops360.sonic.apply import persist

    m = _persist_mock([(0, fixture_text("frr_running_config.leaf1.txt"))])
    out = persist(SonicClient(m))
    assert out.status == NOOP
    assert not any(
        c[:2] in (("config", "save"), ("vtysh", "-c")) and "write" in " ".join(c)
        for c, _ in m.calls
    )


def test_persist_writes_missing_frr_conf() -> None:
    from netops360.sonic.apply import persist

    m = _persist_mock(
        [
            (1, "", "cat: /etc/frr/frr.conf: No such file"),
            (0, fixture_text("frr_running_config.leaf1.txt")),
        ]
    )
    out = persist(SonicClient(m))
    assert out.status == APPLIED
    assert (("vtysh", "-c", "write memory"), None) in m.calls
    assert not any(c[:2] == ("config", "save") for c, _ in m.calls)
