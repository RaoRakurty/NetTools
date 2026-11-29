"""Containerlab lifecycle for the project's own labs (``netops360-<env>`` only).

Containerlab writes its lab directory next to the topology file, so the
generated topology (which must stay byte-identical to intent) is copied to
``tmp/lab/<env>/topology.clab.yml`` (git-ignored) and deployed from there.
"""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from netops360.errors import LabError
from netops360.lab.generated import GeneratedEnv
from netops360.transports.docker_exec import ProcessRunner, container_name, lab_name

MAX_LOAD_AVG = 3.5
MIN_MEM_AVAILABLE_GIB = 4.0
DEPLOY_TIMEOUT_S = 600.0


@dataclass(frozen=True)
class HostResources:
    load1: float
    mem_available_gib: float


def read_host_resources(
    loadavg: Path = Path("/proc/loadavg"), meminfo: Path = Path("/proc/meminfo")
) -> HostResources:
    load1 = float(loadavg.read_text().split()[0])
    mem_kib = 0
    for line in meminfo.read_text().splitlines():
        if line.startswith("MemAvailable:"):
            mem_kib = int(line.split()[1])
            break
    return HostResources(load1, mem_kib / (1024 * 1024))


def check_host_resources(res: HostResources) -> None:
    """Refuse bring-up on a busy host (EVE-NG shares this CPU and kernel)."""
    problems = []
    if res.load1 > MAX_LOAD_AVG:
        problems.append(f"load average {res.load1:.2f} > {MAX_LOAD_AVG}")
    if res.mem_available_gib < MIN_MEM_AVAILABLE_GIB:
        problems.append(f"MemAvailable {res.mem_available_gib:.1f} GiB < {MIN_MEM_AVAILABLE_GIB}")
    if problems:
        raise LabError("host too busy for lab bring-up: " + "; ".join(problems))


def runtime_topology(repo: Path, env: str) -> Path:
    return repo / "tmp" / "lab" / env / "topology.clab.yml"


def _clab_env() -> dict[str, str]:
    env = dict(os.environ)
    env["CLAB_VERSION_CHECK"] = "disable"
    return env


def _topology_name(path: Path) -> str:
    data: Any = yaml.safe_load(path.read_text())
    return str(data.get("name", "")) if isinstance(data, dict) else ""


class Lab:
    def __init__(self, repo: Path, env: str, runner: ProcessRunner) -> None:
        self.repo = repo
        self.env = env
        self.name = lab_name(env)
        self.runner = runner
        self.topology = runtime_topology(repo, env)

    def _run(self, argv: list[str], timeout: float = 120.0) -> tuple[int, str, str]:
        return self.runner(argv, None, timeout)

    def status(self) -> list[dict[str, str]]:
        """Containers labelled ``containerlab=<lab>`` (docker label set by Containerlab)."""
        rc, out, err = self._run(
            [
                "docker",
                "ps",
                "-a",
                "--filter",
                f"label=containerlab={self.name}",
                "--format",
                "{{json .}}",
            ]
        )
        if rc != 0:
            raise LabError(f"docker ps failed: {err.strip() or out.strip()}")
        rows = []
        for line in out.splitlines():
            if line.strip():
                d = json.loads(line)
                rows.append(
                    {
                        "name": d.get("Names", ""),
                        "state": d.get("State", ""),
                        "status": d.get("Status", ""),
                        "image": d.get("Image", ""),
                    }
                )
        return sorted(rows, key=lambda r: r["name"])

    def running_devices(self, devices: list[str]) -> tuple[list[str], list[str]]:
        """(running, missing) among the expected device containers."""
        state = {r["name"]: r["state"] for r in self.status()}
        running = [d for d in devices if state.get(container_name(self.env, d)) == "running"]
        return running, [d for d in devices if d not in running]

    def deploy(self, gen: GeneratedEnv) -> str:
        source = gen.topology_path()
        if _topology_name(source) != self.name:
            raise LabError(f"topology name in {source} is not {self.name}")
        self.topology.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, self.topology)
        rc, out, err = self.runner(
            ["containerlab", "deploy", "-t", str(self.topology)], None, DEPLOY_TIMEOUT_S
        )
        if rc != 0:
            raise LabError(f"containerlab deploy failed (rc={rc}): {(err or out).strip()[-800:]}")
        return out + err

    def destroy(self) -> str:
        if not self.topology.is_file():
            raise LabError(f"no runtime topology at {self.topology}; nothing deployed by netops360")
        if _topology_name(self.topology) != self.name:
            raise LabError(f"{self.topology} does not describe lab {self.name}; refusing")
        rc, out, err = self.runner(
            ["containerlab", "destroy", "-t", str(self.topology), "--cleanup"],
            None,
            DEPLOY_TIMEOUT_S,
        )
        if rc != 0:
            raise LabError(f"containerlab destroy failed (rc={rc}): {(err or out).strip()[-800:]}")
        return out + err


def clab_runner(argv: list[str], stdin: str | None, timeout: float) -> tuple[int, str, str]:
    """subprocess runner with Containerlab's version check disabled."""
    import subprocess  # noqa: PLC0415

    try:
        proc = subprocess.run(  # noqa: S603 (argument list, no shell)
            argv,
            input=stdin,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=_clab_env(),
        )
    except FileNotFoundError as exc:
        raise LabError(f"executable not found: {argv[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise LabError(f"timed out after {timeout:.0f}s: {' '.join(argv)}") from exc
    return proc.returncode, proc.stdout, proc.stderr
