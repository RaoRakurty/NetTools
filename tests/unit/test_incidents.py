"""Slice G ingest + incidents: dedup/idempotency/out-of-order matrix, replayed deliveries,
correlation, validated incident transitions, append-only history, restart durability,
reconciliation with alerts and jobs, token-bucket rate limiting."""

from __future__ import annotations

import sqlite3
from itertools import product
from pathlib import Path

import pytest

from incident_fixtures import T1, T2, alert, ingest, link_fault_alerts, payload
from netops360.api.app import TokenBucket
from netops360.incidents.correlate import domain_for
from netops360.incidents.models import (
    ALLOWED,
    AmWebhook,
    IncidentState,
    IncidentTransitionError,
    canonical_time,
    check_incident_transition,
    parse_am_time,
)
from netops360.incidents.service import reconcile_all
from netops360.incidents.store import IncidentStore
from netops360.jobs.store import JobStore

from job_fixtures import FakeClock
from sim_fabric import full_gen

pytestmark = [pytest.mark.unit, pytest.mark.offline]


@pytest.fixture
def inc(tmp_path: Path) -> IncidentStore:
    return IncidentStore(JobStore(tmp_path / "db.sqlite", clock=FakeClock()).init())


def outcomes(res: object) -> list[str]:
    return [a.outcome for a in res.alerts]  # type: ignore[attr-defined]


# ------------------------------------------------------------------ schema / time


def test_alertmanager_times_and_dedup_key() -> None:
    assert parse_am_time("0001-01-01T00:00:00Z") is None
    assert canonical_time(T1) == "2026-11-29T12:00:15.123456Z"  # ns truncated to us
    assert canonical_time("2026-11-29T13:00:15.1+01:00") == "2026-11-29T12:00:15.100000Z"
    a = AmWebhook.model_validate(payload(alert("X", device="leaf1"))).alerts[0]
    assert a.dedup_key() == f"{a.fingerprint}|firing|2026-11-29T12:00:15.123456Z"


@pytest.mark.parametrize(
    "mutate",
    [
        lambda b: b.update(version="3"),
        lambda b: b.update(alerts=[]),
        lambda b: b["alerts"][0].update(status="pending"),
        lambda b: b["alerts"][0].update(fingerprint="ZZZ"),
        lambda b: b["alerts"][0].update(startsAt="yesterday"),
        lambda b: b["alerts"][0]["labels"].pop("alertname"),
        lambda b: b["alerts"][0]["labels"].update({"bad-key": "x"}),
        lambda b: b["alerts"][0]["labels"].update({f"k{i}": "v" for i in range(70)}),
    ],
)
def test_schema_rejects_malformed_payloads(mutate: object) -> None:
    body = payload(alert("X", device="leaf1"))
    mutate(body)  # type: ignore[operator]
    with pytest.raises(ValueError):
        AmWebhook.model_validate(body)


# ------------------------------------------------------------------ dedup matrix


def test_duplicate_firing_creates_one_incident_and_one_transition(inc: IncidentStore) -> None:
    a = alert("NetOpsDeviceUnreachable", device="leaf2")
    r1 = ingest(inc, payload(a))
    r2 = ingest(inc, payload(a, group="other-group"))  # different body, same alert
    assert outcomes(r1) == ["new_firing"] and outcomes(r2) == ["duplicate"]
    rows = inc.list_incidents()
    assert len(rows) == 1
    full = inc.get(rows[0]["incident_id"])
    assert [t["to_state"] for t in full["transitions"]] == ["OPEN"]
    assert len(full["alerts"]) == 1


def test_replayed_delivery_is_recorded_and_not_applied(inc: IncidentStore) -> None:
    body = payload(*link_fault_alerts())
    first = ingest(inc, body)
    again = ingest(inc, body)
    assert first.outcome == "accepted" and again.outcome == "replay"
    assert again.replay_of == first.delivery_id and again.alerts == []
    deliveries = inc.deliveries()
    assert [d["outcome"] for d in deliveries] == ["replay", "accepted"]
    assert deliveries[0]["body_json"] is None and deliveries[1]["body_json"]
    counters = inc.metrics_snapshot()["counters"]
    assert counters["webhook_received_total"] == 2
    assert counters["webhook_deduplicated_total"] == 3  # the replay's 3 alerts


def test_firing_then_resolved_is_idempotent(inc: IncidentStore) -> None:
    a = alert("NetOpsDeviceUnreachable", device="leaf2")
    r = alert("NetOpsDeviceUnreachable", "resolved", device="leaf2")
    assert outcomes(ingest(inc, payload(a))) == ["new_firing"]
    assert outcomes(ingest(inc, payload(r))) == ["resolved"]
    assert outcomes(ingest(inc, payload(r, group="g2"))) == ["duplicate"]
    iid = inc.list_incidents()[0]["incident_id"]
    assert inc.member_alert_states(iid) == ["resolved"]


