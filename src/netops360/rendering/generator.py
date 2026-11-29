"""Generate ``artifacts/generated/<env>/`` with a SHA-256 manifest, or check it."""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

from netops360.domain.derive import build_environment
from netops360.domain.models import IntentBundle
from netops360.inventory.loader import intent_digest
from netops360.rendering.artifacts import GENERATOR, MANIFEST_SCHEMA_VERSION, render_all
from netops360.rendering.serialize import dump_json, sha256_hex

MANIFEST = "manifest.json"


def render_environment(bundle: IntentBundle, env: str) -> dict[str, bytes]:
    """Render all artifacts for ``env`` plus ``manifest.json``.

    The bundle must already have passed validation.
    """
    digest = intent_digest(bundle)
    model = build_environment(bundle, env)
    files = render_all(model, bundle.telemetry, bundle.policies, digest)
    manifest = {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "generator": GENERATOR,
        "environment": env,
        "intent_sha256": digest,
        "artifacts": [
            {"path": path, "sha256": sha256_hex(data)} for path, data in sorted(files.items())
        ],
    }
    files[MANIFEST] = dump_json(manifest)
    return dict(sorted(files.items()))


def _write_tree(files: dict[str, bytes], root: Path) -> None:
    for rel, data in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)


def write_environment(files: dict[str, bytes], out_dir: Path) -> None:
    """Replace ``out_dir`` with exactly ``files`` (stale artifacts are removed).

    Writes into a sibling staging directory first so a failure never leaves a
    half-written tree in place.
    """
    out_dir.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{out_dir.name}.staging-", dir=out_dir.parent))
    try:
        _write_tree(files, staging)
        if out_dir.exists():
            old = Path(tempfile.mkdtemp(prefix=f".{out_dir.name}.old-", dir=out_dir.parent))
            old.rmdir()
            out_dir.rename(old)
            staging.rename(out_dir)
            shutil.rmtree(old)
        else:
            staging.rename(out_dir)
    finally:
        if staging.exists():
            shutil.rmtree(staging)


def _read_tree(root: Path) -> dict[str, bytes]:
    if not root.is_dir():
        return {}
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def diff_against_disk(files: dict[str, bytes], out_dir: Path) -> list[str]:
    """Regenerate into a temporary directory and compare byte-for-byte with disk.

    Returns human-readable differences; empty means identical.
    """
    with tempfile.TemporaryDirectory(prefix="netops360-check-") as tmp:
        _write_tree(files, Path(tmp))
        fresh = _read_tree(Path(tmp))
    on_disk = _read_tree(out_dir)
    problems: list[str] = []
    for rel in sorted(set(fresh) | set(on_disk)):
        if rel not in on_disk:
            problems.append(f"missing on disk: {rel}")
        elif rel not in fresh:
            problems.append(f"unexpected file on disk: {rel}")
        elif fresh[rel] != on_disk[rel]:
            problems.append(f"content differs: {rel}")
    return problems
