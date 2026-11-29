"""Fault-scenario framework, spec loading, topology math and measurement helpers (offline).

Everything that "touches" a device here goes through MockTransport-based fakes
(``Mock*`` names below); nothing reaches a lab.
"""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from typer.testing import CliRunner

from netops360.cli.app import app
from netops360.errors import AuthorizationError, RecoveryRequiredError, ScenarioError
from netops360.lab.generated import GeneratedEnv, load_generated
from netops360.lab.host_client import HostClient
from netops360.scenarios.fabric import implementation, shut_ports, startup_ports
from netops360.scenarios.framework import (
    ALLOW_ENV,
    ScenarioAbort,
    ScenarioRun,
    authorize,
    execute,
)
from netops360.scenarios.measure import (
    PingChunk,
    PollerGroup,
    PollResult,
    PollSpec,
    converged_at,
    loss_summary,
    poll_until,
    probes,
)
from netops360.scenarios.spec import (
    ScenarioSpec,
    check_params,
    load_spec,
    load_specs,
    parse_params,
)
from netops360.scenarios.topology import (
    changed_routes,
    fabric_links,
    host_pairs_via,
    routes_with_links_down,
)
from netops360.sonic.client import SonicClient
from netops360.transports.mock import MockTransport
from netops360.validation.live import CheckResult, LiveContext

from contract_fixtures import REPO_ROOT

pytestmark = [pytest.mark.unit, pytest.mark.offline]

SCENARIOS = REPO_ROOT / "scenarios"
CFG = ("sonic-cfggen", "-d", "--print-data")


@pytest.fixture(scope="module")
def gen() -> GeneratedEnv:
    return load_generated(REPO_ROOT / "intent", REPO_ROOT / "artifacts" / "generated", "full")


def _roles(g: GeneratedEnv) -> dict[str, str]:
    return {n: d.role.value for n, d in g.devices.items()}


# --------------------------------------------------------------------------- authorization


def test_authorization_refused_by_default() -> None:
    with pytest.raises(AuthorizationError, match="disabled by default"):
        authorize(False, {})
    with pytest.raises(AuthorizationError):
        authorize(False, {ALLOW_ENV: "0"})
    with pytest.raises(AuthorizationError):
        authorize(False, {ALLOW_ENV: "yes"})


def test_authorization_by_flag_or_env() -> None:
    assert "flag" in authorize(True, {})
    assert ALLOW_ENV in authorize(False, {ALLOW_ENV: "1"})


def test_cli_refuses_unauthorized_run_with_exit_4(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ALLOW_ENV, raising=False)
    res = CliRunner().invoke(
        app,
        [
            "scenario",
            "run",
            "uplink-failure",
            "--env",
            "full",
            "--param",
            "leaf=leaf1",
            "--param",
            "spine=spine1",
            "--scenarios-dir",
            str(SCENARIOS),
        ],
    )
    assert res.exit_code == 4, res.output
    assert "REFUSED" in res.output


def test_cli_list_reads_yaml_only() -> None:
    res = CliRunner().invoke(app, ["scenario", "list", "--scenarios-dir", str(SCENARIOS)])
    assert res.exit_code == 0, res.output
    assert "uplink-failure" in res.output and "fabric-isolation" in res.output


def test_cli_unknown_scenario_is_usage_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ALLOW_ENV, "1")
    res = CliRunner().invoke(
        app, ["scenario", "run", "nope", "--env", "full", "--scenarios-dir", str(SCENARIOS)]
    )
    assert res.exit_code == 2, res.output


# --------------------------------------------------------------------------- spec


