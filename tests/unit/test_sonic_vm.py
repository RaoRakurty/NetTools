"""sonic-vm support: command variants, transport selection, single BGP writer, batching.

Device outputs are scripted with MockTransport (offline-only fixture). Shapes
follow outputs captured live from leaf3 (sonic-vm 202511 build 1290417) in the
full-gnmi lab on 2026-11-29 (artifacts/evidence/full-gnmi-2026-11-29/).
"""

from __future__ import annotations

import copy
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from netops360.deployment.fencing import is_write
from netops360.errors import CommandError, RecoveryRequiredError, TransportError
from netops360.jobs.worker import docker_transport
from netops360.lab import session
from netops360.lab.generated import GeneratedEnv, load_generated
from netops360.sonic.apply import (
    APPLIED,
    NOOP,
    ensure_single_bgp_writer,
    single_writer_patch,
)
from netops360.sonic.client import SonicClient
from netops360.sonic.frr_config import compute_delta, parse_frr_config
from netops360.telemetry.collector import collect_device, targets_from_generated
from netops360.transports.base import (
    DEFAULT_TIMEOUT_S,
    CommandResult,
    TransportCapabilities,
    TransportIdentity,
)
from netops360.transports.docker_exec import DockerExecTransport
from netops360.transports.mock import MockTransport
from netops360.transports.sonic_vm import (
    DIGEST_SCRIPT,
    SERVICES_SCRIPT,
    VTYSH_FILE_SCRIPT,
    SonicVmTransport,
    split_batch,
    translate,
)
from netops360.validation.live import REQUIRED_SERVICES, check_services

from contract_fixtures import REPO_ROOT

pytestmark = [pytest.mark.unit, pytest.mark.offline]

VM_FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "contract"
GEN_GNMI: GeneratedEnv = load_generated(
    REPO_ROOT / "intent", REPO_ROOT / "artifacts" / "generated", "full-gnmi"
)
CFG = ("sonic-cfggen", "-d", "--print-data")
PS = ("ps", "-eo", "args")


class VmMock(MockTransport):
    """MockTransport that reports platform sonic-vm (canonical argv, like the adapter)."""

    @property
    def capabilities(self) -> TransportCapabilities:
        return TransportCapabilities(stdin=True, platform="sonic-vm")


# --------------------------------------------------------------------------- translate


def test_translate_command_variants() -> None:
    assert translate(["config", "apply-patch", "-d", "/tmp/netops360/p.json"]) == [
        "sudo", "-n", "config", "apply-patch", "-d", "/tmp/netops360/p.json",
    ]  # fmt: skip
    assert translate(["systemctl", "restart", "bgp"]) == [
        "sudo",
        "-n",
        "systemctl",
        "restart",
        "bgp",
    ]
    assert translate(["supervisorctl", "status"]) == [
        "sh", "-c", SERVICES_SCRIPT, "sh", "database", "swss", "syncd", "bgp",
    ]  # fmt: skip
    assert translate(["supervisorctl", "stop", "bgpcfgd"]) == [
        "docker", "exec", "bgp", "supervisorctl", "stop", "bgpcfgd",
    ]  # fmt: skip
    assert translate(["vtysh", "-f", "/tmp/netops360/frr-delta-x.conf"]) == [
        "sh", "-c", VTYSH_FILE_SCRIPT, "sh", "/tmp/netops360/frr-delta-x.conf",
    ]  # fmt: skip
    assert translate(["cat", "/etc/frr/frr.conf"]) == [
        "docker", "exec", "bgp", "cat", "/etc/frr/frr.conf",
    ]  # fmt: skip
    assert translate(["cat", "/usr/share/sonic/hwsku/lanemap.ini"])[:3] == [
        "docker",
        "exec",
        "swss",
    ]
    assert translate(["sha256sum", "/etc/sonic/config_db.json", "/etc/frr/frr.conf"]) == [
        "sh", "-c", DIGEST_SCRIPT, "sh", "/etc/sonic/config_db.json", "/etc/frr/frr.conf",
    ]  # fmt: skip
    # observed to work unchanged as admin
    for same in (
        ["vtysh", "-c", "show running-config"],
        ["redis-cli", "-n", "0", "HGETALL", "PORT_TABLE:Ethernet0"],
        ["sonic-cfggen", "-d", "--print-data"],
        ["ip", "-j", "addr"],
        ["cat", "/etc/sonic/sonic_version.yml"],
    ):
        assert translate(same) == same


