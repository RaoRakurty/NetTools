"""MockTransport -- FOR OFFLINE TESTS ONLY.

Never used by live code paths: live tests skip when the lab is absent instead
of falling back to this class (CLAUDE.md). Responses are scripted per argv.
"""

from __future__ import annotations

from collections.abc import Sequence

from netops360.errors import TransportError
from netops360.transports.base import (
    DEFAULT_TIMEOUT_S,
    CommandResult,
    TransportCapabilities,
    TransportIdentity,
)

Response = tuple[int, str] | tuple[int, str, str]


class MockTransport:
    def __init__(
        self,
        device: str = "mock",
        responses: dict[tuple[str, ...], Response | list[Response]] | None = None,
    ) -> None:
        self._identity = TransportIdentity("mock", device, f"mock-{device}")
        self._responses: dict[tuple[str, ...], list[Response]] = {}
        self._sticky: dict[tuple[str, ...], Response] = {}
        for argv, resp in (responses or {}).items():
            self.add(argv, resp)
        self.calls: list[tuple[tuple[str, ...], str | None]] = []

    def add(self, argv: Sequence[str], resp: Response | list[Response]) -> None:
        """Script a response. A list is consumed in order; its last item then repeats."""
        key = tuple(argv)
        if isinstance(resp, list):
            self._responses[key] = list(resp)
        else:
            self._sticky[key] = resp

    @property
    def identity(self) -> TransportIdentity:
        return self._identity

    @property
    def capabilities(self) -> TransportCapabilities:
        return TransportCapabilities(stdin=True, platform="mock")

    def run(
        self, argv: Sequence[str], *, stdin: str | None = None, timeout: float = DEFAULT_TIMEOUT_S
    ) -> CommandResult:
        key = tuple(argv)
        self.calls.append((key, stdin))
        if key in self._responses:
            queue = self._responses[key]
            resp = queue.pop(0) if len(queue) > 1 else queue[0]
        elif key in self._sticky:
            resp = self._sticky[key]
        elif key[:1] in (("mkdir",), ("tee",)):
            resp = (0, stdin or "")
        else:
            raise TransportError(f"MockTransport({self._identity.device}): unscripted {key}")
        rc, out = resp[0], resp[1]
        err = resp[2] if len(resp) == 3 else ""
        return CommandResult(key, rc, out, err)
