"""Slice G diagnosis: one test per cause (pure classify + observe on the simulated
fabric) and the remediation allowlist / refusal policy."""

from __future__ import annotations

import pytest

from netops360.incidents.diagnosis import (
    MAX_FRR_DELTA_LINES,
    IncidentContext,
    classify,
    involved_devices,
    observe,
)
from netops360.incidents.models import Cause
from netops360.remediation.actions import (
    ALLOWLIST,
    REFUSED,
    RemediationRefusedError,
    check_allowed,
)

from job_fixtures import sim_clients
from sim_fabric import SimFabric

pytestmark = [pytest.mark.unit, pytest.mark.offline]

LINK = "spine1-leaf1"


def ctx(
    alerts: tuple[str, ...] = ("NetOpsBgpNeighborDown",),
    link: str | None = LINK,
    devices: tuple[str, ...] = ("leaf1", "spine1"),
    kind: str = "link",
    maintenance: tuple[dict[str, object], ...] = (),
) -> IncidentContext:
    return IncidentContext("i" * 32, kind, link, devices, alerts, maintenance)


def diagnose(fab: SimFabric, c: IncidentContext):  # type: ignore[no-untyped-def]
    gen = fab.gen
    obs = observe(gen, sim_clients(fab), involved_devices(gen, c))
    return classify(gen, c, obs)


@pytest.fixture
def fab() -> SimFabric:
    return SimFabric(deployed=True)


def test_healthy_fabric_is_unknown(fab: SimFabric) -> None:
    d = diagnose(fab, ctx())
    assert d.cause is Cause.UNKNOWN and d.action is None and d.refusal


def test_port_admin_down_is_config_drift_restore_port(fab: SimFabric) -> None:
    fab.devices["leaf1"].config_db["PORT"]["Ethernet0"]["admin_status"] = "down"
    fab.refresh()
    d = diagnose(fab, ctx(("NetOpsInterfaceDownUnexpected", "NetOpsBgpNeighborDown")))
    assert d.cause is Cause.CONFIG_DRIFT
    assert (d.action, d.target_device) == ("restore-port-admin-state", "leaf1")
    assert d.params["ports"] == ["Ethernet0"]
    assert d.params["patch"] == [
        {"op": "replace", "path": "/PORT/Ethernet0/admin_status", "value": "up"}
    ]


def test_owned_frr_drift_is_reapply(fab: SimFabric) -> None:
    dev = fab.devices["leaf1"]
    dev.apply_delta("ip prefix-list HOST_SUBNETS seq 99 permit 192.0.2.0/24\n")
    d = diagnose(fab, ctx(("NetOpsConfigDrift",), link=None, devices=("leaf1",), kind="device"))
    assert d.cause is Cause.CONFIG_DRIFT and d.action == "reapply-owned-frr"
    assert d.params["frr_delta"] == ["no ip prefix-list HOST_SUBNETS seq 99 permit 192.0.2.0/24"]


def test_drift_outside_allowlisted_scope_is_refused(fab: SimFabric) -> None:
    fab.devices["leaf1"].config_db["INTERFACE"]["Ethernet0|10.0.0.1/31"] = {"x": "y"}
    fab.devices["leaf1"].config_db["INTERFACE"].pop("Ethernet0|10.0.0.1/31")
    fab.devices["leaf1"].config_db["INTERFACE"]["Ethernet0|10.9.9.9/31"] = {}
    d = diagnose(fab, ctx())
    assert d.cause is Cause.CONFIG_DRIFT and d.action is None and "allowlisted" in str(d.refusal)


def test_drift_on_two_devices_is_refused(fab: SimFabric) -> None:
    fab.devices["leaf1"].config_db["PORT"]["Ethernet0"]["admin_status"] = "down"
    fab.devices["spine1"].config_db["PORT"]["Ethernet0"]["admin_status"] = "down"
    fab.refresh()
    d = diagnose(fab, ctx())
    assert d.cause is Cause.CONFIG_DRIFT and d.action is None and "more than one" in str(d.refusal)


