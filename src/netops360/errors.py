"""Exception hierarchy and the violation record used by every validator."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass


@dataclass(frozen=True, order=True)
class Violation:
    """One intent rule violation.

    ``code`` is a stable machine-readable identifier (tests assert on it),
    ``location`` points at the offending object, ``message`` explains it.
    """

    code: str
    location: str
    message: str

    def __str__(self) -> str:
        return f"[{self.code}] {self.location}: {self.message}"


class NetOps360Error(Exception):
    """Base class for all project errors."""


class IntentError(NetOps360Error):
    """The intent tree could not be loaded or failed validation.

    Carries every violation found, not just the first one.
    """

    def __init__(self, violations: Iterable[Violation]) -> None:
        self.violations: tuple[Violation, ...] = tuple(violations)
        super().__init__(f"{len(self.violations)} intent violation(s)")

    def codes(self) -> set[str]:
        return {v.code for v in self.violations}


class PortNameError(NetOps360Error, ValueError):
    """A port name cannot be mapped to the platform's interface naming."""


class GenerationError(NetOps360Error):
    """Artifact generation failed or produced output that differs from disk."""


class TransportError(NetOps360Error):
    """A command could not be executed on the target (not a nonzero exit)."""


class CommandError(NetOps360Error):
    """A read command returned a nonzero exit status or unusable output."""

    def __init__(self, message: str, argv: tuple[str, ...] = (), returncode: int | None = None):
        self.argv = argv
        self.returncode = returncode
        super().__init__(message)


class CapabilityError(NetOps360Error):
    """The target lacks a capability or identity we require (fail closed)."""


class ReadinessError(NetOps360Error):
    """The target did not become ready for writes within the allowed time."""


class RecoveryRequiredError(NetOps360Error):
    """A write's postconditions were not met. Never retried automatically.

    The operator must inspect the device (evidence bundle) and recover
    deliberately (re-deploy + re-apply intent in Slice B).
    """


class LabError(NetOps360Error):
    """Lab lifecycle precondition failed (stale artifacts, host resources, ...)."""


class EvidenceError(NetOps360Error):
    """An evidence bundle is malformed or failed verification."""


class AuthorizationError(NetOps360Error):
    """A disruptive operation was requested without explicit authorization."""


class ScenarioError(NetOps360Error):
    """A fault scenario definition or its parameters are invalid."""
