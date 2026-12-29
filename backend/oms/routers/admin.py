"""Admin RBAC routes: user CRUD/disable/MFA-reset, quotas, audit query/export/verify, retention & housekeeping, GPU shutdown."""

from __future__ import annotations

import hashlib
import logging
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from oms.audit import (
    MAX_AUDIT_EXPORT_ROWS,
    append_audit_event,
    iter_audit_csv,
    iter_audit_jsonl,
    serialize_audit_row,
    verify_audit_chain,
)
from oms.auth import (
    AuthContext,
    ensure_user_defaults,
    get_client_ip,
    get_correlation_id,
    get_db,
    get_rate_limiter,
    get_settings,
    get_sse_broker,
    get_storage,
    require_admin,
)
from oms.config import Settings
from oms.housekeeping import ensure_default_retention_policies, execute_cleanup, preview_cleanup
from oms.models import (
    AudioSeed,
    AuditEvent,
    Job,
    MFARecoveryCode,
    RetentionPolicy,
    Session as DBSession,
    Track,
    TrackStem,
    UsageQuota,
    User,
    UserMFA,
    WorkerHeartbeat,
    utcnow,
)
from oms.schemas import (
    AdminPasswordResetRequest,
    AdminQuotaUpdate,
    AdminUserCreate,
    AdminUserUpdate,
    HousekeepingExecuteRequest,
    QuotaOut,
    RetentionPolicyPatch,
    RetentionPolicyUpdate,
)
from oms.security import (
    SlidingWindowRateLimiter,
    generate_temp_password,
    hash_password,
    sanitize_untrusted_text,
    validate_password_policy,
)
from oms.serverless import ServerlessWakeCoordinator
from oms.sse import SSEBroker
from oms.storage import PathTraversalError, StorageManager

logger = logging.getLogger("oms.admin")

router = APIRouter(prefix="/api/admin", tags=["admin"], dependencies=[Depends(require_admin)])


def get_wake_coordinator(request: Request) -> ServerlessWakeCoordinator:
    return request.app.state.wake_coordinator


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _email_hash_prefix(email: str) -> str:
    return hashlib.sha256(email.strip().lower().encode("utf-8")).hexdigest()[:16]


def _pseudonymize_email(email: str) -> str:
    digest = hashlib.sha256(email.strip().lower().encode("utf-8")).hexdigest()[:24]
    return f"email_sha256:{digest}"


def _serialize_user(user: User, quota: UsageQuota) -> dict[str, Any]:
    return {
        "id": user.id,
        "email": user.email,
        "display_name": user.display_name,
        "role": user.role,
        "is_active": user.is_active,
        "mfa_required": user.mfa_required,
        "mfa_enabled": user.mfa_enabled,
        "must_change_password": user.must_change_password,
        "is_locked": bool(user.locked_until and _as_utc(user.locked_until) > utcnow()),
        "created_at": user.created_at.isoformat(),
        "quota": QuotaOut.model_validate(quota).model_dump(),
    }


async def _lock_active_admins(db: AsyncSession) -> None:
    """Serialize active-admin mutations within the current DB transaction."""
    dialect_name = db.bind.dialect.name if db.bind is not None else ""
    if dialect_name == "postgresql":
        await db.execute(
            select(User.id)
            .where(User.role == "admin", User.is_active.is_(True))
            .with_for_update()
        )
    elif dialect_name == "sqlite":
        # Acquire SQLite RESERVED write lock inside the current transaction so concurrent
        # admin-count checks serialize without triggering "cannot start a transaction within a transaction".
        await db.execute(
            update(User)
            .where(User.role == "admin", User.is_active.is_(True))
            .values(role="admin")
        )


async def _count_other_active_admins(db: AsyncSession, exclude_user_id: str) -> int:
    res = await db.execute(
        select(func.count(User.id)).where(
            User.role == "admin",
            User.is_active.is_(True),
            User.id != exclude_user_id,
        )
    )
    return int(res.scalar_one())


async def _clear_pending_mfa_rotation(db: AsyncSession, user_id: str) -> None:
    await db.execute(
        update(UserMFA)
        .where(UserMFA.user_id == user_id)
        .values(pending_totp_secret_enc=None, pending_created_at=None)
    )


