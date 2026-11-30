"""gNMI wrapper, device helpers and the Slice F gate runner (offline fakes + captured outputs)."""

from __future__ import annotations

import json
import subprocess
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from netops360.evidence.bundle import EvidenceRecorder, verify_bundle
from netops360.telemetry.gnmi import (
    FAILED,
    VERIFIED,
    GnmiClient,
    GnmiEndpoint,
    GnmiStream,
    Subscription,
    TlsFiles,
    base_argv,
    candidate_paths,
    iter_json_objects,
    parse_capabilities,
    to_notification,
)
from netops360.telemetry.gnmi_device import (
    REMOTE_KEY,
    install_tls,
    parse_listeners,
    parse_telemetry_args,
    tls_patch,
)
from netops360.telemetry.gnmi_probe import GATE, ProbeConfig, run_probe
from netops360.transports.mock import MockTransport

pytestmark = [pytest.mark.unit, pytest.mark.offline]

VM = Path(__file__).resolve().parents[1] / "fixtures" / "contract" / "sonic-vm-202511-1290417"
TLS = TlsFiles(Path("ca.crt"), Path("client.crt"), Path("client.key"))
EP = GnmiEndpoint("172.30.99.11", 8080, TLS)


def test_parse_captured_capabilities() -> None:
    caps = parse_capabilities((VM / "gnmic-capabilities.json").read_text())
    assert caps.gnmi_version == "0.7.0"
    assert caps.encodings == ("JSON", "JSON_IETF", "PROTO")
    assert {"sonic-db", "openconfig-interfaces"} <= caps.model_names
    assert caps.to_json()["models"][0]["name"] == "ietf-yang-library"


def test_capabilities_without_version_is_rejected() -> None:
    from netops360.telemetry.gnmi import GnmiError

    with pytest.raises(GnmiError):
        parse_capabilities('{"supported-models": []}')


def test_iter_json_objects_handles_multiline_stream_and_noise() -> None:
    text = (VM / "gnmic-subscribe-appl-port.json").read_text()
    objs = list(iter_json_objects("garbage line\n" + text))
    assert objs[-1] == {"sync-response": True}
    notes = [to_notification(o, 1.0) for o in objs]
    assert notes[0] is not None and not notes[0].sync
    assert notes[0].values_for("Ethernet0")[0]["oper_status"] == "up"
    assert notes[-1] is not None and notes[-1].sync


def test_base_argv_tls_vs_plaintext() -> None:
    argv = base_argv(EP, gnmic="gnmic")
    assert argv[:3] == ["gnmic", "-a", "172.30.99.11:8080"]
    assert argv[argv.index("--tls-key") + 1] == "client.key"
    assert "--insecure" not in argv and "--skip-verify" not in argv
    plain = base_argv(GnmiEndpoint("172.30.99.11", 8080, None), gnmic="gnmic")
    assert "--insecure" in plain and "--tls-ca" not in plain


def test_endpoint_rejects_non_ip_host() -> None:
    with pytest.raises(ValueError):
        GnmiEndpoint("--insecure", 8080, None)


def test_candidates_follow_advertised_models() -> None:
    caps = parse_capabilities((VM / "gnmic-capabilities.json").read_text())
    names = {c.name for c in candidate_paths(caps, "Ethernet4")}
    assert {"appl-port", "counters-port", "oc-interface-state"} <= names
    bare = parse_capabilities('{"version": "0.7.0", "supported-models": [], "encodings": []}')
    assert candidate_paths(bare, "Ethernet0") == []


def test_subscription_validation_and_argv() -> None:
    sub = Subscription("c", "COUNTERS_DB", ("COUNTERS/Ethernet0",), "sample", 2)
    assert sub.argv()[-2:] == ["--sample-interval", "2s"]
    assert "--target" in sub.argv()
    with pytest.raises(ValueError):
        Subscription("c", "COUNTERS_DB", ("x",), "sample", 0)
    with pytest.raises(ValueError):
        Subscription("c", "APPL_DB", ("x",), "on-change", 5)
    with pytest.raises(ValueError):
        Subscription("c", "APPL_DB", ("x",), "poll")


def _get_reply(value: Any) -> str:
    return json.dumps([{"updates": [{"Path": "p", "values": {"p": value}}]}], indent=2)


