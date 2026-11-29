"""Transport protocol and result types.

A transport executes one argument vector on one target and reports its
identity and capabilities. It never interprets output and never retries:
retry policy belongs to callers, and only for safe reads.

SSHTransport is DEFERRED (not in Slice B): sonic-vs nodes are reached with
``docker exec`` only. See docs/project_spec.md "Python engineering standards".
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

from netops360.errors import CommandError

DEFAULT_TIMEOUT_S = 60.0

_DEVICE_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
_LAB_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
# Files we stage inside a node live under one fixed directory only.
STAGING_DIR = "/tmp/netops360"  # noqa: S108 (path inside the lab container, not the host)
_STAGING_FILE_RE = re.compile(r"^/tmp/netops360/[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def validate_device_name(name: str) -> str:
    if _DEVICE_RE.fullmatch(name) is None:
        raise ValueError(f"invalid device name {name!r}")
    return name


def validate_lab_name(name: str) -> str:
    if _LAB_RE.fullmatch(name) is None:
        raise ValueError(f"invalid lab name {name!r}")
    return name


def validate_staging_path(path: str) -> str:
    if _STAGING_FILE_RE.fullmatch(path) is None:
        raise ValueError(f"staging path {path!r} must be a plain file under {STAGING_DIR}/")
    return path


@dataclass(frozen=True)
class CommandResult:
    argv: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str
    duration_s: float = 0.0

    @property
    def ok(self) -> bool:
        return self.returncode == 0

    def check(self) -> CommandResult:
        """Return self, or raise CommandError for a nonzero exit."""
        if self.returncode != 0:
            tail = (self.stderr or self.stdout).strip().splitlines()[-3:]
            raise CommandError(
                f"command failed (rc={self.returncode}): {' '.join(self.argv)}: {' | '.join(tail)}",
                argv=self.argv,
                returncode=self.returncode,
            )
        return self


@dataclass(frozen=True)
class TransportIdentity:
    kind: str  # "docker-exec" | "mock"
    device: str
    target: str  # e.g. container name


@dataclass(frozen=True)
class TransportCapabilities:
    stdin: bool = True
    platform: str = "unknown"  # "sonic-vs" | "linux" | "mock"
    notes: tuple[str, ...] = field(default_factory=tuple)


@runtime_checkable
class Transport(Protocol):
    @property
    def identity(self) -> TransportIdentity: ...

    @property
    def capabilities(self) -> TransportCapabilities: ...

    def run(
        self, argv: Sequence[str], *, stdin: str | None = None, timeout: float = DEFAULT_TIMEOUT_S
    ) -> CommandResult: ...


RunObserver = Callable[[TransportIdentity, CommandResult], None]


class RecordingTransport:
    """Wraps a transport and reports every executed command to an observer.

    Used to feed the evidence recorder; it adds no behaviour of its own.
    """

    def __init__(self, inner: Transport, observer: RunObserver) -> None:
        self._inner = inner
        self._observer = observer

    @property
    def identity(self) -> TransportIdentity:
        return self._inner.identity

    @property
    def capabilities(self) -> TransportCapabilities:
        return self._inner.capabilities

    def run(
        self, argv: Sequence[str], *, stdin: str | None = None, timeout: float = DEFAULT_TIMEOUT_S
    ) -> CommandResult:
        result = self._inner.run(argv, stdin=stdin, timeout=timeout)
        self._observer(self._inner.identity, result)
        return result


def put_file(transport: Transport, path: str, content: str) -> None:
    """Write ``content`` to ``path`` inside the target via ``tee`` on stdin (no shell)."""
    validate_staging_path(path)
    transport.run(["mkdir", "-p", STAGING_DIR]).check()
    transport.run(["tee", path], stdin=content).check()
