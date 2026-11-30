"""Plan building (simulated fabric): ordering, redundancy rules, resets, risk, digests."""

from __future__ import annotations

from pathlib import Path

import pytest

from netops360.deployment.fencing import FencedTransport, is_write
from netops360.jobs.store import JobStore, LockLostError
from netops360.planning.builder import (
    PlanningError,
    candidate_timers,
    check_stages,
    classify,
    expected_hold_ms,
    order_stages,
    plan_session_resets,
    resolve_targets,
)
from netops360.planning.models import Stage
from netops360.planning.snapshot import read_state
from netops360.transports.mock import MockTransport

from job_fixtures import FakeClock, sim_clients, sim_plan
from sim_fabric import SimFabric, full_gen

pytestmark = [pytest.mark.unit, pytest.mark.offline]


@pytest.fixture
def store(tmp_path: Path) -> JobStore:
    return JobStore(tmp_path / "db.sqlite", clock=FakeClock()).init()


def test_resolve_targets() -> None:
    gen = full_gen()
    assert resolve_targets(gen, "all") == ["leaf1", "leaf2", "leaf3", "spine1", "spine2"]
    assert resolve_targets(gen, "spine1,leaf2") == ["leaf2", "spine1"]
    for bad in ("host1", "leaf9", "", "../x"):
        with pytest.raises(PlanningError):
            resolve_targets(gen, bad)


def test_timers_from_candidate() -> None:
    gen = full_gen()
    assert candidate_timers(gen.candidate_frr("leaf1")) == (3, 9)
    assert candidate_timers("router bgp 1\n bgp router-id 1.1.1.1\nexit\n") == (60, 180)
    assert expected_hold_ms(gen, "leaf1", "spine1") == 9000


def test_order_canary_leaf_then_batches_spines_alone() -> None:
    gen = full_gen()
    stages = order_stages(gen, ["spine2", "leaf3", "spine1", "leaf1", "leaf2"], 2)
    assert [(s.name, s.devices) for s in stages] == [
        ("canary", ["leaf1"]),
        ("batch-1", ["leaf2", "leaf3"]),
        ("batch-2", ["spine1"]),
        ("batch-3", ["spine2"]),
    ]
    # canary prefers a device that exercises the change over a persist-only one
    st = order_stages(gen, ["leaf1", "leaf2"], 2, exercising={"leaf2"})
    assert st[0].devices == ["leaf2"]
    assert order_stages(gen, ["spine2", "spine1"], 2)[0].devices == ["spine1"]
    assert order_stages(gen, [], 2) == []


@pytest.mark.parametrize(
    "stages",
    [
        [Stage(name="canary", devices=["leaf1", "leaf2"])],
        [Stage(name="canary", devices=["leaf1"]), Stage(name="b", devices=["spine1", "spine2"])],
        [Stage(name="canary", devices=["leaf1"]), Stage(name="b", devices=["leaf2", "spine1"])],
        [Stage(name="canary", devices=["leaf1"]), Stage(name="b", devices=["leaf1"])],
    ],
)
def test_redundancy_violations_rejected(stages: list[Stage]) -> None:
    with pytest.raises(PlanningError):
        check_stages(full_gen(), stages)


def test_decrease_resets_issued_once_per_session_from_leaf_end() -> None:
    fab = SimFabric()  # every switch runs FRR's default 180 s; intent is 9 s (a decrease)
    gen = fab.gen
    every = [d.name for d in gen.switches()]
    resets = plan_session_resets(gen, every, sim_clients(fab), order_stages(gen, every, 2))
    assert len(resets) == 6
    assert {r.device for r in resets} == {"leaf1", "leaf2", "leaf3"}
    assert all(r.observed_hold_ms == 180000 and r.expected_hold_ms == 9000 for r in resets)
    # Only spine1 targeted while the leaves still run 180 s: OPEN negotiates
    # min(9, 180) = 9, so each spine1 session is reset once, from spine1.
    only_spine = plan_session_resets(
        gen, ["spine1"], sim_clients(fab), order_stages(gen, ["spine1"], 2)
    )
    assert {r.device for r in only_spine} == {"spine1"} and len(only_spine) == 3
    assert all(r.expected_hold_ms == 9000 for r in only_spine)
    deployed = SimFabric(deployed=True)
    stages = order_stages(gen, ["leaf1"], 2)
    assert plan_session_resets(gen, ["leaf1"], sim_clients(deployed), stages) == []


def test_risk_classification() -> None:
    gen = full_gen()
    assert classify(gen, [], [])[0] == "none"
    assert classify(gen, ["leaf1"], [])[0] == "low"
    assert classify(gen, ["spine1"], [])[0] == "medium"


