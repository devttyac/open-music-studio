"""Authentication, mandatory RFC 6238 TOTP MFA, session rotation, recovery codes, and session routes."""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy import delete, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from oms.audit import append_audit_event
from oms.auth import (
    AuthContext,
    clear_session_cookie,
    create_user_session,
    derive_session_csrf_token,
    ensure_user_defaults,
    get_client_ip,
    get_correlation_id,
    get_db,
    get_rate_limiter,
    get_settings,
    require_session,
    require_user,
    rotate_user_session,
    set_session_cookie,
)
from oms.config import Settings
from oms.models import MFARecoveryCode, Session as DBSession, User, UserMFA, utcnow
from oms.schemas import (
    LoginRequest,
    LoginResponse,
    MFARecoveryRequest,
    MFARotateConfirmRequest,
    MFARotateStartRequest,
    MFASetupResponse,
    MFAVerifyRequest,
    MFAVerifyResponse,
    PasswordChangeRequest,
    PasswordChangeResponse,
    QuotaOut,
    RegenerateRecoveryCodesRequest,
    RegenerateRecoveryCodesResponse,
    UserProfileOut,
)
from oms.security import (
    SlidingWindowRateLimiter,
    build_totp_uri,
    decrypt_totp_secret,
    encrypt_totp_secret,
    generate_recovery_codes,
    generate_totp_secret,
    hash_password,
    hash_recovery_code,
    validate_password_policy,
    verify_dummy_password,
    verify_password,
    verify_recovery_code,
    verify_totp_code,
)

router = APIRouter(prefix="/api/auth", tags=["auth"])

_MFA_ROTATE_TTL_SECONDS = 900


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _pseudonymize_email(email: str) -> str:
    digest = hashlib.sha256(email.strip().lower().encode("utf-8")).hexdigest()[:24]
    return f"email_sha256:{digest}"


def _record_auth_failure(request: Request, reason: str) -> None:
    metrics = getattr(request.app.state, "metrics", None)
    if metrics is not None:
        metrics.record_auth_failure(reason)


def _enforce_rate_limit(
    limiter: SlidingWindowRateLimiter,
    key: str,
    request: Request,
    reason: str,
    *,
    max_attempts: int | None = None,
) -> None:
    limited, retry_after = limiter.is_limited(key, max_attempts=max_attempts)
    if limited:
        _record_auth_failure(request, reason)
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={
                "code": "RATE_LIMITED",
                "message": "Too many authentication attempts; try again later",
                "retry_after_seconds": retry_after,
            },
            headers={"Retry-After": str(retry_after)},
        )


async def _consume_totp_step(db: AsyncSession, user_id: str, step: int) -> bool:
    """Atomically advance last_used_step to prevent concurrent TOTP replay races."""
    res = await db.execute(
        update(UserMFA)
        .where(
            UserMFA.user_id == user_id,
            or_(UserMFA.last_used_step.is_(None), UserMFA.last_used_step < step),
        )
        .values(last_used_step=step)
    )
    return bool(res.rowcount == 1)


