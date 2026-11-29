"""Read-only health of the exporter and the monitoring stack (``netops telemetry status``).

Only HTTP GETs against loopback / telemetry-bridge endpoints; nothing is changed.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from prometheus_client.parser import text_string_to_metric_families

DEFAULT_ENDPOINTS = {
    "prometheus": "http://127.0.0.1:9090",
    "alertmanager": "http://127.0.0.1:9093",
    "grafana": "http://127.0.0.1:3000",
}

Fetch = Callable[[str, float], tuple[int, str]]


def http_get(url: str, timeout: float) -> tuple[int, str]:
    if not url.startswith(("http://127.", "http://172.31.")):
        raise ValueError(f"status only queries local endpoints, got {url!r}")
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:  # noqa: S310 (scheme checked)
            return int(resp.status), resp.read().decode(errors="replace")
    except urllib.error.HTTPError as exc:
        return int(exc.code), ""


@dataclass
class Check:
    name: str
    ok: bool
    detail: str
    data: dict[str, Any] = field(default_factory=dict)


def _guard(name: str, fn: Callable[[], Check]) -> Check:
    try:
        return fn()
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
        return Check(name, False, f"unreachable: {type(exc).__name__}: {exc}")


def check_exporter(url: str, fetch: Fetch = http_get, timeout: float = 5) -> Check:
    def run() -> Check:
        code, body = fetch(url, timeout)
        if code != 200:
            return Check("exporter", False, f"HTTP {code}")
        up: dict[str, float] = {}
        last: dict[str, float] = {}
        for fam in text_string_to_metric_families(body):
            for s in fam.samples:
                if s.name == "netops_device_up":
                    up[s.labels["device"]] = s.value
                elif s.name == "netops_telemetry_last_success_timestamp_seconds":
                    last[s.labels["device"]] = s.value
        n_up = sum(1 for v in up.values() if v == 1)
        ok = bool(up) and n_up == len(up)
        return Check(
            "exporter",
            ok,
            f"{n_up}/{len(up)} devices up",
            {"device_up": up, "last_success": last},
        )

    return _guard("exporter", run)


def check_prometheus(base: str, fetch: Fetch = http_get, timeout: float = 5) -> Check:
    def run() -> Check:
        code, _ = fetch(f"{base}/-/healthy", timeout)
        if code != 200:
            return Check("prometheus", False, f"/-/healthy HTTP {code}")
        _, body = fetch(f"{base}/api/v1/targets?state=active", timeout)
        targets = json.loads(body)["data"]["activeTargets"]
        health = {f"{t['labels']['job']}": t["health"] for t in targets}
        firing_body = fetch(f"{base}/api/v1/alerts", timeout)[1]
        alerts = json.loads(firing_body)["data"]["alerts"]
        firing = sorted({a["labels"]["alertname"] for a in alerts if a["state"] == "firing"})
        ok = bool(health) and all(h == "up" for h in health.values())
        return Check(
            "prometheus",
            ok,
            "targets " + ", ".join(f"{k}={v}" for k, v in sorted(health.items())),
            {"targets": health, "firing": firing},
        )

    return _guard("prometheus", run)


def check_simple(name: str, url: str, fetch: Fetch = http_get, timeout: float = 5) -> Check:
    def run() -> Check:
        code, body = fetch(url, timeout)
        return Check(name, code == 200, f"HTTP {code}", {"body": body[:200]})

    return _guard(name, run)


def stack_status(
    exporter_url: str, endpoints: dict[str, str] | None = None, fetch: Fetch = http_get
) -> list[Check]:
    ep = {**DEFAULT_ENDPOINTS, **(endpoints or {})}
    return [
        check_exporter(exporter_url, fetch),
        check_prometheus(ep["prometheus"], fetch),
        check_simple("alertmanager", f"{ep['alertmanager']}/-/healthy", fetch),
        check_simple("grafana", f"{ep['grafana']}/api/health", fetch),
    ]
