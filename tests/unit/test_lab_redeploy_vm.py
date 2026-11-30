"""sonic-vm phases of ``netops lab redeploy-node`` (``lab.redeploy_vm``): wiring of
host-key forget, SSH key bootstrap, server cert reuse and gNMI TLS. Injected fakes
only; no ssh, ssh-keygen, openssl or Docker is run."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from netops360.errors import CommandError, LabError
from netops360.evidence.bundle import EvidenceRecorder
from netops360.inventory.loader import load_and_validate
from netops360.lab.generated import GeneratedEnv, load_generated
from netops360.lab.pki import CertInfo, LabPki, LeafPaths
from netops360.lab.redeploy_vm import TLS_PHASE_PREFIX, gnmi_target, sonic_vm_hooks
from netops360.rendering.generator import render_environment, write_environment
from netops360.telemetry.gnmi_target import ResolvedTarget
from netops360.transports.base import RecordingTransport, Transport
from netops360.transports.mock import MockTransport
from netops360.transports.ssh import KeyAuthResult, write_credentials_file

from intent_fixtures import REPO_INTENT

pytestmark = [pytest.mark.unit, pytest.mark.offline]

LEAF3_IP = "172.30.100.23"


@pytest.fixture
def gen_vm(tmp_path: Path) -> GeneratedEnv:
    out = tmp_path / "generated"
    env = "full-gnmi"
    write_environment(render_environment(load_and_validate(REPO_INTENT), env), out / env)
    return load_generated(REPO_INTENT, out, env)


@pytest.fixture
def target() -> ResolvedTarget:
    return gnmi_target(REPO_INTENT, "full-gnmi", "leaf3") or pytest.fail("leaf3 not a target")


class FakePki(LabPki):
    """Unit-test fixture: a LabPki whose openssl-backed checks are scripted."""

    def __init__(self, root: Path, problem: str | None = None, *, ca: bool = True) -> None:
        super().__init__(root, runner=lambda argv: (99, "", "openssl must not run"))
        self.problem = problem
        self.ensured: list[tuple[str, str]] = []
        if ca:
            self.ca_cert.parent.mkdir(parents=True)
            self.ca_cert.write_text("CA-PEM")
            self.ca_key.write_text("CA-KEY")
        leaf = self.server("leaf3")
        leaf.key.parent.mkdir(parents=True)
        leaf.cert.write_text("CERT-PEM")
        leaf.key.write_text("KEY-PEM")

    def server_cert_problem(self, name: str, ip: str, *, min_valid_s: int = 0) -> str | None:
        return self.problem

    def ensure_server(self, name: str, ip: str) -> tuple[LeafPaths, str]:
        self.ensured.append((name, ip))
        return self.server(name), "reused" if self.problem is None else f"issued: {self.problem}"

    def info(self, cert: Path) -> CertInfo:
        return CertInfo(cert, "CN = leaf3", "CN = CA", "Jan 1 2027", f"IP Address:{LEAF3_IP}", "AB")


class Seams:
    """Unit-test fixture: records every call through the injected seams."""

    def __init__(self, tmp_path: Path, *, sudo_ok: bool = True) -> None:
        self.forgotten: list[tuple[str, Path]] = []
        self.key_auth_calls: list[dict[str, Any]] = []
        self.tls_calls: list[dict[str, Any]] = []
        self.sudo_ok = sudo_ok
        self.tls_result: bool | Exception = True
        self.credentials = tmp_path / "secrets" / "creds"
        write_credentials_file(self.credentials, "admin", "unit-test-only")
        self.known_hosts = tmp_path / "kh"
        self.ssh = MockTransport("leaf3")

    def forget(self, host: str, known_hosts: Path) -> bool:
        self.forgotten.append((host, known_hosts))
        return True

    def key_auth(self, device: str, host: str, **kw: Any) -> KeyAuthResult:
        self.key_auth_calls.append({"device": device, "host": host, **kw})
        t = kw["wrap"](MockTransport(device, {("true",): (0, "")}))
        t.run(["true"])  # proves the wrap records into the redeploy evidence
        return KeyAuthResult("admin", host, self.sudo_ok)

    def enable_tls(
        self, transport: Transport, rec: EvidenceRecorder, device: str, **kw: Any
    ) -> bool:
        self.tls_calls.append({"transport": transport, "device": device, **kw})
        if isinstance(self.tls_result, Exception):
            raise self.tls_result
        return self.tls_result

    def build(
        self, gen: GeneratedEnv, target: ResolvedTarget | None, pki: LabPki, **kw: Any
    ) -> Any:
        return sonic_vm_hooks(
            gen, "leaf3", target, ssh_wait_s=900, credentials=self.credentials,
            identity=Path("unused-key"), known_hosts=self.known_hosts, pki=pki,
            echo=lambda _: None, forget=self.forget, key_auth=self.key_auth,
            enable_tls=self.enable_tls, ssh_transport=lambda _t: self.ssh,
            which=kw.get("which", lambda tool: f"/usr/bin/{tool}"),
        )  # fmt: skip


def recorder(tmp_path: Path) -> EvidenceRecorder:
    return EvidenceRecorder(
        tmp_path / "ev", environment="full-gnmi", operation="t", git=lambda _: {}
    )


def test_only_sonic_vm_nodes_get_vm_hooks(tmp_path: Path, gen_vm: GeneratedEnv) -> None:
    with pytest.raises(LabError, match="not sonic-vm"):
        sonic_vm_hooks(gen_vm, "leaf1", None)
    assert gnmi_target(REPO_INTENT, "full-gnmi", "leaf1") is None  # sonic-vs: not a target


def test_precheck_passes_with_credentials_and_reusable_cert(
    tmp_path: Path, gen_vm: GeneratedEnv, target: ResolvedTarget
) -> None:
    s = Seams(tmp_path)
    s.build(gen_vm, target, FakePki(tmp_path / "pki")).precheck("leaf3")


def test_precheck_refusals(tmp_path: Path, gen_vm: GeneratedEnv, target: ResolvedTarget) -> None:
    s = Seams(tmp_path)
    pki = FakePki(tmp_path / "pki")
    no_ssh = s.build(gen_vm, target, pki, which=lambda tool: None)
    with pytest.raises(LabError, match="ssh not found"):
        no_ssh.precheck("leaf3")
    s.credentials.chmod(0o644)
    with pytest.raises(LabError, match="credentials"):
        s.build(gen_vm, target, pki).precheck("leaf3")
    s.credentials.chmod(0o600)
    with pytest.raises(LabError, match="no lab CA"):
        s.build(gen_vm, target, FakePki(tmp_path / "pki2", ca=False)).precheck("leaf3")
    stale = FakePki(tmp_path / "pki3", "SAN lacks IP Address:172.30.100.23")
    stale.ca_key.unlink()
    with pytest.raises(LabError, match="CA key"):
        s.build(gen_vm, target, stale).precheck("leaf3")
    # an unusable cert is fine when the CA key can issue a new one
    s.build(gen_vm, target, FakePki(tmp_path / "pki4", "expired")).precheck("leaf3")
    # not a gNMI target: no PKI needed at all
    s.build(gen_vm, None, FakePki(tmp_path / "pki5", ca=False)).precheck("leaf3")


def test_forget_and_rekey_use_the_nodes_address_and_wait(
    tmp_path: Path, gen_vm: GeneratedEnv, target: ResolvedTarget
) -> None:
    s = Seams(tmp_path)
    hooks = s.build(gen_vm, target, FakePki(tmp_path / "pki"))
    rec = recorder(tmp_path)
    assert hooks.forget_host_key("leaf3", rec) is True
    assert s.forgotten == [(LEAF3_IP, s.known_hosts)]
    assert hooks.ssh_rekey("leaf3", rec) is True
    call = s.key_auth_calls[0]
    assert (call["device"], call["host"], call["wait_s"]) == ("leaf3", LEAF3_IP, 900)
    assert call["credentials"] == s.credentials and call["known_hosts"] == s.known_hosts
    assert rec.results[-1]["check"] == "vm-ssh-key-auth" and rec.results[-1]["passed"]
    assert rec._ops and rec._ops[0]["argv"] == ["true"]  # recorded via the wrap


def test_rekey_without_passwordless_sudo_fails(
    tmp_path: Path, gen_vm: GeneratedEnv, target: ResolvedTarget
) -> None:
    s = Seams(tmp_path, sudo_ok=False)
    rec = recorder(tmp_path)
    assert s.build(gen_vm, target, FakePki(tmp_path / "pki")).ssh_rekey("leaf3", rec) is False
    assert rec.results[-1]["detail"]["passwordless_sudo"] is False


def test_gnmi_tls_reuses_cert_and_installs_over_recorded_ssh(
    tmp_path: Path, gen_vm: GeneratedEnv, target: ResolvedTarget
) -> None:
    s = Seams(tmp_path)
    pki = FakePki(tmp_path / "pki")
    hooks = s.build(gen_vm, target, pki)
    assert hooks.gnmi_tls is not None
    rec = recorder(tmp_path)
    assert hooks.gnmi_tls("leaf3", rec) is True
    assert pki.ensured == [("leaf3", LEAF3_IP)]
    cert = rec.results[0]
    assert cert["check"] == "gnmi-server-cert" and cert["detail"]["action"] == "reused"
    assert "KEY-PEM" not in str(rec.results)  # key material never in evidence
    call = s.tls_calls[0]
    assert isinstance(call["transport"], RecordingTransport)
    assert call["phase_prefix"] == TLS_PHASE_PREFIX
    assert (call["ca_pem"], call["cert_pem"], call["key_pem"]) == ("CA-PEM", "CERT-PEM", "KEY-PEM")
    assert (call["port"], call["client_cn"]) == (target.port, target.client_cn)


def test_gnmi_tls_device_error_is_a_recorded_failure(
    tmp_path: Path, gen_vm: GeneratedEnv, target: ResolvedTarget
) -> None:
    s = Seams(tmp_path)
    s.tls_result = CommandError("GCU dry run rejected the gNMI TLS patch")
    hooks = s.build(gen_vm, target, FakePki(tmp_path / "pki", "expired"))
    assert hooks.gnmi_tls is not None
    rec = recorder(tmp_path)
    assert hooks.gnmi_tls("leaf3", rec) is False
    assert rec.results[0]["detail"]["action"] == "issued: expired"
    assert rec.results[-1]["check"] == "gnmi-tls-error"


def test_no_gnmi_target_means_no_tls_phase(tmp_path: Path, gen_vm: GeneratedEnv) -> None:
    assert Seams(tmp_path).build(gen_vm, None, FakePki(tmp_path / "pki")).gnmi_tls is None
