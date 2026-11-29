"""Static evaluation of prefix-list style route policies.

Used by validation (management/default-route leakage, intended prefixes) and
by expectation generation. This is an offline model of the intent, not of
FRR's runtime behaviour.
"""

from __future__ import annotations

from collections.abc import Mapping
from ipaddress import IPv4Network
from typing import Literal

from netops360.domain.models import Policy, PrefixEntry, PrefixSet

Action = Literal["permit", "deny"]


def entry_matches(entry: PrefixEntry, route: IPv4Network) -> bool:
    """True if ``route`` is matched by ``entry`` (prefix-list semantics)."""
    low, high = entry.length_range
    return route.subnet_of(entry.prefix) and low <= route.prefixlen <= high


def entry_may_match_within(entry: PrefixEntry, space: IPv4Network) -> bool:
    """True if ``entry`` matches at least one route contained in ``space``."""
    low, high = entry.length_range
    if entry.prefix.subnet_of(space):
        return True  # any length in [low, high] >= entry length lies inside space
    if space.subnet_of(entry.prefix):
        return max(low, space.prefixlen) <= high
    return False


def entry_covers_space(entry: PrefixEntry, space: IPv4Network) -> bool:
    """True if ``entry`` matches every route contained in ``space``."""
    low, high = entry.length_range
    return space.subnet_of(entry.prefix) and low <= space.prefixlen and high >= 32


def evaluate(policy: Policy, prefix_sets: Mapping[str, PrefixSet], route: IPv4Network) -> Action:
    """First-match evaluation of one route. Unknown prefix-set references never match."""
    for rule in policy.ordered_rules():
        pset = prefix_sets.get(rule.match_prefix_set)
        if pset is None:
            continue
        if any(entry_matches(e, route) for e in pset.entries):
            return rule.action
    return policy.default_action


def may_permit_within(
    policy: Policy, prefix_sets: Mapping[str, PrefixSet], space: IPv4Network
) -> bool:
    """Conservatively decide whether ``policy`` can permit any route inside ``space``.

    A deny entry only shadows later permits when it alone covers the whole
    space; partial denies that together cover it are not combined, so this
    may over-report (fail closed), never under-report.
    """
    for rule in policy.ordered_rules():
        pset = prefix_sets.get(rule.match_prefix_set)
        if pset is None:
            continue
        for entry in pset.entries:
            if rule.action == "deny" and entry_covers_space(entry, space):
                return False
            if rule.action == "permit" and entry_may_match_within(entry, space):
                return True
    return policy.default_action == "permit"
