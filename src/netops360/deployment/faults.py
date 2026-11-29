"""Authorized fault-injection hooks for testing rollback and recovery paths.

Requested per execution (``netops execute --inject-fault postcheck-fail:leaf1``),
recorded in the job options, audit log and evidence, and honoured by the
worker ONLY when the worker process itself runs with NETOPS360_ALLOW_FAULTS=1.
Otherwise the job fails closed before acquiring locks.

* ``postcheck-fail:<device>``  the device postcheck reports an injected failure
  (after the real checks ran) -> ROLLBACK_REQUIRED.
* ``rollback-fail:<device>``   the FRR compensating write of the rollback is
  skipped (simulates a write that did not land); the real postcondition check
  then fails -> RECOVERY_REQUIRED.
* ``stage-gate-fail:<stage>``  the named stage gate reports failure.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field

from netops360.errors import AuthorizationError
from netops360.scenarios.framework import ALLOW_ENV

KINDS = ("postcheck-fail", "rollback-fail", "stage-gate-fail")
_FAULT_RE = re.compile(r"^(postcheck-fail|rollback-fail|stage-gate-fail):([a-z][a-z0-9-]{0,31})$")


@dataclass(frozen=True)
class Faults:
    postcheck_fail: frozenset[str] = field(default_factory=frozenset)
    rollback_fail: frozenset[str] = field(default_factory=frozenset)
    stage_gate_fail: frozenset[str] = field(default_factory=frozenset)

    @property
    def any(self) -> bool:
        return bool(self.postcheck_fail or self.rollback_fail or self.stage_gate_fail)


def parse_faults(specs: list[str]) -> Faults:
    buckets: dict[str, set[str]] = {k: set() for k in KINDS}
    for spec in specs:
        m = _FAULT_RE.fullmatch(spec)
        if m is None:
            raise ValueError(f"bad fault spec {spec!r}; use <{'|'.join(KINDS)}>:<name>")
        buckets[m.group(1)].add(m.group(2))
    return Faults(
        frozenset(buckets["postcheck-fail"]),
        frozenset(buckets["rollback-fail"]),
        frozenset(buckets["stage-gate-fail"]),
    )


def authorize_faults(faults: Faults, environ: Mapping[str, str] | None = None) -> None:
    env = os.environ if environ is None else environ
    if faults.any and env.get(ALLOW_ENV) != "1":
        raise AuthorizationError(
            f"fault injection requested but this worker was not started with {ALLOW_ENV}=1"
        )