def test_translate_refuses_unknown_program_and_unsafe_path() -> None:
    with pytest.raises(CommandError):
        translate(["supervisorctl", "restart", "orchagent"])
    with pytest.raises(ValueError, match="staging path"):
        translate(["vtysh", "-f", "/etc/passwd"])
    with pytest.raises(ValueError, match="staging path"):
        translate(["vtysh", "-f", "/tmp/netops360/x; reboot"])


def test_scripts_take_paths_as_positional_parameters_only() -> None:
    for script in (SERVICES_SCRIPT, VTYSH_FILE_SCRIPT, DIGEST_SCRIPT):
        assert "/tmp/netops360" not in script
        assert "$1" in script or '"$@"' in script


def test_adapter_rewrites_and_reports_real_argv() -> None:
    inner = MockTransport("leaf3")
    vm_status = (
        "dependent-startup                EXITED    Nov 29 10:16 AM\n"
        "redis                            RUNNING   pid 49, uptime 0:05:55\n"
        "orchagent                        RUNNING   pid 54, uptime 0:05:22\n"
    )
    inner.add(translate(["supervisorctl", "status"]), (3, vm_status))
    t = SonicVmTransport(inner)
    assert t.capabilities.platform == "sonic-vm"
    res = t.run(["supervisorctl", "status"])
    assert res.returncode == 3
    assert res.argv[:2] == ("sh", "-c")  # evidence shows the executed command
    svc = SonicClient(t).services()
    assert svc["redis-server"] == "RUNNING" and "redis" not in svc
    assert svc["orchagent"] == "RUNNING"


def test_fencing_sees_canonical_argv_above_the_adapter() -> None:
    # FencedTransport / _DropFrrWrites wrap the platform transport, so they classify the
    # canonical command; the sonic-vm rewrite happens below them.
    assert is_write(["vtysh", "-f", "/tmp/netops360/frr-delta-x.conf"])
    assert is_write(["config", "apply-patch", "/tmp/netops360/p.json"])
    assert is_write(["systemctl", "restart", "bgp"])
    assert is_write(["supervisorctl", "stop", "bgpcfgd"])
    assert not is_write(["supervisorctl", "status"])
    assert not is_write(["config", "list-checkpoints"])


# --------------------------------------------------------------------------- batch


class ScriptedInner:
    """Fake SSH transport: answers the one batch script with framed sections."""

    def __init__(self, sections: list[tuple[int, str]], tail: str = "") -> None:
        self.sections = sections
        self.tail = tail
        self.calls: list[tuple[tuple[str, ...], str | None]] = []

    @property
    def identity(self) -> TransportIdentity:
        return TransportIdentity("ssh", "leaf3", "admin@172.30.100.23")

    @property
    def capabilities(self) -> TransportCapabilities:
        return TransportCapabilities(stdin=True, platform="sonic-vm")

    def run(
        self, argv: Sequence[str], *, stdin: str | None = None, timeout: float = DEFAULT_TIMEOUT_S
    ) -> CommandResult:
        self.calls.append((tuple(argv), stdin))
        out = "".join(
            f"{text}\n@@NETOPS360-BATCH@@ {i} {rc}\n" for i, (rc, text) in enumerate(self.sections)
        )
        return CommandResult(tuple(argv), 0, out + self.tail, "", 0.5)


def test_run_batch_one_exec_framed_results_and_stdin_routing() -> None:
    inner = ScriptedInner(
        [(3, "redis RUNNING pid 1, uptime 0:01:00\n"), (0, "up\nup\n"), (0, "[]")]
    )
    t = SonicVmTransport(inner)
    res = t.run_batch(
        [["supervisorctl", "status"], ["redis-cli", "-n", "0"], ["ip", "-j", "-s", "link"]],
        stdin_index=1,
        stdin="HMGET PORT_TABLE:Ethernet0 admin_status oper_status\n",
    )
    assert len(inner.calls) == 1
    argv, stdin = inner.calls[0]
    assert argv[:2] == ("sh", "-c") and stdin is not None
    script = argv[2]
    lines = script.strip().splitlines()
    assert "</dev/null" in lines[0] and "</dev/null" not in lines[1] and "</dev/null" in lines[2]
    assert [r.returncode for r in res] == [3, 0, 0]
    assert res[0].stdout.startswith("redis-server RUNNING")  # alias applied per section
    assert res[1].stdout == "up\nup\n" and res[2].stdout == "[]"


