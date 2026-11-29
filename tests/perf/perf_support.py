"""Measurement helpers shared by the perf tests (wall, CPU, peak RSS)."""

from __future__ import annotations

import os
import resource
import time
from dataclasses import dataclass, field
from typing import Any

DEFAULT_SIZES = (5, 50, 500)


def perf_sizes() -> list[int]:
    raw = os.environ.get("NETOPS360_PERF_SIZES", "")
    if not raw.strip():
        return list(DEFAULT_SIZES)
    return sorted({int(x) for x in raw.split(",") if x.strip()})


def rusage() -> dict[str, float]:
    ru = resource.getrusage(resource.RUSAGE_SELF)
    return {"cpu_s": ru.ru_utime + ru.ru_stime, "maxrss_mb": ru.ru_maxrss / 1024.0}


@dataclass
class Measure:
    """Wall (monotonic), process CPU and process peak RSS around a block."""

    wall_s: float = 0.0
    cpu_s: float = 0.0
    peak_rss_mb: float = 0.0
    _t0: float = field(default=0.0, repr=False)
    _c0: float = field(default=0.0, repr=False)


class Recorder:
    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []

    def add(self, test: str, size: int | None, **metrics: Any) -> None:
        self.records.append({"test": test, "size": size, **metrics})

    @staticmethod
    def measure() -> _MeasureCtx:
        return _MeasureCtx()


class _MeasureCtx:
    def __enter__(self) -> Measure:
        self.m = Measure()
        self.m._t0 = time.monotonic()
        self.m._c0 = rusage()["cpu_s"]
        return self.m

    def __exit__(self, *exc: object) -> None:
        ru = rusage()
        self.m.wall_s = time.monotonic() - self.m._t0
        self.m.cpu_s = ru["cpu_s"] - self.m._c0
        self.m.peak_rss_mb = ru["maxrss_mb"]


RECORDER = Recorder()