@router.post("/login", response_model=LoginResponse)
async def login(
    payload: LoginRequest,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
    limiter: SlidingWindowRateLimiter = Depends(get_rate_limiter),
) -> LoginResponse:
    ip = get_client_ip(request)
    corr_id = get_correlation_id(request)
    email_hash_prefix = hashlib.sha256(payload.email.encode("utf-8")).hexdigest()[:16]
    ip_key = f"login:ip:{ip}"
    ip_acct_key = f"login:ip_acct:{ip}:{email_hash_prefix}"

    # Rate-limit on IP (higher shared-NAT threshold) and (IP, email_hash) — never unauthenticated global email DoS.
    ip_limit = max(settings.account_lockout_max_attempts, settings.rate_limit_max_attempts * 5)
    _enforce_rate_limit(limiter, ip_key, request, "login_rate_limited", max_attempts=ip_limit)
    _enforce_rate_limit(limiter, ip_acct_key, request, "login_rate_limited")

    user = (await db.execute(select(User).where(User.email == payload.email))).scalar_one_or_none()
    now = utcnow()

    # Constant-time credential verification before checking account lock state (prevents enumeration).
    if user is None:
        verify_dummy_password(payload.password)
        password_ok = False
    else:
        password_ok = verify_password(payload.password, user.password_hash)

    is_locked = (
        user is not None
        and user.locked_until is not None
        and _as_utc(user.locked_until) > now
    )

    if user is None or not user.is_active or not password_ok or is_locked:
        limiter.record_failure(ip_key)
        attempts = limiter.record_failure(ip_acct_key)
        if user is not None and not is_locked:
            user.failed_login_count += 1
            if user.failed_login_count >= settings.account_lockout_max_attempts:
                user.locked_until = now + timedelta(seconds=settings.rate_limit_window_seconds)
        reason = "account_locked" if (password_ok and is_locked) else "invalid_credentials"
        _record_auth_failure(request, reason)
        await append_audit_event(
            db,
            action="auth.login_failed",
            actor_user_id=user.id if user else None,
            target_type="user",
            target_id=_pseudonymize_email(payload.email),
            ip_address=ip,
            correlation_id=corr_id,
            metadata={"attempt_count": attempts},
        )
        # Never expose ACCOUNT_LOCKED before credentials match; uniform 401 on invalid creds/unknown/disabled.
        if password_ok and is_locked and user is not None and user.locked_until is not None:
            remaining = max(1, int((_as_utc(user.locked_until) - now).total_seconds()))
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail={
                    "code": "RATE_LIMITED",
                    "message": "Too many authentication attempts; try again later",
                    "retry_after_seconds": remaining,
                },
                headers={"Retry-After": str(remaining)},
            )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password",
        )

    limiter.reset(ip_acct_key)
    user.failed_login_count = 0
    user.locked_until = None
    await ensure_user_defaults(db, user, settings)

    # Pre-MFA session until TOTP or recovery code is verified (unless mfa_required=False).
    sess, raw_token, raw_csrf = await create_user_session(
        db,
        user=user,
        settings=settings,
        request=request,
        mfa_verified=not user.mfa_required,
    )
    set_session_cookie(response, raw_token, settings)

    await append_audit_event(
        db,
        action="auth.login_password_ok",
        actor_user_id=user.id,
        target_type="session",
        target_id=sess.id,
        ip_address=ip,
        correlation_id=corr_id,
        metadata={"mfa_enrolled": user.mfa_enabled},
    )

    return LoginResponse(
        user_id=user.id,
        email=user.email,
        display_name=user.display_name,
        role=user.role,
        mfa_enrolled=user.mfa_enabled,
        mfa_verified=sess.mfa_verified,
        must_change_password=user.must_change_password,
        csrf_token=raw_csrf,
    )


@router.post("/logout")
async def logout(
    request: Request,
    response: Response,
    ctx: AuthContext = Depends(require_session),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, str]:
    ctx.session.revoked_at = utcnow()
    clear_session_cookie(response, settings)
    await append_audit_event(
        db,
        action="auth.logout",
        actor_user_id=ctx.user.id,
        target_type="session",
        target_id=ctx.session.id,
        ip_address=get_client_ip(request),
        correlation_id=get_correlation_id(request),
    )
    return {"status": "logged_out"}


@router.get("/me", response_model=UserProfileOut)
async def get_me(
    ctx: AuthContext = Depends(require_session),
    settings: Settings = Depends(get_settings),
) -> UserProfileOut:
    # Return session-bound CSRF token so authenticated browsers with cleared sessionStorage recover cleanly.
    csrf_token = derive_session_csrf_token(
        ctx.session.id, ctx.session.token_hash, settings.session_secret
    )
    return UserProfileOut(
        id=ctx.user.id,
        email=ctx.user.email,
        display_name=ctx.user.display_name,
        role=ctx.user.role,
        is_active=ctx.user.is_active,
        mfa_enabled=ctx.user.mfa_enabled,
        mfa_verified=ctx.session.mfa_verified,
        must_change_password=ctx.user.must_change_password,
        csrf_token=csrf_token,
        quota=QuotaOut.model_validate(ctx.quota),
    )


