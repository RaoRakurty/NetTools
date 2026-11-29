"""Measurement helpers for fault scenarios: state pollers and continuous pings.

Durations use the injected monotonic clock. Resolution is bounded by the poll
interval plus one ``docker exec`` round trip, and ping loss is inferred from
busybox sequence gaps at the configured interval; both limits are recorded in
the evidence bundle.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from ipaddress import IPv4Address
from typing import Any

from netops360.errors import CommandError, NetOps360Error
from netops360.lab.host_client import HostClient
from netops360.sonic.parsers import parse_ping, parse_ping_seqs

Clock = Callable[[], float]
Sleep = Callable[[float], None]


# --------------------------------------------------------------------------- pollers


@dataclass
class PollResult:
    name: str
    matched: bool
    elapsed_s: float | None  # t0 -> first observation satisfying the predicate
    polls: int
    errors: int
    transitions: list[dict[str, Any]]  # [{"t_s": .., "value": ..}] on every change
    last_value: Any

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "matched": self.matched,
            "elapsed_s": None if self.elapsed_s is None else round(self.elapsed_s, 3),
            "polls": self.polls,
            "errors": self.errors,
            "transitions": self.transitions,
            "last_value": self.last_value,
        }


@dataclass(frozen=True)
class PollSpec:
    name: str
    probe: Callable[[], Any]  # read-only observation, must return JSON-able data
    predicate: Callable[[Any], bool]


def poll_until(
    spec: PollSpec,
    *,
    t0: float,
    timeout_s: float,
    interval_s: float,
    clock: Clock,
    sleep: Sleep,
    stop: threading.Event | None = None,
) -> PollResult:
    """Observe until the predicate holds, the timeout elapses or ``stop`` is set."""
    transitions: list[dict[str, Any]] = []
    polls = errors = 0
    last: Any = None
    while True:
        try:
            value = spec.probe()
        except (CommandError, NetOps360Error) as exc:
            errors += 1
            value = {"error": str(exc)[:200]}
        now = clock()
        polls += 1
        if polls == 1 or value != last:
            transitions.append({"t_s": round(now - t0, 3), "value": value})
        last = value
        if "error" not in (value if isinstance(value, dict) else {}) and spec.predicate(value):
            return PollResult(spec.name, True, now - t0, polls, errors, transitions, value)
        if now - t0 >= timeout_s or (stop is not None and stop.is_set()):
            return PollResult(spec.name, False, None, polls, errors, transitions, value)
        sleep(interval_s)


class PollerGroup:
    """Run several :func:`poll_until` loops concurrently (one thread each)."""

    def __init__(
        self,
        specs: list[PollSpec],
        *,
        t0: float,
        timeout_s: float,
        interval_s: float,
        clock: Clock,
        sleep: Sleep,
    ) -> None:
        self.stop = threading.Event()
        self._pool = ThreadPoolExecutor(max_workers=max(1, len(specs)), thread_name_prefix="poll")
        self._futures: list[Future[PollResult]] = [
            self._pool.submit(
                poll_until,
                s,
                t0=t0,
                timeout_s=timeout_s,
                interval_s=interval_s,
                clock=clock,
                sleep=sleep,
                stop=self.stop,
            )
            for s in specs
        ]

    def wait(self) -> list[PollResult]:
        try:
            return [f.result() for f in self._futures]
        finally:
            self._pool.shutdown(wait=True)

    def abort(self) -> list[PollResult]:
        self.stop.set()
        return self.wait()


def converged_at(results: list[PollResult]) -> float | None:
    """Latest first-match time across pollers, or None if any never matched."""
    if not results or not all(r.matched for r in results):
        return None
    return max(r.elapsed_s or 0.0 for r in results)


# --------------------------------------------------------------------------- pings


@dataclass(frozen=True)
class PingChunk:
    started: float  # monotonic, just before the ping process was launched
    count: int
    transmitted: int
    received_seqs: frozenset[int]
    returncode: int


@dataclass
class PingStream:
    """Back-to-back ``ping -c CHUNK -i INTERVAL`` runs from a host data IP until stopped."""

    host: HostClient
    src_ip: IPv4Address
    dst_ip: IPv4Address
    label: str
    interval_s: float
    chunk: int
    clock: Clock
    chunks: list[PingChunk] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    _stop: threading.Event = field(default_factory=threading.Event)
    _thread: threading.Thread | None = None

    def argv(self) -> list[str]:
        return [
            "ping",
            "-c",
            str(self.chunk),
            "-i",
            str(self.interval_s),
            "-W",
            "1",
            "-I",
            str(self.src_ip),
            str(self.dst_ip),
        ]

    def run_one(self) -> PingChunk:
        started = self.clock()
        res = self.host.transport.run(self.argv(), timeout=self.chunk * self.interval_s + 30)
        transmitted, _ = parse_ping(res.stdout)
        c = PingChunk(started, self.chunk, transmitted, parse_ping_seqs(res.stdout), res.returncode)
        self.chunks.append(c)
        return c

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.run_one()
            except NetOps360Error as exc:
                self.errors.append(str(exc)[:200])
                self._stop.wait(self.interval_s)

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name=f"ping-{self.label}", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Stop after the current chunk completes (so the last chunk is whole)."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join()


@dataclass(frozen=True)
class Probe:
    t_s: float  # send time relative to t0 (approximate: chunk start + seq * interval)
    ok: bool


def probes(chunks: list[PingChunk], interval_s: float, t0: float) -> list[Probe]:
    """Every echo request in send order. A chunk whose ping exited early (transmitted <
    count) contributes only the probes it actually sent."""
    out: list[Probe] = []
    for c in sorted(chunks, key=lambda c: c.started):
        sent = c.transmitted if c.transmitted else 0
        for seq in range(sent):
            out.append(Probe(c.started + seq * interval_s - t0, seq in c.received_seqs))
    return out


def loss_summary(
    ps: list[Probe], interval_s: float, start_s: float | None = None, end_s: float | None = None
) -> dict[str, Any]:
    """Loss within [start_s, end_s): totals and windows of consecutive lost probes."""
    sel = [
        p for p in ps if (start_s is None or p.t_s >= start_s) and (end_s is None or p.t_s < end_s)
    ]
    windows: list[dict[str, Any]] = []
    run: list[Probe] = []
    for p in [*sel, Probe(float("inf"), True)]:
        if not p.ok:
            run.append(p)
            continue
        if run:
            windows.append(
                {
                    "start_s": round(run[0].t_s, 3),
                    "end_s": round(run[-1].t_s + interval_s, 3),
                    "lost": len(run),
                    "duration_s": round(run[-1].t_s - run[0].t_s + interval_s, 3),
                }
            )
            run = []
    lost = sum(1 for p in sel if not p.ok)
    return {
        "sent": len(sel),
        "received": len(sel) - lost,
        "lost": lost,
        "loss_windows": windows,
        "max_window_s": max((w["duration_s"] for w in windows), default=0.0),
        "first_loss_s": windows[0]["start_s"] if windows else None,
        "last_loss_s": round(max(p.t_s for p in sel if not p.ok), 3) if lost else None,
    }