def test_carrier_loss_with_admin_up_is_link_failure(fab: SimFabric) -> None:
    fab.devices["leaf1"].oper_down.add("Ethernet0")
    fab.refresh()
    d = diagnose(fab, ctx(("NetOpsInterfaceDownUnexpected", "NetOpsBgpNeighborDown")))
    assert d.cause is Cause.LINK_FAILURE and d.action is None
    assert sorted(d.params["oper_down"]) == ["leaf1:Ethernet0", "spine1:Ethernet0"]


def test_session_down_with_link_up_is_protocol_failure(fab: SimFabric) -> None:
    fab.protocol_down("leaf1", "spine1")
    d = diagnose(fab, ctx())
    assert d.cause is Cause.PROTOCOL_FAILURE and d.action == "reset-bgp-session"
    assert d.target_device == "leaf1" and d.params["peer_ip"] == "10.0.0.0"


def test_protocol_failure_without_redundancy_is_refused(fab: SimFabric) -> None:
    fab.protocol_down("leaf1", "spine1")
    fab.protocol_down("leaf1", "spine2")
    d = diagnose(fab, ctx())
    assert d.cause is Cause.PROTOCOL_FAILURE and d.action is None
    assert "redundancy" in str(d.refusal)


def test_unreachable_device(fab: SimFabric) -> None:
    fab.devices["leaf1"].unreachable = True
    d = diagnose(fab, ctx(("NetOpsDeviceUnreachable",), link=None, devices=("leaf1",)))
    assert d.cause is Cause.DEVICE_UNREACHABLE and d.action is None


def test_telemetry_only_alerts(fab: SimFabric) -> None:
    c = ctx(("NetOpsTelemetryStale",), link=None, devices=("leaf2",), kind="telemetry")
    assert diagnose(fab, c).cause is Cause.TELEMETRY_LOSS


def test_maintenance_wins_over_everything(fab: SimFabric) -> None:
    fab.devices["leaf1"].config_db["PORT"]["Ethernet0"]["admin_status"] = "down"
    c = ctx(maintenance=({"window_id": "w1", "devices": ["leaf1"]},))
    d = diagnose(fab, c)
    assert d.cause is Cause.MAINTENANCE and d.action is None


def test_unmapped_alert_is_unknown(fab: SimFabric) -> None:
    c = ctx(("Weird",), link=None, devices=(), kind="unknown")
    assert diagnose(fab, c).cause is Cause.UNKNOWN


def test_oversized_frr_delta_is_refused(fab: SimFabric) -> None:
    dev = fab.devices["leaf1"]
    lines = "".join(
        f"ip prefix-list JUNK seq {i} permit 192.0.2.{i}/32\n"
        for i in range(1, MAX_FRR_DELTA_LINES + 3)
    )
    dev.apply_delta(lines)
    d = diagnose(fab, ctx(("NetOpsConfigDrift",), link=None, devices=("leaf1",), kind="device"))
    assert d.cause is Cause.CONFIG_DRIFT and d.action is None and "bounded" in str(d.refusal)


# ------------------------------------------------------------------ allowlist


@pytest.mark.parametrize("cause", sorted(REFUSED))
def test_refused_causes_never_get_an_action(cause: Cause) -> None:
    for action in [None, *ALLOWLIST]:
        with pytest.raises(RemediationRefusedError):
            check_allowed(cause, action, None)


def test_allowlist_matches_causes() -> None:
    assert check_allowed(Cause.CONFIG_DRIFT, "restore-port-admin-state", None).risk == "low"
    assert check_allowed(Cause.PROTOCOL_FAILURE, "reset-bgp-session", None).operation == (
        "bgp-session-recover"
    )
    with pytest.raises(RemediationRefusedError):
        check_allowed(Cause.CONFIG_DRIFT, "reset-bgp-session", None)  # wrong cause
    with pytest.raises(RemediationRefusedError):
        check_allowed(Cause.CONFIG_DRIFT, "reboot-device", None)  # not allowlisted
    with pytest.raises(RemediationRefusedError):
        check_allowed(Cause.CONFIG_DRIFT, None, "drift outside scope")
    for spec in ALLOWLIST.values():
        assert spec.preconditions and spec.postconditions and spec.blast_radius
