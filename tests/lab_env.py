"""Which live lab environment the integration tests target (test helper, no mocks).

``NETOPS360_LAB_ENV`` selects it. Tests written for the 5-switch full topology accept
any full-topology variant (``full``, ``full-gnmi`` = the same fabric with leaf3 on
sonic-vm); anything else falls back to ``full``.
"""

from __future__ import annotations

import os

LAB_ENV_VAR = "NETOPS360_LAB_ENV"


def is_full_topology(env: str) -> bool:
    return env == "full" or env.startswith("full-")


def full_topology_env() -> str:
    env = os.environ.get(LAB_ENV_VAR, "full")
    return env if is_full_topology(env) else "full"
