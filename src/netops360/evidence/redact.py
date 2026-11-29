"""Redaction applied to every output before it enters an evidence bundle, a backup,
the job store (step details, results, audit details) or an API response (T18).

No secrets exist in the lab intent, but outputs are passed through here anyway so the
guarantee does not depend on remembering to add it later. Text is redacted with the
regexes below; structured data (:func:`redact_obj`) is redacted per value, by key
name and by JSON-patch path, so JSON stays valid.
"""

from __future__ import annotations

import re
from typing import Any

REDACTED = "<REDACTED>"

_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # PEM private keys (multi-line)
    (
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.DOTALL
        ),
        REDACTED,
    ),
    # HTTP auth headers
    (re.compile(r"(?i)(authorization\s*:\s*(?:bearer|basic)\s+)\S+"), rf"\1{REDACTED}"),
    # JSON "key": "value" for secret-ish keys (incl. a bare "key", e.g. TACACS/RADIUS)
    (
        re.compile(
            r'(?i)("(?:password|passwd|passkey|secret|token|key|auth[_-]?key|api[_-]?key|'
            r'private[_-]?key|community)"\s*:\s*")(?!<REDACTED>)[^"]*(")'
        ),
        rf"\1{REDACTED}\2",
    ),
    # FRR / generic "password X", "neighbor A password X", "secret X", "passkey X"
    (
        re.compile(r"(?i)\b(password|passwd|secret|passkey)(\s+\d)?\s+(?!<REDACTED>)[^\s\"]+"),
        rf"\1\2 {REDACTED}",
    ),
    # FRR OSPF/IS-IS keys: "authentication-key X", "message-digest-key 1 md5 X"
    (
        re.compile(
            r"(?i)\b(authentication-key|message-digest-key\s+\d+\s+md5|key-string)\s+"
            r"(?!<REDACTED>)[^\s\"]+"
        ),
        rf"\1 {REDACTED}",
    ),
    # key=value / key: value styles
    (
        re.compile(
            r"(?i)\b(password|passwd|passkey|secret|token|auth[_-]?key|api[_-]?key|"
            r"private[_-]?key)(\"?\s*[:=]\s*\"?)"
            r"(?!<REDACTED>)[^\s\",}]+"
        ),
        rf"\1\2{REDACTED}",
    ),
    # SNMP communities: CLI form, CONFIG_DB key and JSON-patch path forms
    (re.compile(r"(?i)\b(snmp-server community)\s+\S+"), rf"\1 {REDACTED}"),
    (re.compile(r"(SNMP_COMMUNITY[|/])(?!<REDACTED>)[^\s\"/|]+"), rf"\1{REDACTED}"),
)

# Structured-data redaction: values under these keys, and JSON-patch values whose
# path ends in one of them, are replaced; SNMP_COMMUNITY entry names are replaced.
_SECRET_KEY_RE = re.compile(
    r"(?i)(password|passwd|passkey|secret|token|key|auth[_-]?key|api[_-]?key|"
    r"private[_-]?key|community|[a-z0-9_-]*_(password|secret|passkey|key))"
)
_COMMUNITY_TABLES = frozenset({"SNMP_COMMUNITY"})


def redact(text: str) -> str:
    for pattern, repl in _PATTERNS:
        text = pattern.sub(repl, text)
    return text


def _secret_key(key: object) -> bool:
    return isinstance(key, str) and _SECRET_KEY_RE.fullmatch(key) is not None


def redact_obj(obj: Any) -> Any:
    """Redact structured data recursively (returns a new object; input untouched)."""
    if isinstance(obj, str):
        return redact(obj)
    if isinstance(obj, dict):
        path = obj.get("path")
        patch_secret = isinstance(path, str) and _secret_key(path.rsplit("/", 1)[-1])
        out: dict[Any, Any] = {}
        for k, v in obj.items():
            if k in _COMMUNITY_TABLES and isinstance(v, dict):
                out[k] = {f"{REDACTED}-{i}": redact_obj(val) for i, val in enumerate(v.values(), 1)}
            elif (_secret_key(k) and not isinstance(v, (dict, list))) or (
                patch_secret and k == "value"
            ):
                out[k] = REDACTED if v not in (None, "") else v
            else:
                out[k] = redact_obj(v)
        return out
    if isinstance(obj, (list, tuple)):
        return [redact_obj(x) for x in obj]
    return obj


def redact_argv(argv: tuple[str, ...] | list[str]) -> list[str]:
    """Redact argv elements; a value following a secret-looking flag is redacted too."""
    out: list[str] = []
    hide_next = False
    for arg in argv:
        if hide_next:
            out.append(REDACTED)
            hide_next = False
            continue
        if re.fullmatch(r"(?i)--?(password|passwd|passkey|secret|token|api-key|key)", arg):
            hide_next = True
            out.append(arg)
            continue
        out.append(redact(arg))
    return out