async def _do_mfa_setup(
    request: Request,
    ctx: AuthContext,
    db: AsyncSession,
    settings: Settings,
) -> MFASetupResponse:
    if ctx.user.mfa_enabled:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="MFA is already enrolled for this user",
        )

    secret = generate_totp_secret()
    enc_secret = encrypt_totp_secret(
        secret,
        settings.session_secret,
        mfa_encryption_key=settings.mfa_encryption_key,
        mfa_encryption_key_previous=settings.mfa_encryption_key_previous,
    )
    existing = await db.get(UserMFA, ctx.user.id)
    if existing is None:
        db.add(UserMFA(user_id=ctx.user.id, totp_secret_enc=enc_secret))
    else:
        existing.totp_secret_enc = enc_secret
        existing.verified_at = None
        existing.last_used_step = None

    await append_audit_event(
        db,
        action="auth.mfa_setup_initiated",
        actor_user_id=ctx.user.id,
        target_type="user",
        target_id=ctx.user.id,
        ip_address=get_client_ip(request),
        correlation_id=get_correlation_id(request),
    )

    return MFASetupResponse(
        otpauth_uri=build_totp_uri(secret, ctx.user.email, settings.mfa_issuer),
        secret_manual=secret,
        issuer=settings.mfa_issuer,
        account_name=ctx.user.email,
    )


@router.post("/mfa/setup", response_model=MFASetupResponse)
async def mfa_setup(
    request: Request,
    ctx: AuthContext = Depends(require_session),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> MFASetupResponse:
    return await _do_mfa_setup(request, ctx, db, settings)


@router.post("/mfa/enroll", response_model=MFASetupResponse)
async def mfa_enroll_alias(
    request: Request,
    ctx: AuthContext = Depends(require_session),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> MFASetupResponse:
    return await _do_mfa_setup(request, ctx, db, settings)


async def _issue_fresh_recovery_codes(db: AsyncSession, user_id: str) -> list[str]:
    await db.execute(delete(MFARecoveryCode).where(MFARecoveryCode.user_id == user_id))
    codes = generate_recovery_codes(10)
    for code in codes:
        db.add(MFARecoveryCode(user_id=user_id, code_hash=hash_recovery_code(code)))
    await db.flush()
    return codes


async def _verify_and_complete_enrollment(
    payload: MFAVerifyRequest,
    request: Request,
    response: Response,
    ctx: AuthContext,
    db: AsyncSession,
    settings: Settings,
    limiter: SlidingWindowRateLimiter,
) -> MFAVerifyResponse:
    ip = get_client_ip(request)
    corr_id = get_correlation_id(request)
    rate_key = f"mfa:user:{ctx.user.id}"
    _enforce_rate_limit(limiter, rate_key, request, "mfa_rate_limited")

    if ctx.user.mfa_enabled:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="MFA is already enrolled")
    if not payload.code:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="A 6-digit TOTP code is required to complete MFA enrollment",
        )

    mfa_row = await db.get(UserMFA, ctx.user.id)
    if mfa_row is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Call /api/auth/mfa/setup first before verifying enrollment",
        )

    secret = decrypt_totp_secret(
        mfa_row.totp_secret_enc,
        settings.session_secret,
        mfa_encryption_key=settings.mfa_encryption_key,
        mfa_encryption_key_previous=settings.mfa_encryption_key_previous,
    )
    ok, step = verify_totp_code(secret, payload.code, last_used_step=mfa_row.last_used_step, valid_window=1)
    if not ok:
        limiter.record_failure(rate_key)
        _record_auth_failure(request, "mfa_enroll_invalid")
        await append_audit_event(
            db,
            action="auth.mfa_enroll_failed",
            actor_user_id=ctx.user.id,
            target_type="user",
            target_id=ctx.user.id,
            ip_address=ip,
            correlation_id=corr_id,
        )
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid TOTP verification code")

    limiter.reset(rate_key)
    now = utcnow()
    mfa_row.verified_at = now
    mfa_row.last_used_step = step
    ctx.user.mfa_enrolled_at = now

    # Rotate session token + CSRF token on MFA privilege elevation (prevents session fixation).
    new_sess, new_csrf = await rotate_user_session(
        db,
        old_session=ctx.session,
        user=ctx.user,
        settings=settings,
        request=request,
        response=response,
        mfa_verified=True,
    )
    recovery_codes = await _issue_fresh_recovery_codes(db, ctx.user.id)

    await append_audit_event(
        db,
        action="auth.mfa_enrolled",
        actor_user_id=ctx.user.id,
        target_type="session",
        target_id=new_sess.id,
        ip_address=ip,
        correlation_id=corr_id,
        metadata={"recovery_codes_issued": len(recovery_codes)},
    )

    return MFAVerifyResponse(
        mfa_verified=True,
        mfa_enrolled=True,
        csrf_token=new_csrf,
        recovery_codes=recovery_codes,
        remaining_recovery_codes=len(recovery_codes),
    )