def test_repo_scenarios_load_and_match_implementations() -> None:
    specs = load_specs(SCENARIOS)
    assert set(specs) == {
        "uplink-failure",
        "fabric-isolation",
        "config-drift-port",
        "frr-drift",
        "link-carrier-loss",
    }
    for s in specs.values():
        # uplink-failure is also measured on the mixed fabric (leaf3 = sonic-vm, same links)
        want = ["full", "full-gnmi"] if s.name == "uplink-failure" else ["full"]
        assert s.disruptive and s.environments == want
        impl = implementation(s.implementation)
        assert {p.id for p in s.prechecks} <= impl.precheck_ids
        assert s.restore and s.abort_conditions and s.expected


def test_spec_rejects_non_disruptive_and_name_mismatch(tmp_path: Path) -> None:
    data = (SCENARIOS / "uplink-failure.yml").read_text()
    bad = tmp_path / "uplink-failure.yml"
    bad.write_text(data.replace("disruptive: true", "disruptive: false"))
    with pytest.raises(ScenarioError, match="disruptive"):
        load_spec(bad)
    other = tmp_path / "renamed.yml"
    other.write_text(data)
    with pytest.raises(ScenarioError, match="must match the file name"):
        load_spec(other)


def test_params_parsing_and_role_check(gen: GeneratedEnv) -> None:
    spec = load_spec(SCENARIOS / "uplink-failure.yml")
    params = parse_params(["leaf=leaf1", "spine=spine1"])
    check_params(spec, params, _roles(gen))
    assert spec.blast_radius_for(params)["links"] == ["spine1-leaf1"]
    for bad in (["leaf"], ["leaf=Leaf1;rm"], ["leaf=leaf1", "leaf=leaf2"]):
        with pytest.raises(ScenarioError):
            parse_params(bad)
    with pytest.raises(ScenarioError, match="must name a spine"):
        check_params(spec, {"leaf": "leaf1", "spine": "leaf2"}, _roles(gen))
    with pytest.raises(ScenarioError, match="missing"):
        check_params(spec, {"leaf": "leaf1"}, _roles(gen))
    with pytest.raises(ScenarioError, match="unknown"):
        check_params(spec, {"leaf": "leaf1", "spine": "spine1", "x": "y"}, _roles(gen))


# --------------------------------------------------------------------------- topology math


def test_no_failure_reproduces_generated_expectations(gen: GeneratedEnv) -> None:
    assert routes_with_links_down(gen, set()) == gen.expectations["routes"]


def test_six_fabric_links(gen: GeneratedEnv) -> None:
    links = fabric_links(gen)
    assert len(links) == 6
    lk = links[("leaf1", "spine1")]
    assert (lk.leaf_port, lk.leaf_ip, lk.spine_ip) == ("Ethernet0", "10.0.0.1", "10.0.0.0")


def test_single_uplink_failure_expectations(gen: GeneratedEnv) -> None:
    nominal = routes_with_links_down(gen, set())
    deg = routes_with_links_down(gen, {("leaf1", "spine1")})
    leaf1 = {r["prefix"]: r["next_hops"] for r in deg["leaf1"]}
    assert leaf1["192.168.20.0/24"] == ["10.0.0.6"]
    assert leaf1["10.255.0.13/32"] == ["10.0.0.6"]
    assert leaf1["10.255.0.1/32"] == []  # spine1 loopback: no detour (shared spine AS)
    leaf2 = {r["prefix"]: r["next_hops"] for r in deg["leaf2"]}
    assert leaf2["192.168.10.0/24"] == ["10.0.0.8"]
    assert leaf2["192.168.30.0/24"] == ["10.0.0.2", "10.0.0.8"]  # untouched
    changed = changed_routes(nominal, deg)
    assert changed["leaf2"] == ["10.255.0.11/32", "192.168.10.0/24"]
    assert "10.255.0.1/32" in changed["leaf1"]


