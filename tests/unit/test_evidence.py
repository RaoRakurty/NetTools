"""Evidence bundles: write, verify, tamper detection, redaction."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from netops360.cli.app import app
from netops360.errors import EvidenceError
from netops360.evidence.bundle import EvidenceRecorder, verify_bundle
from netops360.evidence.redact import REDACTED, redact, redact_argv
from netops360.transports.base import CommandResult, TransportIdentity

pytestmark = [pytest.mark.unit, pytest.mark.offline]


def _fixed_clock() -> datetime:
    return datetime(2026, 11, 29, 5, 0, 0, tzinfo=UTC)


def _git(_: Path) -> dict[str, Any]:
    return {"revision": "abc123", "dirty": True}


def _bundle(tmp_path: Path) -> Path:
    rec = EvidenceRecorder(
        tmp_path,
        environment="minimal",
        operation="test",
        clock=_fixed_clock,
        run_id="r1",
        git=_git,
    )
    ident = TransportIdentity("mock", "leaf1", "mock-leaf1")
    rec.record_command(ident, CommandResult(("cat", "/etc/x"), 0, "password hunter2\n", ""))
    rec.snapshot("pre", "leaf1", "frr.running.conf", "router bgp 65001\n")
    rec.snapshot("post", "leaf1", "state.json", {"a": 1})
    rec.result("bgp-established", True, "leaf1", peers=1)
    rec.limitation("virtual switch: no ASIC hashing claims")
    rec.set("intent_sha256", "0" * 64)
    return rec.finalize("passed")


def test_bundle_layout_and_verify_ok(tmp_path: Path) -> None:
    b = _bundle(tmp_path)
    assert b.name == "20261129T050000Z-r1"
    assert verify_bundle(b) == []
    manifest = json.loads((b / "manifest.json").read_text())
    assert manifest["status"] == "passed" and manifest["platform"] == "sonic-vs"
    assert manifest["git"] == {"revision": "abc123", "dirty": True}
    assert manifest["started_utc"] == "2026-11-29T05:00:00Z"
    assert manifest["operations"] == [
        {"seq": 1, "device": "leaf1", "argv": ["cat", "/etc/x"], "rc": 0}
    ]
    assert "virtual switch: no ASIC hashing claims" in manifest["limitations"]
    paths = {f["path"] for f in manifest["files"]}
    assert paths == {
        "operations.jsonl",
        "results.json",
        "snapshots/pre/leaf1/frr.running.conf",
        "snapshots/post/leaf1/state.json",
    }
    ops = (b / "operations.jsonl").read_text()
    assert "hunter2" not in ops and REDACTED in ops
    assert not list(tmp_path.glob(".*staging*"))


def test_tampered_file_fails_verification(tmp_path: Path) -> None:
    b = _bundle(tmp_path)
    (b / "results.json").write_text('{"checks": [], "steps": []}\n')
    assert verify_bundle(b) == ["hash mismatch: results.json"]


def test_missing_and_unlisted_files_fail(tmp_path: Path) -> None:
    b = _bundle(tmp_path)
    (b / "snapshots/post/leaf1/state.json").unlink()
    (b / "extra.txt").write_text("x")
    problems = verify_bundle(b)
    assert "missing file: snapshots/post/leaf1/state.json" in problems
    assert "unlisted file: extra.txt" in problems


def test_manifest_problems(tmp_path: Path) -> None:
    assert verify_bundle(tmp_path) == [f"manifest.json missing in {tmp_path}"]
    (tmp_path / "manifest.json").write_text("{not json")
    assert "not valid JSON" in verify_bundle(tmp_path)[0]
    (tmp_path / "manifest.json").write_text(
        json.dumps({"bundle_version": 1, "files": [{"path": "../x", "sha256": "0"}]})
    )
    problems = verify_bundle(tmp_path)
    assert "unsafe path in manifest: '../x'" in problems
    assert "manifest lacks key 'run_id'" in problems


def test_cli_verify_exit_codes(tmp_path: Path) -> None:
    b = _bundle(tmp_path)
    runner = CliRunner()
    ok = runner.invoke(app, ["evidence", "verify", str(b)])
    assert ok.exit_code == 0 and "verified OK" in ok.output
    (b / "operations.jsonl").write_text("tampered\n")
    bad = runner.invoke(app, ["evidence", "verify", str(b)])
    assert bad.exit_code == 1 and "hash mismatch: operations.jsonl" in bad.output


def test_unsafe_snapshot_names_rejected(tmp_path: Path) -> None:
    rec = EvidenceRecorder(tmp_path, environment="m", operation="t", git=_git)
    with pytest.raises(EvidenceError):
        rec.snapshot("pre", "../leaf1", "x", "y")


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ("neighbor 10.0.0.1 password s3cr3t", "s3cr3t"),
        ("password=hunter2 other", "hunter2"),
        ('{"token": "abc.def"}', "abc.def"),
        ("Authorization: Bearer eyJhbGci", "eyJhbGci"),
        ("api_key: K-123", "K-123"),
        ("snmp-server community public", "public"),
        (
            "-----BEGIN OPENSSH PRIVATE KEY-----\nAAAAB3\n-----END OPENSSH PRIVATE KEY-----",
            "AAAAB3",
        ),
        ("enable secret 5 $1$abc", "$1$abc"),
    ],
)
def test_redact(text: str, secret: str) -> None:
    out = redact(text)
    assert secret not in out and REDACTED in out


def test_redact_leaves_normal_output_alone() -> None:
    text = "neighbor 10.0.0.0 remote-as 65000\nsecure_boot_image: 'no'\n"
    assert redact(text) == text


def test_redact_argv() -> None:
    assert redact_argv(["tool", "--password", "x", "plain"]) == [
        "tool",
        "--password",
        REDACTED,
        "plain",
    ]
