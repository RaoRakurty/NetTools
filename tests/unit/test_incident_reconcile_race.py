"""Reconcile race (hardening defect 1): concurrent webhook deliveries reconciling the
same incident must never raise ``IncidentTransitionError(CLOSED -> RESOLVED)``.

The race is reproduced deterministically: the store's ``tx()`` is wrapped so that a
competing reconciler runs to completion *between* the outer reconciler's decision
to reconcile (stale ``active_rows`` listing / stale read) and the outer
reconciler's first transaction. Before the fix the outer call read the state
outside its transaction and then attempted RESOLVED on an already CLOSED incident.
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from incident_fixtures import alert, ingest, link_fault_alerts, payload
from netops360.incidents.models import IncidentState
from netops360.incidents.service import reconcile_all, reconcile_incident
from netops360.incidents.store import IncidentStore
from netops360.jobs.store import JobStore

from job_fixtures import FakeClock

pytestmark = [pytest.mark.unit, pytest.mark.failure, pytest.mark.offline]


@pytest.fixture
def inc(tmp_path: Path) -> IncidentStore:
    return IncidentStore(JobStore(tmp_path / "db.sqlite", clock=FakeClock()).init())


def _all_resolved(inc: IncidentStore) -> str:
    ingest(inc, payload(*link_fault_alerts()))
    ingest(inc, payload(*link_fault_alerts("resolved")))
    return str(inc.list_incidents()[0]["incident_id"])


def _transitions(inc: IncidentStore, iid: str) -> list[tuple[str, str]]:
    with inc.jobs.read() as c:
        return [
            (r[0], r[1])
            for r in c.execute(
                "SELECT from_state, to_state FROM incident_transitions WHERE incident_id = ? "
                "AND from_state IS NOT NULL ORDER BY id",
                (iid,),
            )
        ]


def _interpose(inc: IncidentStore, competitor: object) -> None:
    """Run ``competitor()`` once, just before the next ``tx()`` is opened."""
    jobs = inc.jobs
    orig = jobs.tx
    fired = threading.Event()

    @contextmanager
    def tx() -> Iterator[sqlite3.Connection]:
        if not fired.is_set():
            fired.set()
            jobs.tx = orig  # type: ignore[method-assign]
            competitor()  # type: ignore[operator]
            jobs.tx = tx  # type: ignore[method-assign]
        with orig() as c:
            yield c

    jobs.tx = tx  # type: ignore[method-assign]


def test_competing_reconcile_between_listing_and_transition_is_a_noop(
    inc: IncidentStore,
) -> None:
    iid = _all_resolved(inc)
    competitor_changes: list[tuple[str, str, str]] = []
    _interpose(
        inc, lambda: competitor_changes.extend(reconcile_incident(inc.jobs, inc, iid, "other"))
    )
    # Outer reconciler listed the incident as active (OPEN) before the competitor ran.
    changes = reconcile_all(inc.jobs, inc, "alertmanager")
    assert competitor_changes == [(iid, "OPEN", "RESOLVED"), (iid, "RESOLVED", "CLOSED")]
    assert changes == []  # already terminal: idempotent, no exception
    assert _transitions(inc, iid) == [("OPEN", "RESOLVED"), ("RESOLVED", "CLOSED")]
    assert inc.get(iid)["state"] == IncidentState.CLOSED


def test_reconcile_of_closed_incident_is_idempotent(inc: IncidentStore) -> None:
    iid = _all_resolved(inc)
    assert reconcile_incident(inc.jobs, inc, iid) != []
    for _ in range(3):
        assert reconcile_incident(inc.jobs, inc, iid) == []
    assert len(_transitions(inc, iid)) == 2


def test_competitor_escalated_then_closed_is_noop(inc: IncidentStore) -> None:
    ingest(inc, payload(alert("NetOpsDeviceUnreachable", device="leaf2")))
    iid = str(inc.list_incidents()[0]["incident_id"])
    inc.transition(iid, IncidentState.DIAGNOSING, "w", "t")
    inc.transition(iid, IncidentState.ESCALATED, "w", "refused")
    ingest(inc, payload(alert("NetOpsDeviceUnreachable", "resolved", device="leaf2")))
    _interpose(inc, lambda: reconcile_incident(inc.jobs, inc, iid, "other"))
    assert reconcile_incident(inc.jobs, inc, iid, "alertmanager") == []
    assert _transitions(inc, iid)[-1] == ("ESCALATED", "CLOSED")


def test_many_threads_reconcile_exactly_once(inc: IncidentStore) -> None:
    iid = _all_resolved(inc)
    errors: list[BaseException] = []
    results: list[list[tuple[str, str, str]]] = []
    start = threading.Barrier(8)

    def worker() -> None:
        start.wait()
        try:
            results.append(reconcile_all(inc.jobs, inc, "alertmanager"))
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert sum(len(r) for r in results) == 2  # one RESOLVED + one CLOSED, total
    assert _transitions(inc, iid) == [("OPEN", "RESOLVED"), ("RESOLVED", "CLOSED")]
