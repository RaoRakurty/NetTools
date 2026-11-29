"""Slice F gate runner: Capabilities, discovered path, STREAM, initial sync, real
update, reconnect -- each recorded in an evidence bundle and marked VERIFIED
only when observed.

The real update (port admin shutdown/startup) and the reconnect (restart of the
gNMI server process) change device state, so they run only with
``allow_disruptive`` and only through an injected transport.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from netops360.evidence.bundle import EvidenceRecorder
from netops360.telemetry.gnmi import (
    FAILED,
    VERIFIED,
    GnmiClient,
    GnmiEndpoint,
    GnmiError,
    GnmiStream,
    Notification,
    Subscription,
    candidate_paths,
)
from netops360.telemetry.gnmi_device import (
    discover_service,
    restart_gnmi_process,
    set_port_admin,
)
from netops360.transports.base import Transport

StreamFactory = Callable[[GnmiEndpoint, Subscription], GnmiStream]


@dataclass(frozen=True)
class ProbeConfig:
    device: str
    endpoint: GnmiEndpoint
    port_name: str = "Ethernet0"
    sample_interval_s: int = 2
    allow_disruptive: bool = False
    check_plaintext: bool = True
    sync_timeout_s: float = 30.0
    update_timeout_s: float = 30.0
    reconnect_timeout_s: float = 90.0


GATE = ("capabilities", "discovered-path", "stream", "initial-sync", "real-update", "reconnect")


def _field_is(n: Notification, port: str, name: str, value: str) -> bool:
    return any(isinstance(v, dict) and v.get(name) == value for v in n.values_for(port))


def run_probe(
    cfg: ProbeConfig,
    recorder: EvidenceRecorder,
    client: GnmiClient,
    *,
    transport: Transport | None = None,
    stream_factory: StreamFactory | None = None,
    plaintext_client: GnmiClient | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, str]:
    """Run the gate; returns {capability: VERIFIED|FAILED|NOT_RUN}."""
    status: dict[str, str] = dict.fromkeys(GATE, "NOT_RUN")
    caps_status: dict[str, str] = {}
    start_stream: StreamFactory = stream_factory or GnmiStream.start
    port = cfg.port_name

    # 1-2. service exists, endpoint/TLS/auth (device side, read-only)
    if transport is not None:
        svc = discover_service(transport, cfg.endpoint.port)
        recorder.snapshot("discovery", cfg.device, "gnmi-service.json", svc.to_json())
        proc = svc.process or {}
        recorder.result(
            "gnmi-service-running",
            svc.container_running and bool(svc.listeners),
            cfg.device,
            listeners=svc.listeners,
            tls=proc.get("tls"),
            client_auth=proc.get("client_auth"),
            allow_no_client_auth=proc.get("allow_no_client_auth"),
        )

    # plaintext must be refused once TLS is configured (security check)
    if cfg.check_plaintext and plaintext_client is not None:
        try:
            plaintext_client.capabilities()
            refused = False
            detail = "plaintext Capabilities SUCCEEDED (server accepts unencrypted gNMI)"
        except GnmiError as exc:
            refused = True
            detail = str(exc)
        recorder.result("plaintext-refused", refused, cfg.device, detail=detail)
        caps_status["gnmi.plaintext_refused"] = VERIFIED if refused else FAILED

    # 3-4. Capabilities
    try:
        caps = client.capabilities()
    except GnmiError as exc:
        recorder.result("capabilities", False, cfg.device, error=str(exc))
        status["capabilities"] = FAILED
        recorder.set("capabilities", {**caps_status, **{f"gate.{k}": v for k, v in status.items()}})
        return status
    recorder.snapshot("discovery", cfg.device, "capabilities.json", caps.to_json())
    status["capabilities"] = VERIFIED
    recorder.result(
        "capabilities",
        True,
        cfg.device,
        gnmi_version=caps.gnmi_version,
        encodings=list(caps.encodings),
        models=len(caps.models),
    )
    for enc in caps.encodings:
        caps_status[f"gnmi.encoding.{enc}"] = "ADVERTISED"

    # 5. probe candidate paths derived from advertised models
    probes = client.probe(candidate_paths(caps, port))
    recorder.snapshot(
        "discovery",
        cfg.device,
        "path-probe.json",
        [
            {
                "name": r.candidate.name,
                "target": r.candidate.target,
                "path": r.candidate.path,
                "reason": r.candidate.reason,
                "status": r.status,
                "detail": r.detail,
                "sample": r.sample,
            }
            for r in probes
        ],
    )
    verified = {r.candidate.name: r.candidate for r in probes if r.status == VERIFIED}
    for r in probes:
        caps_status[f"gnmi.get.{r.candidate.name}"] = r.status
    status["discovered-path"] = VERIFIED if verified else FAILED
    recorder.result("discovered-path", bool(verified), cfg.device, verified=sorted(verified))
    if "appl-port" not in verified:
        recorder.limitation("APPL_DB PORT_TABLE path not verified; streaming checks skipped")
        recorder.set("capabilities", {**caps_status, **{f"gate.{k}": v for k, v in status.items()}})
        return status

    # 6-7. STREAM subscriptions + initial sync
    subs = [Subscription("appl-port-on-change", "APPL_DB", (f"PORT_TABLE/{port}",), "on-change")]
    if "state-port" in verified:
        subs.append(
            Subscription("state-port-on-change", "STATE_DB", (f"PORT_TABLE/{port}",), "on-change")
        )
    if "counters-port" in verified:
        subs.append(
            Subscription(
                "counters-port-sample",
                "COUNTERS_DB",
                (f"COUNTERS/{port}",),
                "sample",
                cfg.sample_interval_s,
            )
        )
    streams: dict[str, GnmiStream] = {}
    try:
        t_sub = clock()
        for sub in subs:
            streams[sub.name] = start_stream(cfg.endpoint, sub)
        synced: dict[str, float] = {}
        for name, st in streams.items():
            note = st.wait_sync(cfg.sync_timeout_s)
            if note is not None:
                synced[name] = round(note.received_mono - t_sub, 3)
        appl = streams["appl-port-on-change"]
        got_data = any(not n.sync for n in appl.notifications)
        status["stream"] = VERIFIED if got_data else FAILED
        status["initial-sync"] = VERIFIED if "appl-port-on-change" in synced else FAILED
        recorder.result("stream", got_data, cfg.device, subscriptions=[s.name for s in subs])
        recorder.result("initial-sync", "appl-port-on-change" in synced, cfg.device, **synced)
        for name in synced:
            caps_status[f"gnmi.sync.{name}"] = VERIFIED

        if "counters-port-sample" in streams:
            st = streams["counters-port-sample"]
            sync = st.wait_sync(1)
            after = sync.received_mono if sync else 0.0
            first = st.wait_for(lambda n: not n.sync, cfg.sample_interval_s * 3 + 5, after=after)
            second = (
                st.wait_for(
                    lambda n: not n.sync,
                    cfg.sample_interval_s * 3 + 5,
                    after=first.received_mono + 0.01,
                )
                if first
                else None
            )
            ok = first is not None and second is not None
            gap = round(second.received_mono - first.received_mono, 3) if first and second else None
            recorder.result("sample-stream", ok, cfg.device, interval_observed_s=gap)
            caps_status["gnmi.sample.COUNTERS_DB"] = VERIFIED if ok else FAILED

        if not cfg.allow_disruptive or transport is None:
            recorder.limitation("real update and reconnect not run (needs --allow-disruptive)")
        else:
            _real_update(
                cfg,
                recorder,
                transport=transport,
                streams=streams,
                status=status,
                caps_status=caps_status,
                clock=clock,
            )
            _reconnect(
                cfg,
                recorder,
                transport=transport,
                streams=streams,
                status=status,
                caps_status=caps_status,
                clock=clock,
            )
    finally:
        for name, st in streams.items():
            st.stop()
            recorder.snapshot("stream", cfg.device, f"{name}.json", st.transcript())
    recorder.set("capabilities", {**caps_status, **{f"gate.{k}": v for k, v in status.items()}})
    return status


def _flap(
    cfg: ProbeConfig,
    transport: Transport,
    streams: dict[str, GnmiStream],
    clock: Callable[[], float],
) -> dict[str, Any]:
    """Shut and restore the probe port; time the ON_CHANGE notifications."""
    port = cfg.port_name
    appl = streams["appl-port-on-change"]
    out: dict[str, Any] = {}
    t_down = clock()
    set_port_admin(transport, port, up=False)
    down = appl.wait_for(
        lambda n: not n.sync and _field_is(n, port, "admin_status", "down"),
        cfg.update_timeout_s,
        after=t_down,
    )
    out["appl_admin_down_s"] = round(down.received_mono - t_down, 3) if down else None
    oper_down = appl.wait_for(
        lambda n: not n.sync and _field_is(n, port, "oper_status", "down"), 5, after=t_down
    )
    out["appl_oper_down_s"] = round(oper_down.received_mono - t_down, 3) if oper_down else None
    state = streams.get("state-port-on-change")
    if state is not None:
        st_note = state.wait_for(
            lambda n: not n.sync and _field_is(n, port, "admin_status", "down"), 5, after=t_down
        )
        out["state_db_update_s"] = round(st_note.received_mono - t_down, 3) if st_note else None
    t_up = clock()
    set_port_admin(transport, port, up=True)
    up = appl.wait_for(
        lambda n: not n.sync and _field_is(n, port, "admin_status", "up"),
        cfg.update_timeout_s,
        after=t_up,
    )
    out["appl_admin_up_s"] = round(up.received_mono - t_up, 3) if up else None
    return out


def _real_update(
    cfg: ProbeConfig,
    recorder: EvidenceRecorder,
    *,
    transport: Transport,
    streams: dict[str, GnmiStream],
    status: dict[str, str],
    caps_status: dict[str, str],
    clock: Callable[[], float],
) -> None:
    timing = _flap(cfg, transport, streams, clock)
    ok = timing["appl_admin_down_s"] is not None and timing["appl_admin_up_s"] is not None
    status["real-update"] = VERIFIED if ok else FAILED
    recorder.result("real-update", ok, cfg.device, port=cfg.port_name, **timing)
    caps_status["gnmi.on_change.APPL_DB.PORT_TABLE"] = VERIFIED if ok else FAILED
    if "state_db_update_s" in timing:
        caps_status["gnmi.on_change.STATE_DB.PORT_TABLE"] = (
            VERIFIED if timing["state_db_update_s"] is not None else "NOT_OBSERVED"
        )


def _reconnect(
    cfg: ProbeConfig,
    recorder: EvidenceRecorder,
    *,
    transport: Transport,
    streams: dict[str, GnmiStream],
    status: dict[str, str],
    caps_status: dict[str, str],
    clock: Callable[[], float],
) -> None:
    appl = streams["appl-port-on-change"]
    syncs_before = len(appl.syncs())
    t_kill = clock()
    restart_gnmi_process(transport)
    resync = appl.wait_for(lambda n: n.sync, cfg.reconnect_timeout_s, after=t_kill)
    detail: dict[str, Any] = {
        "syncs_before": syncs_before,
        "resync_s": round(resync.received_mono - t_kill, 3) if resync else None,
        "gnmic_process_alive": appl.proc is not None and appl.proc.poll() is None,
    }
    sample = streams.get("counters-port-sample")
    if sample is not None and resync is not None:
        # The re-sent initial dump arrives before the stream's own new sync marker;
        # a periodic sample is the first update AFTER that marker.
        sample_sync = sample.wait_for(lambda n: n.sync, cfg.reconnect_timeout_s, after=t_kill)
        resumed = (
            sample.wait_for(
                lambda n: not n.sync,
                cfg.sample_interval_s * 3 + 5,
                after=sample_sync.received_mono + 0.001,
            )
            if sample_sync is not None
            else None
        )
        detail["sample_resynced_s"] = (
            round(sample_sync.received_mono - t_kill, 3) if sample_sync else None
        )
        detail["sample_periodic_resumed_s"] = (
            round(resumed.received_mono - t_kill, 3) if resumed else None
        )
        caps_status["gnmi.reconnect.sample_resumed"] = VERIFIED if resumed else FAILED
    # ON_CHANGE after reconnect: a second flap must again produce updates.
    after = _flap(cfg, transport, streams, clock) if resync is not None else {}
    detail["post_reconnect_update"] = after
    ok = (
        resync is not None
        and after.get("appl_admin_down_s") is not None
        and after.get("appl_admin_up_s") is not None
    )
    status["reconnect"] = VERIFIED if ok else FAILED
    recorder.result("reconnect", ok, cfg.device, **detail)
    caps_status["gnmi.reconnect.resubscribe"] = VERIFIED if ok else FAILED
