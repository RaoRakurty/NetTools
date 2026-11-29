"""Hardening gap 9: consistent profile/env defaults in the Makefile and help text on
list commands; hardening defect 2: one consistent evidence line, parsed by the demo."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from netops360.cli.app import app

pytestmark = [pytest.mark.unit, pytest.mark.offline]
REPO = Path(__file__).resolve().parents[2]
needs_make = pytest.mark.skipif(shutil.which("make") is None, reason="make not installed")


def _make(*args: str, **env: str) -> subprocess.CompletedProcess[str]:
    base = {k: v for k, v in os.environ.items() if k not in ("LAB_ENV", "PROFILE", "PLAN_ENV")}
    return subprocess.run(  # noqa: S603 (fixed argv)
        ["make", "--no-print-directory", "-n", *args],  # noqa: S607
        cwd=REPO,
        env=base | env,
        capture_output=True,
        text=True,
        check=False,
    )


@needs_make
def test_plan_passes_profile_and_live_targets_default_to_full() -> None:
    out = _make("plan", "lab-status", "lab-health", "snapshot").stdout
    assert "netops plan --env full --target all --profile lab" in out
    assert "netops lab status --env full" in out and "netops lab health --env full" in out
    assert "netops snapshot create --env full --profile lab" in out
    assert "--profile ops" in _make("plan", PROFILE="ops").stdout


@needs_make
@pytest.mark.parametrize("target", ["lab-down", "validate"])
def test_destructive_targets_need_explicit_lab_env(target: str) -> None:
    r = _make(target)
    assert r.returncode != 0 and "set LAB_ENV=minimal|full explicitly" in r.stderr
    assert "--env minimal" in _make(target, "LAB_ENV=minimal").stdout
    assert "--env full" in _make(target, LAB_ENV="full").stdout  # from the environment


@pytest.mark.parametrize(
    "argv",
    [
        ["plans", "list"],
        ["jobs", "list"],
        ["maintenance", "list"],
        ["maintenance", "end"],
        ["locks", "list"],
        ["incidents", "ack"],
        ["incidents", "close"],
        ["api", "token", "list"],
        ["api", "token", "revoke"],
    ],
)
def test_list_commands_have_help(argv: list[str]) -> None:
    r = CliRunner().invoke(app, [*argv, "--help"])
    assert r.exit_code == 0, r.output
    body = r.output.split("Options", 1)[0]
    words = [w for w in body.replace("\n", " ").split() if w.isalpha()]
    assert len(words) >= 6, f"{argv}: no help text:\n{r.output}"


def test_demo_collects_every_evidence_line_form(tmp_path: Path) -> None:
    out = tmp_path / "last.out"
    out.write_text(
        "evidence bundle: artifacts/evidence/A (status passed)\n"
        "  evidence bundle: artifacts/evidence/B\n"
        "  evidence: artifacts/evidence/C\n"
        "OK: gNMI TLS on leaf3; evidence bundle: artifacts/evidence/D\n"
        '  closure evidence: {"job_evidence": "x"}\n'
        "evidence bundle artifacts/evidence/E verified OK\n"
    )
    script = (REPO / "scripts/demo.sh").read_text()
    start = script.index("collect_bundles() {")
    func = script[start : script.index("\n}\n", start) + 3]
    r = subprocess.run(  # noqa: S603
        ["bash", "-c", f'{func}\ncollect_bundles "$1"', "_", str(out)],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
    )
    assert r.stdout.split() == [f"artifacts/evidence/{x}" for x in "ABCD"]


def test_jobs_show_prints_evidence_bundle_line() -> None:
    src = (REPO / "src/netops360/cli/change.py").read_text()
    assert 'typer.echo(f"  evidence bundle: {job.evidence_path}")' in src
    assert 'f"  evidence: ' not in src


def test_live_tests_accept_full_topology_variants(monkeypatch: pytest.MonkeyPatch) -> None:
    from lab_env import full_topology_env

    for value, want in (("full", "full"), ("full-gnmi", "full-gnmi"), ("minimal", "full")):
        monkeypatch.setenv("NETOPS360_LAB_ENV", value)
        assert full_topology_env() == want
    monkeypatch.delenv("NETOPS360_LAB_ENV")
    assert full_topology_env() == "full"
