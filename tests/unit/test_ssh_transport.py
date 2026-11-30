"""SSHTransport, credentials and askpass (offline fakes; no ssh is executed)."""

from __future__ import annotations

import os
import shlex
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from netops360.errors import TransportError
from netops360.transports import askpass
from netops360.transports.base import Transport
from netops360.transports.mock import MockTransport
from netops360.transports.ssh import (
    ASKPASS_CREDENTIALS_ENV,
    FileCredentialProvider,
    KeyAuthResult,
    SshOptions,
    SSHTransport,
    bootstrap_authorized_key,
    bootstrap_key_auth,
    ensure_keypair,
    forget_host_key,
    retry_connect,
    sudo,
    write_askpass_wrapper,
    write_credentials_file,
)

pytestmark = [pytest.mark.unit, pytest.mark.offline]

SECRET = "s3cr3t-Pa55"  # noqa: S105 (unit-test fixture value only)


class FakeSsh:
    def __init__(self, rc: int = 0, out: str = "", err: str = "") -> None:
        self.result = (rc, out, err)
        self.calls: list[tuple[list[str], str | None, float, Mapping[str, str] | None]] = []

    def __call__(
        self, argv: list[str], stdin: str | None, timeout: float, env: Mapping[str, str] | None
    ) -> tuple[int, str, str]:
        self.calls.append((argv, stdin, timeout, env))
        return self.result


def _creds(tmp_path: Path) -> FileCredentialProvider:
    path = tmp_path / "secrets" / "creds"
    write_credentials_file(path, "admin", SECRET)
    return FileCredentialProvider(path)


def test_key_mode_argv_is_batch_and_quotes_remote_command(tmp_path: Path) -> None:
    fake = FakeSsh(out="ok\n")
    t = SSHTransport(
        "leaf3",
        "172.30.100.23",
        "admin",
        identity_file=tmp_path / "id",
        options=SshOptions(known_hosts=tmp_path / "kh"),
        runner=fake,
    )
    assert isinstance(t, Transport)
    res = t.run(["sonic-db-cli", "CONFIG_DB", "hgetall", "FEATURE|gnmi"])
    assert res.ok and res.stdout == "ok\n"
    argv, stdin, _timeout, env = fake.calls[0]
    assert env is None and stdin is None
    joined = " ".join(argv)
    for opt in (
        "BatchMode=yes",
        "IdentitiesOnly=yes",
        "PasswordAuthentication=no",
        "StrictHostKeyChecking=accept-new",
        f"UserKnownHostsFile={tmp_path / 'kh'}",
    ):
        assert opt in joined
    assert argv[argv.index("-F") + 1] == "none"
    assert argv[-2] == "admin@172.30.100.23"
    # The pipe in the key must be quoted for the remote shell.
    assert shlex.split(argv[-1]) == ["sonic-db-cli", "CONFIG_DB", "hgetall", "FEATURE|gnmi"]
    assert t.identity.kind == "ssh" and t.capabilities.platform == "sonic-vm"


def test_password_mode_never_puts_password_in_argv_or_env(tmp_path: Path) -> None:
    creds = _creds(tmp_path)
    fake = FakeSsh()
    t = SSHTransport(
        "vm1",
        "172.30.99.11",
        "admin",
        identity_file=None,
        password_credentials=creds,
        askpass_program=tmp_path / "askpass",
        runner=fake,
    )
    t.run(["true"])
    argv, _stdin, _timeout, env = fake.calls[0]
    assert env is not None
    assert SECRET not in " ".join(argv)
    assert all(SECRET not in v for v in env.values())
    assert env["SSH_ASKPASS_REQUIRE"] == "force"
    assert env[ASKPASS_CREDENTIALS_ENV] == str(creds.path.resolve())
    assert "PubkeyAuthentication=no" in argv and "BatchMode=no" in argv


def test_ssh_failure_rc_255_raises_transport_error() -> None:
    t = SSHTransport(
        "vm1",
        "172.30.99.11",
        "admin",
        identity_file=Path("k"),
        runner=FakeSsh(255, "", "Host key verification failed."),
    )
    with pytest.raises(TransportError, match="Host key verification failed"):
        t.run(["true"])


def test_remote_nonzero_exit_is_a_result_not_an_error() -> None:
    t = SSHTransport("vm1", "172.30.99.11", "admin", identity_file=Path("k"), runner=FakeSsh(3))
    assert t.run(["false"]).returncode == 3


