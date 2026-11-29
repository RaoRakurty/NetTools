"""Containerlab lifecycle for the project's own labs (``netops360-<env>`` only).

Containerlab writes its lab directory next to the topology file, so the
generated topology (which must stay byte-identical to intent) is copied to
``tmp/lab/<env>/topology.clab.yml`` (git-ignored) and deployed from there.

Single-node redeploy (Containerlab 0.83, verified with ``deploy --help`` and
``--dry-run`` on the running lab): ``deploy --node-filter`` is *rejected* on an
already deployed lab ("Node filter is not supported when reconciling deployed
lab"), and a filtered fresh deploy only creates links whose endpoints are all
selected. What 0.83 does support is reconciliation: a tracked change to a node's
definition (``env`` among others) "conservatively recreates only the affected
node", parking its dataplane interfaces and restoring them on the new container,
so its veth links to running peers survive. ``redeploy_node`` uses exactly that:
the runtime copy gets a per-node ``NETOPS360_REDEPLOY_GENERATION`` env value, the
reconcile plan is previewed with ``--dry-run -f json`` and applied only if it
recreates that one node and nothing else. A fresh ``deploy`` resets the runtime
copy to the byte-identical generated file.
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
REDEPLOY_ENV = "NETOPS360_REDEPLOY_GENERATION"
# Every plan category Containerlab 0.83 reports for a reconcile (``deploy --dry-run
# -f json``). Anything other than "recreate exactly the target node" is refused.
PLAN_LIST_KEYS = (
    "added-nodes",
    "deleted-nodes",
    "recreated-nodes",
    "started-nodes",
    "added-links",
    "deleted-endpoints",
    "restarted-nodes",
)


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


def redeploy_generations(topology: dict[str, Any]) -> dict[str, str]:
    """Per-node redeploy generation recorded in a runtime topology (env overlay)."""
    out: dict[str, str] = {}
    nodes = topology.get("topology", {}).get("nodes", {}) or {}
    for name, node in nodes.items():
        env = (node or {}).get("env") or {}
        if REDEPLOY_ENV in env:
            out[str(name)] = str(env[REDEPLOY_ENV])
    return out


def render_runtime_topology(generated: dict[str, Any], generations: dict[str, str]) -> str:
    """Generated topology plus the redeploy-generation env overlay (YAML text)."""
    data: Any = yaml.safe_load(yaml.safe_dump(generated))  # deep copy
    nodes = data["topology"]["nodes"]
    for name, generation in sorted(generations.items()):
        if name not in nodes:
            raise LabError(f"redeploy overlay names unknown node {name!r}")
        node = nodes[name]
        env = dict(node.get("env") or {})
        env[REDEPLOY_ENV] = generation
        node["env"] = env
    header = (
        "# RUNTIME COPY written by netops360 lab redeploy-node: the generated topology plus\n"
        f"# a per-node {REDEPLOY_ENV} env overlay (forces a single-node reconcile).\n"
    )
    return header + yaml.safe_dump(data, sort_keys=True)


def check_single_node_plan(plan: dict[str, Any], node: str) -> None:
    """Refuse any reconcile plan other than 'recreate exactly ``node``'."""
    if plan.get("recreated-nodes") != [node]:
        raise LabError(
            f"containerlab reconcile plan does not recreate exactly [{node}]: "
            f"recreated-nodes={plan.get('recreated-nodes')}"
        )
    extra = {k: plan.get(k) for k in PLAN_LIST_KEYS if k != "recreated-nodes" and plan.get(k)}
    unknown = sorted(k for k, v in plan.items() if isinstance(v, list) and k not in PLAN_LIST_KEYS)
    if extra or unknown:
        raise LabError(
            f"containerlab reconcile plan touches more than {node}: {extra or ''}"
            f"{' unknown plan keys ' + str(unknown) if unknown else ''}"
        )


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

    def _check_runtime_topology(self) -> None:
        if not self.topology.is_file():
            raise LabError(f"no runtime topology at {self.topology}; nothing deployed by netops360")
        if _topology_name(self.topology) != self.name:
            raise LabError(f"{self.topology} does not describe lab {self.name}; refusing")

    def plan_redeploy_node(self, gen: GeneratedEnv, node: str, generation: str) -> dict[str, Any]:
        """Write the runtime topology with a new generation for ``node`` and preview the
        reconcile (``--dry-run``, no change). Restores the previous runtime topology and
        raises LabError unless the plan recreates exactly ``node``."""
        self._check_runtime_topology()
        source = gen.topology_path()
        if _topology_name(source) != self.name:
            raise LabError(f"topology name in {source} is not {self.name}")
        current: Any = yaml.safe_load(self.topology.read_text())
        generated: Any = yaml.safe_load(source.read_text())
        if node not in generated.get("topology", {}).get("nodes", {}):
            raise LabError(f"node {node!r} is not in the {self.env} topology")
        generations = redeploy_generations(current)
        generations[node] = generation
        previous = self.topology.read_bytes()
        self.topology.write_text(render_runtime_topology(generated, generations))
        try:
            rc, out, err = self.runner(
                ["containerlab", "deploy", "-t", str(self.topology), "--dry-run", "-f", "json"],
                None,
                120.0,
            )
            if rc != 0:
                raise LabError(
                    f"containerlab deploy --dry-run failed (rc={rc}): {(err or out).strip()[-800:]}"
                )
            try:
                plan: Any = json.loads(out)
            except json.JSONDecodeError as exc:
                raise LabError(f"unparseable containerlab dry-run plan: {out[-400:]!r}") from exc
            if not isinstance(plan, dict) or plan.get("dry-run") is not True:
                raise LabError(f"unexpected containerlab dry-run output: {out[-400:]!r}")
            check_single_node_plan(plan, node)
        except BaseException:
            self.topology.write_bytes(previous)
            raise
        return plan

    def apply_reconcile(self) -> str:
        """Apply the previewed reconcile (``containerlab deploy`` on the deployed lab)."""
        self._check_runtime_topology()
        rc, out, err = self.runner(
            ["containerlab", "deploy", "-t", str(self.topology)], None, DEPLOY_TIMEOUT_S
        )
        if rc != 0:
            raise LabError(
                f"containerlab reconcile deploy failed (rc={rc}): {(err or out).strip()[-800:]}"
            )
        return out + err

    def destroy(self) -> str:
        self._check_runtime_topology()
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
