"""L1/L3 tests: Argon2id auth, mandatory MFA wall, TOTP, single-use recovery codes, CSRF, rate limit, CLI."""

from __future__ import annotations

import secrets
import time

import httpx
import pyotp
import pytest

from oms.cli import _bootstrap_admin_async
from oms.config import Settings
from tests.conftest import create_user_in_db


@pytest.mark.asyncio
async def test_production_settings_fail_closed_on_weak_secrets() -> None:
    with pytest.raises(ValueError, match="SESSION_SECRET"):
        Settings(
            app_env="production",
            session_secret="replace-with-64-char-random",
            worker_bearer_token=secrets.token_urlsafe(48),
        )
    with pytest.raises(ValueError, match="WORKER_BEARER_TOKEN"):
        Settings(
            app_env="production",
            session_secret=secrets.token_hex(32),
            worker_bearer_token="short-token",
        )


@pytest.mark.asyncio
async def test_mandatory_mfa_wall_enrollment_recovery_replay_and_regen(app) -> None:
    password = "StrongStudioPassword123!"
    await create_user_in_db(app, email="creator@example.com", password=password, role="user")

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        # Wrong password rejected
        bad = await ac.post("/api/auth/login", json={"email": "creator@example.com", "password": "WrongPassword99!"})
        assert bad.status_code == 401

        # Valid login creates pre-MFA session
        login = await ac.post("/api/auth/login", json={"email": "creator@example.com", "password": password})
        assert login.status_code == 200
        data = login.json()
        assert data["mfa_enrolled"] is False
        assert data["mfa_verified"] is False
        csrf = data["csrf_token"]
        headers = {"X-CSRF-Token": csrf}

        # Studio routes MUST block with 403 MFA_ENROLLMENT_REQUIRED before enrollment
        for path in ("/api/workspaces", "/api/tracks", "/api/jobs", "/api/seeds", "/api/stats/me", "/api/wiki"):
            blocked = await ac.get(path)
            assert blocked.status_code == 403, f"Expected 403 on {path}, got {blocked.status_code}"
            assert blocked.json()["detail"]["code"] == "MFA_ENROLLMENT_REQUIRED"

        # CSRF check on mutating auth endpoint
        no_csrf = await ac.post("/api/auth/mfa/setup")
        assert no_csrf.status_code == 403
        assert no_csrf.json()["detail"]["code"] == "CSRF_INVALID"

        # Initiate MFA setup
        setup = await ac.post("/api/auth/mfa/setup", headers=headers)
        assert setup.status_code == 200
        setup_data = setup.json()
        secret = setup_data["secret_manual"]
        assert setup_data["otpauth_uri"].startswith("otpauth://totp/")

        # Invalid TOTP rejected
        bad_totp = await ac.post("/api/auth/mfa/verify-enroll", json={"code": "000000"}, headers=headers)
        assert bad_totp.status_code == 401

        # Complete enrollment with valid TOTP -> receives 10 recovery codes once
        totp = pyotp.TOTP(secret)
        enroll_code = totp.now()
        enrolled = await ac.post("/api/auth/mfa/verify-enroll", json={"code": enroll_code}, headers=headers)
        assert enrolled.status_code == 200
        enroll_data = enrolled.json()
        assert enroll_data["mfa_enrolled"] is True
        assert enroll_data["mfa_verified"] is True
        assert enroll_data["csrf_token"] and enroll_data["csrf_token"] != csrf
        headers = {"X-CSRF-Token": enroll_data["csrf_token"]}
        recovery_codes = enroll_data["recovery_codes"]
        assert len(recovery_codes) == 10
        assert all(len(c) == 14 and c.count("-") == 2 for c in recovery_codes)

        # Studio routes now unlock
        ws = await ac.get("/api/workspaces")
        assert ws.status_code == 200
        assert len(ws.json()) >= 1

        # Logout revokes session
        lo = await ac.post("/api/auth/logout", headers=headers)
        assert lo.status_code == 200
        assert (await ac.get("/api/workspaces")).status_code == 401

        # Second login: pre-MFA session blocked with MFA_VERIFICATION_REQUIRED
        login2 = await ac.post("/api/auth/login", json={"email": "creator@example.com", "password": password})
        assert login2.status_code == 200
        csrf2 = login2.json()["csrf_token"]
        headers2 = {"X-CSRF-Token": csrf2}
        blocked2 = await ac.get("/api/workspaces")
        assert blocked2.status_code == 403
        assert blocked2.json()["detail"]["code"] == "MFA_VERIFICATION_REQUIRED"

        # Replaying the exact same TOTP code from the same step MUST fail
        replay_totp = await ac.post("/api/auth/mfa/verify", json={"code": enroll_code}, headers=headers2)
        assert replay_totp.status_code == 401

        # Use single-use recovery code #0 to verify session
        rec_ok = await ac.post(
            "/api/auth/mfa/recovery",
            json={"recovery_code": recovery_codes[0]},
            headers=headers2,
        )
        assert rec_ok.status_code == 200
        assert rec_ok.json()["remaining_recovery_codes"] == 9
        headers2 = {"X-CSRF-Token": rec_ok.json()["csrf_token"]}
        assert (await ac.get("/api/workspaces")).status_code == 200

        # Logout and attempt to REPLAY the same used recovery code -> MUST fail
        await ac.post("/api/auth/logout", headers=headers2)
        login3 = await ac.post("/api/auth/login", json={"email": "creator@example.com", "password": password})
        headers3 = {"X-CSRF-Token": login3.json()["csrf_token"]}
        rec_replay = await ac.post(
            "/api/auth/mfa/recovery",
            json={"recovery_code": recovery_codes[0]},
            headers=headers3,
        )
        assert rec_replay.status_code == 401

        # Login with recovery code #1, then regenerate codes using password + fresh future-step TOTP
        rec_ok2 = await ac.post(
            "/api/auth/mfa/verify",
            json={"recovery_code": recovery_codes[1]},
            headers=headers3,
        )
        assert rec_ok2.status_code == 200
        headers3 = {"X-CSRF-Token": rec_ok2.json()["csrf_token"]}

        # Use valid_window=+1 next time step so replay check allows verification within same test second
        next_step_code = totp.at(int(time.time()) + 30)
        regen = await ac.post(
            "/api/auth/mfa/recovery-codes/regenerate",
            json={"password": password, "totp_code": next_step_code},
            headers=headers3,
        )
        assert regen.status_code == 200
        new_codes = regen.json()["recovery_codes"]
        assert len(new_codes) == 10
        assert set(new_codes).isdisjoint(set(recovery_codes))

        # Old unused recovery code #2 must now be rejected after regeneration
        await ac.post("/api/auth/logout", headers=headers3)
        login4 = await ac.post("/api/auth/login", json={"email": "creator@example.com", "password": password})
        headers4 = {"X-CSRF-Token": login4.json()["csrf_token"]}
        old_rec = await ac.post(
            "/api/auth/mfa/recovery",
            json={"recovery_code": recovery_codes[2]},
            headers=headers4,
        )
        assert old_rec.status_code == 401


