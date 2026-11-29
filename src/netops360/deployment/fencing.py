"""Fenced transport: re-check the device lock's fencing token before every write.

Classification is by argv and errs on the side of "write": anything that is not
a known read is treated as a write and fenced. A failed fence check raises
LockLostError before the command reaches the device (ADR-0011, threat T13/T14).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence

from netops360.transports.base import (
    DEFAULT_TIMEOUT_S,
    CommandResult,
    Transport,
    TransportCapabilities,
    TransportIdentity,
)

_READ_BINARIES = frozenset(
    {"cat", "sonic-cfggen", "redis-cli", "ps", "which", "sha256sum", "ls", "ping"}
)
_READ_CONFIG_SUBCOMMANDS = frozenset({"list-checkpoints"})
# iproute2: read only for these objects with no verb or a show/list/get verb (F13).
# Any other option (e.g. -n <netns>, -batch <file>) makes the command a write.
_IP_READ_FLAGS = frozenset(
    {"-j", "-json", "-s", "-stats", "-4", "-6", "-o", "-oneline", "-d", "-details"}
    | {"-br", "-brief", "-c", "-color", "-p", "-pretty"}
)
_IP_OBJECTS = frozenset(
    {"addr", "address", "a", "link", "l", "route", "r", "neigh", "neighbor", "n", "rule"}
)
_IP_READ_VERBS = frozenset({"show", "list", "ls", "lst", "get"})


def _ip_is_write(rest: list[str]) -> bool:
    i = 0
    while i < len(rest) and rest[i].startswith("-"):
        if rest[i] not in _IP_READ_FLAGS:
            return True
        i += 1
    if i >= len(rest) or rest[i] not in _IP_OBJECTS:
        return True
    verb = rest[i + 1] if i + 1 < len(rest) else None
    return verb is not None and verb not in _IP_READ_VERBS


def is_write(argv: Sequence[str]) -> bool:  # noqa: PLR0911
    if not argv:
        return False
    prog, rest = argv[0], list(argv[1:])
    if prog in _READ_BINARIES:
        if prog == "redis-cli":  # read-only verbs only (never write via Redis)
            verbs = [a.upper() for a in rest if not a.startswith("-") and not a.isdigit()]
            return not verbs or verbs[0] not in ("HGETALL", "KEYS", "GET", "HGET", "SCAN")
        return False
    if prog == "ip":
        return _ip_is_write(rest)
    if prog == "supervisorctl":
        return rest[:1] != ["status"]
    if prog == "config":
        return not (
            "--help" in rest or "-h" in rest or (rest and rest[0] in _READ_CONFIG_SUBCOMMANDS)
        )
    if prog == "vtysh":
        if rest[:1] == ["-c"] and len(rest) == 2:
            cmd = rest[1].strip()
            return not cmd.startswith("show ")
        return True  # vtysh -f <file> and anything else
    return True  # tee, mkdir, rm, ... and unknown commands


class FencedTransport:
    def __init__(self, inner: Transport, fence: Callable[[], None]) -> None:
        self._inner = inner
        self._fence = fence
        self.writes = 0

    @property
    def identity(self) -> TransportIdentity:
        return self._inner.identity

    @property
    def capabilities(self) -> TransportCapabilities:
        return self._inner.capabilities

    def run(
        self, argv: Sequence[str], *, stdin: str | None = None, timeout: float = DEFAULT_TIMEOUT_S
    ) -> CommandResult:
        if is_write(argv):
            self._fence()
            self.writes += 1
        return self._inner.run(argv, stdin=stdin, timeout=timeout)
