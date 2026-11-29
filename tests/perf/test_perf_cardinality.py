"""Perf: exporter metric cardinality budget at 5 / 50 / 500 simulated switches.

One real polling cycle (``Poller`` + drift stage) against in-sync fakes, then the
real ``NetOpsCollector`` exposition is parsed and its series counted. Label values
come only from intent and fixed tuples, so the count is a pure function of the
intent shape. Stated per-switch budget (asserted for every switch):

    series(switch) <= 6 * intent_ports + intended_peers + 40

(6 interface series per port: admin, oper, rx/tx bytes, rx/tx errors; 1 BGP series
per peer; 32 fixed series today -- device_up, duration, 9 services, established,
6 route protocols, 2 drift scopes, 4 validation checks, 7 error stages, last
success -- plus 8 of headroom.) Process metrics (``netops_exporter_process_*``,
6 series) are excluded.
"""

from __future__ import annotations

from collections import Counter

import pytest
from perf_fakes import FakeSwitch, InFlight, InSyncDrift, LatencyTransport, synthetic_targets
from perf_support import Recorder, perf_sizes
from prometheus_client import generate_latest
from prometheus_client.parser import text_string_to_metric_families
from prometheus_client.registry import CollectorRegistry

from netops360.telemetry.collector import ExporterState, Poller
from netops360.telemetry.metrics import NetOpsCollector

pytestmark = [pytest.mark.perf, pytest.mark.slow, pytest.mark.offline]

FIXED_BUDGET = 40
SCRAPE_INTERVAL_S = 15  # intent/telemetry.yml polling.scrape_interval_seconds


def budget(ports: int, peers: int) -> int:
    return 6 * ports + peers + FIXED_BUDGET


@pytest.mark.parametrize("switches", perf_sizes())
def test_metric_cardinality_budget(switches: int, recorder: Recorder) -> None:
    targets = synthetic_targets(switches)
    fleet = {t.name: FakeSwitch(t) for t in targets}
    state = ExporterState(tuple(targets))
    gauge = InFlight()
    Poller(
        state,
        lambda t: LatencyTransport(fleet[t.name], gauge, 0.0),
        InSyncDrift(),
        concurrency=16,
        device_timeout_s=60,
    ).cycle()
    registry = CollectorRegistry(auto_describe=True)
    registry.register(NetOpsCollector(state))
    with recorder.measure() as m:
        text = generate_latest(registry).decode()
    per_device: Counter[str] = Counter()
    per_metric: Counter[str] = Counter()
    unlabelled = 0
    for fam in text_string_to_metric_families(text):
        for s in fam.samples:
            per_metric[s.name] += 1
            dev = s.labels.get("device")
            if dev is None:
                unlabelled += 1
            else:
                per_device[dev] += 1
    by_role: dict[str, list[int]] = {}
    for t in targets:
        n = per_device[t.name]
        b = budget(len(t.ports), len(t.peers))
        assert n <= b, (t.name, n, b)
        assert n == 6 * len(t.ports) + len(t.peers) + 32, (t.name, n)  # exact today
        by_role.setdefault(t.role, []).append(n)
    total = sum(per_device.values()) + unlabelled
    assert total <= sum(budget(len(t.ports), len(t.peers)) for t in targets) + 10
    recorder.add(
        "cardinality",
        switches,
        series_total=total,
        series_per_switch_mean=round(sum(per_device.values()) / switches, 1),
        series_per_role={
            r: {"switches": len(v), "min": min(v), "max": max(v)}
            for r, v in sorted(by_role.items())
        },
        budget_total=sum(budget(len(t.ports), len(t.peers)) for t in targets),
        exposition_bytes=len(text),
        render_s=round(m.wall_s, 4),
        samples_per_s_at_scrape=round(total / SCRAPE_INTERVAL_S, 1),
        top_metrics=dict(per_metric.most_common(6)),
    )
