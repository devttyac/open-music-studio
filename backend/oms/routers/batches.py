"""Bulk Batch Jobs queue creation (JSON & bounded CSV), pause, resume, and cancel remaining routes."""

from __future__ import annotations

import csv
import io
import random

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import ValidationError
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
    require_user,
)
from oms.models import AudioSeed, BatchJob, Job, Track, Workspace, utcnow
from oms.scheduler import refresh_batch_status
from oms.schemas import BatchCreateRequest, BatchDetailOut, BatchItemSpec, BatchJobOut, JobOut
from oms.security import build_struq_envelope, sanitize_untrusted_text
from oms.serverless import ServerlessWakeCoordinator
from oms.sse import SSEBroker

router = APIRouter(prefix="/api/batches", tags=["batches"])

_MAX_BATCH_ITEMS = 100


def get_wake_coordinator(request: Request) -> ServerlessWakeCoordinator:
    return request.app.state.wake_coordinator


def _parse_csv_items(csv_text: str) -> list[BatchItemSpec]:
    reader = csv.DictReader(io.StringIO(csv_text.strip()))
    if not reader.fieldnames:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": "BATCH_CSV_EMPTY", "message": "CSV must include a header row"},
        )

    items: list[BatchItemSpec] = []
    errors: list[dict[str, object]] = []
    for row_idx, raw_row in enumerate(reader, start=1):
        # Enforce 100-row cap BEFORE parsing remaining rows (`D2-PI-07`).
        if row_idx > _MAX_BATCH_ITEMS:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail={
                    "code": "BATCH_TOO_LARGE",
                    "message": f"Batch CSV cannot exceed {_MAX_BATCH_ITEMS} rows",
                },
            )
        row_num = row_idx + 1
        cleaned = {k.strip(): (v.strip() if isinstance(v, str) else v) for k, v in raw_row.items() if k}
        candidate: dict[str, object] = {
            "job_type": cleaned.get("job_type") or "text2music",
            "mode": cleaned.get("mode") or "simple",
            "title": cleaned.get("title") or None,
            "caption": cleaned.get("caption") or "",
            "lyrics": cleaned.get("lyrics") or "",
            "style_prompt": cleaned.get("style_prompt") or "",
            "exclude_styles": cleaned.get("exclude_styles") or "",
            "instrumental": str(cleaned.get("instrumental", "")).lower() in {"1", "true", "yes"},
            "parent_seed_id": cleaned.get("parent_seed_id") or None,
            "parent_track_id": cleaned.get("parent_track_id") or None,
        }
        if cleaned.get("bpm"):
            candidate["bpm"] = cleaned["bpm"]
        if cleaned.get("duration"):
            candidate["duration"] = cleaned["duration"]
        if cleaned.get("seed"):
            candidate["seed"] = cleaned["seed"]
        if cleaned.get("cover_strength"):
            candidate["cover_strength"] = cleaned["cover_strength"]

        try:
            items.append(BatchItemSpec.model_validate(candidate))
        except ValidationError as exc:
            errors.append({"row": row_num, "errors": exc.errors()})

    if errors:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "code": "BATCH_VALIDATION_FAILED",
                "message": "One or more CSV rows failed validation; zero jobs were enqueued",
                "row_errors": errors,
            },
        )
    if not items:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": "BATCH_CSV_EMPTY", "message": "CSV contains no data rows"},
        )
    return items


@router.get("", response_model=list[BatchJobOut])
async def list_batches(
    workspace_id: str | None = None,
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
) -> list[BatchJobOut]:
    stmt = select(BatchJob).where(BatchJob.owner_user_id == ctx.user.id)
    if workspace_id:
        stmt = stmt.where(BatchJob.workspace_id == workspace_id)
    stmt = stmt.order_by(BatchJob.created_at.desc())
    rows = (await db.execute(stmt)).scalars().all()
    return [BatchJobOut.model_validate(r) for r in rows]


