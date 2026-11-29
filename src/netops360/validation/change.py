"""Change validation: before/after fabric snapshots (spec "Validation framework -> Change").

A fabric snapshot captures, read-only: BGP peer states and negotiated hold
times, every expected route in all four forwarding views, interface states,
required services, the config-state digest per switch, host reachability and
the polling exporter's health. :func:`compare` reports every difference and
whether it is allowed (config digests may change only on the plan's changed
devices; hold times only where the plan resets sessions).
"""

from __future__ import annotations

import json
import re
import urllib.request
from typing import Any

from netops360.lab.generated import GeneratedEnv
from netops360.planning.snapshot import read_state
from netops360.scenarios.topology import all_host_pairs
from netops360.validation.live import (
    REQUIRED_SERVICES,
    ROUTE_VIEWS,
    CheckResult,
    LiveContext,
    observe_view,
    ping_pair,
)

UNCHANGED_KEYS = ("services", "bgp", "interfaces", "routes")
_METRIC_RE = re.compile(r"^(netops_[a-z_]+)\{([^}]*)\} ([0-9.eE+-]+)$")


def exporter_health(url: str | None, timeout_s: float = 5.0) -> dict[str, Any]:
    """Scrape the polling exporter once: device_up and config_drift per device."""
    if not url:
        return {"status": "not-configured"}
    if not url.startswith(("http://127.", "http://172.31.", "http://localhost")):
        return {"status": "refused", "reason": "exporter URL must be loopback/lab bridge"}
    try:
        with urllib.request.urlopen(url, timeout=timeout_s) as resp:  # noqa: S310 (checked)
            text = resp.read().decode()
    except OSError as exc:
        return {"status": "unreachable", "error": str(exc)}
    up: dict[str, float] = {}
    drift: dict[str, float] = {}
    for line in text.splitlines():
        m = _METRIC_RE.match(line)
        if not m:
            continue
        labels = dict(kv.split("=", 1) for kv in m.group(2).split(",") if "=" in kv)
        dev = labels.get("device", "").strip('"')
        if m.group(1) == "netops_device_up":
            up[dev] = float(m.group(3))
        elif m.group(1) == "netops_config_drift":
            drift[f"{dev}/{labels.get('scope', '').strip(chr(34))}"] = float(m.group(3))
    return {"status": "ok", "device_up": up, "config_drift": drift}


def fabric_snapshot(ctx: LiveContext, exporter_url: str | None = None) -> dict[str, Any]:
    gen: GeneratedEnv = ctx.gen
    switches: dict[str, Any] = {}
    for name, c in sorted(ctx.switches.items()):
        svc = c.services()
        neighbors = c.bgp_neighbors()
        row: dict[str, Any] = {
            "services": {s: svc.get(s, "ABSENT") for s in REQUIRED_SERVICES},
            "bgp": {ip: n.state for ip, n in sorted(neighbors.items())},
            "bgp_hold_ms": {ip: n.hold_ms for ip, n in sorted(neighbors.items())},
            "interfaces": {
                i.port: c.port_oper_status(i.port) for i in gen.devices[name].interfaces
            },
            "config_digest": read_state(c).digest(gen),
        }
        prefixes = [r["prefix"] for r in gen.expectations["routes"].get(name, [])]
        if prefixes:
            row["routes"] = {v: observe_view(c, v, prefixes) for v in ROUTE_VIEWS}
        switches[name] = row
    reach = {}
    for src, dst in all_host_pairs(gen):
        reach[f"{src}->{dst}"] = ping_pair(ctx, src, dst, attempts=3).passed
    return {"switches": switches, "reachability": reach, "telemetry": exporter_health(exporter_url)}


def compare(
    before: dict[str, Any],
    after: dict[str, Any],
    *,
    config_may_change: set[str],
    hold_may_change: set[str],
    unchanged_keys: tuple[str, ...] = UNCHANGED_KEYS,
) -> list[CheckResult]:
    """``unchanged_keys``: state that must be identical before/after. A remediation
    starts from a degraded fabric, so it compares only ``services`` here and proves
    BGP/interfaces/routes against intent with the full suite instead."""
    out: list[CheckResult] = []
    for name in sorted(set(before["switches"]) | set(after["switches"])):
        b, a = before["switches"].get(name, {}), after["switches"].get(name, {})
        for key in unchanged_keys:
            same = b.get(key) == a.get(key)
            out.append(
                CheckResult(
                    f"change-{key}-unchanged",
                    name,
                    same,
                    {} if same else {"before": b.get(key), "after": a.get(key)},
                )
            )
        established = all(s == "Established" for s in a.get("bgp", {}).values())
        out.append(CheckResult("change-bgp-established-after", name, established, a.get("bgp", {})))
        hold_same = b.get("bgp_hold_ms") == a.get("bgp_hold_ms")
        out.append(
            CheckResult(
                "change-bgp-hold",
                name,
                hold_same or name in hold_may_change,
                {
                    "before": b.get("bgp_hold_ms"),
                    "after": a.get("bgp_hold_ms"),
                    "change_allowed": name in hold_may_change,
                },
            )
        )
        cfg_same = b.get("config_digest") == a.get("config_digest")
        out.append(
            CheckResult(
                "change-config-scope",
                name,
                cfg_same or name in config_may_change,
                {
                    "before": b.get("config_digest"),
                    "after": a.get("config_digest"),
                    "change_allowed": name in config_may_change,
                },
            )
        )
    reach_ok = all(after["reachability"].values()) and set(after["reachability"]) == set(
        before["reachability"]
    )
    out.append(CheckResult("change-reachability", "fabric", reach_ok, after["reachability"]))
    tel = after.get("telemetry", {})
    tel_ok = tel.get("status") in ("ok", "not-configured") and all(
        v == 1.0 for v in tel.get("device_up", {}).values()
    )
    out.append(CheckResult("change-telemetry-exporter", "fabric", tel_ok, tel))
    return out


def dumps(snapshot: dict[str, Any]) -> str:
    return json.dumps(snapshot, sort_keys=True, indent=1)
