"""Hardened public `/api/worker/*` HTTPS protocol endpoints (Bearer auth, worker binding, UUID checks, streaming caps, AI provenance)."""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import FileResponse
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from oms.audio import AudioValidationError, detect_audio_mime_from_magic, normalize_and_compute_peaks
from oms.auth import (
    enforce_storage_quota,
    ensure_user_defaults,
    get_db,
    get_settings,
    get_sse_broker,
    get_storage,
    require_worker,
)
from oms.config import Settings
from oms.models import (
    AudioSeed,
    Job,
    Track,
    TrackStem,
    User,
    WorkerHeartbeat,
    new_uuid,
    utcnow,
)
from oms.scheduler import FairJobScheduler, refresh_batch_status
from oms.schemas import (
    WorkerCompleteJsonRequest,
    WorkerFailRequest,
    WorkerHeartbeatRequest,
    WorkerHeartbeatResponse,
    WorkerPollRequest,
    WorkerProgressRequest,
)
from oms.security import sanitize_untrusted_text
from oms.sse import SSEBroker
from oms.storage import StorageManager

router = APIRouter(prefix="/api/worker", tags=["worker"], dependencies=[Depends(require_worker)])

_VALID_ARTIFACT_KINDS = frozenset({"audio", "master", "vocals", "drums", "bass", "other"})
_STEM_NAMES = ("vocals", "drums", "bass", "other")
_CHUNK_SIZE = 65536
_SAFE_WORKER_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def get_scheduler(request: Request) -> FairJobScheduler:
    return request.app.state.scheduler


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _validate_job_uuid(job_id: str) -> str:
    try:
        return str(uuid.UUID(str(job_id)))
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Invalid job_id format (UUID required)",
        ) from exc


def _assert_worker_id_matches_auth(request: Request, worker_id: str) -> None:
    """Enforce per-worker token identity binding (`PI-ADV-01`): reject mismatched worker_id with 403."""
    bound_wid = getattr(request.state, "authenticated_worker_id", None)
    if bound_wid is not None and worker_id != bound_wid:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Authenticated worker token is not authorized for this worker_id",
        )


def _resolve_required_worker_id(request: Request, explicit_worker_id: str | None) -> str:
    wid = (explicit_worker_id or "").strip() or (request.headers.get("x-worker-id") or "").strip()
    if not wid:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="worker_id is required (query/body parameter or X-Worker-ID header)",
        )
    if not _SAFE_WORKER_ID_RE.match(wid):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Invalid worker_id format",
        )
    _assert_worker_id_matches_auth(request, wid)
    return wid


def _compute_worker_command(hb: WorkerHeartbeat) -> str:
    if hb.shutdown_requested_at is not None or hb.status == "draining":
        return "shutdown" if not hb.active_job_id else "drain"
    return "continue"


def _estimate_cu_from_ms(gpu_infer_ms: int, gpu_model: str, settings: Settings) -> float:
    rate = settings.cu_rate_a100_per_hour if "a100" in gpu_model.lower() else settings.cu_rate_l4_per_hour
    hours = max(0.0, float(gpu_infer_ms)) / 3_600_000.0
    return round(hours * rate, 6)