@router.post("/mfa/verify-enroll", response_model=MFAVerifyResponse)
async def mfa_verify_enroll(
    payload: MFAVerifyRequest,
    request: Request,
    response: Response,
    ctx: AuthContext = Depends(require_session),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
    limiter: SlidingWindowRateLimiter = Depends(get_rate_limiter),
) -> MFAVerifyResponse:
    return await _verify_and_complete_enrollment(payload, request, response, ctx, db, settings, limiter)


async def _consume_recovery_code(
    raw_code: str,
    request: Request,
    response: Response,
    ctx: AuthContext,
    db: AsyncSession,
    settings: Settings,
    limiter: SlidingWindowRateLimiter,
) -> MFAVerifyResponse:
    ip = get_client_ip(request)
    corr_id = get_correlation_id(request)
    rate_key = f"mfa:user:{ctx.user.id}"
    _enforce_rate_limit(limiter, rate_key, request, "mfa_rate_limited")

    if not ctx.user.mfa_enabled:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "MFA_ENROLLMENT_REQUIRED", "message": "Enroll MFA before using recovery codes"},
        )

    rows = (
        await db.execute(
            select(MFARecoveryCode).where(
                MFARecoveryCode.user_id == ctx.user.id,
                MFARecoveryCode.used_at.is_(None),
            )
        )
    ).scalars().all()

    matched: MFARecoveryCode | None = None
    for row in rows:
        if verify_recovery_code(raw_code, row.code_hash):
            matched = row
            break

    if matched is None:
        limiter.record_failure(rate_key)
        _record_auth_failure(request, "mfa_recovery_invalid")
        await append_audit_event(
            db,
            action="auth.mfa_recovery_failed",
            actor_user_id=ctx.user.id,
            target_type="user",
            target_id=ctx.user.id,
            ip_address=ip,
            correlation_id=corr_id,
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or already-used recovery code",
        )

    upd = await db.execute(
        update(MFARecoveryCode)
        .where(
            MFARecoveryCode.id == matched.id,
            MFARecoveryCode.used_at.is_(None),
        )
        .values(used_at=utcnow())
    )
    if upd.rowcount != 1:
        user_id = ctx.user.id
        await db.rollback()
        limiter.record_failure(rate_key)
        _record_auth_failure(request, "mfa_recovery_invalid")
        await append_audit_event(
            db,
            action="auth.mfa_recovery_failed",
            actor_user_id=user_id,
            target_type="user",
            target_id=user_id,
            ip_address=ip,
            correlation_id=corr_id,
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or already-used recovery code",
        )
    limiter.reset(rate_key)
    new_sess, new_csrf = await rotate_user_session(
        db,
        old_session=ctx.session,
        user=ctx.user,
        settings=settings,
        request=request,
        response=response,
        mfa_verified=True,
    )
    remaining = max(0, len(rows) - 1)
    warning = (
        "Fewer than 3 recovery codes remain; regenerate your recovery codes soon."
        if remaining < 3
        else None
    )

    await append_audit_event(
        db,
        action="auth.mfa_recovery_used",
        actor_user_id=ctx.user.id,
        target_type="session",
        target_id=new_sess.id,
        ip_address=ip,
        correlation_id=corr_id,
        metadata={"remaining_recovery_codes": remaining},
    )

    return MFAVerifyResponse(
        mfa_verified=True,
        mfa_enrolled=True,
        csrf_token=new_csrf,
        remaining_recovery_codes=remaining,
        warning=warning,
    )


