"""Pydantic v2 models for the canonical intent tree (ADR-0003).

These models enforce per-object shape rules (types, prefix syntax, ASN range,
role-specific fields). Rules that relate several objects (uniqueness, overlap,
topology, policy references, ...) live in :mod:`netops360.domain.validation`
so that every violation can be collected and reported together.

Custom error types raised with ``PydanticCustomError`` become violation codes
(upper-cased) when the loader converts a ``ValidationError``.
"""

from __future__ import annotations

import re
from enum import StrEnum
from ipaddress import IPv4Address, IPv4Network
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StrictInt,
    model_validator,
)
from pydantic_core import PydanticCustomError

SCHEMA_VERSION = 1

ASN_MAX = 4_294_967_295
AS_TRANS = 23_456  # RFC 6793: placeholder ASN for 4-byte AS transition; never a real AS.
RESERVED_LAST_ASNS = frozenset({65_535, ASN_MAX})  # RFC 7300 reserves the last 2- and 4-byte ASNs.

# BGP knobs the spec forbids without a demonstrated design requirement.
FORBIDDEN_BGP_KNOBS = frozenset(
    {"allowas_in", "allowas-in", "allowasin", "as_override", "as-override", "asoverride"}
)


# --------------------------------------------------------------------------- scalars


def _parse_prefix(value: object) -> IPv4Network:
    if isinstance(value, IPv4Network):
        return value
    if not isinstance(value, str) or "/" not in value:
        raise PydanticCustomError(
            "invalid_prefix",
            "prefix must be a string in a.b.c.d/len form, got '{value}'",
            {"value": value},
        )
    try:
        return IPv4Network(value, strict=True)
    except ValueError as exc:
        raise PydanticCustomError(
            "invalid_prefix",
            "invalid IPv4 prefix '{value}': {reason}",
            {"value": value, "reason": str(exc)},
        ) from None


def _parse_address(value: object) -> IPv4Address:
    if isinstance(value, IPv4Address):
        return value
    if not isinstance(value, str) or "/" in value:
        raise PydanticCustomError(
            "invalid_address",
            "address must be a bare IPv4 address string, got '{value}'",
            {"value": value},
        )
    try:
        return IPv4Address(value)
    except ValueError as exc:
        raise PydanticCustomError(
            "invalid_address",
            "invalid IPv4 address '{value}': {reason}",
            {"value": value, "reason": str(exc)},
        ) from None


def check_asn(asn: int) -> int:
    """Reject ASNs that can never identify a real eBGP speaker."""
    if asn <= 0 or asn > ASN_MAX:
        raise PydanticCustomError(
            "invalid_asn", "ASN {asn} is outside 1..{max}", {"asn": asn, "max": ASN_MAX}
        )
    if asn == AS_TRANS:
        raise PydanticCustomError(
            "invalid_asn", "ASN 23456 is AS_TRANS (RFC 6793) and cannot be assigned", {}
        )
    if asn in RESERVED_LAST_ASNS:
        raise PydanticCustomError("invalid_asn", "ASN {asn} is reserved (RFC 7300)", {"asn": asn})
    return asn


Prefix = Annotated[IPv4Network, BeforeValidator(_parse_prefix)]
Address = Annotated[IPv4Address, BeforeValidator(_parse_address)]
Asn = Annotated[StrictInt, AfterValidator(check_asn)]
Name = Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{0,31}$")]
ObjectName = Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9_-]{0,63}$")]
Digest = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]

_IMAGE_RE = re.compile(r"^[a-z0-9][a-z0-9._/-]*:[A-Za-z0-9_][A-Za-z0-9._-]{0,127}$")


def _check_image(value: str) -> str:
    if _IMAGE_RE.fullmatch(value) is None:
        raise PydanticCustomError(
            "invalid_image",
            "image '{value}' must be name:tag with an explicit tag",
            {"value": value},
        )
    if value.rsplit(":", 1)[1] == "latest":
        raise PydanticCustomError(
            "invalid_image", "image '{value}' uses the mutable 'latest' tag", {"value": value}
        )
    return value


ImageRef = Annotated[str, AfterValidator(_check_image)]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


# --------------------------------------------------------------------------- fabric


class Role(StrEnum):
    SPINE = "spine"
    LEAF = "leaf"
    HOST = "host"

    @property
    def is_switch(self) -> bool:
        return self in (Role.SPINE, Role.LEAF)


class Platform(StrictModel):
    # Only sonic-vs is supported now; the port mapping in domain.ports is kind-specific.
    switch_kind: Literal["sonic-vs"]
    switch_image: ImageRef
    switch_image_digest: Digest | None = None
    host_kind: Literal["linux"] = "linux"
    host_image: ImageRef
    host_image_digest: Digest | None = None


class Management(StrictModel):
    network: Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}$")]
    subnet: Prefix


class BgpTimers(StrictModel):
    """BGP keepalive/hold timers (seconds) for every fabric session.

    Why this exists (observed, Slice C): an admin-shutdown of a sonic-vs port does
    not drop carrier on the peer's end of the containerlab veth, so the far side
    only detects the failure when its hold timer expires (FRR "traditional"
    default 180 s), blackholing ECMP flows hashed onto it. Short timers bound that
    window; BFD is out of MVP scope. Hold time is negotiated in the BGP OPEN, so a
    change only takes effect after each session re-establishes.
    """

    keepalive_seconds: Annotated[int, Field(ge=1, le=21845)]
    hold_seconds: Annotated[int, Field(ge=0, le=65535)]

    @model_validator(mode="after")
    def _rfc4271(self) -> BgpTimers:
        # RFC 4271 section 4.2: hold time is 0 or at least 3 seconds. Keepalive is
        # conventionally hold/3; require hold >= 3x keepalive so a single lost
        # keepalive can't drop a session.
        if self.hold_seconds == 0:
            raise ValueError(
                "hold_seconds 0 disables failure detection; not allowed in this fabric"
            )
        if self.hold_seconds < 3:
            raise ValueError("hold_seconds must be 0 or >= 3 (RFC 4271 4.2)")
        if self.hold_seconds < 3 * self.keepalive_seconds:
            raise ValueError("hold_seconds must be >= 3 x keepalive_seconds")
        return self


