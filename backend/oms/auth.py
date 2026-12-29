"""Authentication, trusted-proxy IP extraction, mandatory MFA wall, CSRF, RBAC, quotas, and anti-IDOR."""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, AsyncIterator

from fastapi import Depends, HTTPException, Request, Response, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from oms.audit import append_audit_event
from oms.config import Settings
from oms.models import (
    AudioSeed,
    Job,
    Session as DBSession,
    Track,
    TrackStem,
    UsageQuota,
    User,
    Workspace,
    new_uuid,
    utcnow,
)
from oms.security import (
    SlidingWindowRateLimiter,
    generate_opaque_token,
    hash_token,
    sanitize_untrusted_text,
    verify_hashed_token,
    verify_worker_bearer,
)
from oms.sse import SSEBroker
from oms.storage import StorageManager

SESSION_COOKIE_NAME = "oms_session"
CSRF_HEADER_NAME = "x-csrf-token"
_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


@dataclass(slots=True)
class AuthContext:
    user: User
    session: DBSession
    quota: UsageQuota


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def get_storage(request: Request) -> StorageManager:
    return request.app.state.storage


def get_sse_broker(request: Request) -> SSEBroker:
    return request.app.state.sse_broker


def get_rate_limiter(request: Request) -> SlidingWindowRateLimiter:
    return request.app.state.rate_limiter


def _parse_ip(value: str | None) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    if not value:
        return None
    cleaned = value.strip()
    if cleaned.startswith("[") and "]" in cleaned:
        cleaned = cleaned[1 : cleaned.index("]")]
    try:
        return ipaddress.ip_address(cleaned)
    except ValueError:
        return None


def _is_trusted_proxy(
    ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address | None,
    settings: Settings,
) -> bool:
    if ip_obj is None:
        return False
    for net in settings.parsed_trusted_proxy_networks():
        if ip_obj in net:
            return True
    return False


def get_client_ip(request: Request) -> str:
    """Resolve client IP safely: trust X-Real-IP / rightmost non-trusted X-Forwarded-For ONLY from trusted proxies."""
    peer_host = request.client.host if (request.client and request.client.host) else ""
    peer_ip = _parse_ip(peer_host)
    settings: Settings | None = getattr(request.app.state, "settings", None)

    if settings is not None and _is_trusted_proxy(peer_ip, settings):
        real_ip = _parse_ip(request.headers.get("x-real-ip"))
        if real_ip is not None:
            return str(real_ip)

        xff = request.headers.get("x-forwarded-for")
        if xff:
            hops = [part.strip() for part in xff.split(",") if part.strip()]
            # Walk from rightmost (closest to proxy) to leftmost, picking the first valid non-trusted hop.
            last_valid: ipaddress.IPv4Address | ipaddress.IPv6Address | None = None
            for hop in reversed(hops):
                hop_ip = _parse_ip(hop)
                if hop_ip is None:
                    continue
                last_valid = hop_ip
                if not _is_trusted_proxy(hop_ip, settings):
                    return str(hop_ip)
            if last_valid is not None:
                return str(last_valid)

    if peer_ip is not None:
        return str(peer_ip)
    return peer_host[:64] if peer_host else "unknown"


def get_correlation_id(request: Request) -> str | None:
    return getattr(request.state, "request_id", None)


async def get_db(request: Request) -> AsyncIterator[AsyncSession]:
    session_factory = request.app.state.session_factory
    async with session_factory() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise


def derive_session_csrf_token(session_id: str, token_hash: str, session_secret: str) -> str:
    """Derive a deterministic, session-bound CSRF token (rotates automatically whenever session rotates)."""
    digest = hmac.new(
        session_secret.encode("utf-8"),
        f"oms-csrf-v1:{session_id}:{token_hash}".encode("utf-8"),
        hashlib.sha256,
    ).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


async def ensure_user_defaults(db: AsyncSession, user: User, settings: Settings) -> tuple[UsageQuota, Workspace]:
    """Ensure every user has a `usage_quotas` row and at least one default `workspaces` row."""
    quota = await db.get(UsageQuota, user.id)
    if quota is None:
        quota = UsageQuota(
            user_id=user.id,
            daily_job_limit=settings.default_daily_job_limit,
            monthly_job_limit=settings.default_monthly_job_limit,
            max_batch_size=settings.default_max_batch_size,
            monthly_cu_budget=settings.default_monthly_cu_budget,
            monthly_gpu_minutes_budget=settings.default_monthly_gpu_minutes_budget,
            storage_quota_mb=settings.default_storage_quota_mb,
            can_use_covers=True,
            can_use_stems=True,
            can_use_batch=True,
        )
        db.add(quota)

    ws_stmt = (
        select(Workspace)
        .where(Workspace.owner_user_id == user.id)
        .order_by(Workspace.is_default.desc(), Workspace.created_at.asc())
        .limit(1)
    )
    ws = (await db.execute(ws_stmt)).scalar_one_or_none()
    if ws is None:
        ws = Workspace(
            owner_user_id=user.id,
            name="Workspace 01",
            description="Default studio workspace",
            is_default=True,
        )
        db.add(ws)
    await db.flush()
    return quota, ws


