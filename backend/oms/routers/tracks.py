"""Track library search, detail + lineage, 206 Range audio streaming, spooled stem ZIPs, mix-state, repaint/extend/split."""

from __future__ import annotations

import asyncio
import json
import tempfile
import threading
import time
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Iterator, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import StreamingResponse
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from oms.audio import (
    AUDIO_DSP_SEMAPHORE,
    AudioValidationError,
    build_range_audio_response,
    compute_waveform_peaks_sync,
    get_user_quota_lock,
    reverse_wav_to_file,
)
from oms.audit import append_audit_event
from oms.auth import (
    AuthContext,
    assert_owned,
    enforce_job_quotas,
    enforce_storage_quota,
    get_client_ip,
    get_correlation_id,
    get_db,
    get_sse_broker,
    get_storage,
    require_user,
)
from oms.midi import transcribe_wav_to_midi
from oms.models import Job, Track, TrackStem, Workspace, new_uuid, utcnow
from oms.schemas import (
    ExtendRequest,
    JobOut,
    RepaintRequest,
    StemMixStatePut,
    StemSplitRequest,
    TrackDetailOut,
    TrackLineageNode,
    TrackOut,
    TrackStemOut,
    TrackUpdate,
    VocalTuneRequest,
    VocalTuneTrackOut,
)
from oms.security import build_struq_envelope, sanitize_untrusted_text
from oms.sse import SSEBroker
from oms.storage import StorageManager
from oms.vocal_tune import (
    VocalTuneParams,
    VocalTuneResult,
    vocal_tune_stems_remix_to_file,
    vocal_tune_wav_to_file,
)

router = APIRouter(prefix="/api/tracks", tags=["tracks"])

_VALID_STEMS = frozenset({"vocals", "drums", "bass", "other"})
_AUDIO_DSP_SEMAPHORE = AUDIO_DSP_SEMAPHORE
_get_user_quota_lock = get_user_quota_lock


def _escape_like_pattern(raw: str) -> str:
    return raw.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def _build_lineage(db: AsyncSession, track: Track) -> list[TrackLineageNode]:
    """Collect root-to-descendant lineage graph scoped strictly to `track.owner_user_id`."""
    root = track
    visited: set[str] = {track.id}
    for _ in range(32):
        if not root.parent_track_id or root.parent_track_id in visited:
            break
        parent = await db.get(Track, root.parent_track_id)
        if parent is None or parent.owner_user_id != track.owner_user_id:
            break
        visited.add(parent.id)
        root = parent

    nodes: list[Track] = [root]
    seen: set[str] = {root.id}
    frontier = [root.id]
    while frontier and len(nodes) < 128:
        children = (
            await db.execute(
                select(Track)
                .where(
                    Track.owner_user_id == track.owner_user_id,
                    Track.parent_track_id.in_(frontier),
                    Track.status != "deleted",
                )
                .order_by(Track.created_at.asc())
            )
        ).scalars().all()
        next_frontier: list[str] = []
        for child in children:
            if child.id not in seen:
                seen.add(child.id)
                nodes.append(child)
                next_frontier.append(child.id)
        frontier = next_frontier

    return [
        TrackLineageNode(
            id=n.id,
            title=n.title,
            operation=n.operation,
            status=n.status,
            parent_track_id=n.parent_track_id,
            parent_seed_id=n.parent_seed_id,
            created_at=n.created_at,
        )
        for n in nodes
    ]