@router.post("/heartbeat", response_model=WorkerHeartbeatResponse)
async def worker_heartbeat(
    body: WorkerHeartbeatRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
    sse_broker: SSEBroker = Depends(get_sse_broker),
) -> WorkerHeartbeatResponse:
    _assert_worker_id_matches_auth(request, body.worker_id)
    now = utcnow()
    hb = await db.get(WorkerHeartbeat, body.worker_id)
    if hb is None:
        hb = WorkerHeartbeat(
            worker_id=body.worker_id,
            gpu_model=body.gpu_model,
            status=body.status,
            active_job_id=body.active_job_id,
            vram_used_mb=body.vram_used_mb,
            vram_total_mb=body.vram_total_mb,
            uptime_sec=body.uptime_sec,
            idle_sec=body.idle_sec,
            idle_shutdown_minutes=settings.default_idle_shutdown_minutes,
            estimated_cu_session=body.estimated_cu_session,
            last_seen_at=now,
        )
        db.add(hb)
    else:
        prev_uptime = hb.uptime_sec
        hb.gpu_model = body.gpu_model
        hb.active_job_id = body.active_job_id
        hb.vram_used_mb = body.vram_used_mb
        hb.vram_total_mb = body.vram_total_mb
        hb.uptime_sec = body.uptime_sec
        hb.idle_sec = body.idle_sec
        hb.estimated_cu_session = body.estimated_cu_session
        hb.last_seen_at = now

        # Clear stale shutdown flag when worker goes offline or restarts a fresh session (incl. uptime_sec == 0).
        if body.status == "offline":
            hb.shutdown_requested_at = None
            hb.shutdown_requested_by = None
            hb.status = "offline"
        elif (
            hb.shutdown_requested_at is not None
            and 0 <= body.uptime_sec < 30
            and (
                prev_uptime > body.uptime_sec
                or (now - _as_utc(hb.shutdown_requested_at)).total_seconds() > max(5, body.uptime_sec)
            )
        ):
            hb.shutdown_requested_at = None
            hb.shutdown_requested_by = None
            hb.status = "busy" if body.active_job_id else body.status
        elif hb.shutdown_requested_at is not None:
            hb.status = "draining"
        else:
            hb.status = "busy" if body.active_job_id else body.status

    if body.active_job_id:
        job = await db.get(Job, body.active_job_id)
        if job is not None and job.worker_id == body.worker_id and job.status in {"claimed", "running"}:
            job.lease_expires_at = now + timedelta(seconds=settings.worker_lease_seconds)

    await db.commit()
    await db.refresh(hb)
    command = _compute_worker_command(hb)
    sse_broker.publish_global(
        "worker_heartbeat",
        {
            "worker_id": hb.worker_id,
            "gpu_model": hb.gpu_model,
            "status": hb.status,
            "busy": bool(hb.active_job_id),
            "estimated_cu_session": hb.estimated_cu_session,
            "command": command,
        },
    )
    return WorkerHeartbeatResponse(
        command=command,  # type: ignore[arg-type]
        idle_shutdown_minutes=hb.idle_shutdown_minutes,
        server_time=now,
    )


async def _poll_or_claim_next(
    worker_id: str,
    wait_seconds: int,
    db: AsyncSession,
    settings: Settings,
    scheduler: FairJobScheduler,
    sse_broker: SSEBroker,
) -> Response | dict[str, Any]:
    hb = await db.get(WorkerHeartbeat, worker_id)
    if hb is not None and (hb.shutdown_requested_at is not None or hb.status == "draining"):
        return {"command": _compute_worker_command(hb), "job": None}

    deadline = asyncio.get_running_loop().time() + max(0, min(wait_seconds, 30))
    while True:
        job = await scheduler.claim_next_job(
            db,
            worker_id=worker_id,
            settings=settings,
            sse_broker=sse_broker,
        )
        if job is not None:
            input_urls: dict[str, str] = {}
            payload = job.payload_json or {}
            if job.job_type == "cover" and payload.get("parent_seed_id"):
                input_urls["seed"] = f"/api/worker/jobs/{job.id}/input"
            elif job.job_type in {"repaint", "extend", "stem_split"} and payload.get("parent_track_id"):
                input_urls["source"] = f"/api/worker/jobs/{job.id}/input"

            return {
                "command": "continue",
                "job_id": job.id,
                "job_type": job.job_type,
                "engine_id": job.engine_id,
                "payload": payload,
                "input_urls": input_urls,
                "lease_seconds": settings.worker_lease_seconds,
                "attempt_count": job.attempt_count,
            }

        if asyncio.get_running_loop().time() >= deadline:
            return Response(status_code=status.HTTP_204_NO_CONTENT)
        await asyncio.sleep(0.25)


@router.get("/jobs/next")
async def worker_next_job(
    request: Request,
    worker_id: str = Query(default="default-worker", pattern=r"^[A-Za-z0-9._-]{1,64}$"),
    wait: int = Query(default=0, ge=0, le=30),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
    scheduler: FairJobScheduler = Depends(get_scheduler),
    sse_broker: SSEBroker = Depends(get_sse_broker),
) -> Any:
    _assert_worker_id_matches_auth(request, worker_id)
    return await _poll_or_claim_next(worker_id, wait, db, settings, scheduler, sse_broker)