def test_build_plan_timers_change(store: JobStore) -> None:
    fab = SimFabric()
    plan = sim_plan(fab, store)
    assert plan.verify() and plan.approval_requirement == "single-approver"
    assert plan.risk == "medium"
    assert [s.devices for s in plan.stages] == [
        ["leaf1"],
        ["leaf2", "leaf3"],
        ["spine1"],
        ["spine2"],
    ]
    assert plan.diff["leaf1"].frr_delta == ["router bgp 65001", " timers bgp 3 9", "exit"]
    kinds = [o.kind for o in plan.operations if o.device == "leaf1"]
    assert kinds == [
        "backup",
        "checkpoint",
        "frr-apply",
        "bgp-session-reset",
        "bgp-session-reset",
        "postcheck",
        "persist",
    ]
    assert not [
        o for o in plan.operations if o.device.startswith("spine") and o.kind == "bgp-session-reset"
    ]
    assert plan.operations[-1].kind == "stage-gate"
    # every operation is in a stage, stages in order, each spine alone
    assert sum(1 for o in plan.operations if o.kind == "stage-gate") == 4


def test_plan_digest_stable_for_same_state(store: JobStore) -> None:
    fab = SimFabric()
    p1, p2 = sim_plan(fab, store), sim_plan(fab, store)
    for f in ("current_state_snapshot_digest", "diff_digest", "precheck_result_digest"):
        assert getattr(p1, f) == getattr(p2, f), f
    fab.devices["leaf2"].apply_delta("ip prefix-list X seq 5 permit 192.0.2.0/24\n")
    p3 = sim_plan(fab, store)
    assert p3.current_state_snapshot_digest != p1.current_state_snapshot_digest
    assert p3.device_snapshot_digests["leaf1"] == p1.device_snapshot_digests["leaf1"]


def test_snapshot_ignores_operational_state() -> None:
    fab = SimFabric()
    gen, c = fab.gen, sim_clients(fab)["leaf1"]
    d1 = read_state(c).digest(gen)
    fab.clear("leaf1", "10.0.0.0")  # session counters/hold change, config does not
    assert read_state(c).digest(gen) == d1


def test_noop_plan_after_deployment(store: JobStore) -> None:
    plan = sim_plan(SimFabric(deployed=True), store)
    assert plan.operations == [] and plan.approval_requirement == "none" and plan.risk == "none"


def test_unsaved_running_state_planned_as_persist_only(store: JobStore) -> None:
    fab = SimFabric(deployed=True)
    fab.devices["leaf1"].saved_frr = "frr version 10.4.1\n"
    plan = sim_plan(fab, store, targets=["leaf1"])
    assert plan.diff["leaf1"].unsaved == ["frr"]
    assert [o.kind for o in plan.operations] == ["backup", "postcheck", "persist", "stage-gate"]


# ---------------------------------------------------------------- fencing transport


@pytest.mark.parametrize(
    ("argv", "write"),
    [
        (["sonic-cfggen", "-d", "--print-data"], False),
        (["vtysh", "-c", "show running-config"], False),
        (["vtysh", "-c", "show bgp neighbors json"], False),
        (["redis-cli", "-n", "0", "HGETALL", "PORT_TABLE:Ethernet0"], False),
        (["redis-cli", "-n", "4", "HSET", "PORT|Ethernet0", "admin_status", "up"], True),
        (["config", "apply-patch", "--help"], False),
        (["config", "list-checkpoints"], False),
        (["supervisorctl", "status"], False),
        (["config", "apply-patch", "/tmp/netops360/x.json"], True),
        (["config", "checkpoint", "x"], True),
        (["config", "rollback", "x"], True),
        (["config", "save", "-y"], True),
        (["vtysh", "-f", "/tmp/netops360/d.conf"], True),
        (["vtysh", "-c", "write memory"], True),
        (["vtysh", "-c", "clear bgp ipv4 unicast 10.0.0.0"], True),
        (["tee", "/tmp/netops360/x"], True),
        (["supervisorctl", "start", "bgpd"], True),
        (["somethingnew"], True),
    ],
)
def test_write_classification(argv: list[str], write: bool) -> None:
    assert is_write(argv) is write


def test_fenced_transport_checks_before_every_write() -> None:
    calls: list[str] = []
    inner = MockTransport("leaf1", {("config", "save", "-y"): (0, ""), ("cat", "x"): (0, "")})

    def fence() -> None:
        calls.append("fence")
        if len(calls) > 1:
            raise LockLostError("stolen")

    ft = FencedTransport(inner, fence)
    ft.run(["cat", "x"])
    assert calls == []
    ft.run(["config", "save", "-y"])
    with pytest.raises(LockLostError):
        ft.run(["config", "save", "-y"])
    assert [c for c, _ in inner.calls].count(("config", "save", "-y")) == 1  # 2nd never sent