@router.post("", response_model=BatchDetailOut, status_code=status.HTTP_202_ACCEPTED)
async def create_batch(
    body: BatchCreateRequest,
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
    sse_broker: SSEBroker = Depends(get_sse_broker),
    wake_coordinator: ServerlessWakeCoordinator = Depends(get_wake_coordinator),
) -> BatchDetailOut:
    assert_owned(await db.get(Workspace, body.workspace_id), ctx.user, "Workspace")

    if body.auto_shutdown_gpu and ctx.user.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "ADMIN_REQUIRED",
                "message": "auto_shutdown_gpu is restricted to administrator accounts",
            },
        )

    items = body.items if body.items is not None else _parse_csv_items(body.csv_text or "")
    if not items:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Batch must contain at least one item",
        )
    if len(items) > _MAX_BATCH_ITEMS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Batch cannot exceed {_MAX_BATCH_ITEMS} items per import",
        )

    # Validate ownership of every referenced seed/track atomically before inserting anything.
    for idx, item in enumerate(items, start=1):
        if item.job_type == "cover":
            seed = await db.get(AudioSeed, item.parent_seed_id)
            if seed is None or seed.owner_user_id != ctx.user.id:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail={"row": idx, "message": "Referenced parent_seed_id not found"},
                )
        elif item.job_type == "stem_split":
            track = await db.get(Track, item.parent_track_id)
            if track is None or track.owner_user_id != ctx.user.id or track.status == "deleted":
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail={"row": idx, "message": "Referenced parent_track_id not found"},
                )

    await enforce_job_quotas(
        db,
        user=ctx.user,
        quota=ctx.quota,
        job_types=[it.job_type for it in items],
        requested_count=len(items),
        is_bulk_batch=True,
    )

    safe_batch_name = sanitize_untrusted_text(body.name, 160) or "Untitled Batch"
    batch = BatchJob(
        owner_user_id=ctx.user.id,
        workspace_id=body.workspace_id,
        name=safe_batch_name,
        source_format=body.source_format,
        status="queued",
        total_items=len(items),
        completed_items=0,
        failed_items=0,
        auto_shutdown_gpu=body.auto_shutdown_gpu,
    )
    db.add(batch)
    await db.flush()

    created_jobs: list[Job] = []
    for idx, item in enumerate(items, start=1):
        struq = build_struq_envelope(
            task=item.job_type,
            caption=item.caption,
            lyrics=item.lyrics,
            style_prompt=item.style_prompt,
            exclude_styles=item.exclude_styles,
        )
        engine_id = "demucs-htdemucs" if item.job_type == "stem_split" else "ace-step-1.5"
        seed_val = item.seed if item.seed is not None else random.randint(1, 2_147_483_646)
        # Prompt text is dispatched STRICTLY inside versioned `struq` envelope (`D1-PI-01`).
        job = Job(
            owner_user_id=ctx.user.id,
            workspace_id=body.workspace_id,
            batch_job_id=batch.id,
            job_type=item.job_type,
            engine_id=engine_id,
            status="queued",
            payload_json={
                "mode": item.mode,
                "title": sanitize_untrusted_text(item.title or f"{safe_batch_name} #{idx}", 160),
                "instrumental": item.instrumental,
                "bpm": item.bpm,
                "duration": item.duration,
                "seed": seed_val,
                "parent_seed_id": item.parent_seed_id,
                "parent_track_id": item.parent_track_id,
                "cover_strength": item.cover_strength,
                "struq": struq,
            },
        )
        db.add(job)
        created_jobs.append(job)

    await db.commit()
    await db.refresh(batch)
    for j in created_jobs:
        await db.refresh(j)

    sse_broker.publish(
        ctx.user.id,
        "batch_update",
        {"batch_id": batch.id, "status": batch.status, "total_items": batch.total_items},
    )
    await wake_coordinator.maybe_wake_background(
        db,
        reason="batch_enqueued",
        job_count=len(created_jobs),
        user_id=ctx.user.id,
        min_user_cooldown_seconds=wake_coordinator.cooldown_seconds,
    )
    base = BatchJobOut.model_validate(batch).model_dump()
    return BatchDetailOut(**base, jobs=[JobOut.model_validate(j) for j in created_jobs])


@router.get("/{batch_id}", response_model=BatchDetailOut)
async def get_batch_detail(
    batch_id: str,
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
) -> BatchDetailOut:
    batch = assert_owned(await db.get(BatchJob, batch_id), ctx.user, "Batch job")
    jobs = (
        await db.execute(
            select(Job).where(Job.batch_job_id == batch.id).order_by(Job.created_at.asc())
        )
    ).scalars().all()
    base = BatchJobOut.model_validate(batch).model_dump()
    return BatchDetailOut(**base, jobs=[JobOut.model_validate(j) for j in jobs])


