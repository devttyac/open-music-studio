"""FastAPI application factory and lifespan manager for Open Music Studio."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import FastAPI, HTTPException, Request, Response, status
from fastapi.responses import FileResponse, JSONResponse
from sqlalchemy import func, or_, select
from starlette.middleware.base import BaseHTTPMiddleware

from oms.config import Settings
from oms.db import create_engine_and_sessionmaker
from oms.housekeeping import ensure_default_retention_policies
from oms.models import BatchJob, Job
from oms.observability import (
    MetricsCollector,
    ObservabilityMiddleware,
    configure_logging,
    router as observability_router,
)
from oms.routers import (
    admin as admin_router,
    auth as auth_router,
    batches as batches_router,
    drafts as drafts_router,
    jobs as jobs_router,
    seeds as seeds_router,
    stats as stats_router,
    tracks as tracks_router,
    tutorials as tutorials_router,
    wiki as wiki_router,
    worker as worker_router,
    workspaces as workspaces_router,
)
from oms.scheduler import FairJobScheduler
from oms.security import SlidingWindowRateLimiter
from oms.serverless import build_wake_coordinator
from oms.sse import SSEBroker
from oms.storage import PathTraversalError, StorageManager

logger = logging.getLogger("oms.app")

# Strict CSP without `'unsafe-inline'` in `script-src` (`D1-PI-02`).
_DEFAULT_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; "
    "media-src 'self' blob:; "
    "connect-src 'self'; "
    "font-src 'self' data:; "
    "object-src 'none'; "
    "frame-ancestors 'none'; "
    "base-uri 'self'; "
    "form-action 'self'"
)

_RESERVED_NON_SPA_EXACT = frozenset({"api", "healthz", "readyz", "metrics"})


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Attach baseline hardening headers and strict CSP to every HTTP response."""

    async def dispatch(self, request: Request, call_next: Any) -> Response:
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault("Content-Security-Policy", _DEFAULT_CSP)
        return response


async def _run_lease_reaper_once(app: FastAPI) -> int:
    async with app.state.session_factory() as db:
        reaped = await app.state.scheduler.reap_expired_leases(db, app.state.sse_broker)
        if reaped:
            await db.commit()
            logger.info("reaped_expired_leases", extra={"job_id": f"count={reaped}"})
        if app.state.wake_coordinator.enabled:
            queued_count = int(
                (
                    await db.execute(
                        select(func.count(Job.id))
                        .outerjoin(BatchJob, Job.batch_job_id == BatchJob.id)
                        .where(
                            Job.status == "queued",
                            or_(
                                Job.batch_job_id.is_(None),
                                BatchJob.status.notin_(("paused", "cancelled", "partial_failed")),
                            ),
                        )
                    )
                ).scalar_one()
            )
            if queued_count > 0:
                await app.state.wake_coordinator.maybe_wake_from_reaper(
                    db,
                    job_count=queued_count,
                )
        return reaped


async def _lease_reaper_loop(app: FastAPI, interval_seconds: float = 15.0) -> None:
    while True:
        await asyncio.sleep(interval_seconds)
        try:
            await _run_lease_reaper_once(app)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("lease_reaper_iteration_failed")


def create_app(settings: Settings | None = None) -> FastAPI:
    """Create a configured, self-contained Open Music Studio FastAPI instance."""
    cfg = settings or Settings()
    configure_logging(cfg.log_level)

    engine, session_factory = create_engine_and_sessionmaker(cfg.database_url)
    storage = StorageManager(cfg.storage_root)
    sse_broker = SSEBroker()
    scheduler = FairJobScheduler()
    metrics = MetricsCollector()
    rate_limiter = SlidingWindowRateLimiter(
        max_attempts=cfg.rate_limit_max_attempts,
        window_seconds=cfg.rate_limit_window_seconds,
    )
    wake_coordinator = build_wake_coordinator(cfg, sse_broker)

    @contextlib.asynccontextmanager
    async def lifespan(app_instance: FastAPI) -> AsyncIterator[None]:
        reaper_task: asyncio.Task[None] | None = None
        try:
            async with session_factory() as db:
                try:
                    await ensure_default_retention_policies(db, cfg)
                    await db.commit()
                except Exception:
                    await db.rollback()
            if cfg.enable_background_tasks:
                reaper_task = asyncio.create_task(_lease_reaper_loop(app_instance))
            yield
        finally:
            await wake_coordinator.aclose()
            if reaper_task is not None:
                reaper_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await reaper_task
            await engine.dispose()

    is_prod_like = cfg.is_production()
    app = FastAPI(
        title="Open Music Studio",
        version="0.1.0",
        docs_url=None if is_prod_like else "/api/docs",
        openapi_url=None if is_prod_like else "/openapi.json",
        redoc_url=None,
        lifespan=lifespan,
    )

    app.state.settings = cfg
    app.state.engine = engine
    app.state.session_factory = session_factory
    app.state.storage = storage
    app.state.sse_broker = sse_broker
    app.state.scheduler = scheduler
    app.state.metrics = metrics
    app.state.rate_limiter = rate_limiter
    app.state.wake_coordinator = wake_coordinator

    @app.exception_handler(PathTraversalError)
    async def _handle_path_traversal(_request: Request, _exc: PathTraversalError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={"detail": "Invalid storage path"},
        )

    app.add_middleware(SecurityHeadersMiddleware)
    app.add_middleware(ObservabilityMiddleware)

    app.include_router(observability_router)
    app.include_router(auth_router.router)
    app.include_router(workspaces_router.router)
    app.include_router(drafts_router.router)
    app.include_router(seeds_router.router)
    app.include_router(tracks_router.router)
    app.include_router(jobs_router.router)
    app.include_router(batches_router.router)
    app.include_router(worker_router.router)
    app.include_router(stats_router.router)
    app.include_router(admin_router.router)
    app.include_router(wiki_router.router)
    app.include_router(tutorials_router.router)

    if cfg.oms_static_dir:
        static_root = Path(cfg.oms_static_dir).resolve()
        index_file = (static_root / "index.html").resolve()
        if static_root.is_dir() and index_file.is_file():
            @app.get("/{full_path:path}", include_in_schema=False)
            async def serve_spa(full_path: str, request: Request) -> FileResponse:
                normalized = full_path.lstrip("/")
                if normalized in _RESERVED_NON_SPA_EXACT or normalized.startswith("api/"):
                    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")

                raw_path_bytes = request.scope.get("raw_path") or b""
                raw_path_str = raw_path_bytes.decode("latin-1", errors="ignore")
                if (
                    ".." in normalized
                    or "\\" in normalized
                    or "\x00" in normalized
                    or ".." in raw_path_str
                    or "%2e%2e" in raw_path_str.lower()
                ):
                    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")

                if normalized:
                    candidate = (static_root / normalized).resolve()
                    try:
                        candidate.relative_to(static_root)
                    except ValueError as exc:
                        raise HTTPException(
                            status_code=status.HTTP_404_NOT_FOUND, detail="Not Found"
                        ) from exc
                    if candidate.is_file():
                        return FileResponse(candidate)

                return FileResponse(index_file, media_type="text/html; charset=utf-8")

    return app


def get_asgi_app() -> FastAPI:
    """ASGI factory entrypoint for `uvicorn oms.main:get_asgi_app --factory`."""
    return create_app()