@router.post("/mfa/verify", response_model=MFAVerifyResponse)
async def mfa_verify(
    payload: MFAVerifyRequest,
    request: Request,
    response: Response,
    ctx: AuthContext = Depends(require_session),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
    limiter: SlidingWindowRateLimiter = Depends(get_rate_limiter),
) -> MFAVerifyResponse:
    if not ctx.user.mfa_enabled:
        return await _verify_and_complete_enrollment(payload, request, response, ctx, db, settings, limiter)

    if payload.recovery_code:
        return await _consume_recovery_code(
            payload.recovery_code, request, response, ctx, db, settings, limiter
        )

    ip = get_client_ip(request)
    corr_id = get_correlation_id(request)
    rate_key = f"mfa:user:{ctx.user.id}"
    _enforce_rate_limit(limiter, rate_key, request, "mfa_rate_limited")

    mfa_row = await db.get(UserMFA, ctx.user.id)
    if mfa_row is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="MFA state not found")

    secret = decrypt_totp_secret(
        mfa_row.totp_secret_enc,
        settings.session_secret,
        mfa_encryption_key=settings.mfa_encryption_key,
        mfa_encryption_key_previous=settings.mfa_encryption_key_previous,
    )
    ok, step = verify_totp_code(
        secret,
        payload.code or "",
        last_used_step=mfa_row.last_used_step,
        valid_window=1,
    )
    if not ok or step is None or not await _consume_totp_step(db, ctx.user.id, step):
        user_id = ctx.user.id
        await db.rollback()
        limiter.record_failure(rate_key)
        _record_auth_failure(request, "mfa_totp_invalid")
        await append_audit_event(
            db,
            action="auth.mfa_verify_failed",
            actor_user_id=user_id,
            target_type="user",
            target_id=user_id,
            ip_address=ip,
            correlation_id=corr_id,
        )
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or replayed TOTP code")

    limiter.reset(rate_key)
    new_sess, new_csrf = await rotate_user_session(
        db,
        old_session=ctx.session,
        user=ctx.user,
        settings=settings,
        request=request,
        response=response,
        mfa_verified=True,
    )

    await append_audit_event(
        db,
        action="auth.mfa_verified",
        actor_user_id=ctx.user.id,
        target_type="session",
        target_id=new_sess.id,
        ip_address=ip,
        correlation_id=corr_id,
    )

    return MFAVerifyResponse(mfa_verified=True, mfa_enrolled=True, csrf_token=new_csrf)


@router.post("/mfa/recovery", response_model=MFAVerifyResponse)
async def mfa_recovery_login(
    payload: MFARecoveryRequest,
    request: Request,
    response: Response,
    ctx: AuthContext = Depends(require_session),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
    limiter: SlidingWindowRateLimiter = Depends(get_rate_limiter),
) -> MFAVerifyResponse:
    return await _consume_recovery_code(
        payload.recovery_code, request, response, ctx, db, settings, limiter
    )


