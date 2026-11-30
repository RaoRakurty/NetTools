"""Read-only host readiness checks (``make doctor`` / ``netops doctor``).

Stdlib-only and Python >= 3.10 compatible on purpose, so ``make doctor`` can run
with the system interpreter before ``make setup`` has created the venv.
Never mutates anything: it only runs ``--version``-style commands (argument
lists, no shell) and reads /proc and filesystem statistics.

Thresholds are project heuristics for this 4-core / 31 GiB lab host
(docs/environment.md), not vendor requirements.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

OK, WARN, MISSING, SKIPPED = "OK", "WARN", "MISSING", "SKIPPED"

MIN_AVAILABLE_RAM_GIB = 8.0
MIN_FREE_DISK_GIB = 20.0

Runner = Callable[[Sequence[str]], str]
Which = Callable[[str], "str | None"]


@dataclass(frozen=True)
class Check:
    name: str
    status: str
    detail: str


def default_runner(argv: Sequence[str]) -> str:
    env = dict(os.environ)
    env["CLAB_VERSION_CHECK"] = "disable"  # never let containerlab phone home
    proc = subprocess.run(  # noqa: S603 (fixed argv list, no shell)
        list(argv), capture_output=True, text=True, timeout=15, check=False, env=env
    )
    out = (proc.stdout or proc.stderr).strip()
    if proc.returncode != 0:
        raise RuntimeError(out or f"exit {proc.returncode}")
    return out


def find_uv(which: Which) -> str | None:
    found = which("uv")
    if found:
        return found
    fallback = Path.home() / ".local" / "bin" / "uv"
    return str(fallback) if fallback.is_file() else None


def _tool(name: str, binary: str | None, argv_tail: Sequence[str], run: Runner) -> Check:
    if binary is None:
        return Check(name, MISSING, "not found on PATH")
    try:
        lines = run([binary, *argv_tail]).splitlines()
        # containerlab prints an ASCII-art banner first; prefer its "version:" line.
        tagged = [ln.strip() for ln in lines if ln.strip().startswith("version:")]
        return Check(name, OK, tagged[0] if tagged else (lines[0] if lines else binary))
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        return Check(name, WARN, f"{binary}: {exc}")


def _meminfo(path: Path) -> dict[str, int]:
    values: dict[str, int] = {}
    for line in path.read_text(encoding="ascii").splitlines():
        key, _, rest = line.partition(":")
        parts = rest.split()
        if parts and parts[0].isdigit():
            values[key] = int(parts[0])  # kB
    return values


def run_checks(
    project_root: Path,
    *,
    which: Which = shutil.which,
    run: Runner = default_runner,
    meminfo_path: Path = Path("/proc/meminfo"),
    loadavg: Callable[[], tuple[float, float, float]] = os.getloadavg,
    cpu_count: Callable[[], int | None] = os.cpu_count,
    skip: frozenset[str] = frozenset(),
) -> list[Check]:
    checks: list[Check] = []

    def tool(name: str, argv_tail: Sequence[str], binary: str | None) -> None:
        if name in skip:
            checks.append(Check(name, SKIPPED, "skipped by request"))
        else:
            checks.append(_tool(name, binary, argv_tail, run))

    tool("uv", ["--version"], find_uv(which))
    pinned = project_root / ".python-version"
    want = pinned.read_text(encoding="ascii").strip() if pinned.is_file() else "unpinned"
    venv_python = project_root / ".venv" / "bin" / "python"
    if venv_python.exists():
        tool("python (venv)", ["--version"], str(venv_python))
    else:
        checks.append(Check("python (venv)", WARN, f"no .venv yet (run make setup); pin {want}"))
    checks.append(Check("python (doctor)", OK, sys.version.split()[0] + f"; project pin {want}"))
    # Client-only version queries; they do not contact the Docker daemon.
    tool("docker", ["--version"], which("docker"))
    sock = Path("/var/run/docker.sock")
    checks.append(Check("docker socket", OK if sock.exists() else MISSING, str(sock)))
    tool("containerlab", ["version"], which("containerlab"))

    try:
        mem = _meminfo(meminfo_path)
        avail = mem.get("MemAvailable", 0) / 1024**2
        total = mem.get("MemTotal", 0) / 1024**2
        status = OK if avail >= MIN_AVAILABLE_RAM_GIB else WARN
        checks.append(Check("memory", status, f"{avail:.1f} GiB available of {total:.1f} GiB"))
    except OSError as exc:
        checks.append(Check("memory", WARN, f"cannot read {meminfo_path}: {exc}"))

    usage = shutil.disk_usage(project_root)
    free = usage.free / 1024**3
    checks.append(
        Check(
            "disk",
            OK if free >= MIN_FREE_DISK_GIB else WARN,
            f"{free:.1f} GiB free at {project_root}",
        )
    )

    load1, load5, load15 = loadavg()
    cpus = cpu_count() or 1
    checks.append(
        Check(
            "load",
            OK if load1 < cpus else WARN,
            f"{load1:.2f} {load5:.2f} {load15:.2f} on {cpus} CPUs",
        )
    )
    return checks


def format_table(checks: Sequence[Check]) -> str:
    w1 = max(len("CHECK"), *(len(c.name) for c in checks))
    w2 = max(len("STATUS"), *(len(c.status) for c in checks))
    lines = [f"{'CHECK':<{w1}}  {'STATUS':<{w2}}  DETAIL", f"{'-' * w1}  {'-' * w2}  ------"]
    lines += [f"{c.name:<{w1}}  {c.status:<{w2}}  {c.detail}" for c in checks]
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    skip: frozenset[str] = frozenset()
    if args[:1] == ["--skip"] and len(args) > 1:
        skip = frozenset(s.strip() for s in args[1].split(",") if s.strip())
    root = Path.cwd()
    print(format_table(run_checks(root, skip=skip)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
