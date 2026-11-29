"""Paths to captured real outputs (see tests/fixtures/contract/*/README.md)."""

from __future__ import annotations

from pathlib import Path

SONIC_VS_202511 = Path(__file__).parent / "fixtures" / "contract" / "sonic-vs-202511-1290417"
REPO_ROOT = Path(__file__).resolve().parent.parent
GENERATED_MINIMAL = REPO_ROOT / "artifacts" / "generated" / "minimal"


def fixture_text(name: str) -> str:
    return (SONIC_VS_202511 / name).read_text()
