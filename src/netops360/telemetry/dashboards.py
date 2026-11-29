"""Grafana dashboards as code (rendered to grafana/dashboards/*.json, stable UIDs).

Honesty rules applied to every panel:

* time series never connect across gaps (``spanNulls: false``), so a polling
  outage shows as a gap rather than a flat line;
* stat panels show ``NO DATA`` instead of a default value, and queries never
  use ``or vector(0)`` on exporter metrics (that would turn an outage into a
  healthy-looking zero); the only exception is ``ALERTS``, which Prometheus
  itself produces;
* freshness panels use ``time() - max_over_time(last_success[1h])`` so the age
  keeps growing while the exporter is down, with yellow/red thresholds at
  3x/4x the 15 s polling interval.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

DS = {"type": "prometheus", "uid": "netops-prometheus"}
STALE_WARN_S = 45
STALE_CRIT_S = 60
AGE_EXPR = "time() - max_over_time(netops_telemetry_last_success_timestamp_seconds{%s}[1h])"
NO_DATA = "NO DATA"

Json = dict[str, Any]


def _thresholds(*steps: tuple[float | None, str]) -> Json:
    return {"mode": "absolute", "steps": [{"color": c, "value": v} for v, c in steps]}


GOOD_ZERO = _thresholds((None, "green"), (1, "red"))
AGE_THRESHOLDS = _thresholds((None, "green"), (STALE_WARN_S, "yellow"), (STALE_CRIT_S, "red"))
UP_MAPPINGS = [
    {
        "type": "value",
        "options": {
            "0": {"text": "DOWN", "color": "red", "index": 0},
            "1": {"text": "UP", "color": "green", "index": 1},
        },
    }
]


def target(expr: str, legend: str = "", *, instant: bool = False, table: bool = False) -> Json:
    t: Json = {"datasource": DS, "expr": expr, "legendFormat": legend or "__auto"}
    if instant:
        t["instant"] = True
        t["range"] = False
    if table:
        t["format"] = "table"
    return t


@dataclass
class Builder:
    uid: str
    title: str
    description: str
    tags: list[str]
    variables: list[Json] = field(default_factory=list)
    panels: list[Json] = field(default_factory=list)
    _x: int = 0
    _y: int = 0
    _row_h: int = 0

    def _place(self, w: int, h: int) -> Json:
        if self._x + w > 24:
            self._x, self._y, self._row_h = 0, self._y + self._row_h, 0
        pos = {"x": self._x, "y": self._y, "w": w, "h": h}
        self._x += w
        self._row_h = max(self._row_h, h)
        return pos

    def newline(self) -> None:
        if self._x:
            self._x, self._y, self._row_h = 0, self._y + self._row_h, 0

    def _add(self, panel: Json, w: int, h: int) -> None:
        panel["id"] = len(self.panels) + 1
        panel["gridPos"] = self._place(w, h)
        panel["datasource"] = DS
        self.panels.append(panel)

    def stat(
        self,
        title: str,
        expr: str,
        *,
        desc: str,
        unit: str = "none",
        thresholds: Json = GOOD_ZERO,
        no_value: str = NO_DATA,
        w: int = 4,
        h: int = 4,
    ) -> None:
        self._add(
            {
                "type": "stat",
                "title": title,
                "description": desc,
                "targets": [target(expr, instant=True)],
                "fieldConfig": {
                    "defaults": {
                        "unit": unit,
                        "noValue": no_value,
                        "thresholds": thresholds,
                        "color": {"mode": "thresholds"},
                    },
                    "overrides": [],
                },
                "options": {
                    "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
                    "colorMode": "background",
                    "graphMode": "none",
                    "textMode": "value",
                },
            },
            w,
            h,
        )

    def timeseries(
        self,
        title: str,
        targets: list[Json],
        *,
        desc: str,
        unit: str = "none",
        thresholds: Json | None = None,
        stack: bool = False,
        no_value: str = NO_DATA,
        w: int = 12,
        h: int = 8,
    ) -> None:
        custom: Json = {
            "drawStyle": "line",
            "lineWidth": 1,
            "fillOpacity": 10,
            "showPoints": "never",
            "spanNulls": False,
            "stacking": {"mode": "normal" if stack else "none", "group": "A"},
        }
        if thresholds is not None:
            custom["thresholdsStyle"] = {"mode": "line"}
        self._add(
            {
                "type": "timeseries",
                "title": title,
                "description": desc,
                "targets": targets,
                "fieldConfig": {
                    "defaults": {
                        "unit": unit,
                        "noValue": no_value,
                        "custom": custom,
                        "thresholds": thresholds or _thresholds((None, "green")),
                        "color": {"mode": "palette-classic"},
                    },
                    "overrides": [],
                },
                "options": {
                    "legend": {"displayMode": "table", "placement": "right", "calcs": ["last"]},
                    "tooltip": {"mode": "multi", "sort": "none"},
                },
            },
            w,
            h,
        )

    def state_timeline(
        self, title: str, expr: str, legend: str, *, desc: str, w: int = 12, h: int = 8
    ) -> None:
        self._add(
            {
                "type": "state-timeline",
                "title": title,
                "description": desc,
                "targets": [target(expr, legend)],
                "fieldConfig": {
                    "defaults": {
                        "noValue": NO_DATA,
                        "mappings": UP_MAPPINGS,
                        "thresholds": _thresholds((None, "red"), (1, "green")),
                        "color": {"mode": "thresholds"},
                        "custom": {"fillOpacity": 80, "lineWidth": 0, "spanNulls": False},
                    },
                    "overrides": [],
                },
                "options": {
                    "showValue": "never",
                    "mergeValues": True,
                    "alignValue": "left",
                    "rowHeight": 0.9,
                    "legend": {"showLegend": False, "displayMode": "list", "placement": "bottom"},
                },
            },
            w,
            h,
        )

    def table(
        self,
        title: str,
        expr: str,
        *,
        desc: str,
        mappings: list[Json] | None = None,
        exclude: tuple[str, ...] = ("Time", "__name__", "job", "instance", "environment"),
        w: int = 12,
        h: int = 8,
    ) -> None:
        self._add(
            {
                "type": "table",
                "title": title,
                "description": desc,
                "targets": [target(expr, instant=True, table=True)],
                "fieldConfig": {
                    "defaults": {
                        "noValue": NO_DATA,
                        "mappings": mappings or [],
                        "thresholds": _thresholds((None, "red"), (1, "green")),
                        "custom": {"cellOptions": {"type": "color-text"}},
                    },
                    "overrides": [],
                },
                "options": {"showHeader": True, "cellHeight": "sm"},
                "transformations": [
                    {
                        "id": "organize",
                        "options": {"excludeByName": dict.fromkeys(exclude, True)},
                    }
                ],
            },
            w,
            h,
        )

    def text(self, title: str, content: str, *, w: int = 24, h: int = 3) -> None:
        self._add(
            {
                "type": "text",
                "title": title,
                "options": {"mode": "markdown", "content": content},
            },
            w,
            h,
        )

    def render(self) -> str:
        doc: Json = {
            "uid": self.uid,
            "title": self.title,
            "description": self.description,
            "tags": ["netops360", *self.tags],
            "editable": False,
            "graphTooltip": 1,
            "schemaVersion": 39,
            "version": 1,
            "refresh": "15s",
            "time": {"from": "now-1h", "to": "now"},
            "timezone": "utc",
            "templating": {"list": self.variables},
            "annotations": {"list": []},
            "links": [
                {
                    "type": "dashboards",
                    "tags": ["netops360"],
                    "asDropdown": True,
                    "title": "NetOps360",
                }
            ],
            "panels": self.panels,
        }
        return json.dumps(doc, indent=2, sort_keys=True) + "\n"


def _var(name: str, query: str, label: str) -> Json:
    return {
        "name": name,
        "label": label,
        "type": "query",
        "datasource": DS,
        "query": {"query": query, "refId": f"var-{name}"},
        "definition": query,
        "refresh": 2,
        "includeAll": True,
        "multi": True,
        "allValue": ".*",
        "current": {"selected": True, "text": ["All"], "value": ["$__all"]},
        "sort": 1,
    }


DEVICE_VAR = _var("device", "label_values(netops_device_up, device)", "Device")
DEV = 'device=~"$device"'


def overview() -> Builder:
    b = Builder(
        "netops-overview",
        "Network Operations Overview",
        "Fabric-wide health from the NetOps360 polling exporter (community SONiC sonic-vs lab).",
        ["overview"],
    )
    b.stat(
        "Devices down",
        "sum(1 - netops_device_up)",
        desc="Switches that failed the last poll. NO DATA = exporter not scraped.",
    )
    b.stat(
        "BGP sessions down",
        'sum(1 - netops_bgp_neighbor_up{peer_device!="unexpected"})',
        desc="Intended device-side BGP sessions not Established (full lab: 12 views).",
    )
    b.stat(
        "Interfaces down vs intent",
        "sum(1 - netops_interface_oper_up)",
        desc="Intent ports whose APPL_DB oper_status is not up.",
    )
    b.stat(
        "Failing validation checks",
        "sum(1 - netops_validation_success)",
        desc="Continuous read-only checks (services, interfaces, bgp, routes) failing.",
    )
    b.stat(
        "Config drift",
        "sum(netops_config_drift)",
        desc="Devices x scopes (config_db, frr) where running differs from intent.",
    )
    b.stat(
        "Oldest telemetry",
        f"max({AGE_EXPR % ''})",
        desc=f"Age of the oldest device's last complete poll. Yellow > {STALE_WARN_S}s, "
        f"red > {STALE_CRIT_S}s (stale).",
        unit="s",
        thresholds=AGE_THRESHOLDS,
    )
    b.state_timeline(
        "Device reachability",
        "netops_device_up",
        "{{device}}",
        desc="Gaps mean the exporter was not scraped (no data), not 'up'.",
    )
    b.timeseries(
        "Telemetry age per device",
        [target(AGE_EXPR % "", "{{device}}")],
        desc="Keeps growing while the exporter or a device is not delivering.",
        unit="s",
        thresholds=AGE_THRESHOLDS,
    )
    b.timeseries(
        "Established BGP neighbors",
        [target("netops_bgp_established_neighbors", "{{device}}")],
        desc="Per switch: spines expect 3, leaves 2.",
    )
    b.table(
        "Firing / pending alerts",
        'ALERTS{alertstate=~"firing|pending"}',
        desc="Alerts as evaluated by Prometheus (Alertmanager handles grouping/inhibition).",
        exclude=("Time", "__name__", "Value"),
    )
    return b


def device_health() -> Builder:
    b = Builder(
        "netops-sonic-health",
        "SONiC Device Health",
        "Per-switch process, validation and collection health.",
        ["sonic"],
        variables=[DEVICE_VAR],
    )
    b.state_timeline(
        "Device up", f"netops_device_up{{{DEV}}}", "{{device}}", desc="docker exec + supervisord."
    )
    b.timeseries(
        "Telemetry age",
        [target(AGE_EXPR % DEV, "{{device}}")],
        desc="Seconds since the last complete poll.",
        unit="s",
        thresholds=AGE_THRESHOLDS,
    )
    b.table(
        "Required SONiC services",
        f"netops_sonic_service_up{{{DEV}}}",
        desc="supervisorctl status of the programs validation requires.",
        mappings=UP_MAPPINGS,
    )
    b.table(
        "Validation checks",
        f"netops_validation_success{{{DEV}}}",
        desc="Continuous read-only checks against generated expectations.",
        mappings=[
            {
                "type": "value",
                "options": {
                    "0": {"text": "FAIL", "color": "red", "index": 0},
                    "1": {"text": "PASS", "color": "green", "index": 1},
                },
            }
        ],
    )
    b.table(
        "Config drift (managed scope)",
        f"netops_config_drift{{{DEV}}}",
        desc="1 = running CONFIG_DB/FRR differs from the generated candidate.",
        mappings=[
            {
                "type": "value",
                "options": {
                    "0": {"text": "in sync", "color": "green", "index": 0},
                    "1": {"text": "DRIFT", "color": "red", "index": 1},
                },
            }
        ],
    )
    b.timeseries(
        "Collection duration",
        [target(f"netops_collection_duration_seconds{{{DEV}}}", "{{device}}")],
        desc="Wall time of each device's poll (per-device timeout 10 s).",
        unit="s",
    )
    b.table(
        "gNMI port status (sonic-vm, streamed)",
        f"netops:gnmi_interface_oper_up{{{DEV}}}",
        desc="APPL_DB PORT_TABLE oper_status streamed over mutual-TLS gNMI (gnmic, SAMPLE 10 s); "
        "only gNMI targets (sonic-vm) appear. Compare with the polled view above.",
        mappings=UP_MAPPINGS,
    )
    b.timeseries(
        "gNMI port counters bits/s (sonic-vm, streamed)",
        [
            target(
                f"rate(netops:gnmi_interface_in_octets{{{DEV}}}[2m]) * 8",
                "rx {{device}} {{interface}}",
            ),
            target(
                f"rate(netops:gnmi_interface_out_octets{{{DEV}}}[2m]) * 8",
                "tx {{device}} {{interface}}",
            ),
        ],
        desc="COUNTERS_DB SAI_PORT_STAT_IF_IN/OUT_OCTETS over gNMI (ON_CHANGE); virtual "
        "switch counters, no ASIC claims. An idle port drops out after 60 s (gnmic expiration).",
        unit="bps",
    )
    return b


def interfaces() -> Builder:
    iface_var = _var(
        "interface",
        'label_values(netops_interface_oper_up{device=~"$device"}, interface)',
        "Interface",
    )
    sel = f'{DEV},interface=~"$interface"'
    b = Builder(
        "netops-interfaces",
        "Interface Analytics",
        "Intent ports: status from APPL_DB, counters from kernel netdev stats64 "
        "(sonic-vs: no ASIC counters).",
        ["interfaces"],
        variables=[DEVICE_VAR, iface_var],
    )
    b.state_timeline(
        "Oper status (intent wants up)",
        f"netops_interface_oper_up{{{sel}}}",
        "{{device}} {{interface}}",
        desc="APPL_DB PORT_TABLE oper_status.",
        w=24,
    )
    b.timeseries(
        "RX bits/s",
        [target(f"netops:interface_rx_bits:rate1m{{{sel}}}", "{{device}} {{interface}}")],
        desc="rate() over byte counters; counter resets are handled by rate().",
        unit="bps",
    )
    b.timeseries(
        "TX bits/s",
        [target(f"netops:interface_tx_bits:rate1m{{{sel}}}", "{{device}} {{interface}}")],
        desc="rate() over byte counters; counter resets are handled by rate().",
        unit="bps",
    )
    b.timeseries(
        "Interface errors/s",
        [
            target(f"netops:interface_rx_errors:rate5m{{{sel}}}", "rx {{device}} {{interface}}"),
            target(f"netops:interface_tx_errors:rate5m{{{sel}}}", "tx {{device}} {{interface}}"),
        ],
        desc="Kernel netdev error counters.",
        unit="pps",
    )
    b.table(
        "Admin status",
        f"netops_interface_admin_up{{{sel}}}",
        desc="APPL_DB PORT_TABLE admin_status with intent link metadata.",
        mappings=UP_MAPPINGS,
    )
    return b


def bgp() -> Builder:
    b = Builder(
        "netops-bgp",
        "BGP and Routing",
        "eBGP sessions vs intent and FRR selected routes.",
        ["bgp"],
        variables=[DEVICE_VAR],
    )
    b.stat(
        "Intended sessions Established",
        f'sum(netops_bgp_neighbor_up{{{DEV},peer_device!="unexpected"}})',
        desc="Full lab intent: 12 device-side views.",
        thresholds=_thresholds((None, "red"), (12, "green")),
    )
    b.stat(
        "Unexpected peers",
        f'count(netops_bgp_neighbor_up{{{DEV},peer_device="unexpected"}})',
        desc="Peers FRR reports that intent does not define. NO DATA = none seen.",
        no_value="none",
    )
    b.stat(
        "Route validation failing",
        f'sum(1 - netops_validation_success{{{DEV},check="routes"}})',
        desc="Devices whose expected prefixes/next hops differ from FRR.",
    )
    b.newline()
    b.state_timeline(
        "BGP neighbor state",
        f"netops_bgp_neighbor_up{{{DEV}}}",
        "{{device}} -> {{peer_device}} ({{peer}})",
        desc="Established = UP.",
        w=24,
        h=10,
    )
    b.timeseries(
        "Selected routes by protocol",
        [
            target(
                f"sum by (device, protocol) (netops_route_count{{{DEV}}})",
                "{{device}} {{protocol}}",
            )
        ],
        desc="FRR show ip route json, selected entries.",
    )
    b.timeseries(
        "Established neighbors",
        [target(f"netops_bgp_established_neighbors{{{DEV}}}", "{{device}}")],
        desc="Spines expect 3, leaves 2.",
    )
    return b


def automation() -> Builder:
    pending = "NO DATA (is the NetOps360 API running and scraped?)"
    b = Builder(
        "netops-automation",
        "Automation Operations",
        "NetOps360 observing itself: collector, monitoring stack, planned job metrics.",
        ["automation"],
    )
    b.state_timeline(
        "Scrape targets",
        "up",
        "{{job}}",
        desc="Prometheus scrape health of exporter and monitoring stack.",
    )
    b.timeseries(
        "Poll cycle duration",
        [
            target("netops_collection_cycle_duration_seconds", "cycle"),
            target("netops_collection_duration_seconds", "{{device}}"),
        ],
        desc="Polling interval is 15 s; cycles should stay well below it.",
        unit="s",
    )
    b.timeseries(
        "Collection errors (5m increase)",
        [
            target(
                "sum by (device, stage) (increase(netops_collection_errors_total[5m]))",
                "{{device}} {{stage}}",
            )
        ],
        desc="Failed collection stages.",
    )
    b.timeseries(
        "Telemetry age per device",
        [target(AGE_EXPR % "", "{{device}}")],
        desc="Freshness SLI.",
        unit="s",
        thresholds=AGE_THRESHOLDS,
    )
    b.timeseries(
        "Alertmanager webhook notifications",
        [
            target('rate(alertmanager_notifications_total{integration="webhook"}[5m])', "sent"),
            target(
                'rate(alertmanager_notifications_failed_total{integration="webhook"}[5m])',
                "failed",
            ),
        ],
        desc="Receiver is the NetOps360 API webhook (Slice G); failures mean the API is down "
        "or rejected the delivery (see webhook rejections below).",
        unit="ops",
    )
    b.timeseries(
        "Exporter process",
        [
            target("rate(netops_exporter_process_cpu_seconds_total[1m])", "cpu cores"),
        ],
        desc="Exporter CPU use.",
    )
    b.text(
        "Durable job metrics (Slice D)",
        "From the NetOps360 API `/metrics` (scrape job `netops-api`), read from the SQLite "
        "job store the worker writes. RECOVERY_REQUIRED stays until an operator resolves it "
        "(`netops recovery resolve <job>`).",
    )
    b.stat(
        "Stuck jobs",
        "sum(netops_jobs_stuck)",
        desc="Executing jobs whose lease expired or that made no progress.",
        no_value=pending,
        w=6,
    )
    b.stat(
        "Recovery required",
        "sum(netops_jobs_recovery_required)",
        desc="Unresolved RECOVERY_REQUIRED jobs (alert NetOpsRecoveryRequired).",
        no_value=pending,
        w=6,
    )
    b.stat(
        "Active device locks",
        "sum(netops_active_locks)",
        desc="Device locks held by running or recovery-held jobs.",
        thresholds=_thresholds((None, "green"), (1, "blue")),
        no_value=pending,
        w=6,
    )
    b.stat(
        "Worker heartbeat age",
        "time() - max(netops_worker_heartbeat_timestamp_seconds > 0)",
        desc="Seconds since the worker last heartbeated (no value = no worker running).",
        unit="s",
        thresholds=_thresholds((None, "green"), (30, "yellow"), (120, "red")),
        no_value="no worker running",
        w=6,
    )
    b.timeseries(
        "Jobs by state",
        [target("sum by (state) (netops_jobs_total)", "{{state}}")],
        desc="Current number of jobs in each state.",
    )
    b.text(
        "Incidents and remediation (Slice G)",
        "Alertmanager -> `POST /api/v1/alerts/webhook` (role alert-ingest only; dedup on "
        "fingerprint+status+startsAt; replays recorded, not applied) -> incidents correlated by "
        "failure domain -> read-only diagnosis -> allowlisted remediation plan -> approval bound "
        "to the plan digest -> the same fenced worker as change jobs. Alerts never execute "
        "configuration.",
    )
    b.stat(
        "Open incidents",
        "sum(netops_incidents_open)",
        desc="Incidents not yet CLOSED (any state).",
        thresholds=_thresholds((None, "green"), (1, "orange")),
        no_value=pending,
        w=6,
    )
    b.stat(
        "Escalated incidents",
        'sum(netops_incidents_open{state="ESCALATED"})',
        desc="Refused causes (link failure, unreachable, unknown, maintenance, telemetry loss) "
        "or failed remediation: a human must act.",
        thresholds=_thresholds((None, "green"), (1, "red")),
        no_value=pending,
        w=6,
    )
    b.stat(
        "Awaiting approval",
        'sum(netops_incidents_open{state="AWAITING_APPROVAL"})',
        desc="Remediation plans waiting for an approval bound to their digest.",
        thresholds=_thresholds((None, "green"), (1, "yellow")),
        no_value=pending,
        w=6,
    )
    b.stat(
        "Webhook rejections (1h)",
        "sum(increase(netops_webhook_rejected_total[1h]))",
        desc="Unauthenticated, forbidden, rate-limited, invalid or oversized webhook requests.",
        thresholds=_thresholds((None, "green"), (1, "yellow")),
        no_value=pending,
        w=6,
    )
    b.timeseries(
        "Incidents by state",
        [target("sum by (state) (netops_incidents_open)", "{{state}}")],
        desc="Open incidents per lifecycle state (CLOSED excluded).",
        no_value=pending,
    )
    b.timeseries(
        "Webhook ingestion (5m rate)",
        [
            target("rate(netops_webhook_received_total[5m])", "deliveries"),
            target("rate(netops_webhook_deduplicated_total[5m])", "deduplicated/stale events"),
            target(
                "sum by (reason) (rate(netops_webhook_rejected_total[5m]))", "rejected {{reason}}"
            ),
        ],
        desc="Deliveries processed, alert events not applied (duplicate, replay, out of order), "
        "and rejected requests by reason.",
        unit="ops",
        no_value=pending,
    )
    b.timeseries(
        "Remediation attempts",
        [
            target(
                "sum by (action, result) (netops_remediation_attempts_total)",
                "{{action}} {{result}}",
            )
        ],
        desc="Executed remediation jobs by allowlisted action and job result.",
        no_value=pending,
    )
    b.timeseries(
        "Alert events by ingest outcome (1h increase)",
        [target("sum by (outcome) (increase(netops_alert_events_total[1h]))", "{{outcome}}")],
        desc="new_firing / resolved are applied; duplicate, stale and resolved-without-firing "
        "are recorded and ignored (documented out-of-order rule).",
        no_value=pending,
    )
    return b


DASHBOARDS = (overview, device_health, interfaces, bgp, automation)


def render_dashboards() -> dict[str, str]:
    return {f"{b.uid}.json": b.render() for b in (f() for f in DASHBOARDS)}
