"""Exploratory Slice F probe runner (NOT product code).

Runs read-only (unless stated) commands on the standalone sonic-vm probe node over
system ssh (BatchMode, key auth, project known_hosts) and writes
``<name>.txt`` with every command, its output and rc. All output passes through
netops360.evidence.redact before it is written.

Usage: uv run python artifacts/evidence/probe-gnmi-2026-11-29/probe.py NAME 'cmd1' 'cmd2' ...
Env:   PROBE_HOST (default 172.30.99.11), PROBE_KEY (optional identity file)
"""

from __future__ import annotations

import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

from netops360.evidence.redact import redact

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
HOST = os.environ.get("PROBE_HOST", "172.30.99.11")


def ssh_argv(command: str) -> list[str]:
    argv = [
        "ssh",
        "-o", "BatchMode=yes",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", f"UserKnownHostsFile={REPO / 'tmp/ssh/known_hosts'}",
        "-o", "ConnectTimeout=10",
        "-o", "LogLevel=ERROR",
    ]
    key = os.environ.get("PROBE_KEY")
    if key:
        argv += ["-o", "IdentitiesOnly=yes", "-i", key]
    return [*argv, f"admin@{HOST}", command]


def main() -> int:
    name, commands = sys.argv[1], sys.argv[2:]
    lines = [f"# probe {name} host={HOST} utc={datetime.now(UTC):%Y-%m-%dT%H:%M:%SZ}"]
    worst = 0
    for cmd in commands:
        proc = subprocess.run(ssh_argv(cmd), capture_output=True, text=True, timeout=180, check=False)
        lines += [f"$ {cmd}", proc.stdout.rstrip(), proc.stderr.rstrip(), f"[rc={proc.returncode}]", ""]
        worst = max(worst, proc.returncode)
    text = redact("\n".join(line for line in lines if line is not None) + "\n")
    (HERE / f"{name}.txt").write_text(text)
    sys.stdout.write(text)
    return 0 if worst == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
