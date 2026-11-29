"""gNMI discovery and streaming through ``gnmic`` (Slice F).

Order follows docs/project_spec.md "gNMI streaming": verify the service exists,
discover endpoint/TLS/auth, Capabilities, record models/encodings/version, probe
paths, STREAM subscription, initial sync, real update, reconnect.

Nothing here hardcodes a path as known-good: candidate paths are derived from
the advertised models (``sonic-db`` => SONiC DB targets, OpenConfig models =>
OpenConfig candidates) and each is marked VERIFIED only after a Get or a
subscription actually returned data. gnmic is always called with an argument
list; TLS material is passed as file paths (never contents).
"""

from __future__ import annotations

import json
import subprocess
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from ipaddress import IPv4Address
from pathlib import Path
from typing import Any

from netops360.errors import NetOps360Error
from netops360.evidence.redact import redact

DEFAULT_GNMIC = str(Path.home() / ".local/bin/gnmic")
SONIC_DB_TARGETS = ("APPL_DB", "STATE_DB", "COUNTERS_DB", "CONFIG_DB")
# Status words for discovered capabilities.
VERIFIED = "VERIFIED"
FAILED = "FAILED"
UNVERIFIED = "UNVERIFIED"

GnmicRunner = Callable[[list[str], float], tuple[int, str, str]]


class GnmiError(NetOps360Error):
    pass


