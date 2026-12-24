"""Audio Seed upload, browser mic capture normalization, streaming, and management routes."""

from __future__ import annotations

import json
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, Response, UploadFile, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oms.audio import (
    AudioValidationError,
    build_range_audio_response,
    detect_audio_mime_from_magic,
    normalize_and_compute_peaks,
)
from oms.auth import (
    AuthContext,
    assert_owned,
    enforce_storage_quota,
    get_db,
    get_settings,
    get_storage,
    require_user,
)
from oms.config import Settings
from oms.models import AudioSeed, Job, Workspace, new_uuid
from oms.schemas import AudioSeedOut, AudioSeedUpdate
from oms.security import sanitize_untrusted_text
from oms.storage import StorageManager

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
