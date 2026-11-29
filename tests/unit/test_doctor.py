"""Doctor checks with injected fakes (no real subprocesses are run)."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import pytest

from netops360.cli.doctor import MISSING, OK, SKIPPED, WARN, format_table, run_checks

pytestmark = [pytest.mark.unit, pytest.mark.offline]

FIXTURE_MEMINFO = "MemTotal:       32000000 kB\nMemAvailable:   30000000 kB\n"


def test_doctor_reports_tools_resources_and_uses_argv_lists(tmp_path: Path) -> None:
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(FIXTURE_MEMINFO)
    (tmp_path / ".python-version").write_text("3.12\n")
    calls: list[list[str]] = []

    def fake_run(argv: Sequence[str]) -> str:
        assert not isinstance(argv, str)
        calls.append(list(argv))
        return f"{Path(argv[0]).name} 1.2.3"

    tools = {"uv": "/fake/uv", "docker": "/fake/docker"}
    checks = run_checks(
        tmp_path,
        which=tools.get,
        run=fake_run,
        meminfo_path=meminfo,
        loadavg=lambda: (9.0, 1.0, 1.0),
        cpu_count=lambda: 4,
    )
    by_name = {c.name: c for c in checks}
    assert by_name["uv"].status == OK
    assert by_name["docker"].status == OK
    assert by_name["containerlab"].status == MISSING
    assert by_name["memory"].status == OK
    assert by_name["load"].status == WARN
    assert ["/fake/docker", "--version"] in calls
    table = format_table(checks)
    assert table.splitlines()[0].startswith("CHECK")


def test_doctor_skip(tmp_path: Path) -> None:
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(FIXTURE_MEMINFO)

    def must_not_run(argv: Sequence[str]) -> str:
        raise AssertionError(f"unexpected run {argv}")

    checks = run_checks(
        tmp_path,
        which=lambda name: f"/fake/{name}",
        run=must_not_run,
        meminfo_path=meminfo,
        skip=frozenset({"uv", "docker", "containerlab"}),
    )
    assert {c.name: c.status for c in checks}["docker"] == SKIPPED