@router.get("", response_model=list[TrackOut])
async def list_tracks(
    workspace_id: str | None = None,
    q: str | None = Query(default=None, max_length=200),
    starred: bool | None = None,
    operation: str | None = None,
    has_stems: bool | None = None,
    include_candidates: bool = False,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    sort: str = Query(default="created_desc"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
) -> list[TrackOut]:
    stmt = select(Track).where(
        Track.owner_user_id == ctx.user.id,
        Track.status != "deleted",
    )
    if not include_candidates:
        stmt = stmt.where(Track.status == "ready")
    if workspace_id:
        stmt = stmt.where(Track.workspace_id == workspace_id)
    if starred is not None:
        stmt = stmt.where(Track.is_starred.is_(starred))
    if operation:
        stmt = stmt.where(Track.operation == operation)
    if date_from:
        stmt = stmt.where(Track.created_at >= date_from)
    if date_to:
        stmt = stmt.where(Track.created_at <= date_to)
    if q and q.strip():
        escaped = _escape_like_pattern(q.strip())
        pattern = f"%{escaped}%"
        stmt = stmt.where(
            or_(
                Track.title.ilike(pattern, escape="\\"),
                Track.lyrics.ilike(pattern, escape="\\"),
                Track.style_prompt.ilike(pattern, escape="\\"),
            )
        )
    if has_stems is not None:
        stem_track_ids = select(TrackStem.track_id).where(TrackStem.owner_user_id == ctx.user.id)
        if has_stems:
            stmt = stmt.where(Track.id.in_(stem_track_ids))
        else:
            stmt = stmt.where(Track.id.not_in(stem_track_ids))

    if sort == "created_asc":
        stmt = stmt.order_by(Track.created_at.asc())
    elif sort == "title_asc":
        stmt = stmt.order_by(Track.title.asc())
    else:
        stmt = stmt.order_by(Track.created_at.desc())

    stmt = stmt.offset(offset).limit(limit)
    rows = (await db.execute(stmt)).scalars().all()
    return [TrackOut.model_validate(r) for r in rows]


@router.get("/{track_id}", response_model=TrackDetailOut)
async def get_track_detail(
    track_id: str,
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
) -> TrackDetailOut:
    track = assert_owned(await db.get(Track, track_id), ctx.user, "Track")
    if track.status == "deleted":
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Track not found")
    stems = (
        await db.execute(
            select(TrackStem)
            .where(TrackStem.track_id == track.id, TrackStem.owner_user_id == ctx.user.id)
            .order_by(TrackStem.stem_name.asc())
        )
    ).scalars().all()
    lineage = await _build_lineage(db, track)
    base = TrackOut.model_validate(track).model_dump()
    return TrackDetailOut(
        **base,
        stems=[TrackStemOut.model_validate(s) for s in stems],
        lineage=lineage,
    )


@router.patch("/{track_id}", response_model=TrackOut)
async def update_track(
    track_id: str,
    payload: TrackUpdate,
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
) -> TrackOut:
    track = assert_owned(await db.get(Track, track_id), ctx.user, "Track")
    if track.status == "deleted":
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Track not found")

    if payload.title is not None:
        track.title = sanitize_untrusted_text(payload.title, 160) or track.title
    if payload.is_starred is not None:
        track.is_starred = payload.is_starred
    if payload.workspace_id is not None:
        assert_owned(await db.get(Workspace, payload.workspace_id), ctx.user, "Workspace")
        track.workspace_id = payload.workspace_id
    if payload.notes is not None:
        track.notes = sanitize_untrusted_text(payload.notes, 4000)
    if payload.stem_mix_state is not None:
        track.stem_mix_state_json = payload.stem_mix_state.model_dump()

    track.updated_at = utcnow()
    await db.commit()
    await db.refresh(track)
    return TrackOut.model_validate(track)


@router.put("/{track_id}/mix-state", response_model=TrackOut)
async def put_mix_state(
    track_id: str,
    payload: StemMixStatePut,
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
) -> TrackOut:
    track = assert_owned(await db.get(Track, track_id), ctx.user, "Track")
    if track.status == "deleted":
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Track not found")
    track.stem_mix_state_json = payload.model_dump()
    track.updated_at = utcnow()
    await db.commit()
    await db.refresh(track)
    return TrackOut.model_validate(track)


@router.delete("/{track_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_track(
    track_id: str,
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
    storage: StorageManager = Depends(get_storage),
) -> None:
    track = assert_owned(await db.get(Track, track_id), ctx.user, "Track")
    stems = (
        await db.execute(select(TrackStem).where(TrackStem.track_id == track.id))
    ).scalars().all()
    for stem in stems:
        storage.delete_rel_path(stem.storage_rel_path)
        storage.delete_rel_path(stem.peaks_rel_path)
        await db.delete(stem)
    storage.delete_rel_path(track.audio_wav_path)
    if track.audio_mp3_path:
        storage.delete_rel_path(track.audio_mp3_path)
    storage.delete_rel_path(track.peaks_rel_path)
    track.status = "deleted"
    track.size_bytes = 0
    await db.commit()


@router.get("/{track_id}/audio")
async def stream_track_audio(
    track_id: str,
    request: Request,
    format: str = Query(default="wav", pattern="^(wav|mp3)$"),
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
    storage: StorageManager = Depends(get_storage),
) -> Response:
    track = assert_owned(await db.get(Track, track_id), ctx.user, "Track")
    if track.status == "deleted":
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Track not found")
    if format == "mp3" and track.audio_mp3_path:
        path = storage.resolve_safe(track.audio_mp3_path)
        return build_range_audio_response(
            request, path, media_type="audio/mpeg", download_filename=f"{track.title}.mp3"
        )
    path = storage.resolve_safe(track.audio_wav_path)
    return build_range_audio_response(
        request, path, media_type="audio/wav", download_filename=f"{track.title}.wav"
    )


@router.get("/{track_id}/peaks")
async def get_track_peaks(
    track_id: str,
    response: Response,
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
    storage: StorageManager = Depends(get_storage),
) -> dict[str, object]:
    track = assert_owned(await db.get(Track, track_id), ctx.user, "Track")
    if track.status == "deleted":
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Track not found")
    path = storage.resolve_safe(track.peaks_rel_path)
    if not path.exists():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Waveform peaks not found")
    response.headers["Cache-Control"] = "private, max-age=86400"
    return json.loads(path.read_text(encoding="utf-8"))


async def _stream_stem(
    track_id: str,
    stem_name: str,
    request: Request,
    ctx: AuthContext,
    db: AsyncSession,
    storage: StorageManager,
) -> Response:
    if stem_name not in _VALID_STEMS:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invalid stem name")
    track = assert_owned(await db.get(Track, track_id), ctx.user, "Track")
    stem = (
        await db.execute(
            select(TrackStem).where(
                TrackStem.track_id == track.id,
                TrackStem.owner_user_id == ctx.user.id,
                TrackStem.stem_name == stem_name,
            )
        )
    ).scalar_one_or_none()
    if stem is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Stem not found")
    stem.last_accessed_at = utcnow()
    await db.commit()
    path = storage.resolve_safe(stem.storage_rel_path)
    return build_range_audio_response(
        request, path, media_type="audio/wav", download_filename=f"{track.title}-{stem_name}.wav"
    )


@router.get("/{track_id}/stems/{stem}/audio")
async def stream_stem_audio(
    track_id: str,
    stem: str,
    request: Request,
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
    storage: StorageManager = Depends(get_storage),
) -> Response:
    return await _stream_stem(track_id, stem, request, ctx, db, storage)


def _build_spooled_stem_zip(entries: list[tuple[str, Path]]) -> tempfile.SpooledTemporaryFile[bytes]:
    spool: tempfile.SpooledTemporaryFile[bytes] = tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024)
    try:
        with zipfile.ZipFile(spool, mode="w", compression=zipfile.ZIP_STORED) as zf:
            for arcname, path in entries:
                zf.write(path, arcname=arcname)
        spool.seek(0)
        return spool
    except Exception:
        spool.close()
        raise


