"""Job submission, listing, cancellation, SSE live events, and admin GPU drain trigger."""

from __future__ import annotations

import random

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oms.audit import append_audit_event
from oms.auth import (
    AuthContext,
    assert_owned,
    enforce_job_quotas,
    get_client_ip,
    get_correlation_id,
    get_db,
    get_sse_broker,
    require_admin,
    require_user,
)
from oms.models import AudioSeed, BatchJob, Job, Track, TrackStem, WorkerHeartbeat, Workspace, utcnow
from oms.scheduler import refresh_batch_status
from oms.schemas import JobEnqueueResponse, JobOut, JobSubmitRequest
from oms.security import build_struq_envelope, sanitize_untrusted_text
from oms.serverless import ServerlessWakeCoordinator
from oms.sse import SSEBroker

router = APIRouter(tags=["jobs"])


def get_wake_coordinator(request: Request) -> ServerlessWakeCoordinator:
    return request.app.state.wake_coordinator


async def _enqueue_job_request(
    body: JobSubmitRequest,
    ctx: AuthContext,
    db: AsyncSession,
    sse_broker: SSEBroker,
    wake_coordinator: ServerlessWakeCoordinator | None = None,
) -> JobEnqueueResponse:
    assert_owned(await db.get(Workspace, body.workspace_id), ctx.user, "Workspace")

    if body.job_type == "cover":
        assert_owned(await db.get(AudioSeed, body.parent_seed_id), ctx.user, "Audio seed")
    elif body.job_type in {"repaint", "extend", "stem_split"}:
        parent = assert_owned(await db.get(Track, body.parent_track_id), ctx.user, "Track")
        if parent.status == "deleted":
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Track not found")
        if body.job_type == "repaint" and parent.duration_sec > 0 and body.repainting_end:
            if body.repainting_end > parent.duration_sec + 0.25:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail="repainting_end exceeds track duration",
                )
        if body.job_type == "stem_split" and not body.force:
            has_existing = (
                await db.execute(select(TrackStem.id).where(TrackStem.track_id == parent.id).limit(1))
            ).scalar_one_or_none()
            if has_existing is not None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Track already has stems; pass force=true to re-split",
                )

    count = body.batch_size if body.job_type in {"text2music", "cover"} else 1
    await enforce_job_quotas(
        db,
        user=ctx.user,
        quota=ctx.quota,
        job_types=[body.job_type] * count,
        requested_count=count,
        is_bulk_batch=False,
    )

    batch_job: BatchJob | None = None
    if count > 1:
        batch_job = BatchJob(
            owner_user_id=ctx.user.id,
            workspace_id=body.workspace_id,
            name=sanitize_untrusted_text(body.title or body.caption or "Inline Takes", 160) or "Inline Takes",
            source_format="inline",
            status="queued",
            total_items=count,
            completed_items=0,
            failed_items=0,
            auto_shutdown_gpu=False,
        )
        db.add(batch_job)
        await db.flush()

    struq = build_struq_envelope(
        task=body.job_type,
        caption=body.caption,
        lyrics=body.lyrics,
        style_prompt=body.style_prompt,
        exclude_styles=body.exclude_styles,
    )

    created: list[Job] = []
    for idx in range(count):
        seed_val = (body.seed + idx) if body.seed is not None else random.randint(1, 2_147_483_646)
        base_title = sanitize_untrusted_text(body.title or body.caption or "Untitled Track", 140) or "Untitled Track"
        take_title = f"{base_title} (Take {idx + 1})" if count > 1 else base_title
        # Prompt text is dispatched STRICTLY inside versioned `struq` envelope (`D1-PI-01`).
        payload = {
            "mode": body.mode,
            "title": take_title,
            "instrumental": body.instrumental,
            "bpm": body.bpm,
            "duration": body.duration,
            "seed": seed_val,
            "parent_track_id": body.parent_track_id,
            "parent_seed_id": body.parent_seed_id,
            "cover_strength": body.cover_strength,
            "repainting_start": body.repainting_start,
            "repainting_end": body.repainting_end,
            "extend_from_sec": body.extend_from_sec,
            "struq": struq,
        }
        job = Job(
            owner_user_id=ctx.user.id,
            workspace_id=body.workspace_id,
            batch_job_id=batch_job.id if batch_job else None,
            job_type=body.job_type,
            engine_id=body.engine_id,
            status="queued",
            payload_json=payload,
        )
        db.add(job)
        created.append(job)

    await db.commit()
    for job in created:
        await db.refresh(job)
        sse_broker.publish(
            ctx.user.id,
            "job_update",
            {"job_id": job.id, "status": job.status, "job_type": job.job_type},
        )

    if wake_coordinator is not None:
        await wake_coordinator.maybe_wake_background(
            db,
            reason="job_enqueued",
            job_count=len(created),
            user_id=ctx.user.id,
            min_user_cooldown_seconds=wake_coordinator.cooldown_seconds,
        )

    return JobEnqueueResponse(
        batch_job_id=batch_job.id if batch_job else None,
        job_ids=[j.id for j in created],
        jobs=[JobOut.model_validate(j) for j in created],
    )


