"""Port naming: SONiC front-panel names in intent, Containerlab names derived.

Intent always uses SONiC port names (``Ethernet0``, ``Ethernet4``, ...) for
switches and Linux interface names (``eth1`` ...) for hosts. The Containerlab
``ethN`` name of a switch port is derived here and nowhere else.
"""

from __future__ import annotations

import re

from netops360.errors import PortNameError

# sonic-vs front-panel ports are spaced by 4 lanes: Ethernet0, Ethernet4, ...
SONIC_PORT_STEP = 4

_SONIC_PORT_RE = re.compile(r"^Ethernet(0|[1-9][0-9]*)$")
_CLAB_IFACE_RE = re.compile(r"^eth(0|[1-9][0-9]*)$")


def sonic_port_index(port: str) -> int:
    """Return the numeric suffix of a SONiC port name after validating it.

    Raises PortNameError unless ``port`` is ``Ethernet<n>`` with ``n`` a
    non-negative multiple of 4 and no leading zeros.
    """
    match = _SONIC_PORT_RE.fullmatch(port)
    if match is None:
        raise PortNameError(f"{port!r} is not a SONiC port name (expected Ethernet<n>)")
    index = int(match.group(1))
    if index % SONIC_PORT_STEP != 0:
        raise PortNameError(
            f"{port!r} is not a valid sonic-vs front-panel port "
            f"(index must be a multiple of {SONIC_PORT_STEP})"
        )
    return index


def sonic_port_to_clab_iface(port: str) -> str:
    """Map a SONiC port name to the Containerlab interface name for kind sonic-vs.

    Mapping: ``eth0`` is the management interface; ``ethN`` <-> ``Ethernet(4*(N-1))``,
    i.e. eth1 -> Ethernet0, eth2 -> Ethernet4, eth3 -> Ethernet8.

    Documented by containerlab.dev/manual/kinds/sonic-vs (retrieved 2026-11-29)
    and OBSERVED on the pinned image (docker-sonic-vs:202511, build 1290417,
    Containerlab 0.83.0): the container's ``/usr/share/sonic/hwsku/lanemap.ini``
    lists only the linked ``ethN`` with their lanes, and joining those lanes with
    CONFIG_DB ``PORT|EthernetX`` lanes gives eth1 -> Ethernet0 (lanes 25-28),
    eth2 -> Ethernet4 (29-32), eth3 -> Ethernet8 (33-36). Evidence: probe
    artifacts/evidence/probe-2026-11-29/facts-sa.txt, contract fixtures
    tests/fixtures/contract/sonic-vs-202511-1290417/lanemap.*.ini, and the
    ``interface-mapping`` check of every ``netops lab validate`` evidence bundle.
    """
    index = sonic_port_index(port)
    return f"eth{index // SONIC_PORT_STEP + 1}"


def clab_iface_to_sonic_port(iface: str) -> str:
    """Inverse of :func:`sonic_port_to_clab_iface` (same observed evidence)."""
    match = _CLAB_IFACE_RE.fullmatch(iface)
    if match is None:
        raise PortNameError(f"{iface!r} is not a Containerlab interface name (expected eth<n>)")
    n = int(match.group(1))
    if n == 0:
        raise PortNameError("eth0 is the Containerlab management interface, not a data port")
    return f"Ethernet{(n - 1) * SONIC_PORT_STEP}"


def validate_host_port(port: str) -> str:
    """Validate a Linux host data interface name (``eth1`` and up).

    ``eth0`` is reserved for the Containerlab management network.
    """
    match = _CLAB_IFACE_RE.fullmatch(port)
    if match is None:
        raise PortNameError(f"{port!r} is not a Linux host interface name (expected eth<n>)")
    if int(match.group(1)) == 0:
        raise PortNameError("eth0 is reserved for the management network on hosts")
    return port
