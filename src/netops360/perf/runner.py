"""``netops perf run``: execute the perf/scale tests and write a report.

The measurements themselves live in ``tests/perf`` (they need the clearly named
offline fakes there; live code never imports test fixtures). This module only:

1. records host facts (CPU count, load, memory, git revision);
2. runs ``pytest -m perf tests/perf`` in a subprocess with ``NETOPS360_PERF_SIZES``
   and ``NETOPS360_PERF_OUT`` so the tests drop ``measurements.json`` into the
   output directory;
3. optionally (``--live``) times the real polling exporter against the running lab
   with ``netops telemetry exporter --once`` (read-only docker exec reads);
4. writes ``results.json`` and ``results.md`` (tables) next to the pytest log.

Nothing here measures ASIC forwarding. Scale numbers come from simulated devices.
"""

from __future__ import annotations

import json
import os
import platform
import re
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from prometheus_client.parser import text_string_to_metric_families

PERF_TESTS = Path("tests/perf")
_SUMMARY_RE = re.compile(r"(\d+) (passed|failed|skipped|xfailed|xpassed|error|errors|deselected)")

Runner = Callable[..., subprocess.CompletedProcess[str]]


def utc_stamp() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")


def _meminfo() -> dict[str, float]:
    out: dict[str, float] = {}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            key, _, rest = line.partition(":")
            if key in ("MemTotal", "MemAvailable"):
                out[key] = round(int(rest.split()[0]) / 1024 / 1024, 1)  # GiB
    except OSError:
        pass  # /proc/meminfo absent (non-Linux): memory facts are optional
    return out


def host_facts(repo: Path, run: Runner = subprocess.run) -> dict[str, Any]:
    def git(*args: str) -> str:
        try:
            p = run(["git", *args], cwd=repo, capture_output=True, text=True, check=False)
        except OSError:
            return ""
        return p.stdout.strip() if p.returncode == 0 else ""

    load = os.getloadavg()
    mem = _meminfo()
    return {
        "timestamp_utc": datetime.now(UTC).isoformat(timespec="seconds"),
        "hostname_redacted": True,
        "cpu_count": os.cpu_count(),
        "loadavg_1_5_15": [round(x, 2) for x in load],
        "mem_total_gib": mem.get("MemTotal"),
        "mem_available_gib": mem.get("MemAvailable"),
        "kernel": platform.release(),
        "python": platform.python_version(),
        "git_revision": git("rev-parse", "HEAD"),
        "git_dirty_files": len([x for x in git("status", "--porcelain").splitlines() if x]),
    }


def parse_pytest_summary(text: str) -> dict[str, int]:
    """Counts from pytest's final summary line ('3 passed, 1 xfailed in 9.1s')."""
    lines = [ln for ln in text.splitlines() if " in " in ln and _SUMMARY_RE.search(ln)]
    if not lines:
        return {}
    counts: dict[str, int] = {}
    for n, word in _SUMMARY_RE.findall(lines[-1]):
        counts["errors" if word == "error" else word] = int(n)
    return counts


def run_tests(
    repo: Path,
    out: Path,
    sizes: Sequence[int],
    *,
    keyword: str | None = None,
    run: Runner = subprocess.run,
) -> dict[str, Any]:
    argv = [sys.executable, "-m", "pytest", "-m", "perf", str(PERF_TESTS), "-q", "-rxXfE"]
    argv += ["-p", "no:cacheprovider"]
    if keyword:
        argv += ["-k", keyword]
    env = {
        **os.environ,
        "NETOPS360_PERF": "1",
        "NETOPS360_PERF_SIZES": ",".join(str(s) for s in sizes),
        "NETOPS360_PERF_OUT": str(out),
    }
    t0 = time.monotonic()
    proc = run(argv, cwd=repo, env=env, capture_output=True, text=True, check=False)
    wall = time.monotonic() - t0
    log = proc.stdout + ("\n--- stderr ---\n" + proc.stderr if proc.stderr else "")
    (out / "pytest.log").write_text(log)
    return {
        "argv": argv[1:],
        "exit_code": proc.returncode,
        "wall_s": round(wall, 1),
        "summary": parse_pytest_summary(proc.stdout),
        "failures": [ln for ln in proc.stdout.splitlines() if ln.startswith(("FAILED", "ERROR"))],
        "xfail": [ln for ln in proc.stdout.splitlines() if ln.startswith(("XFAIL", "XPASS"))],
    }


