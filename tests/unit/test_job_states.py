"""Every job state transition: each allowed edge passes, every other edge is refused."""

from __future__ import annotations

import itertools

import pytest

from netops360.jobs.states import (
    ALLOWED,
    EXIT_FOR_STATE,
    TERMINAL,
    JobState,
    TransitionError,
    check_transition,
)

pytestmark = [pytest.mark.unit, pytest.mark.offline]

S = JobState
ALL_PAIRS = list(itertools.product(list(JobState), list(JobState)))
ALLOWED_PAIRS = [(a, b) for a, b in ALL_PAIRS if b in ALLOWED[a]]
FORBIDDEN_PAIRS = [(a, b) for a, b in ALL_PAIRS if b not in ALLOWED[a]]


def test_table_covers_every_spec_state() -> None:
    spec = [
        "CREATED", "PLANNED", "WAITING_APPROVAL", "APPROVED", "ACQUIRING_LOCKS", "PRECHECKING",
        "RUNNING", "VALIDATING", "SUCCEEDED", "FAILED", "ROLLBACK_REQUIRED", "ROLLING_BACK",
        "ROLLED_BACK", "RECOVERY_REQUIRED", "CANCELLED", "STALE",
    ]  # fmt: skip
    assert [s.value for s in JobState] == spec
    assert set(ALLOWED) == set(JobState)


@pytest.mark.parametrize(("src", "dst"), ALLOWED_PAIRS, ids=str)
def test_allowed_edge(src: JobState, dst: JobState) -> None:
    check_transition(src, dst)


@pytest.mark.parametrize(("src", "dst"), FORBIDDEN_PAIRS, ids=str)
def test_forbidden_edge(src: JobState, dst: JobState) -> None:
    with pytest.raises(TransitionError):
        check_transition(src, dst)


def test_terminal_states_have_no_exits_and_exit_codes() -> None:
    for t in TERMINAL:
        assert ALLOWED[t] == frozenset()
        assert t in EXIT_FOR_STATE
    assert EXIT_FOR_STATE[S.RECOVERY_REQUIRED] == 5
    assert EXIT_FOR_STATE[S.STALE] == 4
    assert EXIT_FOR_STATE[S.SUCCEEDED] == 0


def test_key_safety_edges() -> None:
    # never skip approval, never jump from apply to success without validation
    assert S.RUNNING not in ALLOWED[S.WAITING_APPROVAL]
    assert S.SUCCEEDED not in ALLOWED[S.RUNNING]
    assert S.ROLLED_BACK not in ALLOWED[S.RUNNING]
    # a failed rollback can only end in RECOVERY_REQUIRED
    assert ALLOWED[S.ROLLING_BACK] == {S.ROLLED_BACK, S.RECOVERY_REQUIRED}
    # stale is detected before any write (and on restart without writes)
    assert S.STALE in ALLOWED[S.PRECHECKING]
    assert S.STALE not in ALLOWED[S.VALIDATING]