@router.post("/poll")
async def worker_poll_alias(
    body: WorkerPollRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
    scheduler: FairJobScheduler = Depends(get_scheduler),
    sse_broker: SSEBroker = Depends(get_sse_broker),
) -> Any:
    _assert_worker_id_matches_auth(request, body.worker_id)
    wait = body.wait if body.wait is not None else 0
    return await _poll_or_claim_next(body.worker_id, wait, db, settings, scheduler, sse_broker)


async def _verify_active_worker_lease(db: AsyncSession, job_id: str, worker_id: str) -> Job:
    """Strictly validate UUID job_id, active lease status, exact worker_id ownership, and lease TTL."""
    valid_id = _validate_job_uuid(job_id)
    if not worker_id or not worker_id.strip():
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="worker_id is required",
        )
    job = await db.get(Job, valid_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")
    if job.status not in {"claimed", "running"}:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Job is not active (status={job.status})",
        )
    if not job.worker_id or job.worker_id != worker_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Worker does not hold this job lease")
    if job.lease_expires_at is not None and _as_utc(job.lease_expires_at) < utcnow():
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Job lease has expired")
    return job


async def _serve_job_input(
    job_id: str,
    worker_id: str,
    db: AsyncSession,
    storage: StorageManager,
) -> FileResponse:
    job = await _verify_active_worker_lease(db, job_id, worker_id)
    payload = job.payload_json or {}
    if job.job_type == "cover":
        seed_id = payload.get("parent_seed_id")
        seed = await db.get(AudioSeed, seed_id) if seed_id else None
        if seed is None or seed.owner_user_id != job.owner_user_id:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Input audio seed not found")
        path = storage.resolve_safe(seed.storage_rel_path)
        return FileResponse(path, media_type="audio/wav", filename=f"{seed.id}.wav")

    if job.job_type in {"repaint", "extend", "stem_split"}:
        track_id = payload.get("parent_track_id")
        track = await db.get(Track, track_id) if track_id else None
        if track is None or track.owner_user_id != job.owner_user_id or track.status == "deleted":
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Input track not found")
        path = storage.resolve_safe(track.audio_wav_path)
        return FileResponse(path, media_type="audio/wav", filename=f"{track.id}.wav")

    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="This job type has no input audio")


@router.get("/jobs/{job_id}/input")
async def worker_get_job_input(
    job_id: str,
    request: Request,
    worker_id: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    storage: StorageManager = Depends(get_storage),
) -> FileResponse:
    wid = _resolve_required_worker_id(request, worker_id)
    return await _serve_job_input(job_id, wid, db, storage)


@router.get("/inputs/{job_id}/{kind}")
async def worker_get_job_input_alias(
    job_id: str,
    kind: str,
    request: Request,
    worker_id: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    storage: StorageManager = Depends(get_storage),
) -> FileResponse:
    if kind not in {"seed", "source", "audio"}:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invalid input kind")
    wid = _resolve_required_worker_id(request, worker_id)
    return await _serve_job_input(job_id, wid, db, storage)


@router.post("/jobs/{job_id}/progress")
async def worker_job_progress(
    job_id: str,
    body: WorkerProgressRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
    sse_broker: SSEBroker = Depends(get_sse_broker),
) -> dict[str, object]:
    _assert_worker_id_matches_auth(request, body.worker_id)
    job = await _verify_active_worker_lease(db, job_id, body.worker_id)
    now = utcnow()
    job.status = "running"
    job.lease_expires_at = now + timedelta(seconds=settings.worker_lease_seconds)
    await db.commit()
    sse_broker.publish(
        job.owner_user_id,
        "job_update",
        {"job_id": job.id, "status": "running", "phase": body.phase, "progress_pct": body.progress_pct},
    )
    return {"status": "running", "lease_expires_at": job.lease_expires_at.isoformat()}


