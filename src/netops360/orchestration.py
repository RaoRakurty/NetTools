"""Per-host operations for controller-side orchestrators (Ansible module, ADR-0005).

Ansible only sequences hosts (serial/canary/stop gates); every safety invariant
lives here and in the job system: plans are immutable and approved outside
Ansible (``netops approve``), only the worker writes to devices, and the
deploy action merely queues an approved per-host plan and waits for its job.
An unchanged host yields ``changed=False`` without touching the job system.

Every function returns a plain dict for ``module.exit_json``: ``changed``,
``failed``, ``msg`` and data. Nothing here prints secrets.
"""

from __future__ import annotations

import time
import uuid
from pathlib import Path
from typing import Any

from netops360.config import Settings, load_settings
from netops360.deployment.backup import take_backup
from netops360.deployment.checks import device_postcheck
from netops360.errors import NetOps360Error
from netops360.evidence.bundle import EvidenceRecorder
from netops360.jobs.states import JobState
from netops360.jobs.store import JobStore, StoreError
from netops360.lab.generated import GeneratedEnv, load_generated
from netops360.lab.session import make_clients, new_recorder
from netops360.planning.builder import build_plan
from netops360.planning.models import ChangePlan
from netops360.planning.prechecks import device_prechecks
from netops360.validation.live import LiveContext