def test_probe_marks_empty_values_failed() -> None:
    replies = {("APPL_DB", "PORT_TABLE/Ethernet0"): _get_reply({"admin_status": "up"})}

    def runner(argv: list[str], timeout: float) -> tuple[int, str, str]:
        path = argv[argv.index("--path") + 1]
        target = argv[argv.index("--target") + 1] if "--target" in argv else None
        if (target, path) in replies:
            return 0, replies[(target, path)], ""
        if "Ethernet*" in path:
            return 0, _get_reply({}), ""  # observed for APPL_DB PORT_TABLE/Ethernet*
        return 1, "", "rpc error: code = NotFound"

    caps = parse_capabilities((VM / "gnmic-capabilities.json").read_text())
    results = {
        r.candidate.name: r
        for r in GnmiClient(EP, runner=runner).probe(candidate_paths(caps, "Ethernet0"))
    }
    assert results["appl-port"].status == VERIFIED
    assert results["appl-port-wildcard"].status == FAILED
    assert results["state-port"].status == FAILED and "NotFound" in results["state-port"].detail


# --------------------------------------------------------------------------- device helpers


def test_parse_telemetry_args_captured() -> None:
    plain = parse_telemetry_args((VM / "ps-telemetry-notls.txt").read_text())
    assert plain is not None
    assert plain["no_tls_flag"] and not plain["tls"] and plain["allow_no_client_auth"]
    assert plain["port"] == 8080
    tls = parse_telemetry_args((VM / "ps-telemetry-tls.txt").read_text())
    assert tls is not None
    assert tls["tls"] and not tls["allow_no_client_auth"]
    assert tls["client_auth"] == "cert" and tls["config_table_name"] == "GNMI_CLIENT_CERT"
    assert tls["server_crt"] == "/etc/sonic/gnmi/server.cer"
    assert parse_telemetry_args("bash\n") is None


def test_parse_listeners() -> None:
    ss = "State Recv-Q Send-Q Local Peer\nLISTEN 0 512 *:8080 *:*\nLISTEN 0 512 *:443 *:*\n"
    assert parse_listeners(ss, 8080) == ["*:8080"]


def test_tls_patch_matches_yang_constraints() -> None:
    patch = tls_patch(8080, "netops360-collector")
    certs = patch[0]["value"]["certs"]
    assert certs["server_crt"].endswith(".cer") and certs["ca_crt"].endswith(".cer")
    assert certs["server_key"].endswith(".key")
    assert patch[0]["value"]["gnmi"] == {
        "client_auth": "true",
        "log_level": "2",
        "port": "8080",
        "user_auth": "cert",
    }
    assert patch[1]["value"] == {"netops360-collector": {"role": ["gnmi_readonly"]}}


class _StagingMock(MockTransport):
    """Unit-test fixture: answers the randomly named root-owned patch staging calls."""

    def run(self, argv: Any, *, stdin: str | None = None, timeout: float = 30.0) -> Any:
        a = tuple(argv)
        patchy = any(
            str(x).startswith(("/etc/sonic/gnmi/tls-patch-", "of=/etc/sonic/gnmi/tls-patch-"))
            for x in a
        )
        if patchy:
            self.add(a, (0, "Patch applied successfully." if "apply-patch" in a else ""))
        return super().run(argv, stdin=stdin, timeout=timeout)


