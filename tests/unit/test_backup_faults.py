"""Backups (path safety T3, digests, retention T18) and fault-hook authorization."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from netops360.deployment.backup import (
    BackupError,
    backup_dir,
    load_backup,
    prune_backups,
    take_backup,
)
from netops360.deployment.faults import Faults, authorize_faults, parse_faults
from netops360.errors import AuthorizationError

from job_fixtures import sim_clients
from sim_fabric import SimFabric

pytestmark = [pytest.mark.unit, pytest.mark.offline]
PID = "0123456789abcdef0123456789abcdef"


@pytest.mark.parametrize(
    ("plan", "dev"),
    [
        ("../etc", "leaf1"),
        (PID, "../x"),
        (PID, ".leaf"),
        ("A" * 32, "leaf1"),
        (PID, "leaf1/../../x"),
    ],
)
def test_backup_paths_cannot_escape(tmp_path: Path, plan: str, dev: str) -> None:
    with pytest.raises(BackupError):
        backup_dir(tmp_path, plan, dev)


def test_backup_written_protected_and_verified(tmp_path: Path) -> None:
    fab = SimFabric()
    c = sim_clients(fab)["leaf1"]
    b = take_backup(c, tmp_path / "backups", plan_id=PID, job_id="j", meta={"x": 1})
    names = sorted(p.name for p in b.path.iterdir())
    assert names == [
        "bgp_state.json",
        "config_db.running.json",
        "config_db.startup.json",
        "frr.running.conf",
        "frr.saved.conf",
        "meta.json",
        "version.json",
    ]
    assert oct(b.path.stat().st_mode)[-3:] == "700"
    assert all(oct(p.stat().st_mode)[-3:] == "600" for p in b.path.iterdir())
    loaded = load_backup(tmp_path / "backups", PID, "leaf1")
    assert loaded.config_db == b.config_db and loaded.frr_running == b.frr_running
    (b.path / "frr.running.conf").write_text("tampered")
    with pytest.raises(BackupError, match="digest mismatch"):
        load_backup(tmp_path / "backups", PID, "leaf1")


def test_retention_keeps_newest_and_protected(tmp_path: Path) -> None:
    root = tmp_path / "backups"
    ids = [f"{i:032x}" for i in range(5)]
    for n, i in enumerate(ids):
        d = root / i
        d.mkdir(parents=True)
        os.utime(d, (time.time() - 100 + n, time.time() - 100 + n))
    (root / "not-a-plan").mkdir()
    removed = prune_backups(root, keep=2, protect={ids[0]})
    assert sorted(removed) == sorted(ids[1:3])
    assert sorted(p.name for p in root.iterdir()) == sorted([ids[0], ids[3], ids[4], "not-a-plan"])


def test_fault_specs_and_authorization() -> None:
    f = parse_faults(["postcheck-fail:leaf1", "rollback-fail:leaf1", "stage-gate-fail:batch-1"])
    assert f == Faults(frozenset({"leaf1"}), frozenset({"leaf1"}), frozenset({"batch-1"}))
    for bad in ("postcheck-fail", "explode:leaf1", "postcheck-fail:../x", "rollback-fail:LEAF1"):
        with pytest.raises(ValueError, match="bad fault spec"):
            parse_faults([bad])
    authorize_faults(Faults(), {})
    with pytest.raises(AuthorizationError):
        authorize_faults(f, {})
    authorize_faults(f, {"NETOPS360_ALLOW_FAULTS": "1"})