def test_split_batch_fails_closed_on_missing_section() -> None:
    res = CommandResult(("sh",), 255, "x\n@@NETOPS360-BATCH@@ 0 0\n", "ssh: timeout", 1.0)
    with pytest.raises(CommandError, match="1/2 sections"):
        split_batch(res, 2)


class BatchingFake:
    """Implements run_batch over a scripted MockTransport and counts remote execs."""

    def __init__(self, inner: MockTransport) -> None:
        self.inner = inner
        self.execs = 0

    @property
    def identity(self) -> TransportIdentity:
        return self.inner.identity

    @property
    def capabilities(self) -> TransportCapabilities:
        return TransportCapabilities(stdin=True, platform="sonic-vm")

    def run(
        self, argv: Sequence[str], *, stdin: str | None = None, timeout: float = DEFAULT_TIMEOUT_S
    ) -> CommandResult:
        self.execs += 1
        return self.inner.run(argv, stdin=stdin, timeout=timeout)

    def run_batch(
        self,
        commands: Sequence[Sequence[str]],
        *,
        stdin_index: int | None = None,
        stdin: str | None = None,
        timeout: float = DEFAULT_TIMEOUT_S,
    ) -> list[CommandResult]:
        self.execs += 1
        return [
            self.inner.run(c, stdin=stdin if i == stdin_index else None)
            for i, c in enumerate(commands)
        ]


def test_exporter_collects_a_sonic_vm_device_in_one_exec() -> None:
    from test_telemetry_exporter import FakeDevice, InSyncGen

    target = {t.name: t for t in targets_from_generated(GEN_GNMI, ["leaf3"])}["leaf3"]
    plain = collect_device(target, FakeDevice(target).transport(), InSyncGen(), timeout_s=10)
    batched_t = BatchingFake(FakeDevice(target).transport())
    batched = collect_device(target, batched_t, InSyncGen(), timeout_s=10)
    assert batched_t.execs == 1
    assert batched.complete and plain.complete
    for attr in ("services", "ports", "counters", "peers", "established", "routes", "drift"):
        assert getattr(batched, attr) == getattr(plain, attr), attr
    assert batched.validation == plain.validation


def test_exporter_falls_back_to_per_stage_reads_when_batch_fails() -> None:
    from test_telemetry_exporter import FakeDevice

    target = {t.name: t for t in targets_from_generated(GEN_GNMI, ["leaf3"])}["leaf3"]

    class Broken(BatchingFake):
        def run_batch(self, *a: Any, **k: Any) -> list[CommandResult]:
            raise TransportError("ssh to admin@172.30.100.23 failed: Connection refused")

    t = Broken(FakeDevice(target).transport())
    snap = collect_device(target, t, None, timeout_s=10)
    assert snap.up and t.execs == 5  # services, ports, counters, bgp, routes individually


# --------------------------------------------------------------------------- transport selection


def test_switch_transport_selected_by_platform_kind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = tmp_path / "id_ed25519"
    key.write_text("k")
    monkeypatch.setattr(session, "SONIC_VM_IDENTITY", key)
    leaf3 = docker_transport(GEN_GNMI, "leaf3")
    assert isinstance(leaf3, SonicVmTransport)
    assert leaf3.identity.kind == "ssh" and leaf3.identity.target == "admin@172.30.100.23"
    assert leaf3.capabilities.platform == "sonic-vm"
    for dev in ("spine1", "spine2", "leaf1", "leaf2"):
        t = docker_transport(GEN_GNMI, dev)
        assert isinstance(t, DockerExecTransport)
        assert t.identity.target == f"clab-netops360-full-gnmi-{dev}"
    host = docker_transport(GEN_GNMI, "host3")
    assert isinstance(host, DockerExecTransport) and host.capabilities.platform == "linux"
    switches, _ = session.make_clients(GEN_GNMI, None)
    assert switches["leaf3"].is_vm and not switches["leaf1"].is_vm


def test_sonic_vm_without_ssh_key_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(session, "SONIC_VM_IDENTITY", tmp_path / "absent")
    with pytest.raises(TransportError, match="netops ssh bootstrap"):
        session.switch_transport("full-gnmi", GEN_GNMI.devices["leaf3"])
    odd = GEN_GNMI.devices["leaf1"].model_copy(update={"platform_kind": "sonic-hw"})
    with pytest.raises(TransportError, match="no transport"):
        session.switch_transport("full-gnmi", odd)


