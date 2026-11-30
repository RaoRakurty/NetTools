"""The sonic-vm phases of ``netops lab redeploy-node`` (:class:`~netops360.lab.redeploy.VmHooks`).

A recreated sonic-vm comes back as a fresh VM: a new SSH host key, no project key
in ``authorized_keys``, and gNMI serving plaintext without client auth. These hooks
repeat what the fresh-deploy path does (``make lab-up-gnmi`` + ``make gnmi-tls``)
for that one node, through the same library functions as the CLI commands:

* ``netops ssh forget``     -> :func:`netops360.transports.ssh.forget_host_key`
* ``netops ssh bootstrap``  -> :func:`netops360.transports.ssh.bootstrap_key_auth`
* ``netops pki server``     -> :meth:`netops360.lab.pki.LabPki.ensure_server`
  (reuses a still-valid cert for the node's name/IP)
* ``netops telemetry gnmi-tls`` -> :func:`netops360.telemetry.gnmi_device.enable_mutual_tls`

Every SSH command is recorded in the redeploy's evidence bundle; no key or
password ever is.
"""

from __future__ import annotations

import shutil
from collections.abc import Callable
from pathlib import Path

from netops360.errors import LabError, NetOps360Error
from netops360.evidence.bundle import EvidenceRecorder
from netops360.lab.generated import GeneratedEnv
from netops360.lab.pki import DEFAULT_PKI_DIR, LabPki
from netops360.lab.redeploy import SONIC_VM, VmHooks
from netops360.lab.session import SONIC_VM_IDENTITY, SONIC_VM_KNOWN_HOSTS, SONIC_VM_SSH_USER
from netops360.telemetry.gnmi_device import enable_mutual_tls
from netops360.telemetry.gnmi_target import GnmiTargetError, ResolvedTarget, resolve
from netops360.transports.base import RecordingTransport, Transport
from netops360.transports.ssh import (
    DEFAULT_CREDENTIALS,
    FileCredentialProvider,
    KeyAuthResult,
    bootstrap_key_auth,
    forget_host_key,
)

Echo = Callable[[str], None]
DEFAULT_SSH_WAIT_S = 600  # a recreated VM boots SONiC from scratch inside QEMU
TLS_PHASE_PREFIX = "gnmi-tls-"  # snapshot phases: gnmi-tls-pre|apply|post


def gnmi_target(intent_dir: Path, env: str, node: str) -> ResolvedTarget | None:
    """The node's gNMI target from intent, or None when it is not one."""
    try:
        return resolve(intent_dir, env, node)
    except GnmiTargetError:
        return None


def sonic_vm_hooks(
    gen: GeneratedEnv,
    node: str,
    target: ResolvedTarget | None,
    *,
    ssh_wait_s: float = DEFAULT_SSH_WAIT_S,
    credentials: Path = DEFAULT_CREDENTIALS,
    identity: Path = SONIC_VM_IDENTITY,
    known_hosts: Path = SONIC_VM_KNOWN_HOSTS,
    pki: LabPki | None = None,
    echo: Echo = print,
    forget: Callable[[str, Path], bool] = forget_host_key,
    key_auth: Callable[..., KeyAuthResult] = bootstrap_key_auth,
    enable_tls: Callable[..., bool] = enable_mutual_tls,
    ssh_transport: Callable[[ResolvedTarget], Transport] | None = None,
    which: Callable[[str], str | None] = shutil.which,
) -> VmHooks:
    """Build the VM phases for ``node`` (a sonic-vm switch of ``gen``).

    ``target`` is the node's gNMI target (:func:`gnmi_target`); None skips the TLS
    phase. Fail-closed prechecks (before the reconcile): ``ssh``/``ssh-keygen``
    installed, credentials file present/0600 with a user name, and for a gNMI target
    the lab CA present plus either a reusable server cert or the CA key to issue one.
    """
    dev = gen.devices[node]
    if dev.platform_kind != SONIC_VM:
        raise LabError(f"{node} is {dev.platform_kind}, not sonic-vm")
    address = str(dev.mgmt_ipv4)
    lab_pki = pki or LabPki(DEFAULT_PKI_DIR)

    def default_ssh(t: ResolvedTarget) -> Transport:
        return t.ssh(SONIC_VM_SSH_USER, identity, known_hosts)

    open_ssh = ssh_transport or default_ssh

    def precheck(name: str) -> None:
        for tool in ("ssh", "ssh-keygen"):
            if which(tool) is None:
                raise LabError(f"{tool} not found: needed to re-key the recreated sonic-vm {name}")
        try:
            FileCredentialProvider(credentials).username  # noqa: B018 (validates the file)
        except NetOps360Error as exc:
            raise LabError(
                f"{name} is sonic-vm: SSH key bootstrap needs credentials: {exc}"
            ) from exc
        if target is None:
            return
        if not lab_pki.ca_cert.exists():
            raise LabError(
                f"no lab CA {lab_pki.ca_cert} for {name}'s gNMI TLS; run 'make pki-init'"
            )
        problem = lab_pki.server_cert_problem(name, target.host)
        if problem is not None and not lab_pki.ca_key.exists():
            raise LabError(
                f"{name}'s gNMI server cert cannot be reused ({problem}) and the CA key "
                f"{lab_pki.ca_key} is missing to issue one"
            )

    def forget_key(name: str, rec: EvidenceRecorder) -> bool:
        removed = forget(address, known_hosts)
        rec.set("redeploy_known_hosts", {"file": str(known_hosts), "address": address})
        return removed

    def ssh_rekey(name: str, rec: EvidenceRecorder) -> bool:
        res = key_auth(
            name,
            address,
            credentials=credentials,
            identity=identity,
            known_hosts=known_hosts,
            wait_s=ssh_wait_s,
            wrap=lambda t: RecordingTransport(t, rec.record_command),
        )
        rec.result(
            "vm-ssh-key-auth", res.sudo_ok, name, user=res.user, host=res.host,
            passwordless_sudo=res.sudo_ok, wait_s=ssh_wait_s,
        )  # fmt: skip
        if not res.sudo_ok:
            echo(f"{name}: key auth works but passwordless sudo does not")
        return res.sudo_ok

    def gnmi_tls(name: str, rec: EvidenceRecorder) -> bool:
        assert target is not None  # noqa: S101 (only wired when the node is a target)
        paths, action = lab_pki.ensure_server(name, target.host)
        info = lab_pki.info(paths.cert)
        rec.result(
            "gnmi-server-cert", True, name, action=action, subject=info.subject, san=info.san,
            not_after=info.not_after, sha256=info.fingerprint_sha256,
        )  # fmt: skip
        echo(f"{name}: gNMI server cert {action}; installing mutual TLS")
        transport = RecordingTransport(open_ssh(target), rec.record_command)
        try:
            return enable_tls(
                transport,
                rec,
                name,
                ca_pem=lab_pki.ca_cert.read_text(),
                cert_pem=paths.cert.read_text(),
                key_pem=paths.key.read_text(),
                port=target.port,
                client_cn=target.client_cn,
                phase_prefix=TLS_PHASE_PREFIX,
            )
        except NetOps360Error as exc:
            rec.result("gnmi-tls-error", False, name, error=str(exc))
            return False

    return VmHooks(precheck, forget_key, ssh_rekey, gnmi_tls if target is not None else None)