def parse_exposition(text: str) -> dict[str, Any]:
    cycle: float | None = None
    devices: dict[str, float] = {}
    up: dict[str, float] = {}
    for fam in text_string_to_metric_families(text):
        for s in fam.samples:
            if s.name == "netops_collection_cycle_duration_seconds":
                cycle = s.value
            elif s.name == "netops_collection_duration_seconds":
                devices[s.labels["device"]] = round(s.value, 3)
            elif s.name == "netops_device_up":
                up[s.labels["device"]] = s.value
    return {
        "cycle_s": round(cycle, 3) if cycle is not None else None,
        "device_s": devices,
        "devices_up": int(sum(up.values())),
        "devices": len(up),
    }


def live_collection_timing(
    repo: Path, env: str, runs: int, *, run: Runner = subprocess.run
) -> dict[str, Any]:
    """Time ``netops telemetry exporter --once`` (read-only) ``runs`` times."""
    netops = Path(sys.executable).with_name("netops")
    argv = [str(netops), "telemetry", "exporter", "--env", env, "--once"]
    samples: list[dict[str, Any]] = []
    for _ in range(runs):
        t0 = time.monotonic()
        proc = run(argv, cwd=repo, capture_output=True, text=True, check=False, timeout=300)
        wall = time.monotonic() - t0
        sample: dict[str, Any] = {"exit_code": proc.returncode, "process_wall_s": round(wall, 3)}
        if proc.returncode == 0:
            sample.update(parse_exposition(proc.stdout))
        else:
            sample["stderr_tail"] = proc.stderr[-500:]
        samples.append(sample)
    cycles = [s["cycle_s"] for s in samples if s.get("cycle_s") is not None]
    dev = [v for s in samples for v in s.get("device_s", {}).values()]
    return {
        "argv": argv[1:],
        "env": env,
        "runs": samples,
        "cycle_s": _stats(cycles),
        "device_s": _stats(dev),
        "read_only": True,
    }


def _stats(xs: Sequence[float]) -> dict[str, float] | None:
    if not xs:
        return None
    s = sorted(xs)
    return {
        "n": len(s),
        "min": round(s[0], 3),
        "median": round(
            s[len(s) // 2] if len(s) % 2 else (s[len(s) // 2 - 1] + s[len(s) // 2]) / 2, 3
        ),
        "max": round(s[-1], 3),
    }


# ----------------------------------------------------------------------------- report


def _fmt(v: Any) -> str:
    if v is None:
        return "-"
    if isinstance(v, float):
        return f"{v:.3f}" if v < 10 else f"{v:.1f}"
    return str(v)


def _table(headers: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    out = ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers)]
    out += ["| " + " | ".join(_fmt(c) for c in r) + " |" for r in rows]
    return "\n".join(out)