@router.post("/mfa/recovery-codes/regenerate", response_model=RegenerateRecoveryCodesResponse)
async def regenerate_recovery_codes(
    payload: RegenerateRecoveryCodesRequest,
    request: Request,
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
    limiter: SlidingWindowRateLimiter = Depends(get_rate_limiter),
) -> RegenerateRecoveryCodesResponse:
    ip = get_client_ip(request)
    corr_id = get_correlation_id(request)
    rate_key = f"mfa:regen:{ctx.user.id}"
    _enforce_rate_limit(limiter, rate_key, request, "mfa_regen_rate_limited")

    if not verify_password(payload.password, ctx.user.password_hash):
        limiter.record_failure(rate_key)
        _record_auth_failure(request, "mfa_regen_invalid_password")
        await append_audit_event(
            db,
            action="auth.mfa_regen_failed",
            actor_user_id=ctx.user.id,
            target_type="user",
            target_id=ctx.user.id,
            ip_address=ip,
            correlation_id=corr_id,
            metadata={"reason": "invalid_password"},
        )
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid password")

    mfa_row = await db.get(UserMFA, ctx.user.id)
    if mfa_row is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="MFA is not configured")

    secret = decrypt_totp_secret(
        mfa_row.totp_secret_enc,
        settings.session_secret,
        mfa_encryption_key=settings.mfa_encryption_key,
        mfa_encryption_key_previous=settings.mfa_encryption_key_previous,
    )
    ok, step = verify_totp_code(
        secret,
        payload.totp_code,
        last_used_step=mfa_row.last_used_step,
        valid_window=1,
    )
    if not ok or step is None or not await _consume_totp_step(db, ctx.user.id, step):
        user_id = ctx.user.id
        await db.rollback()
        limiter.record_failure(rate_key)
        _record_auth_failure(request, "mfa_regen_invalid_totp")
        await append_audit_event(
            db,
            action="auth.mfa_regen_failed",
            actor_user_id=user_id,
            target_type="user",
            target_id=user_id,
            ip_address=ip,
            correlation_id=corr_id,
            metadata={"reason": "invalid_totp"},
        )
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or replayed TOTP code")

    limiter.reset(rate_key)
    codes = await _issue_fresh_recovery_codes(db, ctx.user.id)

    await append_audit_event(
        db,
        action="auth.mfa_recovery_regenerated",
        actor_user_id=ctx.user.id,
        target_type="user",
        target_id=ctx.user.id,
        ip_address=ip,
        correlation_id=corr_id,
        metadata={"recovery_codes_issued": len(codes)},
    )
    return RegenerateRecoveryCodesResponse(recovery_codes=codes)


async def _revoke_other_user_sessions(db: AsyncSession, user_id: str, keep_session_id: str) -> None:
    await db.execute(
        update(DBSession)
        .where(
            DBSession.user_id == user_id,
            DBSession.id != keep_session_id,
            DBSession.revoked_at.is_(None),
        )
        .values(revoked_at=utcnow())
    )


@router.post("/password/change", response_model=PasswordChangeResponse)
async def change_password(
    payload: PasswordChangeRequest,
    request: Request,
    response: Response,
    ctx: AuthContext = Depends(require_session),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
    limiter: SlidingWindowRateLimiter = Depends(get_rate_limiter),
) -> PasswordChangeResponse:
    ip = get_client_ip(request)
    corr_id = get_correlation_id(request)
    rate_key = f"pwchange:user:{ctx.user.id}"
    _enforce_rate_limit(limiter, rate_key, request, "pwchange_rate_limited")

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

    if not verify_password(payload.current_password, ctx.user.password_hash):
        limiter.record_failure(rate_key)
        _record_auth_failure(request, "pwchange_invalid_password")
        await append_audit_event(
            db,
            action="auth.password_change_failed",
            actor_user_id=ctx.user.id,
            target_type="user",
            target_id=ctx.user.id,
            ip_address=ip,
            correlation_id=corr_id,
            metadata={"reason": "invalid_password"},
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid current password",
        )

    forced = bool(ctx.user.must_change_password)
    if not forced:
        if not payload.totp_code:
            limiter.record_failure(rate_key)
            _record_auth_failure(request, "pwchange_missing_totp")
            await append_audit_event(
                db,
                action="auth.password_change_failed",
                actor_user_id=ctx.user.id,
                target_type="user",
                target_id=ctx.user.id,
                ip_address=ip,
                correlation_id=corr_id,
                metadata={"reason": "missing_totp"},
            )
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="TOTP code is required to change your password",
            )
        mfa_row = await db.get(UserMFA, ctx.user.id)
        if mfa_row is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="MFA is not configured",
            )
        secret = decrypt_totp_secret(
            mfa_row.totp_secret_enc,
            settings.session_secret,
            mfa_encryption_key=settings.mfa_encryption_key,
            mfa_encryption_key_previous=settings.mfa_encryption_key_previous,
        )
        ok, step = verify_totp_code(
            secret,
            payload.totp_code,
            last_used_step=mfa_row.last_used_step,
            valid_window=1,
        )
        if not ok or step is None or not await _consume_totp_step(db, ctx.user.id, step):
            user_id = ctx.user.id
            await db.rollback()
            limiter.record_failure(rate_key)
            _record_auth_failure(request, "pwchange_invalid_totp")
            await append_audit_event(
                db,
                action="auth.password_change_failed",
                actor_user_id=user_id,
                target_type="user",
                target_id=user_id,
                ip_address=ip,
                correlation_id=corr_id,
                metadata={"reason": "invalid_totp"},
            )
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or replayed TOTP code",
            )

    try:
        validate_password_policy(payload.new_password)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc

    if verify_password(payload.new_password, ctx.user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="New password must differ from current password",
        )

    ctx.user.password_hash = hash_password(payload.new_password)
    ctx.user.must_change_password = False
    await db.execute(
        update(UserMFA)
        .where(UserMFA.user_id == ctx.user.id)
        .values(pending_totp_secret_enc=None, pending_created_at=None)
    )
    limiter.reset(rate_key)

    await _revoke_other_user_sessions(db, ctx.user.id, ctx.session.id)
    new_sess, new_csrf = await rotate_user_session(
        db,
        old_session=ctx.session,
        user=ctx.user,
        settings=settings,
        request=request,
        response=response,
        mfa_verified=ctx.session.mfa_verified,
    )

    await append_audit_event(
        db,
        action="auth.password_changed",
        actor_user_id=ctx.user.id,
        target_type="session",
        target_id=new_sess.id,
        ip_address=ip,
        correlation_id=corr_id,
        metadata={"forced": forced},
    )
    return PasswordChangeResponse(password_changed=True, csrf_token=new_csrf)


