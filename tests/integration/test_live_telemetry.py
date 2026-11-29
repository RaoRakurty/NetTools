"""Live Slice E checks: exporter against the running lab, Prometheus, Grafana.

Skipped explicitly (never mocked) when the lab, the compose stack or the
Grafana credentials are absent. Read-only: HTTP GETs/POST-queries and the
exporter's docker-exec reads; nothing on the lab is changed.

    NETOPS360_LAB_ENV=full uv run pytest tests/integration/test_live_telemetry.py
"""

from __future__ import annotations

import base64
import json
import os
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest
from prometheus_client.parser import text_string_to_metric_families

from lab_env import is_full_topology
from netops360.errors import NetOps360Error
from netops360.lab.generated import load_generated
from netops360.lab.lifecycle import Lab, clab_runner
from netops360.telemetry.exporter import ExporterConfig, build_exporter

from contract_fixtures import REPO_ROOT

pytestmark = [pytest.mark.integration, pytest.mark.requires_lab]

ENV = os.environ.get("NETOPS360_LAB_ENV", "full")
PROM = os.environ.get("NETOPS360_PROMETHEUS_URL", "http://127.0.0.1:9090")
GRAFANA = os.environ.get("NETOPS360_GRAFANA_URL", "http://127.0.0.1:3000")
DASHBOARD_UIDS = {
    "netops-overview",
    "netops-sonic-health",
    "netops-interfaces",
    "netops-bgp",
    "netops-automation",
}


def _get(url: str, headers: dict[str, str] | None = None, data: bytes | None = None) -> Any:
    req = urllib.request.Request(url, data=data, headers=headers or {})  # noqa: S310 (local)
    with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310 (local endpoints only)
        return json.loads(resp.read())


def _require(url: str) -> None:
    try:
        urllib.request.urlopen(url, timeout=3).close()  # noqa: S310 (local endpoints only)
    except (OSError, urllib.error.URLError) as exc:
        pytest.skip(f"{url} unreachable (compose stack not up?): {exc}")


@pytest.fixture(scope="module")
def live_metrics() -> dict[str, list[tuple[dict[str, str], float]]]:
    try:
        gen = load_generated(REPO_ROOT / "intent", REPO_ROOT / "artifacts" / "generated", ENV)
        _, missing = Lab(Path(REPO_ROOT), ENV, clab_runner).running_devices(sorted(gen.devices))
    except NetOps360Error as exc:
        pytest.skip(f"lab {ENV} unavailable: {exc}")
    if missing:
        pytest.skip(f"lab netops360-{ENV} not running (missing: {', '.join(missing)})")
    exp = build_exporter(
        ExporterConfig(
            env=ENV,
            intent_dir=REPO_ROOT / "intent",
            generated_dir=REPO_ROOT / "artifacts" / "generated",
            interval_s=15,
            listen_host="127.0.0.1",
            listen_port=9180,
        )
    )
    exp.poller.cycle()
    out: dict[str, list[tuple[dict[str, str], float]]] = {}
    for fam in text_string_to_metric_families(exp.metrics_text()):
        for s in fam.samples:
            out.setdefault(s.name, []).append((s.labels, s.value))
    return out


def test_exporter_polls_live_switches(
    live_metrics: dict[str, list[tuple[dict[str, str], float]]],
) -> None:
    up = {lbl["device"]: v for lbl, v in live_metrics["netops_device_up"]}
    if is_full_topology(ENV):
        assert set(up) == {"spine1", "spine2", "leaf1", "leaf2", "leaf3"}
    assert all(v == 1.0 for v in up.values()), up
    peers = live_metrics["netops_bgp_neighbor_up"]
    intended = [p for p in peers if p[0]["peer_device"] != "unexpected"]
    if is_full_topology(ENV):
        assert len(intended) == 12
    assert live_metrics["netops_interface_rx_bytes_total"]
    assert len(live_metrics["netops_telemetry_last_success_timestamp_seconds"]) == len(up)


def test_prometheus_scrapes_exporter() -> None:
    _require(f"{PROM}/-/healthy")
    targets = _get(f"{PROM}/api/v1/targets?state=active")["data"]["activeTargets"]
    health = {t["labels"]["job"]: t["health"] for t in targets}
    assert health.get("netops-exporter") == "up", health


def test_prometheus_query_returns_live_data() -> None:
    _require(f"{PROM}/-/healthy")
    q = urllib.request.quote("sum(netops_device_up)")
    res = _get(f"{PROM}/api/v1/query?query={q}")["data"]["result"]
    assert res, "no netops_device_up data in Prometheus"
    assert float(res[0]["value"][1]) >= 1


def _grafana_auth() -> dict[str, str]:
    env_file = REPO_ROOT / ".env"
    password = ""
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            if line.startswith("GRAFANA_ADMIN_PASSWORD="):
                password = line.split("=", 1)[1].strip()
    if not password:
        pytest.skip("GRAFANA_ADMIN_PASSWORD not in .env (run netops telemetry init-env)")
    token = base64.b64encode(f"admin:{password}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


def test_grafana_health_and_dashboards_provisioned() -> None:
    _require(f"{GRAFANA}/api/health")
    assert _get(f"{GRAFANA}/api/health")["database"] == "ok"
    auth = _grafana_auth()
    found = {d["uid"] for d in _get(f"{GRAFANA}/api/search?tag=netops360", auth)}
    assert found >= DASHBOARD_UIDS
    for uid in DASHBOARD_UIDS:
        dash = _get(f"{GRAFANA}/api/dashboards/uid/{uid}", auth)
        assert dash["meta"]["provisioned"] is True


def test_grafana_panel_query_returns_data() -> None:
    _require(f"{GRAFANA}/api/health")
    auth = {**_grafana_auth(), "Content-Type": "application/json"}
    body = {
        "from": "now-5m",
        "to": "now",
        "queries": [
            {
                "refId": "A",
                "datasource": {"type": "prometheus", "uid": "netops-prometheus"},
                "expr": 'sum(netops_bgp_neighbor_up{peer_device!="unexpected"})',
                "instant": True,
                "range": False,
            }
        ],
    }
    res = _get(f"{GRAFANA}/api/ds/query", auth, json.dumps(body).encode())
    values = res["results"]["A"]["frames"][0]["data"]["values"]
    assert values[1] and values[1][0] >= 1
