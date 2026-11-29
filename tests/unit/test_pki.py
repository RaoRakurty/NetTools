"""Lab PKI (real openssl, temporary directory; skipped if openssl is absent)."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from netops360.lab.pki import LabPki, PkiError

pytestmark = [
    pytest.mark.unit,
    pytest.mark.offline,
    pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl not installed"),
]


def _mode(p: Path) -> int:
    return p.stat().st_mode & 0o777


def test_ca_server_client_permissions_and_sans(tmp_path: Path) -> None:
    pki = LabPki(tmp_path / "pki")
    with pytest.raises(PkiError, match="pki init"):
        pki.issue_client("netops360-collector")
    assert pki.init_ca() is True
    assert pki.init_ca() is False  # idempotent
    server = pki.issue_server("leaf3", ["172.30.100.23"])
    client = pki.issue_client("netops360-collector")
    for key in (pki.ca_key, server.key, client.key):
        assert _mode(key) == 0o600
    for d in (pki.root, pki.ca_key.parent, server.key.parent, client.key.parent):
        assert _mode(d) == 0o700
    info = pki.info(server.cert)
    assert "IP Address:172.30.100.23" in info.san and "DNS:leaf3" in info.san
    assert "CN = netops360-collector" in pki.info(client.cert).subject
    assert pki.verify(server.cert) and pki.verify(client.cert)
    assert len(pki.inventory()) == 3


def test_reissue_only_with_force_and_ca_rotation(tmp_path: Path) -> None:
    pki = LabPki(tmp_path / "pki")
    pki.init_ca()
    first = pki.info(pki.issue_server("vm1", ["172.30.99.11"]).cert).fingerprint_sha256
    assert pki.info(pki.issue_server("vm1", ["172.30.99.11"]).cert).fingerprint_sha256 == first
    forced = pki.issue_server("vm1", ["172.30.99.11"], force=True)
    assert pki.info(forced.cert).fingerprint_sha256 != first
    assert pki.init_ca(rotate=True) is True
    assert not pki.verify(forced.cert)  # old leaf no longer chains to the new CA
    assert list((pki.root / "ca").glob("retired-*/ca.key"))


@pytest.mark.parametrize("bad", ["../etc", "UPPER", "a b"])
def test_rejects_unsafe_names(tmp_path: Path, bad: str) -> None:
    pki = LabPki(tmp_path / "pki")
    with pytest.raises(ValueError):
        pki.server(bad)


def test_private_keys_are_never_printed(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pki = LabPki(tmp_path / "pki")
    pki.init_ca()
    pki.issue_client("c1")
    pki.info(pki.client("c1").cert)
    out = capsys.readouterr()
    assert "PRIVATE KEY" not in out.out + out.err
