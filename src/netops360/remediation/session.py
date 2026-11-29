"""``reset-bgp-session``: recover one session that is down with configuration intact.

Unlike the ADR-0015 timer reset (which resets an *Established* session), this
clears a session that is not Established: a single
``vtysh -c 'clear bgp ipv4 unicast <peer>'`` (command verified in ADR-0015 on
FRR 10.4.1), issued from the leaf end only after the redundancy guard confirms the
leaf keeps another Established, prefix-carrying uplink. Postcondition: the session
is Established and has received prefixes within the timeout; otherwise the
postcondition is unmet -> RecoveryRequiredError (never retried).
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from netops360.deployment.sessions import SessionResetRefusedError, clear_argv
from netops360.errors import NetOps360Error, RecoveryRequiredError
from netops360.sonic.apply import APPLIED, NOOP, StepOutcome
from netops360.sonic.client import SonicClient

RECOVER_TIMEOUT_S = 120.0


def recover_session(
    client: SonicClient,
    peer_ip: str,
    *,
    guard: Callable[[], tuple[bool, dict[str, Any]]],
    timeout_s: float = RECOVER_TIMEOUT_S,
    interval_s: float = 1.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> StepOutcome:
    out = StepOutcome(client.device, f"bgp-session-recover:{peer_ip}", APPLIED)
    before = client.bgp_summary().get(peer_ip)
    out.detail["state_before"] = before.state if before is not None else "ABSENT"
    if before is not None and before.state == "Established" and before.pfx_rcd > 0:
        out.status = NOOP
        out.detail["reason"] = "already Established (recovered on its own)"
        return out
    ok, detail = guard()
    out.detail["guard"] = detail
    if not ok:
        raise SessionResetRefusedError(
            f"{client.device}: redundancy guard refused clearing {peer_ip}: {detail}"
        )
    t0 = clock()
    res = client.transport.run(clear_argv(peer_ip), timeout=30)
    out.detail["clear_rc"] = res.returncode
    deadline = t0 + timeout_s
    while clock() < deadline:
        sleep(interval_s)
        try:
            p = client.bgp_summary().get(peer_ip)
        except NetOps360Error:
            continue
        if p is not None and p.state == "Established" and p.pfx_rcd > 0:
            out.detail["state_after"] = p.state
            out.detail["pfx_rcd_after"] = p.pfx_rcd
            out.detail["recovered_after_s"] = round(clock() - t0, 2)
            if res.returncode != 0:
                out.warnings.append(f"clear rc={res.returncode} but session recovered")
            return out
    raise RecoveryRequiredError(
        f"{client.device}: BGP session {peer_ip} not Established with prefixes within "
        f"{timeout_s:.0f}s after clear (postcondition unmet; not retried)"
    )
