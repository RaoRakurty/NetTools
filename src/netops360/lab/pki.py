"""Lab-only PKI for gNMI TLS (``netops pki ...``), built on the ``openssl`` CLI.

Layout under ``secrets/pki/`` (git-ignored; directories 0700, keys 0600)::

    ca/ca.key  ca/ca.crt                       lab root CA (ECDSA P-256, 365 d)
    servers/<name>/server.key  server.crt      gNMI server cert, SAN = IPs + DNS names
    clients/<cn>/client.key    client.crt      gNMI client cert, CN = <cn> (clientAuth)

Keys are never printed, logged or put in evidence; only certificate metadata
(subject, SAN, validity, SHA-256 fingerprint) is reported. No key has a
passphrase (lab only), so no secret ever appears on an openssl command line.

Rotation (documented procedure):
* leaf certs are short-lived (default 90 days). Re-issue with ``--force`` and
  re-install the server cert on the node (``netops telemetry gnmi-tls``), then
  restart gNMI. The client picks the new cert up on its next connection.
* CA rotation: ``netops pki init --rotate-ca`` moves the old CA to
  ``ca/retired-<serial>/`` and creates a new one; every leaf must then be
  re-issued and re-installed (the old CA is no longer trusted by anything).
"""

from __future__ import annotations

import re
import secrets
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from ipaddress import IPv4Address
from pathlib import Path

from netops360.errors import NetOps360Error

DEFAULT_PKI_DIR = Path("secrets/pki")
CA_DAYS = 365
LEAF_DAYS = 90
MIN_REUSE_VALIDITY_S = 7 * 86400  # a reused server cert must outlive the next week
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{0,62}$")
_CN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

OpensslRunner = Callable[[Sequence[str]], tuple[int, str, str]]


class PkiError(NetOps360Error):
    pass


def openssl_runner(argv: Sequence[str]) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(  # noqa: S603 (argument list, no shell)
            list(argv), capture_output=True, text=True, timeout=60, check=False, umask=0o077
        )
    except FileNotFoundError as exc:
        raise PkiError("openssl not found") from exc
    return proc.returncode, proc.stdout, proc.stderr


@dataclass(frozen=True)
class CertInfo:
    path: Path
    subject: str
    issuer: str
    not_after: str
    san: str
    fingerprint_sha256: str


@dataclass(frozen=True)
class LeafPaths:
    key: Path
    cert: Path


