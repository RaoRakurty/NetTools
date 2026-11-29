"""One-at-a-time BGP session reset with a redundancy guard (ADR-0015).

Hold time is negotiated in the OPEN message, so a timers change only takes
effect when a session re-establishes. Command verified on the live node
(FRR 10.4.1 ``clear bgp ipv4 unicast ?`` lists ``A.B.C.D  BGP IPv4 neighbor to
clear``); without ``soft``/``in``/``out`` it is a hard reset.

Before a reset the guard must confirm the leaf end keeps another Established
uplink with prefixes; after it, the session must re-establish (the
``connectionsEstablished`` counter increases) and re-learn its prefixes before
the next reset may start. A session that does not come back is an unmet
postcondition -> RecoveryRequiredError (never retried).
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from netops360.errors import NetOps360Error, RecoveryRequiredError
from netops360.sonic.apply import APPLIED, StepOutcome
from netops360.sonic.client import SonicClient

RESET_TIMEOUT_S = 120.0


class SessionResetRefusedError(NetOps360Error):
    """The redundancy guard refused the reset (nothing was written)."""


def clear_argv(peer_ip: str) -> list[str]:
    return ["vtysh", "-c", f"clear bgp ipv4 unicast {peer_ip}"]


def reset_session(
    client: SonicClient,
    peer_ip: str,
    *,
    guard: Callable[[], tuple[bool, dict[str, Any]]],
    timeout_s: float = RESET_TIMEOUT_S,
    interval_s: float = 1.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> StepOutcome:
    out = StepOutcome(client.device, f"bgp-session-reset:{peer_ip}", APPLIED)
    before = client.bgp_neighbors().get(peer_ip)
    pfx_before = client.bgp_summary().get(peer_ip)
    if before is None or before.state != "Established" or pfx_before is None:
        raise SessionResetRefusedError(f"{client.device}: {peer_ip} not Established before reset")
    ok, detail = guard()
    out.detail["guard"] = detail
    if not ok:
        raise SessionResetRefusedError(
            f"{client.device}: redundancy guard refused reset of {peer_ip}: {detail}"
        )
    out.detail["before"] = before.as_dict()
    out.detail["pfx_rcd_before"] = pfx_before.pfx_rcd
    t0 = clock()
    res = client.transport.run(clear_argv(peer_ip), timeout=30)
    out.detail["clear_rc"] = res.returncode
    deadline = t0 + timeout_s
    after = None
    reestablished_s: float | None = None
    while clock() < deadline:
        sleep(interval_s)
        try:
            n = client.bgp_neighbors().get(peer_ip)
        except NetOps360Error:
            continue
        if (
            reestablished_s is None
            and n is not None
            and n.state == "Established"
            and n.connections_established > before.connections_established
        ):
            reestablished_s = round(clock() - t0, 2)
            after = n
        if reestablished_s is not None:
            peer = client.bgp_summary().get(peer_ip)
            if (
                peer is not None
                and peer.state == "Established"
                and peer.pfx_rcd >= min(pfx_before.pfx_rcd, 1)
                and peer.pfx_rcd >= pfx_before.pfx_rcd
            ):
                out.detail["pfx_rcd_after"] = peer.pfx_rcd
                break
    else:
        raise RecoveryRequiredError(
            f"{client.device}: BGP session {peer_ip} did not re-establish and re-learn its "
            f"{pfx_before.pfx_rcd} prefixes within {timeout_s:.0f}s after reset "
            f"(re-established after: {reestablished_s})"
        )
    assert after is not None  # noqa: S101 (loop invariant)
    out.detail["after"] = after.as_dict()
    out.detail["reestablished_after_s"] = reestablished_s
    out.detail["routes_relearned_after_s"] = round(clock() - t0, 2)
    if res.returncode != 0:
        out.warnings.append(f"clear rc={res.returncode} but session re-established")
    return out
