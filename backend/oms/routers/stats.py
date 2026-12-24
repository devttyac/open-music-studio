"""User and Admin usage statistics, latency p50/p95 splits, CU burn, disk quota, and worker telemetry."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Depends, Request
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from oms.auth import (
    AuthContext,
    compute_user_disk_bytes,
    get_db,
    get_settings,
    get_storage,
    require_admin,
    require_user,
)
from oms.config import Settings
from oms.models import Job, Track, UsageQuota, User, WorkerHeartbeat, utcnow
from oms.observability import compute_percentile
from oms.storage import StorageManager

router = APIRouter(prefix="/api/stats", tags=["stats"])


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


async def _worker_telemetry_snapshot(
    db: AsyncSession,
    settings: Settings,
    *,
    include_active_job_id: bool = False,
) -> list[dict[str, Any]]:
    now = utcnow()
    cutoff = now - timedelta(seconds=settings.worker_offline_threshold_seconds)
    rows = (await db.execute(select(WorkerHeartbeat).order_by(WorkerHeartbeat.last_seen_at.desc()))).scalars().all()
    out: list[dict[str, Any]] = []
    for hb in rows:
        last_seen = _as_utc(hb.last_seen_at)
        effective_status = "offline" if last_seen < cutoff else hb.status
        idle_limit_sec = hb.idle_shutdown_minutes * 60
        auto_off_remaining = max(0, idle_limit_sec - hb.idle_sec) if effective_status == "online" else 0
        entry: dict[str, Any] = {
            "worker_id": hb.worker_id,
            "gpu_model": hb.gpu_model,
            "status": effective_status,
            "busy": bool(hb.active_job_id),
            "vram_used_mb": hb.vram_used_mb,
            "vram_total_mb": hb.vram_total_mb,
            "uptime_sec": hb.uptime_sec,
            "idle_sec": hb.idle_sec,
            "idle_shutdown_minutes": hb.idle_shutdown_minutes,
            "auto_shutdown_remaining_sec": auto_off_remaining,
            "estimated_cu_session": round(hb.estimated_cu_session, 4),
            "shutdown_requested": hb.shutdown_requested_at is not None,
            "last_seen_at": last_seen.isoformat(),
        }
        if include_active_job_id:
            entry["active_job_id"] = hb.active_job_id
        out.append(entry)
    return out


def _job_latency_summary(jobs: list[Job]) -> dict[str, dict[str, float]]:
    q_vals = [float(j.queue_wait_ms) for j in jobs if j.queue_wait_ms is not None]
    g_vals = [float(j.gpu_infer_ms) for j in jobs if j.gpu_infer_ms is not None]
    u_vals = [float(j.upload_ms) for j in jobs if j.upload_ms is not None]
    t_vals = [float(j.total_ms) for j in jobs if j.total_ms is not None]
    return {
        "queue_wait_ms": {"p50": compute_percentile(q_vals, 50.0), "p95": compute_percentile(q_vals, 95.0)},
        "gpu_infer_ms": {"p50": compute_percentile(g_vals, 50.0), "p95": compute_percentile(g_vals, 95.0)},
        "upload_ms": {"p50": compute_percentile(u_vals, 50.0), "p95": compute_percentile(u_vals, 95.0)},
        "total_ms": {"p50": compute_percentile(t_vals, 50.0), "p95": compute_percentile(t_vals, 95.0)},
    }


@router.get("/me")
async def get_my_stats(
    request: Request,
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    now = utcnow()
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

    jobs = (
        await db.execute(select(Job).where(Job.owner_user_id == ctx.user.id))
    ).scalars().all()

    jobs_by_type: dict[str, int] = {}
    for j in jobs:
        jobs_by_type[j.job_type] = jobs_by_type.get(j.job_type, 0) + 1

    completed = sum(1 for j in jobs if j.status == "completed")
    failed = sum(1 for j in jobs if j.status in {"failed", "dismissed"})
    terminal = completed + failed
    success_rate = round((completed / terminal) * 100.0, 2) if terminal > 0 else 100.0

    cu_today = round(
        sum(float(j.estimated_cu or 0.0) for j in jobs if _as_utc(j.created_at) >= day_start), 4
    )
    cu_month = round(
        sum(float(j.estimated_cu or 0.0) for j in jobs if _as_utc(j.created_at) >= month_start), 4
    )
    cu_total = round(sum(float(j.estimated_cu or 0.0) for j in jobs), 4)

    tracks_count = int(
        (
            await db.execute(
                select(func.count(Track.id)).where(
                    Track.owner_user_id == ctx.user.id, Track.status != "deleted"
                )
            )
        ).scalar_one()
    )
    disk_used_bytes = await compute_user_disk_bytes(db, ctx.user.id)
    disk_quota_bytes = ctx.quota.storage_quota_mb * 1024 * 1024

    # Never expose another user's `active_job_id` on `/api/stats/me` (`D6-02`).
    workers = await _worker_telemetry_snapshot(db, settings, include_active_job_id=False)
    http_lat = request.app.state.metrics.http_latency_summary()

    return {
        "user_id": ctx.user.id,
        "jobs_total": len(jobs),
        "jobs_by_type": jobs_by_type,
        "completed_jobs": completed,
        "failed_jobs": failed,
        "success_rate_pct": success_rate,
        "tracks_created": tracks_count,
        "disk_used_bytes": disk_used_bytes,
        "disk_quota_bytes": disk_quota_bytes,
        "disk_used_mb": round(disk_used_bytes / (1024 * 1024), 2),
        "disk_quota_mb": ctx.quota.storage_quota_mb,
        "estimated_cu_today": cu_today,
        "estimated_cu_month": cu_month,
        "estimated_cu_total": cu_total,
        "monthly_cu_budget": ctx.quota.monthly_cu_budget,
        "latencies": _job_latency_summary(jobs),
        "api_http_latency": http_lat,
        "workers": workers,
    }


async def _get_global_stats(
    request: Request,
    db: AsyncSession,
    settings: Settings,
    storage: StorageManager,
) -> dict[str, Any]:
    now = utcnow()
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

    all_jobs = (await db.execute(select(Job))).scalars().all()
    all_users = (await db.execute(select(User).order_by(User.created_at.asc()))).scalars().all()

    jobs_by_type: dict[str, int] = {}
    for j in all_jobs:
        jobs_by_type[j.job_type] = jobs_by_type.get(j.job_type, 0) + 1

    completed = sum(1 for j in all_jobs if j.status == "completed")
    failed = sum(1 for j in all_jobs if j.status in {"failed", "dismissed"})
    queued = sum(1 for j in all_jobs if j.status == "queued")
    total_cu = round(sum(float(j.estimated_cu or 0.0) for j in all_jobs), 4)
    month_cu = round(
        sum(float(j.estimated_cu or 0.0) for j in all_jobs if _as_utc(j.created_at) >= month_start), 4
    )

    per_user: list[dict[str, Any]] = []
    for user in all_users:
        user_jobs = [j for j in all_jobs if j.owner_user_id == user.id]
        disk_bytes = await compute_user_disk_bytes(db, user.id)
        quota = await db.get(UsageQuota, user.id)
        per_user.append(
            {
                "user_id": user.id,
                "email": user.email,
                "display_name": user.display_name,
                "role": user.role,
                "is_active": user.is_active,
                "jobs_total": len(user_jobs),
                "completed_jobs": sum(1 for j in user_jobs if j.status == "completed"),
                "failed_jobs": sum(1 for j in user_jobs if j.status in {"failed", "dismissed"}),
                "estimated_cu_total": round(sum(float(j.estimated_cu or 0.0) for j in user_jobs), 4),
                "disk_used_bytes": disk_bytes,
                "storage_quota_mb": quota.storage_quota_mb if quota else settings.default_storage_quota_mb,
            }
        )

    workers = await _worker_telemetry_snapshot(db, settings, include_active_job_id=True)
    http_lat = request.app.state.metrics.http_latency_summary()

    return {
        "total_users": len(all_users),
        "jobs_total": len(all_jobs),
        "jobs_queued": queued,
        "completed_jobs": completed,
        "failed_jobs": failed,
        "jobs_by_type": jobs_by_type,
        "estimated_cu_month": month_cu,
        "estimated_cu_total": total_cu,
        "free_disk_bytes": storage.free_disk_bytes(),
        "latencies": _job_latency_summary(all_jobs),
        "api_http_latency": http_lat,
        "workers": workers,
        "per_user": per_user,
    }


@router.get("/global")
async def get_global_stats(
    request: Request,
    _ctx: AuthContext = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
    storage: StorageManager = Depends(get_storage),
) -> dict[str, Any]:
    return await _get_global_stats(request, db, settings, storage)


@router.get("/admin")
async def get_admin_stats_alias(
    request: Request,
    _ctx: AuthContext = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
    storage: StorageManager = Depends(get_storage),
) -> dict[str, Any]:
    return await _get_global_stats(request, db, settings, storage)