def _emit_high_privilege_log(action: str, actor_id: str, target_id: str, request_id: str | None) -> None:
    logger.warning(
        "high_privilege_admin_action",
        extra={
            "severity": "high_privilege",
            "action": action,
            "user_id": actor_id,
            "target_id": target_id,
            "request_id": request_id,
        },
    )


async def _revoke_all_user_sessions(db: AsyncSession, user_id: str) -> None:
    await db.execute(
        update(DBSession)
        .where(DBSession.user_id == user_id, DBSession.revoked_at.is_(None))
        .values(revoked_at=utcnow())
    )


# ---------------------------------------------------------------------------
# User Lifecycle & MFA Reset
# ---------------------------------------------------------------------------


@router.get("/users")
async def list_users(
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> list[dict[str, Any]]:
    users = (await db.execute(select(User).order_by(User.created_at.asc()))).scalars().all()
    results: list[dict[str, Any]] = []
    for u in users:
        quota, _ = await ensure_user_defaults(db, u, settings)
        results.append(_serialize_user(u, quota))
    await db.commit()
    return results


@router.post("/users", status_code=status.HTTP_201_CREATED)
async def create_user(
    body: AdminUserCreate,
    request: Request,
    ctx: AuthContext = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    if body.generate_temp_password:
        raw_pw = generate_temp_password()
        generated_pw: str | None = raw_pw
    else:
        raw_pw = body.password or ""
        generated_pw = None
        try:
            validate_password_policy(raw_pw)
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc

    existing = (await db.execute(select(User).where(User.email == body.email))).scalar_one_or_none()
    if existing is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Email already registered")

    user = User(
        email=body.email,
        display_name=sanitize_untrusted_text(body.display_name, 120, single_line=True) or "Studio User",
        password_hash=hash_password(raw_pw),
        role=body.role,
        is_active=True,
        mfa_required=True,
        must_change_password=True,
    )
    db.add(user)
    await db.flush()
    quota, _ = await ensure_user_defaults(db, user, settings)

    await append_audit_event(
        db,
        action="admin.user_created",
        actor_user_id=ctx.user.id,
        target_type="user",
        target_id=user.id,
        ip_address=get_client_ip(request),
        correlation_id=get_correlation_id(request),
        metadata={"email_sha256": _pseudonymize_email(user.email), "role": user.role, "generated": generated_pw is not None},
    )
    resp = _serialize_user(user, quota)
    if generated_pw is not None:
        resp["temp_password"] = generated_pw
    return resp


@router.patch("/users/{user_id}")
async def update_user(
    user_id: str,
    body: AdminUserUpdate,
    request: Request,
    ctx: AuthContext = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
    limiter: SlidingWindowRateLimiter = Depends(get_rate_limiter),
) -> dict[str, Any]:
    user = await db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    if user.id == ctx.user.id and body.role is not None and body.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot demote your own administrator account",
        )
    if user.id == ctx.user.id and body.is_active is False:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot disable your own administrator account",
        )
    demoting = body.role is not None and body.role != "admin"
    disabling = body.is_active is False
    if user.role == "admin" and user.is_active and (demoting or disabling):
        await _lock_active_admins(db)
        if await _count_other_active_admins(db, user.id) < 1:
            await db.rollback()
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cannot demote or disable the last active administrator",
            )

    old_role = user.role
    revoke_sessions = False
    role_changed = False
    password_changed = False

    if body.display_name is not None:
        user.display_name = sanitize_untrusted_text(body.display_name, 120, single_line=True) or user.display_name
    if body.role is not None and body.role != old_role:
        user.role = body.role
        role_changed = True
        revoke_sessions = True
    if body.password is not None:
        try:
            validate_password_policy(body.password)
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
        user.password_hash = hash_password(body.password)
        user.must_change_password = True
        user.failed_login_count = 0
        user.locked_until = None
        await _clear_pending_mfa_rotation(db, user.id)
        limiter.reset_matching_suffix(f":{_email_hash_prefix(user.email)}", prefix="login:ip_acct:")
        password_changed = True
        revoke_sessions = True
    if body.is_active is not None:
        user.is_active = body.is_active
        if not body.is_active:
            revoke_sessions = True

    if revoke_sessions:
        await _revoke_all_user_sessions(db, user.id)

    quota, _ = await ensure_user_defaults(db, user, settings)
    audit_meta: dict[str, Any] = {
        "role": user.role,
        "is_active": user.is_active,
        "sessions_revoked": revoke_sessions,
        "password_changed": password_changed,
    }
    if role_changed or password_changed or (body.is_active is False):
        audit_meta["severity"] = "high_privilege"
        audit_meta["previous_role"] = old_role
        _emit_high_privilege_log(
            "admin.user_updated", ctx.user.id, user.id, get_correlation_id(request)
        )

    await append_audit_event(
        db,
        action="admin.user_updated",
        actor_user_id=ctx.user.id,
        target_type="user",
        target_id=user.id,
        ip_address=get_client_ip(request),
        correlation_id=get_correlation_id(request),
        metadata=audit_meta,
    )
    return _serialize_user(user, quota)