@router.post("/mfa/rotate/start", response_model=MFASetupResponse)
async def mfa_rotate_start(
    payload: MFARotateStartRequest,
    request: Request,
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
    limiter: SlidingWindowRateLimiter = Depends(get_rate_limiter),
) -> MFASetupResponse:
    ip = get_client_ip(request)
    corr_id = get_correlation_id(request)
    rate_key = f"mfa:rotate:{ctx.user.id}"
    _enforce_rate_limit(limiter, rate_key, request, "mfa_rotate_rate_limited")

    if not verify_password(payload.password, ctx.user.password_hash):
        limiter.record_failure(rate_key)
        _record_auth_failure(request, "mfa_rotate_invalid_password")
        await append_audit_event(
            db,
            action="auth.mfa_rotate_start_failed",
            actor_user_id=ctx.user.id,
            target_type="user",
            target_id=ctx.user.id,
            ip_address=ip,
            correlation_id=corr_id,
            metadata={"reason": "invalid_password"},
        )
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid password")

    mfa_row = await db.get(UserMFA, ctx.user.id)
    if mfa_row is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="MFA is not configured")

    active_secret = decrypt_totp_secret(
        mfa_row.totp_secret_enc,
        settings.session_secret,
        mfa_encryption_key=settings.mfa_encryption_key,
        mfa_encryption_key_previous=settings.mfa_encryption_key_previous,
    )
    ok, step = verify_totp_code(
        active_secret,
        payload.totp_code,
        last_used_step=mfa_row.last_used_step,
        valid_window=1,
    )
    new_secret = generate_totp_secret()
    pending_enc = encrypt_totp_secret(
        new_secret,
        settings.session_secret,
        mfa_encryption_key=settings.mfa_encryption_key,
        mfa_encryption_key_previous=settings.mfa_encryption_key_previous,
    )
    now = utcnow()
    if ok and step is not None:
        upd = await db.execute(
            update(UserMFA)
            .where(
                UserMFA.user_id == ctx.user.id,
                or_(UserMFA.last_used_step.is_(None), UserMFA.last_used_step < step),
            )
            .values(
                last_used_step=step,
                pending_totp_secret_enc=pending_enc,
                pending_created_at=now,
                updated_at=now,
            )
        )
        consumed = upd.rowcount == 1
    else:
        consumed = False

    if not consumed:
        user_id = ctx.user.id
        await db.rollback()
        limiter.record_failure(rate_key)
        _record_auth_failure(request, "mfa_rotate_invalid_totp")
        await append_audit_event(
            db,
            action="auth.mfa_rotate_start_failed",
            actor_user_id=user_id,
            target_type="user",
            target_id=user_id,
            ip_address=ip,
            correlation_id=corr_id,
            metadata={"reason": "invalid_totp"},
        )
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or replayed TOTP code")

    limiter.reset(rate_key)

    await append_audit_event(
        db,
        action="auth.mfa_rotate_started",
        actor_user_id=ctx.user.id,
        target_type="user",
        target_id=ctx.user.id,
        ip_address=ip,
        correlation_id=corr_id,
    )

    return MFASetupResponse(
        otpauth_uri=build_totp_uri(new_secret, ctx.user.email, settings.mfa_issuer),
        secret_manual=new_secret,
        issuer=settings.mfa_issuer,
        account_name=ctx.user.email,
    )