def test_evidence_platform_tag() -> None:
    assert session.evidence_platform(GEN_GNMI) == "sonic-vm+sonic-vs"
    full = load_generated(REPO_ROOT / "intent", REPO_ROOT / "artifacts" / "generated", "full")
    assert session.evidence_platform(full) == "sonic-vs"


# --------------------------------------------------------------------------- single writer

FACTORY_META = {
    "bgp_asn": "65100",
    "hostname": "sonic",
    "hwsku": "Force10-S6000",
    "platform": "x86_64-kvm_x86_64-r0",
    "type": "LeafRouter",
}


def _factory_config() -> dict[str, Any]:
    return {
        "DEVICE_METADATA": {"localhost": dict(FACTORY_META)},
        "BGP_NEIGHBOR": {"10.0.0.1": {"asn": "65200", "name": "ARISTA01T2"}},
        "BGP_DEVICE_GLOBAL": {"STATE": {"tsa_enabled": "false"}},
    }


def _owned_config() -> dict[str, Any]:
    cfg = _factory_config()
    cfg["DEVICE_METADATA"]["localhost"].update(
        bgp_asn="65003", docker_routing_config_mode="split-unified"
    )
    del cfg["BGP_NEIGHBOR"]
    return cfg


def test_single_writer_patch_from_factory_state() -> None:
    cand = GEN_GNMI.candidate_config_db("leaf3")
    ops = single_writer_patch(_factory_config(), cand)
    assert ops == [
        {"op": "add", "path": "/DEVICE_METADATA/localhost/docker_routing_config_mode",
         "value": "split-unified"},
        {"op": "replace", "path": "/DEVICE_METADATA/localhost/bgp_asn", "value": "65003"},
        {"op": "remove", "path": "/BGP_NEIGHBOR"},
    ]  # fmt: skip
    assert single_writer_patch(_owned_config(), cand) == []
    other_mode = _owned_config()
    other_mode["DEVICE_METADATA"]["localhost"]["docker_routing_config_mode"] = "separated"
    assert single_writer_patch(other_mode, cand)[0]["op"] == "replace"


SVC_READY = (
    "zebra RUNNING pid 1, uptime 0:00:10\nbgpd RUNNING pid 2, uptime 0:00:10\n"
    "staticd RUNNING pid 3, uptime 0:00:10\n"
)
RUN_SPLIT = "frr version 10.4.1\nservice integrated-vtysh-config\n!\nend\n"
RUN_SEPARATED = "frr version 10.4.1\nno service integrated-vtysh-config\n!\nend\n"
PS_WITH = "COMMAND\n/usr/lib/frr/bgpd -A 127.0.0.1\n/usr/bin/python3 /usr/local/bin/bgpcfgd\n"
PS_WITHOUT = "COMMAND\n/usr/lib/frr/bgpd -A 127.0.0.1\n"


def test_single_writer_from_factory_restarts_bgp_and_stops_bgpcfgd() -> None:
    m = VmMock("leaf3")
    m.add(CFG, [(0, json.dumps(_factory_config())), (0, json.dumps(_owned_config()))])
    m.add(["config", "apply-patch", "-d", "/tmp/netops360/bgp-writer-r1.json"], (0, ""))
    m.add(["config", "apply-patch", "/tmp/netops360/bgp-writer-r1.json"], (0, ""))
    m.add(["systemctl", "reset-failed", "bgp"], (0, ""))
    m.add(["systemctl", "restart", "bgp"], (0, ""))
    m.add(["supervisorctl", "status"], [(3, "bgpd STARTING\n"), (3, SVC_READY)])
    m.add(["vtysh", "-c", "show running-config"], [(0, RUN_SEPARATED), (0, RUN_SPLIT)])
    m.add(PS, [(0, PS_WITH), (0, PS_WITHOUT)])
    m.add(["supervisorctl", "stop", "bgpcfgd"], (0, "bgpcfgd: stopped\n"))
    clock = iter(float(i) for i in range(100))
    out = ensure_single_bgp_writer(
        SonicClient(m), GEN_GNMI.candidate_config_db("leaf3"), "r1",
        sleep=lambda s: None, clock=lambda: next(clock),
    )  # fmt: skip
    assert out.status == APPLIED, out
    assert out.detail["routing_mode_before"] == "unset"
    assert out.detail["bgp_config_daemons_before"] == ["bgpcfgd"]
    assert out.detail["bgp_config_daemons_after"] == []
    argvs = [c[0] for c in m.calls]
    order = [
        argvs.index(("config", "apply-patch", "-d", "/tmp/netops360/bgp-writer-r1.json")),
        argvs.index(("config", "apply-patch", "/tmp/netops360/bgp-writer-r1.json")),
        argvs.index(("systemctl", "restart", "bgp")),
        argvs.index(("supervisorctl", "stop", "bgpcfgd")),
    ]
    assert order == sorted(order)
    tee = next(c for c in m.calls if c[0][0] == "tee")
    assert json.loads(tee[1] or "[]") == single_writer_patch(
        _factory_config(), GEN_GNMI.candidate_config_db("leaf3")
    )


