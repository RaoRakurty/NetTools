"""Ansible content: syntax, controller-side inventory, redundancy-aware plays (offline)."""

from __future__ import annotations

import os
import shutil
import subprocess

import pytest
import yaml

from contract_fixtures import REPO_ROOT

pytestmark = [pytest.mark.unit, pytest.mark.offline]
PLAYBOOKS = REPO_ROOT / "ansible" / "playbooks"
NAMES = [
    "precheck",
    "backup",
    "plan",
    "deploy_canary",
    "deploy_batch",
    "postcheck",
    "rollback",
    "recovery",
    "site",
]


def test_all_required_playbooks_exist() -> None:
    for n in NAMES:
        assert (PLAYBOOKS / f"{n}.yml").is_file(), n


def test_generated_inventory_is_controller_side() -> None:
    inv = yaml.safe_load((REPO_ROOT / "artifacts/generated/full/ansible/inventory.yml").read_text())
    for group in ("spines", "leaves", "hosts"):
        assert inv["all"]["children"][group]["vars"]["ansible_connection"] == "local"


def test_serial_canary_and_stop_gates() -> None:
    canary = yaml.safe_load((PLAYBOOKS / "deploy_canary.yml").read_text())
    batch = yaml.safe_load((PLAYBOOKS / "deploy_batch.yml").read_text())
    assert canary[0]["serial"] == 1 and canary[0]["max_fail_percentage"] == 0
    assert canary[0]["any_errors_fatal"] is True
    leaves, spines = batch
    assert leaves["max_fail_percentage"] == 0 and leaves["any_errors_fatal"] is True
    assert spines["hosts"] == "spines" and spines["serial"] == 1  # never both spines at once
    assert spines["max_fail_percentage"] == 0
    text = "".join((PLAYBOOKS / f"{n}.yml").read_text() for n in NAMES)
    assert "ansible.builtin.shell" not in text and "command:" not in text and "raw:" not in text


@pytest.mark.skipif(
    shutil.which("ansible-playbook") is None
    and not (REPO_ROOT / ".venv/bin/ansible-playbook").exists(),
    reason="ansible-core not installed",
)
def test_syntax_check() -> None:
    exe = REPO_ROOT / ".venv" / "bin" / "ansible-playbook"
    env = {**os.environ, "ANSIBLE_CONFIG": str(REPO_ROOT / "ansible" / "ansible.cfg")}
    inv = REPO_ROOT / "artifacts/generated/full/ansible/inventory.yml"
    for n in NAMES:
        r = subprocess.run(  # noqa: S603 (fixed argv)
            [str(exe), "-i", str(inv), "--syntax-check", str(PLAYBOOKS / f"{n}.yml")],
            capture_output=True,
            text=True,
            env=env,
            cwd=REPO_ROOT,
            check=False,
        )
        assert r.returncode == 0, (n, r.stdout[-500:], r.stderr[-500:])