def _iter_spooled_file(spool: tempfile.SpooledTemporaryFile[bytes], chunk_size: int = 65536) -> Iterator[bytes]:
    try:
        while True:
            chunk = spool.read(chunk_size)
            if not chunk:
                break
            yield chunk
    finally:
        spool.close()


async def _export_stems_zip(
    track_id: str,
    ctx: AuthContext,
    db: AsyncSession,
    storage: StorageManager,
) -> StreamingResponse:
    track = assert_owned(await db.get(Track, track_id), ctx.user, "Track")
    stems = (
        await db.execute(
            select(TrackStem)
            .where(TrackStem.track_id == track.id, TrackStem.owner_user_id == ctx.user.id)
            .order_by(TrackStem.stem_name.asc())
        )
    ).scalars().all()
    if not stems:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No stems exist for this track")

    entries: list[tuple[str, Path]] = []
    now = utcnow()
    for stem in stems:
        stem.last_accessed_at = now
        stem_path = storage.resolve_safe(stem.storage_rel_path)
        if not stem_path.exists():
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Stem file missing for {stem.stem_name}",
            )
        entries.append((f"{stem.stem_name}.wav", stem_path))

    await db.commit()
    spool = await asyncio.to_thread(_build_spooled_stem_zip, entries)
    safe_name = "".join(
        c if (c.isascii() and (c.isalnum() or c in "._-")) else "_"
        for c in track.title
    ).strip(" ._") or "track"
    return StreamingResponse(
        _iter_spooled_file(spool),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{safe_name}-stems.zip"'},
    )


@router.get("/{track_id}/stems.zip")
async def download_stems_zip(
    track_id: str,
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
    storage: StorageManager = Depends(get_storage),
) -> StreamingResponse:
    return await _export_stems_zip(track_id, ctx, db, storage)


@router.get("/{track_id}/stems/export.zip")
async def download_stems_zip_alias(
    track_id: str,
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
    storage: StorageManager = Depends(get_storage),
) -> StreamingResponse:
    return await _export_stems_zip(track_id, ctx, db, storage)


