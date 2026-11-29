"""Child process for the API perf tests: the real FastAPI app under uvicorn.

Usage: ``python api_server.py <tmp_dir> <settings_json>``. Wires the app exactly like
``tests/unit/test_api.py`` (temp SQLite DB, temp token file, SIMULATED fabric from
``tests/sim_fabric.py``), writes the per-role test tokens to ``<tmp>/tokens.json``,
binds 127.0.0.1 on a free port, prints ``PORT <n>`` and serves until SIGTERM. On
exit it prints ``RUSAGE {json}`` (its own CPU time and peak RSS). Running the
server in its own process keeps the load generator's sockets, GIL and CPU out of
the server's numbers.
"""

from __future__ import annotations

import contextlib
import json
import resource
import signal
import socket
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

TESTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TESTS))

import uvicorn  # noqa: E402

from netops360.api.app import ApiContext, create_app  # noqa: E402
from netops360.api.auth import ROLES, create_token  # noqa: E402
from netops360.jobs.store import JobStore  # noqa: E402
from netops360.lab.generated import GeneratedEnv  # noqa: E402

from job_fixtures import fake_git, settings_for, sim_clients, sim_prechecks  # noqa: E402
from sim_fabric import SimFabric  # noqa: E402


class _Server(uvicorn.Server):
    """uvicorn re-raises SIGTERM after a graceful exit; we want to print RUSAGE first."""

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        signal.signal(signal.SIGTERM, self.handle_exit)
        signal.signal(signal.SIGINT, self.handle_exit)
        yield


def _peak_rss_mb() -> float:
    # VmHWM of this process's own address space (ru_maxrss can carry the pre-exec
    # parent's peak across fork+exec on Linux)
    for line in Path("/proc/self/status").read_text().splitlines():
        if line.startswith("VmHWM:"):
            return round(int(line.split()[1]) / 1024, 1)
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1)


def main(tmp: Path, overrides: dict[str, Any]) -> None:
    s = settings_for(tmp, **overrides)
    store = JobStore(s.db).init()
    fab = SimFabric(deployed=True)

    def clients(gen: GeneratedEnv) -> tuple[dict[str, Any], dict[str, Any]]:
        return sim_clients(fab), {}

    ctx = ApiContext(
        s, store, "full", lambda e: fab.gen, clients, prechecks_fn=sim_prechecks, git=fake_git
    )
    tokens = {r: create_token(s.token_file, f"perf-{r}", [r])[0] for r in ROLES}
    (tmp / "tokens.json").write_text(json.dumps(tokens))
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    print(f"PORT {sock.getsockname()[1]}", flush=True)
    server = _Server(
        uvicorn.Config(
            create_app(ctx),
            log_level="warning",
            access_log=False,
            backlog=2048,
            timeout_keep_alive=30,
        )
    )
    server.run(sockets=[sock])
    ru = resource.getrusage(resource.RUSAGE_SELF)
    out = {
        "cpu_s": round(ru.ru_utime + ru.ru_stime, 3),
        "peak_rss_mb": _peak_rss_mb(),
    }
    print(f"RUSAGE {json.dumps(out)}", flush=True)


if __name__ == "__main__":
    main(Path(sys.argv[1]), json.loads(sys.argv[2]))