async def _stream_request_to_file_bounded(
    request: Request,
    dest: Path,
    max_bytes: int,
) -> tuple[int, str]:
    """Stream raw HTTP body in 64 KB chunks with immediate 413 abort and magic-byte header validation."""
    total = 0
    header_buf = bytearray()
    try:
        with open(dest, "wb") as fh:
            async for chunk in request.stream():
                if not chunk:
                    continue
                total += len(chunk)
                if total > max_bytes:
                    raise HTTPException(
                        status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                        detail="Artifact exceeds maximum allowed size",
                    )
                if len(header_buf) < 4096:
                    header_buf.extend(chunk[: 4096 - len(header_buf)])
                fh.write(chunk)
        mime = detect_audio_mime_from_magic(bytes(header_buf))
    except HTTPException:
        dest.unlink(missing_ok=True)
        raise
    except AudioValidationError as exc:
        dest.unlink(missing_ok=True)
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    except Exception:
        dest.unlink(missing_ok=True)
        raise
    return total, mime


async def _stream_upload_to_file_bounded(
    upload: Any,
    dest: Path,
    max_bytes: int,
) -> tuple[int, str]:
    """Stream multipart UploadFile in 64 KB chunks with immediate 413 abort and magic-byte validation."""
    total = 0
    header_buf = bytearray()
    try:
        with open(dest, "wb") as fh:
            while True:
                chunk = await upload.read(_CHUNK_SIZE)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise HTTPException(
                        status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                        detail="Uploaded artifact exceeds maximum allowed size",
                    )
                if len(header_buf) < 4096:
                    header_buf.extend(chunk[: 4096 - len(header_buf)])
                fh.write(chunk)
        mime = detect_audio_mime_from_magic(bytes(header_buf))
    except HTTPException:
        dest.unlink(missing_ok=True)
        raise
    except AudioValidationError as exc:
        dest.unlink(missing_ok=True)
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    except Exception:
        dest.unlink(missing_ok=True)
        raise
    return total, mime


@router.put("/jobs/{job_id}/artifact/{kind}")
async def worker_upload_artifact(
    job_id: str,
    kind: str,
    request: Request,
    worker_id: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
    storage: StorageManager = Depends(get_storage),
) -> dict[str, object]:
    if kind not in _VALID_ARTIFACT_KINDS:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Invalid artifact kind")
    wid = _resolve_required_worker_id(request, worker_id)
    job = await _verify_active_worker_lease(db, job_id, wid)

    tmp_dir = storage.job_tmp_dir(job.id)
    staged_key = "audio" if kind == "master" else kind
    staged_path = tmp_dir / f"{staged_key}.upload"
    total, _ = await _stream_request_to_file_bounded(request, staged_path, settings.max_worker_artifact_bytes)

    job.lease_expires_at = utcnow() + timedelta(seconds=settings.worker_lease_seconds)
    await db.commit()
    return {"staged": staged_key, "size_bytes": total}


def _extract_struq_fields(payload: dict[str, Any]) -> dict[str, str]:
    struq_data = (payload.get("struq") or {}).get("data") or {}
    return {
        "lyrics": str(struq_data.get("lyrics") or payload.get("lyrics") or ""),
        "style_prompt": str(struq_data.get("style_tags") or payload.get("style_prompt") or ""),
        "exclude_styles": str(struq_data.get("exclude_tags") or payload.get("exclude_styles") or ""),
    }


