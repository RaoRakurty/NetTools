"""Offline fixtures for Slice G (unit-test fixtures only): Alertmanager v4 payloads."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from netops360.incidents.correlate import domain_for
from netops360.incidents.models import AmWebhook
from netops360.incidents.store import IncidentStore, IngestResult

from sim_fabric import full_gen

T1 = "2026-11-29T12:00:15.123456789Z"
T2 = "2026-11-29T12:05:30.5Z"
ZERO = "0001-01-01T00:00:00Z"


def fp(labels: dict[str, str]) -> str:
    return hashlib.sha256(json.dumps(labels, sort_keys=True).encode()).hexdigest()[:16]


def alert(
    name: str,
    status: str = "firing",
    starts: str = T1,
    ends: str | None = None,
    **labels: str,
) -> dict[str, Any]:
    lbl = {"alertname": name, "severity": "critical", "lab": "netops360", **labels}
    return {
        "status": status,
        "labels": lbl,
        "annotations": {"summary": f"{name} test"},
        "startsAt": starts,
        "endsAt": ends or (ZERO if status == "firing" else "2026-11-29T12:09:00Z"),
        "generatorURL": "http://prometheus:9090/graph",
        "fingerprint": fp(lbl),
    }


def payload(*alerts: dict[str, Any], group: str = '{}:{alertname="x"}') -> dict[str, Any]:
    status = "firing" if any(a["status"] == "firing" for a in alerts) else "resolved"
    return {
        "version": "4",
        "groupKey": group,
        "truncatedAlerts": 0,
        "status": status,
        "receiver": "netops360-api",
        "groupLabels": {},
        "commonLabels": {},
        "commonAnnotations": {},
        "externalURL": "http://alertmanager:9093",
        "alerts": list(alerts),
    }


def ingest(inc: IncidentStore, body: dict[str, Any], env: str = "full") -> IngestResult:
    raw = json.dumps(body, sort_keys=True)
    gen = full_gen()
    return inc.ingest(
        AmWebhook.model_validate(body),
        body_sha256=hashlib.sha256(raw.encode()).hexdigest(),
        principal="alertmanager",
        source="test",
        raw_body=raw,
        domain_fn=lambda labels: domain_for(gen, labels),
        environment=env,
    )


def link_fault_alerts(status: str = "firing", starts: str = T1) -> list[dict[str, Any]]:
    """leaf1 Ethernet0 (to spine1) admin down: port down on leaf1 + BGP down both ends."""
    return [
        alert(
            "NetOpsInterfaceDownUnexpected",
            status,
            starts,
            device="leaf1",
            interface="Ethernet0",
            link_kind="fabric",
            peer_device="spine1",
        ),
        alert(
            "NetOpsBgpNeighborDown",
            status,
            starts,
            device="leaf1",
            peer="10.0.0.0",
            peer_device="spine1",
        ),
        alert(
            "NetOpsBgpNeighborDown",
            status,
            starts,
            device="spine1",
            peer="10.0.0.1",
            peer_device="leaf1",
        ),
    ]