class BgpDesign(StrictModel):
    """Fabric-wide BGP design. Sessions are derived from links, never listed."""

    address_family: Literal["ipv4_unicast"] = "ipv4_unicast"
    import_policy: ObjectName
    export_policy: ObjectName
    timers: BgpTimers | None = None


class Device(StrictModel):
    name: Name
    role: Role
    mgmt_ipv4: Address
    asn: Asn | None = None
    loopback: Prefix | None = None
    gateway: Address | None = None

    @model_validator(mode="after")
    def _role_fields(self) -> Device:
        problems: list[str] = []
        if self.role.is_switch:
            if self.asn is None:
                problems.append("switches require 'asn'")
            if self.loopback is None:
                problems.append("switches require 'loopback'")
            elif self.loopback.prefixlen != 32:
                problems.append("loopback must be a /32")
            if self.gateway is not None:
                problems.append("switches must not set 'gateway'")
        else:
            if self.asn is not None or self.loopback is not None:
                problems.append("hosts must not set 'asn' or 'loopback'")
            if self.gateway is None:
                problems.append("hosts require 'gateway'")
        if problems:
            raise PydanticCustomError(
                "role_field_mismatch",
                "device '{name}' ({role}): {problems}",
                {"name": self.name, "role": self.role.value, "problems": "; ".join(problems)},
            )
        return self


class Endpoint(StrictModel):
    device: Name
    port: Annotated[str, Field(min_length=1, max_length=32)]
    ip: Address | None = None


class Link(StrictModel):
    """A point-to-point link, declared exactly once.

    Fabric links: ``a`` = spine, ``z`` = leaf, /31 prefix, IPs derived (a gets the
    even address). Host links: ``a`` = leaf, ``z`` = host, explicit IPs.
    """

    a: Endpoint
    z: Endpoint
    prefix: Prefix

    @property
    def name(self) -> str:
        return f"{self.a.device}-{self.z.device}"


class FabricIntent(StrictModel):
    schema_version: Literal[1]
    platform: Platform
    management: Management
    bgp: BgpDesign
    devices: Annotated[list[Device], Field(min_length=1)]
    links: list[Link]


# --------------------------------------------------------------------------- policies


class PrefixEntry(StrictModel):
    """A prefix-list style entry. Without ge/le it matches the prefix exactly.

    ``ge`` alone implies ``le`` = 32; ``le`` alone implies ``ge`` = prefix length
    (FRR/IOS prefix-list semantics).
    """

    prefix: Prefix
    ge: Annotated[int, Field(ge=0, le=32)] | None = None
    le: Annotated[int, Field(ge=0, le=32)] | None = None

    @property
    def length_range(self) -> tuple[int, int]:
        plen = self.prefix.prefixlen
        if self.ge is None and self.le is None:
            return plen, plen
        low = self.ge if self.ge is not None else plen
        high = self.le if self.le is not None else 32
        return low, high

    @model_validator(mode="after")
    def _check_range(self) -> PrefixEntry:
        low, high = self.length_range
        if not self.prefix.prefixlen <= low <= high <= 32:
            raise PydanticCustomError(
                "invalid_prefix",
                "prefix entry {prefix} requires len <= ge <= le <= 32 (got ge={ge}, le={le})",
                {"prefix": str(self.prefix), "ge": low, "le": high},
            )
        return self


class PrefixSet(StrictModel):
    name: ObjectName
    entries: Annotated[list[PrefixEntry], Field(min_length=1)]


class PolicyRule(StrictModel):
    seq: Annotated[int, Field(ge=1, le=65535)]
    action: Literal["permit", "deny"]
    match_prefix_set: ObjectName


class Policy(StrictModel):
    """Ordered first-match route policy. Unmatched routes get ``default_action``."""

    name: ObjectName
    direction: Literal["import", "export"]
    rules: Annotated[list[PolicyRule], Field(min_length=1)]
    default_action: Literal["permit", "deny"] = "deny"

    def ordered_rules(self) -> list[PolicyRule]:
        return sorted(self.rules, key=lambda r: r.seq)


class PolicyIntent(StrictModel):
    schema_version: Literal[1]
    prefix_sets: list[PrefixSet]
    policies: list[Policy]


# --------------------------------------------------------------------------- telemetry


class Polling(StrictModel):
    exporter_listen: Address = IPv4Address("127.0.0.1")
    exporter_port: Annotated[int, Field(ge=1, le=65535)]
    scrape_interval_seconds: Annotated[int, Field(ge=1, le=3600)]
    targets: list[Name]


class TelemetryIntent(StrictModel):
    schema_version: Literal[1]
    polling: Polling


# --------------------------------------------------------------------------- environments


class EnvironmentIntent(StrictModel):
    schema_version: Literal[1]
    name: Name
    description: str = ""
    devices: Annotated[list[Name], Field(min_length=1)]


class IntentBundle(StrictModel):
    """The whole intent tree after schema validation (not yet cross-validated)."""

    fabric: FabricIntent
    policies: PolicyIntent
    telemetry: TelemetryIntent
    environments: dict[str, EnvironmentIntent]