async def _ingest_audio_bytes_to_track(
    *,
    job: Job,
    raw_audio_path: Path,
    source_mime: str | None,
    meta: WorkerCompleteJsonRequest,
    db: AsyncSession,
    settings: Settings,
    storage: StorageManager,
    promoted_rel_paths: list[str],
) -> Track:
    tmp_dir = storage.job_tmp_dir(job.id)
    norm_wav = tmp_dir / f"norm_{uuid.uuid4().hex}.wav"
    try:
        probe, peaks = await normalize_and_compute_peaks(
            raw_audio_path,
            norm_wav,
            max_duration_sec=settings.max_audio_duration_seconds,
            bins=256,
            source_mime=source_mime,
            attach_ai_provenance=True,
        )
    except AudioValidationError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc

    owner = await db.get(User, job.owner_user_id)
    if owner is not None:
        quota, _ = await ensure_user_defaults(db, owner, settings)
        await enforce_storage_quota(
            db, user=owner, quota=quota, incoming_bytes=norm_wav.stat().st_size
        )

    track_id = new_uuid()
    wav_rel = storage.track_rel_path(job.owner_user_id, track_id, ".wav")
    _, final_size, _ = storage.move_file_atomic(norm_wav, wav_rel)
    promoted_rel_paths.append(wav_rel)

    peaks_rel = storage.peaks_rel_path(job.owner_user_id, track_id)
    storage.write_bytes_atomic(peaks_rel, json.dumps(peaks, separators=(",", ":")).encode("utf-8"))
    promoted_rel_paths.append(peaks_rel)

    payload = job.payload_json or {}
    struq_fields = _extract_struq_fields(payload)
    edit_region: dict[str, Any] | None = None
    if job.job_type == "repaint":
        edit_region = {
            "start_sec": payload.get("repainting_start"),
            "end_sec": payload.get("repainting_end"),
        }
    elif job.job_type == "extend":
        edit_region = {"extend_from_sec": payload.get("extend_from_sec")}

    track_status = "candidate" if job.job_type == "repaint" else "ready"
    title = sanitize_untrusted_text(
        str(meta.title or payload.get("title") or "Untitled Track"), 160
    ) or "Untitled Track"
    safe_lyrics = (
        sanitize_untrusted_text(meta.lyrics, 8000)
        if meta.lyrics is not None
        else struq_fields["lyrics"]
    )
    safe_style = (
        sanitize_untrusted_text(meta.style_prompt, 1000)
        if meta.style_prompt is not None
        else struq_fields["style_prompt"]
    )

    track = Track(
        id=track_id,
        owner_user_id=job.owner_user_id,
        workspace_id=job.workspace_id,
        job_id=job.id,
        parent_track_id=payload.get("parent_track_id"),
        parent_seed_id=payload.get("parent_seed_id"),
        operation=job.job_type,
        status=track_status,
        title=title,
        lyrics=safe_lyrics,
        style_prompt=safe_style,
        exclude_style=struq_fields["exclude_styles"],
        bpm=meta.bpm if meta.bpm is not None else payload.get("bpm"),
        duration_sec=round(probe.duration_sec, 3),
        seed_value=meta.seed_value if meta.seed_value is not None else payload.get("seed"),
        engine_id=job.engine_id,
        edit_region_json=edit_region,
        audio_wav_path=wav_rel,
        audio_mp3_path=None,
        peaks_rel_path=peaks_rel,
        size_bytes=final_size,
        is_starred=False,
    )
    db.add(track)
    await db.flush()
    return track