def render_markdown(results: dict[str, Any]) -> str:
    h = results["host"]
    t = results["tests"]
    recs: list[dict[str, Any]] = results.get("measurements", [])
    by: dict[str, list[dict[str, Any]]] = {}
    for r in recs:
        by.setdefault(r["test"], []).append(r)
    md = [
        f"# NetOps360 perf/scale run {results['run_id']}",
        "",
        (
            "Simulated devices for scale; nothing here measures ASIC forwarding. "
            "See docs/performance.md for method and limitations."
        ),
        "",
        "## Host",
        "",
        _table(
            [
                "cpu_count",
                "load 1/5/15 (start)",
                "mem total GiB",
                "mem avail GiB",
                "python",
                "git revision",
                "dirty files",
            ],
            [
                [
                    h["cpu_count"],
                    " / ".join(str(x) for x in h["loadavg_1_5_15"]),
                    h["mem_total_gib"],
                    h["mem_available_gib"],
                    h["python"],
                    (h["git_revision"] or "-")[:12],
                    h["git_dirty_files"],
                ]
            ],
        ),
        "",
        f"pytest: exit {t['exit_code']}, {t['summary']}, wall {t['wall_s']} s",
        "",
    ]
    if t["failures"]:
        md += ["**Failures:**", "", *[f"- `{f}`" for f in t["failures"]], ""]
    if t["xfail"]:
        md += ["**Expected failures (known defects):**", "", *[f"- `{x}`" for x in t["xfail"]], ""]
    if "generation" in by:
        md += ["## Synthetic inventory: validate + derive + render", ""]
        md.append(
            _table(
                [
                    "switches",
                    "spines/leaves/hosts",
                    "schema s",
                    "validate s",
                    "derive model s",
                    "derive expectations s",
                    "render_environment s",
                    "pipeline s",
                    "process CPU s",
                    "peak RSS MB",
                    "files",
                    "output MB",
                    "deterministic",
                ],
                [
                    [
                        r["size"],
                        f"{r['shape']['spines']}/{r['shape']['leaves']}/{r['shape']['hosts']}",
                        r["stages_s"]["schema"],
                        r["stages_s"]["validate"],
                        r["stages_s"]["derive_model"],
                        r["stages_s"]["derive_expectations"],
                        r["stages_s"]["render_environment"],
                        r["pipeline_s"],
                        r["cpu_s"],
                        r["peak_rss_mb"],
                        r["files"],
                        round(r["bytes"] / 1e6, 2),
                        "yes" if r["deterministic"] else "NO",
                    ]
                    for r in by["generation"]
                ],
            )
        )
        md.append("")
    if "collection" in by:
        md += ["## Bounded concurrent collection (simulated devices, injected latency)", ""]
        md.append(
            _table(
                [
                    "switches",
                    "workers",
                    "latency/cmd s",
                    "commands",
                    "max cmds/device",
                    "cycle s",
                    "bound low..high s",
                    "peak in-flight",
                    "CPU s",
                ],
                [
                    [
                        r["size"],
                        r["workers"],
                        r["injected_latency_s"],
                        r["commands_total"],
                        r["commands_max_device"],
                        r["cycle_s"],
                        f"{r['bound_lower_s']}..{r['bound_upper_s']}",
                        r["peak_in_flight"],
                        r["cpu_s"],
                    ]
                    for r in by["collection"]
                ],
            )
        )
        md.append("")
    if "collection_timeout" in by:
        md += ["### Per-device timeout", ""]
        md.append(
            _table(
                [
                    "switches",
                    "timeout s",
                    "slow devices",
                    "slowest slow device s",
                    "fast devices complete",
                    "wide (>500 reads) timed out",
                    "cycle s",
                    "bound high s",
                ],
                [
                    [
                        r["size"],
                        r["device_timeout_s"],
                        r["slow_devices"],
                        r["slow_max_duration_s"],
                        r["fast_devices_complete"],
                        f"{r.get('wide_devices_timed_out', 0)}/{r.get('wide_devices', 0)}",
                        r["cycle_s"],
                        r["bound_upper_s"],
                    ]
                    for r in by["collection_timeout"]
                ],
            )
        )
        md.append("")
    if "api_load" in by:
        md += ["## Modest API load (uvicorn on 127.0.0.1, temp SQLite, simulated fabric)", ""]
        md.append(
            _table(
                [
                    "clients",
                    "GETs",
                    "GET p50 ms",
                    "GET p95 ms",
                    "plan POSTs",
                    "POST p50 ms",
                    "POST p95 ms",
                    "5xx rate",
                    "req/s",
                    "server CPU s",
                    "server peak RSS MB",
                ],
                [
                    [
                        r["size"],
                        r["get"]["requests"],
                        r["get"]["p50_ms"],
                        r["get"]["p95_ms"],
                        r["plan_post"]["requests"],
                        r["plan_post"]["p50_ms"],
                        r["plan_post"]["p95_ms"],
                        max(r["get"]["server_error_rate"], r["plan_post"]["server_error_rate"]),
                        r["throughput_rps"],
                        r.get("server_cpu_s"),
                        r.get("server_peak_rss_mb"),
                    ]
                    for r in by["api_load"]
                ],
            )
        )
        md.append("")
    if "worker_recovery" in by:
        r = by["worker_recovery"][0]
        md += ["## Worker restart recovery (SIGKILL mid-write)", ""]
        md.append(
            _table(
                [
                    "runs",
                    "lease s",
                    "detect s (min/median/max)",
                    "classify call s (max)",
                    "verdict",
                ],
                [
                    [
                        len(r["runs"]),
                        r["lease_s"],
                        " / ".join(str(r["detect_s"][k]) for k in ("min", "median", "max")),
                        r["classify_call_s"]["max"],
                        r["verdict"],
                    ]
                ],
            )
        )
        md.append("")
    if "alert_burst" in by or "alert_rate_limit" in by:
        md += ["## Alert burst dedup (1,000 alerts, 100 deliveries)", ""]
        md.append(
            _table(
                [
                    "in flight",
                    "incidents",
                    "dedup total",
                    "counts exact",
                    "HTTP 5xx",
                    "wall s",
                    "alerts/s",
                    "delivery p50 ms",
                    "delivery p95 ms",
                    "server CPU s",
                ],
                [
                    [
                        r["in_flight"],
                        r["incidents"],
                        r["deduplicated_total"],
                        "yes" if r["counts_exact"] else "NO",
                        r["http_5xx"],
                        r["wall_s"],
                        r["alerts_per_s"],
                        r["delivery_latency"]["p50_ms"],
                        r["delivery_latency"]["p95_ms"],
                        r.get("server_cpu_s"),
                    ]
                    for r in by.get("alert_burst", [])
                ],
            )
        )
        for r in by.get("alert_rate_limit", []):
            md += [
                "",
                f"Default limiter ({r['rate_limiter']}): {r['sent']} sent -> "
                f"{r['accepted']} accepted, {r['rejected_429']} rejected 429 in "
                f"{r['elapsed_s']} s; rejected deliveries never ingested.",
            ]
        md.append("")
    if "cardinality" in by:
        md += ["## Metric cardinality (exporter, in-sync simulated switches)", ""]
        md.append(
            _table(
                [
                    "switches",
                    "series",
                    "budget",
                    "per switch (mean)",
                    "leaf series",
                    "spine series",
                    "samples/s @15 s",
                    "exposition KB",
                ],
                [
                    [
                        r["size"],
                        r["series_total"],
                        r["budget_total"],
                        r["series_per_switch_mean"],
                        r["series_per_role"].get("leaf", {}).get("max"),
                        r["series_per_role"].get("spine", {}).get("max"),
                        r["samples_per_s_at_scrape"],
                        round(r["exposition_bytes"] / 1024, 1),
                    ]
                    for r in by["cardinality"]
                ],
            )
        )
        md.append("")
    live = results.get("live")
    if live:
        md += [f"## Live read-only collection timing ({live['env']} lab, real docker exec)", ""]
        md.append(
            _table(
                ["run", "exit", "process wall s", "cycle s", "devices up", "slowest device s"],
                [
                    [
                        i + 1,
                        s["exit_code"],
                        s["process_wall_s"],
                        s.get("cycle_s"),
                        f"{s.get('devices_up', '-')}/{s.get('devices', '-')}",
                        max(s.get("device_s", {}).values(), default=None),
                    ]
                    for i, s in enumerate(live["runs"])
                ],
            )
        )
        md += ["", f"cycle s: {live['cycle_s']}; per-device s: {live['device_s']}", ""]
    return "\n".join(md) + "\n"


