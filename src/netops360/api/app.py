"""NetOps360 HTTP API (FastAPI). Binds 127.0.0.1 by default (ADR-0013).

The API never performs network writes: ``POST /plans/{id}/execute`` only queues
the durable job (202 + job id); the worker executes it. Reads of device state
go through SonicClient (docker exec, read-only commands). Plan creation reads
device state synchronously (no writes).

Cross-cutting: bearer-token auth with roles, X-Request-ID correlation ids,
request body size limit, structured errors, request metrics, audit log of every
authn/authz decision and every state-changing call.
"""

from __future__ import annotations

import re
import time
import uuid
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from prometheus_client import CollectorRegistry, Counter, Histogram, generate_latest
from prometheus_client.core import GaugeMetricFamily
from prometheus_client.registry import Collector
from pydantic import BaseModel, ConfigDict, Field
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from netops360.api.auth import READ_ROLES, Principal, TokenFileError, TokenVerifier
from netops360.config import Settings
from netops360.errors import NetOps360Error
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
from netops360.sonic.client import SonicClient
from netops360.sonic.configdb import compute_patch
from netops360.sonic.frr_config import compute_delta, parse_frr_config
from netops360.validation.live import ROUTE_VIEWS, observe_view

ClientFactory = Callable[[GeneratedEnv], tuple[dict[str, SonicClient], dict[str, HostClient]]]
GenLoader = Callable[[str], GeneratedEnv]
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_KEY_RE = re.compile(r"^[A-Za-z0-9._:-]{8,128}$")
_ID_RE = re.compile(r"^[0-9a-f]{32}$")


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
    """Reject request bodies above ``limit`` bytes (Content-Length or streamed)."""

    def __init__(self, app: ASGIApp, limit: int) -> None:
        self.app, self.limit = app, limit

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        for k, v in scope.get("headers", []):
            if k == b"content-length" and v.isdigit() and int(v) > self.limit:
                await self._reject(scope, send)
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
            if seen > self.limit:
                await self._reject(scope, send)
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

    async def _reject(self, scope: Scope, send: Send) -> None:
        rid = scope.get("state", {}).get("request_id", "")
        resp = JSONResponse(
            _err_body("body_too_large", f"request body exceeds {self.limit} bytes", rid), 413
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
        ):
            g = GaugeMetricFamily(name, help_)
            g.add_metric([], float(m[key]))
            yield g
        c = GaugeMetricFamily(
            "netops_lock_failures_total", "Lock acquisition / fencing failures (monotonic)"
        )
        c.add_metric([], float(m["lock_failures_total"]))
        yield c


# ---------------------------------------------------------------------------- app


@dataclass
class ApiContext:
    settings: Settings
    store: JobStore
    env: str
    gen_loader: GenLoader
    client_factory: ClientFactory
    prechecks_fn: Callable[..., Any] = device_prechecks
    verifier: TokenVerifier = field(init=False)

    def __post_init__(self) -> None:
        self.verifier = TokenVerifier(self.settings.token_file)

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
    app.add_middleware(BodyLimitMiddleware, limit=ctx.settings.api_body_limit_bytes)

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
            return JSONResponse(_err_body(e.code, e.message, rid(request)), e.status)
        return JSONResponse(
            _err_body("fail_closed", f"{type(exc).__name__}: {exc}", rid(request)), 503
        )

    # ------------------------------------------------------------------ auth

    def require(*roles: str) -> Callable[..., Principal]:
        wanted = frozenset(roles)

        def dep(request: Request, authorization: str | None = Header(default=None)) -> Principal:
            token = None
            if authorization and authorization.lower().startswith("bearer "):
                token = authorization[7:].strip()
            try:
                principal = ctx.verifier.verify(token)
            except TokenFileError as exc:
                raise ApiError(503, "auth_unavailable", str(exc)) from None
            target = request.url.path
            if principal is None:
                store.audit(
                    "anonymous",
                    "api.authn",
                    target,
                    "denied",
                    {"method": request.method, "reason": "missing or invalid token"},
                    rid(request),
                )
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

    def idem(key: str | None) -> str | None:
        if key is not None and _KEY_RE.fullmatch(key) is None:
            raise ApiError(400, "invalid_idempotency_key", "Idempotency-Key: 8-128 [A-Za-z0-9._:-]")
        return key

    # ------------------------------------------------------------------ health

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/ready")
    def ready() -> JSONResponse:
        checks: dict[str, Any] = {}
        try:
            m = store.metrics_snapshot(ctx.settings.job_stuck_after_s)
            checks["job_store"] = "ok"
            checks["worker_heartbeat_age_s"] = (
                round(time.time() - m["worker_heartbeat"], 1) if m["worker_heartbeat"] else None
            )
        except Exception as exc:
            checks["job_store"] = f"error: {exc}"
        try:
            checks["tokens_configured"] = len(ctx.verifier.entries())
        except TokenFileError as exc:
            checks["tokens_configured"] = f"error: {exc}"
        try:
            ctx.gen()
            checks["generated_artifacts"] = "fresh"
        except ApiError as exc:
            checks["generated_artifacts"] = exc.message
        ok = (
            checks["job_store"] == "ok"
            and isinstance(checks["tokens_configured"], int)
            and checks["tokens_configured"] > 0
            and checks["generated_artifacts"] == "fresh"
        )
        return JSONResponse({"ready": ok, "checks": checks}, 200 if ok else 503)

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
            "devices": out,
        }

    # ------------------------------------------------------------------ plans

    @app.post("/api/v1/plans", status_code=201)
    def create_plan(
        body: PlanRequest,
        request: Request,
        principal: Principal = operator,
        idempotency_key: str | None = Header(default=None),
    ) -> dict[str, Any]:
        key = idem(idempotency_key)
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
            "plan": saved.model_dump(mode="json"),
            "job_id": job.job_id,
            "job_state": str(job.state),
        }

    @app.get("/api/v1/plans/{plan_id}")
    def get_plan(plan_id: str, _: Principal = viewer) -> dict[str, Any]:
        plan = store.get_plan(check_id(plan_id, "plan id"))
        job = store.job_for_plan(plan.plan_id)
        return {
            "plan": plan.model_dump(mode="json"),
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
            allow_self_approval=ctx.settings.allow_self_approval,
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
            idempotency_key=idem(idempotency_key),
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
    def get_job(job_id: str, _: Principal = viewer) -> dict[str, Any]:
        job = store.get_job(check_id(job_id, "job id"))
        return {
            "job": job.as_dict(),
            "transitions": store.transitions(job.job_id),
            "steps": store.steps(job.job_id),
        }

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
            body.suite, gen.env, principal.identity, idem(idempotency_key)
        )
        return {"run_id": run["run_id"], "state": run["state"]}

    @app.get("/api/v1/validation/runs/{run_id}")
    def get_validation(run_id: str, _: Principal = viewer) -> dict[str, Any]:
        return store.get_validation_run(check_id(run_id, "run id"))

    return app