@pytest.mark.parametrize(
    ("host", "user"),
    [("-oProxyCommand=x", "admin"), ("172.30.99.11", "-l"), ("172.30.99.11", "root;id")],
)
def test_rejects_option_like_host_or_user(host: str, user: str) -> None:
    with pytest.raises(ValueError):
        SSHTransport("vm1", host, user, identity_file=Path("k"))


def test_rejects_unvetted_extra_option() -> None:
    with pytest.raises(ValueError):
        SSHTransport(
            "vm1",
            "172.30.99.11",
            "admin",
            identity_file=Path("k"),
            options=SshOptions(extra=("ProxyCommand=sh -c id",)),
        )


def test_sudo_prefix() -> None:
    assert sudo(["config", "save", "-y"]) == ["sudo", "-n", "config", "save", "-y"]


def test_credentials_file_mode_and_parsing(tmp_path: Path) -> None:
    creds = _creds(tmp_path)
    assert (creds.path.stat().st_mode & 0o777) == 0o600
    assert creds.username == "admin"
    assert creds.password() == SECRET
    with pytest.raises(FileExistsError):
        write_credentials_file(creds.path, "admin", "other")
    creds.path.chmod(0o644)
    with pytest.raises(TransportError, match="chmod 600"):
        _ = creds.username


def test_missing_credentials_fail_closed(tmp_path: Path) -> None:
    with pytest.raises(TransportError, match="does not exist"):
        _ = FileCredentialProvider(tmp_path / "nope").username


def test_askpass_answers_only_password_prompts(tmp_path: Path) -> None:
    creds = _creds(tmp_path)
    env = {ASKPASS_CREDENTIALS_ENV: str(creds.path)}
    assert askpass.answer("admin@172.30.99.11's password: ", env) == SECRET
    assert askpass.answer("Are you sure you want to continue connecting?", env) is None
    assert askpass.answer("password:", {}) is None
    creds.path.chmod(0o640)
    assert askpass.answer("password:", env) is None


def test_askpass_wrapper_is_private_and_execs_module(tmp_path: Path) -> None:
    path = write_askpass_wrapper(tmp_path / "ssh")
    assert (path.stat().st_mode & 0o777) == 0o700
    text = path.read_text()
    assert "-m netops360.transports.askpass" in text and SECRET not in text


def test_bootstrap_sends_key_on_stdin_with_fixed_script() -> None:
    from netops360.transports import ssh as ssh_mod

    key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFakeKeyMaterial netops360-lab"
    mock = MockTransport("vm1")
    script_argv = ("sh", "-c", ssh_mod._AUTHORIZE_SCRIPT)
    mock.add(script_argv, (0, ""))
    bootstrap_authorized_key(mock, key)
    argv, stdin = mock.calls[0]
    assert argv == script_argv and stdin == key + "\n"
    assert "AAAA" not in " ".join(argv)


@pytest.mark.parametrize("bad", ["ssh-rsa AAAA", "ssh-ed25519 AAAA\nssh-ed25519 BBBB", "x; rm -rf"])
def test_bootstrap_rejects_non_ed25519_or_multiline(bad: str) -> None:
    with pytest.raises(ValueError):
        bootstrap_authorized_key(MockTransport("vm1"), bad)


def test_ensure_keypair_and_forget_use_argv(tmp_path: Path) -> None:
    calls: list[list[str]] = []

    def runner(argv: list[str]) -> int:
        calls.append(argv)
        Path(argv[-1]).write_text("key")
        return 0

    key = ensure_keypair(tmp_path / "ssh" / "id", runner=runner)
    assert calls[0][:4] == ["ssh-keygen", "-q", "-t", "ed25519"]
    assert (key.stat().st_mode & 0o777) == 0o600
    assert ensure_keypair(key, runner=runner) == key and len(calls) == 1  # idempotent

    kh = tmp_path / "kh"
    kh.write_text("")
    seen: list[list[str]] = []
    forgot = forget_host_key("172.30.99.11", kh, runner=lambda a: seen.append(a) or 0)
    assert forgot
    assert seen[0] == ["ssh-keygen", "-q", "-f", str(kh), "-R", "172.30.99.11"]
    assert os.access(kh, os.R_OK)


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def sleep(self, s: float) -> None:
        self.sleeps.append(s)
        self.now += s


