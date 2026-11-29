"""Static checks of the monitoring stack files (compose, Prometheus, Alertmanager, Grafana)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from netops360.telemetry.dashboards import render_dashboards

from contract_fixtures import REPO_ROOT

pytestmark = [pytest.mark.unit, pytest.mark.offline]

COMPOSE = yaml.safe_load((REPO_ROOT / "compose.yml").read_text())
RULES = yaml.safe_load((REPO_ROOT / "telemetry/prometheus/rules/netops.yml").read_text())
DASH_DIR = REPO_ROOT / "grafana" / "dashboards"
EXPECTED_UIDS = {
    "netops-overview": "Network Operations Overview",
    "netops-sonic-health": "SONiC Device Health",
    "netops-interfaces": "Interface Analytics",
    "netops-bgp": "BGP and Routing",
    "netops-automation": "Automation Operations",
}


# --------------------------------------------------------------------------- compose (T8)


def test_compose_has_no_docker_socket_or_privileges() -> None:
    raw = (REPO_ROOT / "compose.yml").read_text()
    assert "docker.sock" not in raw
    assert COMPOSE["name"] == "netops360-telemetry"
    for name, svc in COMPOSE["services"].items():
        assert not svc.get("privileged"), name
        assert svc.get("network_mode") != "host", name
        assert svc.get("cap_drop") == ["ALL"], name
        assert svc.get("read_only") is True, name
        assert "no-new-privileges:true" in svc.get("security_opt", []), name
        assert "healthcheck" in svc, name
        assert not str(svc.get("user", "")).startswith("0"), name
        assert not str(svc.get("user", "")).endswith(":0"), f"{name} runs with gid 0"
        assert svc.get("mem_limit"), f"{name} has no memory limit"
        assert int(svc.get("pids_limit", 0)) > 0, f"{name} has no pid limit"
        assert "@sha256:" in svc["image"], f"{name} image not pinned by digest"
        for port in svc.get("ports", []):
            assert str(port).startswith("127.0.0.1:"), f"{name} publishes {port} beyond loopback"
        for vol in svc.get("volumes", []):
            assert "/var/run" not in str(vol), name


def test_compose_network_is_fixed_project_subnet() -> None:
    net = COMPOSE["networks"]["telemetry"]
    cfg = net["ipam"]["config"][0]
    assert cfg == {"subnet": "172.31.250.0/24", "gateway": "172.31.250.1"}


def test_env_example_has_names_only() -> None:
    for line in (REPO_ROOT / ".env.example").read_text().splitlines():
        if line.strip() and not line.startswith("#"):
            key, _, value = line.partition("=")
            assert key.isupper() and value == "", line


# --------------------------------------------------------------------------- rules


def _alerts() -> dict[str, dict[str, Any]]:
    return {r["alert"]: r for g in RULES["groups"] for r in g["rules"] if "alert" in r}


def test_spec_alerts_exist_with_for_and_severity() -> None:
    alerts = _alerts()
    required = {
        "NetOpsDeviceUnreachable",
        "NetOpsBgpNeighborDown",
        "NetOpsInterfaceDownUnexpected",
        "NetOpsInterfaceErrors",
        "NetOpsSonicServiceDown",
        "NetOpsTelemetryStale",
        "NetOpsConfigDrift",
        "NetOpsValidationFailure",
        "NetOpsJobStuck",
        "NetOpsRecoveryRequired",
    }
    assert required <= set(alerts)
    for name, rule in alerts.items():
        if name == "Watchdog":  # dead man's switch: always firing, severity none
            assert rule["expr"] == "vector(1)" and rule["labels"]["severity"] == "none"
            continue
        assert "for" in rule, name
        assert rule["labels"]["severity"] in {"critical", "warning"}, name
    # Slice D made the job alerts real: no pending markers remain.
    assert all("pending_implementation" not in r["labels"] for r in alerts.values())


def test_stale_rule_survives_exporter_outage() -> None:
    expr = _alerts()["NetOpsTelemetryStale"]["expr"]
    assert "max_over_time(netops_telemetry_last_success_timestamp_seconds" in expr


def test_alertmanager_grouping_and_inhibition() -> None:
    am = yaml.safe_load((REPO_ROOT / "telemetry/alertmanager/alertmanager.yml").read_text())
    assert am["route"]["group_by"] == ["alertname", "device"]
    inhibit = am["inhibit_rules"][0]
    assert inhibit["source_matchers"] == ["alertname = NetOpsDeviceUnreachable"]
    assert inhibit["equal"] == ["device"]
    for target in (
        "NetOpsBgpNeighborDown",
        "NetOpsInterfaceDownUnexpected",
        "NetOpsSonicServiceDown",
    ):
        assert target in inhibit["target_matchers"][0]
    hook = am["receivers"][0]["webhook_configs"][0]
    assert hook["url"].endswith("/api/v1/alerts/webhook")
    assert "credentials_file" in hook["http_config"]["authorization"]


# --------------------------------------------------------------------------- dashboards


def test_dashboards_committed_match_generator() -> None:
    rendered = render_dashboards()
    assert {Path(n).stem for n in rendered} == set(EXPECTED_UIDS)
    for name, content in rendered.items():
        assert (DASH_DIR / name).read_text() == content, (
            f"{name} stale: run netops telemetry dashboards"
        )


def _panels() -> list[tuple[str, dict[str, Any]]]:
    out = []
    for path in sorted(DASH_DIR.glob("*.json")):
        doc = json.loads(path.read_text())
        assert EXPECTED_UIDS[doc["uid"]] == doc["title"]
        out += [(doc["uid"], p) for p in doc["panels"]]
    return out


def test_dashboards_show_gaps_and_no_data_honestly() -> None:
    for uid, p in _panels():
        if p["type"] == "text":
            continue
        defaults = p["fieldConfig"]["defaults"]
        assert defaults.get("noValue"), (uid, p["title"])
        if p["type"] in ("timeseries", "state-timeline"):
            assert defaults["custom"]["spanNulls"] is False, (uid, p["title"])
        for t in p["targets"]:
            assert t["datasource"]["uid"] == "netops-prometheus"
            if "or vector(0)" in t["expr"]:
                pytest.fail(f"{uid}/{p['title']}: 'or vector(0)' hides missing data")


def test_datasource_uid_is_stable() -> None:
    ds = yaml.safe_load((REPO_ROOT / "grafana/provisioning/datasources/prometheus.yml").read_text())
    assert ds["datasources"][0]["uid"] == "netops-prometheus"


def test_hardening_alerts_and_meta_routing() -> None:
    alerts = _alerts()
    assert {
        "NetOpsWorkerDown",
        "NetOpsJobStoreDown",
        "NetOpsWebhookRejectionsHigh",
        "NetOpsIncidentOpenTooLong",
        "Watchdog",
    } <= set(alerts)
    # an intentionally stopped, idle worker must not page: gated on expected/crash
    expr = alerts["NetOpsWorkerDown"]["expr"]
    assert "netops_worker_expected == 1" in expr
    assert "3 * netops_worker_heartbeat_interval_seconds" in expr
    assert alerts["NetOpsWorkerDown"]["labels"]["severity"] == "warning"
    am = yaml.safe_load((REPO_ROOT / "telemetry/alertmanager/alertmanager.yml").read_text())
    routes = {tuple(r["matchers"]): r["receiver"] for r in am["route"]["routes"]}
    assert routes[("alertname = Watchdog",)] == "null"
    assert routes[("alertname = NetOpsIncidentOpenTooLong",)] == "operator-attention"
    null = next(r for r in am["receivers"] if r["name"] == "null")
    assert set(null) == {"name"}  # no integration: never reaches the incident webhook