async def _ingest_stems(
    *,
    job: Job,
    stem_files: dict[str, Path],
    stem_mimes: dict[str, str],
    db: AsyncSession,
    settings: Settings,
    storage: StorageManager,
    promoted_rel_paths: list[str],
) -> list[TrackStem]:
    payload = job.payload_json or {}
    track_id = payload.get("parent_track_id")
    track = await db.get(Track, track_id) if track_id else None
    if track is None or track.owner_user_id != job.owner_user_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Parent track not found")

    missing = [s for s in _STEM_NAMES if s not in stem_files]
    if missing:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Missing required stems: {', '.join(missing)}",
        )

    tmp_dir = storage.job_tmp_dir(job.id)
    now = utcnow()
    normalized_stems: list[tuple[str, Path, dict[str, object]]] = []
    total_incoming_bytes = 0

    for stem_name in _STEM_NAMES:
        src = stem_files[stem_name]
        norm_wav = tmp_dir / f"stem_{stem_name}_{uuid.uuid4().hex}.wav"
        try:
            _, peaks = await normalize_and_compute_peaks(
                src,
                norm_wav,
                max_duration_sec=settings.max_audio_duration_seconds,
                bins=256,
                source_mime=stem_mimes.get(stem_name),
                attach_ai_provenance=True,
            )
        except AudioValidationError as exc:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
        total_incoming_bytes += norm_wav.stat().st_size
        normalized_stems.append((stem_name, norm_wav, peaks))

    owner = await db.get(User, job.owner_user_id)
    if owner is not None:
        quota, _ = await ensure_user_defaults(db, owner, settings)
        await enforce_storage_quota(db, user=owner, quota=quota, incoming_bytes=total_incoming_bytes)

    saved: list[TrackStem] = []
    for stem_name, norm_wav, peaks in normalized_stems:
        stem_rel = storage.stem_rel_path(job.owner_user_id, track.id, stem_name)
        _, final_size, _ = storage.move_file_atomic(norm_wav, stem_rel)
        promoted_rel_paths.append(stem_rel)

        existing = (
            await db.execute(
                select(TrackStem).where(
                    TrackStem.track_id == track.id,
                    TrackStem.stem_name == stem_name,
                )
            )
        ).scalar_one_or_none()
        stem_id = existing.id if existing else new_uuid()
        peaks_rel = storage.peaks_rel_path(job.owner_user_id, stem_id)
        storage.write_bytes_atomic(peaks_rel, json.dumps(peaks, separators=(",", ":")).encode("utf-8"))
        promoted_rel_paths.append(peaks_rel)

        if existing is None:
            stem_row = TrackStem(
                id=stem_id,
                track_id=track.id,
                owner_user_id=job.owner_user_id,
                stem_name=stem_name,
                storage_rel_path=stem_rel,
                peaks_rel_path=peaks_rel,
                size_bytes=final_size,
                last_accessed_at=now,
                created_at=now,
            )
            db.add(stem_row)
            saved.append(stem_row)
        else:
            existing.storage_rel_path = stem_rel
            existing.peaks_rel_path = peaks_rel
            existing.size_bytes = final_size
            existing.last_accessed_at = now
            saved.append(existing)

    await db.flush()
    return saved


