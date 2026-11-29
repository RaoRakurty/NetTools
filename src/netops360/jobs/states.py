"""Durable job state machine (docs/project_spec.md "Durable job state machine", ADR-0011).

Every transition is validated against the explicit edge table below; anything
not listed is forbidden. Some edges carry extra code-level guards (documented
next to the edge and enforced by the store/executor), e.g. PLANNED -> APPROVED
only for a plan whose approval requirement is "none" (an empty change).
"""

from __future__ import annotations

from enum import StrEnum


class JobState(StrEnum):
    CREATED = "CREATED"
    PLANNED = "PLANNED"
    WAITING_APPROVAL = "WAITING_APPROVAL"
    APPROVED = "APPROVED"
    ACQUIRING_LOCKS = "ACQUIRING_LOCKS"
    PRECHECKING = "PRECHECKING"
    RUNNING = "RUNNING"
    VALIDATING = "VALIDATING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    ROLLBACK_REQUIRED = "ROLLBACK_REQUIRED"
    ROLLING_BACK = "ROLLING_BACK"
    ROLLED_BACK = "ROLLED_BACK"
    RECOVERY_REQUIRED = "RECOVERY_REQUIRED"
    CANCELLED = "CANCELLED"
    STALE = "STALE"


S = JobState

TERMINAL: frozenset[JobState] = frozenset(
    {S.SUCCEEDED, S.FAILED, S.ROLLED_BACK, S.RECOVERY_REQUIRED, S.CANCELLED, S.STALE}
)

# States in which a worker holds (or held) the job lease and may have touched devices.
EXECUTING: frozenset[JobState] = frozenset(
    {
        S.ACQUIRING_LOCKS,
        S.PRECHECKING,
        S.RUNNING,
        S.VALIDATING,
        S.ROLLBACK_REQUIRED,
        S.ROLLING_BACK,
    }
)

ALLOWED: dict[JobState, frozenset[JobState]] = {
    S.CREATED: frozenset({S.PLANNED, S.CANCELLED}),
    # PLANNED -> APPROVED: guard "approval_requirement == none" (empty change).
    S.PLANNED: frozenset({S.WAITING_APPROVAL, S.APPROVED, S.CANCELLED, S.STALE}),
    S.WAITING_APPROVAL: frozenset({S.APPROVED, S.CANCELLED, S.STALE}),
    S.APPROVED: frozenset({S.ACQUIRING_LOCKS, S.CANCELLED, S.STALE}),
    S.ACQUIRING_LOCKS: frozenset({S.PRECHECKING, S.FAILED, S.CANCELLED, S.STALE}),
    S.PRECHECKING: frozenset({S.RUNNING, S.FAILED, S.CANCELLED, S.STALE}),
    # RUNNING -> CANCELLED / STALE: guard "no write has started" (enforced by executor
    # and restart classification); after a write, cancellation means rollback.
    S.RUNNING: frozenset(
        {
            S.VALIDATING,
            S.ROLLBACK_REQUIRED,
            S.RECOVERY_REQUIRED,
            S.FAILED,
            S.CANCELLED,
            S.STALE,
        }
    ),
    S.VALIDATING: frozenset({S.SUCCEEDED, S.FAILED, S.ROLLBACK_REQUIRED, S.RECOVERY_REQUIRED}),
    S.ROLLBACK_REQUIRED: frozenset({S.ROLLING_BACK, S.RECOVERY_REQUIRED}),
    S.ROLLING_BACK: frozenset({S.ROLLED_BACK, S.RECOVERY_REQUIRED}),
    S.SUCCEEDED: frozenset(),
    S.FAILED: frozenset(),
    S.ROLLED_BACK: frozenset(),
    S.RECOVERY_REQUIRED: frozenset(),
    S.CANCELLED: frozenset(),
    S.STALE: frozenset(),
}


class TransitionError(ValueError):
    """A state transition not in the allowed-edge table was attempted."""


def check_transition(src: JobState, dst: JobState) -> None:
    if dst not in ALLOWED[src]:
        raise TransitionError(f"forbidden job transition {src} -> {dst}")


# CLI exit code for a terminal state (CLAUDE.md exit codes).
EXIT_FOR_STATE: dict[JobState, int] = {
    S.SUCCEEDED: 0,
    S.FAILED: 1,
    S.ROLLED_BACK: 1,
    S.CANCELLED: 1,
    S.STALE: 4,
    S.RECOVERY_REQUIRED: 5,
}