async def create_user_session(
    db: AsyncSession,
    *,
    user: User,
    settings: Settings,
    request: Request,
    mfa_verified: bool = False,
) -> tuple[DBSession, str, str]:
    """Create a revocable server-side session and return (session_row, raw_token, raw_csrf)."""
    session_id = new_uuid()
    raw_token = generate_opaque_token(32)
    token_digest = hash_token(raw_token)
    raw_csrf = derive_session_csrf_token(session_id, token_digest, settings.session_secret)
    now = utcnow()
    sess = DBSession(
        id=session_id,
        user_id=user.id,
        token_hash=token_digest,
        csrf_token_hash=hash_token(raw_csrf),
        mfa_verified=mfa_verified,
        ip_address=get_client_ip(request),
        user_agent=(request.headers.get("user-agent") or "")[:512],
        expires_at=now + timedelta(hours=settings.session_ttl_hours),
        created_at=now,
    )
    db.add(sess)
    await db.flush()
    return sess, raw_token, raw_csrf


async def rotate_user_session(
    db: AsyncSession,
    *,
    old_session: DBSession,
    user: User,
    settings: Settings,
    request: Request,
    response: Response,
    mfa_verified: bool = True,
) -> tuple[DBSession, str]:
    """Revoke the pre-elevation session and issue a brand-new session cookie + CSRF token."""
    old_session.revoked_at = utcnow()
    new_sess, raw_token, raw_csrf = await create_user_session(
        db,
        user=user,
        settings=settings,
        request=request,
        mfa_verified=mfa_verified,
    )
    set_session_cookie(response, raw_token, settings)
    return new_sess, raw_csrf


def set_session_cookie(response: Response, raw_token: str, settings: Settings) -> None:
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=raw_token,
        httponly=True,
        secure=settings.cookie_secure,
        samesite=settings.cookie_samesite,
        max_age=settings.session_ttl_hours * 3600,
        path="/",
    )


def clear_session_cookie(response: Response, settings: Settings) -> None:
    response.delete_cookie(
        key=SESSION_COOKIE_NAME,
        httponly=True,
        secure=settings.cookie_secure,
        samesite=settings.cookie_samesite,
        path="/",
    )


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


async def require_session(
    request: Request,
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> AuthContext:
    """Validate session cookie + active user + CSRF header on all mutating requests."""
    raw_token = request.cookies.get(SESSION_COOKIE_NAME)
    if not raw_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
        )

    token_digest = hash_token(raw_token)
    stmt = select(DBSession).where(DBSession.token_hash == token_digest)
    sess = (await db.execute(stmt)).scalar_one_or_none()
    now = utcnow()
    if sess is None or sess.revoked_at is not None or _as_utc(sess.expires_at) <= now:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session is invalid or expired",
        )

    user = await db.get(User, sess.user_id)
    if user is None or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Account is disabled or unavailable",
        )

    if request.method.upper() in _MUTATING_METHODS:
        presented_csrf = request.headers.get(CSRF_HEADER_NAME)
        if not presented_csrf or not verify_hashed_token(presented_csrf, sess.csrf_token_hash):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={"code": "CSRF_INVALID", "message": "Missing or invalid X-CSRF-Token header"},
            )

    quota, _ = await ensure_user_defaults(db, user, settings)
    request.state.user_id = user.id
    return AuthContext(user=user, session=sess, quota=quota)


async def require_user(ctx: AuthContext = Depends(require_session)) -> AuthContext:
    """Enforce mandatory TOTP MFA enrollment and session MFA verification before any studio route."""
    if ctx.user.mfa_required:
        if not ctx.user.mfa_enabled:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "code": "MFA_ENROLLMENT_REQUIRED",
                    "message": "Mandatory TOTP MFA enrollment is required before accessing studio routes",
                },
            )
        if not ctx.session.mfa_verified:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "code": "MFA_VERIFICATION_REQUIRED",
                    "message": "Complete MFA verification for this session first",
                },
            )
    if ctx.user.must_change_password:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "PASSWORD_CHANGE_REQUIRED",
                "message": "You must change your temporary password before accessing studio routes",
            },
        )
    return ctx