@router.get("/{track_id}/stems/{stem}")
async def stream_stem_audio_alias(
    track_id: str,
    stem: str,
    request: Request,
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
    storage: StorageManager = Depends(get_storage),
) -> Response:
    return await _stream_stem(track_id, stem, request, ctx, db, storage)


# ---------------------------------------------------------------------------
# Studio Actions: Repaint, A/B Commit/Discard, Extend, Stem Split
# ---------------------------------------------------------------------------


@router.post("/{track_id}/repaint", response_model=JobOut, status_code=status.HTTP_202_ACCEPTED)
async def submit_repaint(
    track_id: str,
    body: RepaintRequest,
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
    sse_broker: SSEBroker = Depends(get_sse_broker),
) -> JobOut:
    track = assert_owned(await db.get(Track, track_id), ctx.user, "Track")
    if track.status == "deleted":
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Track not found")
    if track.duration_sec > 0 and body.end_sec > track.duration_sec + 0.25:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="end_sec exceeds track duration",
        )

    await enforce_job_quotas(db, user=ctx.user, quota=ctx.quota, job_types=["repaint"], requested_count=1)

    struq = build_struq_envelope(
        task="repaint",
        lyrics=body.lyrics,
        style_prompt=body.style_prompt,
        exclude_styles=body.exclude_styles,
    )
    # Prompt text is dispatched STRICTLY inside versioned `struq` envelope (`D1-PI-01`).
    job = Job(
        owner_user_id=ctx.user.id,
        workspace_id=track.workspace_id,
        job_type="repaint",
        engine_id="ace-step-1.5",
        status="queued",
        payload_json={
            "parent_track_id": track.id,
            "repainting_start": body.start_sec,
            "repainting_end": body.end_sec,
            "seed": body.seed,
            "title": sanitize_untrusted_text(f"{track.title} (Repaint)", 160),
            "struq": struq,
        },
    )
    db.add(job)
    await db.commit()
    await db.refresh(job)
    sse_broker.publish(ctx.user.id, "job_update", {"job_id": job.id, "status": job.status})
    return JobOut.model_validate(job)


async def _commit_candidate(track_id: str, ctx: AuthContext, db: AsyncSession) -> TrackOut:
    candidate = assert_owned(await db.get(Track, track_id), ctx.user, "Track")
    if candidate.status != "candidate":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Only tracks in 'candidate' status can be committed",
        )
    candidate.status = "ready"
    candidate.updated_at = utcnow()
    await db.commit()
    await db.refresh(candidate)
    return TrackOut.model_validate(candidate)


@router.post("/{track_id}/commit-repaint", response_model=TrackOut)
async def commit_repaint(
    track_id: str,
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
) -> TrackOut:
    return await _commit_candidate(track_id, ctx, db)


@router.post("/{track_id}/commit-candidate", response_model=TrackOut)
async def commit_candidate_alias(
    track_id: str,
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
) -> TrackOut:
    return await _commit_candidate(track_id, ctx, db)


@router.post("/{track_id}/discard-candidate", response_model=TrackOut)
async def discard_candidate(
    track_id: str,
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
) -> TrackOut:
    candidate = assert_owned(await db.get(Track, track_id), ctx.user, "Track")
    if candidate.status != "candidate":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Only tracks in 'candidate' status can be discarded",
        )
    candidate.status = "discarded"
    candidate.updated_at = utcnow()
    await db.commit()
    await db.refresh(candidate)
    return TrackOut.model_validate(candidate)


@router.post("/{track_id}/extend", response_model=JobOut, status_code=status.HTTP_202_ACCEPTED)
async def submit_extend(
    track_id: str,
    body: ExtendRequest,
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
    sse_broker: SSEBroker = Depends(get_sse_broker),
) -> JobOut:
    track = assert_owned(await db.get(Track, track_id), ctx.user, "Track")
    if track.status == "deleted":
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Track not found")
    extend_from = body.extend_from_sec if body.extend_from_sec is not None else track.duration_sec
    if track.duration_sec > 0 and extend_from > track.duration_sec + 0.25:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="extend_from_sec exceeds track duration",
        )

    await enforce_job_quotas(db, user=ctx.user, quota=ctx.quota, job_types=["extend"], requested_count=1)
    struq = build_struq_envelope(
        task="extend",
        lyrics=body.lyrics,
        style_prompt=body.style_prompt,
        exclude_styles=body.exclude_styles,
    )
    # Prompt text is dispatched STRICTLY inside versioned `struq` envelope (`D1-PI-01`).
    job = Job(
        owner_user_id=ctx.user.id,
        workspace_id=track.workspace_id,
        job_type="extend",
        engine_id="ace-step-1.5",
        status="queued",
        payload_json={
            "parent_track_id": track.id,
            "extend_from_sec": extend_from,
            "add_duration_sec": body.duration,
            "duration": track.duration_sec,
            "seed": body.seed,
            "title": sanitize_untrusted_text(f"{track.title} (Extended)", 160),
            "struq": struq,
        },
    )
    db.add(job)
    await db.commit()
    await db.refresh(job)
    sse_broker.publish(ctx.user.id, "job_update", {"job_id": job.id, "status": job.status})
    return JobOut.model_validate(job)


