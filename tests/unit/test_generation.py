"""Deterministic generation, manifest integrity and --check drift detection."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from netops360.inventory.loader import intent_digest, load_and_validate, parse_intent
from netops360.rendering.generator import (
    MANIFEST,
    diff_against_disk,
    render_environment,
    write_environment,
)
from netops360.rendering.serialize import sha256_hex

from intent_fixtures import FIXTURE_INTENT_YAML, REPO_INTENT

pytestmark = [pytest.mark.unit, pytest.mark.offline]


@pytest.mark.parametrize("env", ["minimal", "full"])
def test_generate_twice_yields_identical_manifest(tmp_path: Path, env: str) -> None:
    """Golden determinism test: two independent generations are byte-identical."""
    first, second = tmp_path / "one", tmp_path / "two"
    write_environment(render_environment(load_and_validate(REPO_INTENT), env), first)
    write_environment(render_environment(load_and_validate(REPO_INTENT), env), second)
    assert (first / MANIFEST).read_bytes() == (second / MANIFEST).read_bytes()
    one = sorted(p.relative_to(first) for p in first.rglob("*") if p.is_file())
    two = sorted(p.relative_to(second) for p in second.rglob("*") if p.is_file())
    assert one == two
    for rel in one:
        assert (first / rel).read_bytes() == (second / rel).read_bytes(), rel


def test_manifest_lists_every_artifact_with_correct_hash(tmp_path: Path) -> None:
    out = tmp_path / "full"
    write_environment(render_environment(load_and_validate(REPO_INTENT), "full"), out)
    manifest = json.loads((out / MANIFEST).read_text())
    assert manifest["environment"] == "full"
    assert manifest["schema_version"] == 1
    assert len(manifest["intent_sha256"]) == 64
    paths = [a["path"] for a in manifest["artifacts"]]
    assert paths == sorted(paths)
    on_disk = sorted(
        p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file() and p.name != MANIFEST
    )
    assert paths == on_disk
    for art in manifest["artifacts"]:
        assert sha256_hex((out / art["path"]).read_bytes()) == art["sha256"]


def test_outputs_are_canonical_text(tmp_path: Path) -> None:
    files = render_environment(load_and_validate(REPO_INTENT), "minimal")
    for path, data in files.items():
        assert data.endswith(b"\n"), path
        assert b"\r" not in data, path
        if path.endswith(".json"):
            parsed: Any = json.loads(data)
            assert data == (json.dumps(parsed, sort_keys=True, indent=2) + "\n").encode()


def test_check_detects_drift_and_stale_files(tmp_path: Path) -> None:
    files = render_environment(load_and_validate(REPO_INTENT), "minimal")
    out = tmp_path / "minimal"
    write_environment(files, out)
    assert diff_against_disk(files, out) == []
    (out / "model" / "leaf1.json").write_text("{}\n")
    (out / "stray.txt").write_text("hand-edited\n")
    problems = diff_against_disk(files, out)
    assert "content differs: model/leaf1.json" in problems
    assert "unexpected file on disk: stray.txt" in problems


def test_write_removes_stale_artifacts(tmp_path: Path) -> None:
    files = render_environment(load_and_validate(REPO_INTENT), "minimal")
    out = tmp_path / "minimal"
    out.mkdir()
    (out / "old.txt").write_text("stale\n")
    write_environment(files, out)
    assert not (out / "old.txt").exists()
    assert diff_against_disk(files, out) == []
    assert [p.name for p in tmp_path.iterdir()] == ["minimal"]  # no staging leftovers


def test_intent_digest_ignores_formatting_comments_and_key_order() -> None:
    raw = yaml.safe_load(FIXTURE_INTENT_YAML)
    reordered = yaml.safe_load(
        "# a comment that must not change the digest\n"
        + yaml.safe_dump(raw, sort_keys=True, default_flow_style=True)
    )
    assert intent_digest(parse_intent(raw)) == intent_digest(parse_intent(reordered))


def test_intent_digest_changes_with_content() -> None:
    raw = yaml.safe_load(FIXTURE_INTENT_YAML)
    before = intent_digest(parse_intent(raw))
    raw["telemetry"]["polling"]["scrape_interval_seconds"] = 30
    assert intent_digest(parse_intent(raw)) != before