@router.post("/users/{user_id}/disable")
async def disable_user(
    user_id: str,
    request: Request,
    ctx: AuthContext = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    user = await db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    if user.id == ctx.user.id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot disable your own administrator account",
        )
    if user.role == "admin" and user.is_active:
        await _lock_active_admins(db)
        if await _count_other_active_admins(db, user.id) < 1:
            await db.rollback()
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cannot disable the last active administrator",
            )
    user.is_active = False
    await _revoke_all_user_sessions(db, user.id)
    _emit_high_privilege_log("admin.user_disabled", ctx.user.id, user.id, get_correlation_id(request))
    await append_audit_event(
        db,
        action="admin.user_disabled",
        actor_user_id=ctx.user.id,
        target_type="user",
        target_id=user.id,
        ip_address=get_client_ip(request),
        correlation_id=get_correlation_id(request),
        metadata={"severity": "high_privilege"},
    )
    return {"user_id": user.id, "is_active": False}


@router.post("/users/{user_id}/enable")
async def enable_user(
    user_id: str,
    request: Request,
    ctx: AuthContext = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    user = await db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    user.is_active = True
    user.failed_login_count = 0
    user.locked_until = None
    await append_audit_event(
        db,
        action="admin.user_enabled",
        actor_user_id=ctx.user.id,
        target_type="user",
        target_id=user.id,
        ip_address=get_client_ip(request),
        correlation_id=get_correlation_id(request),
    )
    return {"user_id": user.id, "is_active": True}


@router.post("/users/{user_id}/reset-mfa")
async def reset_user_mfa(
    user_id: str,
    request: Request,
    ctx: AuthContext = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    user = await db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    user.mfa_enrolled_at = None
    await db.execute(delete(UserMFA).where(UserMFA.user_id == user.id))
    await db.execute(delete(MFARecoveryCode).where(MFARecoveryCode.user_id == user.id))
    await _revoke_all_user_sessions(db, user.id)
    _emit_high_privilege_log("admin.mfa_reset", ctx.user.id, user.id, get_correlation_id(request))
    await append_audit_event(
        db,
        action="admin.mfa_reset",
        actor_user_id=ctx.user.id,
        target_type="user",
        target_id=user.id,
        ip_address=get_client_ip(request),
        correlation_id=get_correlation_id(request),
        metadata={"severity": "high_privilege"},
    )
    return {"user_id": user.id, "mfa_enabled": False}


@router.post("/users/{user_id}/reset-password")
async def reset_user_password(
    user_id: str,
    body: AdminPasswordResetRequest,
    request: Request,
    ctx: AuthContext = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    limiter: SlidingWindowRateLimiter = Depends(get_rate_limiter),
) -> dict[str, Any]:
    user = await db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    if body.generate_temp_password:
        raw_pw = generate_temp_password()
    else:
        raw_pw = body.password or ""
        try:
            validate_password_policy(raw_pw)
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc

    user.password_hash = hash_password(raw_pw)
    user.must_change_password = True
    user.failed_login_count = 0
    user.locked_until = None
    await _clear_pending_mfa_rotation(db, user.id)
    limiter.reset_matching_suffix(f":{_email_hash_prefix(user.email)}", prefix="login:ip_acct:")
    await _revoke_all_user_sessions(db, user.id)

    _emit_high_privilege_log("admin.password_reset", ctx.user.id, user.id, get_correlation_id(request))
    await append_audit_event(
        db,
        action="admin.password_reset",
        actor_user_id=ctx.user.id,
        target_type="user",
        target_id=user.id,
        ip_address=get_client_ip(request),
        correlation_id=get_correlation_id(request),
        metadata={"severity": "high_privilege", "generated": bool(body.generate_temp_password)},
    )
    return {
        "user_id": user.id,
        "must_change_password": True,
        "temp_password": raw_pw if body.generate_temp_password else None,
    }


@router.post("/users/{user_id}/unlock")
async def unlock_user(
    user_id: str,
    request: Request,
    ctx: AuthContext = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    limiter: SlidingWindowRateLimiter = Depends(get_rate_limiter),
) -> dict[str, Any]:
    user = await db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    user.failed_login_count = 0
    user.locked_until = None
    limiter.reset_matching_suffix(f":{_email_hash_prefix(user.email)}", prefix="login:ip_acct:")
    await append_audit_event(
        db,
        action="admin.user_unlocked",
        actor_user_id=ctx.user.id,
        target_type="user",
        target_id=user.id,
        ip_address=get_client_ip(request),
        correlation_id=get_correlation_id(request),
    )
    return {"user_id": user.id, "is_locked": False}


@router.delete("/users/{user_id}")
async def delete_user(
    user_id: str,
    request: Request,
    ctx: AuthContext = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    storage: StorageManager = Depends(get_storage),
) -> dict[str, Any]:
    user = await db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    if user.id == ctx.user.id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot delete your own administrator account",
        )
    if user.role == "admin" and user.is_active:
        await _lock_active_admins(db)
        if await _count_other_active_admins(db, user.id) < 1:
            await db.rollback()
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cannot delete the last active administrator",
            )

    user.is_active = False
    await db.execute(
        update(Job)
        .where(Job.owner_user_id == user.id, Job.status == "queued")
        .values(status="cancelled", error_code="USER_DELETED", completed_at=utcnow())
    )
    await db.flush()

    active_jobs = int(
        (
            await db.execute(
                select(func.count(Job.id)).where(
                    Job.owner_user_id == user.id,
                    Job.status.in_(("claimed", "running")),
                )
            )
        ).scalar_one()
    )
    if active_jobs > 0:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Cannot delete user while a GPU job is running",
        )

    file_paths: set[str] = set()
    seed_rows = (
        await db.execute(
            select(AudioSeed.storage_rel_path, AudioSeed.peaks_rel_path).where(
                AudioSeed.owner_user_id == user.id
            )
        )
    ).all()
    for storage_rel, peaks_rel in seed_rows:
        if storage_rel:
            file_paths.add(storage_rel)
        if peaks_rel:
            file_paths.add(peaks_rel)

    track_rows = (
        await db.execute(
            select(Track.audio_wav_path, Track.audio_mp3_path, Track.peaks_rel_path).where(
                Track.owner_user_id == user.id
            )
        )
    ).all()
    for wav_rel, mp3_rel, peaks_rel in track_rows:
        if wav_rel:
            file_paths.add(wav_rel)
        if mp3_rel:
            file_paths.add(mp3_rel)
        if peaks_rel:
            file_paths.add(peaks_rel)

    stem_rows = (
        await db.execute(
            select(TrackStem.storage_rel_path, TrackStem.peaks_rel_path).where(
                TrackStem.owner_user_id == user.id
            )
        )
    ).all()
    for storage_rel, peaks_rel in stem_rows:
        if storage_rel:
            file_paths.add(storage_rel)
        if peaks_rel:
            file_paths.add(peaks_rel)

    dir_paths = [
        f"seeds/{user.id}",
        f"tracks/{user.id}",
        f"stems/{user.id}",
        f"peaks/{user.id}",
    ]
    target_email_sha256 = _pseudonymize_email(user.email)

    await append_audit_event(
        db,
        action="admin.user_delete_initiated",
        actor_user_id=ctx.user.id,
        target_type="user",
        target_id=user_id,
        ip_address=get_client_ip(request),
        correlation_id=get_correlation_id(request),
        metadata={
            "severity": "high_privilege",
            "target_email_sha256": target_email_sha256,
        },
    )

    user_to_delete = await db.get(User, user_id)
    if user_to_delete is not None:
        await db.delete(user_to_delete)
        await db.commit()

    reclaimed_bytes = 0
    for rel_path in list(file_paths) + dir_paths:
        try:
            reclaimed_bytes += storage.delete_rel_path(rel_path)
        except PathTraversalError:
            logger.warning(
                "skip_invalid_storage_path_on_user_delete",
                extra={"target_id": user_id, "rel_path": rel_path},
            )

    _emit_high_privilege_log("admin.user_deleted", ctx.user.id, user_id, get_correlation_id(request))
    await append_audit_event(
        db,
        action="admin.user_deleted",
        actor_user_id=ctx.user.id,
        target_type="user",
        target_id=user_id,
        ip_address=get_client_ip(request),
        correlation_id=get_correlation_id(request),
        metadata={
            "severity": "high_privilege",
            "target_email_sha256": target_email_sha256,
            "reclaimed_bytes": reclaimed_bytes,
        },
    )
    await db.commit()
    return {"user_id": user_id, "deleted": True, "reclaimed_bytes": reclaimed_bytes}


