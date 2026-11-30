"""SSH transport for VM-based nodes (``sonic-vm``) over the system ``ssh`` client.

Why system ``ssh`` and not a Python SSH library (ADR-0009 seam, Slice F):

* no new dependency, and OpenSSH's host-key handling, ciphers and agent
  behaviour are the ones operators already trust;
* every call is an argument list (``subprocess`` without a shell on our side);
* steady-state auth is **key-only** (``BatchMode=yes``, ``IdentitiesOnly=yes``,
  password and keyboard-interactive disabled), with a project key under
  ``secrets/ssh/`` that :func:`bootstrap_authorized_key` installs once;
* the one-time bootstrap needs the node's password (Containerlab default
  credentials for ``sonic-vm``). It is never put on a command line or in the
  environment: OpenSSH asks an ``SSH_ASKPASS`` helper
  (:mod:`netops360.transports.askpass`), which reads it from a 0600
  credentials file. Only the *path* of that file is passed in the environment.

Host keys: a project ``known_hosts`` (``tmp/ssh/known_hosts`` by default) with
``StrictHostKeyChecking=accept-new``: the first key is pinned, a changed key
fails closed (a redeployed lab node gets a new key; drop it explicitly with
:func:`forget_host_key`).

Remote execution: OpenSSH sends one command string that the remote login shell
parses, so the argv is joined with :func:`shlex.join` (each element quoted).
"""

from __future__ import annotations

import os
import re
import shlex
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from ipaddress import IPv4Address
from pathlib import Path

from netops360.errors import TransportError
from netops360.transports.base import (
    DEFAULT_TIMEOUT_S,
    CommandResult,
    Transport,
    TransportCapabilities,
    TransportIdentity,
    validate_device_name,
)

ASKPASS_CREDENTIALS_ENV = "NETOPS360_SSH_CREDENTIALS"
DEFAULT_KNOWN_HOSTS = Path("tmp/ssh/known_hosts")
DEFAULT_IDENTITY = Path("secrets/ssh/netops360_lab_ed25519")
DEFAULT_CREDENTIALS = Path("secrets/sonic_vm_credentials")

_USER_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
_HOSTNAME_RE = re.compile(r"^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?$")

SshRunner = Callable[[list[str], str | None, float, Mapping[str, str] | None], tuple[int, str, str]]


def validate_user(user: str) -> str:
    if _USER_RE.fullmatch(user) is None:
        raise ValueError(f"invalid SSH user name {user!r}")
    return user


def validate_host(host: str) -> str:
    """Accept an IPv4 address or a plain lower-case DNS name (never an option)."""
    try:
        return str(IPv4Address(host))
    except ValueError:
        pass
    if _HOSTNAME_RE.fullmatch(host) is None:
        raise ValueError(f"invalid SSH host {host!r}")
    return host


