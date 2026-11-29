"""API token administration (hardening gap 6): list shows metadata only (never hashes
or tokens); revoke removes the entry atomically, is audited, and the running
verifier refuses the token at its next request."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from netops360.api.auth import (
    TokenFileError,
    TokenVerifier,
    create_token,
    hash_token,
    list_tokens,
    revoke_token,
)
from netops360.cli import change as change_cli
from netops360.cli.app import app
from netops360.config import Settings
from netops360.jobs.store import JobStore

from job_fixtures import settings_for

pytestmark = [pytest.mark.unit, pytest.mark.offline]

runner = CliRunner()


def test_list_never_exposes_hashes(tmp_path: Path) -> None:
    path = tmp_path / "tokens.json"
    tok1, e1 = create_token(path, "alice", ["viewer"])
    tok2, _ = create_token(path, "am", ["alert-ingest"])
    rows = list_tokens(path)
    assert [r["identity"] for r in rows] == ["alice", "am"]
    assert set(rows[0]) == {"id", "identity", "roles", "created_at"}
    blob = json.dumps(rows)
    for tok in (tok1, tok2):
        assert tok not in blob and hash_token(tok) not in blob
    assert rows[0]["id"] == e1["id"]


def test_revoke_takes_effect_on_next_request(tmp_path: Path) -> None:
    path = tmp_path / "tokens.json"
    tok, entry = create_token(path, "alice", ["viewer"])
    keep, _ = create_token(path, "bob", ["viewer"])
    verifier = TokenVerifier(path)
    assert verifier.verify(tok) is not None
    gone = revoke_token(path, entry["id"])
    assert gone == {k: entry[k] for k in ("id", "identity", "roles", "created_at")}
    assert verifier.verify(tok) is None  # reloaded although written in the same instant
    assert verifier.verify(keep) is not None
    assert oct(path.stat().st_mode)[-3:] == "600"
    with pytest.raises(TokenFileError, match="no token"):
        revoke_token(path, entry["id"])
    with pytest.raises(TokenFileError, match="invalid token id"):
        revoke_token(path, "../x")


def _patch(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Settings:
    settings = settings_for(tmp_path)
    monkeypatch.setattr(change_cli, "settings_for", lambda profile: settings)
    import netops360.cli.api as api_cli

    monkeypatch.setattr(api_cli, "settings_for", lambda profile: settings)
    return settings


def test_cli_list_and_revoke(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("netops360.cli.change.os_user", lambda: "ops")  # CLI identity = OS user
    settings = _patch(monkeypatch, tmp_path)
    tf = tmp_path / "tokens.json"
    tok, entry = create_token(tf, "alice", ["viewer", "operator"])
    r = runner.invoke(app, ["api", "token", "list", "--token-file", str(tf)])
    assert r.exit_code == 0, r.output
    assert entry["id"] in r.output and "alice" in r.output and "operator,viewer" in r.output
    assert tok not in r.output and hash_token(tok) not in r.output
    r = runner.invoke(app, ["api", "token", "list", "--token-file", str(tf), "--json"])
    assert json.loads(r.output)[0]["identity"] == "alice"
    r = runner.invoke(
        app, ["api", "token", "revoke", entry["id"], "--token-file", str(tf), "--actor", "ops"]
    )
    assert r.exit_code == 0, r.output
    assert f"revoked token {entry['id']}" in r.output
    assert list_tokens(tf) == []
    ev = JobStore(settings.db).audit_events(entry["id"])
    assert ev and ev[0]["action"] == "api.token.revoke" and ev[0]["actor"] == "ops"
    assert hash_token(tok) not in json.dumps(ev)
    r = runner.invoke(app, ["api", "token", "revoke", entry["id"], "--token-file", str(tf)])
    assert r.exit_code == 2