@router.post("/mfa/rotate/confirm", response_model=MFAVerifyResponse)
async def mfa_rotate_confirm(
    payload: MFARotateConfirmRequest,
    request: Request,
    response: Response,
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
    limiter: SlidingWindowRateLimiter = Depends(get_rate_limiter),
) -> MFAVerifyResponse:
    ip = get_client_ip(request)
    corr_id = get_correlation_id(request)
    rate_key = f"mfa:rotate:{ctx.user.id}"
    _enforce_rate_limit(limiter, rate_key, request, "mfa_rotate_rate_limited")

    mfa_row = await db.get(UserMFA, ctx.user.id)
    if (
        mfa_row is None
        or not mfa_row.pending_totp_secret_enc
        or mfa_row.pending_created_at is None
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No pending MFA rotation; call /api/auth/mfa/rotate/start first",
        )

    now = utcnow()
    elapsed = (now - _as_utc(mfa_row.pending_created_at)).total_seconds()
    if elapsed > _MFA_ROTATE_TTL_SECONDS:
        mfa_row.pending_totp_secret_enc = None
        mfa_row.pending_created_at = None
        await db.commit()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Pending MFA rotation expired; start again",
        )

    expected_pending = mfa_row.pending_totp_secret_enc
    pending_secret = decrypt_totp_secret(
        expected_pending,
        settings.session_secret,
        mfa_encryption_key=settings.mfa_encryption_key,
        mfa_encryption_key_previous=settings.mfa_encryption_key_previous,
    )
    ok, step = verify_totp_code(
        pending_secret,
        payload.new_totp_code,
        last_used_step=None,
        valid_window=1,
    )
    if not ok or step is None:
        limiter.record_failure(rate_key)
        _record_auth_failure(request, "mfa_rotate_confirm_invalid")
        await append_audit_event(
            db,
            action="auth.mfa_rotate_confirm_failed",
            actor_user_id=ctx.user.id,
            target_type="user",
            target_id=ctx.user.id,
            ip_address=ip,
            correlation_id=corr_id,
            metadata={"reason": "invalid_new_totp"},
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid verification code for new authenticator",
        )

    promote = await db.execute(
        update(UserMFA)
        .where(
            UserMFA.user_id == ctx.user.id,
            UserMFA.pending_totp_secret_enc == expected_pending,
        )
        .values(
            totp_secret_enc=expected_pending,
            pending_totp_secret_enc=None,
            pending_created_at=None,
            verified_at=now,
            last_used_step=step,
            updated_at=now,
        )
    )
    if promote.rowcount != 1:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Pending MFA rotation was already consumed or superseded",
        )
    ctx.user.mfa_enrolled_at = now

    codes = await _issue_fresh_recovery_codes(db, ctx.user.id)
    await _revoke_other_user_sessions(db, ctx.user.id, ctx.session.id)
    new_sess, new_csrf = await rotate_user_session(
        db,
        old_session=ctx.session,
        user=ctx.user,
        settings=settings,
        request=request,
        response=response,
        mfa_verified=True,
    )
    limiter.reset(rate_key)

    await append_audit_event(
        db,
        action="auth.mfa_rotated",
        actor_user_id=ctx.user.id,
        target_type="session",
        target_id=new_sess.id,
        ip_address=ip,
        correlation_id=corr_id,
        metadata={"recovery_codes_issued": len(codes)},
    )
    return MFAVerifyResponse(
        mfa_verified=True,
        mfa_enrolled=True,
        csrf_token=new_csrf,
        recovery_codes=codes,
        remaining_recovery_codes=len(codes),
    )
