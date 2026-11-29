"""Evidence bundle writer and verifier (``netops evidence verify``).

Layout of ``artifacts/evidence/<UTC-timestamp>-<run-id>/``::

    manifest.json            bundle metadata + sha256 of every other file
    operations.jsonl         every command executed (sanitized argv, rc, outputs)
    results.json             check / step results
    snapshots/<phase>/<device>/<name>   pre/post state captures

Times are UTC (persisted) and durations monotonic. All text is redacted.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from netops360.errors import EvidenceError
from netops360.evidence.redact import redact, redact_argv, redact_obj
from netops360.rendering.serialize import dump_json, sha256_hex
from netops360.transports.base import CommandResult, TransportIdentity

BUNDLE_VERSION = 1
MANIFEST = "manifest.json"
MAX_STREAM_BYTES = 256 * 1024
REQUIRED_KEYS = (
    "bundle_version",
    "run_id",
    "operation",
    "started_utc",
    "finished_utc",
    "git",
    "environment",
    "platform",
    "status",
    "files",
    "limitations",
)

Clock = Callable[[], datetime]


def utc_now() -> datetime:
    return datetime.now(UTC)


def _ts(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def git_info(repo: Path) -> dict[str, Any]:
    def _git(*args: str) -> str | None:
        try:
            proc = subprocess.run(  # noqa: S603 (fixed argv)
                ["git", "-C", str(repo), *args],  # noqa: S607
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        return proc.stdout.strip() if proc.returncode == 0 else None

    rev = _git("rev-parse", "HEAD")
    status = _git("status", "--porcelain")
    return {"revision": rev or "unknown", "dirty": bool(status) if status is not None else None}


def _clip(text: str) -> str:
    data = text.encode("utf-8", errors="replace")
    if len(data) <= MAX_STREAM_BYTES:
        return text
    head = data[:MAX_STREAM_BYTES].decode("utf-8", errors="replace")
    return f"{head}\n[truncated {len(data) - MAX_STREAM_BYTES} bytes]"


_SAFE_NAME = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-")


def _safe(part: str) -> str:
    if not part or part.startswith(".") or any(c not in _SAFE_NAME for c in part):
        raise EvidenceError(f"unsafe evidence path component {part!r}")
    return part


class EvidenceRecorder:
    def __init__(
        self,
        root: Path,
        *,
        environment: str,
        operation: str,
        platform: str = "sonic-vs",
        repo: Path | None = None,
        clock: Clock = utc_now,
        run_id: str | None = None,
        git: Callable[[Path], dict[str, Any]] = git_info,
    ) -> None:
        self.root = root
        self.clock = clock
        self.run_id = run_id or uuid.uuid4().hex[:12]
        self.started = clock()
        self.meta: dict[str, Any] = {
            "bundle_version": BUNDLE_VERSION,
            "run_id": self.run_id,
            "operation": operation,
            "environment": environment,
            "platform": platform,
            "started_utc": _ts(self.started),
            "git": git(repo or Path.cwd()),
            "sonic_build": {},
            "capabilities": {},
            "targets": [],
            "intent_sha256": None,
            "generated_manifest_sha256": None,
            "limitations": [],
        }
        self._ops: list[dict[str, Any]] = []
        self._snapshots: dict[str, str] = {}  # rel path -> text
        self.results: list[dict[str, Any]] = []
        self.steps: list[dict[str, Any]] = []

    # --------------------------------------------------------------- collection

    def record_command(self, identity: TransportIdentity, result: CommandResult) -> None:
        self._ops.append(
            {
                "seq": len(self._ops) + 1,
                "utc": _ts(self.clock()),
                "device": identity.device,
                "transport": identity.kind,
                "target": identity.target,
                "argv": redact_argv(result.argv),
                "rc": result.returncode,
                "duration_s": round(result.duration_s, 3),
                "stdout": _clip(redact(result.stdout)),
                "stderr": _clip(redact(result.stderr)),
            }
        )

    def snapshot(self, phase: str, device: str, name: str, content: str | Any) -> None:
        rel = f"snapshots/{_safe(phase)}/{_safe(device)}/{_safe(name)}"
        if isinstance(content, str):
            self._snapshots[rel] = redact(content)
        else:  # structured: redact per value so the JSON stays valid
            self._snapshots[rel] = dump_json(redact_obj(content)).decode()

    def result(self, name: str, passed: bool, device: str = "", **detail: Any) -> bool:
        self.results.append({"check": name, "device": device, "passed": passed, "detail": detail})
        return passed

    def step(self, outcome: dict[str, Any]) -> None:
        self.steps.append(outcome)

    def limitation(self, text: str) -> None:
        if text not in self.meta["limitations"]:
            self.meta["limitations"].append(text)

    def set(self, key: str, value: Any) -> None:
        self.meta[key] = value

    # --------------------------------------------------------------- output

    def finalize(self, status: str) -> Path:
        finished = self.clock()
        name = f"{self.started.astimezone(UTC).strftime('%Y%m%dT%H%M%SZ')}-{self.run_id}"
        target = self.root / name
        files: dict[str, bytes] = {
            "operations.jsonl": "".join(
                json.dumps(op, sort_keys=True) + "\n" for op in self._ops
            ).encode(),
            "results.json": dump_json(redact_obj({"steps": self.steps, "checks": self.results})),
        }
        for rel, text in self._snapshots.items():
            files[rel] = text.encode()
        manifest = redact_obj(dict(self.meta))
        manifest.update(
            finished_utc=_ts(finished),
            status=status,
            operations=[
                {"seq": o["seq"], "device": o["device"], "argv": o["argv"], "rc": o["rc"]}
                for o in self._ops
            ],
            snapshots=sorted(self._snapshots),
            results_summary={
                "checks_total": len(self.results),
                "checks_passed": sum(1 for r in self.results if r["passed"]),
                "steps": [
                    f"{s.get('device', '')}:{s.get('step', '')}={s.get('status', '')}"
                    for s in self.steps
                ],
            },
            files=[{"path": p, "sha256": sha256_hex(d)} for p, d in sorted(files.items())],
        )
        files[MANIFEST] = dump_json(manifest)
        self.root.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=f".{name}.staging-", dir=self.root))
        try:
            for rel, data in files.items():
                p = staging / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(data)
            staging.rename(target)
        finally:
            if staging.exists():
                shutil.rmtree(staging)
        return target


def manifest_digest(bundle: Path) -> str:
    """SHA-256 of the bundle's manifest.json (recorded in the job DB, F8)."""
    return sha256_hex((bundle / MANIFEST).read_bytes())