async def require_admin(ctx: AuthContext = Depends(require_user)) -> AuthContext:
    """Require an MFA-verified administrator session."""
    if ctx.user.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "ADMIN_REQUIRED", "message": "Administrator privileges required"},
        )
    return ctx


async def _extract_candidate_worker_id(request: Request) -> str | None:
    header_wid = (request.headers.get("x-worker-id") or "").strip()
    if header_wid:
        return header_wid
    query_wid = (request.query_params.get("worker_id") or "").strip()
    if query_wid:
        return query_wid
    content_type = (request.headers.get("content-type") or "").lower()
    if "application/json" in content_type:
        body = await request.body()
        if body:
            try:
                parsed = json.loads(body)
                if isinstance(parsed, dict) and isinstance(parsed.get("worker_id"), str):
                    wid = parsed["worker_id"].strip()
                    if wid:
                        return wid
            except Exception:
                return None
    return None


async def require_worker(
    request: Request,
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> str:
    """Authenticate worker endpoints via constant-time Bearer check and bind per-worker identity."""
    auth_header = request.headers.get("authorization")
    worker_tokens = settings.parsed_worker_tokens()

    # 1. Check global primary / rotation-next tokens first (unbound to a single worker_id).
    if verify_worker_bearer(
        auth_header,
        settings.worker_bearer_token,
        next_token=settings.worker_bearer_token_next,
    ):
        request.state.authenticated_worker_id = None
        return "authenticated_worker"

    # 2. Check per-worker bound tokens (`WORKER_TOKENS_JSON`).
    matched_wid: str | None = None
    if auth_header and worker_tokens:
        parts = auth_header.split(" ", 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            presented = parts[1].strip()
            if presented:
                presented_bytes = presented.encode("utf-8")
                for wid, tok in worker_tokens.items():
                    if hmac.compare_digest(presented_bytes, tok.encode("utf-8")):
                        matched_wid = wid

    candidate_wid = await _extract_candidate_worker_id(request) if worker_tokens else None
    if matched_wid is not None and (candidate_wid is None or candidate_wid == matched_wid):
        request.state.authenticated_worker_id = matched_wid
        return matched_wid

    metrics = getattr(request.app.state, "metrics", None)
    if metrics is not None:
        metrics.record_worker_auth_failure()
    safe_path = sanitize_untrusted_text(str(request.url.path), 128, single_line=True)
    await append_audit_event(
        db,
        action="worker.auth_failed",
        target_type="worker_api",
        target_id=safe_path,
        ip_address=get_client_ip(request),
        correlation_id=get_correlation_id(request),
        metadata={"path": safe_path},
    )
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or missing worker bearer token",
    )


def assert_owned(resource: Any, user: User, resource_label: str = "Resource") -> Any:
    """Anti-IDOR helper: return 404 whenever resource does not exist or belongs to another user."""
    if resource is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"{resource_label} not found")
    owner_id = getattr(resource, "owner_user_id", None)
    if owner_id != user.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"{resource_label} not found")
    return resource


# ---------------------------------------------------------------------------
# Quota & Feature-Toggle Enforcement
# ---------------------------------------------------------------------------


async def compute_user_disk_bytes(db: AsyncSession, user_id: str) -> int:
    track_sum = (
        await db.execute(
            select(func.coalesce(func.sum(Track.size_bytes), 0)).where(
                Track.owner_user_id == user_id, Track.status != "deleted"
            )
        )
    ).scalar_one()
    stem_sum = (
        await db.execute(
            select(func.coalesce(func.sum(TrackStem.size_bytes), 0)).where(
                TrackStem.owner_user_id == user_id
            )
        )
    ).scalar_one()
    seed_sum = (
        await db.execute(
            select(func.coalesce(func.sum(AudioSeed.size_bytes), 0)).where(
                AudioSeed.owner_user_id == user_id
            )
        )
    ).scalar_one()
    return int(track_sum) + int(stem_sum) + int(seed_sum)


async def enforce_storage_quota(
    db: AsyncSession,
    *,
    user: User,
    quota: UsageQuota,
    incoming_bytes: int,
) -> None:
    used_bytes = await compute_user_disk_bytes(db, user.id)
    limit_bytes = quota.storage_quota_mb * 1024 * 1024
    if used_bytes + incoming_bytes > limit_bytes:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={
                "code": "STORAGE_QUOTA_EXCEEDED",
                "message": "Storage quota exceeded",
                "used_bytes": used_bytes,
                "limit_bytes": limit_bytes,
            },
        )