class LabPki:
    def __init__(self, root: Path = DEFAULT_PKI_DIR, runner: OpensslRunner = openssl_runner):
        self.root = root
        self._run = runner

    # ------------------------------------------------------------ paths

    @property
    def ca_key(self) -> Path:
        return self.root / "ca" / "ca.key"

    @property
    def ca_cert(self) -> Path:
        return self.root / "ca" / "ca.crt"

    def server(self, name: str) -> LeafPaths:
        if _NAME_RE.fullmatch(name) is None:
            raise ValueError(f"invalid server name {name!r}")
        d = self.root / "servers" / name
        return LeafPaths(d / "server.key", d / "server.crt")

    def client(self, cn: str) -> LeafPaths:
        if _CN_RE.fullmatch(cn) is None:
            raise ValueError(f"invalid client CN {cn!r}")
        d = self.root / "clients" / cn
        return LeafPaths(d / "client.key", d / "client.crt")

    # ------------------------------------------------------------ helpers

    def _private_dir(self, path: Path) -> None:
        """Create ``path`` (inside the PKI root) with every level from the root at 0700."""
        current = self.root
        for part in ("", *path.relative_to(self.root).parts):
            current = current / part
            current.mkdir(parents=True, exist_ok=True)
            current.chmod(0o700)

    def _openssl(self, *args: str) -> str:
        rc, out, err = self._run(["openssl", *args])
        if rc != 0:
            # openssl stderr never contains key material for these commands.
            tail = err.strip().splitlines()[-1:] or ["no stderr"]
            raise PkiError(f"openssl {args[0]} failed (rc={rc}): {tail[0]}")
        return out

    def _genkey(self, path: Path) -> None:
        self._openssl(
            "genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:P-256", "-out", str(path)
        )
        path.chmod(0o600)

    # ------------------------------------------------------------ CA

    def init_ca(self, *, rotate: bool = False, days: int = CA_DAYS) -> bool:
        """Create the CA if absent. Returns True if a new CA was created."""
        if self.ca_cert.exists() and self.ca_key.exists() and not rotate:
            return False
        ca_dir = self.ca_key.parent
        self._private_dir(ca_dir)
        if rotate and self.ca_cert.exists():
            serial = self._openssl("x509", "-in", str(self.ca_cert), "-noout", "-serial").strip()
            retired = ca_dir / f"retired-{serial.partition('=')[2] or 'unknown'}"
            retired.mkdir(mode=0o700, exist_ok=True)
            for p in (self.ca_key, self.ca_cert):
                if p.exists():
                    shutil.move(str(p), retired / p.name)
        self._genkey(self.ca_key)
        self._openssl(
            "req", "-x509", "-new", "-key", str(self.ca_key), "-sha256",
            "-days", str(days), "-subj", "/O=NetOps360 Lab/CN=NetOps360 Lab CA",
            "-set_serial", f"0x{secrets.token_hex(16)}",
            "-addext", "basicConstraints=critical,CA:TRUE,pathlen:0",
            "-addext", "keyUsage=critical,keyCertSign,cRLSign",
            "-addext", "subjectKeyIdentifier=hash",
            "-out", str(self.ca_cert),
        )  # fmt: skip
        self.ca_cert.chmod(0o644)
        return True

    def _require_ca(self) -> None:
        if not (self.ca_cert.exists() and self.ca_key.exists()):
            raise PkiError(f"no lab CA under {self.root}; run 'netops pki init' first")

    def _issue(self, paths: LeafPaths, cn: str, extensions: str, days: int, force: bool) -> bool:
        self._require_ca()
        if paths.cert.exists() and paths.key.exists() and not force:
            return False
        self._private_dir(paths.key.parent)
        self._genkey(paths.key)
        with tempfile.TemporaryDirectory(prefix="netops360-pki-") as tmp:
            csr = Path(tmp) / "leaf.csr"
            ext = Path(tmp) / "leaf.ext"
            ext.write_text(extensions, encoding="utf-8")
            self._openssl(
                "req", "-new", "-key", str(paths.key), "-subj", f"/O=NetOps360 Lab/CN={cn}",
                "-out", str(csr),
            )  # fmt: skip
            self._openssl(
                "x509", "-req", "-in", str(csr), "-CA", str(self.ca_cert),
                "-CAkey", str(self.ca_key), "-set_serial", f"0x{secrets.token_hex(16)}",
                "-days", str(days), "-sha256", "-extfile", str(ext), "-out", str(paths.cert),
            )  # fmt: skip
        paths.cert.chmod(0o644)
        return True

    def issue_server(
        self,
        name: str,
        ips: Sequence[str],
        dns: Sequence[str] = (),
        *,
        days: int = LEAF_DAYS,
        force: bool = False,
    ) -> LeafPaths:
        paths = self.server(name)
        sans = [f"IP:{IPv4Address(ip)}" for ip in ips]
        for d in [name, *dns]:
            if _NAME_RE.fullmatch(d) is None:
                raise ValueError(f"invalid DNS SAN {d!r}")
            sans.append(f"DNS:{d}")
        ext = (
            "basicConstraints=critical,CA:FALSE\n"
            "keyUsage=critical,digitalSignature,keyAgreement\n"
            "extendedKeyUsage=serverAuth\n"
            f"subjectAltName={','.join(dict.fromkeys(sans))}\n"
        )
        self._issue(paths, name, ext, days, force)
        return paths

    def issue_client(self, cn: str, *, days: int = LEAF_DAYS, force: bool = False) -> LeafPaths:
        paths = self.client(cn)
        ext = (
            "basicConstraints=critical,CA:FALSE\n"
            "keyUsage=critical,digitalSignature,keyAgreement\n"
            "extendedKeyUsage=clientAuth\n"
        )
        self._issue(paths, cn, ext, days, force)
        return paths

    # ------------------------------------------------------------ inspection

    def info(self, cert: Path) -> CertInfo:
        out = self._openssl(
            "x509", "-in", str(cert), "-noout", "-subject", "-issuer", "-enddate",
            "-fingerprint", "-sha256", "-ext", "subjectAltName",
        )  # fmt: skip
        fields: dict[str, str] = {}
        san = ""
        lines = out.splitlines()
        for i, line in enumerate(lines):
            key, sep, value = line.partition("=")
            if sep and key in ("subject", "issuer", "notAfter"):
                fields[key] = value.strip()
            elif "Fingerprint=" in line:
                fields["fp"] = line.split("=", 1)[1].strip()
            elif "Subject Alternative Name" in line and i + 1 < len(lines):
                san = lines[i + 1].strip()
        return CertInfo(
            cert,
            fields.get("subject", ""),
            fields.get("issuer", ""),
            fields.get("notAfter", ""),
            san,
            fields.get("fp", ""),
        )

    def verify(self, cert: Path) -> bool:
        rc, _out, _err = self._run(["openssl", "verify", "-CAfile", str(self.ca_cert), str(cert)])
        return rc == 0

    def inventory(self) -> list[Path]:
        if not self.root.exists():
            return []
        return sorted(p for p in self.root.rglob("*.crt") if "retired-" not in str(p))

    # ------------------------------------------------------------ reuse checks

    def server_cert_problem(  # noqa: PLR0911 (one return per reuse criterion)
        self, name: str, ip: str, *, min_valid_s: int = MIN_REUSE_VALIDITY_S
    ) -> str | None:
        """Why the existing server cert/key for ``name`` cannot be reused for ``ip``
        (None = reusable): both files present, chains to the current CA, valid for at
        least ``min_valid_s`` more, SAN has ``IP:<ip>`` and ``DNS:<name>``, and the key
        matches the certificate (public keys compared; the private key is never output).
        """
        paths = self.server(name)
        if not (paths.cert.exists() and paths.key.exists()):
            return "no server certificate/key"
        if not self.ca_cert.exists():
            return f"no lab CA certificate {self.ca_cert}"
        if not self.verify(paths.cert):
            return "does not chain to the current lab CA"
        rc, _out, _err = self._run(
            ["openssl", "x509", "-in", str(paths.cert), "-noout", "-checkend", str(min_valid_s)]
        )
        if rc != 0:
            return f"expires within {min_valid_s}s (or already expired)"
        sans = {s.strip() for s in self.info(paths.cert).san.split(",")}
        missing = {f"IP Address:{IPv4Address(ip)}", f"DNS:{name}"} - sans
        if missing:
            return f"SAN lacks {', '.join(sorted(missing))}"
        cert_pub = self._openssl("x509", "-in", str(paths.cert), "-noout", "-pubkey")
        key_pub = self._openssl("pkey", "-in", str(paths.key), "-pubout")
        if cert_pub.strip() != key_pub.strip():
            return "private key does not match the certificate"
        return None

    def ensure_server(self, name: str, ip: str) -> tuple[LeafPaths, str]:
        """Reuse a valid server cert for ``name``/``ip``, else issue one exactly like
        ``netops pki server --name NAME --ip IP`` (replacing an unusable one).
        Returns the paths and what was done (``reused`` / ``issued: <reason>``)."""
        problem = self.server_cert_problem(name, ip)
        if problem is None:
            return self.server(name), "reused"
        paths = self.issue_server(name, [ip], force=True)
        return paths, f"issued: {problem}"
