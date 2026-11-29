"""Scenario execution: authorization, prechecks, action, restore-in-finally, evidence.

Lifecycle (``execute``)::

    prechecks --fail--> "precheck-failed" (nothing touched)
        |
    start (non-disruptive: e.g. begin continuous pings)
        |
    try: action  (abort conditions raise ScenarioAbort / NetOps360Error)
    finally:
        restore            (ALWAYS, also on abort, error or Ctrl-C)
        postconditions     (restore verified; failure => RECOVERY_REQUIRED, exit 5)
        stop
    evaluate (expected behaviour vs measurements) -> "passed" | "failed"

Restore commands and postcondition reads use recorded clients, so every
command lands in the evidence bundle. High-rate pollers use separate,
unrecorded observer clients (their summaries/transitions are recorded instead).
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

from netops360.errors import AuthorizationError, NetOps360Error, RecoveryRequiredError
from netops360.evidence.bundle import EvidenceRecorder
from netops360.scenarios.spec import ScenarioSpec
from netops360.validation.live import CheckResult, LiveContext

ALLOW_ENV = "NETOPS360_ALLOW_FAULTS"
AUTH_FLAG = "--i-understand-this-is-disruptive"

Echo = Callable[[str], None]


def authorize(flag: bool, environ: Mapping[str, str] | None = None) -> str:
    """Return how the run was authorized, or raise AuthorizationError (CLI exit 4)."""
    env = os.environ if environ is None else environ
    if flag:
        return f"flag {AUTH_FLAG}"
    if env.get(ALLOW_ENV) == "1":
        return f"env {ALLOW_ENV}=1"
    raise AuthorizationError(
        f"fault scenarios are disruptive and disabled by default; pass {AUTH_FLAG} "
        f"or set {ALLOW_ENV}=1 to authorize this run"
    )


class ScenarioAbort(NetOps360Error):
    """An abort condition fired during the action; restore still runs."""


@dataclass
class ScenarioRun:
    spec: ScenarioSpec
    params: dict[str, str]
    ctx: LiveContext  # recorded clients: prechecks, action, restore, postconditions
    observer: LiveContext  # unrecorded clients: high-rate pollers only
    echo: Echo = print
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    results: list[CheckResult] = field(default_factory=list)
    measurements: dict[str, Any] = field(default_factory=dict)
    state: dict[str, Any] = field(default_factory=dict)

    @property
    def recorder(self) -> EvidenceRecorder | None:
        return self.ctx.recorder

    def record(self, r: CheckResult) -> CheckResult:
        self.ctx.record(r)
        self.echo(f"[{'PASS' if r.passed else 'FAIL'}] {r.name:<36} {r.device}")
        self.results.append(r)
        return r

    def note(self, msg: str) -> None:
        self.echo(f"  {msg}")


class ScenarioImpl(Protocol):
    """Behaviour behind one ``implementation:`` id. Every method may raise NetOps360Error."""

    precheck_ids: frozenset[str]

    def prechecks(self, run: ScenarioRun) -> list[CheckResult]: ...

    def start(self, run: ScenarioRun) -> None: ...

    def action(self, run: ScenarioRun) -> None: ...

    def restore(self, run: ScenarioRun) -> None: ...

    def postconditions(self, run: ScenarioRun) -> list[CheckResult]: ...

    def stop(self, run: ScenarioRun) -> None: ...

    def evaluate(self, run: ScenarioRun) -> list[CheckResult]: ...


@dataclass
class ScenarioOutcome:
    status: str  # "passed" | "failed" | "precheck-failed"
    aborted: str | None
    results: list[CheckResult]
    measurements: dict[str, Any]

    @property
    def passed(self) -> bool:
        return self.status == "passed"


def _phase(run: ScenarioRun, name: str, t0: float) -> None:
    run.measurements.setdefault("phases", []).append(
        {"phase": name, "t_s": round(run.clock() - t0, 3)}
    )


def execute(impl: ScenarioImpl, run: ScenarioRun) -> ScenarioOutcome:
    """Run one scenario. Raises RecoveryRequiredError if restore cannot be verified."""
    t_start = run.clock()
    missing = sorted({p.id for p in run.spec.prechecks} - impl.precheck_ids)
    if missing:
        raise NetOps360Error(f"{run.spec.name}: implementation lacks prechecks {missing}")
    if run.recorder is not None:
        run.recorder.set(
            "scenario",
            {
                "name": run.spec.name,
                "implementation": run.spec.implementation,
                "params": run.params,
                "blast_radius": run.spec.blast_radius_for(run.params),
                "expected": run.spec.expected,
                "abort_conditions": run.spec.abort_conditions,
                "limits": run.spec.limits.model_dump(),
            },
        )
    _phase(run, "prechecks", t_start)
    pre = [run.record(r) for r in impl.prechecks(run)]
    if not all(r.passed for r in pre):
        run.echo("prechecks FAILED: nothing was changed")
        return ScenarioOutcome("precheck-failed", "precheck failed", run.results, run.measurements)

    aborted: str | None = None
    impl.start(run)
    try:
        _phase(run, "action", t_start)
        try:
            impl.action(run)
        except NetOps360Error as exc:
            aborted = f"{type(exc).__name__}: {exc}"
            run.record(CheckResult("scenario-aborted", "", False, {"reason": aborted}))
            run.echo(f"ABORT: {aborted} -- restoring")
    finally:
        _phase(run, "restore", t_start)
        try:
            restore_error: str | None = None
            try:
                impl.restore(run)
            except NetOps360Error as exc:
                restore_error = f"{type(exc).__name__}: {exc}"
            _phase(run, "postconditions", t_start)
            try:
                post = [run.record(r) for r in impl.postconditions(run)]
            except NetOps360Error as exc:
                post = [run.record(CheckResult("postconditions", "", False, {"error": str(exc)}))]
        finally:
            impl.stop(run)
        if restore_error is not None or not all(r.passed for r in post):
            failed = [f"{r.name}@{r.device}" for r in post if not r.passed]
            raise RecoveryRequiredError(
                f"{run.spec.name}: restore not verified "
                f"(restore error: {restore_error}; failed postconditions: {failed})"
            )
    _phase(run, "evaluate", t_start)
    ev = [run.record(r) for r in impl.evaluate(run)]
    status = "passed" if aborted is None and all(r.passed for r in ev) else "failed"
    return ScenarioOutcome(status, aborted, run.results, run.measurements)