async def enforce_job_quotas(
    db: AsyncSession,
    *,
    user: User,
    quota: UsageQuota,
    job_types: list[str],
    requested_count: int,
    is_bulk_batch: bool = False,
) -> None:
    """Enforce feature flags, max_batch_size, daily/monthly job limits, CU budget, and disk quota."""
    if is_bulk_batch and not quota.can_use_batch:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "FEATURE_DISABLED", "message": "Batch queue feature is disabled for your account"},
        )
    if not is_bulk_batch and requested_count > quota.max_batch_size:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "code": "BATCH_SIZE_EXCEEDED",
                "message": f"Requested batch_size {requested_count} exceeds account cap {quota.max_batch_size}",
            },
        )
    if "cover" in job_types and not quota.can_use_covers:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "FEATURE_DISABLED", "message": "Audio cover generation is disabled for your account"},
        )
    if "stem_split" in job_types and not quota.can_use_stems:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "FEATURE_DISABLED", "message": "Stem splitting is disabled for your account"},
        )

    now = utcnow()
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

    daily_used = int(
        (
            await db.execute(
                select(func.count(Job.id)).where(
                    Job.owner_user_id == user.id,
                    Job.created_at >= day_start,
                    Job.status != "cancelled",
                )
            )
        ).scalar_one()
    )
    if daily_used + requested_count > quota.daily_job_limit:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={
                "code": "DAILY_JOB_LIMIT_EXCEEDED",
                "message": "Daily job quota exceeded",
                "used": daily_used,
                "limit": quota.daily_job_limit,
                "remaining": max(0, quota.daily_job_limit - daily_used),
            },
        )

    monthly_used = int(
        (
            await db.execute(
                select(func.count(Job.id)).where(
                    Job.owner_user_id == user.id,
                    Job.created_at >= month_start,
                    Job.status != "cancelled",
                )
            )
        ).scalar_one()
    )
    if monthly_used + requested_count > quota.monthly_job_limit:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={
                "code": "MONTHLY_JOB_LIMIT_EXCEEDED",
                "message": "Monthly job quota exceeded",
                "used": monthly_used,
                "limit": quota.monthly_job_limit,
                "remaining": max(0, quota.monthly_job_limit - monthly_used),
            },
        )

    monthly_cu = float(
        (
            await db.execute(
                select(func.coalesce(func.sum(Job.estimated_cu), 0.0)).where(
                    Job.owner_user_id == user.id,
                    Job.created_at >= month_start,
                )
            )
        ).scalar_one()
    )
    if quota.monthly_cu_budget > 0 and monthly_cu >= quota.monthly_cu_budget:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={
                "code": "MONTHLY_CU_BUDGET_EXCEEDED",
                "message": "Monthly estimated Compute Unit budget exceeded",
                "used_cu": round(monthly_cu, 4),
                "budget_cu": quota.monthly_cu_budget,
            },
        )

    await enforce_storage_quota(db, user=user, quota=quota, incoming_bytes=0)


async def evaluate_claim_eligibility(
    db: AsyncSession,
    *,
    user: User | None,
    quota: UsageQuota | None,
    job_type: str,
    min_projected_cu: float = 0.05,
) -> tuple[bool, str | None]:
    """Re-verify user active state, feature flag, CU budget (+ projected CU), and storage quota before worker claim."""
    if user is None or not user.is_active:
        return False, "USER_DISABLED"
    if quota is None:
        return True, None
    if job_type == "cover" and not quota.can_use_covers:
        return False, "FEATURE_DISABLED"
    if job_type == "stem_split" and not quota.can_use_stems:
        return False, "FEATURE_DISABLED"

    now = utcnow()
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    monthly_cu = float(
        (
            await db.execute(
                select(func.coalesce(func.sum(Job.estimated_cu), 0.0)).where(
                    Job.owner_user_id == user.id,
                    Job.created_at >= month_start,
                )
            )
        ).scalar_one()
    )
    if quota.monthly_cu_budget > 0 and (monthly_cu + min_projected_cu) > quota.monthly_cu_budget:
        return False, "MONTHLY_CU_BUDGET_EXCEEDED"

    used_bytes = await compute_user_disk_bytes(db, user.id)
    limit_bytes = quota.storage_quota_mb * 1024 * 1024
    if used_bytes >= limit_bytes:
        return False, "STORAGE_QUOTA_EXCEEDED"

    return True, None