def test_install_tls_sends_key_only_on_stdin() -> None:
    key = "-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----\n"
    mock = _StagingMock("vm1")
    for argv in (
        ["sudo", "-n", "install", "-d", "-m", "0700", "/etc/sonic/gnmi"],
        ["sudo", "-n", "dd", f"of={REMOTE_KEY}", "status=none"],
        ["sudo", "-n", "chmod", "0600", REMOTE_KEY],
        ["sudo", "-n", "dd", "of=/etc/sonic/gnmi/server.cer", "status=none"],
        ["sudo", "-n", "chmod", "0644", "/etc/sonic/gnmi/server.cer"],
        ["sudo", "-n", "dd", "of=/etc/sonic/gnmi/ca.cer", "status=none"],
        ["sudo", "-n", "chmod", "0644", "/etc/sonic/gnmi/ca.cer"],
    ):
        mock.add(argv, (0, ""))
    summary = install_tls(
        mock, ca_pem="CA", cert_pem="CERT", key_pem=key, port=8080, client_cn="netops360-collector"
    )
    assert all("PRIVATE" not in " ".join(argv) for argv, _ in mock.calls)
    key_calls = [
        stdin for argv, stdin in mock.calls if argv[-2:] == (f"of={REMOTE_KEY}", "status=none")
    ]
    assert key_calls == [key]
    assert "PRIVATE" not in json.dumps(summary)
    # dry run happens before the real apply
    idx = [i for i, (argv, _) in enumerate(mock.calls) if "apply-patch" in argv]
    assert "--dry-run" in mock.calls[idx[0]][0] and "--dry-run" not in mock.calls[idx[1]][0]
    # F14: patch staged in the root-owned 0700 cert dir, random name, 0600, removed after
    applies = [argv for argv, _ in mock.calls if "apply-patch" in argv]
    path = applies[0][-1]
    assert path.startswith("/etc/sonic/gnmi/tls-patch-") and path == applies[1][-1]
    assert ("sudo", "-n", "chmod", "0600", path) in [a for a, _ in mock.calls]
    assert mock.calls[-1][0] == ("sudo", "-n", "rm", "-f", path)
    assert not any("/tmp/netops360" in " ".join(a) for a, _ in mock.calls)
    other = _StagingMock("vm1")
    for argv, _ in mock.calls[:7]:
        other.add(list(argv), (0, ""))
    install_tls(other, ca_pem="C", cert_pem="C", key_pem=key, port=8080, client_cn="x")
    assert next(a for a, _ in other.calls if "apply-patch" in a)[-1] != path  # unpredictable


@pytest.mark.parametrize(("tls_on", "persisted"), [(True, True), (False, False)])
def test_enable_mutual_tls_persists_only_verified_tls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tls_on: bool, persisted: bool
) -> None:
    from netops360.telemetry import gnmi_device as gd

    steps: list[str] = []
    state = gd.GnmiServiceState(
        {}, {}, {}, True, {"tls": tls_on, "client_auth": "cert"}, ["*:8080"]
    )
    monkeypatch.setattr(gd, "discover_service", lambda t, p: steps.append("discover") or state)
    monkeypatch.setattr(gd, "install_tls", lambda t, **kw: steps.append("install") or {"ok": 1})
    monkeypatch.setattr(gd, "restart_gnmi_service", lambda t: steps.append("restart"))
    monkeypatch.setattr(gd, "wait_for_server", lambda t, p, **kw: steps.append("wait") or state)
    monkeypatch.setattr(gd, "save_config", lambda t: steps.append("save"))
    rec = EvidenceRecorder(tmp_path, environment="e", operation="t", git=lambda _: {})
    ok = gd.enable_mutual_tls(
        MockTransport("vm1"), rec, "vm1", ca_pem="C", cert_pem="C", key_pem="K", port=8080,
        client_cn="netops360-collector", phase_prefix="gnmi-tls-",
    )  # fmt: skip
    assert ok is tls_on
    assert steps == ["discover", "install", "restart", "wait", *(["save"] if persisted else [])]
    assert set(rec._snapshots) == {
        "snapshots/gnmi-tls-pre/vm1/gnmi-service.json",
        "snapshots/gnmi-tls-apply/vm1/summary.json",
        "snapshots/gnmi-tls-post/vm1/gnmi-service.json",
    }
    assert [r["check"] for r in rec.results] == [
        "gnmi-tls-enabled", *(["gnmi-tls-persisted"] if persisted else []),
    ]  # fmt: skip


# --------------------------------------------------------------------------- streaming


class FakePopen:
    """Feeds scripted gnmic output lines to GnmiStream reader threads (test fixture)."""

    def __init__(self, script: list[tuple[float, str, str]]) -> None:
        self.returncode: int | None = None
        self._cond = threading.Condition()
        self._done = False
        self._queues: dict[str, list[str]] = {"out": [], "err": []}
        self._script = script
        self.stdout = self._iter("out")
        self.stderr = self._iter("err")
        threading.Thread(target=self._play, daemon=True).start()

    def _play(self) -> None:
        for delay, stream, text in self._script:
            time.sleep(delay)
            with self._cond:
                self._queues[stream].extend(text.splitlines(keepends=True))
                self._cond.notify_all()

    def _iter(self, name: str) -> Iterator[str]:
        while True:
            with self._cond:
                while not self._queues[name] and not self._done:
                    self._cond.wait(0.05)
                if not self._queues[name]:
                    return
                line = self._queues[name].pop(0)
            yield line

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        with self._cond:
            self._done = True
            self.returncode = -15
            self._cond.notify_all()

    def kill(self) -> None:
        self.terminate()

    def wait(self, timeout: float | None = None) -> int:
        return self.returncode or 0


