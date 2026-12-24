"""Authentication, mandatory RFC 6238 TOTP MFA, session rotation, recovery codes, and session routes."""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy import delete, select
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
from oms.models import MFARecoveryCode, User, UserMFA, utcnow
from oms.schemas import (
    LoginRequest,
    LoginResponse,
    MFARecoveryRequest,
    MFASetupResponse,
    MFAVerifyRequest,
    MFAVerifyResponse,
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
    hash_recovery_code,
    verify_dummy_password,
    verify_password,
    verify_recovery_code,
    verify_totp_code,
)

router = APIRouter(prefix="/api/auth", tags=["auth"])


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


def _enforce_rate_limit(limiter: SlidingWindowRateLimiter, key: str, request: Request, reason: str) -> None:
    limited, retry_after = limiter.is_limited(key)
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

    # Rate-limit on IP and (IP, email_hash) only — never unauthenticated global email DoS.
    _enforce_rate_limit(limiter, ip_key, request, "login_rate_limited")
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
            if user.failed_login_count >= settings.rate_limit_max_attempts:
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

    limiter.reset(rate_key)
    matched.used_at = utcnow()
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
    if not ok:
        limiter.record_failure(rate_key)
        _record_auth_failure(request, "mfa_totp_invalid")
        await append_audit_event(
            db,
            action="auth.mfa_verify_failed",
            actor_user_id=ctx.user.id,
            target_type="user",
            target_id=ctx.user.id,
            ip_address=ip,
            correlation_id=corr_id,
        )
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or replayed TOTP code")

    limiter.reset(rate_key)
    mfa_row.last_used_step = step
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
    if not ok:
        limiter.record_failure(rate_key)
        _record_auth_failure(request, "mfa_regen_invalid_totp")
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or replayed TOTP code")

    limiter.reset(rate_key)
    mfa_row.last_used_step = step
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