class HostOps:
    def __init__(self, repo: Path, env: str, profile: str | None = None) -> None:
        self.settings: Settings = load_settings(repo, profile)
        self.repo = self.settings.repo
        self.env = env
        self.store = JobStore(self.settings.db).init()

    def gen(self) -> GeneratedEnv:
        return load_generated(self.repo / "intent", self.repo / "artifacts" / "generated", self.env)

    def _switch(self, gen: GeneratedEnv, device: str) -> None:
        if device not in {d.name for d in gen.switches()}:
            raise NetOps360Error(f"{device} is not a switch of environment {gen.env}")

    def _finish(self, rec: EvidenceRecorder, ok: bool) -> str:
        return str(rec.finalize("passed" if ok else "failed"))

    # ------------------------------------------------------------------ read-only

    def precheck(self, device: str) -> dict[str, Any]:
        gen = self.gen()
        self._switch(gen, device)
        rec = new_recorder(gen, self.settings.evidence, f"ansible-precheck-{device}")
        rec.set("targets", [device])
        switches, _ = make_clients(gen, rec)
        c = switches[device]
        results, details = device_prechecks(
            gen, c, frr_text=c.frr_running_config(), recovery_holds=self.store.recovery_holds()
        )
        for r in results:
            rec.result(r.check, r.passed, device, **{"detail": details.get(r.check)})
        ok = all(r.passed for r in results)
        failed = [r.check for r in results if not r.passed]
        return {
            "changed": False,
            "failed": not ok,
            "msg": "prechecks passed" if ok else f"prechecks failed: {failed}",
            "prechecks": {r.check: r.passed for r in results},
            "evidence": self._finish(rec, ok),
        }

    def postcheck(self, device: str) -> dict[str, Any]:
        gen = self.gen()
        self._switch(gen, device)
        rec = new_recorder(gen, self.settings.evidence, f"ansible-postcheck-{device}")
        rec.set("targets", [device])
        switches, hosts = make_clients(gen, rec)
        results = device_postcheck(LiveContext(gen, switches, hosts, rec), device, intended=True)
        for r in results:
            rec.result(r.name, r.passed, r.device, **r.detail)
        ok = all(r.passed for r in results)
        return {
            "changed": False,
            "failed": not ok,
            "msg": "postchecks passed" if ok else "postchecks failed",
            "checks": {r.name: r.passed for r in results},
            "evidence": self._finish(rec, ok),
        }

    def backup(self, device: str, check_mode: bool) -> dict[str, Any]:
        """Local backup of device state (reads only; the device never changes)."""
        gen = self.gen()
        self._switch(gen, device)
        if check_mode:
            return {"changed": False, "failed": False, "msg": "check mode: backup not written"}
        switches, _ = make_clients(gen, None)
        backup_id = uuid.uuid4().hex
        b = take_backup(
            switches[device],
            self.settings.backups,
            plan_id=backup_id,
            job_id="ansible-backup",
            meta={"intent_sha256": gen.intent_sha256, "source": "ansible backup.yml"},
        )
        return {
            "changed": False,
            "failed": False,
            "msg": f"backup written to {b.path}",
            "backup_path": str(b.path),
            "digests": b.digests,
        }

    def fresh_plan(self, device: str, actor: str) -> ChangePlan:
        gen = self.gen()
        self._switch(gen, device)
        switches, _ = make_clients(gen, None)
        return build_plan(
            gen,
            switches,
            [device],
            actor,
            clock=self.store.clock,
            expiry_s=self.settings.plan_expiry_s,
            leaf_batch_size=self.settings.leaf_batch_size,
            recovery_holds=self.store.recovery_holds(),
            repo=self.repo,
        )

    @staticmethod
    def _diff_text(plan: ChangePlan) -> str:
        lines = []
        for dev, d in sorted(plan.diff.items()):
            lines += [f"CONFIG_DB {op}" for op in d.config_db_patch]
            lines += [f"FRR {x}" for x in d.frr_delta]
            lines += [f"UNSAVED {x}" for x in d.unsaved]
            lines += [
                f"RESET {o.detail['peer_device']} {o.detail['peer_ip']}"
                for o in plan.operations
                if o.kind == "bgp-session-reset" and o.device == dev
            ]
        return "\n".join(lines)

    def plan(self, device: str, actor: str, check_mode: bool) -> dict[str, Any]:
        """Build (and outside check mode persist) an immutable per-host plan."""
        plan = self.fresh_plan(device, actor)
        out: dict[str, Any] = {
            "changed": False,
            "failed": not plan.prechecks_passed,
            "operations": len(plan.operations),
            "risk": plan.risk,
            "diff": {"prepared": self._diff_text(plan)},
            "msg": f"{len(plan.operations)} operations, risk {plan.risk}",
        }
        if not plan.prechecks_passed:
            out["msg"] = "prechecks failed: " + str(
                [f"{p.device}:{p.check}" for p in plan.prechecks if not p.passed]
            )
        if check_mode or not plan.operations:
            out["msg"] += " (not persisted: " + ("check mode)" if check_mode else "no-op)")
            return out
        job = self.store.save_plan(plan)
        out.update(
            plan_id=plan.plan_id,
            plan_digest=plan.digest,
            job_id=job.job_id,
            job_state=str(job.state),
            msg=out["msg"] + f"; approve with: netops approve {plan.plan_id} "
            f"--digest {plan.digest}",
        )
        return out

    # ------------------------------------------------------------------ deploy (queues)

    def deploy(
        self,
        device: str,
        actor: str,
        *,
        plan_id: str | None,
        check_mode: bool,
        wait: bool = True,
        timeout_s: float = 1800,
        poll_s: float = 3.0,
    ) -> dict[str, Any]:
        fresh = self.fresh_plan(device, actor)
        if not fresh.operations:
            return {
                "changed": False,
                "failed": False,
                "operations": 0,
                "msg": f"{device} already at intended state (no-op)",
            }
        if check_mode:
            return {
                "changed": True,
                "failed": False,
                "operations": len(fresh.operations),
                "diff": {"prepared": self._diff_text(fresh)},
                "msg": f"check mode: would execute {len(fresh.operations)} operations",
            }
        if not plan_id:
            return {
                "changed": False,
                "failed": True,
                "msg": f"{device} has pending changes; run plan.yml and approve the plan "
                "(netops approve) before deploying",
            }
        try:
            plan = self.store.get_plan(plan_id)
            if plan.targets != [device]:
                raise StoreError(f"plan {plan_id} targets {plan.targets}, not [{device}]")
            job = self.store.job_for_plan(plan_id)
            if job.execute_requested_at is None:
                job = self.store.request_execute(
                    plan_id, actor, idempotency_key=f"ansible-{plan_id}"
                )
        except StoreError as exc:
            return {"changed": False, "failed": True, "msg": f"REFUSED: {exc}"}
        if not wait:
            return {
                "changed": True,
                "failed": False,
                "job_id": job.job_id,
                "msg": "queued; the worker executes it",
            }
        deadline = time.monotonic() + timeout_s
        while not job.terminal and time.monotonic() < deadline:
            time.sleep(poll_s)
            job = self.store.get_job(job.job_id)
        ok = job.state is JobState.SUCCEEDED
        writes = int((job.result or {}).get("writes_issued", 0))
        return {
            "changed": ok and writes > 0,
            "failed": not ok,
            "job_id": job.job_id,
            "job_state": str(job.state),
            "writes_issued": writes,
            "evidence": job.evidence_path,
            "msg": f"job {job.job_id} {job.state}"
            + (
                " -- RECOVERY_REQUIRED: see evidence; netops recovery resolve"
                if job.state is JobState.RECOVERY_REQUIRED
                else ""
            ),
        }

    # ------------------------------------------------------------------ rollback / recovery

    def rollback(
        self, job_id: str, actor: str, check_mode: bool, timeout_s: float
    ) -> dict[str, Any]:
        """Roll back through the job system: cooperative cancel -> worker rolls back."""
        job = self.store.get_job(job_id)
        if job.terminal:
            return {
                "changed": False,
                "failed": job.state is JobState.RECOVERY_REQUIRED,
                "job_state": str(job.state),
                "msg": f"job already {job.state}; completed changes are reverted by "
                "re-planning from the previous intent, never by config reload",
            }
        if check_mode:
            return {
                "changed": True,
                "failed": False,
                "job_state": str(job.state),
                "msg": "check mode: would request cancel (worker rolls back touched devices)",
            }
        self.store.request_cancel(job_id, actor)
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            job = self.store.get_job(job_id)
            if job.terminal:
                break
            time.sleep(3)
        return {
            "changed": job.state in (JobState.ROLLED_BACK, JobState.CANCELLED),
            "failed": job.state not in (JobState.ROLLED_BACK, JobState.CANCELLED),
            "job_state": str(job.state),
            "msg": f"job {job_id} {job.state}",
        }

    def recovery(
        self, job_id: str, actor: str, *, resolve: bool, note: str, check_mode: bool
    ) -> dict[str, Any]:
        job = self.store.get_job(job_id)
        holds = {d: j for d, j in self.store.recovery_holds().items() if j == job_id}
        out: dict[str, Any] = {
            "changed": False,
            "failed": False,
            "job_state": str(job.state),
            "held_devices": sorted(holds),
            "evidence": job.evidence_path,
            "reason": (job.result or {}).get("recovery_reason"),
        }
        if job.state is not JobState.RECOVERY_REQUIRED:
            out["msg"] = f"job is {job.state}, nothing to recover"
            return out
        if not resolve or check_mode:
            out["msg"] = (
                "RECOVERY_REQUIRED: inspect evidence, recover the device(s), then "
                "re-run with resolve=true and a note"
            )
            return out
        if not note.strip():
            return out | {"failed": True, "msg": "resolve requires a note"}
        from netops360.deployment import recovery as rcv  # noqa: PLC0415

        def run_checks(devices: list[str]) -> tuple[list[Any], str | None]:
            gen = self.gen()
            rec = new_recorder(gen, self.settings.evidence, "ansible-recovery-validate")
            rec.set("targets", devices)
            switches, _ = make_clients(gen, rec)
            results = rcv.device_recovery_checks(gen, switches, devices)
            for r in results:
                rec.result(r.name, r.passed, r.device, **r.detail)
            return results, self._finish(rec, bool(results) and all(r.passed for r in results))

        try:  # validated resolution only; forcing is a human CLI decision
            res = rcv.resolve(self.store, job_id, actor, note, run_checks=run_checks)
        except rcv.RecoveryRefusedError as exc:
            return out | {"failed": True, "msg": str(exc)}
        return out | {
            "changed": True,
            "released": res.released,
            "resolution": res.record,
            "msg": f"released {res.released} (validated); re-plan to converge",
        }