@router.post("/{track_id}/stems", response_model=JobOut, status_code=status.HTTP_202_ACCEPTED)
async def submit_stem_split(
    track_id: str,
    body: StemSplitRequest = StemSplitRequest(),
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
    sse_broker: SSEBroker = Depends(get_sse_broker),
) -> JobOut:
    track = assert_owned(await db.get(Track, track_id), ctx.user, "Track")
    if track.status == "deleted":
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Track not found")

    await enforce_job_quotas(db, user=ctx.user, quota=ctx.quota, job_types=["stem_split"], requested_count=1)

    if not body.force:
        existing_stems = (
            await db.execute(select(TrackStem.id).where(TrackStem.track_id == track.id).limit(1))
        ).scalar_one_or_none()
        if existing_stems is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Track already has stems; pass force=true to re-split",
            )
        active_split = (
            await db.execute(
                select(Job)
                .where(
                    Job.owner_user_id == ctx.user.id,
                    Job.job_type == "stem_split",
                    Job.status.in_(["queued", "claimed", "running"]),
                )
            )
        ).scalars().all()
        if any((j.payload_json or {}).get("parent_track_id") == track.id for j in active_split):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="A stem split job is already active for this track",
            )

    job = Job(
        owner_user_id=ctx.user.id,
        workspace_id=track.workspace_id,
        job_type="stem_split",
        engine_id="demucs-htdemucs",
        status="queued",
        payload_json={
            "parent_track_id": track.id,
            "force": body.force,
        },
    )
    db.add(job)
    await db.commit()
    await db.refresh(job)
    sse_broker.publish(ctx.user.id, "job_update", {"job_id": job.id, "status": job.status})
    return JobOut.model_validate(job)


