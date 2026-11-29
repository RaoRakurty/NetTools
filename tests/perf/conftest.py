"""Perf/scale test plumbing: opt-in gate, sizes, measurement recorder.

Perf tests are marked ``perf`` + ``slow`` (+ ``offline`` where no lab is needed).
They take minutes at 500 switches, so they never run by accident:

* they are skipped unless selected explicitly with ``-m perf`` (any marker
  expression mentioning ``perf``) or ``NETOPS360_PERF=1`` is set;
* ``make test-unit`` (``-m unit``) never selects them (they carry no ``unit`` mark).

Environment:

* ``NETOPS360_PERF_SIZES``: comma-separated switch counts (default ``5,50,500``)
* ``NETOPS360_PERF_OUT``: directory that receives ``measurements.json`` at session end
  (``netops perf run`` sets it and turns the measurements into a report)
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from perf_support import RECORDER, Recorder


def _perf_selected(config: pytest.Config) -> bool:
    if os.environ.get("NETOPS360_PERF") == "1":
        return True
    expr = str(config.getoption("-m") or "")
    return "perf" in expr and "not perf" not in expr


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if _perf_selected(config):
        return
    skip = pytest.mark.skip(reason="perf test: select with '-m perf' or NETOPS360_PERF=1")
    for item in items:
        if item.get_closest_marker("perf") is not None:
            item.add_marker(skip)


@pytest.fixture(scope="session")
def recorder() -> Iterator[Recorder]:
    yield RECORDER


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    out = os.environ.get("NETOPS360_PERF_OUT")
    if not out or not RECORDER.records:
        return
    path = Path(out)
    path.mkdir(parents=True, exist_ok=True)
    (path / "measurements.json").write_text(
        json.dumps({"records": RECORDER.records}, indent=2, sort_keys=True) + "\n"
    )
