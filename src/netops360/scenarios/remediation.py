"""Slice G hand-off scenarios: inject an out-of-band drift, then let the incident /
remediation pipeline repair it; the scenario only observes.

Lifecycle (same framework as Slice C)::

    prechecks -> action: inject drift, then poll (unrecorded observer reads) until the
                 pipeline has restored intent, its remediation job is terminal and the
                 incident is RESOLVED/CLOSED (bounded by limits.handoff_timeout_s)
    finally restore: if intent is still not restored (timeout / abort / Ctrl-C) the
                 scenario force-restores, records why, and the run FAILS
    postconditions: ports/sessions/routes/pings and running == intended == saved

The timeline (fault -> alert startsAt -> incident -> plan -> approval -> job ->
RESOLVED -> CLOSED) is read from the shared SQLite store and recorded as measurements.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from netops360.clock import iso, parse_iso
from netops360.config import load_settings
from netops360.errors import NetOps360Error, RecoveryRequiredError
from netops360.incidents.store import IncidentStore
from netops360.jobs.store import JobStore
from netops360.scenarios.fabric import (
    _port_admin,
    check_fabric_healthy,
    check_ports_admin_up,
    check_two_uplinks,
    common_postconditions,
)
from netops360.scenarios.framework import ScenarioAbort, ScenarioImpl, ScenarioRun
from netops360.scenarios.topology import link
from netops360.sonic.client import SonicClient
from netops360.sonic.frr_config import compute_delta, parse_frr_config
from netops360.validation.live import CheckResult, bgp_established, wait_for

StoreFactory = Callable[[], JobStore]
FRR_DRIFT_RM = ("route-map FABRIC-EXPORT permit 50", "match ip address prefix-list HOST_SUBNETS")


def default_store() -> JobStore:
    return JobStore(load_settings(Path.cwd(), os.environ.get("NETOPS360_PROFILE")).db).init()


def _ts(text: str | None) -> float | None:
    if not text:
        return None
    try:
        return parse_iso(text).timestamp()
    except ValueError:
        return None


@dataclass
class HandoffScenario:
    """Base: subclasses define inject / restored / force_restore / the target device."""

    store_factory: StoreFactory = default_store
    precheck_ids: frozenset[str] = frozenset()
    target_device: str | None = None  # set from params at action time

    # ---------------------------------------------------------------- subclass API
    def target(self, run: ScenarioRun) -> str:
        raise NotImplementedError

    def inject(self, run: ScenarioRun) -> None:
        raise NotImplementedError

    def restored(self, run: ScenarioRun, c: SonicClient) -> bool:
        raise NotImplementedError

    def force_restore(self, run: ScenarioRun) -> None:
        raise NotImplementedError

    def extra_prechecks(self, run: ScenarioRun) -> list[CheckResult]:
        return []

    # ---------------------------------------------------------------- framework
    def prechecks(self, run: ScenarioRun) -> list[CheckResult]:
        out = [*check_fabric_healthy(run), *self.extra_prechecks(run)]
        dev = self.target(run)
        busy = [
            i["incident_id"]
            for i in IncidentStore(self.store_factory()).list_incidents("active", 200)
            if dev in i["devices"]
        ]
        out.append(
            CheckResult("pre:no-open-incident-on-leaf", dev, not busy, {"open_incidents": busy})
        )
        return out

    def start(self, run: ScenarioRun) -> None:
        return None

    def action(self, run: ScenarioRun) -> None:
        lim = run.spec.limits
        t0 = run.clock()
        run.state["t0"] = t0
        run.state["fault_utc"] = iso(datetime.now(UTC))
        self.target_device = self.target(run)
        run.measurements["fault_injected_utc"] = run.state["fault_utc"]
        self.inject(run)
        run.note(f"fault injected at {run.state['fault_utc']}; handing off to remediation")
        obs = run.observer.switches[self.target(run)]
        deadline = t0 + lim.handoff_timeout_s
        store = self.store_factory()
        inc = IncidentStore(store)
        restored_s: float | None = None
        last: dict[str, Any] = {}
        while run.clock() < deadline:
            try:
                if restored_s is None and self.restored(run, obs):
                    restored_s = round(run.clock() - t0, 3)
                    run.measurements["intent_restored_after_s"] = restored_s
                    run.note(f"intent restored after {restored_s}s (by whom: see timeline)")
            except NetOps360Error as exc:
                run.note(f"observer read failed: {exc}")
            last = self.pipeline_view(inc, store, run.state["fault_utc"])
            if last.get("incident_id") and last.get("state") != run.state.get("last_state"):
                run.state["last_state"] = last.get("state")
                run.note(f"incident {str(last['incident_id'])[:8]} -> {last.get('state')}")
            if restored_s is not None and last.get("state") in ("RESOLVED", "CLOSED"):
                job_done = last.get("job_state") in ("SUCCEEDED",)
                if last.get("state") == "CLOSED" or (
                    job_done and run.clock() - t0 > restored_s + lim.recovery_timeout_s
                ):
                    break
            run.sleep(lim.handoff_poll_s)
        run.measurements["pipeline"] = last
        run.measurements["timeline"] = self.timeline(run.state["fault_utc"], last)
        if restored_s is None:
            raise ScenarioAbort(
                f"remediation pipeline did not restore intent within {lim.handoff_timeout_s}s "
                f"(incident state {last.get('state')}, job {last.get('job_state')})"
            )

    def pipeline_view(self, inc: IncidentStore, store: JobStore, since: str) -> dict[str, Any]:
        target = self.target_device
        cands = sorted(
            (
                i
                for i in inc.list_incidents(None, 50)
                if i["created_at"] >= since and (target is None or target in i["devices"])
            ),
            key=lambda x: x["created_at"],
        )
        if not cands:
            return {}
        dev = cands[0]
        full = inc.get(dev["incident_id"])
        out: dict[str, Any] = {
            "incident_id": full["incident_id"],
            "state": full["state"],
            "cause": full["cause"],
            "action": full["remediation_action"],
            "correlation_key": full["correlation_key"],
            "created_at": full["created_at"],
            "first_alert_starts_at": full["first_alert_starts_at"],
            "resolved_at": full["resolved_at"],
            "closed_at": full["closed_at"],
            "plan_id": full["plan_id"],
            "alerts": [(a["alertname"], a["status"]) for a in full["alerts"]],
            "transitions": [(t["to_state"], t["at"]) for t in full["transitions"]],
        }
        if full["job_id"]:
            job = store.get_job(full["job_id"])
            out.update(
                job_id=job.job_id,
                job_state=str(job.state),
                job_evidence=job.evidence_path,
                execute_requested_at=job.execute_requested_at,
                approval_id=job.approval_id,
                job_transitions=[(t["to_state"], t["at"]) for t in store.transitions(job.job_id)],
            )
            if job.approval_id:
                out["approved_at"] = store.get_approval(job.approval_id).approved_at
        return out

    @staticmethod
    def timeline(fault_utc: str, v: dict[str, Any]) -> dict[str, Any]:
        t0 = _ts(fault_utc)
        if t0 is None or not v:
            return {}

        def rel(text: str | None) -> float | None:
            t = _ts(text)
            return None if t is None else round(t - t0, 3)

        jt = dict(v.get("job_transitions", []))
        it: dict[str, str] = {}
        for state, at in v.get("transitions", []):
            it.setdefault(state, at)
        return {
            "alert_firing_s": rel(v.get("first_alert_starts_at")),
            "incident_created_s": rel(v.get("created_at")),
            "plan_proposed_s": rel(it.get("AWAITING_APPROVAL")),
            "approved_s": rel(v.get("approved_at")),
            "execute_requested_s": rel(v.get("execute_requested_at")),
            "job_running_s": rel(jt.get("RUNNING")),
            "job_succeeded_s": rel(jt.get("SUCCEEDED")),
            "incident_resolved_s": rel(v.get("resolved_at")),
            "incident_closed_s": rel(v.get("closed_at")),
        }

    def restore(self, run: ScenarioRun) -> None:
        c = run.ctx.switches[self.target(run)]
        if "t0" not in run.state:
            return  # nothing was injected
        if self.restored(run, c):
            run.note("restore: intent already restored by the remediation pipeline (no-op)")
            run.measurements["forced_restore"] = False
            return
        run.measurements["forced_restore"] = True
        if run.recorder is not None:
            run.recorder.limitation(
                "remediation pipeline did not restore intent in time; the scenario "
                "force-restored it (see pipeline/timeline measurements)"
            )
        self.force_restore(run)
        if not self.restored(run, c):
            raise RecoveryRequiredError("force-restore did not bring the device back to intent")

    def postconditions(self, run: ScenarioRun) -> list[CheckResult]:
        return common_postconditions(run, self.target(run))

    def stop(self, run: ScenarioRun) -> None:
        return None

    def evaluate(self, run: ScenarioRun) -> list[CheckResult]:
        m = run.measurements
        p = m.get("pipeline", {})
        dev = self.target(run)
        return [
            CheckResult(
                "expect:restored-by-remediation",
                dev,
                m.get("forced_restore") is False
                and p.get("job_state") == "SUCCEEDED"
                and m.get("intent_restored_after_s") is not None,
                {
                    "forced_restore": m.get("forced_restore"),
                    "job_id": p.get("job_id"),
                    "job_state": p.get("job_state"),
                    "action": p.get("action"),
                    "intent_restored_after_s": m.get("intent_restored_after_s"),
                },
            ),
            CheckResult(
                "expect:incident-resolved-with-evidence",
                dev,
                p.get("state") in ("RESOLVED", "CLOSED") and bool(p.get("job_evidence")),
                {
                    "incident_id": p.get("incident_id"),
                    "state": p.get("state"),
                    "cause": p.get("cause"),
                    "timeline_s": m.get("timeline"),
                },
            ),
        ]


@dataclass
class ConfigDriftPort(HandoffScenario):
    precheck_ids: frozenset[str] = field(
        default=frozenset(
            {
                "fabric-healthy",
                "leaf-two-uplinks-established",
                "target-ports-admin-up",
                "no-open-incident-on-leaf",
            }
        )
    )

    def target(self, run: ScenarioRun) -> str:
        return run.params["leaf"]

    def _port(self, run: ScenarioRun) -> str:
        return link(run.ctx.gen, run.params["leaf"], run.params["spine"]).leaf_port

    def extra_prechecks(self, run: ScenarioRun) -> list[CheckResult]:
        leaf = self.target(run)
        return [check_two_uplinks(run, leaf), check_ports_admin_up(run, leaf, [self._port(run)])]

    def inject(self, run: ScenarioRun) -> None:
        leaf, port = self.target(run), self._port(run)
        c = run.ctx.switches[leaf]
        run.state.setdefault("shut", []).append((leaf, port))  # before the command
        res = c.transport.run(["config", "interface", "shutdown", port], timeout=120)
        if not res.ok:
            raise ScenarioAbort(f"shutdown {leaf} {port} failed rc={res.returncode}")
        if _port_admin(c, port) != "down":
            raise ScenarioAbort(f"{leaf} {port} not admin down after shutdown")
        run.note(f"{leaf}: config interface shutdown {port} (out of band, not restored by us)")

    def restored(self, run: ScenarioRun, c: SonicClient) -> bool:
        return _port_admin(c, self._port(run)) == "up"

    def force_restore(self, run: ScenarioRun) -> None:
        leaf, port = self.target(run), self._port(run)
        c = run.ctx.switches[leaf]
        res = c.transport.run(["config", "interface", "startup", port], timeout=120)
        run.note(f"FORCED restore: config interface startup {port} rc={res.returncode}")
        exp = run.ctx.gen.expectations["bgp"]["devices"][leaf]
        wait_for(run.ctx, lambda: bgp_established(c, exp), run.spec.limits.recovery_timeout_s)


@dataclass
class FrrDrift(HandoffScenario):
    precheck_ids: frozenset[str] = field(
        default=frozenset({"fabric-healthy", "frr-owned-at-intent", "no-open-incident-on-leaf"})
    )

    def target(self, run: ScenarioRun) -> str:
        return run.params["leaf"]

    def _delta(self, run: ScenarioRun, c: SonicClient) -> list[str]:
        return compute_delta(
            parse_frr_config(c.frr_running_config()),
            parse_frr_config(run.ctx.gen.candidate_frr(c.device)),
        )

    def extra_prechecks(self, run: ScenarioRun) -> list[CheckResult]:
        c = run.ctx.switches[self.target(run)]
        delta = self._delta(run, c)
        return [CheckResult("pre:frr-owned-at-intent", c.device, not delta, {"delta": delta})]

    def _vtysh(self, run: ScenarioRun, last: str) -> int:
        c = run.ctx.switches[self.target(run)]
        argv = ["vtysh", "-c", "configure terminal", "-c", FRR_DRIFT_RM[0], "-c", last]
        return c.transport.run(argv, timeout=60).returncode

    def inject(self, run: ScenarioRun) -> None:
        run.state["frr_drift"] = True
        rc = self._vtysh(run, f"no {FRR_DRIFT_RM[1]}")
        c = run.ctx.switches[self.target(run)]
        if rc != 0 or not self._delta(run, c):
            raise ScenarioAbort(f"FRR drift not visible after vtysh (rc={rc})")
        run.note(f"{c.device}: removed '{FRR_DRIFT_RM[1]}' from {FRR_DRIFT_RM[0]} (out of band)")

    def restored(self, run: ScenarioRun, c: SonicClient) -> bool:
        return not self._delta(run, c)

    def force_restore(self, run: ScenarioRun) -> None:
        rc = self._vtysh(run, FRR_DRIFT_RM[1])
        run.note(f"FORCED restore: re-added '{FRR_DRIFT_RM[1]}' rc={rc}")


@dataclass
class LinkCarrierLoss(HandoffScenario):
    """Carrier loss with admin up on both ends (the leaf's container-side veth of the
    link is set down inside the lab node's own network namespace; CONFIG_DB is not
    touched). The pipeline must classify LINK_FAILURE and ESCALATE without a plan; the
    scenario then restores the carrier itself (automation must never fix it)."""

    precheck_ids: frozenset[str] = field(
        default=frozenset(
            {
                "fabric-healthy",
                "leaf-two-uplinks-established",
                "target-ports-admin-up",
                "no-open-incident-on-leaf",
            }
        )
    )

    def target(self, run: ScenarioRun) -> str:
        return run.params["leaf"]

    def _iface(self, run: ScenarioRun) -> tuple[str, str]:
        lk = link(run.ctx.gen, run.params["leaf"], run.params["spine"])
        dev = run.ctx.gen.devices[lk.leaf]
        clab = next(i.clab_iface for i in dev.interfaces if i.port == lk.leaf_port)
        return lk.leaf_port, clab

    def extra_prechecks(self, run: ScenarioRun) -> list[CheckResult]:
        leaf = self.target(run)
        port, _ = self._iface(run)
        return [check_two_uplinks(run, leaf), check_ports_admin_up(run, leaf, [port])]

    def inject(self, run: ScenarioRun) -> None:
        port, clab = self._iface(run)
        c = run.ctx.switches[self.target(run)]
        run.state["carrier_down"] = clab  # before the command: restore covers it
        res = c.transport.run(["ip", "link", "set", clab, "down"], timeout=30)
        if not res.ok:
            raise ScenarioAbort(f"ip link set {clab} down failed rc={res.returncode}")
        for _ in range(30):
            if c.port_oper_status(port).get("oper_status") == "down":
                break
            run.sleep(1)
        else:
            raise ScenarioAbort(f"{port} oper status did not follow carrier loss on {clab}")
        if _port_admin(c, port) != "up":
            raise ScenarioAbort(f"{port} admin status changed unexpectedly")
        run.note(f"{c.device}: carrier down on {clab} ({port}); CONFIG_DB admin still up")

    def restored(self, run: ScenarioRun, c: SonicClient) -> bool:
        port, _ = self._iface(run)
        return c.port_oper_status(port).get("oper_status") == "up"

    def action(self, run: ScenarioRun) -> None:
        lim = run.spec.limits
        t0 = run.clock()
        run.state["t0"] = t0
        run.state["fault_utc"] = iso(datetime.now(UTC))
        self.target_device = self.target(run)
        run.measurements["fault_injected_utc"] = run.state["fault_utc"]
        self.inject(run)
        store = self.store_factory()
        inc = IncidentStore(store)
        last: dict[str, Any] = {}
        while run.clock() < t0 + lim.handoff_timeout_s:
            last = self.pipeline_view(inc, store, run.state["fault_utc"])
            if last.get("state") != run.state.get("last_state") and last:
                run.state["last_state"] = last.get("state")
                run.note(f"incident {str(last['incident_id'])[:8]} -> {last.get('state')}")
            if last.get("state") == "ESCALATED" or last.get("plan_id"):
                break
            run.sleep(lim.handoff_poll_s)
        run.measurements["pipeline_at_escalation"] = last
        run.measurements["timeline"] = self.timeline(run.state["fault_utc"], last)
        esc = next((at for st, at in last.get("transitions", []) if st == "ESCALATED"), None)
        run.measurements["escalated_after_s"] = (
            None
            if esc is None or _ts(esc) is None
            else round(_ts(esc) - _ts(run.state["fault_utc"]), 3)  # type: ignore[operator]
        )
        if last.get("state") != "ESCALATED":
            raise ScenarioAbort(f"incident not ESCALATED within {lim.handoff_timeout_s}s: {last}")

    def force_restore(self, run: ScenarioRun) -> None:
        _, clab = self._iface(run)
        c = run.ctx.switches[self.target(run)]
        res = c.transport.run(["ip", "link", "set", clab, "up"], timeout=30)
        run.note(f"restore: ip link set {clab} up rc={res.returncode}")
        exp = run.ctx.gen.expectations["bgp"]["devices"][c.device]
        wait_for(run.ctx, lambda: bgp_established(c, exp), run.spec.limits.recovery_timeout_s)

    def restore(self, run: ScenarioRun) -> None:
        if "carrier_down" not in run.state:
            return
        self.force_restore(run)  # always: automation must not fix a link failure
        c = run.ctx.switches[self.target(run)]
        for _ in range(30):
            if self.restored(run, c):
                return
            run.sleep(1)
        raise RecoveryRequiredError("carrier not back up after restore")

    def evaluate(self, run: ScenarioRun) -> list[CheckResult]:
        p = run.measurements.get("pipeline_at_escalation", {})
        return [
            CheckResult(
                "expect:link-failure-escalated-without-remediation",
                self.target(run),
                p.get("state") == "ESCALATED"
                and p.get("cause") == "LINK_FAILURE"
                and not p.get("plan_id")
                and not p.get("job_id"),
                {
                    "incident_id": p.get("incident_id"),
                    "state": p.get("state"),
                    "cause": p.get("cause"),
                    "plan_id": p.get("plan_id"),
                    "escalated_after_s": run.measurements.get("escalated_after_s"),
                    "timeline_s": run.measurements.get("timeline"),
                },
            )
        ]


HANDOFF_IMPLEMENTATIONS: dict[str, Callable[[], ScenarioImpl]] = {
    "config-drift-port": ConfigDriftPort,
    "frr-drift": FrrDrift,
    "link-carrier-loss": LinkCarrierLoss,
}
