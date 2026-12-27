"""Audio Seed upload, browser mic capture normalization, streaming, and management routes."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import threading
import time
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, Response, UploadFile, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oms.audio import (
    AUDIO_DSP_SEMAPHORE,
    AudioValidationError,
    build_range_audio_response,
    compute_waveform_peaks_sync,
    detect_audio_mime_from_magic,
    get_user_quota_lock,
    normalize_and_compute_peaks,
)
from oms.audit import append_audit_event
from oms.auth import (
    AuthContext,
    assert_owned,
    enforce_storage_quota,
    get_client_ip,
    get_correlation_id,
    get_db,
    get_settings,
    get_storage,
    require_user,
)
from oms.config import Settings
from oms.models import AudioSeed, Job, Workspace, new_uuid
from oms.schemas import AudioSeedOut, AudioSeedUpdate, VocalTuneSeedOut, VocalTuneSeedRequest
from oms.security import sanitize_untrusted_text
from oms.storage import StorageManager
from oms.vocal_tune import VocalTuneParams, VocalTuneResult, vocal_tune_wav_to_file

router = APIRouter(prefix="/api/seeds", tags=["seeds"])


@router.get("", response_model=list[AudioSeedOut])
async def list_seeds(
    workspace_id: str | None = None,
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
) -> list[AudioSeedOut]:
    stmt = select(AudioSeed).where(AudioSeed.owner_user_id == ctx.user.id)
    if workspace_id:
        stmt = stmt.where(AudioSeed.workspace_id == workspace_id)
    stmt = stmt.order_by(AudioSeed.created_at.desc())
    rows = (await db.execute(stmt)).scalars().all()
    return [AudioSeedOut.model_validate(r) for r in rows]


@router.post("", response_model=AudioSeedOut, status_code=status.HTTP_201_CREATED)
async def upload_seed(
    file: UploadFile = File(...),
    title: str | None = Form(default=None),
    workspace_id: str | None = Form(default=None),
    source_type: str = Form(default="upload"),
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
    storage: StorageManager = Depends(get_storage),
) -> AudioSeedOut:
    if not ctx.quota.can_use_covers:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "FEATURE_DISABLED", "message": "Covers / audio seeds feature is disabled"},
        )

    if source_type not in {"upload", "mic_recording"}:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="source_type must be 'upload' or 'mic_recording'",
        )

    if workspace_id:
        assert_owned(await db.get(Workspace, workspace_id), ctx.user, "Workspace")

    chunks: list[bytes] = []
    total_read = 0
    while True:
        chunk = await file.read(65536)
        if not chunk:
            break
        total_read += len(chunk)
        if total_read > settings.max_upload_bytes:
            raise HTTPException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                detail=f"File exceeds maximum allowed size of {settings.max_upload_bytes // (1024 * 1024)} MB",
            )
        chunks.append(chunk)

    raw_bytes = b"".join(chunks)
    try:
        detected_mime = detect_audio_mime_from_magic(raw_bytes[:4096])
    except AudioValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc

    await enforce_storage_quota(db, user=ctx.user, quota=ctx.quota, incoming_bytes=len(raw_bytes))

    seed_id = new_uuid()
    tmp_dir = storage.job_tmp_dir(seed_id)
    raw_tmp = tmp_dir / f"raw_{uuid.uuid4().hex}.upload"
    norm_tmp = tmp_dir / f"norm_{uuid.uuid4().hex}.wav"

    try:
        raw_tmp.write_bytes(raw_bytes)
        try:
            probe, peaks = await normalize_and_compute_peaks(
                raw_tmp,
                norm_tmp,
                max_duration_sec=settings.max_audio_duration_seconds,
                bins=256,
                source_mime=detected_mime,
                attach_ai_provenance=False,
            )
        except AudioValidationError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=str(exc),
            ) from exc

        # Enforce storage quota on the normalized WAV size BEFORE promoting to permanent storage (`D4-02`).
        await enforce_storage_quota(
            db, user=ctx.user, quota=ctx.quota, incoming_bytes=norm_tmp.stat().st_size
        )

        wav_rel = storage.seed_rel_path(ctx.user.id, seed_id)
        _, final_size, sha256_hex = storage.move_file_atomic(norm_tmp, wav_rel)

        peaks_rel = storage.peaks_rel_path(ctx.user.id, seed_id)
        peaks_bytes = json.dumps(peaks, separators=(",", ":")).encode("utf-8")
        storage.write_bytes_atomic(peaks_rel, peaks_bytes)
    finally:
        storage.delete_rel_path(f"tmp/{seed_id}")

    raw_title = title or Path(file.filename or "Audio Seed").stem or "Audio Seed"
    safe_title = sanitize_untrusted_text(raw_title, 160) or "Audio Seed"
    seed = AudioSeed(
        id=seed_id,
        owner_user_id=ctx.user.id,
        workspace_id=workspace_id,
        title=safe_title,
        source_type=source_type,
        original_mime=detected_mime,
        storage_rel_path=wav_rel,
        peaks_rel_path=peaks_rel,
        duration_sec=round(probe.duration_sec, 3),
        size_bytes=final_size,
        sha256=sha256_hex,
    )
    db.add(seed)
    await db.commit()
    await db.refresh(seed)
    return AudioSeedOut.model_validate(seed)


@router.get("/{seed_id}", response_model=AudioSeedOut)
async def get_seed(
    seed_id: str,
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
) -> AudioSeedOut:
    seed = assert_owned(await db.get(AudioSeed, seed_id), ctx.user, "Audio seed")
    return AudioSeedOut.model_validate(seed)


@router.patch("/{seed_id}", response_model=AudioSeedOut)
async def update_seed(
    seed_id: str,
    payload: AudioSeedUpdate,
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
) -> AudioSeedOut:
    seed = assert_owned(await db.get(AudioSeed, seed_id), ctx.user, "Audio seed")
    if payload.title is not None:
        seed.title = sanitize_untrusted_text(payload.title, 160) or seed.title
    if payload.workspace_id is not None:
        assert_owned(await db.get(Workspace, payload.workspace_id), ctx.user, "Workspace")
        seed.workspace_id = payload.workspace_id
    await db.commit()
    await db.refresh(seed)
    return AudioSeedOut.model_validate(seed)


@router.get("/{seed_id}/audio")
async def stream_seed_audio(
    seed_id: str,
    request: Request,
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
    storage: StorageManager = Depends(get_storage),
) -> Response:
    seed = assert_owned(await db.get(AudioSeed, seed_id), ctx.user, "Audio seed")
    path = storage.resolve_safe(seed.storage_rel_path)
    return build_range_audio_response(request, path, media_type="audio/wav", download_filename=f"{seed.title}.wav")


@router.get("/{seed_id}/peaks")
async def get_seed_peaks(
    seed_id: str,
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
    storage: StorageManager = Depends(get_storage),
) -> dict[str, object]:
    seed = assert_owned(await db.get(AudioSeed, seed_id), ctx.user, "Audio seed")
    path = storage.resolve_safe(seed.peaks_rel_path)
    if not path.exists():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Peaks not found")
    return json.loads(path.read_text(encoding="utf-8"))


@router.delete("/{seed_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_seed(
    seed_id: str,
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
    storage: StorageManager = Depends(get_storage),
) -> None:
    seed = assert_owned(await db.get(AudioSeed, seed_id), ctx.user, "Audio seed")

    active_jobs = (
        await db.execute(
            select(Job).where(
                Job.owner_user_id == ctx.user.id,
                Job.status.in_(["queued", "claimed", "running"]),
            )
        )
    ).scalars().all()
    for job in active_jobs:
        if (job.payload_json or {}).get("parent_seed_id") == seed.id:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "SEED_IN_USE",
                    "message": "Cannot delete audio seed while an active job references it",
                    "job_id": job.id,
                },
            )

    storage.delete_rel_path(seed.storage_rel_path)
    storage.delete_rel_path(seed.peaks_rel_path)
    await db.delete(seed)
    await db.commit()


def _sha256_file_sync(path: Path) -> str:
    hasher = hashlib.sha256()
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(path), flags)
    with os.fdopen(fd, "rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


@router.post("/{seed_id}/vocal-tune", response_model=VocalTuneSeedOut, status_code=status.HTTP_201_CREATED)
async def vocal_tune_seed(
    seed_id: str,
    request: Request,
    body: VocalTuneSeedRequest = VocalTuneSeedRequest(),
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
    storage: StorageManager = Depends(get_storage),
) -> VocalTuneSeedOut:
    """Non-destructively pitch-correct an owned audio seed locally ($0 GPU) into a new AudioSeed."""
    if not ctx.quota.can_use_covers:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "FEATURE_DISABLED", "message": "Covers / audio seeds feature is disabled"},
        )

    seed = assert_owned(await db.get(AudioSeed, seed_id), ctx.user, "Audio seed")
    src_path = storage.resolve_safe(seed.storage_rel_path)
    if not src_path.exists() or not src_path.is_file():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Audio seed file not found")

    dsp_params = VocalTuneParams(
        key=body.key,
        scale=body.scale,
        retune_speed=body.retune_speed,
        correction_strength=body.correction_strength,
        transpose_semitones=body.transpose_semitones,
        preserve_formants=body.preserve_formants,
    )

    new_seed_id = new_uuid()
    wav_rel = storage.seed_rel_path(ctx.user.id, new_seed_id)
    peaks_rel = storage.peaks_rel_path(ctx.user.id, new_seed_id)
    dest_wav = storage.resolve_safe(wav_rel)
    written_rels: list[str] = []
    cancel_event = threading.Event()
    user_lock = get_user_quota_lock(ctx.user.id)

    async with user_lock:
        async with AUDIO_DSP_SEMAPHORE:
            await enforce_storage_quota(
                db, user=ctx.user, quota=ctx.quota, incoming_bytes=int(seed.size_bytes or 0) + 16384
            )
            deadline = time.monotonic() + 25.0
            aborted = False

            def _cleanup_late_output(task: asyncio.Task[VocalTuneResult]) -> None:
                try:
                    task.exception()
                except BaseException:
                    pass
                if aborted:
                    storage.delete_rel_path(wav_rel)

            try:
                worker_task = asyncio.create_task(
                    asyncio.to_thread(
                        vocal_tune_wav_to_file,
                        src_path,
                        dest_wav,
                        dsp_params,
                        cancel_event=cancel_event,
                        deadline_monotonic=deadline,
                    )
                )
                worker_task.add_done_callback(_cleanup_late_output)
                result = await asyncio.wait_for(asyncio.shield(worker_task), timeout=25.0)
                written_rels.append(wav_rel)
            except AudioValidationError as exc:
                aborted = True
                storage.delete_rel_path(wav_rel)
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=str(exc),
                ) from exc
            except (asyncio.TimeoutError, TimeoutError) as exc:
                aborted = True
                cancel_event.set()
                storage.delete_rel_path(wav_rel)
                raise HTTPException(
                    status_code=status.HTTP_504_GATEWAY_TIMEOUT,
                    detail="Vocal tuning timed out",
                ) from exc
            except asyncio.CancelledError:
                aborted = True
                cancel_event.set()
                storage.delete_rel_path(wav_rel)
                raise
            finally:
                cancel_event.set()

            try:
                peaks_payload = await asyncio.to_thread(compute_waveform_peaks_sync, dest_wav, 256)
                peaks_bytes = json.dumps(peaks_payload, separators=(",", ":")).encode("utf-8")
                sha256_hex = await asyncio.to_thread(_sha256_file_sync, dest_wav)
                await enforce_storage_quota(
                    db,
                    user=ctx.user,
                    quota=ctx.quota,
                    incoming_bytes=result.size_bytes + len(peaks_bytes),
                )
                await asyncio.to_thread(storage.write_bytes_atomic, peaks_rel, peaks_bytes)
                written_rels.append(peaks_rel)

                fallback_title = f"{sanitize_untrusted_text(seed.title, 146) or 'Audio Seed'} (Tuned)"
                safe_title = (sanitize_untrusted_text(body.title, 160) if body.title else "") or fallback_title

                new_seed = AudioSeed(
                    id=new_seed_id,
                    owner_user_id=ctx.user.id,
                    workspace_id=seed.workspace_id,
                    title=safe_title,
                    source_type="vocal_tune",
                    original_mime="audio/wav",
                    storage_rel_path=wav_rel,
                    peaks_rel_path=peaks_rel,
                    duration_sec=result.duration_sec,
                    size_bytes=result.size_bytes,
                    sha256=sha256_hex,
                    persona_metadata_json={
                        "parent_seed_id": seed.id,
                        "vocal_tune": {
                            "applied_key": result.applied_key,
                            "detected_key": result.detected_key,
                            "scale": body.scale,
                            "retune_speed": body.retune_speed,
                            "correction_strength": body.correction_strength,
                            "transpose_semitones": body.transpose_semitones,
                            "preserve_formants": body.preserve_formants,
                            "voiced_ratio": result.voiced_ratio,
                            "processing_ms": result.processing_ms,
                        },
                    },
                )
                db.add(new_seed)
                await db.commit()
            except BaseException:
                await db.rollback()
                for rel in written_rels:
                    storage.delete_rel_path(rel)
                raise

    await append_audit_event(
        db,
        actor_user_id=ctx.user.id,
        action="seed.vocal_tuned",
        target_type="audio_seed",
        target_id=new_seed.id,
        ip_address=get_client_ip(request),
        correlation_id=get_correlation_id(request),
        metadata={
            "parent_seed_id": seed.id,
            "size_bytes": result.size_bytes,
            "detected_key": result.detected_key,
            "applied_key": result.applied_key,
            "scale": body.scale,
        },
    )
    await db.refresh(new_seed)

    base = AudioSeedOut.model_validate(new_seed).model_dump()
    return VocalTuneSeedOut(
        **base,
        parent_seed_id=seed.id,
        detected_key=result.detected_key,
        applied_key=result.applied_key,
        scale=result.scale,
        processing_ms=result.processing_ms,
    )
