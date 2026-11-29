"""Perf: modest API load (real FastAPI app under uvicorn on 127.0.0.1, temp SQLite).

Per load level N (5 / 50 / 500 concurrent clients): max(100, 4N) authenticated GETs
over the read endpoints and max(10, N/5) plan-creation POSTs, issued with N in
flight. Device reads hit the SIMULATED 5-switch fabric (tests/sim_fabric.py), so
latency here is API + auth + SQLite + planning overhead, not device latency.
Asserted: no 5xx, no transport errors, every GET 200, every POST 201.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import httpx
import pytest
from perf_server import ApiHarness, LatencyStats, run, running_api, timed
from perf_support import Recorder, perf_sizes

pytestmark = [pytest.mark.perf, pytest.mark.slow, pytest.mark.offline]

GETS = (
    ("viewer", "/api/v1/devices"),
    ("viewer", "/api/v1/topology"),
    ("viewer", "/api/v1/devices/leaf1/bgp"),
    ("viewer", "/api/v1/incidents"),
    (None, "/health"),
    (None, "/metrics"),
)
PLAN_TARGETS = (["leaf1"], ["leaf2"], ["leaf3"], ["spine1"], ["spine2"])


async def _load(api: ApiHarness, clients: int) -> dict[str, object]:
    n_get = max(100, 4 * clients)
    n_post = max(10, clients // 5)
    gets, posts = LatencyStats(), LatencyStats()
    sem = asyncio.Semaphore(clients)
    limits = httpx.Limits(max_connections=clients, max_keepalive_connections=clients)
    async with httpx.AsyncClient(base_url=api.base_url, limits=limits, timeout=120) as c:

        async def one_get(i: int) -> None:
            who, path = GETS[i % len(GETS)]
            headers = api.h(who) if who else {}
            async with sem:
                await timed(gets, lambda: c.get(path, headers=headers))

        async def one_post(i: int) -> None:
            body = {"targets": PLAN_TARGETS[i % len(PLAN_TARGETS)]}
            async with sem:
                await timed(
                    posts, lambda: c.post("/api/v1/plans", headers=api.h("operator"), json=body)
                )

        t0 = time.monotonic()
        await asyncio.gather(
            *(one_get(i) for i in range(n_get)), *(one_post(i) for i in range(n_post))
        )
        wall = time.monotonic() - t0
    return {"gets": gets, "posts": posts, "wall_s": wall, "n": n_get + n_post}


@pytest.mark.parametrize("clients", perf_sizes())
def test_api_modest_load(clients: int, tmp_path: Path, recorder: Recorder) -> None:
    with running_api(tmp_path) as api, recorder.measure() as m:
        res = run(_load(api, clients))
        plans = api.store().list_plans(limit=100_000)
    gets: LatencyStats = res["gets"]  # type: ignore[assignment]
    posts: LatencyStats = res["posts"]  # type: ignore[assignment]
    g, p = gets.summary(), posts.summary()
    assert g["transport_errors"] == 0 and p["transport_errors"] == 0, (g, p)
    assert g["server_error_rate"] == 0.0 and p["server_error_rate"] == 0.0, (g, p)
    assert set(gets.statuses) == {200}, gets.statuses
    assert set(posts.statuses) == {201}, posts.statuses
    assert len(plans) == p["requests"], "every POST must persist exactly one plan"
    wall = float(res["wall_s"])  # type: ignore[arg-type]
    recorder.add(
        "api_load",
        clients,
        concurrent_clients=clients,
        get=g,
        plan_post=p,
        wall_s=round(wall, 3),
        throughput_rps=round(int(res["n"]) / wall, 1),  # type: ignore[call-overload]
        client_cpu_s=round(m.cpu_s, 3),
        server_cpu_s=api.server_rusage.get("cpu_s"),
        server_peak_rss_mb=api.server_rusage.get("peak_rss_mb"),
    )