@pytest.mark.asyncio
async def test_login_rate_limit_lockout(app) -> None:
    password = "StrongStudioPassword123!"
    await create_user_in_db(app, email="ratelimit@example.com", password=password)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        for _ in range(5):
            r = await ac.post(
                "/api/auth/login",
                json={"email": "ratelimit@example.com", "password": "WrongPassword123!"},
            )
            assert r.status_code == 401

        # 6th attempt triggers 429 lockout even with correct password
        locked = await ac.post(
            "/api/auth/login",
            json={"email": "ratelimit@example.com", "password": password},
        )
        assert locked.status_code == 429


@pytest.mark.asyncio
async def test_cli_bootstrap_admin_enforces_password_policy_and_creates_admin(test_settings) -> None:
    with pytest.raises(ValueError, match="at least 12"):
        await _bootstrap_admin_async(
            email="admin@example.com",
            display_name="Admin",
            password="short",
            settings=test_settings,
        )

    uid, created = await _bootstrap_admin_async(
        email="admin@example.com",
        display_name="Studio Admin",
        password="AdminStrongPassword123!",
        settings=test_settings,
    )
    assert created is True
    assert uid

    # Second call is idempotent
    uid2, created2 = await _bootstrap_admin_async(
        email="admin@example.com",
        display_name="Studio Admin",
        password="AdminStrongPassword123!",
        settings=test_settings,
    )
    assert created2 is False
    assert uid2 == uid