def verify_bundle(bundle: Path, expected_manifest_sha256: str | None = None) -> list[str]:
    """Recompute every hash. Returns problems; empty list means the bundle verifies.

    Symlinks anywhere in the bundle are refused (F8: the verifier never follows a link
    out of the bundle). ``expected_manifest_sha256`` (from the job DB) makes a bundle
    that was edited and re-hashed fail too."""
    if bundle.is_symlink():
        return [f"bundle path {bundle} is a symlink: refused"]
    manifest_path = bundle / MANIFEST
    links = sorted(p.relative_to(bundle).as_posix() for p in bundle.rglob("*") if p.is_symlink())
    if links:
        return [f"symlink in bundle: {rel} (refused)" for rel in links]
    if not manifest_path.is_file():
        return [f"{MANIFEST} missing in {bundle}"]
    if expected_manifest_sha256 is not None:
        actual = sha256_hex(manifest_path.read_bytes())
        if actual != expected_manifest_sha256:
            return [
                f"{MANIFEST} sha256 {actual} does not match the job record "
                f"{expected_manifest_sha256}: bundle was modified after the job finished"
            ]
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return [f"{MANIFEST} is not valid JSON: {exc}"]
    problems = [f"manifest lacks key {k!r}" for k in REQUIRED_KEYS if k not in manifest]
    if manifest.get("bundle_version") != BUNDLE_VERSION:
        problems.append(f"unsupported bundle_version {manifest.get('bundle_version')!r}")
    listed: dict[str, str] = {}
    for entry in manifest.get("files", []):
        rel = str(entry.get("path", ""))
        if rel.startswith("/") or ".." in Path(rel).parts:
            problems.append(f"unsafe path in manifest: {rel!r}")
            continue
        listed[rel] = str(entry.get("sha256", ""))
    for rel, digest in sorted(listed.items()):
        p = bundle / rel
        if not p.is_file():
            problems.append(f"missing file: {rel}")
        elif sha256_hex(p.read_bytes()) != digest:
            problems.append(f"hash mismatch: {rel}")
    on_disk = {
        p.relative_to(bundle).as_posix()
        for p in bundle.rglob("*")
        if p.is_file() and p.name != MANIFEST
    }
    problems += [f"unlisted file: {rel}" for rel in sorted(on_disk - set(listed))]
    return problems
