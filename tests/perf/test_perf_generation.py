"""Perf: synthetic inventory validation + derivation + rendering at 5 / 50 / 500 switches.

Each size runs twice, in two fresh interpreters with different PYTHONHASHSEED
values, so determinism is checked across processes (set/dict iteration order
cannot leak into the output). Each child reports its own CPU time and peak RSS.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from perf_support import Recorder, perf_sizes
from perf_synthetic import shape

pytestmark = [pytest.mark.perf, pytest.mark.slow, pytest.mark.offline]

WORKER = Path(__file__).resolve().parent / "gen_worker.py"
# Generous ceilings (catch pathological regressions, not tuned targets). The
# observed 500-switch run is ~70 s per process on the 4-core lab host because
# validation's subnet-overlap check and expectations derivation are O(n^2).
WALL_CEILING_S = {5: 30, 50: 60, 500: 600}


def _run(switches: int, seed: str) -> dict[str, Any]:
    env = {**os.environ, "PYTHONHASHSEED": seed}
    t0 = time.monotonic()
    proc = subprocess.run(  # noqa: S603 (fixed argv)
        [sys.executable, str(WORKER), str(switches)],
        capture_output=True,
        text=True,
        env=env,
        timeout=WALL_CEILING_S.get(switches, 900) * 2,
        check=False,
    )
    wall = time.monotonic() - t0
    assert proc.returncode == 0, proc.stderr[-2000:]
    out: dict[str, Any] = json.loads(proc.stdout)
    assert "error" not in out, out
    out["process_wall_s"] = round(wall, 3)
    return out


@pytest.mark.parametrize("switches", perf_sizes())
def test_generation_scales_and_is_deterministic(switches: int, recorder: Recorder) -> None:
    first = _run(switches, "1")
    second = _run(switches, "2")
    assert first["manifest_sha256"] == second["manifest_sha256"], "non-deterministic output"
    assert first["files"] == second["files"] and first["bytes"] == second["bytes"]
    want = shape(switches)
    assert first["shape"] == want
    # one model + config_db + frr.conf per switch, model per host, plus fixed files
    assert first["files"] >= 3 * switches + want["hosts"]
    assert first["process_wall_s"] <= WALL_CEILING_S.get(switches, 900)
    recorder.add(
        "generation",
        switches,
        shape=want,
        stages_s=first["stages_s"],
        pipeline_s=first["pipeline_s"],
        process_wall_s=first["process_wall_s"],
        cpu_s=first["cpu_s"],
        peak_rss_mb=first["peak_rss_mb"],
        files=first["files"],
        bytes=first["bytes"],
        bytes_by_area=first["bytes_by_area"],
        deterministic=True,
        manifest_sha256=first["manifest_sha256"],
        second_run={"process_wall_s": second["process_wall_s"], "cpu_s": second["cpu_s"]},
    )
