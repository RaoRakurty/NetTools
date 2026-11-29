"""``docker exec`` transport for Containerlab nodes.

Container names follow Containerlab's convention ``clab-<lab>-<node>``; the lab
name for an environment is ``netops360-<env>``. Commands are argument lists
passed straight to ``docker exec`` (never a shell string).
"""

from __future__ import annotations

import subprocess
import time
from collections.abc import Callable, Sequence

from netops360.errors import TransportError
from netops360.transports.base import (
    DEFAULT_TIMEOUT_S,
    CommandResult,
    TransportCapabilities,
    TransportIdentity,
    validate_device_name,
    validate_lab_name,
)

ProcessRunner = Callable[[list[str], str | None, float], tuple[int, str, str]]


def lab_name(env: str) -> str:
    return validate_lab_name(f"netops360-{env}")


def container_name(env: str, device: str) -> str:
    return f"clab-{lab_name(env)}-{validate_device_name(device)}"


def subprocess_runner(argv: list[str], stdin: str | None, timeout: float) -> tuple[int, str, str]:
    """Run a local process; raise TransportError if it cannot start or times out."""
    try:
        proc = subprocess.run(  # noqa: S603 (argument list, no shell)
            argv,
            input=stdin,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise TransportError(f"executable not found: {argv[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise TransportError(f"timed out after {timeout:.0f}s: {' '.join(argv)}") from exc
    return proc.returncode, proc.stdout, proc.stderr


class DockerExecTransport:
    def __init__(
        self,
        env: str,
        device: str,
        *,
        platform: str = "sonic-vs",
        docker: str = "docker",
        runner: ProcessRunner = subprocess_runner,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._container = container_name(env, device)
        self._identity = TransportIdentity("docker-exec", device, self._container)
        self._capabilities = TransportCapabilities(stdin=True, platform=platform)
        self._docker = docker
        self._runner = runner
        self._clock = clock

    @property
    def identity(self) -> TransportIdentity:
        return self._identity

    @property
    def capabilities(self) -> TransportCapabilities:
        return self._capabilities

    def run(
        self, argv: Sequence[str], *, stdin: str | None = None, timeout: float = DEFAULT_TIMEOUT_S
    ) -> CommandResult:
        args = [str(a) for a in argv]
        if not args:
            raise ValueError("empty argv")
        cmd = [self._docker, "exec"]
        if stdin is not None:
            cmd.append("-i")
        cmd += [self._container, *args]
        start = self._clock()
        rc, out, err = self._runner(cmd, stdin, timeout)
        return CommandResult(tuple(args), rc, out, err, self._clock() - start)