@router.post("/api/jobs", response_model=JobEnqueueResponse, status_code=status.HTTP_202_ACCEPTED)
async def submit_jobs(
    body: JobSubmitRequest,
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
    sse_broker: SSEBroker = Depends(get_sse_broker),
    wake_coordinator: ServerlessWakeCoordinator = Depends(get_wake_coordinator),
) -> JobEnqueueResponse:
    return await _enqueue_job_request(body, ctx, db, sse_broker, wake_coordinator)


@router.post("/api/jobs/generate", response_model=JobEnqueueResponse, status_code=status.HTTP_202_ACCEPTED)
async def submit_jobs_generate_alias(
    body: JobSubmitRequest,
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
    sse_broker: SSEBroker = Depends(get_sse_broker),
    wake_coordinator: ServerlessWakeCoordinator = Depends(get_wake_coordinator),
) -> JobEnqueueResponse:
    return await _enqueue_job_request(body, ctx, db, sse_broker, wake_coordinator)


@router.get("/api/jobs", response_model=list[JobOut])
async def list_jobs(
    workspace_id: str | None = None,
    status_filter: str | None = Query(default=None, alias="status"),
    limit: int = Query(default=50, ge=1, le=200),
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
) -> list[JobOut]:
    stmt = select(Job).where(Job.owner_user_id == ctx.user.id)
    if workspace_id:
        stmt = stmt.where(Job.workspace_id == workspace_id)
    if status_filter:
        stmt = stmt.where(Job.status == status_filter)
    stmt = stmt.order_by(Job.created_at.desc()).limit(limit)
    rows = (await db.execute(stmt)).scalars().all()
    return [JobOut.model_validate(r) for r in rows]


@router.post("/api/jobs/dismiss-failed")
async def dismiss_failed_jobs(
    workspace_id: str | None = None,
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
    sse_broker: SSEBroker = Depends(get_sse_broker),
) -> dict[str, int]:
    """Mark failed jobs owned by the caller as `dismissed` (preserves daily/monthly/CU quotas & stats)."""
    if workspace_id is not None:
        assert_owned(await db.get(Workspace, workspace_id), ctx.user, "Workspace")
    stmt = select(Job).where(Job.owner_user_id == ctx.user.id, Job.status == "failed")
    if workspace_id is not None:
        stmt = stmt.where(Job.workspace_id == workspace_id)
    rows = (await db.execute(stmt)).scalars().all()
    for row in rows:
        row.status = "dismissed"
    if rows:
        await db.commit()
        sse_broker.publish(ctx.user.id, "job_update", {"status": "dismissed", "dismissed_count": len(rows)})
    return {"dismissed_count": len(rows)}


@router.get("/api/jobs/{job_id}", response_model=JobOut)
async def get_job(
    job_id: str,
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
) -> JobOut:
    job = assert_owned(await db.get(Job, job_id), ctx.user, "Job")
    return JobOut.model_validate(job)


@router.post("/api/jobs/{job_id}/cancel", response_model=JobOut)
async def cancel_job(
    job_id: str,
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
    sse_broker: SSEBroker = Depends(get_sse_broker),
) -> JobOut:
    job = assert_owned(await db.get(Job, job_id), ctx.user, "Job")
    if job.status != "queued":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Only queued jobs can be cancelled (current status: {job.status})",
        )
    job.status = "cancelled"
    job.completed_at = utcnow()
    if job.batch_job_id:
        await refresh_batch_status(db, job.batch_job_id)
    await db.commit()
    await db.refresh(job)
    sse_broker.publish(ctx.user.id, "job_update", {"job_id": job.id, "status": "cancelled"})
    return JobOut.model_validate(job)


@router.post("/api/jobs/{job_id}/dismiss", response_model=JobOut)
async def dismiss_job(
    job_id: str,
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
    sse_broker: SSEBroker = Depends(get_sse_broker),
) -> JobOut:
    """Dismiss a single failed job from Active & Recent Jobs while preserving quota & stats accounting."""
    job = assert_owned(await db.get(Job, job_id), ctx.user, "Job")
    if job.status == "dismissed":
        return JobOut.model_validate(job)
    if job.status != "failed":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Only failed jobs can be dismissed (current status: {job.status})",
        )
    job.status = "dismissed"
    await db.commit()
    await db.refresh(job)
    sse_broker.publish(ctx.user.id, "job_update", {"job_id": job.id, "status": "dismissed"})
    return JobOut.model_validate(job)


