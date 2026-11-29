"""Operator resolution of RECOVERY_REQUIRED jobs (hardening gap 4).

``netops recovery resolve`` used to release the recovery holds on the operator's
word alone. Now it first runs the read-only device validation for the job's
devices (running == intended for the managed CONFIG_DB scope and the owned FRR
constructs, BGP sessions as expected, required services RUNNING) and refuses
unless every check passes, or the operator explicitly forces it with a reason,
which is recorded and audit-flagged ``FORCED_RECOVERY_RESOLUTION``.

The job stays terminal ``RECOVERY_REQUIRED`` (ADR-0011); it gains a resolution
record (``recovery_resolved_at/by`` + ``recovery_resolution``) and stops counting
towards ``netops_jobs_recovery_required``.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from netops360.errors import NetOps360Error
from netops360.jobs.states import JobState
from netops360.jobs.store import Job, JobStore, StoreError
from netops360.lab.generated import GeneratedEnv
from netops360.sonic.client import SonicClient
from netops360.validation.live import (
    CheckResult,
    bgp_established,
    check_running_vs_intended,
    check_services,
)

RECOVERY_CHECKS = ("services-running", "running-vs-intended", "bgp-established")


class RecoveryRefusedError(NetOps360Error):
    """Validation did not pass and the resolution was not forced (locks retained)."""


def recovery_devices(store: JobStore, job: Job) -> list[str]:
    """Every device the job may have touched: its recovery holds, its plan targets and
    the devices its result names as touched (conservative union)."""
    devs = {d for d, j in store.recovery_holds().items() if j == job.job_id}
    if job.plan_id:
        with contextlib.suppress(StoreError):
            devs |= set(store.get_plan(job.plan_id).targets)
    devs |= {str(d) for d in (job.result or {}).get("touched_devices") or []}
    return sorted(devs)


def device_recovery_checks(
    gen: GeneratedEnv, switches: dict[str, SonicClient], devices: list[str]
) -> list[CheckResult]:
    """Read-only. Any read error is a failed check (fail closed), never an exception."""
    out: list[CheckResult] = []
    for dev in devices:
        client = switches.get(dev)
        if client is None:
            out.append(CheckResult("device-known", dev, False, {"error": "not a switch"}))
            continue
        exp = gen.expectations["bgp"]["devices"].get(dev, {"peers": []})
        checks: tuple[tuple[str, Callable[[], CheckResult]], ...] = (
            ("services-running", lambda c=client: check_services(c)),  # type: ignore[misc]
            ("running-vs-intended", lambda c=client: check_running_vs_intended(c, gen)),  # type: ignore[misc]
            ("bgp-established", lambda c=client, e=exp: bgp_established(c, e)),  # type: ignore[misc]
        )
        for name, fn in checks:
            try:
                out.append(fn())
            except Exception as exc:  # fail closed: an unreadable device fails its check
                out.append(CheckResult(name, dev, False, {"error": f"{type(exc).__name__}: {exc}"}))
    return out


@dataclass
class Resolution:
    job_id: str
    mode: str  # validated | forced
    released: list[str]
    checks: list[CheckResult] = field(default_factory=list)
    record: dict[str, Any] = field(default_factory=dict)


def resolve(
    store: JobStore,
    job_id: str,
    actor: str,
    note: str,
    *,
    run_checks: Callable[[list[str]], tuple[list[CheckResult], str | None]],
    force: bool = False,
    reason: str | None = None,
) -> Resolution:
    """Validate the job's devices, then release its holds (or refuse).

    ``run_checks(devices) -> (results, evidence_path)``; it may raise (lab down,
    device dead) -- that counts as a failed validation.
    """
    if not note.strip():
        raise ValueError("a resolution note is required")
    if force and not (reason or "").strip():
        raise ValueError("--force requires --reason")
    job = store.get_job(job_id)
    if job.state is not JobState.RECOVERY_REQUIRED:
        raise StoreError(f"job {job_id} is {job.state}, not RECOVERY_REQUIRED")
    if job.recovery_resolved_at is not None:
        raise StoreError(f"job {job_id} already resolved at {job.recovery_resolved_at}")
    devices = recovery_devices(store, job)
    error: str | None = None
    evidence: str | None = None
    try:
        results, evidence = run_checks(devices)
    except Exception as exc:  # lab down / device dead: a failed validation (recorded)
        results, error = [], f"{type(exc).__name__}: {exc}"
    failed = [f"{r.device}:{r.name}" for r in results if not r.passed]
    passed = bool(results) and not failed and error is None
    record: dict[str, Any] = {
        "devices": devices,
        "checks": [{"name": r.name, "device": r.device, "passed": r.passed} for r in results],
        "failed_checks": failed,
        "validation_error": error,
        "evidence": evidence,
    }
    if not passed and not force:
        store.audit(
            actor,
            "recovery.resolve",
            job_id,
            "refused",
            {"failed_checks": failed, "validation_error": error, "evidence": evidence},
        )
        why = f"validation error: {error}" if error else f"failed checks: {failed or 'none run'}"
        raise RecoveryRefusedError(
            f"recovery resolution refused for job {job_id} ({why}); locks retained. Recover "
            "the device(s) and retry, or --force --reason '...' (audit-flagged)"
        )
    record["mode"] = "validated" if passed else "forced"
    if not passed:
        record["reason"] = reason
    released = store.resolve_recovery(job_id, actor, note, resolution=record)
    return Resolution(job_id, str(record["mode"]), released, results, record)
