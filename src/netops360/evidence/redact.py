"""Redaction applied to every output before it enters an evidence bundle.

No secrets exist in Slice B, but outputs are passed through here anyway so the
guarantee does not depend on remembering to add it later.
"""

from __future__ import annotations

import re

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
    # FRR / generic "password X", "neighbor A password X", "secret X"
    (
        re.compile(r"(?i)\b(password|passwd|secret)(\s+\d)?\s+(?!<REDACTED>)\S+"),
        rf"\1\2 {REDACTED}",
    ),
    # key=value / key: value styles
    (
        re.compile(
            r"(?i)\b(password|passwd|secret|token|api[_-]?key|private[_-]?key)(\"?\s*[:=]\s*\"?)"
            r"(?!<REDACTED>)[^\s\",}]+"
        ),
        rf"\1\2{REDACTED}",
    ),
    # SNMP communities
    (re.compile(r"(?i)\b(snmp-server community)\s+\S+"), rf"\1 {REDACTED}"),
)


def redact(text: str) -> str:
    for pattern, repl in _PATTERNS:
        text = pattern.sub(repl, text)
    return text


def redact_argv(argv: tuple[str, ...] | list[str]) -> list[str]:
    """Redact argv elements; a value following a secret-looking flag is redacted too."""
    out: list[str] = []
    hide_next = False
    for arg in argv:
        if hide_next:
            out.append(REDACTED)
            hide_next = False
            continue
        if re.fullmatch(r"(?i)--?(password|passwd|secret|token|api-key)", arg):
            hide_next = True
            out.append(arg)
            continue
        out.append(redact(arg))
    return out
