"""Child process for the synthetic-generation perf test (run as a script).

Usage: ``python gen_worker.py <switches>``. Prints one JSON object: per-stage wall
times, file count/bytes, the manifest digest, and this process's own CPU time
(``getrusage``) and peak RSS (``VmHWM``), so every size is measured in a
fresh interpreter and peak memory is not inherited from a previous size.
"""

from __future__ import annotations

import hashlib
import json
import resource
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from perf_synthetic import ENV, shape, synthetic_intent

from netops360.domain.derive import build_environment, build_expectations
from netops360.domain.validation import validate_intent
from netops360.inventory.loader import intent_digest, parse_intent
from netops360.rendering.generator import MANIFEST, render_environment


def _peak_rss_mb() -> float:
    """VmHWM of this process's own address space.

    ``ru_maxrss`` is NOT used: on Linux it can carry the forking parent's peak
    across fork+exec (observed: 965 MB reported for the 5-switch child when the
    pytest parent held the 500-switch targets).
    """
    for line in Path("/proc/self/status").read_text().splitlines():
        if line.startswith("VmHWM:"):
            return round(int(line.split()[1]) / 1024, 1)
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 1)


def main(switches: int) -> dict[str, object]:
    stages: dict[str, float] = {}

    def timed(name: str, fn):  # type: ignore[no-untyped-def]
        t0 = time.monotonic()
        out = fn()
        stages[name] = round(time.monotonic() - t0, 4)
        return out

    raw = timed("synthesize", lambda: synthetic_intent(switches))
    bundle = timed("schema", lambda: parse_intent(raw))
    violations = timed("validate", lambda: validate_intent(bundle))
    if violations:
        return {"error": f"{len(violations)} violations", "first": [str(v) for v in violations[:5]]}
    model = timed("derive_model", lambda: build_environment(bundle, ENV))
    timed("derive_expectations", lambda: build_expectations(model))
    digest = intent_digest(bundle)
    # the real entry point (derive + render + manifest), used by `netops generate`;
    # it re-derives the model and expectations internally
    files = timed("render_environment", lambda: render_environment(bundle, ENV))
    ru = resource.getrusage(resource.RUSAGE_SELF)
    sizes: dict[str, int] = {}
    for path, data in files.items():
        key = path.split("/")[0] if "/" in path else path
        if path.startswith("validation/"):
            key = path
        sizes[key] = sizes.get(key, 0) + len(data)
    return {
        "shape": shape(switches),
        "stages_s": stages,
        "pipeline_s": round(
            stages["schema"] + stages["validate"] + stages["render_environment"], 4
        ),
        "files": len(files),
        "bytes": sum(len(d) for d in files.values()),
        "bytes_by_area": dict(sorted(sizes.items())),
        "manifest_sha256": hashlib.sha256(files[MANIFEST]).hexdigest(),
        "intent_sha256": digest,
        "cpu_s": round(ru.ru_utime + ru.ru_stime, 3),
        "peak_rss_mb": _peak_rss_mb(),
    }


if __name__ == "__main__":
    print(json.dumps(main(int(sys.argv[1])), sort_keys=True))