def test_resolved_before_firing_then_stale_firing(inc: IncidentStore) -> None:
    r = alert("NetOpsDeviceUnreachable", "resolved", device="leaf3")
    f = alert("NetOpsDeviceUnreachable", device="leaf3")
    assert outcomes(ingest(inc, payload(r))) == ["resolved_without_firing"]
    assert outcomes(ingest(inc, payload(f))) == ["stale_firing_after_resolved"]
    assert inc.list_incidents() == []  # nothing actionable was ever open


def test_stale_firing_after_resolved_episode(inc: IncidentStore) -> None:
    f = alert("NetOpsDeviceUnreachable", device="leaf3")
    r = alert("NetOpsDeviceUnreachable", "resolved", device="leaf3")
    ingest(inc, payload(f))
    ingest(inc, payload(r))
    late = dict(f, annotations={"summary": "late retry"})
    assert outcomes(ingest(inc, payload(late, group="g9"))) == ["duplicate"]
    # a firing for the same episode whose key was never seen cannot exist; an OLDER
    # episode arriving late is stale:
    old = alert("NetOpsDeviceUnreachable", starts="2026-11-29T11:00:00Z", device="leaf3")
    assert outcomes(ingest(inc, payload(old))) == ["stale_firing_older_episode"]


def test_new_episode_after_resolution_reopens_as_new_incident_after_close(
    inc: IncidentStore,
) -> None:
    jobs = inc.jobs
    f1 = alert("NetOpsDeviceUnreachable", device="leaf2")
    ingest(inc, payload(f1))
    ingest(inc, payload(alert("NetOpsDeviceUnreachable", "resolved", device="leaf2")))
    reconcile_all(jobs, inc)
    assert inc.list_incidents()[0]["state"] == "CLOSED"
    f2 = alert("NetOpsDeviceUnreachable", starts=T2, device="leaf2")
    assert outcomes(ingest(inc, payload(f2))) == ["new_firing"]
    states = sorted(i["state"] for i in inc.list_incidents())
    assert states == ["CLOSED", "OPEN"]


@pytest.mark.parametrize(
    ("order", "expected"),
    [
        (("F", "F"), ["new_firing", "duplicate"]),
        (("F", "R"), ["new_firing", "resolved"]),
        (("R", "F"), ["resolved_without_firing", "stale_firing_after_resolved"]),
        (("R", "R"), ["resolved_without_firing", "duplicate"]),
        (("F", "R", "F"), ["new_firing", "resolved", "duplicate"]),
        (("F", "R", "R"), ["new_firing", "resolved", "duplicate"]),
    ],
)
def test_out_of_order_matrix(
    inc: IncidentStore, order: tuple[str, ...], expected: list[str]
) -> None:
    got = []
    for n, step in enumerate(order):
        a = alert(
            "NetOpsSonicServiceDown",
            "firing" if step == "F" else "resolved",
            device="spine2",
            service="bgpd",
        )
        got += outcomes(ingest(inc, payload(a, group=f"g{n}")))
    assert got == expected


# ------------------------------------------------------------------ correlation


def test_link_alerts_from_both_ends_correlate_into_one_incident(inc: IncidentStore) -> None:
    res = ingest(inc, payload(*link_fault_alerts()))
    ids = {a.incident_id for a in res.alerts}
    assert len(ids) == 1
    full = inc.get(ids.pop() or "")
    assert full["correlation_key"] == "link:spine1-leaf1" and full["link"] == "spine1-leaf1"
    assert full["devices"] == ["leaf1", "spine1"]
    rules = [e["detail"]["rule"] for e in full["events"] if e["kind"] == "alert-attached"]
    assert rules == ["new-incident", "same-domain", "same-domain"]
    # a later config-drift alert on leaf1 joins the same incident
    drift = alert("NetOpsConfigDrift", starts=T2, device="leaf1", scope="config_db")
    r2 = ingest(inc, payload(drift))
    assert r2.alerts[0].incident_id == full["incident_id"]
    assert len(inc.list_incidents()) == 1


def test_separate_domains_stay_separate(inc: IncidentStore) -> None:
    ingest(inc, payload(*link_fault_alerts()))
    ingest(inc, payload(alert("NetOpsTelemetryStale", device="leaf3")))
    ingest(
        inc,
        payload(
            alert("NetOpsBgpNeighborDown", device="leaf2", peer="10.0.0.8", peer_device="spine2")
        ),
    )
    keys = sorted(i["correlation_key"] for i in inc.list_incidents())
    assert keys == ["link:spine1-leaf1", "link:spine2-leaf2", "telemetry:leaf3"]


def test_domain_mapping_rules() -> None:
    gen = full_gen()
    assert domain_for(gen, {"alertname": "NetOpsExporterDown"}).key == "telemetry:exporter"
    assert domain_for(gen, {"alertname": "NetOpsRecoveryRequired"}).key == "automation"
    d = domain_for(
        gen, {"alertname": "NetOpsBgpNeighborDown", "device": "spine1", "peer_device": "leaf1"}
    )
    assert (d.key, d.devices) == ("link:spine1-leaf1", ("leaf1", "spine1"))
    assert domain_for(gen, {"alertname": "NetOpsConfigDrift", "device": "leaf2"}).key == (
        "device:leaf2"
    )
    assert domain_for(gen, {"alertname": "Weird"}).kind == "unknown"