def test_retry_connect_retries_only_connection_errors() -> None:
    clock = FakeClock()
    attempts: list[int] = []

    def flaky() -> None:
        attempts.append(1)
        if len(attempts) < 3:
            raise TransportError("ssh to admin@172.30.99.11 failed: Connection refused")

    retry_connect(flaky, 60, 5.0, sleep=clock.sleep, clock=lambda: clock.now)
    assert len(attempts) == 3 and clock.sleeps == [5.0, 5.0]

    def denied() -> None:
        raise TransportError("ssh to admin@172.30.99.11 failed: Permission denied (password).")

    with pytest.raises(TransportError, match="Permission denied"):
        retry_connect(denied, 60, sleep=clock.sleep, clock=lambda: clock.now)

    def changed_key() -> None:
        raise TransportError("ssh to admin@172.30.99.11 failed: Host key verification failed.")

    with pytest.raises(TransportError, match="Host key"):
        retry_connect(changed_key, 60, sleep=clock.sleep, clock=lambda: clock.now)

    def down() -> None:
        raise TransportError("ssh to admin@172.30.99.11 failed: Connection timed out")

    clock = FakeClock()
    with pytest.raises(TransportError, match="timed out"):
        retry_connect(down, 20, 5.0, sleep=clock.sleep, clock=lambda: clock.now)
    assert clock.now == 20.0  # gave up at the deadline


class ScriptedSsh(FakeSsh):
    """Unit-test fixture: answers ssh invocations from a list, in order."""

    def __init__(self, answers: list[tuple[int, str, str]]) -> None:
        super().__init__()
        self.answers = answers

    def __call__(
        self, argv: list[str], stdin: str | None, timeout: float, env: Mapping[str, str] | None
    ) -> tuple[int, str, str]:
        self.calls.append((argv, stdin, timeout, env))
        return self.answers.pop(0)


def test_bootstrap_key_auth_waits_for_sshd_then_proves_key_auth(tmp_path: Path) -> None:
    creds = _creds(tmp_path)
    key = tmp_path / "ssh" / "id"
    key.parent.mkdir()
    key.write_text("private")
    pub = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFakeKeyMaterial netops360-lab"
    key.with_suffix(".pub").write_text(pub + "\n")
    refused = (255, "", "ssh: connect to host 172.30.99.11 port 22: Connection refused")
    runner = ScriptedSsh([refused, refused, (0, "", ""), (0, "", "")])
    recorded: list[str] = []

    class Rec:
        def __init__(self, inner: Transport) -> None:
            self.inner = inner
            self.identity, self.capabilities = inner.identity, inner.capabilities

        def run(self, argv: Any, **kw: Any) -> Any:
            recorded.append(argv[0])
            return self.inner.run(argv, **kw)

    clock = FakeClock()
    res = bootstrap_key_auth(
        "vm1", "172.30.99.11", credentials=creds.path, identity=key,
        known_hosts=tmp_path / "kh" / "known_hosts", askpass_dir=tmp_path / "askpass",
        wait_s=300, runner=runner, wrap=Rec, sleep=clock.sleep, clock=lambda: clock.now,
    )  # fmt: skip
    assert res == KeyAuthResult("admin", "172.30.99.11", True)
    assert len(runner.calls) == 4 and len(clock.sleeps) == 2
    pw_argv, stdin, _, env = runner.calls[2]
    assert "PreferredAuthentications=password" in pw_argv and stdin == pub + "\n"
    assert env is not None and SECRET not in " ".join([*pw_argv, *env.values()])
    key_argv = runner.calls[3][0]
    assert "BatchMode=yes" in key_argv and str(key) in key_argv
    assert key_argv[-1] == "sudo -n true"
    assert recorded == ["sh", "sh", "sh", "sudo"]  # every attempt went through the wrap


def test_bootstrap_key_auth_never_retries_auth_failure(tmp_path: Path) -> None:
    creds = _creds(tmp_path)
    key = tmp_path / "id"
    key.write_text("private")
    key.with_suffix(".pub").write_text("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFake x\n")
    runner = ScriptedSsh([(255, "", "admin@172.30.99.11: Permission denied (password).")])
    with pytest.raises(TransportError, match="Permission denied"):
        bootstrap_key_auth(
            "vm1", "172.30.99.11", credentials=creds.path, identity=key,
            known_hosts=tmp_path / "kh", askpass_dir=tmp_path / "askpass", wait_s=300,
            runner=runner, sleep=lambda s: None,
        )  # fmt: skip
    assert len(runner.calls) == 1
