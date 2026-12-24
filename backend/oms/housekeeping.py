"""Configurable retention policy engine with mandatory Dry-Run token preview & audited execution."""

from __future__ import annotations

import hashlib
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from oms.audit import append_audit_event
from oms.config import Settings
from oms.models import RetentionPolicy, Session as DBSession, Track, TrackStem, utcnow
from oms.observability import emit_asof_event
from oms.security import sign_dry_run_token, verify_dry_run_token
from oms.storage import StorageManager


async def ensure_default_retention_policies(db: AsyncSession, settings: Settings) -> list[RetentionPolicy]:
    defaults = [
        ("failed_temp_artifacts", True, settings.retention_failed_temp_hours, "hours"),
        ("unstarred_tracks", True, settings.retention_unstarred_days, "days"),
        ("unused_stems", True, settings.retention_unused_stems_days, "days"),
        ("expired_sessions", True, settings.retention_expired_sessions_days, "days"),
    ]
    for key, enabled, val, unit in defaults:
        existing = await db.get(RetentionPolicy, key)
        if existing is None:
            db.add(
                RetentionPolicy(
                    policy_key=key,
                    enabled=enabled,
                    retention_value=val,
                    retention_unit=unit,
                )
            )
    await db.flush()
    rows = (await db.execute(select(RetentionPolicy).order_by(RetentionPolicy.policy_key.asc()))).scalars().all()
    return list(rows)


def _cutoff_for(policy: RetentionPolicy, now: datetime) -> datetime | None:
    if not policy.enabled or policy.retention_value <= 0:
        return None
    if policy.retention_unit == "hours":
        return now - timedelta(hours=policy.retention_value)
    return now - timedelta(days=policy.retention_value)


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _safe_file_size(storage: StorageManager, rel_path: str | None) -> int:
    if not rel_path:
        return 0
    try:
        p = storage.resolve_safe(rel_path)
    except Exception:
        return 0
    if not p.exists():
        return 0
    if p.is_dir():
        return sum(f.stat().st_size for f in p.rglob("*") if f.is_file())
    return p.stat().st_size


async def _collect_candidates(
    db: AsyncSession,
    storage: StorageManager,
    settings: Settings,
) -> dict[str, Any]:
    policies = await ensure_default_retention_policies(db, settings)
    policy_map = {p.policy_key: p for p in policies}
    now = utcnow()

    candidates: list[dict[str, Any]] = []
    reclaimable_bytes = 0

    # 1. Expired failed/temp staging artifacts inside STORAGE_ROOT/tmp/*
    tmp_policy = policy_map.get("failed_temp_artifacts")
    if tmp_policy:
        cutoff = _cutoff_for(tmp_policy, now)
        if cutoff is not None:
            tmp_root = storage.root / "tmp"
            if tmp_root.exists():
                for entry in sorted(tmp_root.iterdir()):
                    mtime = datetime.fromtimestamp(entry.stat().st_mtime, tz=timezone.utc)
                    if mtime <= cutoff:
                        rel = str(entry.relative_to(storage.root))
                        size = _safe_file_size(storage, rel)
                        candidates.append(
                            {
                                "policy_key": "failed_temp_artifacts",
                                "item_type": "temp_artifact",
                                "item_id": entry.name,
                                "rel_id": rel,
                                "size_bytes": size,
                            }
                        )
                        reclaimable_bytes += size

    # 2. Unstarred tracks older than N days (NEVER touch starred tracks!)
    track_policy = policy_map.get("unstarred_tracks")
    if track_policy:
        cutoff = _cutoff_for(track_policy, now)
        if cutoff is not None:
            stmt = select(Track).where(
                Track.is_starred.is_(False),
                Track.status != "deleted",
                Track.created_at <= cutoff,
            )
            tracks = (await db.execute(stmt)).scalars().all()
            for track in tracks:
                stems = (
                    await db.execute(select(TrackStem).where(TrackStem.track_id == track.id))
                ).scalars().all()
                size = (
                    _safe_file_size(storage, track.audio_wav_path)
                    + _safe_file_size(storage, track.audio_mp3_path)
                    + _safe_file_size(storage, track.peaks_rel_path)
                    + sum(
                        _safe_file_size(storage, st.storage_rel_path)
                        + _safe_file_size(storage, st.peaks_rel_path)
                        for st in stems
                    )
                )
                candidates.append(
                    {
                        "policy_key": "unstarred_tracks",
                        "item_type": "track",
                        "item_id": track.id,
                        "rel_id": f"track:{track.id}",
                        "size_bytes": size,
                    }
                )
                reclaimable_bytes += size

    # 3. Unused Demucs stems older than N days (skip stems already covered by an expiring track)
    expiring_track_ids = {c["item_id"] for c in candidates if c["item_type"] == "track"}
    stem_policy = policy_map.get("unused_stems")
    if stem_policy:
        cutoff = _cutoff_for(stem_policy, now)
        if cutoff is not None:
            stmt = select(TrackStem).where(TrackStem.last_accessed_at <= cutoff)
            stems = (await db.execute(stmt)).scalars().all()
            for stem in stems:
                if stem.track_id in expiring_track_ids:
                    continue
                size = _safe_file_size(storage, stem.storage_rel_path) + _safe_file_size(
                    storage, stem.peaks_rel_path
                )
                candidates.append(
                    {
                        "policy_key": "unused_stems",
                        "item_type": "track_stem",
                        "item_id": stem.id,
                        "rel_id": f"stem:{stem.track_id}:{stem.stem_name}",
                        "size_bytes": size,
                    }
                )
                reclaimable_bytes += size

    # 4. Expired or revoked sessions older than N days
    sess_policy = policy_map.get("expired_sessions")
    if sess_policy:
        cutoff = _cutoff_for(sess_policy, now)
        if cutoff is not None:
            stmt = select(DBSession).where(
                (DBSession.expires_at <= cutoff) | (DBSession.revoked_at <= cutoff)
            )
            sessions = (await db.execute(stmt)).scalars().all()
            for sess in sessions:
                candidates.append(
                    {
                        "policy_key": "expired_sessions",
                        "item_type": "session",
                        "item_id": sess.id,
                        "rel_id": f"session:{sess.id}",
                        "size_bytes": 0,
                    }
                )

    # Stable digest over candidate identities to bind Dry-Run preview to Execute confirmation.
    fingerprint_items = sorted(f"{c['item_type']}:{c['item_id']}" for c in candidates)
    digest = hashlib.sha256("\n".join(fingerprint_items).encode("utf-8")).hexdigest()

    return {
        "candidates": candidates,
        "candidate_count": len(candidates),
        "reclaimable_bytes": reclaimable_bytes,
        "fingerprint": digest,
    }


