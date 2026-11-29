"""Lab lifecycle preconditions (no Docker/Containerlab invoked)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from netops360.errors import LabError
from netops360.inventory.loader import load_and_validate
from netops360.lab.generated import check_fresh, load_generated
from netops360.lab.lifecycle import (
    HostResources,
    Lab,
    check_host_resources,
    read_host_resources,
)
from netops360.rendering.generator import render_environment, write_environment

from intent_fixtures import REPO_INTENT

pytestmark = [pytest.mark.unit, pytest.mark.offline]


class FakeRunner:
    def __init__(self, out: str = "", rc: int = 0) -> None:
        self.calls: list[list[str]] = []
        self.out, self.rc = out, rc

    def __call__(self, argv: list[str], stdin: str | None, timeout: float) -> tuple[int, str, str]:
        self.calls.append(argv)
        return self.rc, self.out, ""


def test_host_resource_thresholds() -> None:
    check_host_resources(HostResources(1.0, 30.0))
    with pytest.raises(LabError, match="load average"):
        check_host_resources(HostResources(3.6, 30.0))
    with pytest.raises(LabError, match="MemAvailable"):
        check_host_resources(HostResources(0.1, 3.9))


def test_read_host_resources(tmp_path: Path) -> None:
    (tmp_path / "loadavg").write_text("0.42 0.30 0.20 1/100 123\n")
    (tmp_path / "meminfo").write_text("MemTotal: 32000000 kB\nMemAvailable:   8388608 kB\n")
    res = read_host_resources(tmp_path / "loadavg", tmp_path / "meminfo")
    assert res == HostResources(0.42, 8.0)


@pytest.fixture
def generated(tmp_path: Path) -> Path:
    out = tmp_path / "generated"
    write_environment(
        render_environment(load_and_validate(REPO_INTENT), "minimal"), out / "minimal"
    )
    return out


def test_fresh_generated_loads(generated: Path) -> None:
    gen = load_generated(REPO_INTENT, generated, "minimal")
    assert [d.name for d in gen.switches()] == ["leaf1", "leaf2", "spine1"]
    assert str(gen.mgmt_subnet) == "172.30.100.0/24"
    assert gen.expectations["bgp"]["total_device_side_sessions"] == 4


def test_stale_generated_fails_closed(generated: Path) -> None:
    topo = generated / "minimal" / "containerlab" / "topology.clab.yml"
    topo.write_text(topo.read_text().replace("192.168.10.10/24", "192.168.10.99/24"))
    with pytest.raises(LabError, match="STALE"):
        check_fresh(REPO_INTENT, generated, "minimal")


def test_invalid_intent_fails_closed(tmp_path: Path, generated: Path) -> None:
    intent = tmp_path / "intent"
    shutil.copytree(REPO_INTENT, intent)
    (intent / "policies.yml").write_text("schema_version: 1\nprefix_sets: []\npolicies: []\n")
    with pytest.raises(LabError, match="intent invalid"):
        check_fresh(intent, generated, "minimal")


def test_status_parses_docker_ps(tmp_path: Path) -> None:
    rows = [
        {"Names": "clab-netops360-minimal-leaf1", "State": "running", "Status": "Up", "Image": "i"},
        {
            "Names": "clab-netops360-minimal-host1",
            "State": "exited",
            "Status": "Exited",
            "Image": "a",
        },
    ]
    runner = FakeRunner("\n".join(json.dumps(r) for r in rows) + "\n")
    lab = Lab(tmp_path, "minimal", runner)
    running, missing = lab.running_devices(["host1", "leaf1", "spine1"])
    assert running == ["leaf1"] and missing == ["host1", "spine1"]
    assert "label=containerlab=netops360-minimal" in runner.calls[0]


def test_deploy_copies_topology_outside_generated_tree(tmp_path: Path, generated: Path) -> None:
    gen = load_generated(REPO_INTENT, generated, "minimal")
    runner = FakeRunner()
    lab = Lab(tmp_path, "minimal", runner)
    lab.deploy(gen)
    runtime = tmp_path / "tmp" / "lab" / "minimal" / "topology.clab.yml"
    assert runtime.read_bytes() == gen.topology_path().read_bytes()
    assert runner.calls == [["containerlab", "deploy", "-t", str(runtime)]]


def test_destroy_only_own_lab(tmp_path: Path) -> None:
    runner = FakeRunner()
    lab = Lab(tmp_path, "minimal", runner)
    with pytest.raises(LabError, match="nothing deployed"):
        lab.destroy()
    lab.topology.parent.mkdir(parents=True)
    lab.topology.write_text("name: someone-elses-lab\ntopology: {nodes: {}}\n")
    with pytest.raises(LabError, match="refusing"):
        lab.destroy()
    assert runner.calls == []
    lab.topology.write_text("name: netops360-minimal\ntopology: {nodes: {}}\n")
    lab.destroy()
    assert runner.calls == [["containerlab", "destroy", "-t", str(lab.topology), "--cleanup"]]
