"""BGP hold-timer rollouts (ADR-0015 addendum): where session resets land, what the
postcheck expects mid-rollout, and rollback of spine-side resets.

Offline, on the simulated fabric (tests/sim_fabric.py), which models the negotiated
hold as min(local configured, peer configured), fixed until the session re-establishes.
Live finding that motivated these tests: job b7beda6a raised the hold 9 -> 12 s on all
five switches and was ROLLED_BACK at the canary leaf1 postcheck (``bgp-hold-time``).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from netops360.deployment.checks import check_bgp_hold
from netops360.deployment.executor import ChangeExecutor
from netops360.errors import TransportError
from netops360.evidence.bundle import verify_bundle
from netops360.jobs.states import JobState
from netops360.jobs.store import JobStore
from netops360.planning.builder import (
    SessionView,
    address_seen_from,
    order_stages,
    place_session_resets,
    stale_reset_issuers,
)
from netops360.planning.models import ChangePlan
from netops360.validation.live import LiveContext

from job_fixtures import SIM_HOOKS, FakeClock, fake_git, settings_for, sim_clients, sim_plan
from sim_fabric import SimFabric, full_gen, gen_with_timers

pytestmark = [pytest.mark.unit, pytest.mark.offline]

ALL = ["leaf1", "leaf2", "leaf3", "spine1", "spine2"]
LEAVES = ["leaf1", "leaf2", "leaf3"]
INCREASE_TO_12 = "router bgp 65001\n no timers bgp 3 9\n timers bgp 4 12\nexit\n"


@pytest.fixture
def store(tmp_path: Path) -> JobStore:
    return JobStore(tmp_path / "state" / "db.sqlite", clock=FakeClock()).init()


@pytest.fixture
def faults_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NETOPS360_ALLOW_FAULTS", "1")


def queue(store: JobStore, plan: ChangePlan, faults: list[str] | None = None) -> str:
    store.save_plan(plan)
    if plan.approval_requirement != "none":
        store.approve(plan.plan_id, plan.digest, "bob", ttl_s=600)
    return store.request_execute(
        plan.plan_id, "carol", options={"faults": faults} if faults else {}
    ).job_id


def run(tmp: Path, store: JobStore, fab: SimFabric, job_id: str) -> ChangeExecutor:
    job = store.claim_job("w1", 30)
    assert job is not None and job.job_id == job_id
    ex = ChangeExecutor(
        store,
        settings_for(tmp),
        job,
        worker_id="w1",
        gen_loader=lambda env: fab.gen,
        transport_factory=fab.transport,
        echo=lambda m: None,
        sleep=lambda s: None,
        hooks=SIM_HOOKS,
        git=fake_git,
    )
    ex.run()
    return ex


def increase_fabric() -> SimFabric:
    """Every switch runs 3/9 (negotiated 9000 ms); intent says 4/12."""
    return SimFabric(gen_with_timers(4, 12), initial_timers=(3, 9))


def resets_of(plan: ChangePlan) -> list[tuple[str, str, str]]:
    return [
        (o.stage, o.device, str(o.detail["peer_device"]))
        for o in plan.operations
        if o.kind == "bgp-session-reset"
    ]


def configured_s(fab: SimFabric) -> dict[str, int]:
    return {n: d.hold_s() for n, d in fab.devices.items()}


def all_holds(fab: SimFabric) -> set[int]:
    return {h for d in fab.holds().values() for h in d.values()}


def results_named(ex: ChangeExecutor, name: str) -> list[dict[str, Any]]:
    return [r for r in ex.rec.results if r["check"] == name]


# ---------------------------------------------------------------- (a) increase on all switches


def test_increase_on_all_switches_resets_from_spines_and_succeeds(
    tmp_path: Path, store: JobStore
) -> None:
    fab = increase_fabric()
    plan = sim_plan(fab, store)
    assert [s.devices for s in plan.stages] == [
        ["leaf1"],
        ["leaf2", "leaf3"],
        ["spine1"],
        ["spine2"],
    ]
    # The min only rises once the LATER end (the spine) runs 12 s: resets land in the
    # spine stages, issued from the spine toward each leaf; no leaf issues a reset.
    assert resets_of(plan) == [
        ("batch-2", "spine1", "leaf1"),
        ("batch-2", "spine1", "leaf2"),
        ("batch-2", "spine1", "leaf3"),
        ("batch-3", "spine2", "leaf1"),
        ("batch-3", "spine2", "leaf2"),
        ("batch-3", "spine2", "leaf3"),
    ]
    gen = fab.gen
    for o in plan.operations:
        if o.kind == "bgp-session-reset":
            assert o.detail["peer_ip"] == address_seen_from(
                gen, str(o.detail["peer_device"]), o.device
            )
            assert o.detail["command"] == [
                "vtysh",
                "-c",
                f"clear bgp ipv4 unicast {o.detail['peer_ip']}",
            ]
            assert (
                o.detail["negotiated_hold_before_ms"],
                o.detail["negotiated_hold_after_ms"],
            ) == (
                9000,
                12000,
            )
    assert [o.kind for o in plan.operations if o.device == "leaf1"] == [
        "backup",
        "checkpoint",
        "frr-apply",
        "postcheck",
        "persist",
    ]
    assert plan.risk == "medium" and plan.verify()

    ex = run(tmp_path, store, fab, queue(store, plan))
    assert ex.state is JobState.SUCCEEDED, ex.result
    assert configured_s(fab) == dict.fromkeys(ALL, 12)
    assert all_holds(fab) == {12000}  # negotiated 12 s on all 12 views
    # one session at a time, always from the spine, and the leaf kept its other uplink
    assert [(c["issuer"], c["peer_device"]) for c in fab.clears] == [
        (s, leaf) for s in ("spine1", "spine2") for leaf in LEAVES
    ]
    assert all(c["leaf_other_uplinks_established"] == [True] for c in fab.clears)
    assert all(c["negotiated_before_ms"] == 9000 for c in fab.clears)
    # mid-rollout leaf postchecks expected min(12 intended, spine's live 9) = 9000 ms
    leaf1_hold = next(r for r in results_named(ex, "bgp-hold-time") if r["device"] == "leaf1")
    assert {n["expected_negotiated_ms"] for n in leaf1_hold["detail"]["neighbors"]} == {9000}
    assert {n["peer_configured_ms"] for n in leaf1_hold["detail"]["neighbors"]} == {9000}
    assert verify_bundle(Path(ex.result["evidence"])) == []


# ---------------------------------------------------------------- (b) decrease unchanged


def test_decrease_on_all_switches_still_resets_from_leaves(tmp_path: Path, store: JobStore) -> None:
    fab = SimFabric(initial_timers=(4, 12))  # running 4/12; intent (repo) is 3/9
    plan = sim_plan(fab, store)
    assert resets_of(plan) == [
        ("canary", "leaf1", "spine1"),
        ("canary", "leaf1", "spine2"),
        ("batch-1", "leaf2", "spine1"),
        ("batch-1", "leaf2", "spine2"),
        ("batch-1", "leaf3", "spine1"),
        ("batch-1", "leaf3", "spine2"),
    ]
    ex = run(tmp_path, store, fab, queue(store, plan))
    assert ex.state is JobState.SUCCEEDED, ex.result
    assert configured_s(fab) == dict.fromkeys(ALL, 9)
    assert all_holds(fab) == {9000}
    assert {c["issuer"] for c in fab.clears} == set(LEAVES)
    assert all(c["leaf_other_uplinks_established"] == [True] for c in fab.clears)


# ---------------------------------------------------------------- (c) partial target


def test_partial_increase_on_leaf1_only_needs_no_reset(tmp_path: Path, store: JobStore) -> None:
    fab = increase_fabric()
    plan = sim_plan(fab, store, targets=["leaf1"])
    assert resets_of(plan) == []  # min(12, spines' 9) = 9: already negotiated
    assert [o.kind for o in plan.operations] == [
        "backup",
        "checkpoint",
        "frr-apply",
        "postcheck",
        "persist",
        "stage-gate",
    ]
    assert plan.risk == "low"
    ex = run(tmp_path, store, fab, queue(store, plan))
    assert ex.state is JobState.SUCCEEDED, ex.result
    assert configured_s(fab) == {"leaf1": 12, "leaf2": 9, "leaf3": 9, "spine1": 9, "spine2": 9}
    assert set(fab.holds()["leaf1"].values()) == {9000}
    assert fab.clears == []
    for d in ("leaf2", "leaf3", "spine1", "spine2"):
        assert fab.writes(d) == [], d


def test_partial_increase_on_one_spine_only_needs_no_reset(store: JobStore) -> None:
    plan = sim_plan(increase_fabric(), store, targets=["spine1"])
    assert resets_of(plan) == [] and plan.risk == "medium"


# ---------------------------------------------------------------- (d) postcheck expectation


def test_postcheck_expects_min_of_intended_and_peer_live_configured_hold() -> None:
    fab = increase_fabric()
    ctx = LiveContext(fab.gen, sim_clients(fab), {})
    fab.devices["leaf1"].apply_delta(INCREASE_TO_12)  # leaf1 at 12 s, spines still at 9 s

    r = check_bgp_hold(ctx, "leaf1")
    assert r.passed, r.detail  # the old min(intended, intended) = 12000 expectation failed here
    assert [
        (n["expected_configured_ms"], n["peer_configured_ms"], n["expected_negotiated_ms"])
        for n in r.detail["neighbors"]
    ] == [(12000, 9000, 9000)] * 2

    # spine1 now configured 12 s but its session to leaf1 was never reset: still 9 s
    fab.devices["spine1"].apply_delta(INCREASE_TO_12.replace("65001", "65100"))
    r = check_bgp_hold(ctx, "leaf1")
    assert not r.passed
    bad = [n for n in r.detail["neighbors"] if not n["ok"]]
    assert [
        (n["peer_device"], n["expected_negotiated_ms"], n["bgpTimerHoldTimeMsecs"]) for n in bad
    ] == [("spine1", 12000, 9000)]
    fab.clear("spine1", address_seen_from(fab.gen, "leaf1", "spine1"))
    assert check_bgp_hold(ctx, "leaf1").passed


def test_postcheck_fails_closed_when_the_peer_is_unreadable() -> None:
    fab = increase_fabric()
    ctx = LiveContext(fab.gen, sim_clients(fab), {})
    fab.devices["leaf1"].apply_delta(INCREASE_TO_12)
    fab.devices["spine1"].unreachable = True
    r = check_bgp_hold(ctx, "leaf1")
    assert not r.passed
    row = next(n for n in r.detail["neighbors"] if n["peer_device"] == "spine1")
    assert row["expected_negotiated_ms"] is None and not row["ok"]
    assert "unreadable" in row["error"]
    assert next(n for n in r.detail["neighbors"] if n["peer_device"] == "spine2")["ok"]


def test_reset_with_unreadable_peer_is_not_attempted_and_rolls_back(
    tmp_path: Path, store: JobStore
) -> None:
    fab = increase_fabric()
    plan = sim_plan(fab, store)
    armed = {"on": False}

    def arm(_argv: tuple[str, ...]) -> None:  # spine1's FRR apply arms the fault
        armed["on"] = True

    def unreadable_once(argv: tuple[str, ...]) -> None:
        if armed["on"] and argv[2:] == ("show bgp neighbors json",):
            armed["on"] = False
            raise TransportError("sim: leaf1 unreadable")

    fab.block[("spine1", "vtysh -f")] = arm
    fab.block[("leaf1", "vtysh -c")] = unreadable_once
    ex = run(tmp_path, store, fab, queue(store, plan))
    assert ex.state is JobState.ROLLED_BACK, ex.result
    assert "cannot derive the negotiated hold" in ex.result["rollback_reason"]
    assert fab.clears == []  # no reset was attempted
    assert configured_s(fab) == dict.fromkeys(ALL, 9)
    assert all_holds(fab) == {9000}
    assert fab.writes("spine2") == []


# ---------------------------------------------------------------- rollback of spine-side resets


def test_rollback_after_spine_side_resets_restores_negotiated_hold(
    tmp_path: Path, store: JobStore, faults_allowed: None
) -> None:
    fab = increase_fabric()
    plan = sim_plan(fab, store)
    ex = run(tmp_path, store, fab, queue(store, plan, ["postcheck-fail:spine2"]))
    assert ex.state is JobState.ROLLED_BACK, ex.result
    assert ex.result["rollback"]["devices"] == ["spine2", "spine1", "leaf3", "leaf2", "leaf1"]
    assert configured_s(fab) == dict.fromkeys(ALL, 9)
    assert all_holds(fab) == {9000}  # spines re-reset after restoring: min(9, leaf 12) = 9
    issuers = [c["issuer"] for c in fab.clears]
    assert issuers == ["spine1"] * 3 + ["spine2"] * 3 + ["spine2"] * 3 + ["spine1"] * 3
    assert all(c["leaf_other_uplinks_established"] == [True] for c in fab.clears)
    consistent = results_named(ex, "bgp-hold-consistent")
    assert {r["device"] for r in consistent} == {"spine1", "spine2"}
    assert all(r["passed"] for r in consistent)


# ---------------------------------------------------------------- planner timeline (pure)


def _view(cfg_leaf: int, cfg_spine: int, negotiated: int | None) -> SessionView:
    gen = full_gen()
    return SessionView(
        a="leaf1",
        b="spine1",
        ip_on_a=address_seen_from(gen, "spine1", "leaf1"),
        ip_on_b=address_seen_from(gen, "leaf1", "spine1"),
        configured_a_ms=cfg_leaf,
        configured_b_ms=cfg_spine,
        negotiated_ms=negotiated,
    )


def test_timeline_increase_resets_from_the_later_end() -> None:
    gen = gen_with_timers(4, 12)
    stages = order_stages(gen, ["leaf1", "spine1"], 2)
    (r,) = place_session_resets(gen, ["leaf1", "spine1"], [_view(9000, 9000, 9000)], stages)
    assert (r.device, r.peer_device, r.stage) == ("spine1", "leaf1", "batch-1")
    assert (r.observed_hold_ms, r.expected_hold_ms) == (9000, 12000)
    assert r.peer_ip == address_seen_from(gen, "leaf1", "spine1")


def test_timeline_decrease_resets_from_the_earlier_end() -> None:
    gen = full_gen()  # intent 9 s
    stages = order_stages(gen, ["leaf1", "spine1"], 2)
    (r,) = place_session_resets(gen, ["leaf1", "spine1"], [_view(12000, 12000, 12000)], stages)
    assert (r.device, r.stage, r.expected_hold_ms) == ("leaf1", "canary", 9000)


def test_timeline_uneven_start_resets_each_time_the_min_changes() -> None:
    # leaf 9 s, spine 12 s, intent 15 s: after leaf1 the min is 12 (!= 9), after spine1 15.
    # Each change is reset in its stage so that "negotiated == min(both configured)"
    # holds after every stage (what the postcheck verifies).
    gen = gen_with_timers(5, 15)
    stages = order_stages(gen, ["leaf1", "spine1"], 2)
    out = place_session_resets(gen, ["leaf1", "spine1"], [_view(9000, 12000, 9000)], stages)
    assert [(r.device, r.observed_hold_ms, r.expected_hold_ms) for r in out] == [
        ("leaf1", 9000, 12000),
        ("spine1", 12000, 15000),
    ]


def test_stale_negotiated_hold_gets_a_reset_only_stage_from_the_leaf() -> None:
    gen = full_gen()
    v = _view(9000, 9000, 180000)  # configured 9 s both ends, never renegotiated
    assert stale_reset_issuers(gen, ["leaf1", "spine1"], [v], changed=set()) == {"leaf1"}
    assert stale_reset_issuers(gen, ["spine1"], [v], changed=set()) == {"spine1"}
    assert stale_reset_issuers(gen, ["leaf1"], [v], changed={"leaf1"}) == set()
    (r,) = place_session_resets(gen, ["leaf1"], [v], order_stages(gen, ["leaf1"], 2))
    assert (r.device, r.observed_hold_ms, r.expected_hold_ms) == ("leaf1", 180000, 9000)


def test_stale_session_on_a_target_without_diff_plans_a_reset(store: JobStore) -> None:
    fab = SimFabric(deployed=True)
    for d in fab.devices.values():
        for s in d.sessions.values():
            s.hold_ms = 180000  # timers applied without a reset (never renegotiated)
    plan = sim_plan(fab, store, targets=["leaf1"])
    assert resets_of(plan) == [("canary", "leaf1", "spine1"), ("canary", "leaf1", "spine2")]
