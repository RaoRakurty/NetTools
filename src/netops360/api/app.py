"""NetOps360 HTTP API (FastAPI). Binds 127.0.0.1 by default (ADR-0013).

The API never performs network writes: ``POST /plans/{id}/execute`` only queues
the durable job (202 + job id); the worker executes it. Reads of device state
go through SonicClient (docker exec, read-only commands). Plan creation reads
device state synchronously (no writes).

Cross-cutting: bearer-token auth with roles, X-Request-ID correlation ids,
request body size limit, structured errors, request metrics, audit log of every
authz decision and every state-changing call.

Hardening (security review F5/F6/F7/F9/F10/F11/F16): authentication failures are
throttled per client IP before any token check and audited at most once per client
per window (in-memory counters + Prometheus metrics for the rest), so unauthenticated
traffic cannot grow the append-only DB or starve the worker; ``/ready`` details need
a token; viewers get job steps without details and every served diff/detail is
redacted; idempotency keys are scoped to (identity, endpoint) and compared with the
request; device command errors are not echoed to clients.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
import uuid
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from prometheus_client import CollectorRegistry, Counter, Histogram, generate_latest
from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily
from prometheus_client.registry import Collector
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from netops360.api.auth import READ_ROLES, Principal, TokenFileError, TokenVerifier
from netops360.config import Settings
from netops360.errors import CommandError, NetOps360Error, TransportError
from netops360.evidence.bundle import EvidenceRecorder
from netops360.evidence.redact import redact, redact_obj
from netops360.incidents.models import AmWebhook, IncidentState
from netops360.incidents.service import IncidentService, reconcile_all
from netops360.incidents.store import IncidentStore
from netops360.jobs.states import JobState
from netops360.jobs.store import (
    ApprovalError,
    ApprovalExpiredError,
    JobStore,
    LockUnavailableError,
    NotFoundError,
    ReplayError,
    StoreError,
    TamperError,
)
from netops360.lab.generated import GeneratedEnv
from netops360.lab.host_client import HostClient
from netops360.planning.builder import PlanningError, build_plan, resolve_targets
from netops360.planning.prechecks import device_prechecks
from netops360.remediation.prechecks import remediation_prechecks
from netops360.sonic.client import SonicClient
from netops360.sonic.configdb import compute_patch
from netops360.sonic.frr_config import compute_delta, parse_frr_config
from netops360.transports.base import RecordingTransport
from netops360.validation.live import ROUTE_VIEWS, observe_view

ClientFactory = Callable[[GeneratedEnv], tuple[dict[str, SonicClient], dict[str, HostClient]]]
GenLoader = Callable[[str], GeneratedEnv]
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_KEY_RE = re.compile(r"^[A-Za-z0-9._:-]{8,128}$")
_ID_RE = re.compile(r"^[0-9a-f]{32}$")
log = logging.getLogger("netops360.api")
# Roles that may see job step details and full results (viewers get a summary).
DETAIL_ROLES = frozenset({"operator", "approver", "executor"})
VIEWER_RESULT_KEYS = ("final_state", "writes_issued", "touched_devices", "evidence")


# ---------------------------------------------------------------------------- models


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PlanRequest(_Body):
    env: str | None = None
    targets: str | list[str] = "all"
    expiry_s: int | None = Field(default=None, ge=30, le=86400)


class ApproveRequest(_Body):
    plan_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    reason: str = Field(default="", max_length=500)
    ttl_s: int | None = Field(default=None, ge=1, le=86400)


class ExecuteRequest(_Body):
    approval_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")


class MaintenanceRequest(_Body):
    devices: list[str] = Field(min_length=1, max_length=16)
    duration_s: int = Field(ge=60, le=7 * 86400)
    reason: str = Field(min_length=1, max_length=500)


class IncidentAckRequest(_Body):
    note: str = Field(default="", max_length=500)


class IncidentCloseRequest(_Body):
    reason: str = Field(min_length=1, max_length=500)


class ValidationRequest(_Body):
    suite: str = Field(default="full", pattern=r"^(full|change)$")
    env: str | None = None


# ---------------------------------------------------------------------------- errors


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def _err_body(code: str, message: str, request_id: str) -> dict[str, Any]:
    return {"error": {"code": code, "message": message, "request_id": request_id}}


def store_error(exc: StoreError) -> ApiError:  # noqa: PLR0911
    if isinstance(exc, NotFoundError):
        return ApiError(404, "not_found", str(exc))
    if isinstance(exc, TamperError):
        return ApiError(409, "plan_tampered", str(exc))
    if isinstance(exc, ReplayError):
        return ApiError(409, "replay_rejected", str(exc))
    if isinstance(exc, ApprovalExpiredError):
        return ApiError(409, "approval_expired", str(exc))
    if isinstance(exc, ApprovalError):
        return ApiError(409, "approval_refused", str(exc))
    if isinstance(exc, LockUnavailableError):
        return ApiError(409, "locked", str(exc))
    return ApiError(409, "refused", str(exc))


# ---------------------------------------------------------------------------- middleware


class BodyLimitMiddleware:
    """Reject request bodies above ``limit`` bytes (Content-Length or streamed).

    ``overrides`` maps exact paths to their own limit (the Alertmanager webhook);
    ``on_reject(path)`` is called for every rejection (webhook rejection metrics)."""

    def __init__(
        self,
        app: ASGIApp,
        limit: int,
        overrides: dict[str, int] | None = None,
        on_reject: Callable[[str], None] | None = None,
    ) -> None:
        self.app, self.default_limit = app, limit
        self.overrides = overrides or {}
        self.on_reject = on_reject

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        # Per-request local (F9): the middleware instance is shared by concurrent requests.
        limit = self.overrides.get(str(scope.get("path", "")), self.default_limit)
        for k, v in scope.get("headers", []):
            if k == b"content-length" and v.isdigit() and int(v) > limit:
                await self._reject(scope, send, limit)
                return
        # Buffer the (small, bounded) body before the app sees it; abort past the limit.
        messages: list[Message] = []
        seen = 0
        while True:
            msg = await receive()
            messages.append(msg)
            if msg["type"] != "http.request":
                break
            seen += len(msg.get("body", b""))
            if seen > limit:
                await self._reject(scope, send, limit)
                return
            if not msg.get("more_body", False):
                break
        replay = iter(messages)

        async def replayed() -> Message:
            try:
                return next(replay)
            except StopIteration:
                return await receive()

        await self.app(scope, replayed, send)

    async def _reject(self, scope: Scope, send: Send, limit: int) -> None:
        if self.on_reject is not None:
            self.on_reject(str(scope.get("path", "")))
        rid = scope.get("state", {}).get("request_id", "")
        resp = JSONResponse(
            _err_body("body_too_large", f"request body exceeds {limit} bytes", rid), 413
        )
        await resp(scope, _empty, send)


async def _empty() -> Message:
    return {"type": "http.disconnect"}


# ---------------------------------------------------------------------------- metrics


class JobMetrics(Collector):
    def __init__(self, store: JobStore, settings: Settings) -> None:
        self.store, self.settings = store, settings

    def collect(self) -> Iterator[GaugeMetricFamily]:
        try:
            m = self.store.metrics_snapshot(self.settings.job_stuck_after_s)
        except Exception:
            g = GaugeMetricFamily("netops_job_store_up", "Job store readable (1) or not (0)")
            g.add_metric([], 0.0)
            yield g
            return
        up = GaugeMetricFamily("netops_job_store_up", "Job store readable (1) or not (0)")
        up.add_metric([], 1.0)
        yield up
        jobs = GaugeMetricFamily("netops_jobs_total", "Jobs by current state", labels=["state"])
        for st in JobState:
            jobs.add_metric([str(st)], float(m["jobs_by_state"].get(str(st), 0)))
        yield jobs
        for name, key, help_ in (
            ("netops_jobs_stuck", "jobs_stuck", "Executing jobs with expired lease/no progress"),
            (
                "netops_jobs_recovery_required",
                "jobs_recovery_required",
                "RECOVERY_REQUIRED jobs not yet resolved by an operator",
            ),
            ("netops_active_locks", "active_locks", "Device locks currently held"),
            (
                "netops_worker_heartbeat_timestamp_seconds",
                "worker_heartbeat",
                "Last heartbeat of a running worker (unix seconds, 0 = none)",
            ),
            (
                "netops_worker_expected",
                "worker_expected",
                "1 when a worker is needed now (queued/executing jobs or validation runs)",
            ),
        ):
            g = GaugeMetricFamily(name, help_)
            g.add_metric([], float(m[key]))
            yield g
        hi = GaugeMetricFamily(
            "netops_worker_heartbeat_interval_seconds",
            "Configured worker heartbeat interval (worker_heartbeat_s)",
        )
        hi.add_metric([], float(self.settings.worker_heartbeat_s))
        yield hi
        c = GaugeMetricFamily(
            "netops_lock_failures_total", "Lock acquisition / fencing failures (monotonic)"
        )
        c.add_metric([], float(m["lock_failures_total"]))
        yield c


class IncidentMetrics(Collector):
    """Slice G metrics, read from the store (so counters survive API restarts)."""

    def __init__(self, inc: IncidentStore) -> None:
        self.inc = inc

    def collect(self) -> Iterator[GaugeMetricFamily | CounterMetricFamily]:
        try:
            m = self.inc.metrics_snapshot()
        except Exception:
            return
        g = GaugeMetricFamily(
            "netops_incidents_open", "Incidents not yet CLOSED, by state", labels=["state"]
        )
        for st in IncidentState:
            if st is not IncidentState.CLOSED:
                g.add_metric([str(st)], float(m["incidents_by_state"].get(str(st), 0)))
        yield g
        oldest = GaugeMetricFamily(
            "netops_incident_oldest_open_created_timestamp_seconds",
            "Creation time of the oldest incident not yet CLOSED (unix seconds, 0 = none)",
        )
        oldest.add_metric([], float(m["oldest_open_created"]))
        yield oldest
        ctr = m["counters"]
        for name, help_ in (
            ("webhook_received_total", "Alertmanager webhook deliveries accepted for processing"),
            (
                "webhook_deduplicated_total",
                "Alert events not applied: duplicate, replayed delivery, stale or out-of-order",
            ),
        ):
            c = CounterMetricFamily(f"netops_{name}", help_)
            c.add_metric([], float(ctr.get(name, 0)))
            yield c
        rej = CounterMetricFamily(
            "netops_webhook_rejected_total",
            "Rejected webhook requests by reason",
            labels=["reason"],
        )
        reasons = {
            "unauthenticated",
            "forbidden",
            "rate_limited",
            "invalid_schema",
            "body_too_large",
        }
        reasons |= {k.split(":", 1)[1] for k in ctr if k.startswith("webhook_rejected_total:")}
        for r in sorted(reasons):
            rej.add_metric([r], float(ctr.get(f"webhook_rejected_total:{r}", 0)))
        yield rej
        ev = CounterMetricFamily(
            "netops_alert_events_total", "Alert events by ingest outcome", labels=["outcome"]
        )
        for k, v in sorted(ctr.items()):
            if k.startswith("alert_events_total:"):
                ev.add_metric([k.split(":", 1)[1]], float(v))
        yield ev
        att = CounterMetricFamily(
            "netops_remediation_attempts_total",
            "Executed remediation jobs by action and result (job state; in-flight states too)",
            labels=["action", "result"],
        )
        for (action, result), n in sorted(m["attempts"].items()):
            att.add_metric([action, result], float(n))
        yield att


class TokenBucket:
    """Per-source token bucket (in memory; resets with the process)."""

    def __init__(
        self, rate: float, burst: int, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self.rate, self.burst, self.clock = rate, float(burst), clock
        self._state: dict[str, tuple[float, float]] = {}
        self._lock = threading.Lock()

    def allow(self, key: str) -> bool:
        with self._lock:
            now = self.clock()
            tokens, last = self._state.get(key, (self.burst, now))
            tokens = min(self.burst, tokens + (now - last) * self.rate)
            ok = tokens >= 1.0
            self._state[key] = (tokens - 1.0 if ok else tokens, now)
            return ok


class AuthFailureGuard:
    """Pre-auth throttle and bounded audit for authentication failures (F5).

    * Each client IP has a token bucket that only failures drain. While it is empty the
      client gets 429 before its token is even checked, and nothing touches the DB.
    * Of the failures that are let through, at most one per client per ``window_s``
      becomes an audit row; it carries the number suppressed since the previous row.
    * State is bounded (``max_clients``; idle entries are evicted first).
    """

    def __init__(
        self,
        rate: float,
        burst: int,
        window_s: float,
        *,
        max_clients: int = 4096,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.rate, self.burst, self.window_s, self.clock = rate, float(burst), window_s, clock
        self.max_clients = max_clients
        self._bucket: dict[str, tuple[float, float]] = {}
        self._window: dict[str, tuple[float, int]] = {}
        self._lock = threading.Lock()

    def _tokens(self, ip: str, now: float) -> float:
        tokens, last = self._bucket.get(ip, (self.burst, now))
        return min(self.burst, tokens + (now - last) * self.rate)

    def throttled(self, ip: str) -> bool:
        with self._lock:
            return self._tokens(ip, self.clock()) < 1.0

    def _evict(self, now: float) -> None:
        if len(self._bucket) < self.max_clients:
            return
        idle = [k for k in self._bucket if self._tokens(k, now) >= self.burst]
        for k in idle or sorted(self._bucket, key=lambda k: self._bucket[k][1])[:1]:
            self._bucket.pop(k, None)
            self._window.pop(k, None)

    def failure(self, ip: str) -> int | None:
        """Count one failure. Returns the suppressed count to put in an audit row now,
        or None when this failure is only counted (a row was written this window)."""
        with self._lock:
            now = self.clock()
            self._evict(now)
            self._bucket[ip] = (max(0.0, self._tokens(ip, now) - 1.0), now)
            start, suppressed = self._window.get(ip, (-1e18, 0))
            if now - start >= self.window_s:
                self._window[ip] = (now, 0)
                return suppressed
            self._window[ip] = (start, suppressed + 1)
            return None


def _client(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _bearer(authorization: str | None) -> str | None:
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    return None


# ---------------------------------------------------------------------------- app


@dataclass
class ApiContext:
    settings: Settings
    store: JobStore
    env: str
    gen_loader: GenLoader
    client_factory: ClientFactory
    prechecks_fn: Callable[..., Any] = device_prechecks
    remediation_prechecks_fn: Callable[..., Any] = remediation_prechecks
    git: Callable[..., dict[str, Any]] | None = None
    verifier: TokenVerifier = field(init=False)
    incidents: IncidentService = field(init=False)

    def __post_init__(self) -> None:
        self.verifier = TokenVerifier(self.settings.token_file)
        # F3: the server's profile pins the self-approval policy in the DB; every
        # approval path (API, CLI) reads it from there, never from the request.
        self.store.pin_self_approval_policy(
            self.settings.allow_self_approval, "api", f"api profile {self.settings.profile}"
        )
        self.incidents = IncidentService(
            self.store,
            self.settings,
            gen_loader=self.gen_loader,
            switch_factory=self.recorded_switches,
            prechecks_fn=self.remediation_prechecks_fn,
            git=self.git,
        )

    def recorded_switches(
        self, gen: GeneratedEnv, rec: EvidenceRecorder | None
    ) -> dict[str, SonicClient]:
        switches, _ = self.client_factory(gen)
        if rec is None:
            return switches
        return {
            n: SonicClient(RecordingTransport(c.transport, rec.record_command))
            for n, c in switches.items()
        }

    def gen(self, env: str | None = None) -> GeneratedEnv:
        try:
            return self.gen_loader(env or self.env)
        except NetOps360Error as exc:
            raise ApiError(503, "generated_stale", f"fail closed: {exc}") from None

    def switch(self, device: str) -> tuple[GeneratedEnv, SonicClient]:
        gen = self.gen()
        if device not in {d.name for d in gen.switches()}:
            raise ApiError(404, "unknown_device", f"no switch {device!r} in {gen.env}")
        switches, _ = self.client_factory(gen)
        return gen, switches[device]


def create_app(ctx: ApiContext) -> FastAPI:
    app = FastAPI(title="NetOps360 API", version="0.1.0")
    registry = CollectorRegistry()
    req_count = Counter(
        "netops_api_requests_total",
        "API requests",
        ["method", "route", "status"],
        registry=registry,
    )
    req_latency = Histogram(
        "netops_api_request_duration_seconds",
        "API request latency",
        ["method", "route"],
        registry=registry,
    )
    registry.register(JobMetrics(ctx.store, ctx.settings))
    store = ctx.store
    svc = ctx.incidents
    inc = svc.inc
    registry.register(IncidentMetrics(inc))
    webhook_path = "/api/v1/alerts/webhook"
    bucket = TokenBucket(ctx.settings.webhook_rate_per_s, ctx.settings.webhook_burst)
    guard = AuthFailureGuard(
        ctx.settings.api_auth_fail_rate_per_s,
        ctx.settings.api_auth_fail_burst,
        ctx.settings.api_auth_audit_window_s,
    )
    auth_failures = Counter(
        "netops_api_auth_failures_total",
        "Authentication failures (in memory; audit rows are rate-bounded)",
        ["outcome"],
        registry=registry,
    )

    def body_rejected(path: str) -> None:
        if path == webhook_path:
            inc.record_rejection("body_too_large")

    app.add_middleware(
        BodyLimitMiddleware,
        limit=ctx.settings.api_body_limit_bytes,
        overrides={webhook_path: ctx.settings.webhook_body_limit_bytes},
        on_reject=body_rejected,
    )

    @app.middleware("http")
    async def correlation(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        rid = request.headers.get("x-request-id", "")
        if not _REQUEST_ID_RE.fullmatch(rid):
            rid = uuid.uuid4().hex
        request.state.request_id = rid
        t0 = time.monotonic()
        response = await call_next(request)
        route = request.scope.get("route")
        path = getattr(route, "path", "unmatched")
        req_count.labels(request.method, path, str(response.status_code)).inc()
        req_latency.labels(request.method, path).observe(time.monotonic() - t0)
        response.headers["X-Request-ID"] = rid
        return response

    def rid(request: Request) -> str:
        return str(getattr(request.state, "request_id", ""))

    @app.exception_handler(ApiError)
    async def api_error(request: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse(_err_body(exc.code, exc.message, rid(request)), exc.status)

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException) -> JSONResponse:
        return JSONResponse(_err_body("http_error", str(exc.detail), rid(request)), exc.status_code)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        errs = [{"loc": list(e.get("loc", ())), "msg": e.get("msg", "")} for e in exc.errors()]
        body = _err_body("invalid_request", "request validation failed", rid(request))
        body["error"]["details"] = errs
        return JSONResponse(body, 422)

    @app.exception_handler(NetOps360Error)
    async def domain_error(request: Request, exc: NetOps360Error) -> JSONResponse:
        if isinstance(exc, StoreError):
            e = store_error(exc)
            return JSONResponse(_err_body(e.code, redact(e.message), rid(request)), e.status)
        if isinstance(exc, (CommandError, TransportError)):
            # F16: argv and device stderr stay in the server log, not in the response.
            log.warning("request %s: %s: %s", rid(request), type(exc).__name__, redact(str(exc)))
            msg = f"{type(exc).__name__}: device command failed (details in the server log)"
            return JSONResponse(_err_body("fail_closed", msg, rid(request)), 503)
        return JSONResponse(
            _err_body("fail_closed", redact(f"{type(exc).__name__}: {exc}"), rid(request)), 503
        )

    # ------------------------------------------------------------------ auth

    def authenticate(
        request: Request,
        authorization: str | None,
        target: str,
        on_failure: Callable[[int], None] | None = None,
    ) -> Principal | None:
        """Cheap rejection first (F5): a throttled client gets 429 with no token check
        and no DB write; a failure is audited at most once per client per window."""
        ip = _client(request)
        if guard.throttled(ip):
            auth_failures.labels("throttled").inc()
            raise ApiError(429, "rate_limited", "too many failed authentications; retry later")
        try:
            principal = ctx.verifier.verify(_bearer(authorization))
        except TokenFileError as exc:
            log.error("token file unusable: %s", exc)
            raise ApiError(503, "auth_unavailable", "authentication unavailable") from None
        if principal is not None:
            return principal
        auth_failures.labels("denied").inc()
        suppressed = guard.failure(ip)
        if suppressed is not None:
            if on_failure is not None:
                on_failure(1 + suppressed)
            store.audit(
                "anonymous",
                "api.authn",
                target,
                "denied",
                {
                    "method": request.method,
                    "reason": "missing or invalid token",
                    "client": ip,
                    "suppressed_since_last_row": suppressed,
                    "window_s": ctx.settings.api_auth_audit_window_s,
                },
                rid(request),
            )
        return None

    def require(*roles: str) -> Callable[..., Principal]:
        wanted = frozenset(roles)

        def dep(request: Request, authorization: str | None = Header(default=None)) -> Principal:
            target = request.url.path
            principal = authenticate(request, authorization, target)
            if principal is None:
                raise ApiError(401, "unauthenticated", "missing or invalid bearer token")
            if not principal.has_any(wanted):
                store.audit(
                    principal.identity,
                    "api.authz",
                    target,
                    "denied",
                    {
                        "method": request.method,
                        "roles": sorted(principal.roles),
                        "required_any": sorted(wanted),
                    },
                    rid(request),
                )
                raise ApiError(403, "forbidden", f"requires one of roles {sorted(wanted)}")
            if request.method != "GET":
                store.audit(
                    principal.identity,
                    "api.authz",
                    target,
                    "allowed",
                    {"method": request.method, "token_id": principal.token_id},
                    rid(request),
                )
            return principal

        return dep

    viewer = Depends(require(*READ_ROLES))
    operator = Depends(require("operator"))
    approver = Depends(require("approver"))
    executor = Depends(require("executor"))

    def check_id(value: str, what: str) -> str:
        if _ID_RE.fullmatch(value) is None:
            raise ApiError(400, "invalid_id", f"invalid {what}")
        return value

    def idem(key: str | None, principal: Principal, endpoint: str) -> str | None:
        """Validate an Idempotency-Key and scope it to (identity, endpoint) (F11): one
        caller's key can never return another caller's plan/job/run."""
        if key is None:
            return None
        if _KEY_RE.fullmatch(key) is None:
            raise ApiError(400, "invalid_idempotency_key", "Idempotency-Key: 8-128 [A-Za-z0-9._:-]")
        return f"{principal.identity}|{endpoint}|{key}"

    # ------------------------------------------------------------------ health

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/ready")
    def ready(request: Request, authorization: str | None = Header(default=None)) -> JSONResponse:
        """Readiness. Unauthenticated callers get only ``{"ready": bool}`` (F6); the
        check details (no exception text) need a valid token."""
        checks: dict[str, Any] = {}
        try:
            m = store.metrics_snapshot(ctx.settings.job_stuck_after_s)
            checks["job_store"] = "ok"
            checks["worker_heartbeat_age_s"] = (
                round(time.time() - m["worker_heartbeat"], 1) if m["worker_heartbeat"] else None
            )
        except Exception as exc:
            checks["job_store"] = f"error: {type(exc).__name__}"
        try:
            n_tokens = len(ctx.verifier.entries())
            checks["tokens_configured"] = n_tokens > 0
        except TokenFileError:
            checks["tokens_configured"] = False
        try:
            ctx.gen()
            checks["generated_artifacts"] = "fresh"
        except ApiError:
            checks["generated_artifacts"] = "stale or invalid (fail closed)"
        ok = (
            checks["job_store"] == "ok"
            and checks["tokens_configured"] is True
            and checks["generated_artifacts"] == "fresh"
        )
        body: dict[str, Any] = {"ready": ok}
        if authorization is not None and authenticate(request, authorization, "/ready"):
            body["checks"] = checks
        return JSONResponse(body, 200 if ok else 503)

    @app.get("/metrics")
    def metrics() -> Response:
        return Response(generate_latest(registry), media_type="text/plain; version=0.0.4")

    # ------------------------------------------------------------------ inventory / reads

    @app.get("/api/v1/devices")
    def devices(_: Principal = viewer) -> dict[str, Any]:
        gen = ctx.gen()
        return {
            "environment": gen.env,
            "devices": [
                {
                    "name": d.name,
                    "role": d.role.value,
                    "mgmt_ipv4": str(d.mgmt_ipv4),
                    "asn": d.asn,
                    "loopback": str(d.loopback) if d.loopback else None,
                }
                for d in gen.devices.values()
            ],
        }

    @app.get("/api/v1/devices/{device}")
    def device(device: str, _: Principal = viewer) -> dict[str, Any]:
        gen = ctx.gen()
        if device not in gen.devices:
            raise ApiError(404, "unknown_device", f"no device {device!r}")
        return gen.devices[device].model_dump(mode="json")

    @app.get("/api/v1/devices/{device}/interfaces")
    def interfaces(device: str, _: Principal = viewer) -> dict[str, Any]:
        gen, c = ctx.switch(device)
        addrs = [{"ifname": a.ifname, "address": str(a.address)} for a in c.addresses()]
        ports = {i.port: c.port_oper_status(i.port) for i in gen.devices[device].interfaces}
        return {"device": device, "ports": ports, "addresses": addrs}

    @app.get("/api/v1/devices/{device}/bgp")
    def bgp(device: str, _: Principal = viewer) -> dict[str, Any]:
        _gen, c = ctx.switch(device)
        return {
            "device": device,
            "summary": {ip: vars(p) for ip, p in c.bgp_summary().items()},
            "neighbors": {ip: n.as_dict() for ip, n in c.bgp_neighbors().items()},
        }

    @app.get("/api/v1/devices/{device}/routes")
    def routes(device: str, _: Principal = viewer) -> dict[str, Any]:
        gen, c = ctx.switch(device)
        prefixes = sorted({r["prefix"] for rs in gen.expectations["routes"].values() for r in rs})
        views = {v: observe_view(c, v, prefixes) for v in ROUTE_VIEWS}
        return {
            "device": device,
            "expected": gen.expectations["routes"].get(device, []),
            "observed": views,
        }

    @app.get("/api/v1/devices/{device}/services")
    def services(device: str, _: Principal = viewer) -> dict[str, Any]:
        _gen, c = ctx.switch(device)
        return {"device": device, "services": c.services()}

    @app.get("/api/v1/topology")
    def topology(_: Principal = viewer) -> dict[str, Any]:
        gen = ctx.gen()
        links = []
        for d in gen.devices.values():
            for i in d.interfaces:
                if d.name < i.peer_device:
                    links.append(
                        {
                            "link": i.link,
                            "kind": i.link_kind,
                            "a": d.name,
                            "a_port": i.port,
                            "z": i.peer_device,
                            "z_port": i.peer_port,
                        }
                    )
        return {
            "environment": gen.env,
            "nodes": [{"name": d.name, "role": d.role.value} for d in gen.devices.values()],
            "links": sorted(links, key=lambda x: x["link"]),
            "bgp_sessions": gen.expectations["bgp"]["total_device_side_sessions"],
        }

    @app.get("/api/v1/config/drift")
    def drift(_: Principal = viewer) -> dict[str, Any]:
        gen = ctx.gen()
        switches, _h = ctx.client_factory(gen)
        out = {}
        for name, c in sorted(switches.items()):
            patch = compute_patch(c.config_db(), gen.candidate_config_db(name))
            delta = compute_delta(
                parse_frr_config(c.frr_running_config()), parse_frr_config(gen.candidate_frr(name))
            )
            out[name] = {
                "drift": bool(patch or delta),
                "config_db_patch": patch,
                "frr_delta": delta,
            }
        return {
            "environment": gen.env,
            "drifted": sorted(d for d, v in out.items() if v["drift"]),
            "devices": redact_obj(out),
        }

    # ------------------------------------------------------------------ plans

    @app.post("/api/v1/plans", status_code=201)
    def create_plan(
        body: PlanRequest,
        request: Request,
        principal: Principal = operator,
        idempotency_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        key = idem(idempotency_key, principal, "plans")
        gen = ctx.gen(body.env)
        try:
            targets = resolve_targets(gen, body.targets)
        except PlanningError as exc:
            raise ApiError(400, "invalid_targets", str(exc)) from None
        switches, _h = ctx.client_factory(gen)
        plan = build_plan(
            gen,
            switches,
            targets,
            principal.identity,
            clock=store.clock,
            expiry_s=body.expiry_s or ctx.settings.plan_expiry_s,
            leaf_batch_size=ctx.settings.leaf_batch_size,
            recovery_holds=store.recovery_holds(),
            repo=ctx.settings.repo,
            prechecks_fn=ctx.prechecks_fn,
        )
        job = store.save_plan(plan, request_key=key, correlation_id=rid(request))
        saved = store.get_plan(str(job.plan_id))
        return {
            "plan": redact_obj(saved.model_dump(mode="json")),
            "job_id": job.job_id,
            "job_state": str(job.state),
        }

    @app.get("/api/v1/plans/{plan_id}")
    def get_plan(plan_id: str, _: Principal = viewer) -> dict[str, Any]:
        plan = store.get_plan(check_id(plan_id, "plan id"))
        job = store.job_for_plan(plan.plan_id)
        return {
            "plan": redact_obj(plan.model_dump(mode="json")),
            "digest_verified": True,
            "job_id": job.job_id,
            "job_state": str(job.state),
            "approvals": [a.model_dump() for a in store.approvals_for(plan.plan_id)],
        }

    @app.post("/api/v1/plans/{plan_id}/approve", status_code=201)
    def approve(
        plan_id: str, body: ApproveRequest, request: Request, principal: Principal = approver
    ) -> dict[str, Any]:
        a = store.approve(
            check_id(plan_id, "plan id"),
            body.plan_digest,
            principal.identity,
            reason=body.reason,
            ttl_s=body.ttl_s or ctx.settings.approval_ttl_s,
            correlation_id=rid(request),
        )
        return {"approval": a.model_dump()}

    @app.post("/api/v1/plans/{plan_id}/execute", status_code=202)
    def execute(
        plan_id: str,
        request: Request,
        body: ExecuteRequest | None = None,
        principal: Principal = executor,
        idempotency_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        job = store.request_execute(
            check_id(plan_id, "plan id"),
            principal.identity,
            idempotency_key=idem(idempotency_key, principal, "execute"),
            approval_id=body.approval_id if body else None,
            correlation_id=rid(request),
        )
        return {
            "job_id": job.job_id,
            "state": str(job.state),
            "status_url": f"/api/v1/jobs/{job.job_id}",
        }

    # ------------------------------------------------------------------ jobs

    @app.get("/api/v1/jobs/{job_id}")
    def get_job(job_id: str, principal: Principal = viewer) -> dict[str, Any]:
        """Viewers get the job, its transitions and step names/statuses; step details
        (patches, FRR deltas) and the full result need operator/approver/executor (F7)."""
        job = store.get_job(check_id(job_id, "job id"))
        steps = store.steps(job.job_id)
        data = job.as_dict()
        if principal.has_any(DETAIL_ROLES):
            data["result"] = redact_obj(data.get("result"))
            out_steps = [redact_obj(st) for st in steps]
        else:
            res = data.get("result") or {}
            data["result"] = {k: res[k] for k in VIEWER_RESULT_KEYS if k in res} or None
            out_steps = [
                {k: st[k] for k in ("id", "at", "device", "step", "status") if k in st}
                for st in steps
            ]
        return {"job": data, "transitions": store.transitions(job.job_id), "steps": out_steps}

    @app.get("/api/v1/locks")
    def list_locks(_: Principal = viewer) -> dict[str, Any]:
        """Read-only device lock rows (holder job, fencing token, expiry, status)."""
        return {"locks": store.lock_view()}

    @app.post("/api/v1/jobs/{job_id}/cancel", status_code=202)
    def cancel(job_id: str, request: Request, principal: Principal = executor) -> dict[str, Any]:
        job = store.request_cancel(check_id(job_id, "job id"), principal.identity, rid(request))
        return {"job_id": job.job_id, "state": str(job.state), "cancel_requested": True}

    # ------------------------------------------------------------------ validation runs

    @app.post("/api/v1/validation/runs", status_code=202)
    def create_validation(
        body: ValidationRequest,
        principal: Principal = operator,
        idempotency_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        gen = ctx.gen(body.env)
        run = store.create_validation_run(
            body.suite, gen.env, principal.identity, idem(idempotency_key, principal, "validation")
        )
        return {"run_id": run["run_id"], "state": run["state"]}

    @app.get("/api/v1/validation/runs/{run_id}")
    def get_validation(run_id: str, _: Principal = viewer) -> dict[str, Any]:
        return store.get_validation_run(check_id(run_id, "run id"))

    # ------------------------------------------------------------------ alerts (Slice G)

    def ingest_principal(
        request: Request, authorization: str | None = Header(default=None)
    ) -> Principal:
        """ONLY the alert-ingest role (not even admin): Alertmanager's own token."""
        principal = authenticate(
            request,
            authorization,
            webhook_path,
            on_failure=lambda n: inc.record_rejection("unauthenticated", amount=n),
        )
        if principal is None:
            raise ApiError(401, "unauthenticated", "missing or invalid bearer token")
        if "alert-ingest" not in principal.roles:
            inc.record_rejection("forbidden")
            store.audit(
                principal.identity,
                "api.authz",
                webhook_path,
                "denied",
                {"roles": sorted(principal.roles), "required": "alert-ingest"},
                rid(request),
            )
            raise ApiError(403, "forbidden", "requires role alert-ingest")
        return principal

    ingest = Depends(ingest_principal)

    @app.post(webhook_path)
    async def alert_webhook(request: Request, principal: Principal = ingest) -> JSONResponse:
        host = request.client.host if request.client else "unknown"
        source = f"{principal.token_id}@{host}"
        if not bucket.allow(source):
            inc.record_rejection("rate_limited")
            raise ApiError(429, "rate_limited", f"webhook rate limit exceeded for {source}")
        raw = await request.body()
        try:
            payload = AmWebhook.model_validate(json.loads(raw))
        except RecursionError:  # F10: deeply nested JSON is a client error, not a 500
            inc.record_rejection("invalid_schema")
            raise ApiError(422, "invalid_schema", "payload nested too deeply") from None
        except (ValueError, ValidationError) as exc:
            inc.record_rejection("invalid_schema")
            msg = str(exc).splitlines()[0][:300]
            raise ApiError(
                422, "invalid_schema", f"not an Alertmanager v4 payload: {msg}"
            ) from None
        # F10: keep a bounded prefix of the raw body (the SHA-256 covers all of it).
        cap = ctx.settings.webhook_raw_body_store_bytes
        stored = raw[:cap].decode("utf-8", errors="replace")
        if len(raw) > cap:
            stored += f"\n...[truncated: {len(raw)} bytes total, {cap} kept]"
        result = await run_in_threadpool(
            inc.ingest,
            payload,
            body_sha256=hashlib.sha256(raw).hexdigest(),
            raw_body=stored,
            principal=principal.identity,
            source=source,
            domain_fn=svc.domain_fn(ctx.env),
            environment=ctx.env,
            correlation_id=rid(request),
        )
        await run_in_threadpool(reconcile_all, store, inc, "alertmanager")
        return JSONResponse(result.as_dict(), 200)

    # ------------------------------------------------------------------ incidents

    @app.get("/api/v1/incidents")
    def list_incidents(
        state: str | None = None, limit: int = 50, _: Principal = viewer
    ) -> dict[str, Any]:
        if state not in (None, "active") and state not in set(IncidentState):
            raise ApiError(400, "invalid_state", f"unknown incident state {state!r}")
        return {"incidents": inc.list_incidents(state, max(1, min(limit, 500)))}

    @app.get("/api/v1/incidents/{incident_id}")
    def get_incident(incident_id: str, _: Principal = viewer) -> dict[str, Any]:
        d = inc.get(check_id(incident_id, "incident id"))
        if d.get("job_id"):
            job = store.get_job(d["job_id"])
            d["job"] = {
                "job_id": job.job_id,
                "state": str(job.state),
                "evidence_path": job.evidence_path,
                "approval_id": job.approval_id,
            }
        return {"incident": d}

    @app.post("/api/v1/incidents/{incident_id}/ack")
    def ack_incident(
        incident_id: str, body: IncidentAckRequest | None = None, principal: Principal = operator
    ) -> dict[str, Any]:
        r = inc.acknowledge(
            check_id(incident_id, "incident id"), principal.identity, body.note if body else ""
        )
        return {**r, "state": inc.get(incident_id)["state"]}

    @app.post("/api/v1/incidents/{incident_id}/close")
    def close_incident(
        incident_id: str, body: IncidentCloseRequest, principal: Principal = operator
    ) -> dict[str, Any]:
        """Manual close, only from RESOLVED or ESCALATED (409 otherwise); audited."""
        src = inc.close_manually(
            check_id(incident_id, "incident id"), principal.identity, body.reason
        )
        d = inc.get(incident_id)
        return {
            "incident_id": incident_id,
            "from_state": str(src),
            "state": d["state"],
            "alerts_still_firing": sum(a["status"] == "firing" for a in d["alerts"]),
        }

    @app.post("/api/v1/incidents/{incident_id}/diagnose")
    def diagnose_incident(incident_id: str, principal: Principal = operator) -> dict[str, Any]:
        diag, did, path = svc.diagnose(check_id(incident_id, "incident id"), principal.identity)
        return {"diagnosis_id": did, "diagnosis": diag.as_dict(), "evidence": path}

    @app.post("/api/v1/incidents/{incident_id}/remediation-plan")
    def remediation_plan(
        incident_id: str,
        request: Request,
        principal: Principal = operator,
        idempotency_key: str | None = Header(default=None),
    ) -> JSONResponse:
        p = svc.propose(
            check_id(incident_id, "incident id"),
            principal.identity,
            request_key=idem(idempotency_key, principal, "remediation-plan"),
        )
        body: dict[str, Any] = {
            "incident_id": p.incident_id,
            "diagnosis": p.diagnosis,
            "evidence": p.evidence,
        }
        if p.refused is not None:
            body["error"] = {
                "code": "remediation_refused",
                "message": p.refused,
                "request_id": rid(request),
            }
            body["incident_state"] = inc.get(p.incident_id)["state"]
            return JSONResponse(body, 409)
        assert p.plan is not None and p.job is not None  # noqa: S101
        body.update(
            plan=redact_obj(p.plan.model_dump(mode="json")),
            job_id=p.job.job_id,
            job_state=str(p.job.state),
            existing=p.existing,
            auto=p.auto,
            incident_state=inc.get(p.incident_id)["state"],
        )
        return JSONResponse(body, 200 if p.existing else 201)

    def remediation_incident(plan_id: str) -> dict[str, Any]:
        plan = store.get_plan(check_id(plan_id, "plan id"))
        if not plan.is_remediation:
            raise ApiError(409, "not_a_remediation_plan", f"plan {plan_id} is a change plan")
        found = inc.by_plan(plan_id)
        if found is None:
            raise ApiError(409, "no_incident", f"no incident references plan {plan_id}")
        return found

    @app.post("/api/v1/remediation/{plan_id}/approve", status_code=201)
    def remediation_approve(
        plan_id: str, body: ApproveRequest, request: Request, principal: Principal = approver
    ) -> dict[str, Any]:
        found = remediation_incident(plan_id)
        a = store.approve(
            plan_id,
            body.plan_digest,
            principal.identity,
            reason=body.reason,
            ttl_s=body.ttl_s or ctx.settings.approval_ttl_s,
            correlation_id=rid(request),
        )
        inc.event(
            found["incident_id"],
            principal.identity,
            "remediation-approved",
            {
                "plan_id": plan_id,
                "approval_id": a.approval_id,
                "plan_digest": a.plan_digest,
                "self_approved": a.self_approved,
            },
        )
        return {"approval": a.model_dump(), "incident_id": found["incident_id"]}

    @app.post("/api/v1/remediation/{plan_id}/execute", status_code=202)
    def remediation_execute(
        plan_id: str,
        request: Request,
        body: ExecuteRequest | None = None,
        principal: Principal = executor,
        idempotency_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        found = remediation_incident(plan_id)
        first = store.job_for_plan(plan_id).execute_requested_at is None
        job = store.request_execute(
            plan_id,
            principal.identity,
            idempotency_key=idem(idempotency_key, principal, "execute"),
            approval_id=body.approval_id if body else None,
            correlation_id=rid(request),
        )
        if first:  # not on an idempotent repeat
            inc.event(
                found["incident_id"],
                principal.identity,
                "remediation-queued",
                {"plan_id": plan_id, "job_id": job.job_id, "approval_id": job.approval_id},
            )
        svc.reconcile_one(found["incident_id"], principal.identity)
        return {
            "job_id": job.job_id,
            "state": str(job.state),
            "incident_id": found["incident_id"],
            "status_url": f"/api/v1/jobs/{job.job_id}",
        }

    # ------------------------------------------------------------------ maintenance

    @app.get("/api/v1/maintenance")
    def list_maintenance(_: Principal = viewer) -> dict[str, Any]:
        return {"windows": inc.maintenance()}

    @app.post("/api/v1/maintenance", status_code=201)
    def add_maintenance(
        body: MaintenanceRequest, principal: Principal = operator
    ) -> dict[str, Any]:
        known = {d.name for d in ctx.gen().switches()}
        bad = sorted(set(body.devices) - known)
        if bad:
            raise ApiError(400, "unknown_device", f"unknown switches {bad}")
        return {
            "window": inc.add_maintenance(
                body.devices, body.duration_s, body.reason, principal.identity
            )
        }

    @app.post("/api/v1/maintenance/{window_id}/end")
    def end_maintenance(window_id: str, principal: Principal = operator) -> dict[str, Any]:
        inc.end_maintenance(check_id(window_id, "window id"), principal.identity)
        return {"window_id": window_id, "ended": True}

    return app
