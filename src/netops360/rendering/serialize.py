"""Deterministic serialization: sorted keys, fixed indentation, trailing newline."""

from __future__ import annotations

import hashlib
import json
from typing import Any

import yaml


def dump_json(data: Any) -> bytes:
    text = json.dumps(data, sort_keys=True, indent=2, ensure_ascii=True)
    return (text + "\n").encode("utf-8")


class _NoAliasDumper(yaml.SafeDumper):
    """SafeDumper that never emits anchors/aliases (keeps output diff-friendly)."""

    def ignore_aliases(self, data: Any) -> bool:
        return True


def dump_yaml(data: Any, header: str = "") -> bytes:
    body = yaml.dump(
        data,
        Dumper=_NoAliasDumper,
        sort_keys=True,
        default_flow_style=False,
        indent=2,
        width=4096,
        allow_unicode=False,
        explicit_start=False,
    )
    if header and not header.endswith("\n"):
        header += "\n"
    return (header + body).encode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()