def test_isolation_expectations(gen: GeneratedEnv) -> None:
    iso = routes_with_links_down(gen, {("leaf3", "spine1"), ("leaf3", "spine2")})
    assert all(r["next_hops"] == [] for r in iso["leaf3"])
    leaf1 = {r["prefix"]: r["next_hops"] for r in iso["leaf1"]}
    assert leaf1["192.168.30.0/24"] == [] and leaf1["192.168.20.0/24"] == ["10.0.0.0", "10.0.0.6"]
    assert host_pairs_via(gen, "leaf3") == [
        ("host3", "host1"),
        ("host3", "host2"),
        ("host1", "host3"),
        ("host2", "host3"),
    ]


# --------------------------------------------------------------------------- measurement


class FakeClock:
    def __init__(self) -> None:
        self.t = 100.0

    def __call__(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.t += s


def test_poll_until_records_transitions_and_first_match() -> None:
    clock = FakeClock()
    values = iter(["Established", "Established", "Idle", "Idle"])
    r = poll_until(
        PollSpec("bgp", lambda: next(values), lambda v: v != "Established"),
        t0=100.0,
        timeout_s=10,
        interval_s=0.5,
        clock=clock,
        sleep=clock.sleep,
    )
    assert r.matched and r.elapsed_s == pytest.approx(1.0) and r.polls == 3
    assert [t["value"] for t in r.transitions] == ["Established", "Idle"]


def test_poll_until_times_out_and_counts_errors() -> None:
    from netops360.errors import CommandError

    clock = FakeClock()

    def probe() -> str:
        raise CommandError("redis down")

    r = poll_until(
        PollSpec("x", probe, lambda v: True),
        t0=100.0,
        timeout_s=2,
        interval_s=0.5,
        clock=clock,
        sleep=clock.sleep,
    )
    assert not r.matched and r.elapsed_s is None and r.errors == r.polls == 5


def test_poller_group_runs_concurrently_and_aborts() -> None:
    gate = threading.Event()
    import time

    g = PollerGroup(
        [PollSpec("a", lambda: 1, lambda v: v == 1), PollSpec("b", gate.is_set, bool)],
        t0=time.monotonic(),
        timeout_s=30,
        interval_s=0.01,
        clock=time.monotonic,
        sleep=time.sleep,
    )
    results = {r.name: r for r in g.abort()}
    assert results["a"].matched and not results["b"].matched
    assert converged_at(list(results.values())) is None
    assert converged_at([results["a"]]) == results["a"].elapsed_s


def test_loss_windows_from_ping_chunks() -> None:
    chunks = [
        PingChunk(10.0, 5, 5, frozenset({0, 1, 2, 3, 4}), 0),
        PingChunk(11.1, 5, 5, frozenset({0, 4}), 1),  # seq 1-3 lost
        PingChunk(12.2, 5, 5, frozenset({0, 1, 2, 3, 4}), 0),
    ]
    ps = probes(chunks, 0.2, t0=11.0)
    s = loss_summary(ps, 0.2)
    assert (s["sent"], s["lost"]) == (15, 3)
    assert len(s["loss_windows"]) == 1
    w = s["loss_windows"][0]
    assert w["start_s"] == pytest.approx(0.3) and w["duration_s"] == pytest.approx(0.6)
    assert s["last_loss_s"] == pytest.approx(0.7)
    assert loss_summary(ps, 0.2, 1.0, None)["lost"] == 0  # window after the loss
    assert loss_summary(ps, 0.2, None, 0.0)["sent"] == 5  # baseline


def test_early_exit_chunk_counts_only_sent_probes() -> None:
    ps = probes([PingChunk(0.0, 25, 2, frozenset(), 1)], 0.2, 0.0)
    assert len(ps) == 2 and not any(p.ok for p in ps)


# --------------------------------------------------------------------------- framework (fakes)


def _mock_leaf(admin_after_startup: str = "up", shutdown_rc: int = 0) -> MockTransport:
    """MockTransport fake for leaf1: CONFIG_DB admin_status flips with shutdown/startup."""
    cfg = {"PORT": {"Ethernet0": {"admin_status": "up"}}}
    m = MockTransport("leaf1")

    def set_admin(v: str) -> None:
        cfg["PORT"]["Ethernet0"]["admin_status"] = v
        m.add(CFG, (0, json.dumps(cfg)))

    set_admin("up")
    m.add(("config", "interface", "shutdown", "Ethernet0"), (shutdown_rc, ""))
    m.add(("config", "interface", "startup", "Ethernet0"), (0, ""))
    m.set_admin = set_admin  # type: ignore[attr-defined]
    m.admin_after_startup = admin_after_startup  # type: ignore[attr-defined]
    return m


@dataclass
class MockPortFlapScenario:
    """Fake scenario impl over a MockTransport leaf: shut Ethernet0, restore, verify."""

    leaf: MockTransport
    precheck_ok: bool = True
    action_raises: BaseException | None = None
    precheck_ids: frozenset[str] = frozenset(
        {"fabric-healthy", "leaf-two-uplinks-established", "target-ports-admin-up"}
    )
    calls: list[str] = field(default_factory=list)

    def prechecks(self, run: ScenarioRun) -> list[CheckResult]:
        self.calls.append("prechecks")
        return [CheckResult("pre:fake", "leaf1", self.precheck_ok)]

    def start(self, run: ScenarioRun) -> None:
        self.calls.append("start")

    def action(self, run: ScenarioRun) -> None:
        self.calls.append("action")
        run.state.setdefault("shut", []).append(("leaf1", "Ethernet0"))
        res = self.leaf.run(["config", "interface", "shutdown", "Ethernet0"])
        if not res.ok:
            raise ScenarioAbort("shutdown failed")
        self.leaf.set_admin("down")  # type: ignore[attr-defined]
        if self.action_raises is not None:
            raise self.action_raises

    def restore(self, run: ScenarioRun) -> None:
        self.calls.append("restore")
        for _, port in run.state.get("shut", []):
            self.leaf.run(["config", "interface", "startup", port])
            self.leaf.set_admin(self.leaf.admin_after_startup)  # type: ignore[attr-defined]

    def postconditions(self, run: ScenarioRun) -> list[CheckResult]:
        self.calls.append("postconditions")
        admin = SonicClient(self.leaf).config_db()["PORT"]["Ethernet0"]["admin_status"]
        return [CheckResult("post:admin-up", "leaf1", admin == "up", {"admin": admin})]

    def stop(self, run: ScenarioRun) -> None:
        self.calls.append("stop")

    def evaluate(self, run: ScenarioRun) -> list[CheckResult]:
        self.calls.append("evaluate")
        return [CheckResult("expect:fake", "leaf1", True)]


def _run(gen: GeneratedEnv, leaf: MockTransport) -> ScenarioRun:
    spec: ScenarioSpec = load_spec(SCENARIOS / "uplink-failure.yml")
    ctx = LiveContext(gen, {"leaf1": SonicClient(leaf)}, {})
    return ScenarioRun(spec, {"leaf": "leaf1", "spine": "spine1"}, ctx, ctx, echo=lambda _: None)


def _startups(m: MockTransport) -> int:
    return sum(1 for argv, _ in m.calls if argv[:3] == ("config", "interface", "startup"))


def test_happy_path_order(gen: GeneratedEnv) -> None:
    leaf = _mock_leaf()
    impl = MockPortFlapScenario(leaf)
    out = execute(impl, _run(gen, leaf))
    assert out.status == "passed" and out.aborted is None
    assert impl.calls == [
        "prechecks",
        "start",
        "action",
        "restore",
        "postconditions",
        "stop",
        "evaluate",
    ]


def test_precheck_failure_changes_nothing(gen: GeneratedEnv) -> None:
    leaf = _mock_leaf()
    impl = MockPortFlapScenario(leaf, precheck_ok=False)
    out = execute(impl, _run(gen, leaf))
    assert out.status == "precheck-failed"
    assert impl.calls == ["prechecks"] and leaf.calls == []


def test_restore_runs_in_finally_when_action_fails(gen: GeneratedEnv) -> None:
    leaf = _mock_leaf(shutdown_rc=1)
    impl = MockPortFlapScenario(leaf)
    out = execute(impl, _run(gen, leaf))
    assert out.status == "failed" and "shutdown failed" in (out.aborted or "")
    assert _startups(leaf) == 1
    assert "evaluate" in impl.calls  # restore verified, so the run is evaluated (and failed)
    assert any(r.name == "scenario-aborted" for r in out.results)


def test_restore_runs_on_operator_interrupt(gen: GeneratedEnv) -> None:
    leaf = _mock_leaf()
    impl = MockPortFlapScenario(leaf, action_raises=KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        execute(impl, _run(gen, leaf))
    assert _startups(leaf) == 1 and "stop" in impl.calls and "evaluate" not in impl.calls


def test_recovery_required_when_restore_postconditions_fail(gen: GeneratedEnv) -> None:
    leaf = _mock_leaf(admin_after_startup="down")
    impl = MockPortFlapScenario(leaf)
    with pytest.raises(RecoveryRequiredError, match="post:admin-up"):
        execute(impl, _run(gen, leaf))
    assert _startups(leaf) == 1 and "stop" in impl.calls and "evaluate" not in impl.calls


# --------------------------------------------------------------------------- real helpers on fakes


def test_real_startup_ports_raises_recovery_required(gen: GeneratedEnv) -> None:
    leaf = _mock_leaf()
    leaf.set_admin("down")  # type: ignore[attr-defined]  # startup "succeeds" but port stays down
    run = _run(gen, leaf)
    run.state["shut"] = [("leaf1", "Ethernet0")]
    with pytest.raises(RecoveryRequiredError, match="admin_status='down'"):
        startup_ports(run)
    assert _startups(leaf) == 1


def test_real_shut_ports_registers_port_before_failing_command(gen: GeneratedEnv) -> None:
    leaf = _mock_leaf(shutdown_rc=1)
    run = _run(gen, leaf)
    g = PollerGroup([], t0=0, timeout_s=0, interval_s=0, clock=lambda: 0.0, sleep=lambda _: None)
    with pytest.raises(ScenarioAbort, match="rc=1"):
        shut_ports(run, "leaf1", ["Ethernet0"], g)
    assert run.state["shut"] == [("leaf1", "Ethernet0")]  # restore will still cover it


def test_ping_stream_chunk_parses_mock_host_output() -> None:
    from ipaddress import IPv4Address

    from netops360.scenarios.measure import PingStream

    out = (
        "PING 192.168.20.10 (192.168.20.10) from 192.168.10.10: 56 data bytes\n"
        "64 bytes from 192.168.20.10: seq=0 ttl=61 time=0.4 ms\n"
        "64 bytes from 192.168.20.10: seq=2 ttl=61 time=0.4 ms\n\n"
        "--- 192.168.20.10 ping statistics ---\n"
        "3 packets transmitted, 2 packets received, 33% packet loss\n"
    )
    argv = ("ping", "-c", "3", "-i", "0.2", "-W", "1", "-I", "192.168.10.10", "192.168.20.10")
    host = HostClient(MockTransport("host1", {argv: (1, out)}))
    s = PingStream(
        host,
        IPv4Address("192.168.10.10"),
        IPv4Address("192.168.20.10"),
        "h1-h2",
        0.2,
        3,
        lambda: 5.0,
    )
    c = s.run_one()
    assert (c.transmitted, c.received_seqs) == (3, frozenset({0, 2}))
    assert [p.ok for p in probes(s.chunks, 0.2, 5.0)] == [True, False, True]


def test_poll_result_dict_is_json_ready() -> None:
    r = PollResult("x", True, 1.23456, 3, 0, [{"t_s": 0.1, "value": "a"}], "a")
    assert json.loads(json.dumps(r.as_dict()))["elapsed_s"] == 1.235