@router.post("/jobs/{job_id}/complete")
async def worker_complete_job(
    job_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
    storage: StorageManager = Depends(get_storage),
    sse_broker: SSEBroker = Depends(get_sse_broker),
) -> dict[str, Any]:
    valid_job_id = _validate_job_uuid(job_id)

    # Pre-check job state before parsing or writing any uploads (`CR-005`).
    existing_job = await db.get(Job, valid_job_id)
    if existing_job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")
    if existing_job.status == "completed":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Job is already completed",
        )
    if existing_job.status not in {"claimed", "running"}:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Job is not active (status={existing_job.status})",
        )

    content_type = (request.headers.get("content-type") or "").lower()
    uploaded_files: dict[str, Path] = {}
    uploaded_mimes: dict[str, str] = {}
    parsed_meta: WorkerCompleteJsonRequest
    tmp_created = False
    form: Any = None

    try:
        if "multipart/form-data" in content_type:
            # Unconditionally require worker identity + active lease + Content-Length + bounded stream BEFORE request.form() (`D2-PI-01`).
            pre_wid = (
                (request.headers.get("x-worker-id") or "").strip()
                or getattr(request.state, "authenticated_worker_id", None)
            )
            if not pre_wid:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="X-Worker-ID header is required for multipart completion",
                )
            if not _SAFE_WORKER_ID_RE.match(pre_wid):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail="Invalid X-Worker-ID header format",
                )
            _assert_worker_id_matches_auth(request, pre_wid)
            await _verify_active_worker_lease(db, valid_job_id, pre_wid)

            max_multipart_bytes = settings.max_worker_artifact_bytes * 4 + 2_000_000
            raw_cl = request.headers.get("content-length")
            if raw_cl is None:
                raise HTTPException(
                    status_code=status.HTTP_411_LENGTH_REQUIRED,
                    detail="Content-Length header is required for multipart completion",
                )
            try:
                cl_val = int(raw_cl)
            except ValueError as exc:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Invalid Content-Length header",
                ) from exc
            if cl_val < 0:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Invalid Content-Length header",
                )
            if cl_val > max_multipart_bytes:
                raise HTTPException(
                    status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                    detail="Multipart payload exceeds maximum allowed size",
                )

            # Hard receive-stream byte-counter cap prevents spoofed-Content-Length or chunked spool DoS.
            orig_receive = request._receive
            bytes_received = 0

            async def _bounded_receive() -> dict[str, Any]:
                nonlocal bytes_received
                message = await orig_receive()
                if message.get("type") == "http.request":
                    bytes_received += len(message.get("body", b""))
                    if bytes_received > max_multipart_bytes:
                        raise HTTPException(
                            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                            detail="Multipart payload exceeds maximum allowed size",
                        )
                return message

            request._receive = _bounded_receive
            try:
                form = await request.form()
            finally:
                request._receive = orig_receive

            form_wid = str(form.get("worker_id") or "").strip()
            if form_wid and form_wid != pre_wid:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="worker_id mismatch between X-Worker-ID header and form body",
                )
            raw_wid = form_wid or pre_wid
            raw_meta: dict[str, Any] = {"worker_id": raw_wid}
            for field in ("gpu_infer_ms", "upload_ms", "estimated_cu", "seed_value", "bpm", "title", "lyrics", "style_prompt"):
                val = form.get(field)
                if isinstance(val, str) and val.strip() != "":
                    raw_meta[field] = val.strip()
            try:
                parsed_meta = WorkerCompleteJsonRequest.model_validate(raw_meta)
            except (ValidationError, ValueError) as exc:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=str(exc),
                ) from exc

            _assert_worker_id_matches_auth(request, parsed_meta.worker_id)
            job = await _verify_active_worker_lease(db, valid_job_id, parsed_meta.worker_id)
            tmp_dir = storage.job_tmp_dir(job.id)
            tmp_created = True

            for key in ("audio", "master", "vocals", "drums", "bass", "other"):
                upload = form.get(key)
                if upload is not None and hasattr(upload, "read"):
                    target_key = "audio" if key == "master" else key
                    staged = tmp_dir / f"form_{target_key}_{uuid.uuid4().hex}.upload"
                    _, mime = await _stream_upload_to_file_bounded(
                        upload, staged, settings.max_worker_artifact_bytes
                    )
                    uploaded_files[target_key] = staged
                    uploaded_mimes[target_key] = mime
        else:
            try:
                raw_json = await request.json()
                if isinstance(raw_json, dict) and not raw_json.get("worker_id"):
                    header_wid = (request.headers.get("x-worker-id") or "").strip()
                    if header_wid:
                        raw_json["worker_id"] = header_wid
                parsed_meta = WorkerCompleteJsonRequest.model_validate(raw_json)
            except (ValidationError, ValueError, json.JSONDecodeError) as exc:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=str(exc),
                ) from exc

            _assert_worker_id_matches_auth(request, parsed_meta.worker_id)
            job = await _verify_active_worker_lease(db, valid_job_id, parsed_meta.worker_id)
            tmp_dir = storage.resolve_safe(f"tmp/{job.id}")
            tmp_created = tmp_dir.exists()
            if tmp_dir.exists():
                for key in ("audio", "vocals", "drums", "bass", "other"):
                    staged = tmp_dir / f"{key}.upload"
                    if staged.exists():
                        uploaded_files[key] = staged

        promoted_rel_paths: list[str] = []
        result_track_id: str | None = None
        result_stems: list[str] = []

        try:
            if job.job_type == "stem_split":
                saved_stems = await _ingest_stems(
                    job=job,
                    stem_files=uploaded_files,
                    stem_mimes=uploaded_mimes,
                    db=db,
                    settings=settings,
                    storage=storage,
                    promoted_rel_paths=promoted_rel_paths,
                )
                result_stems = [s.stem_name for s in saved_stems]
                result_track_id = (job.payload_json or {}).get("parent_track_id")
            else:
                audio_file = uploaded_files.get("audio")
                if audio_file is None:
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                        detail="Audio artifact is required to complete this job",
                    )
                track = await _ingest_audio_bytes_to_track(
                    job=job,
                    raw_audio_path=audio_file,
                    source_mime=uploaded_mimes.get("audio"),
                    meta=parsed_meta,
                    db=db,
                    settings=settings,
                    storage=storage,
                    promoted_rel_paths=promoted_rel_paths,
                )
                result_track_id = track.id

            now = utcnow()
            hb = await db.get(WorkerHeartbeat, job.worker_id) if job.worker_id else None
            gpu_model = hb.gpu_model if hb else "L4"
            gpu_infer_ms = int(parsed_meta.gpu_infer_ms)
            upload_ms = int(parsed_meta.upload_ms)
            est_cu = (
                float(parsed_meta.estimated_cu)
                if parsed_meta.estimated_cu is not None
                else _estimate_cu_from_ms(gpu_infer_ms, gpu_model, settings)
            )
            total_ms = max(0, int((now - _as_utc(job.created_at)).total_seconds() * 1000))

            job.status = "completed"
            job.completed_at = now
            job.lease_expires_at = None
            job.gpu_infer_ms = gpu_infer_ms
            job.upload_ms = upload_ms
            job.total_ms = total_ms
            job.estimated_cu = est_cu

            if hb is not None and hb.active_job_id == job.id:
                hb.active_job_id = None
                if hb.shutdown_requested_at is None:
                    hb.status = "online"

            if job.batch_job_id:
                batch = await refresh_batch_status(db, job.batch_job_id)
                if (
                    batch is not None
                    and batch.auto_shutdown_gpu
                    and batch.status in {"completed", "partial_failed", "cancelled"}
                ):
                    remaining_queued = int(
                        (
                            await db.execute(select(func.count(Job.id)).where(Job.status == "queued"))
                        ).scalar_one()
                    )
                    if remaining_queued == 0 and hb is not None:
                        hb.shutdown_requested_at = now
                        hb.status = "draining"

            await db.commit()
        except Exception:
            await db.rollback()
            for rel in promoted_rel_paths:
                storage.delete_rel_path(rel)
            raise
    finally:
        if form is not None:
            await form.close()
        if tmp_created:
            storage.delete_rel_path(f"tmp/{valid_job_id}")

    sse_broker.publish(
        job.owner_user_id,
        "job_update",
        {
            "job_id": job.id,
            "status": "completed",
            "track_id": result_track_id,
            "stems": result_stems,
            "queue_wait_ms": job.queue_wait_ms,
            "gpu_infer_ms": job.gpu_infer_ms,
            "upload_ms": job.upload_ms,
            "total_ms": job.total_ms,
        },
    )
    return {
        "job_id": job.id,
        "status": "completed",
        "track_id": result_track_id,
        "stems": result_stems,
    }


