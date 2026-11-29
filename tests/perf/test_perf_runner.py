"""Unit tests for the perf runner's pure helpers (fast; part of `make test-unit`)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from netops360.perf.runner import (
    host_facts,
    parse_exposition,
    parse_pytest_summary,
    render_markdown,
    run_tests,
)

pytestmark = [pytest.mark.unit, pytest.mark.offline]

EXPOSITION = """\
# TYPE netops_device_up gauge
netops_device_up{device="leaf1",role="leaf"} 1.0
netops_device_up{device="spine1",role="spine"} 0.0
# TYPE netops_collection_duration_seconds gauge
netops_collection_duration_seconds{device="leaf1"} 0.9149
netops_collection_duration_seconds{device="spine1"} 0.3
# TYPE netops_collection_cycle_duration_seconds gauge
netops_collection_cycle_duration_seconds 1.5208
"""


def test_parse_pytest_summary() -> None:
    out = "....x\nFAILED tests/a.py::t\n2 failed, 16 passed, 1 xfailed in 312.35s (0:05:12)\n"
    assert parse_pytest_summary(out) == {"failed": 2, "passed": 16, "xfailed": 1}
    assert parse_pytest_summary("nothing ran") == {}


def test_parse_exposition() -> None:
    got = parse_exposition(EXPOSITION)
    assert got == {
        "cycle_s": 1.521,
        "device_s": {"leaf1": 0.915, "spine1": 0.3},
        "devices_up": 1,
        "devices": 2,
    }


def test_run_tests_passes_sizes_and_out_dir(tmp_path: Path) -> None:
    seen: dict[str, Any] = {}

    def fake_run(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        seen.update(argv=argv, env=kw["env"])
        return subprocess.CompletedProcess(argv, 0, "3 passed in 1.0s\n", "")

    res = run_tests(tmp_path, tmp_path, [5, 50], run=fake_run)
    assert res["exit_code"] == 0 and res["summary"] == {"passed": 3}
    assert seen["env"]["NETOPS360_PERF_SIZES"] == "5,50"
    assert seen["env"]["NETOPS360_PERF_OUT"] == str(tmp_path)
    assert seen["argv"][3:5] == ["-m", "perf"]
    assert (tmp_path / "pytest.log").read_text().startswith("3 passed")


def test_host_facts_and_markdown_render(tmp_path: Path) -> None:
    def fake_git(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        out = "abc123\n" if "rev-parse" in argv else " M x\n"
        return subprocess.CompletedProcess(argv, 0, out, "")

    host = host_facts(tmp_path, run=fake_git)
    assert host["git_revision"] == "abc123" and host["git_dirty_files"] == 1
    md = render_markdown(
        {
            "run_id": "r1",
            "host": host,
            "tests": {
                "exit_code": 0,
                "summary": {"passed": 1},
                "wall_s": 1.0,
                "failures": [],
                "xfail": [],
            },
            "measurements": [
                {
                    "test": "worker_recovery",
                    "size": None,
                    "runs": [{}],
                    "lease_s": 5,
                    "detect_s": {"min": 4.8, "median": 4.9, "max": 5.0},
                    "classify_call_s": {"max": 0.1},
                    "verdict": "recovery-required",
                },
            ],
        }
    )
    assert "# NetOps360 perf/scale run r1" in md
    assert "| 1 | 5 | 4.8 / 4.9 / 5.0 | 0.100 | recovery-required |" in md