async def preview_cleanup(
    db: AsyncSession,
    storage: StorageManager,
    settings: Settings,
    *,
    actor_user_id: str | None = None,
    ip_address: str | None = None,
    correlation_id: str | None = None,
) -> dict[str, Any]:
    """Dry-Run cleanup preview: deletes NOTHING and returns a signed short-lived `dry_run_token`."""
    plan = await _collect_candidates(db, storage, settings)
    now_ts = int(time.time())
    exp_ts = now_ts + settings.housekeeping_token_ttl_seconds
    token_payload = {
        "jti": str(uuid.uuid4()),
        "iat": now_ts,
        "exp": exp_ts,
        "fingerprint": plan["fingerprint"],
        "candidate_count": plan["candidate_count"],
        "reclaimable_bytes": plan["reclaimable_bytes"],
    }
    token = sign_dry_run_token(token_payload, settings.session_secret)

    await append_audit_event(
        db,
        action="housekeeping.dry_run",
        actor_user_id=actor_user_id,
        target_type="housekeeping",
        target_id=token_payload["jti"],
        ip_address=ip_address,
        correlation_id=correlation_id,
        metadata={
            "candidate_count": plan["candidate_count"],
            "reclaimable_bytes": plan["reclaimable_bytes"],
        },
    )
    await db.commit()

    return {
        "dry_run": True,
        "candidate_count": plan["candidate_count"],
        "reclaimable_bytes": plan["reclaimable_bytes"],
        "candidates": plan["candidates"],
        "dry_run_token": token,
        "expires_at": datetime.fromtimestamp(exp_ts, tz=timezone.utc).isoformat(),
    }


