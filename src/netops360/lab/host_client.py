"""Read-only access to Linux test hosts (alpine:3.22, busybox ``ip``/``ping``)."""

from __future__ import annotations

from ipaddress import IPv4Address, IPv4Interface

from netops360.sonic.parsers import (
    HostRoute,
    parse_busybox_ip_o_addr,
    parse_busybox_ip_route,
    parse_ping,
)
from netops360.transports.base import CommandResult, Transport


class HostClient:
    def __init__(self, transport: Transport) -> None:
        self.transport = transport

    @property
    def device(self) -> str:
        return self.transport.identity.device

    def addresses(self) -> list[tuple[str, IPv4Interface]]:
        return parse_busybox_ip_o_addr(
            self.transport.run(["ip", "-o", "-4", "addr"]).check().stdout
        )

    def routes(self) -> list[HostRoute]:
        return parse_busybox_ip_route(self.transport.run(["ip", "-4", "route"]).check().stdout)

    def ping(
        self, src: IPv4Address, dst: IPv4Address, *, count: int = 3, wait_s: int = 2
    ) -> tuple[bool, CommandResult]:
        """Ping ``dst`` sourced from the host's data address (never the mgmt interface).

        Success means every probe answered.
        """
        res = self.transport.run(
            ["ping", "-c", str(count), "-W", str(wait_s), "-I", str(src), str(dst)],
            timeout=count * (wait_s + 1) + 10,
        )
        sent, received = parse_ping(res.stdout)
        return (res.returncode == 0 and sent == count and received == count), res