def _note(admin: str, oper: str) -> str:
    return json.dumps(
        {
            "target": "APPL_DB",
            "timestamp": 1,
            "updates": [
                {
                    "Path": "PORT_TABLE/Ethernet0",
                    "values": {
                        "PORT_TABLE/Ethernet0": {"admin_status": admin, "oper_status": oper}
                    },
                }
            ],
        },
        indent=2,
    )


def test_stream_detects_sync_and_updates() -> None:
    script = [
        (0.0, "out", _note("up", "up") + "\n"),
        (0.0, "out", '{\n  "sync-response": true\n}\n'),
        (0.05, "out", _note("down", "down") + "\n"),
        (0.0, "err", "level=ERROR msg=x token=abc123\n"),
    ]
    sub = Subscription("appl", "APPL_DB", ("PORT_TABLE/Ethernet0",), "on-change")
    stream = GnmiStream.start(EP, sub, gnmic="gnmic", popen=lambda *a, **k: FakePopen(script))
    assert stream.wait_sync(2) is not None
    down = stream.wait_for(
        lambda n: not n.sync and n.values_for("Ethernet0")[0]["admin_status"] == "down", 2
    )
    assert down is not None
    stream.stop()
    record = stream.transcript()
    assert record["notifications_total"] == 3
    assert "--tls-ca" in record["argv"] and "--format" in record["argv"]
    assert all("abc123" not in line for line in record["gnmic_log"])  # redacted


def test_run_probe_without_disruptive_runs_reads_only(tmp_path: Path) -> None:
    caps = (VM / "gnmic-capabilities.json").read_text()

    def runner(argv: list[str], timeout: float) -> tuple[int, str, str]:
        if "capabilities" in argv:
            return 0, caps, ""
        path = argv[argv.index("--path") + 1]
        if "*" in path or "openconfig" in path:
            return 0, _get_reply({}), ""
        return 0, _get_reply({"admin_status": "up", "x": "1"}), ""

    def plain_runner(argv: list[str], timeout: float) -> tuple[int, str, str]:
        return 1, "", "error reading server preface: EOF"

    def factory(ep: GnmiEndpoint, sub: Subscription) -> GnmiStream:
        lines = [(0.0, "out", _note("up", "up") + "\n"), (0.0, "out", '{"sync-response": true}\n')]
        if sub.stream_mode == "sample":
            lines += [
                (0.05, "out", _note("up", "up") + "\n"),
                (0.05, "out", _note("up", "up") + "\n"),
            ]
        return GnmiStream.start(ep, sub, gnmic="gnmic", popen=lambda *a, **k: FakePopen(lines))

    rec = EvidenceRecorder(
        tmp_path,
        environment="probe",
        operation="gnmi-probe",
        platform="sonic-vm",
        git=lambda _p: {"revision": "x", "dirty": False},
    )
    status = run_probe(
        ProbeConfig(device="vm1", endpoint=EP, sample_interval_s=1, sync_timeout_s=2),
        rec,
        GnmiClient(EP, runner=runner),
        stream_factory=factory,
        plaintext_client=GnmiClient(GnmiEndpoint("172.30.99.11", 8080, None), runner=plain_runner),
    )
    assert status["capabilities"] == VERIFIED
    assert status["discovered-path"] == VERIFIED
    assert status["stream"] == VERIFIED and status["initial-sync"] == VERIFIED
    assert status["real-update"] == "NOT_RUN" and status["reconnect"] == "NOT_RUN"
    assert set(status) == set(GATE)
    bundle = rec.finalize("partial")
    assert verify_bundle(bundle) == []
    manifest = json.loads((bundle / "manifest.json").read_text())
    assert manifest["platform"] == "sonic-vm"
    assert manifest["capabilities"]["gnmi.plaintext_refused"] == VERIFIED
    assert manifest["capabilities"]["gnmi.get.appl-port-wildcard"] == FAILED
    assert any("needs --allow-disruptive" in lim for lim in manifest["limitations"])


def test_subprocess_popen_signature_is_compatible() -> None:
    # GnmiStream passes these kwargs to Popen; guard against typos.
    import inspect

    params = inspect.signature(subprocess.Popen).parameters
    for kw in ("stdin", "stdout", "stderr", "text", "bufsize"):
        assert kw in params