# ---------------------------------------------------------------------------
# Per-User Quotas & Feature Restrictions
# ---------------------------------------------------------------------------


@router.get("/users/{user_id}/quota", response_model=QuotaOut)
async def get_user_quota(
    user_id: str,
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> QuotaOut:
    user = await db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    quota, _ = await ensure_user_defaults(db, user, settings)
    await db.commit()
    return QuotaOut.model_validate(quota)


async def _update_user_quota(
    user_id: str,
    body: AdminQuotaUpdate,
    request: Request,
    ctx: AuthContext,
    db: AsyncSession,
    settings: Settings,
) -> QuotaOut:
    user = await db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    quota, _ = await ensure_user_defaults(db, user, settings)

    changes = body.model_dump(exclude_none=True)
    for key, val in changes.items():
        setattr(quota, key, val)
    quota.updated_by = ctx.user.id
    quota.updated_at = utcnow()

    await append_audit_event(
        db,
        action="admin.quota_updated",
        actor_user_id=ctx.user.id,
        target_type="user",
        target_id=user.id,
        ip_address=get_client_ip(request),
        correlation_id=get_correlation_id(request),
        metadata={"changes": changes},
    )
    return QuotaOut.model_validate(quota)


@router.put("/users/{user_id}/quota", response_model=QuotaOut)
async def put_user_quota(
    user_id: str,
    body: AdminQuotaUpdate,
    request: Request,
    ctx: AuthContext = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> QuotaOut:
    return await _update_user_quota(user_id, body, request, ctx, db, settings)


@router.patch("/users/{user_id}/quota", response_model=QuotaOut)
async def patch_user_quota(
    user_id: str,
    body: AdminQuotaUpdate,
    request: Request,
    ctx: AuthContext = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> QuotaOut:
    return await _update_user_quota(user_id, body, request, ctx, db, settings)


# ---------------------------------------------------------------------------
# Tamper-Evident Audit Log Query, Streaming Bounded Export & Integrity Verify
# ---------------------------------------------------------------------------


@router.get("/audit")
async def query_audit_events(
    action: str | None = None,
    actor_user_id: str | None = None,
    since: datetime | None = None,
    limit: int = Query(default=100, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    stmt = select(AuditEvent)
    if action:
        stmt = stmt.where(AuditEvent.action == action)
    if actor_user_id:
        stmt = stmt.where(AuditEvent.actor_user_id == actor_user_id)
    if since:
        stmt = stmt.where(AuditEvent.timestamp_utc >= since)
    stmt = stmt.order_by(AuditEvent.seq_id.desc()).offset(offset).limit(limit)
    rows = (await db.execute(stmt)).scalars().all()
    return [serialize_audit_row(r) for r in rows]


@router.get("/audit/export")
async def export_audit(
    format: str = Query(default="jsonl", pattern="^(jsonl|csv)$"),
    action: str | None = None,
    actor_user_id: str | None = None,
    limit: int = Query(default=MAX_AUDIT_EXPORT_ROWS, ge=1, le=MAX_AUDIT_EXPORT_ROWS),
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    stmt = select(AuditEvent)
    if action:
        stmt = stmt.where(AuditEvent.action == action)
    if actor_user_id:
        stmt = stmt.where(AuditEvent.actor_user_id == actor_user_id)
    stmt = stmt.order_by(AuditEvent.seq_id.asc()).limit(limit)
    rows = list((await db.execute(stmt)).scalars().all())

    if format == "csv":
        return StreamingResponse(
            iter_audit_csv(rows),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="oms-audit.csv"'},
        )
    return StreamingResponse(
        iter_audit_jsonl(rows),
        media_type="application/x-ndjson; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="oms-audit.jsonl"'},
    )


@router.post("/audit/verify")
async def verify_audit(db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    return await verify_audit_chain(db)


# ---------------------------------------------------------------------------
# Retention Policies & One-Button Dry-Run / Execute Housekeeping
# ---------------------------------------------------------------------------


@router.get("/retention-policies")
async def list_retention_policies(
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> list[dict[str, Any]]:
    policies = await ensure_default_retention_policies(db, settings)
    await db.commit()
    return [
        {
            "policy_key": p.policy_key,
            "enabled": p.enabled,
            "retention_value": p.retention_value,
            "retention_unit": p.retention_unit,
            "last_run_at": p.last_run_at.isoformat() if p.last_run_at else None,
            "last_reclaimed_bytes": p.last_reclaimed_bytes,
        }
        for p in policies
    ]


@router.put("/retention-policies")
async def update_retention_policies(
    body: list[RetentionPolicyUpdate],
    request: Request,
    ctx: AuthContext = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> list[dict[str, Any]]:
    await ensure_default_retention_policies(db, settings)
    now = utcnow()
    for item in body:
        pol = await db.get(RetentionPolicy, item.policy_key)
        if pol is None:
            pol = RetentionPolicy(
                policy_key=item.policy_key,
                enabled=item.enabled,
                retention_value=item.retention_value,
                retention_unit=item.retention_unit,
                updated_by=ctx.user.id,
                updated_at=now,
            )
            db.add(pol)
        else:
            pol.enabled = item.enabled
            pol.retention_value = item.retention_value
            pol.retention_unit = item.retention_unit
            pol.updated_by = ctx.user.id
            pol.updated_at = now

    await append_audit_event(
        db,
        action="admin.retention_policies_updated",
        actor_user_id=ctx.user.id,
        target_type="retention_policy",
        target_id="bulk",
        ip_address=get_client_ip(request),
        correlation_id=get_correlation_id(request),
        metadata={"updated_keys": [i.policy_key for i in body]},
    )
    return await list_retention_policies(db, settings)


@router.put("/retention-policies/{policy_key}")
async def patch_single_retention_policy(
    policy_key: str,
    body: RetentionPolicyPatch,
    request: Request,
    ctx: AuthContext = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    await ensure_default_retention_policies(db, settings)
    pol = await db.get(RetentionPolicy, policy_key)
    if pol is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Retention policy not found")
    if body.enabled is not None:
        pol.enabled = body.enabled
    if body.retention_value is not None:
        pol.retention_value = body.retention_value
    if body.retention_unit is not None:
        pol.retention_unit = body.retention_unit
    pol.updated_by = ctx.user.id
    pol.updated_at = utcnow()

    await append_audit_event(
        db,
        action="admin.retention_policy_updated",
        actor_user_id=ctx.user.id,
        target_type="retention_policy",
        target_id=policy_key,
        ip_address=get_client_ip(request),
        correlation_id=get_correlation_id(request),
        metadata=body.model_dump(exclude_none=True),
    )
    return {
        "policy_key": pol.policy_key,
        "enabled": pol.enabled,
        "retention_value": pol.retention_value,
        "retention_unit": pol.retention_unit,
        "last_run_at": pol.last_run_at.isoformat() if pol.last_run_at else None,
        "last_reclaimed_bytes": pol.last_reclaimed_bytes,
    }


@router.post("/housekeeping/dry-run")
async def housekeeping_dry_run(
    request: Request,
    ctx: AuthContext = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
    storage: StorageManager = Depends(get_storage),
) -> dict[str, Any]:
    return await preview_cleanup(
        db,
        storage,
        settings,
        actor_user_id=ctx.user.id,
        ip_address=get_client_ip(request),
        correlation_id=get_correlation_id(request),
    )


@router.post("/housekeeping/execute")
async def housekeeping_execute(
    body: HousekeepingExecuteRequest,
    request: Request,
    ctx: AuthContext = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
    storage: StorageManager = Depends(get_storage),
) -> dict[str, Any]:
    _emit_high_privilege_log(
        "housekeeping.execute", ctx.user.id, "housekeeping", get_correlation_id(request)
    )
    return await execute_cleanup(
        db,
        storage,
        settings,
        dry_run_token=body.dry_run_token,
        actor_user_id=ctx.user.id,
        ip_address=get_client_ip(request),
        correlation_id=get_correlation_id(request),
    )


@router.post("/worker/shutdown")
async def admin_worker_shutdown(
    request: Request,
    worker_id: str | None = Query(default=None, pattern=r"^[A-Za-z0-9._-]{1,64}$", max_length=64),
    force: bool = False,
    ctx: AuthContext = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    sse_broker: SSEBroker = Depends(get_sse_broker),
    wake_coordinator: ServerlessWakeCoordinator = Depends(get_wake_coordinator),
) -> dict[str, Any]:
    stmt = select(WorkerHeartbeat)
    if worker_id:
        stmt = stmt.where(WorkerHeartbeat.worker_id == worker_id)
    workers = (await db.execute(stmt)).scalars().all()
    now = utcnow()
    draining: list[str] = []
    for w in workers:
        if w.status != "offline":
            w.shutdown_requested_at = now
            w.shutdown_requested_by = ctx.user.id
            w.status = "draining"
            draining.append(w.worker_id)

    await db.commit()

    cfg = getattr(request.app.state, "settings", None)
    colab_wid = getattr(cfg, "colab_worker_id", "colab-auto-1")
    targets_colab = (worker_id is None) or (worker_id == colab_wid)
    serverless_stop: dict[str, Any] | None = None
    if targets_colab and (
        force or (not draining and wake_coordinator.adapter.provider_name == "colab")
    ):
        stop_result = await wake_coordinator.force_stop(emit_sse=not bool(draining))
        serverless_stop = {
            "triggered": stop_result.triggered,
            "status": stop_result.status,
            "provider": stop_result.provider,
            "detail": stop_result.detail,
        }

    metadata: dict[str, Any] = {
        "workers_draining": draining,
        "severity": "high_privilege",
        "force": force,
    }
    if serverless_stop is not None:
        metadata["serverless_stop"] = serverless_stop

    target_id = sanitize_untrusted_text(
        ",".join(draining) if draining else (worker_id or "all"),
        128,
        single_line=True,
    )
    _emit_high_privilege_log(
        "admin.worker_shutdown_requested", ctx.user.id, target_id, get_correlation_id(request)
    )
    await append_audit_event(
        db,
        action="admin.worker_shutdown_requested",
        actor_user_id=ctx.user.id,
        target_type="worker",
        target_id=target_id,
        ip_address=get_client_ip(request),
        correlation_id=get_correlation_id(request),
        metadata=metadata,
    )
    if draining and not (serverless_stop and serverless_stop["triggered"] and force):
        sse_broker.publish_global("worker_status", {"status": "draining", "workers": draining})
    elif draining and serverless_stop and serverless_stop["triggered"] and force:
        sse_broker.publish_global("worker_status", {"status": "offline", "reason": "force_stopped"})

    resp_status = "draining"
    if serverless_stop is not None:
        if serverless_stop["triggered"] and (force or not draining):
            resp_status = "stopped"
        elif not draining:
            resp_status = "failed" if serverless_stop["status"] == "failed" else "offline"
    elif not draining:
        resp_status = "offline"

    resp: dict[str, Any] = {"status": resp_status, "workers": draining}
    if serverless_stop is not None:
        resp["serverless_stop"] = serverless_stop
    return resp
