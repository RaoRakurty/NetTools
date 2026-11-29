"""Pre-write device backups (``backups/<plan_id>/<device>/``, git-ignored, 0600/0700).

Contents: identity/version, running CONFIG_DB, startup config_db.json, FRR
running and saved config, BGP state, plus a meta.json with time, plan/job id,
intent/config digests and the SHA-256 of every file. Backups may embed
configuration, so they are redacted like evidence and kept under bounded
retention (newest N plan directories).
"""

from __future__ import annotations

import json
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from netops360.errors import CommandError, NetOps360Error
from netops360.evidence.redact import redact, redact_obj
from netops360.rendering.serialize import dump_json, sha256_hex
from netops360.sonic.client import SonicClient

_PLAN_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_DEVICE_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")


class BackupError(NetOps360Error):
    """A backup could not be taken or read (fail closed: no write without a backup)."""


@dataclass(frozen=True)
class Backup:
    path: Path
    config_db: dict[str, Any]
    frr_running: str
    digests: dict[str, str]


def backup_dir(root: Path, plan_id: str, device: str) -> Path:
    if _PLAN_ID_RE.fullmatch(plan_id) is None or _DEVICE_RE.fullmatch(device) is None:
        raise BackupError(f"unsafe backup path components {plan_id!r}/{device!r}")
    path = (root / plan_id / device).resolve()
    if root.resolve() not in path.parents:
        raise BackupError(f"backup path {path} escapes {root}")
    return path


def take_backup(
    client: SonicClient, root: Path, *, plan_id: str, job_id: str, meta: dict[str, Any]
) -> Backup:
    target = backup_dir(root, plan_id, client.device)
    try:
        version = client.version().as_dict()
        config_db = client.config_db()
        frr_running = client.frr_running_config()
        try:
            startup = client.saved_config_db()
        except CommandError:
            startup = None
        try:
            frr_saved: str | None = client.saved_frr_config()
        except CommandError:
            frr_saved = None
        bgp = {ip: vars(p) for ip, p in client.bgp_summary().items()}
        neighbors = {ip: n.as_dict() for ip, n in client.bgp_neighbors().items()}
    except NetOps360Error as exc:
        raise BackupError(f"{client.device}: backup read failed: {exc}") from exc
    # On disk everything is redacted (T18/F7); the in-memory Backup keeps the raw
    # running config for the running == backup verification after a rollback.
    files: dict[str, bytes] = {
        "version.json": dump_json(redact_obj(version)),
        "config_db.running.json": dump_json(redact_obj(config_db)),
        "frr.running.conf": redact(frr_running).encode(),
        "bgp_state.json": dump_json(redact_obj({"summary": bgp, "neighbors": neighbors})),
    }
    if startup is not None:
        files["config_db.startup.json"] = dump_json(redact_obj(startup))
    if frr_saved is not None:
        files["frr.saved.conf"] = redact(frr_saved).encode()
    digests = {name: sha256_hex(data) for name, data in sorted(files.items())}
    files["meta.json"] = dump_json(
        {**meta, "plan_id": plan_id, "job_id": job_id, "device": client.device, "files": digests}
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    root.chmod(0o700)
    target.parent.chmod(0o700)
    target.mkdir(mode=0o700, exist_ok=True)
    for name, data in files.items():
        p = target / name
        p.write_bytes(data)
        p.chmod(0o600)
    return Backup(target, config_db, frr_running, digests)


def load_backup(root: Path, plan_id: str, device: str) -> Backup:
    """Read a backup back (digests verified). The files are redacted, so this is for
    inspection and evidence, never a restore source (rollback uses the GCU checkpoint
    and the in-memory backup taken by the same job)."""
    target = backup_dir(root, plan_id, device)
    try:
        meta = json.loads((target / "meta.json").read_text())
        digests: dict[str, str] = meta["files"]
        for name, digest in digests.items():
            if sha256_hex((target / name).read_bytes()) != digest:
                raise BackupError(f"backup file {target / name} digest mismatch")
        return Backup(
            target,
            json.loads((target / "config_db.running.json").read_text()),
            (target / "frr.running.conf").read_text(),
            digests,
        )
    except (OSError, KeyError, ValueError) as exc:
        raise BackupError(f"backup {target} unreadable: {exc}") from exc


def prune_backups(root: Path, keep: int, protect: set[str] | None = None) -> list[str]:
    """Delete all but the newest ``keep`` plan directories (only 32-hex names under root)."""
    if not root.is_dir():
        return []
    dirs = [p for p in root.iterdir() if p.is_dir() and _PLAN_ID_RE.fullmatch(p.name)]
    dirs.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    removed = []
    for p in dirs[keep:]:
        if protect and p.name in protect:
            continue
        shutil.rmtree(p)
        removed.append(p.name)
    return removed
