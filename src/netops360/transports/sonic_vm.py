"""Command variants for ``sonic-vm`` nodes: canonical (sonic-vs) argv -> full-image argv.

Every SONiC read and write in netops360 is written once, in the form OBSERVED on
docker-sonic-vs (one container: ``supervisorctl``, ``config`` as root, FRR files
under ``/etc/frr``). On the full SONiC VM image the same operation lives
elsewhere. :class:`SonicVmTransport` wraps the node's SSH transport and rewrites
each canonical argv into the variant OBSERVED on sonic-vm 202511 build 1290417
(``artifacts/evidence/full-gnmi-2026-11-29/``), so callers (bootstrap, change
executor, rollback, fault scenarios, exporter) and the write fencing above them
keep seeing one canonical command language:

==========================================  ================================================
canonical (sonic-vs)                        sonic-vm (SSH as ``admin``: sudo, docker, redis)
==========================================  ================================================
``supervisorctl status``                    ``docker exec <c> supervisorctl status`` for c in
                                            database, swss, syncd, bgp (program ``redis`` is
                                            reported as ``redis-server``, its sonic-vs name)
``supervisorctl <verb> <program>``          ``docker exec <container> supervisorctl ...``
``config ...``                              ``sudo -n config ...`` (root required)
``systemctl ...``                           ``sudo -n systemctl ...``
``vtysh -f <staged file>``                  copy the file into the bgp container (``docker
                                            exec -i bgp sh -c 'cat > f'``; ``docker cp``
                                            cannot write into its tmpfs /tmp),
                                            ``vtysh -f`` it there, remove it (the host
                                            ``vtysh`` wraps ``docker exec -i bgp vtysh``, so a
                                            host path is invisible to it; ``-f /dev/stdin``
                                            is NOT usable: with integrated config vtysh forks
                                            one reader per daemon and only the first gets it)
``cat /etc/frr/frr.conf``                   ``docker exec bgp cat /etc/frr/frr.conf``
                                            (host ``/etc/sonic/frr`` is 0750 uid 300)
``cat /usr/share/sonic/hwsku/lanemap.ini``  ``docker exec swss cat ...`` (container mount)
``sha256sum <config_db.json> <frr.conf>``   host sha256sum + ``docker exec bgp sha256sum``
==========================================  ================================================

Unchanged (OBSERVED working as ``admin``): ``vtysh -c`` (host wrapper),
``redis-cli -n`` (admin is in group ``redis``), ``sonic-cfggen -d``, ``ip -j``,
``ps``, ``cat`` of other files, ``tee``/``mkdir`` under the staging directory.

Scripts passed to ``sh -c`` are fixed strings; variable parts (a staging path) are
positional parameters, never interpolated.
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Sequence
from dataclasses import replace

from netops360.errors import CommandError
from netops360.transports.base import (
    DEFAULT_TIMEOUT_S,
    CommandResult,
    Transport,
    TransportCapabilities,
    TransportIdentity,
    validate_staging_path,
)

PLATFORM = "sonic-vm"
SAVED_FRR_CONF = "/etc/frr/frr.conf"
SAVED_CONFIG_DB = "/etc/sonic/config_db.json"
LANEMAP_FILE = "/usr/share/sonic/hwsku/lanemap.ini"
SERVICE_CONTAINERS = ("database", "swss", "syncd", "bgp")
# supervisord program -> container (only programs netops360 ever starts/stops).
PROGRAM_CONTAINER = {
    "bgpcfgd": "bgp",
    "bgpd": "bgp",
    "zebra": "bgp",
    "staticd": "bgp",
    "fpmsyncd": "bgp",
}
# Program names that differ from docker-sonic-vs (database container: "redis").
PROGRAM_ALIASES = {"redis": "redis-server"}

# supervisorctl exits 3 when some program is not RUNNING; a container that is not
# running (docker exec rc 1) contributes no lines, so its programs read as ABSENT.
SERVICES_SCRIPT = (
    'rc=0; for c in "$@"; do docker exec "$c" supervisorctl status </dev/null; r=$?; '
    'if [ "$r" -eq 3 ]; then rc=3; elif [ "$r" -ne 0 ] && [ "$r" -ne 1 ]; then rc=$r; fi; '
    "done; exit $rc"
)
VTYSH_FILE_SCRIPT = (
    'f="/tmp/$(basename "$1")"; '
    'docker exec -i bgp sh -c \'cat > "$1"\' sh "$f" < "$1" || exit 2; '
    'vtysh -f "$f" </dev/null; rc=$?; docker exec bgp rm -f "$f" </dev/null; exit $rc'
)
DIGEST_SCRIPT = (
    'sha256sum "$1" && docker exec bgp sha256sum "$2" </dev/null'  # host file, then bgp file
)
# Read-only fixed scripts (the fencing classifier treats them as reads).
READ_ONLY_SCRIPTS = frozenset({SERVICES_SCRIPT, DIGEST_SCRIPT})

_BATCH_MARK = "@@NETOPS360-BATCH@@"
_BATCH_RE = re.compile(rf"\n{_BATCH_MARK} (\d+) (\d+)\n")


def _alias_supervisor_output(text: str) -> str:
    out = []
    for line in text.splitlines(keepends=True):
        name, sep, rest = line.partition(" ")
        alias = PROGRAM_ALIASES.get(name) if sep else None
        out.append(f"{alias} {rest.lstrip(' ')}" if alias else line)
    return "".join(out)


# Canonical argv -> sonic-vm argv for whole fixed commands.
_FIXED = {
    ("cat", SAVED_FRR_CONF): ["docker", "exec", "bgp", "cat", SAVED_FRR_CONF],
    ("cat", LANEMAP_FILE): ["docker", "exec", "swss", "cat", LANEMAP_FILE],
    ("sha256sum", SAVED_CONFIG_DB, SAVED_FRR_CONF): [
        "sh", "-c", DIGEST_SCRIPT, "sh", SAVED_CONFIG_DB, SAVED_FRR_CONF,
    ],
    ("supervisorctl", "status"): ["sh", "-c", SERVICES_SCRIPT, "sh", *SERVICE_CONTAINERS],
}  # fmt: skip


def translate(argv: Sequence[str]) -> list[str]:
    """Canonical argv -> sonic-vm argv (see the module table)."""
    args = [str(a) for a in argv]
    if not args:
        raise ValueError("empty argv")
    fixed = _FIXED.get(tuple(args))
    if fixed is not None:
        return list(fixed)
    prog, rest = args[0], args[1:]
    out = args
    if prog == "supervisorctl":
        if len(rest) != 2 or rest[1] not in PROGRAM_CONTAINER:
            raise CommandError(f"sonic-vm: no container mapping for supervisorctl {rest}")
        out = ["docker", "exec", PROGRAM_CONTAINER[rest[1]], "supervisorctl", *rest]
    elif prog in ("config", "systemctl"):
        out = ["sudo", "-n", *args]
    elif prog == "vtysh" and len(rest) == 2 and rest[0] == "-f":
        out = ["sh", "-c", VTYSH_FILE_SCRIPT, "sh", validate_staging_path(rest[1])]
    return out


def _postprocess(canonical: Sequence[str], result: CommandResult) -> CommandResult:
    if list(canonical) == ["supervisorctl", "status"]:
        return replace(result, stdout=_alias_supervisor_output(result.stdout))
    return result


class SonicVmTransport:
    """Canonical-command adapter over a sonic-vm node's (SSH) transport.

    ``run`` returns a :class:`CommandResult` whose ``argv`` is the command that was
    actually executed (so evidence shows the real sonic-vm command line).
    """

    def __init__(self, inner: Transport) -> None:
        self._inner = inner
        caps = inner.capabilities
        self._capabilities = TransportCapabilities(
            stdin=caps.stdin,
            platform=PLATFORM,
            notes=(*caps.notes, "command-variants=sonic-vm", "batch-reads"),
        )

    @property
    def identity(self) -> TransportIdentity:
        return self._inner.identity

    @property
    def capabilities(self) -> TransportCapabilities:
        return self._capabilities

    def run(
        self, argv: Sequence[str], *, stdin: str | None = None, timeout: float = DEFAULT_TIMEOUT_S
    ) -> CommandResult:
        return _postprocess(argv, self._inner.run(translate(argv), stdin=stdin, timeout=timeout))

    def run_batch(
        self,
        commands: Sequence[Sequence[str]],
        *,
        stdin_index: int | None = None,
        stdin: str | None = None,
        timeout: float = DEFAULT_TIMEOUT_S,
    ) -> list[CommandResult]:
        """Run several READ commands in ONE remote exec; one result per command.

        At most one command (``stdin_index``) reads ``stdin``; every other command
        gets ``/dev/null``. Each command's stdout is framed by a marker carrying its
        exit status. Stderr is shared (returned on every result).
        """
        if not commands:
            return []
        parts = []
        for i, argv in enumerate(commands):
            words = translate(argv)  # every word is shell-quoted by shlex.join below
            redirect = "" if i == stdin_index else " </dev/null"
            parts.append(f'{shlex.join(words)}{redirect}; printf "\\n{_BATCH_MARK} {i} %d\\n" $?')
        script = "\n".join(parts) + "\n"
        res = self._inner.run(["sh", "-c", script], stdin=stdin, timeout=timeout)
        return [_postprocess(commands[i], r) for i, r in enumerate(split_batch(res, len(commands)))]


def split_batch(res: CommandResult, count: int) -> list[CommandResult]:
    """Split a framed batch output into per-command results (fails on any gap)."""
    text = res.stdout
    out: list[CommandResult] = []
    pos = 0
    for m in _BATCH_RE.finditer(text):
        idx, rc = int(m.group(1)), int(m.group(2))
        if idx != len(out):
            raise CommandError(f"sonic-vm batch: marker {idx} out of order")
        out.append(
            CommandResult((f"batch[{idx}]",), rc, text[pos : m.start()], res.stderr, res.duration_s)
        )
        pos = m.end()
    if len(out) != count:
        raise CommandError(
            f"sonic-vm batch: {len(out)}/{count} sections (rc={res.returncode}): "
            f"{res.stderr.strip()[-200:]}"
        )
    return out