@router.post("/{batch_id}/pause", response_model=BatchJobOut)
async def pause_batch(
    batch_id: str,
    request: Request,
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
    sse_broker: SSEBroker = Depends(get_sse_broker),
) -> BatchJobOut:
    batch = assert_owned(await db.get(BatchJob, batch_id), ctx.user, "Batch job")
    if batch.status in {"completed", "cancelled", "partial_failed"}:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Batch is already finished")
    batch.status = "paused"
    batch.updated_at = utcnow()
    await db.commit()
    await append_audit_event(
        db,
        actor_user_id=ctx.user.id,
        action="batch.paused",
        target_type="batch_job",
        target_id=batch.id,
        ip_address=get_client_ip(request),
        correlation_id=get_correlation_id(request),
    )
    await db.refresh(batch)
    sse_broker.publish(ctx.user.id, "batch_update", {"batch_id": batch.id, "status": batch.status})
    return BatchJobOut.model_validate(batch)


@router.post("/{batch_id}/resume", response_model=BatchJobOut)
async def resume_batch(
    batch_id: str,
    request: Request,
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
    sse_broker: SSEBroker = Depends(get_sse_broker),
    wake_coordinator: ServerlessWakeCoordinator = Depends(get_wake_coordinator),
) -> BatchJobOut:
    batch = assert_owned(await db.get(BatchJob, batch_id), ctx.user, "Batch job")
    if batch.status != "paused":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Batch is not paused")
    batch.status = "queued"
    await refresh_batch_status(db, batch.id)
    await db.commit()
    await append_audit_event(
        db,
        actor_user_id=ctx.user.id,
        action="batch.resumed",
        target_type="batch_job",
        target_id=batch.id,
        ip_address=get_client_ip(request),
        correlation_id=get_correlation_id(request),
    )
    await db.refresh(batch)
    sse_broker.publish(ctx.user.id, "batch_update", {"batch_id": batch.id, "status": batch.status})
    queued_count = len(
        (
            await db.execute(
                select(Job.id).where(Job.batch_job_id == batch.id, Job.status == "queued")
            )
        ).scalars().all()
    )
    if queued_count > 0:
        await wake_coordinator.maybe_wake_background(
            db,
            reason="batch_resumed",
            job_count=queued_count,
            user_id=ctx.user.id,
            min_user_cooldown_seconds=wake_coordinator.resume_cooldown_seconds,
        )
    return BatchJobOut.model_validate(batch)


async def _cancel_remaining(
    batch_id: str,
    request: Request,
    ctx: AuthContext,
    db: AsyncSession,
    sse_broker: SSEBroker,
) -> BatchJobOut:
    batch = assert_owned(await db.get(BatchJob, batch_id), ctx.user, "Batch job")
    jobs = (
        await db.execute(select(Job).where(Job.batch_job_id == batch.id, Job.status == "queued"))
    ).scalars().all()
    now = utcnow()
    cancelled_count = 0
    for j in jobs:
        j.status = "cancelled"
        j.completed_at = now
        cancelled_count += 1

    await refresh_batch_status(db, batch.id)
    await append_audit_event(
        db,
        action="batch.cancel_remaining",
        actor_user_id=ctx.user.id,
        target_type="batch_job",
        target_id=batch.id,
        ip_address=get_client_ip(request),
        correlation_id=get_correlation_id(request),
        metadata={"cancelled_items": cancelled_count},
    )
    await db.refresh(batch)
    sse_broker.publish(
        ctx.user.id,
        "batch_update",
        {"batch_id": batch.id, "status": batch.status, "cancelled_items": cancelled_count},
    )
    return BatchJobOut.model_validate(batch)


@router.post("/{batch_id}/cancel-remaining", response_model=BatchJobOut)
async def cancel_remaining_batch(
    batch_id: str,
    request: Request,
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
    sse_broker: SSEBroker = Depends(get_sse_broker),
) -> BatchJobOut:
    return await _cancel_remaining(batch_id, request, ctx, db, sse_broker)


@router.post("/{batch_id}/cancel", response_model=BatchJobOut)
async def cancel_batch_alias(
    batch_id: str,
    request: Request,
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
    sse_broker: SSEBroker = Depends(get_sse_broker),
) -> BatchJobOut:
    return await _cancel_remaining(batch_id, request, ctx, db, sse_broker)