@router.post("/jobs/{job_id}/fail")
async def worker_fail_job(
    job_id: str,
    body: WorkerFailRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    storage: StorageManager = Depends(get_storage),
    sse_broker: SSEBroker = Depends(get_sse_broker),
) -> dict[str, Any]:
    _assert_worker_id_matches_auth(request, body.worker_id)
    job = await _verify_active_worker_lease(db, job_id, body.worker_id)
    now = utcnow()
    job.attempt_count += 1
    job.error_code = body.error_code
    job.error_message = sanitize_untrusted_text(body.error_message, 2000)
    job.lease_expires_at = None

    hb = await db.get(WorkerHeartbeat, job.worker_id) if job.worker_id else None
    if hb is not None and hb.active_job_id == job.id:
        hb.active_job_id = None
        if hb.shutdown_requested_at is None:
            hb.status = "online"

    if body.retryable and job.attempt_count < job.max_attempts:
        job.status = "queued"
        job.worker_id = None
    else:
        job.status = "failed"
        job.completed_at = now
        if job.batch_job_id:
            await refresh_batch_status(db, job.batch_job_id)

    storage.delete_rel_path(f"tmp/{job.id}")
    await db.commit()

    sse_broker.publish(
        job.owner_user_id,
        "job_update",
        {
            "job_id": job.id,
            "status": job.status,
            "attempt_count": job.attempt_count,
            "error_code": job.error_code,
        },
    )
    return {
        "job_id": job.id,
        "status": job.status,
        "attempt_count": job.attempt_count,
    }
