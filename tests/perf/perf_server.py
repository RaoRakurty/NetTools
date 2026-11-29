"""Run the real FastAPI app under uvicorn in a CHILD process (perf tests only).

The child (``api_server.py``) wires the app exactly like ``tests/unit/test_api.py``:
a temp SQLite DB, a temp token file, and the SIMULATED fabric from
``tests/sim_fabric.py`` behind the device reads (offline fixture; no lab, no network
beyond loopback). The load generator runs in the test process, so client sockets,
GIL and CPU are not charged to the server.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import statistics
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from netops360.incidents.store import IncidentStore
from netops360.jobs.store import JobStore

SERVER = Path(__file__).resolve().parent / "api_server.py"


@dataclass
class ApiHarness:
    base_url: str
    tokens: dict[str, str]
    db: Path
    settings: dict[str, Any]
    server_rusage: dict[str, float] = field(default_factory=dict)

    def h(self, who: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.tokens[who]}"}

    def store(self) -> JobStore:
        return JobStore(self.db)

    def incident_counters(self) -> dict[str, int]:
        counters: dict[str, int] = IncidentStore(self.store()).metrics_snapshot()["counters"]
        return counters


@contextmanager
def running_api(tmp: Path, **settings: Any) -> Iterator[ApiHarness]:
    proc = subprocess.Popen(  # noqa: S603 (fixed argv)
        [sys.executable, str(SERVER), str(tmp), json.dumps(settings)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={**os.environ},
    )
    harness: ApiHarness | None = None
    try:
        assert proc.stdout is not None
        line = proc.stdout.readline()
        if not line.startswith("PORT "):
            err = proc.stderr.read() if proc.stderr else ""
            raise RuntimeError(f"api server did not start: {line!r} {err[-2000:]}")
        port = int(line.split()[1])
        base = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + 20
        while True:
            try:
                if httpx.get(f"{base}/health", timeout=2).status_code == 200:
                    break
            except httpx.HTTPError:
                pass  # server not accepting yet: keep polling until the deadline
            if time.monotonic() > deadline or proc.poll() is not None:
                raise RuntimeError("api server not healthy")
            time.sleep(0.1)
        tokens = json.loads((tmp / "tokens.json").read_text())
        harness = ApiHarness(base, tokens, tmp / "state" / "netops360.db", settings)
        yield harness
    finally:
        if proc.poll() is None:
            proc.send_signal(signal.SIGTERM)
        try:
            out, _err = proc.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, _err = proc.communicate()
        for ln in (out or "").splitlines():
            if ln.startswith("RUSAGE ") and harness is not None:
                harness.server_rusage = json.loads(ln[7:])


@dataclass
class LatencyStats:
    samples: list[float] = field(default_factory=list)
    statuses: dict[int, int] = field(default_factory=dict)
    transport_errors: int = 0

    def add(self, seconds: float, status: int) -> None:
        self.samples.append(seconds)
        self.statuses[status] = self.statuses.get(status, 0) + 1

    def summary(self) -> dict[str, Any]:
        xs = sorted(self.samples)
        n = len(xs)

        def pct(p: float) -> float:
            return round(xs[min(n - 1, max(0, round(p * n) - 1))] * 1000, 2) if n else 0.0

        total = n + self.transport_errors
        bad = self.transport_errors + sum(c for s, c in self.statuses.items() if s >= 500)
        return {
            "requests": total,
            "p50_ms": pct(0.50),
            "p95_ms": pct(0.95),
            "max_ms": round(xs[-1] * 1000, 2) if n else 0.0,
            "mean_ms": round(statistics.fmean(xs) * 1000, 2) if n else 0.0,
            "statuses": {str(k): v for k, v in sorted(self.statuses.items())},
            "server_error_rate": round(bad / total, 4) if total else 0.0,
            "transport_errors": self.transport_errors,
        }


async def timed(
    stats: LatencyStats, call: Callable[[], Awaitable[httpx.Response]]
) -> httpx.Response | None:
    t0 = time.monotonic()
    try:
        r = await call()
    except httpx.HTTPError:
        stats.transport_errors += 1
        return None
    stats.add(time.monotonic() - t0, r.status_code)
    return r


def run(coro: Awaitable[Any]) -> Any:
    return asyncio.run(coro)  # type: ignore[arg-type]
