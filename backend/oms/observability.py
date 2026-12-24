"""Structured JSON logging, request correlation, latency tracking, Prometheus /metrics, /healthz, /readyz, and optional ASOF spool."""

from __future__ import annotations

import hmac
import json
import logging
import os
import re
import time
import uuid
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Counter, Gauge, Histogram, generate_latest
from sqlalchemy import func, select, text
from starlette.middleware.base import BaseHTTPMiddleware

from oms.models import Job, Session as DBSession, User, WorkerHeartbeat, utcnow
from oms.security import hash_token

logger = logging.getLogger("oms.http")

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


class JsonFormatter(logging.Formatter):
    """Structured JSON log formatter that never emits raw credentials."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for field in (
            "request_id",
            "correlation_id",
            "user_id",
            "job_id",
            "route",
            "status_code",
            "duration_ms",
            "severity",
            "action",
            "target_id",
        ):
            val = getattr(record, field, None)
            if val is not None:
                payload[field] = val
        return json.dumps(payload, ensure_ascii=False)


def configure_logging(level: str = "INFO") -> None:
    root = logging.getLogger("oms")
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    if not root.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(JsonFormatter())
        root.addHandler(handler)


def compute_percentile(values: list[float], pct: float) -> float:
    """Compute exact linear-interpolated percentile for latency metrics."""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(float(ordered[0]), 2)
    rank = (pct / 100.0) * (len(ordered) - 1)
    low = int(rank)
    high = min(low + 1, len(ordered) - 1)
    frac = rank - low
    interpolated = ordered[low] + frac * (ordered[high] - ordered[low])
    return round(float(interpolated), 2)


class MetricsCollector:
    """Isolated per-app Prometheus registry + sliding latency samples for p50/p95 telemetry."""

    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        self.http_requests_total = Counter(
            "oms_http_requests_total",
            "Total HTTP requests handled by Open Music Studio",
            ["method", "route", "status_code"],
            registry=self.registry,
        )
        self.http_request_duration_seconds = Histogram(
            "oms_http_request_duration_seconds",
            "HTTP request latency in seconds",
            ["method", "route"],
            buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.15, 0.25, 0.5, 1.0, 2.5, 5.0),
            registry=self.registry,
        )
        self.auth_failures_total = Counter(
            "oms_auth_failures_total",
            "Total authentication and MFA verification failures",
            ["reason"],
            registry=self.registry,
        )
        self.worker_auth_failures_total = Counter(
            "oms_worker_auth_failures_total",
            "Total failed worker bearer token authentication attempts",
            registry=self.registry,
        )
        self.queue_depth = Gauge(
            "oms_job_queue_depth",
            "Current number of queued jobs waiting for GPU worker",
            registry=self.registry,
        )
        self.worker_online = Gauge(
            "oms_worker_online",
            "Number of online GPU workers (1=online/busy/draining, 0=offline)",
            registry=self.registry,
        )
        self.estimated_cu_total = Gauge(
            "oms_estimated_cu_burned_total",
            "Total estimated Compute Units burned across recorded jobs",
            registry=self.registry,
        )
        self.free_disk_bytes = Gauge(
            "oms_storage_free_disk_bytes",
            "Free disk bytes available on STORAGE_ROOT filesystem",
            registry=self.registry,
        )
        self._latencies_ms: deque[float] = deque(maxlen=2000)

    def record_http(self, method: str, route: str, status_code: int, duration_s: float) -> None:
        self.http_requests_total.labels(
            method=method,
            route=route,
            status_code=str(status_code),
        ).inc()
        self.http_request_duration_seconds.labels(method=method, route=route).observe(duration_s)
        self._latencies_ms.append(duration_s * 1000.0)

    def record_auth_failure(self, reason: str) -> None:
        safe_reason = reason if _SAFE_ID_RE.match(reason) else "other"
        self.auth_failures_total.labels(reason=safe_reason).inc()

    def record_worker_auth_failure(self) -> None:
        self.worker_auth_failures_total.inc()

    def http_latency_summary(self) -> dict[str, float]:
        samples = list(self._latencies_ms)
        return {
            "count": float(len(samples)),
            "p50_ms": compute_percentile(samples, 50.0),
            "p95_ms": compute_percentile(samples, 95.0),
        }


class ObservabilityMiddleware(BaseHTTPMiddleware):
    """Validates `X-Request-ID`, logs structured JSON per request, and records bounded-cardinality metrics."""

    async def dispatch(self, request: Request, call_next: Any) -> Response:
        presented_id = request.headers.get("x-request-id") or ""
        req_id = presented_id if _SAFE_ID_RE.match(presented_id) else str(uuid.uuid4())
        request.state.request_id = req_id
        start = time.perf_counter()
        response: Response | None = None
        status_code = 500
        try:
            response = await call_next(request)
            status_code = response.status_code
            return response
        finally:
            duration_s = max(0.0, time.perf_counter() - start)
            duration_ms = round(duration_s * 1000.0, 2)
            route_obj = request.scope.get("route")
            if route_obj is not None and getattr(route_obj, "path", None):
                route_label = str(route_obj.path)
            else:
                route_label = "unmatched"
            metrics: MetricsCollector | None = getattr(request.app.state, "metrics", None)
            if metrics is not None:
                metrics.record_http(request.method, route_label, status_code, duration_s)
            logger.info(
                "http_request",
                extra={
                    "request_id": req_id,
                    "correlation_id": req_id,
                    "user_id": getattr(request.state, "user_id", None),
                    "route": route_label,
                    "status_code": status_code,
                    "duration_ms": duration_ms,
                },
            )
            if response is not None:
                response.headers["X-Request-ID"] = req_id


def emit_asof_event(
    spool_dir: str,
    *,
    job_id: str,
    state: str,
    run_id: str,
    summary: dict[str, Any] | None = None,
) -> Path | None:
    """Optional 3-state telemetry spool writer (`started` | `succeeded` | `failed`); no-op if unset."""
    if not spool_dir or not spool_dir.strip():
        return None
    if state not in {"started", "succeeded", "failed"}:
        raise ValueError(f"Unsupported ASOF state: {state}")
    if not _SAFE_ID_RE.match(job_id):
        raise ValueError("Invalid ASOF job_id format")
    if not _SAFE_ID_RE.match(run_id):
        raise ValueError("Invalid ASOF run_id format")

    base = Path(spool_dir).resolve()
    target_dir = (base / job_id).resolve()
    try:
        target_dir.relative_to(base)
    except ValueError as exc:
        raise ValueError("ASOF target directory escapes spool root") from exc

    target_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc)
    filename = f"{ts.strftime('%Y%m%dT%H%M%S%fZ')}_{run_id}_{state}.json"
    dest = (target_dir / filename).resolve()
    try:
        dest.relative_to(base)
    except ValueError as exc:
        raise ValueError("ASOF event path escapes spool root") from exc

    tmp = target_dir / f".{filename}.tmp"
    payload = {
        "schema": "asof.event.v1",
        "job_id": job_id,
        "run_id": run_id,
        "state": state,
        "timestamp_utc": ts.isoformat(timespec="milliseconds"),
        "summary": summary or {},
    }
    try:
        tmp.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
        os.replace(tmp, dest)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
    return dest


router = APIRouter(tags=["observability"])


@router.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/readyz")
async def readyz(request: Request) -> JSONResponse:
    settings = request.app.state.settings
    storage = request.app.state.storage
    session_factory = request.app.state.session_factory

    db_ok = False
    try:
        async with session_factory() as db:
            await db.execute(text("SELECT 1"))
            db_ok = True
    except Exception:
        db_ok = False

    storage_writable = storage.is_writable()
    free_bytes = storage.free_disk_bytes()
    disk_ok = free_bytes >= settings.min_free_disk_bytes

    ready = db_ok and storage_writable and disk_ok
    payload = {
        "status": "ready" if ready else "not_ready",
        "checks": {
            "database": db_ok,
            "storage_writable": storage_writable,
            "disk_free_ok": disk_ok,
            "free_disk_bytes": free_bytes,
        },
    }
    return JSONResponse(
        content=payload,
        status_code=status.HTTP_200_OK if ready else status.HTTP_503_SERVICE_UNAVAILABLE,
    )


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


async def _authorize_metrics_request(request: Request) -> None:
    """Require either a valid METRICS_BEARER_TOKEN or an MFA-verified admin session cookie."""
    settings = request.app.state.settings
    auth_header = request.headers.get("authorization") or ""
    if settings.metrics_bearer_token and auth_header.lower().startswith("bearer "):
        presented = auth_header.split(" ", 1)[1].strip()
        if presented and hmac.compare_digest(
            presented.encode("utf-8"), settings.metrics_bearer_token.encode("utf-8")
        ):
            return
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid metrics bearer token")

    raw_cookie = request.cookies.get("oms_session")
    if not raw_cookie:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Metrics endpoint requires administrator authentication or METRICS_BEARER_TOKEN",
        )

    session_factory = request.app.state.session_factory
    async with session_factory() as db:
        sess = (
            await db.execute(select(DBSession).where(DBSession.token_hash == hash_token(raw_cookie)))
        ).scalar_one_or_none()
        now = utcnow()
        if sess is None or sess.revoked_at is not None or _as_utc(sess.expires_at) <= now:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Session invalid or expired")
        user = await db.get(User, sess.user_id)
        if user is None or not user.is_active:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Account disabled")
        if user.mfa_required and (not user.mfa_enabled or not sess.mfa_verified):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="MFA verification required")
        if user.role != "admin":
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Administrator privileges required")


@router.get("/metrics")
async def prometheus_metrics(request: Request) -> Response:
    settings = request.app.state.settings
    if not settings.prometheus_metrics_enabled:
        return Response(status_code=status.HTTP_404_NOT_FOUND)

    await _authorize_metrics_request(request)

    metrics: MetricsCollector = request.app.state.metrics
    storage = request.app.state.storage
    session_factory = request.app.state.session_factory

    async with session_factory() as db:
        queued_count = int(
            (await db.execute(select(func.count(Job.id)).where(Job.status == "queued"))).scalar_one()
        )
        cu_total = float(
            (await db.execute(select(func.coalesce(func.sum(Job.estimated_cu), 0.0)))).scalar_one()
        )
        cutoff = utcnow() - timedelta(seconds=settings.worker_offline_threshold_seconds)
        online_workers = int(
            (
                await db.execute(
                    select(func.count(WorkerHeartbeat.worker_id)).where(
                        WorkerHeartbeat.last_seen_at >= cutoff,
                        WorkerHeartbeat.status != "offline",
                    )
                )
            ).scalar_one()
        )

    metrics.queue_depth.set(queued_count)
    metrics.worker_online.set(online_workers)
    metrics.estimated_cu_total.set(cu_total)
    metrics.free_disk_bytes.set(storage.free_disk_bytes())

    data = generate_latest(metrics.registry)
    return Response(content=data, media_type=CONTENT_TYPE_LATEST)