@router.post("/{track_id}/reverse", response_model=TrackOut, status_code=status.HTTP_201_CREATED)
async def reverse_track(
    track_id: str,
    request: Request,
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
    storage: StorageManager = Depends(get_storage),
    sse_broker: SSEBroker = Depends(get_sse_broker),
) -> TrackOut:
    """Reverse an owned ready track's PCM WAV audio locally ($0 GPU) and save as a linked Track."""
    track = assert_owned(await db.get(Track, track_id), ctx.user, "Track")
    if track.status == "deleted":
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Track not found")
    if track.status != "ready":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Only ready tracks can be reversed")

    src_path = storage.resolve_safe(track.audio_wav_path)
    if not src_path.exists() or not src_path.is_file():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Track audio file not found")

    new_track_id = new_uuid()
    wav_rel = storage.track_rel_path(ctx.user.id, new_track_id, ext=".wav")
    peaks_rel = storage.peaks_rel_path(ctx.user.id, new_track_id)
    dest_wav = storage.resolve_safe(wav_rel)
    written_rels: list[str] = []
    cancel_event = threading.Event()
    user_lock = _get_user_quota_lock(ctx.user.id)

    async with user_lock:
        async with _AUDIO_DSP_SEMAPHORE:
            await enforce_storage_quota(
                db, user=ctx.user, quota=ctx.quota, incoming_bytes=int(track.size_bytes or 0) + 16384
            )
            try:
                wav_size, duration_sec = await asyncio.wait_for(
                    asyncio.to_thread(reverse_wav_to_file, src_path, dest_wav, cancel_event=cancel_event),
                    timeout=25.0,
                )
                written_rels.append(wav_rel)
            except AudioValidationError as exc:
                storage.delete_rel_path(wav_rel)
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=str(exc),
                ) from exc
            except asyncio.TimeoutError as exc:
                cancel_event.set()
                storage.delete_rel_path(wav_rel)
                raise HTTPException(
                    status_code=status.HTTP_504_GATEWAY_TIMEOUT,
                    detail="Audio reversal timed out",
                ) from exc

            try:
                peaks_payload = await asyncio.to_thread(compute_waveform_peaks_sync, dest_wav, 256)
                peaks_bytes = json.dumps(peaks_payload, separators=(",", ":")).encode("utf-8")
                await enforce_storage_quota(
                    db, user=ctx.user, quota=ctx.quota, incoming_bytes=wav_size + len(peaks_bytes)
                )
                await asyncio.to_thread(storage.write_bytes_atomic, peaks_rel, peaks_bytes)
                written_rels.append(peaks_rel)

                now = utcnow()
                job = Job(
                    owner_user_id=ctx.user.id,
                    workspace_id=track.workspace_id,
                    job_type="reverse",
                    engine_id="oms-dsp-reverse",
                    status="completed",
                    payload_json={"parent_track_id": track.id},
                    estimated_cu=0.0,
                    created_at=now,
                    claimed_at=now,
                    completed_at=now,
                )
                db.add(job)
                await db.flush()

                base_title = sanitize_untrusted_text(track.title, 149) or "Track"
                new_track = Track(
                    id=new_track_id,
                    owner_user_id=ctx.user.id,
                    workspace_id=track.workspace_id,
                    job_id=job.id,
                    parent_track_id=track.id,
                    parent_seed_id=track.parent_seed_id,
                    operation="reverse",
                    status="ready",
                    title=f"{base_title} (Reversed)",
                    lyrics=sanitize_untrusted_text(track.lyrics, 8000) if track.lyrics else None,
                    style_prompt=sanitize_untrusted_text(track.style_prompt, 2000) if track.style_prompt else None,
                    exclude_style=sanitize_untrusted_text(track.exclude_style, 500) if track.exclude_style else None,
                    bpm=track.bpm,
                    duration_sec=duration_sec,
                    seed_value=track.seed_value,
                    engine_id="oms-dsp-reverse",
                    audio_wav_path=wav_rel,
                    peaks_rel_path=peaks_rel,
                    size_bytes=wav_size,
                )
                db.add(new_track)
                await db.commit()
            except Exception:
                await db.rollback()
                for rel in written_rels:
                    storage.delete_rel_path(rel)
                raise

    await append_audit_event(
        db,
        actor_user_id=ctx.user.id,
        action="track.reversed",
        target_type="track",
        target_id=new_track.id,
        ip_address=get_client_ip(request),
        correlation_id=get_correlation_id(request),
        metadata={"parent_track_id": track.id, "size_bytes": wav_size},
    )
    await db.refresh(new_track)
    sse_broker.publish(
        ctx.user.id,
        "track_ready",
        {"track_id": new_track.id, "operation": "reverse", "title": new_track.title},
    )
    return TrackOut.model_validate(new_track)


@router.post("/{track_id}/midi")
async def export_track_midi(
    track_id: str,
    request: Request,
    stem: str | None = Query(default=None),
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
    storage: StorageManager = Depends(get_storage),
) -> Response:
    """Transcribe an owned ready track (or stem) into a Standard MIDI File (.mid) download."""
    track = assert_owned(await db.get(Track, track_id), ctx.user, "Track")
    if track.status == "deleted":
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Track not found")
    if track.status != "ready":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Only ready tracks can be exported to MIDI")

    stem_row: TrackStem | None = None
    if stem is not None:
        stem_clean = stem.strip().lower()
        if stem_clean not in _VALID_STEMS:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid stem name")
        stem_row = (
            await db.execute(
                select(TrackStem).where(
                    TrackStem.track_id == track.id,
                    TrackStem.owner_user_id == ctx.user.id,
                    TrackStem.stem_name == stem_clean,
                )
            )
        ).scalar_one_or_none()
        if stem_row is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Stem not found")
        src_path = storage.resolve_safe(stem_row.storage_rel_path)
        safe_filename = f"track-{track.id}-{stem_clean}.mid"
    else:
        stem_clean = None
        src_path = storage.resolve_safe(track.audio_wav_path)
        safe_filename = f"track-{track.id}.mid"

    if not src_path.exists() or not src_path.is_file():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Source audio file not found")

    cancel_event = threading.Event()
    user_lock = _get_user_quota_lock(ctx.user.id)
    async with user_lock:
        async with _AUDIO_DSP_SEMAPHORE:
            deadline = time.monotonic() + 25.0
            try:
                midi_bytes, engine, note_count = await asyncio.wait_for(
                    asyncio.to_thread(
                        transcribe_wav_to_midi,
                        src_path,
                        bpm=track.bpm or 120,
                        track_name=sanitize_untrusted_text(track.title, 64) or "Open Music Studio",
                        cancel_event=cancel_event,
                        deadline_monotonic=deadline,
                    ),
                    timeout=25.0,
                )
            except AudioValidationError as exc:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=str(exc),
                ) from exc
            except (asyncio.TimeoutError, TimeoutError) as exc:
                cancel_event.set()
                raise HTTPException(
                    status_code=status.HTTP_504_GATEWAY_TIMEOUT,
                    detail="MIDI transcription timed out",
                ) from exc
            finally:
                cancel_event.set()

    if stem_row is not None:
        stem_row.last_accessed_at = utcnow()
        await db.commit()

    await append_audit_event(
        db,
        actor_user_id=ctx.user.id,
        action="track.midi_exported",
        target_type="track",
        target_id=track.id,
        ip_address=get_client_ip(request),
        correlation_id=get_correlation_id(request),
        metadata={"stem": stem_clean, "engine": engine, "notes": note_count},
    )
    return Response(
        content=midi_bytes,
        media_type="audio/midi",
        headers={
            "Content-Disposition": f'attachment; filename="{safe_filename}"',
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
            "X-OMS-MIDI-Engine": engine,
            "X-OMS-MIDI-Notes": str(note_count),
        },
    )