async def _sse_stream(
    ctx: AuthContext,
    sse_broker: SSEBroker,
    max_events: int | None = None,
) -> StreamingResponse:
    return StreamingResponse(
        sse_broker.subscribe(ctx.user.id, max_events=max_events),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/api/events")
async def events_stream(
    max_events: int | None = Query(default=None, ge=1, le=500),
    ctx: AuthContext = Depends(require_user),
    sse_broker: SSEBroker = Depends(get_sse_broker),
) -> StreamingResponse:
    return await _sse_stream(ctx, sse_broker, max_events=max_events)


@router.get("/api/events/stream")
async def events_stream_alias(
    max_events: int | None = Query(default=None, ge=1, le=500),
    ctx: AuthContext = Depends(require_user),
    sse_broker: SSEBroker = Depends(get_sse_broker),
) -> StreamingResponse:
    return await _sse_stream(ctx, sse_broker, max_events=max_events)


@router.post("/api/worker-control/shutdown")
async def request_gpu_shutdown(
    request: Request,
    worker_id: str | None = None,
    force: bool = False,
    ctx: AuthContext = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    sse_broker: SSEBroker = Depends(get_sse_broker),
    wake_coordinator: ServerlessWakeCoordinator = Depends(get_wake_coordinator),
) -> dict[str, object]:
    """Admin-only Top Bar Shut Down GPU trigger (`D3-01`): drains online worker(s) and optionally hard-stops serverless runtime."""
    stmt = select(WorkerHeartbeat)
    if worker_id:
        stmt = stmt.where(WorkerHeartbeat.worker_id == worker_id)
    workers = (await db.execute(stmt)).scalars().all()
    now = utcnow()
    updated_ids: list[str] = []
    for w in workers:
        if w.status != "offline":
            w.shutdown_requested_at = now
            w.shutdown_requested_by = ctx.user.id
            w.status = "draining"
            updated_ids.append(w.worker_id)

    await db.commit()

    cfg = getattr(request.app.state, "settings", None)
    colab_wid = getattr(cfg, "colab_worker_id", "colab-auto-1")
    targets_colab = (worker_id is None) or (worker_id == colab_wid)
    serverless_stop: dict[str, object] | None = None
    if targets_colab and (
        force or (not updated_ids and wake_coordinator.adapter.provider_name == "colab")
    ):
        stop_result = await wake_coordinator.force_stop(emit_sse=not bool(updated_ids))
        serverless_stop = {
            "triggered": stop_result.triggered,
            "status": stop_result.status,
            "provider": stop_result.provider,
            "detail": stop_result.detail,
        }

    metadata: dict[str, object] = {
        "workers_draining": updated_ids,
        "severity": "high_privilege",
        "force": force,
    }
    if serverless_stop is not None:
        metadata["serverless_stop"] = serverless_stop

    await append_audit_event(
        db,
        action="worker.shutdown_requested",
        actor_user_id=ctx.user.id,
        target_type="worker",
        target_id=",".join(updated_ids) if updated_ids else (worker_id or "all"),
        ip_address=get_client_ip(request),
        correlation_id=get_correlation_id(request),
        metadata=metadata,
    )
    if updated_ids and not (serverless_stop and serverless_stop["triggered"] and force):
        sse_broker.publish_global("worker_status", {"status": "draining", "workers": updated_ids})
    elif updated_ids and serverless_stop and serverless_stop["triggered"] and force:
        sse_broker.publish_global("worker_status", {"status": "offline", "reason": "force_stopped"})

    resp_status = "draining"
    if serverless_stop is not None:
        if serverless_stop["triggered"] and (force or not updated_ids):
            resp_status = "stopped"
        elif not updated_ids:
            resp_status = "failed" if serverless_stop["status"] == "failed" else "offline"
    elif not updated_ids:
        resp_status = "offline"

    resp: dict[str, object] = {"status": resp_status, "workers": updated_ids}
    if serverless_stop is not None:
        resp["serverless_stop"] = serverless_stop
    return resp


@router.post("/api/worker-control/wake", status_code=status.HTTP_202_ACCEPTED)
async def request_gpu_wake(
    request: Request,
    ctx: AuthContext = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    wake_coordinator: ServerlessWakeCoordinator = Depends(get_wake_coordinator),
) -> dict[str, object]:
    """Admin-only manual wake trigger for configured serverless GPU worker."""
    result = await wake_coordinator.maybe_wake(
        db,
        reason="admin_manual_wake",
        job_count=0,
        force=True,
    )
    await append_audit_event(
        db,
        action="worker.wake_requested",
        actor_user_id=ctx.user.id,
        target_type="worker",
        target_id=result.provider,
        ip_address=get_client_ip(request),
        correlation_id=get_correlation_id(request),
        metadata={"status": result.status, "triggered": result.triggered, "provider": result.provider},
    )
    return {
        "triggered": result.triggered,
        "status": result.status,
        "provider": result.provider,
        "detail": result.detail,
    }
