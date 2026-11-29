"""Transports: argv composition, validation, error mapping (no Docker needed)."""

from __future__ import annotations

import pytest

from netops360.errors import CommandError, TransportError
from netops360.transports.base import (
    CommandResult,
    RecordingTransport,
    Transport,
    TransportIdentity,
    put_file,
)
from netops360.transports.docker_exec import (
    DockerExecTransport,
    container_name,
    subprocess_runner,
)
from netops360.transports.mock import MockTransport

pytestmark = [pytest.mark.unit, pytest.mark.offline]


class FakeRunner:
    def __init__(self, rc: int = 0, out: str = "ok", err: str = "") -> None:
        self.calls: list[tuple[list[str], str | None, float]] = []
        self.result = (rc, out, err)

    def __call__(self, argv: list[str], stdin: str | None, timeout: float) -> tuple[int, str, str]:
        self.calls.append((argv, stdin, timeout))
        return self.result


def test_container_name_convention() -> None:
    assert container_name("minimal", "leaf1") == "clab-netops360-minimal-leaf1"


@pytest.mark.parametrize("bad", ["Leaf1", "leaf1;rm -rf /", "../x", "", "a" * 40])
def test_invalid_device_names_rejected(bad: str) -> None:
    with pytest.raises(ValueError):
        DockerExecTransport("minimal", bad)


def test_invalid_env_rejected() -> None:
    with pytest.raises(ValueError):
        DockerExecTransport("Min imal", "leaf1")


def test_docker_exec_argv_without_and_with_stdin() -> None:
    runner = FakeRunner()
    t = DockerExecTransport("minimal", "leaf1", runner=runner)
    assert isinstance(t, Transport)
    res = t.run(["vtysh", "-c", "show running-config"], timeout=5)
    assert runner.calls[0] == (
        ["docker", "exec", "clab-netops360-minimal-leaf1", "vtysh", "-c", "show running-config"],
        None,
        5,
    )
    assert res.ok and res.argv == ("vtysh", "-c", "show running-config")
    t.run(["tee", "/tmp/netops360/x.json"], stdin="{}")
    assert runner.calls[1][0][:3] == ["docker", "exec", "-i"]
    assert runner.calls[1][1] == "{}"
    assert t.identity == TransportIdentity("docker-exec", "leaf1", "clab-netops360-minimal-leaf1")
    assert t.capabilities.platform == "sonic-vs"


def test_empty_argv_rejected() -> None:
    with pytest.raises(ValueError):
        DockerExecTransport("minimal", "leaf1", runner=FakeRunner()).run([])


def test_subprocess_runner_missing_executable() -> None:
    with pytest.raises(TransportError, match="not found"):
        subprocess_runner(["/nonexistent/netops360-binary"], None, 5)


def test_subprocess_runner_timeout() -> None:
    with pytest.raises(TransportError, match="timed out"):
        subprocess_runner(["sleep", "5"], None, 0.2)


def test_check_raises_command_error() -> None:
    res = CommandResult(("false",), 2, "", "boom\n")
    with pytest.raises(CommandError, match="rc=2") as exc:
        res.check()
    assert exc.value.returncode == 2


def test_mock_transport_scripted_sequence_and_unscripted() -> None:
    m = MockTransport("leaf1", {("a",): [(1, "first"), (0, "then")], ("b",): (0, "sticky")})
    assert m.run(["a"]).returncode == 1
    assert m.run(["a"]).stdout == "then"
    assert m.run(["a"]).stdout == "then"
    assert m.run(["b"]).stdout == "sticky"
    with pytest.raises(TransportError, match="unscripted"):
        m.run(["c"])


def test_recording_transport_reports_every_run() -> None:
    seen: list[tuple[str, tuple[str, ...]]] = []
    m = MockTransport("leaf1", {("x",): (0, "1")})
    r = RecordingTransport(m, lambda ident, res: seen.append((ident.device, res.argv)))
    r.run(["x"])
    assert seen == [("leaf1", ("x",))]


def test_put_file_validates_path_and_uses_stdin() -> None:
    m = MockTransport("leaf1")
    put_file(m, "/tmp/netops360/patch-1.json", "[]")
    assert m.calls[-1] == (("tee", "/tmp/netops360/patch-1.json"), "[]")
    for bad in ("/etc/sonic/config_db.json", "/tmp/netops360/../x", "/tmp/netops360/a b"):
        with pytest.raises(ValueError):
            put_file(m, bad, "x")
