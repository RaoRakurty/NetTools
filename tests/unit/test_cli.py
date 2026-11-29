"""CLI behaviour and exit codes (typer CliRunner, temp dirs only)."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from netops360.cli.app import EXIT_DRIFT, EXIT_USAGE, EXIT_VIOLATIONS, app

from intent_fixtures import REPO_INTENT

pytestmark = [pytest.mark.unit, pytest.mark.offline]

runner = CliRunner()


def _copy_intent(tmp_path: Path) -> Path:
    target = tmp_path / "intent"
    shutil.copytree(REPO_INTENT, target)
    return target


def test_validate_all_ok() -> None:
    result = runner.invoke(app, ["intent", "validate", "--intent-dir", str(REPO_INTENT)])
    assert result.exit_code == 0, result.output
    assert "environment full" in result.output and "environment minimal" in result.output


def test_validate_reports_every_violation(tmp_path: Path) -> None:
    intent = _copy_intent(tmp_path)
    fabric_path = intent / "fabric.yml"
    fabric = yaml.safe_load(fabric_path.read_text())
    fabric["devices"][1]["mgmt_ipv4"] = "172.30.100.11"  # duplicate mgmt IP
    fabric["devices"][-1]["gateway"] = "192.168.30.99"  # gateway mismatch
    fabric_path.write_text(yaml.safe_dump(fabric))
    result = runner.invoke(app, ["intent", "validate", "--intent-dir", str(intent)])
    assert result.exit_code == EXIT_VIOLATIONS
    assert "DUPLICATE_IP" in result.output and "GATEWAY_MISMATCH" in result.output


def test_unknown_environment_is_usage_error() -> None:
    result = runner.invoke(
        app, ["intent", "validate", "--env", "nope", "--intent-dir", str(REPO_INTENT)]
    )
    assert result.exit_code == EXIT_USAGE


def test_show_summarises_sessions() -> None:
    result = runner.invoke(
        app, ["intent", "show", "--env", "full", "--intent-dir", str(REPO_INTENT)]
    )
    assert result.exit_code == 0, result.output
    assert "BGP sessions (12 device-side views)" in result.output
    assert "Links (9)" in result.output


def test_generate_then_check_then_drift(tmp_path: Path) -> None:
    out = tmp_path / "generated"
    base = ["--intent-dir", str(REPO_INTENT), "--output-dir", str(out)]
    assert runner.invoke(app, ["generate", "--env", "all", *base]).exit_code == 0
    ok = runner.invoke(app, ["generate", "--env", "all", "--check", *base])
    assert ok.exit_code == 0, ok.output
    (out / "minimal" / "validation" / "expectations.json").write_text("{}\n")
    drift = runner.invoke(app, ["generate", "--env", "minimal", "--check", *base])
    assert drift.exit_code == EXIT_DRIFT
    assert "content differs: validation/expectations.json" in drift.output