def test_link_alert_joins_open_device_incident(inc: IncidentStore) -> None:
    ingest(inc, payload(alert("NetOpsDeviceUnreachable", device="leaf1")))
    r = ingest(
        inc,
        payload(
            alert("NetOpsBgpNeighborDown", device="spine2", peer="10.0.0.7", peer_device="leaf1")
        ),
    )
    assert len(inc.list_incidents()) == 1
    ev = inc.get(r.alerts[0].incident_id or "")["events"][-1]
    assert ev["detail"]["rule"] == "link-joins-device-incident"


# ------------------------------------------------------------------ state machine


def test_every_incident_edge_allowed_or_forbidden() -> None:
    for src, dst in product(IncidentState, IncidentState):
        if dst in ALLOWED[src]:
            check_incident_transition(src, dst)
        else:
            with pytest.raises(IncidentTransitionError):
                check_incident_transition(src, dst)
    assert ALLOWED[IncidentState.CLOSED] == frozenset()


def test_history_is_append_only_and_closed_is_final(inc: IncidentStore) -> None:
    ingest(inc, payload(alert("NetOpsDeviceUnreachable", device="leaf2")))
    iid = inc.list_incidents()[0]["incident_id"]
    conn = sqlite3.connect(inc.jobs.path, isolation_level=None)
    for sql in (
        "UPDATE incident_transitions SET reason = 'x'",
        "DELETE FROM incident_transitions",
        "UPDATE incident_events SET kind = 'x'",
        "DELETE FROM alert_events",
        "UPDATE webhook_deliveries SET outcome = 'x'",
        "DELETE FROM incidents",
        "UPDATE alerts SET status = 'firing', labels_json = '{}'",
    ):
        with pytest.raises(sqlite3.DatabaseError):
            conn.execute(sql)
    inc.transition(iid, IncidentState.RESOLVED, "t", "test")
    inc.transition(iid, IncidentState.CLOSED, "t", "test")
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("UPDATE incidents SET state = 'OPEN'")
    with pytest.raises(IncidentTransitionError):
        inc.transition(iid, IncidentState.OPEN, "t", "reopen")


def test_one_open_incident_per_key(inc: IncidentStore) -> None:
    ingest(inc, payload(*link_fault_alerts()))
    conn = sqlite3.connect(inc.jobs.path, isolation_level=None)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO incidents (incident_id, environment, correlation_key, domain_kind, "
            "title, state, devices_json, created_at, updated_at) VALUES "
            "('x','full','link:spine1-leaf1','link','t','OPEN','[]','a','a')"
        )


def test_restart_durability(tmp_path: Path) -> None:
    db = tmp_path / "db.sqlite"
    inc1 = IncidentStore(JobStore(db, clock=FakeClock()).init())
    ingest(inc1, payload(*link_fault_alerts()))
    iid = inc1.list_incidents()[0]["incident_id"]
    inc1.claim_diagnosis(iid, "w", 60)
    before = inc1.get(iid)
    del inc1  # "API restart": a fresh process opens the same file
    inc2 = IncidentStore(JobStore(db, clock=FakeClock()).init())
    after = inc2.get(iid)
    assert after == before and after["state"] == "DIAGNOSING"
    assert outcomes(ingest(inc2, payload(*link_fault_alerts(), group="g2"))) == ["duplicate"] * 3


# ------------------------------------------------------------------ reconcile


def test_all_alerts_resolved_without_remediation_resolves_then_closes(inc: IncidentStore) -> None:
    ingest(inc, payload(*link_fault_alerts()))
    iid = inc.list_incidents()[0]["incident_id"]
    ingest(inc, payload(*link_fault_alerts("resolved")[:2]))
    assert reconcile_all(inc.jobs, inc) == []  # one alert still firing
    ingest(inc, payload(link_fault_alerts("resolved")[2]))
    changes = reconcile_all(inc.jobs, inc)
    assert changes == [(iid, "OPEN", "RESOLVED"), (iid, "RESOLVED", "CLOSED")]
    t = inc.get(iid)["timings"]
    assert "incident_to_closed_s" in t and "alert_firing_to_incident_s" in t


def test_diagnosis_lease_blocks_concurrent_diagnosis(inc: IncidentStore) -> None:
    from netops360.incidents.store import IncidentConflictError

    ingest(inc, payload(alert("NetOpsDeviceUnreachable", device="leaf2")))
    iid = inc.list_incidents()[0]["incident_id"]
    inc.claim_diagnosis(iid, "worker", 60)
    with pytest.raises(IncidentConflictError):
        inc.claim_diagnosis(iid, "api", 60)
    inc.release_diagnosis(iid)
    inc.claim_diagnosis(iid, "api", 60)  # released: re-claim allowed


# ------------------------------------------------------------------ rate limit


def test_token_bucket_per_source() -> None:
    t = [0.0]
    b = TokenBucket(rate=1.0, burst=3, clock=lambda: t[0])
    assert [b.allow("a") for _ in range(4)] == [True, True, True, False]
    assert b.allow("b")  # independent source
    t[0] += 1.0
    assert b.allow("a") and not b.allow("a")