def test_single_writer_is_noop_when_already_owned() -> None:
    m = VmMock("leaf3")
    m.add(CFG, (0, json.dumps(_owned_config())))
    m.add(PS, (0, PS_WITHOUT))
    out = ensure_single_bgp_writer(SonicClient(m), GEN_GNMI.candidate_config_db("leaf3"), "r2")
    assert out.status == NOOP
    assert all(is_write(c[0]) is False for c in m.calls)


def test_single_writer_stops_bgpcfgd_after_container_restart_without_restarting() -> None:
    m = VmMock("leaf3")
    m.add(CFG, (0, json.dumps(_owned_config())))
    m.add(PS, [(0, PS_WITH), (0, PS_WITHOUT)])
    m.add(["supervisorctl", "stop", "bgpcfgd"], (0, "bgpcfgd: stopped\n"))
    out = ensure_single_bgp_writer(SonicClient(m), GEN_GNMI.candidate_config_db("leaf3"), "r3")
    assert out.status == APPLIED
    assert ("systemctl", "restart", "bgp") not in [c[0] for c in m.calls]


def test_single_writer_unreflected_patch_is_recovery_required() -> None:
    m = VmMock("leaf3")
    m.add(CFG, (0, json.dumps(_factory_config())))  # patch "applied" but nothing changed
    m.add(["config", "apply-patch", "-d", "/tmp/netops360/bgp-writer-r4.json"], (0, ""))
    m.add(["config", "apply-patch", "/tmp/netops360/bgp-writer-r4.json"], (2, ""))
    with pytest.raises(RecoveryRequiredError, match="not reflected"):
        ensure_single_bgp_writer(SonicClient(m), GEN_GNMI.candidate_config_db("leaf3"), "r4")


def test_single_writer_skipped_on_sonic_vs() -> None:
    m = MockTransport("leaf1")
    out = ensure_single_bgp_writer(SonicClient(m), GEN_GNMI.candidate_config_db("leaf1"), "r5")
    assert out.status == NOOP and "skipped" in out.detail and m.calls == []


def test_services_check_flags_bgpcfgd_on_sonic_vm() -> None:
    status = "\n".join(f"{s} RUNNING pid 1, uptime 0:01:00" for s in REQUIRED_SERVICES) + "\n"
    for ps, mode, ok in (
        (PS_WITHOUT, "split-unified", True),
        (PS_WITH, "split-unified", False),
        (PS_WITHOUT, None, False),
    ):
        cfg = _owned_config()
        if mode is None:
            del cfg["DEVICE_METADATA"]["localhost"]["docker_routing_config_mode"]
        m = VmMock("leaf3")
        m.add(["supervisorctl", "status"], (0, status))
        m.add(PS, (0, ps))
        m.add(CFG, (0, json.dumps(cfg)))
        r = check_services(SonicClient(m))
        assert r.passed is ok, r.detail
    vs = MockTransport("leaf1")
    vs.add(["supervisorctl", "status"], (0, status))
    assert check_services(SonicClient(vs)).passed  # sonic-vs path unchanged (no ps/CONFIG_DB)


# --------------------------------------------------------------------------- FRR differ