@router.post("/{track_id}/vocal-tune", response_model=VocalTuneTrackOut, status_code=status.HTTP_201_CREATED)
async def vocal_tune_track(
    track_id: str,
    request: Request,
    body: VocalTuneRequest = VocalTuneRequest(),
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
    storage: StorageManager = Depends(get_storage),
    sse_broker: SSEBroker = Depends(get_sse_broker),
) -> VocalTuneTrackOut:
    """Pitch-correct an owned ready track locally ($0 GPU), preferring its vocals stem + 4-stem remix."""
    track = assert_owned(await db.get(Track, track_id), ctx.user, "Track")
    if track.status == "deleted":
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Track not found")
    if track.status != "ready":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Only ready tracks can be vocal-tuned",
        )

    stem_rows = (
        await db.execute(
            select(TrackStem).where(
                TrackStem.track_id == track.id,
                TrackStem.owner_user_id == ctx.user.id,
            )
        )
    ).scalars().all()
    stem_map: dict[str, TrackStem] = {
        s.stem_name: s for s in stem_rows if s.stem_name in _VALID_STEMS
    }
    stem_paths: dict[str, Path] = {}
    for stem_name in _VALID_STEMS:
        stem_row = stem_map.get(stem_name)
        if stem_row is not None:
            candidate_path = storage.resolve_safe(stem_row.storage_rel_path)
            if candidate_path.exists() and candidate_path.is_file():
                stem_paths[stem_name] = candidate_path

    has_all_four_stems = len(stem_paths) == 4
    src_path: Path | None = None
    if has_all_four_stems:
        source_mode: Literal["stems_remix", "full_track"] = "stems_remix"
    else:
        if not body.allow_full_track:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "STEMS_REQUIRED",
                    "message": (
                        "4-stem separation is required before vocal tuning a full mix, "
                        "or enable direct full-track tuning for solo vocals/acapella."
                    ),
                },
            )
        source_mode = "full_track"
        src_path = storage.resolve_safe(track.audio_wav_path)
        if not src_path.exists() or not src_path.is_file():
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Track audio file not found")

    dsp_params = VocalTuneParams(
        key=body.key,
        scale=body.scale,
        retune_speed=body.retune_speed,
        correction_strength=body.correction_strength,
        transpose_semitones=body.transpose_semitones,
        preserve_formants=body.preserve_formants,
    )

    new_track_id = new_uuid()
    wav_rel = storage.track_rel_path(ctx.user.id, new_track_id, ext=".wav")
    peaks_rel = storage.peaks_rel_path(ctx.user.id, new_track_id)
    dest_wav = storage.resolve_safe(wav_rel)
    written_rels: list[str] = []
    cancel_event = threading.Event()
    user_lock = get_user_quota_lock(ctx.user.id)

    async with user_lock:
        async with AUDIO_DSP_SEMAPHORE:
            await enforce_storage_quota(
                db, user=ctx.user, quota=ctx.quota, incoming_bytes=int(track.size_bytes or 0) + 16384
            )
            deadline = time.monotonic() + 25.0
            worker_task: asyncio.Task[VocalTuneResult] | None = None
            aborted = False

            def _cleanup_late_output(task: asyncio.Task[VocalTuneResult]) -> None:
                try:
                    task.exception()
                except BaseException:
                    pass
                if aborted:
                    storage.delete_rel_path(wav_rel)

            try:
                if source_mode == "stems_remix":
                    worker_task = asyncio.create_task(
                        asyncio.to_thread(
                            vocal_tune_stems_remix_to_file,
                            stem_paths["vocals"],
                            stem_paths["drums"],
                            stem_paths["bass"],
                            stem_paths["other"],
                            dest_wav,
                            dsp_params,
                            cancel_event=cancel_event,
                            deadline_monotonic=deadline,
                        )
                    )
                else:
                    assert src_path is not None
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
                await enforce_storage_quota(
                    db,
                    user=ctx.user,
                    quota=ctx.quota,
                    incoming_bytes=result.size_bytes + len(peaks_bytes),
                )
                await asyncio.to_thread(storage.write_bytes_atomic, peaks_rel, peaks_bytes)
                written_rels.append(peaks_rel)

                now = utcnow()
                job = Job(
                    owner_user_id=ctx.user.id,
                    workspace_id=track.workspace_id,
                    job_type="vocal_tune",
                    engine_id="oms-dsp-vocal-tune",
                    status="completed",
                    payload_json={
                        "parent_track_id": track.id,
                        "source_mode": source_mode,
                        "key": body.key,
                        "scale": body.scale,
                        "retune_speed": body.retune_speed,
                        "correction_strength": body.correction_strength,
                        "transpose_semitones": body.transpose_semitones,
                        "preserve_formants": body.preserve_formants,
                        "create_candidate": body.create_candidate,
                    },
                    estimated_cu=0.0,
                    total_ms=result.processing_ms,
                    created_at=now,
                    claimed_at=now,
                    completed_at=now,
                )
                db.add(job)
                await db.flush()

                base_title = sanitize_untrusted_text(track.title, 146) or "Track"
                new_track = Track(
                    id=new_track_id,
                    owner_user_id=ctx.user.id,
                    workspace_id=track.workspace_id,
                    job_id=job.id,
                    parent_track_id=track.id,
                    parent_seed_id=track.parent_seed_id,
                    operation="vocal_tune",
                    status="candidate" if body.create_candidate else "ready",
                    title=f"{base_title} (Tuned)",
                    lyrics=sanitize_untrusted_text(track.lyrics, 8000) if track.lyrics else None,
                    style_prompt=sanitize_untrusted_text(track.style_prompt, 2000) if track.style_prompt else None,
                    exclude_style=sanitize_untrusted_text(track.exclude_style, 500) if track.exclude_style else None,
                    bpm=track.bpm,
                    duration_sec=result.duration_sec,
                    seed_value=track.seed_value,
                    engine_id="oms-dsp-vocal-tune",
                    edit_region_json={
                        "applied_key": result.applied_key,
                        "detected_key": result.detected_key,
                        "scale": body.scale,
                        "retune_speed": body.retune_speed,
                        "correction_strength": body.correction_strength,
                        "transpose_semitones": body.transpose_semitones,
                        "preserve_formants": body.preserve_formants,
                        "source_mode": source_mode,
                        "voiced_ratio": result.voiced_ratio,
                        "processing_ms": result.processing_ms,
                    },
                    audio_wav_path=wav_rel,
                    peaks_rel_path=peaks_rel,
                    size_bytes=result.size_bytes,
                )
                db.add(new_track)
                if source_mode == "stems_remix":
                    for stem_name in _VALID_STEMS:
                        stem_map[stem_name].last_accessed_at = now
                await db.commit()
            except BaseException:
                await db.rollback()
                for rel in written_rels:
                    storage.delete_rel_path(rel)
                raise

    await append_audit_event(
        db,
        actor_user_id=ctx.user.id,
        action="track.vocal_tuned",
        target_type="track",
        target_id=new_track.id,
        ip_address=get_client_ip(request),
        correlation_id=get_correlation_id(request),
        metadata={
            "parent_track_id": track.id,
            "size_bytes": result.size_bytes,
            "source_mode": source_mode,
            "detected_key": result.detected_key,
            "applied_key": result.applied_key,
            "scale": body.scale,
            "candidate": body.create_candidate,
        },
    )
    await db.refresh(new_track)
    sse_broker.publish(
        ctx.user.id,
        "job_update",
        {
            "job_id": job.id,
            "status": "completed",
            "track_id": new_track.id,
            "operation": "vocal_tune",
        },
    )
    if new_track.status == "ready":
        sse_broker.publish(
            ctx.user.id,
            "track_ready",
            {
                "track_id": new_track.id,
                "operation": "vocal_tune",
                "title": new_track.title,
            },
        )

    base = TrackOut.model_validate(new_track).model_dump()
    return VocalTuneTrackOut(
        **base,
        detected_key=result.detected_key,
        applied_key=result.applied_key,
        scale=result.scale,
        source_mode=source_mode,
        processing_ms=result.processing_ms,
    )
