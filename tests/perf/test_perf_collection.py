"""Perf: bounded concurrent collection against 5 / 50 / 500 simulated switches.

The real ``Poller`` / ``collect_device`` / ``DeadlineTransport`` run against
``LatencyTransport`` fakes (tests/perf/perf_fakes.py) with an injected per-command
delay. Asserted per size:

* the concurrency bound holds: peak in-flight device reads <= configured workers
  (and reaches it when there are more devices than workers);
* the per-device timeout holds: deliberately slow devices stop at their budget
  (marked ``timeout``), never stretch the cycle beyond the scheduling bound, and
  never block the fast devices;
* cycle time scales as list scheduling predicts: with per-device durations d_i
  and c workers, max(sum(d)/c, max(d)) <= cycle <= sum(d)/c + max(d) (+ slack).
"""

from __future__ import annotations

import pytest
from perf_fakes import (
    FakeSwitch,
    InFlight,
    LatencyTransport,
    commands_per_device,
    synthetic_targets,
)
from perf_support import Recorder, perf_sizes

from netops360.telemetry.collector import DeviceTarget, ExporterState, Poller

pytestmark = [pytest.mark.perf, pytest.mark.slow, pytest.mark.offline]

LATENCY_S = 0.010  # injected per-command delay (live docker exec is ~0.1 s, see docs)
SLACK_S = 0.5  # scheduling/GIL slack on top of the list-scheduling bound
WORKERS = (4, 16)  # exporter default and the CLI maximum (--concurrency 1..16)
FAST_LATENCY_S = 0.002  # per-command delay of the normal devices in the timeout test


def _fleet(targets: list[DeviceTarget]) -> dict[str, FakeSwitch]:
    return {t.name: FakeSwitch(t) for t in targets}


@pytest.mark.parametrize("switches", perf_sizes())
def test_bounded_concurrent_collection(switches: int, recorder: Recorder) -> None:
    targets = synthetic_targets(switches)
    assert len(targets) == switches
    fleet = _fleet(targets)
    # warm-up at zero latency: renders every fake's outputs once (not measured)
    warm = InFlight()
    Poller(
        ExporterState(tuple(targets)),
        lambda t: LatencyTransport(fleet[t.name], warm, 0.0),
        None,
        concurrency=16,
        device_timeout_s=60,
    ).cycle()
    for workers in WORKERS:
        gauge = InFlight()
        state = ExporterState(tuple(targets))
        poller = Poller(
            state,
            lambda t, g=gauge: LatencyTransport(fleet[t.name], g, LATENCY_S),
            None,
            concurrency=workers,
            device_timeout_s=60,  # generous: this run measures scaling, not timeouts
        )
        with recorder.measure() as m:
            snaps = poller.cycle()
        assert len(snaps) == switches
        assert all(s.complete for s in snaps), [s.errors for s in snaps if s.errors][:3]
        assert all(all(s.validation.values()) for s in snaps), "fake must be in sync with intent"
        assert gauge.peak <= workers, (gauge.peak, workers)
        if switches >= workers:
            assert gauge.peak == workers, "the bound was never reached: not concurrent"
        durations = [s.duration_s for s in snaps]
        total, longest = sum(durations), max(durations)
        cycle = state.cycle_duration_s or 0.0
        lower = max(total / workers, longest)
        upper = total / workers + longest + SLACK_S + 0.05 * total / workers
        assert lower * 0.98 <= cycle <= upper, (cycle, lower, upper)
        cmds = [commands_per_device(t) for t in targets]
        # measured, not just derived: reads issued == constant per device (batched
        # PORT_TABLE read), independent of port count (492-port spines at 500)
        assert gauge.calls == sum(cmds), (gauge.calls, sum(cmds))
        recorder.add(
            "collection",
            switches,
            workers=workers,
            injected_latency_s=LATENCY_S,
            cycle_s=round(cycle, 3),
            bound_lower_s=round(lower, 3),
            bound_upper_s=round(upper, 3),
            sum_device_s=round(total, 3),
            max_device_s=round(longest, 3),
            peak_in_flight=gauge.peak,
            commands_total=sum(cmds),
            commands_max_device=max(cmds),
            cpu_s=round(m.cpu_s, 3),
            wall_s=round(m.wall_s, 3),
            process_peak_rss_mb=round(m.peak_rss_mb, 1),
        )


@pytest.mark.parametrize("switches", perf_sizes())
def test_per_device_timeout_is_honoured(switches: int, recorder: Recorder) -> None:
    targets = synthetic_targets(switches)
    fleet = _fleet(targets)
    for t in targets:
        fleet[t.name].outputs()
    slow = {t.name for t in targets[::10]}  # every 10th switch (>= 1)
    timeout_s, workers = 1.0, 16
    gauge = InFlight()
    state = ExporterState(tuple(targets))
    poller = Poller(
        state,
        lambda t: LatencyTransport(
            fleet[t.name], gauge, FAST_LATENCY_S, slow_latency_s=5.0 if t.name in slow else None
        ),
        None,
        concurrency=workers,
        device_timeout_s=timeout_s,
    )
    with recorder.measure() as m:
        snaps = poller.cycle()
    by = {s.device: s for s in snaps}
    for name in slow:
        s = by[name]
        assert s.up, s.errors  # supervisorctl answered: device is up but incomplete
        assert "timeout" in s.errors and not s.complete
        assert s.duration_s <= timeout_s + 0.3, (name, s.duration_s)
        assert state.errors_total[(name, "timeout")] == 1
    fast = [s for s in snaps if s.device not in slow]
    # A switch whose OWN read count needs more than half the budget at this latency
    # may legitimately hit the deadline; it must then stop at the budget like the
    # slow ones. Since the PORT_TABLE read is batched (one exec per device), the
    # read count is constant, so no switch is "wide" any more (the 492-port spines
    # of the 500-switch fabric used to issue ~500 reads). Every other switch must
    # complete despite its slow neighbours.
    wide = {t.name for t in targets if commands_per_device(t) * FAST_LATENCY_S > timeout_s / 2}
    for s in fast:
        if s.device in wide and not s.complete:
            assert "timeout" in s.errors, (s.device, s.errors)
            assert s.duration_s <= timeout_s + 0.3, (s.device, s.duration_s)
    narrow_incomplete = [s.device for s in fast if s.device not in wide and not s.complete]
    assert not narrow_incomplete, narrow_incomplete
    wide_timed_out = sorted(s.device for s in fast if s.device in wide and not s.complete)
    assert gauge.peak <= workers
    durations = [s.duration_s for s in snaps]
    cycle = state.cycle_duration_s or 0.0
    upper = sum(durations) / workers + max(durations) + SLACK_S
    assert cycle <= upper, (cycle, upper)
    recorder.add(
        "collection_timeout",
        switches,
        workers=workers,
        device_timeout_s=timeout_s,
        slow_devices=len(slow),
        slow_max_duration_s=round(max(by[n].duration_s for n in slow), 3),
        fast_devices_complete=sum(1 for s in fast if s.complete),
        wide_devices=len(wide),
        wide_devices_timed_out=len(wide_timed_out),
        cycle_s=round(cycle, 3),
        bound_upper_s=round(upper, 3),
        peak_in_flight=gauge.peak,
        cpu_s=round(m.cpu_s, 3),
        wall_s=round(m.wall_s, 3),
    )