def test_differ_replaces_factory_bgp_instance_with_other_asn() -> None:
    """Real sonic-vm factory FRR (bgpcfgd-rendered, router bgp 65100) -> intent (65003)."""
    factory = (
        VM_FIXTURES / "sonic-vm-202511-1290417" / "frr_running_config.factory.txt"
    ).read_text()
    cand = GEN_GNMI.candidate_frr("leaf3")
    running = parse_frr_config(factory)
    assert running.bgp is not None and running.bgp.asn == 65100
    delta = compute_delta(running, parse_frr_config(cand))
    assert "no router bgp 65100" in delta
    assert delta.index("no router bgp 65100") < delta.index("router bgp 65003")
    # factory route-maps/prefix-lists are owned constructs not in intent: removed at the end
    assert "no route-map RM_SET_SRC permit 10" in delta
    assert delta[-2:] == [
        "no ip prefix-list DEFAULT_IPV4 seq 5 permit 0.0.0.0/0",
        "no ip prefix-list PL_LoopbackV4 seq 5 permit 10.1.0.1/32",
    ]
    # bgpcfgd's zebra reference to RM_SET_SRC is owned too and goes BEFORE the route-map,
    # otherwise zebra denies every BGP route (observed: all BGP routes "inactive")
    assert delta.index("no ip protocol bgp route-map RM_SET_SRC") < delta.index(
        "no route-map RM_SET_SRC permit 10"
    )
    # unowned lines (community-lists, nht, ipv6 prefix-lists) are never touched
    assert not any("community-list" in d or "nht" in d or "ipv6" in d for d in delta)
    after = copy.deepcopy(cand)
    assert compute_delta(parse_frr_config(after), parse_frr_config(cand)) == []


def test_ip_protocol_route_map_lines_are_owned() -> None:
    run = parse_frr_config("ip protocol bgp route-map OLD\nip protocol static route-map S\n")
    cand = parse_frr_config("ip protocol bgp route-map NEW\n")
    assert run.ip_protocols == {
        "bgp": "ip protocol bgp route-map OLD",
        "static": "ip protocol static route-map S",
    }
    assert compute_delta(run, cand) == [
        "ip protocol bgp route-map NEW",
        "no ip protocol static route-map S",
    ]
    assert compute_delta(cand, cand) == []


def test_hgetall_keeps_trailing_empty_value() -> None:
    from netops360.sonic.parsers import parse_redis_hgetall

    # sonic-vm APPL_DB PORT_TABLE:Ethernet0 (trimmed): last field has an empty value
    text = "admin_status\nup\noper_status\nup\ndescription\n\n"
    assert parse_redis_hgetall(text) == {
        "admin_status": "up", "oper_status": "up", "description": "",
    }  # fmt: skip
    assert parse_redis_hgetall("\n") == {}
    assert parse_redis_hgetall("a\nb\n") == {"a": "b"}


def test_executor_write_path_for_leaf3_is_fenced_canonical_then_ssh_variant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The executor stacks Fenced(Recording(tf(gen, dev))); with the worker's tf the leaf3
    stack ends in SSH, the fence sees the canonical write, SSH gets the sonic-vm variant."""
    from netops360.deployment.executor import _DropFrrWrites
    from netops360.deployment.fencing import FencedTransport
    from netops360.transports.base import RecordingTransport

    key = tmp_path / "id_ed25519"
    key.write_text("k")
    monkeypatch.setattr(session, "SONIC_VM_IDENTITY", key)
    leaf3 = docker_transport(GEN_GNMI, "leaf3")
    assert isinstance(leaf3, SonicVmTransport)
    sent: list[list[str]] = []

    def fake_ssh(argv: list[str], stdin: str | None, timeout: float, env: Any) -> Any:
        sent.append(argv)
        return 0, "", ""

    leaf3._inner._runner = fake_ssh  # type: ignore[attr-defined]  # offline: no network
    fences: list[str] = []
    recorded: list[tuple[str, ...]] = []
    stack = FencedTransport(
        RecordingTransport(leaf3, lambda ident, res: recorded.append(res.argv)),
        lambda: fences.append("checked"),
    )
    stack.run(["vtysh", "-f", "/tmp/netops360/frr-delta-job.conf"])
    assert fences == ["checked"] and stack.writes == 1
    remote = sent[-1][-1]  # ssh ... admin@172.30.100.23 '<shlex-joined argv>'
    assert sent[-1][-2] == "admin@172.30.100.23"
    assert remote.startswith("sh -c ") and "frr-delta-job.conf" in remote
    assert recorded[-1][:2] == ("sh", "-c")  # evidence shows the executed sonic-vm command
    stack.run(["config", "rollback", "plan-1"])
    assert sent[-1][-1] == "sudo -n config rollback plan-1"
    # rollback fault hook (drops FRR writes) still recognises the canonical command
    dropper = _DropFrrWrites(stack)
    dropper.run(["vtysh", "-f", "/tmp/netops360/rb.conf"])
    assert dropper.dropped == [("vtysh", "-f", "/tmp/netops360/rb.conf")]