def gnmic_subprocess_runner(argv: list[str], timeout: float) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(  # noqa: S603 (argument list, no shell)
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise GnmiError(f"gnmic not found at {argv[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise GnmiError(f"gnmic timed out after {timeout:.0f}s") from exc
    return proc.returncode, proc.stdout, proc.stderr


# --------------------------------------------------------------------------- endpoint


@dataclass(frozen=True)
class TlsFiles:
    ca: Path
    cert: Path
    key: Path


@dataclass(frozen=True)
class GnmiEndpoint:
    host: str
    port: int
    tls: TlsFiles | None  # None = plaintext (only for the security finding check)
    server_name: str | None = None

    def __post_init__(self) -> None:
        IPv4Address(self.host)  # addresses only: never a flag-like string
        if not 1 <= self.port <= 65535:
            raise ValueError(f"invalid gNMI port {self.port}")

    @property
    def address(self) -> str:
        return f"{self.host}:{self.port}"


def base_argv(
    endpoint: GnmiEndpoint, *, gnmic: str = DEFAULT_GNMIC, timeout_s: int = 10
) -> list[str]:
    argv = [gnmic, "-a", endpoint.address, "--timeout", f"{timeout_s}s"]
    if endpoint.tls is None:
        argv.append("--insecure")
    else:
        argv += [
            "--tls-ca", str(endpoint.tls.ca),
            "--tls-cert", str(endpoint.tls.cert),
            "--tls-key", str(endpoint.tls.key),
        ]  # fmt: skip
        if endpoint.server_name:
            argv += ["--tls-server-name", endpoint.server_name]
    return argv


# --------------------------------------------------------------------------- parsing


def iter_json_objects(text: str) -> Iterator[Any]:
    """Yield consecutive JSON values from gnmic's multi-line ``--format json`` output."""
    decoder = json.JSONDecoder()
    i, n = 0, len(text)
    while i < n:
        while i < n and text[i].isspace():
            i += 1
        if i >= n:
            return
        try:
            obj, end = decoder.raw_decode(text, i)
        except json.JSONDecodeError:
            # Skip a non-JSON line (gnmic prints a few plain messages).
            nl = text.find("\n", i)
            if nl < 0:
                return
            i = nl + 1
            continue
        yield obj
        i = end


@dataclass(frozen=True)
class Model:
    name: str
    organization: str
    version: str


@dataclass(frozen=True)
class Capabilities:
    gnmi_version: str
    models: tuple[Model, ...]
    encodings: tuple[str, ...]

    @property
    def model_names(self) -> set[str]:
        return {m.name for m in self.models}

    def to_json(self) -> dict[str, Any]:
        return {
            "gnmi_version": self.gnmi_version,
            "encodings": list(self.encodings),
            "models": [
                {"name": m.name, "organization": m.organization, "version": m.version}
                for m in self.models
            ],
        }


def parse_capabilities(text: str) -> Capabilities:
    objs = list(iter_json_objects(text))
    if not objs or not isinstance(objs[0], dict):
        raise GnmiError("Capabilities response is not a JSON object")
    data = objs[0]
    version = data.get("version") or data.get("gNMI_version") or data.get("gnmi-version")
    if not isinstance(version, str):
        raise GnmiError("Capabilities response lacks a gNMI version")
    models = tuple(
        sorted(
            {
                Model(
                    str(m.get("name", "")),
                    str(m.get("organization", "")),
                    str(m.get("version", "")),
                )
                for m in data.get("supported-models", [])
                if isinstance(m, dict) and m.get("name")
            },
            key=lambda m: (m.name, m.version, m.organization),
        )
    )
    encodings = tuple(str(e).upper() for e in data.get("encodings", []))
    return Capabilities(version, models, encodings)


@dataclass(frozen=True)
class Notification:
    """One gnmic JSON notification (an update batch, or a sync marker)."""

    received_mono: float
    sync: bool
    target: str
    timestamp_ns: int | None
    updates: tuple[tuple[str, Any], ...]
    raw: dict[str, Any]

    def values_for(self, path_suffix: str) -> list[Any]:
        return [v for p, v in self.updates if p.endswith(path_suffix)]


def to_notification(obj: Any, received_mono: float) -> Notification | None:
    if not isinstance(obj, dict):
        return None
    if obj.get("sync-response") is True:
        return Notification(received_mono, True, "", None, (), obj)
    updates: list[tuple[str, Any]] = []
    for upd in obj.get("updates", []) or []:
        if not isinstance(upd, dict):
            continue
        for path, value in (upd.get("values") or {}).items():
            updates.append((str(path), value))
    deletes = obj.get("deletes")
    if not updates and not deletes:
        return None
    ts = obj.get("timestamp")
    return Notification(
        received_mono,
        False,
        str(obj.get("target", "")),
        int(ts) if isinstance(ts, int) else None,
        tuple(updates),
        obj,
    )


# --------------------------------------------------------------------------- unary RPCs


@dataclass(frozen=True)
class PathCandidate:
    name: str
    target: str | None  # gNMI prefix target (SONiC DB name) or None for OpenConfig
    path: str
    reason: str  # why it is a candidate (which advertised model)


def candidate_paths(caps: Capabilities, port: str) -> list[PathCandidate]:
    """Candidates derived from advertised models; nothing is assumed to work."""
    out: list[PathCandidate] = []
    if "sonic-db" in caps.model_names:
        why = "model sonic-db advertised (SONiC DB targets)"
        out += [
            PathCandidate("appl-port", "APPL_DB", f"PORT_TABLE/{port}", why),
            PathCandidate("appl-port-wildcard", "APPL_DB", "PORT_TABLE/Ethernet*", why),
            PathCandidate("state-port", "STATE_DB", f"PORT_TABLE/{port}", why),
            PathCandidate("counters-port", "COUNTERS_DB", f"COUNTERS/{port}", why),
            PathCandidate("counters-port-wildcard", "COUNTERS_DB", "COUNTERS/Ethernet*", why),
            PathCandidate("config-port", "CONFIG_DB", f"PORT/{port}", why),
        ]
    if "openconfig-interfaces" in caps.model_names:
        out.append(
            PathCandidate(
                "oc-interface-state",
                None,
                f"/openconfig-interfaces:interfaces/interface[name={port}]/state",
                "model openconfig-interfaces advertised",
            )
        )
    return out


@dataclass
class ProbeResult:
    candidate: PathCandidate
    status: str
    detail: str
    sample: Any = None


class GnmiClient:
    def __init__(
        self,
        endpoint: GnmiEndpoint,
        *,
        gnmic: str = DEFAULT_GNMIC,
        runner: GnmicRunner = gnmic_subprocess_runner,
        timeout_s: int = 10,
    ) -> None:
        self.endpoint = endpoint
        self.gnmic = gnmic
        self._run = runner
        self.timeout_s = timeout_s
        self.calls: list[dict[str, Any]] = []

    def _call(self, args: Sequence[str]) -> tuple[int, str, str]:
        argv = [*base_argv(self.endpoint, gnmic=self.gnmic, timeout_s=self.timeout_s), *args]
        start = time.monotonic()
        rc, out, err = self._run(argv, self.timeout_s + 10.0)
        self.calls.append(
            {
                "argv": argv,
                "rc": rc,
                "duration_s": round(time.monotonic() - start, 3),
                "stderr": redact(err)[-2000:],
            }
        )
        return rc, out, err

    def capabilities(self) -> Capabilities:
        rc, out, err = self._call(["capabilities", "--format", "json"])
        if rc != 0:
            raise GnmiError(f"Capabilities failed (rc={rc}): {_last_line(err or out)}")
        return parse_capabilities(out)

    def get(self, target: str | None, path: str, encoding: str = "json_ietf") -> list[Any]:
        args = ["get", "--format", "json", "--encoding", encoding, "--path", path]
        if target:
            args += ["--target", target]
        rc, out, err = self._call(args)
        if rc != 0:
            raise GnmiError(_last_line(err or out))
        # gnmic prints a Get response as a JSON array of notifications.
        objs: list[Any] = []
        for obj in iter_json_objects(out):
            objs.extend(obj if isinstance(obj, list) else [obj])
        return objs

    def probe(self, candidates: Sequence[PathCandidate]) -> list[ProbeResult]:
        results: list[ProbeResult] = []
        for cand in candidates:
            try:
                objs = self.get(cand.target, cand.path)
            except GnmiError as exc:
                results.append(ProbeResult(cand, FAILED, str(exc)))
                continue
            # An empty value (e.g. {} for an unsupported wildcard) is not data.
            values = [
                v
                for o in objs
                if isinstance(o, dict)
                for u in o.get("updates", []) or []
                for v in (u.get("values") or {}).values()
                if v not in (None, "", {}, [])
            ]
            if values:
                results.append(ProbeResult(cand, VERIFIED, f"{len(values)} value(s)", values[0]))
            else:
                results.append(ProbeResult(cand, FAILED, "no values returned"))
        return results


def _last_line(text: str) -> str:
    lines = [ln for ln in redact(text).strip().splitlines() if ln.strip()]
    return lines[-1][:300] if lines else "no output"


# --------------------------------------------------------------------------- streaming


@dataclass(frozen=True)
class Subscription:
    name: str
    target: str | None
    paths: tuple[str, ...]
    stream_mode: str  # "on-change" | "sample"
    sample_interval_s: int | None = None

    def __post_init__(self) -> None:
        if self.stream_mode not in ("on-change", "sample"):
            raise ValueError(f"unsupported stream mode {self.stream_mode!r}")
        if self.stream_mode == "sample":
            if self.sample_interval_s is None or self.sample_interval_s < 1:
                raise ValueError("SAMPLE needs sample_interval_s >= 1 (sonic-gnmi minimum 1 s)")
        elif self.sample_interval_s is not None:
            raise ValueError("ON_CHANGE takes no sample interval")
        if not self.paths:
            raise ValueError("subscription needs at least one path")

    def argv(self) -> list[str]:
        args = ["subscribe", "--mode", "stream", "--stream-mode", self.stream_mode]
        if self.target:
            args += ["--target", self.target]
        for p in self.paths:
            args += ["--path", p]
        if self.sample_interval_s is not None:
            args += ["--sample-interval", f"{self.sample_interval_s}s"]
        return args


@dataclass
class StreamLog:
    received_mono: float
    line: str


@dataclass
class GnmiStream:
    """A running ``gnmic subscribe`` process with parsed, timestamped output."""

    subscription: Subscription
    argv: list[str]
    proc: subprocess.Popen[str] | None = None
    notifications: list[Notification] = field(default_factory=list)
    logs: list[StreamLog] = field(default_factory=list)
    _cond: threading.Condition = field(default_factory=threading.Condition)
    _threads: list[threading.Thread] = field(default_factory=list)

    @classmethod
    def start(
        cls,
        endpoint: GnmiEndpoint,
        subscription: Subscription,
        *,
        gnmic: str = DEFAULT_GNMIC,
        retry_s: int = 5,
        popen: Callable[..., subprocess.Popen[str]] = subprocess.Popen,
    ) -> GnmiStream:
        argv = [
            *base_argv(endpoint, gnmic=gnmic),
            "--format", "json", "--log", "--retry", f"{retry_s}s",
            *subscription.argv(),
        ]  # fmt: skip
        stream = cls(subscription, argv)
        stream.proc = popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        stream._threads = [
            threading.Thread(target=stream._read_stdout, daemon=True),
            threading.Thread(target=stream._read_stderr, daemon=True),
        ]
        for t in stream._threads:
            t.start()
        return stream

    def _read_stdout(self) -> None:
        assert self.proc is not None and self.proc.stdout is not None  # noqa: S101
        decoder = json.JSONDecoder()
        buf = ""
        for line in self.proc.stdout:
            buf += line
            while True:
                stripped = buf.lstrip()
                if not stripped:
                    buf = ""
                    break
                try:
                    obj, end = decoder.raw_decode(stripped)
                except json.JSONDecodeError:
                    break  # incomplete object: wait for more lines
                buf = stripped[end:]
                note = to_notification(obj, time.monotonic())
                if note is not None:
                    with self._cond:
                        self.notifications.append(note)
                        self._cond.notify_all()

    def _read_stderr(self) -> None:
        assert self.proc is not None and self.proc.stderr is not None  # noqa: S101
        for line in self.proc.stderr:
            with self._cond:
                self.logs.append(StreamLog(time.monotonic(), redact(line.rstrip())))
                self._cond.notify_all()

    def wait_for(
        self, predicate: Callable[[Notification], bool], timeout_s: float, *, after: float = 0.0
    ) -> Notification | None:
        """First notification received after monotonic ``after`` that matches."""
        deadline = time.monotonic() + timeout_s
        with self._cond:
            while True:
                for n in self.notifications:
                    if n.received_mono >= after and predicate(n):
                        return n
                remaining = deadline - time.monotonic()
                if remaining <= 0 or (self.proc is not None and self.proc.poll() is not None):
                    return None
                self._cond.wait(min(remaining, 0.5))

    def wait_sync(self, timeout_s: float, *, after: float = 0.0) -> Notification | None:
        return self.wait_for(lambda n: n.sync, timeout_s, after=after)

    def syncs(self) -> list[Notification]:
        with self._cond:
            return [n for n in self.notifications if n.sync]

    def stop(self) -> int | None:
        if self.proc is None:
            return None
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=10)
        for t in self._threads:
            t.join(timeout=5)
        return self.proc.returncode

    def transcript(self, max_items: int = 200) -> dict[str, Any]:
        """JSON-serialisable record for evidence (times relative to the first item)."""
        with self._cond:
            items = list(self.notifications)
            logs = list(self.logs)
        t0 = min([n.received_mono for n in items] + [lg.received_mono for lg in logs] or [0.0])
        return {
            "argv": self.argv,
            "subscription": self.subscription.name,
            "notifications_total": len(items),
            "notifications": [
                {
                    "t_s": round(n.received_mono - t0, 3),
                    "sync": n.sync,
                    "target": n.target,
                    "updates": [[p, v] for p, v in n.updates],
                }
                for n in items[:max_items]
            ],
            "gnmic_log": [f"{lg.received_mono - t0:9.3f} {lg.line}" for lg in logs[-max_items:]],
        }