def run_perf(
    repo: Path,
    out: Path,
    sizes: Sequence[int],
    *,
    live: bool = False,
    live_env: str = "full",
    live_runs: int = 5,
    keyword: str | None = None,
    skip_tests: bool = False,
) -> dict[str, Any]:
    out.mkdir(parents=True, exist_ok=True)
    results: dict[str, Any] = {
        "run_id": out.name,
        "platform": "mock (simulated devices) + sonic-vs (live timing only)",
        "sizes": list(sizes),
        "host": host_facts(repo),
    }
    if skip_tests:
        results["tests"] = {
            "exit_code": 0,
            "summary": {},
            "wall_s": 0,
            "failures": [],
            "xfail": [],
            "skipped": True,
        }
    else:
        results["tests"] = run_tests(repo, out, sizes, keyword=keyword)
    mfile = out / "measurements.json"
    results["measurements"] = json.loads(mfile.read_text())["records"] if mfile.is_file() else []
    if live:
        results["live"] = live_collection_timing(repo, live_env, live_runs)
    results["host_end"] = {"loadavg_1_5_15": [round(x, 2) for x in os.getloadavg()]}
    (out / "results.json").write_text(json.dumps(results, indent=2, sort_keys=True) + "\n")
    (out / "results.md").write_text(render_markdown(results))
    return results