async def execute_cleanup(
    db: AsyncSession,
    storage: StorageManager,
    settings: Settings,
    *,
    dry_run_token: str,
    actor_user_id: str | None = None,
    ip_address: str | None = None,
    correlation_id: str | None = None,
) -> dict[str, Any]:
    """Execute cleanup ONLY with a valid, unexpired `dry_run_token` matching current eligible candidates."""
    try:
        token_data = verify_dry_run_token(dry_run_token, settings.session_secret)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "INVALID_DRY_RUN_TOKEN", "message": str(exc)},
        ) from exc

    run_id = str(uuid.uuid4())
    emit_asof_event(
        settings.asof_spool_dir,
        job_id="oms-housekeeping",
        state="started",
        run_id=run_id,
        summary={"dry_run_jti": token_data.get("jti")},
    )

    try:
        plan = await _collect_candidates(db, storage, settings)
        if plan["fingerprint"] != token_data.get("fingerprint"):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "DRY_RUN_STALE",
                    "message": "Eligible cleanup targets changed since dry-run preview; run dry-run again",
                },
            )

        reclaimed_by_policy: dict[str, int] = {
            "failed_temp_artifacts": 0,
            "unstarred_tracks": 0,
            "unused_stems": 0,
            "expired_sessions": 0,
        }
        deleted_counts: dict[str, int] = {
            "temp_artifact": 0,
            "track": 0,
            "track_stem": 0,
            "session": 0,
        }

        for item in plan["candidates"]:
            item_type = item["item_type"]
            item_id = item["item_id"]
            policy_key = item["policy_key"]

            if item_type == "temp_artifact":
                reclaimed = storage.delete_rel_path(item["rel_id"])
                reclaimed_by_policy[policy_key] += reclaimed
                deleted_counts["temp_artifact"] += 1

            elif item_type == "track":
                track = await db.get(Track, item_id)
                if track is None or track.is_starred:
                    continue
                stems = (
                    await db.execute(select(TrackStem).where(TrackStem.track_id == track.id))
                ).scalars().all()
                reclaimed = 0
                for stem in stems:
                    reclaimed += storage.delete_rel_path(stem.storage_rel_path)
                    reclaimed += storage.delete_rel_path(stem.peaks_rel_path)
                    await db.delete(stem)
                reclaimed += storage.delete_rel_path(track.audio_wav_path)
                if track.audio_mp3_path:
                    reclaimed += storage.delete_rel_path(track.audio_mp3_path)
                reclaimed += storage.delete_rel_path(track.peaks_rel_path)
                track.status = "deleted"
                track.size_bytes = 0
                reclaimed_by_policy[policy_key] += reclaimed
                deleted_counts["track"] += 1

            elif item_type == "track_stem":
                stem = await db.get(TrackStem, item_id)
                if stem is None:
                    continue
                reclaimed = storage.delete_rel_path(stem.storage_rel_path)
                reclaimed += storage.delete_rel_path(stem.peaks_rel_path)
                await db.delete(stem)
                reclaimed_by_policy[policy_key] += reclaimed
                deleted_counts["track_stem"] += 1

            elif item_type == "session":
                await db.execute(delete(DBSession).where(DBSession.id == item_id))
                deleted_counts["session"] += 1

        now = utcnow()
        for policy_key, bytes_freed in reclaimed_by_policy.items():
            pol = await db.get(RetentionPolicy, policy_key)
            if pol is not None:
                pol.last_run_at = now
                pol.last_reclaimed_bytes = bytes_freed

        total_reclaimed = sum(reclaimed_by_policy.values())
        await append_audit_event(
            db,
            action="housekeeping.execute",
            actor_user_id=actor_user_id,
            target_type="housekeeping",
            target_id=run_id,
            ip_address=ip_address,
            correlation_id=correlation_id,
            metadata={
                "severity": "high_privilege",
                "reclaimed_bytes": total_reclaimed,
                "deleted_counts": deleted_counts,
                "reclaimed_by_policy": reclaimed_by_policy,
            },
        )
        await db.commit()

        emit_asof_event(
            settings.asof_spool_dir,
            job_id="oms-housekeeping",
            state="succeeded",
            run_id=run_id,
            summary={"reclaimed_bytes": total_reclaimed, "deleted_counts": deleted_counts},
        )
        return {
            "executed": True,
            "run_id": run_id,
            "reclaimed_bytes": total_reclaimed,
            "deleted_counts": deleted_counts,
            "reclaimed_by_policy": reclaimed_by_policy,
        }
    except HTTPException:
        emit_asof_event(
            settings.asof_spool_dir,
            job_id="oms-housekeeping",
            state="failed",
            run_id=run_id,
            summary={"reason": "conflict_or_validation"},
        )
        raise
    except Exception as exc:
        emit_asof_event(
            settings.asof_spool_dir,
            job_id="oms-housekeeping",
            state="failed",
            run_id=run_id,
            summary={"reason": type(exc).__name__},
        )
        raise