def ssh_subprocess_runner(
    argv: list[str], stdin: str | None, timeout: float, env: Mapping[str, str] | None
) -> tuple[int, str, str]:
    """Run ssh locally. stdin is /dev/null unless given (ssh must never read our tty)."""
    full_env = None
    if env is not None:
        full_env = dict(os.environ)
        full_env.update(env)
    try:
        proc = subprocess.run(  # noqa: S603 (argument list, no shell)
            argv,
            input=stdin,
            stdin=subprocess.DEVNULL if stdin is None else None,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=full_env,
        )
    except FileNotFoundError as exc:
        raise TransportError(f"executable not found: {argv[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise TransportError(f"ssh timed out after {timeout:.0f}s ({argv[-2]})") from exc
    return proc.returncode, proc.stdout, proc.stderr


# --------------------------------------------------------------------------- credentials


@dataclass(frozen=True)
class FileCredentialProvider:
    """Reads ``username=`` / ``password=`` lines from a git-ignored 0600 file.

    The password is only ever read by the askpass helper process; this class
    exposes the user name and a validity check so callers fail closed early.
    """

    path: Path = DEFAULT_CREDENTIALS

    def _check_mode(self) -> None:
        try:
            st = self.path.stat()
        except FileNotFoundError:
            raise TransportError(f"credentials file {self.path} does not exist") from None
        if stat.S_IMODE(st.st_mode) & 0o077:
            raise TransportError(
                f"credentials file {self.path} must not be group/world accessible (chmod 600)"
            )
        if st.st_uid != os.getuid():
            raise TransportError(f"credentials file {self.path} is not owned by this user")

    def _fields(self) -> dict[str, str]:
        self._check_mode()
        out: dict[str, str] = {}
        for line in self.path.read_text(encoding="utf-8").splitlines():
            key, sep, value = line.partition("=")
            if sep and not line.lstrip().startswith("#"):
                out[key.strip()] = value.strip()
        return out

    @property
    def username(self) -> str:
        user = self._fields().get("username")
        if not user:
            raise TransportError(f"credentials file {self.path} has no username")
        return validate_user(user)

    def password(self) -> str:
        """Only for the askpass helper. Never log or pass on argv."""
        pw = self._fields().get("password")
        if not pw:
            raise TransportError(f"credentials file {self.path} has no password")
        return pw


def write_credentials_file(path: Path, username: str, password: str) -> None:
    """Create the credentials file with mode 0600 (refuses to overwrite)."""
    validate_user(username)
    if "\n" in password or not password:
        raise ValueError("password must be a non-empty single line")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.parent.chmod(0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(f"username={username}\npassword={password}\n")


# --------------------------------------------------------------------------- transport


@dataclass(frozen=True)
class SshOptions:
    known_hosts: Path = DEFAULT_KNOWN_HOSTS
    connect_timeout_s: int = 10
    port: int = 22
    server_alive_interval_s: int = 15
    extra: tuple[str, ...] = field(default_factory=tuple)  # vetted -o key=value only


class SSHTransport:
    """Transport over ``ssh`` with key auth (default) or askpass password auth.

    ``password_credentials`` switches to password mode and is meant only for
    :func:`bootstrap_authorized_key`.
    """

    def __init__(
        self,
        device: str,
        host: str,
        user: str,
        *,
        identity_file: Path | None = DEFAULT_IDENTITY,
        password_credentials: FileCredentialProvider | None = None,
        askpass_program: Path | None = None,
        options: SshOptions | None = None,
        platform: str = "sonic-vm",
        ssh: str = "ssh",
        runner: SshRunner = ssh_subprocess_runner,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._device = validate_device_name(device)
        self._host = validate_host(host)
        self._user = validate_user(user)
        self._opts = options or SshOptions()
        if not 1 <= self._opts.port <= 65535:
            raise ValueError(f"invalid SSH port {self._opts.port}")
        for opt in self._opts.extra:
            if re.fullmatch(r"[A-Za-z]+=[A-Za-z0-9_.,@/:-]+", opt) is None:
                raise ValueError(f"invalid extra ssh option {opt!r}")
        if password_credentials is not None and askpass_program is None:
            raise ValueError("password mode needs an askpass program")
        if password_credentials is None and identity_file is None:
            raise ValueError("key mode needs an identity file")
        self._identity_file = identity_file
        self._creds = password_credentials
        self._askpass = askpass_program
        self._ssh = ssh
        self._runner = runner
        self._clock = clock
        mode = "password-askpass" if password_credentials is not None else "key"
        self._identity = TransportIdentity("ssh", self._device, f"{self._user}@{self._host}")
        self._capabilities = TransportCapabilities(
            stdin=True, platform=platform, notes=(f"auth={mode}",)
        )

    @property
    def identity(self) -> TransportIdentity:
        return self._identity

    @property
    def capabilities(self) -> TransportCapabilities:
        return self._capabilities

    def base_argv(self) -> list[str]:
        o = self._opts
        argv = [
            self._ssh,
            "-p",
            str(o.port),
            "-o",
            f"UserKnownHostsFile={o.known_hosts}",
            "-o",
            "StrictHostKeyChecking=accept-new",
            "-o",
            f"ConnectTimeout={o.connect_timeout_s}",
            "-o",
            f"ServerAliveInterval={o.server_alive_interval_s}",
            "-o",
            "LogLevel=ERROR",
            "-F",
            "none",  # ignore user/system ssh_config (e.g. Containerlab's StrictHostKeyChecking=no)
        ]
        if self._creds is None:
            assert self._identity_file is not None  # noqa: S101 (checked in __init__)
            argv += [
                "-o",
                "BatchMode=yes",
                "-o",
                "IdentitiesOnly=yes",
                "-o",
                "PasswordAuthentication=no",
                "-o",
                "KbdInteractiveAuthentication=no",
                "-i",
                str(self._identity_file),
            ]
        else:
            argv += [
                "-o",
                "BatchMode=no",
                "-o",
                "PreferredAuthentications=password",
                "-o",
                "PubkeyAuthentication=no",
                "-o",
                "NumberOfPasswordPrompts=1",
            ]
        for opt in o.extra:
            argv += ["-o", opt]
        return argv

    def _env(self) -> dict[str, str] | None:
        if self._creds is None:
            return None
        return {
            "SSH_ASKPASS": str(self._askpass),
            "SSH_ASKPASS_REQUIRE": "force",
            "DISPLAY": os.environ.get("DISPLAY", ":0"),
            ASKPASS_CREDENTIALS_ENV: str(self._creds.path.resolve()),
        }

    def run(
        self, argv: Sequence[str], *, stdin: str | None = None, timeout: float = DEFAULT_TIMEOUT_S
    ) -> CommandResult:
        args = [str(a) for a in argv]
        if not args:
            raise ValueError("empty argv")
        cmd = [*self.base_argv(), f"{self._user}@{self._host}", shlex.join(args)]
        start = self._clock()
        rc, out, err = self._runner(cmd, stdin, timeout, self._env())
        if rc == 255:  # ssh's own failure (connect, auth, host key), not the remote command
            tail = err.strip().splitlines()[-1:] or ["no stderr"]
            raise TransportError(f"ssh to {self._identity.target} failed: {tail[0]}")
        return CommandResult(tuple(args), rc, out, err, self._clock() - start)


def sudo(argv: Sequence[str]) -> list[str]:
    """Prefix argv with non-interactive sudo (fails instead of prompting)."""
    return ["sudo", "-n", *argv]


# --------------------------------------------------------------------------- bootstrap helpers

_AUTHORIZE_SCRIPT = (
    "umask 077; mkdir -p ~/.ssh; k=$(cat); "
    'grep -qxF "$k" ~/.ssh/authorized_keys 2>/dev/null'
    ' || printf "%s\\n" "$k" >> ~/.ssh/authorized_keys'
)
_PUBKEY_RE = re.compile(r"^ssh-ed25519 [A-Za-z0-9+/=]+( [A-Za-z0-9@._-]+)?$")


def ensure_keypair(
    path: Path = DEFAULT_IDENTITY,
    *,
    comment: str = "netops360-lab",
    runner: Callable[[list[str]], int] | None = None,
) -> Path:
    """Create an ed25519 key pair (no passphrase, 0600, lab only) if absent."""
    if path.exists():
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.parent.chmod(0o700)
    argv = ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", comment, "-f", str(path)]
    if runner is not None:
        rc = runner(argv)
    else:
        rc = subprocess.run(argv, capture_output=True, check=False).returncode  # noqa: S603
    if rc != 0:
        raise TransportError(f"ssh-keygen failed (rc={rc})")
    path.chmod(0o600)
    return path


def bootstrap_authorized_key(transport: Transport, public_key: str) -> CommandResult:
    """Append ``public_key`` to the remote ``~/.ssh/authorized_keys`` (idempotent).

    The key travels on stdin; the remote script is a fixed string.
    """
    key = public_key.strip()
    if _PUBKEY_RE.fullmatch(key) is None:
        raise ValueError("expected a single ssh-ed25519 public key line")
    return transport.run(["sh", "-c", _AUTHORIZE_SCRIPT], stdin=key + "\n").check()


def write_askpass_wrapper(directory: Path) -> Path:
    """Write the SSH_ASKPASS wrapper (0700) that runs :mod:`netops360.transports.askpass`."""
    directory.mkdir(parents=True, exist_ok=True)
    directory.chmod(0o700)
    path = directory / "askpass"
    path.write_text(
        f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -m netops360.transports.askpass "$@"\n',
        encoding="utf-8",
    )
    path.chmod(0o700)
    return path


def forget_host_key(
    host: str,
    known_hosts: Path = DEFAULT_KNOWN_HOSTS,
    *,
    runner: Callable[[list[str]], int] | None = None,
) -> bool:
    """Remove ``host`` from the project known_hosts (after a deliberate redeploy)."""
    validate_host(host)
    if not known_hosts.exists():
        return False
    argv = ["ssh-keygen", "-q", "-f", str(known_hosts), "-R", host]
    if runner is not None:
        return runner(argv) == 0
    return subprocess.run(argv, capture_output=True, check=False).returncode == 0  # noqa: S603


# --------------------------------------------------------------------------- key-auth bootstrap

# ssh's own connection-level failures while a node boots. Authentication and
# host-key failures are deliberately absent: those are never retried.
CONNECT_ERRORS = (
    "Connection refused",
    "timed out",
    "Connection reset",
    "No route to host",
    "Connection closed",
    "kex_exchange_identification",
)
DEFAULT_ASKPASS_DIR = Path("tmp/ssh")


def retry_connect(
    fn: Callable[[], object],
    wait_s: float,
    poll_s: float = 5.0,
    *,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Call ``fn`` until it succeeds, retrying only connection-level ssh failures
    (:data:`CONNECT_ERRORS`) for up to ``wait_s`` seconds. Anything else raises."""
    deadline = clock() + wait_s
    while True:
        try:
            fn()
            return
        except TransportError as exc:
            if clock() >= deadline or not any(e in str(exc) for e in CONNECT_ERRORS):
                raise
        sleep(poll_s)


@dataclass(frozen=True)
class KeyAuthResult:
    user: str
    host: str
    sudo_ok: bool


def bootstrap_key_auth(
    device: str,
    host: str,
    *,
    credentials: Path = DEFAULT_CREDENTIALS,
    identity: Path = DEFAULT_IDENTITY,
    known_hosts: Path = DEFAULT_KNOWN_HOSTS,
    askpass_dir: Path = DEFAULT_ASKPASS_DIR,
    wait_s: float = 0,
    poll_s: float = 5.0,
    runner: SshRunner = ssh_subprocess_runner,
    wrap: Callable[[Transport], Transport] = lambda t: t,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> KeyAuthResult:
    """Install the project key on a node with the 0600 credentials file, then prove
    key-only auth and report passwordless sudo (``netops ssh bootstrap``).

    The password is read by the SSH_ASKPASS helper; it never appears on a command
    line, in the environment, or in output. ``wait_s`` waits for a booting node's
    sshd by retrying only connection-level failures, never authentication or a
    changed host key (the key install is an idempotent append). ``wrap`` lets a
    caller record the commands (e.g. ``RecordingTransport``). Raises
    TransportError/ValueError on failure.
    """
    creds = FileCredentialProvider(credentials)
    user = creds.username
    key = ensure_keypair(identity)
    known_hosts.parent.mkdir(parents=True, exist_ok=True)
    known_hosts.parent.chmod(0o700)
    askpass = write_askpass_wrapper(askpass_dir)
    opts = SshOptions(known_hosts=known_hosts)
    pw_transport = wrap(
        SSHTransport(
            device,
            host,
            user,
            identity_file=None,
            password_credentials=creds,
            askpass_program=askpass.resolve(),
            options=opts,
            runner=runner,
        )
    )
    public_key = key.with_suffix(".pub").read_text(encoding="utf-8")
    retry_connect(
        lambda: bootstrap_authorized_key(pw_transport, public_key),
        wait_s,
        poll_s,
        sleep=sleep,
        clock=clock,
    )
    key_transport = wrap(
        SSHTransport(device, host, user, identity_file=key, options=opts, runner=runner)
    )
    res = key_transport.run(["sudo", "-n", "true"])
    return KeyAuthResult(user, host, res.ok)
