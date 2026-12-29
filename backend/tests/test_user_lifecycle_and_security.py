"""Tests for forced temp-password change, voluntary password change, atomic MFA rotation, and admin user lifecycle."""

from __future__ import annotations

import json
from datetime import timedelta

import httpx
import pyotp
import pytest
from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
from sqlalchemy import select

from oms.models import (
    AudioSeed,
    Job,
    MFARecoveryCode,
    Session as DBSession,
    Track,
    TrackStem,
    UsageQuota,
    User,
    UserMFA,
    Workspace,
    utcnow,
)
from oms.security import generate_temp_password, validate_password_policy
from tests.conftest import BACKEND_DIR, create_user_in_db, generate_wav_bytes, login_and_enroll_mfa


async def _login_with_mfa(
    app,
    email: str,
    password: str,
    totp_secret: str,
    *,
    code: str | None = None,
) -> tuple[httpx.AsyncClient, dict]:
    transport = httpx.ASGITransport(app=app)
    ac = httpx.AsyncClient(transport=transport, base_url="http://testserver")
    resp = await ac.post("/api/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text
    login_data = resp.json()
    pre_csrf = login_data["csrf_token"]
    otp = code if code is not None else pyotp.TOTP(totp_secret).now()
    vresp = await ac.post(
        "/api/auth/mfa/verify",
        json={"code": otp},
        headers={"X-CSRF-Token": pre_csrf},
    )
    return ac, {"login": login_data, "verify_resp": vresp}


async def _rewind_last_used_step(app, user_id: str, steps: int = 3) -> None:
    async with app.state.session_factory() as db:
        mfa_row = await db.get(UserMFA, user_id)
        if mfa_row is not None and mfa_row.last_used_step is not None:
            mfa_row.last_used_step -= steps
            await db.commit()


def test_generate_temp_password_policy_and_length() -> None:
    pw = generate_temp_password()
    assert len(pw) >= 16
    validate_password_policy(pw)
    assert any(c.isupper() for c in pw)
    assert any(c.islower() for c in pw)
    assert any(c.isdigit() for c in pw)
    assert any(c in "!@#$%^&*-_+=" for c in pw)
    with pytest.raises(ValueError):
        generate_temp_password(12)


def test_alembic_0002_downgrade_and_reupgrade(tmp_path) -> None:
    import os

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'mig_test.db'}"
    cfg = AlembicConfig(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    prev = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = db_url
    try:
        alembic_command.upgrade(cfg, "head")
        alembic_command.downgrade(cfg, "0001_initial_schema")
        alembic_command.upgrade(cfg, "head")
    finally:
        if prev is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = prev


@pytest.mark.asyncio
async def test_forced_temp_password_wall_and_change_flow(app) -> None:
    await create_user_in_db(app, email="admin@studio.local", password="AdminPassword123!", role="admin")
    admin, adm_ctx = await login_and_enroll_mfa(app, "admin@studio.local", "AdminPassword123!")

    transport = httpx.ASGITransport(app=app)
    creator = httpx.AsyncClient(transport=transport, base_url="http://testserver")
    stale_client = httpx.AsyncClient(transport=transport, base_url="http://testserver")

    try:
        # Reject neither password nor generate_temp_password, and reject both provided.
        bad_none = await admin.post(
            "/api/admin/users",
            json={"email": "none@studio.local", "display_name": "None", "role": "user"},
            headers=adm_ctx["headers"],
        )
        assert bad_none.status_code == 422

        bad_both = await admin.post(
            "/api/admin/users",
            json={
                "email": "both@studio.local",
                "display_name": "Both",
                "password": "ValidPassword123!",
                "generate_temp_password": True,
                "role": "user",
            },
            headers=adm_ctx["headers"],
        )
        assert bad_both.status_code == 422

        # Admin creates creator with auto-generated temp password.
        created = await admin.post(
            "/api/admin/users",
            json={
                "email": "creator@studio.local",
                "display_name": "Studio Creator",
                "generate_temp_password": True,
                "role": "user",
            },
            headers=adm_ctx["headers"],
        )
        assert created.status_code == 201, created.text
        c_data = created.json()
        temp_pw = c_data["temp_password"]
        assert temp_pw and len(temp_pw) >= 16
        validate_password_policy(temp_pw)
        assert c_data["must_change_password"] is True
        assert c_data["is_locked"] is False

        # Creator logs in -> sees must_change_password=True, enrolls MFA.
        login = await creator.post(
            "/api/auth/login",
            json={"email": "creator@studio.local", "password": temp_pw},
        )
        assert login.status_code == 200
        assert login.json()["must_change_password"] is True
        pre_csrf = login.json()["csrf_token"]

        setup = await creator.post("/api/auth/mfa/setup", headers={"X-CSRF-Token": pre_csrf})
        assert setup.status_code == 200
        secret = setup.json()["secret_manual"]

        enroll = await creator.post(
            "/api/auth/mfa/verify-enroll",
            json={"code": pyotp.TOTP(secret).now()},
            headers={"X-CSRF-Token": pre_csrf},
        )
        assert enroll.status_code == 200
        old_csrf = enroll.json()["csrf_token"]
        old_cookie = creator.cookies.get("oms_session")
        assert old_cookie

        # Studio routes are blocked behind PASSWORD_CHANGE_REQUIRED wall; /me still reports flag.
        me = await creator.get("/api/auth/me")
        assert me.status_code == 200
        assert me.json()["must_change_password"] is True

        blocked = await creator.get("/api/workspaces")
        assert blocked.status_code == 403
        assert blocked.json()["detail"]["code"] == "PASSWORD_CHANGE_REQUIRED"

        # Wrong current password -> 401.
        wrong_pw = await creator.post(
            "/api/auth/password/change",
            json={"current_password": "WrongTempPassword1!", "new_password": "NewCreatorPassword99!"},
            headers={"X-CSRF-Token": old_csrf},
        )
        assert wrong_pw.status_code == 401

        # Reusing temp password -> 422.
        same_pw = await creator.post(
            "/api/auth/password/change",
            json={"current_password": temp_pw, "new_password": temp_pw},
            headers={"X-CSRF-Token": old_csrf},
        )
        assert same_pw.status_code == 422

        # Forced password change succeeds WITHOUT totp_code, rotates session & clears flag.
        new_pw = "NewCreatorPassword99!"
        chg = await creator.post(
            "/api/auth/password/change",
            json={"current_password": temp_pw, "new_password": new_pw},
            headers={"X-CSRF-Token": old_csrf},
        )
        assert chg.status_code == 200, chg.text
        new_csrf = chg.json()["csrf_token"]
        assert chg.json()["password_changed"] is True
        assert new_csrf != old_csrf
        assert creator.cookies.get("oms_session") != old_cookie

        # Old cookie revoked.
        stale_client.cookies.set("oms_session", old_cookie)
        assert (await stale_client.get("/api/workspaces")).status_code == 401

        # Studio route now unlocked.
        ws = await creator.get("/api/workspaces")
        assert ws.status_code == 200
        me_after = await creator.get("/api/auth/me")
        assert me_after.json()["must_change_password"] is False

        # Audit log records forced=True and never leaks temp_pw or new_pw.
        audit_rows = (await admin.get("/api/admin/audit")).json()
        raw = json.dumps(audit_rows)
        assert temp_pw not in raw
        assert new_pw not in raw
        pw_events = [r for r in audit_rows if r["action"] == "auth.password_changed"]
        assert pw_events and pw_events[0]["metadata_json"]["forced"] is True
    finally:
        await admin.aclose()
        await creator.aclose()
        await stale_client.aclose()


@pytest.mark.asyncio
async def test_voluntary_password_change_requires_totp_and_revokes_other_sessions(app) -> None:
    await create_user_in_db(app, email="user@studio.local", password="InitialPassword123!", role="user")
    sess1, ctx = await login_and_enroll_mfa(app, "user@studio.local", "InitialPassword123!")

    await _rewind_last_used_step(app, ctx["user_id"])
    sess2, res2 = await _login_with_mfa(app, "user@studio.local", "InitialPassword123!", ctx["totp_secret"])
    assert res2["verify_resp"].status_code == 200

    try:
        # Missing TOTP -> 401.
        no_totp = await sess1.post(
            "/api/auth/password/change",
            json={"current_password": "InitialPassword123!", "new_password": "UpdatedPassword456!"},
            headers=ctx["headers"],
        )
        assert no_totp.status_code == 401

        # Wrong TOTP -> 401.
        bad_totp = await sess1.post(
            "/api/auth/password/change",
            json={
                "current_password": "InitialPassword123!",
                "new_password": "UpdatedPassword456!",
                "totp_code": "000000",
            },
            headers=ctx["headers"],
        )
        assert bad_totp.status_code == 401

        # Valid password + fresh TOTP succeeds and revokes sess2.
        await _rewind_last_used_step(app, ctx["user_id"])
        ok = await sess1.post(
            "/api/auth/password/change",
            json={
                "current_password": "InitialPassword123!",
                "new_password": "UpdatedPassword456!",
                "totp_code": pyotp.TOTP(ctx["totp_secret"]).now(),
            },
            headers=ctx["headers"],
        )
        assert ok.status_code == 200, ok.text
        assert (await sess1.get("/api/workspaces")).status_code == 200
        assert (await sess2.get("/api/workspaces")).status_code == 401
    finally:
        await sess1.aclose()
        await sess2.aclose()


@pytest.mark.asyncio
async def test_atomic_mfa_rotation_abandon_expiry_and_confirm(app) -> None:
    await create_user_in_db(app, email="user@studio.local", password="MfaRotatePassword1!", role="user")
    sess1, ctx = await login_and_enroll_mfa(app, "user@studio.local", "MfaRotatePassword1!")
    old_secret = ctx["totp_secret"]

    await _rewind_last_used_step(app, ctx["user_id"])
    sess2, res2 = await _login_with_mfa(app, "user@studio.local", "MfaRotatePassword1!", old_secret)
    assert res2["verify_resp"].status_code == 200

    try:
        # Start rejects wrong password (401) and wrong TOTP (401).
        bad_pw = await sess1.post(
            "/api/auth/mfa/rotate/start",
            json={"password": "WrongPassword123!", "totp_code": pyotp.TOTP(old_secret).now()},
            headers=ctx["headers"],
        )
        assert bad_pw.status_code == 401

        await _rewind_last_used_step(app, ctx["user_id"])
        bad_otp = await sess1.post(
            "/api/auth/mfa/rotate/start",
            json={"password": "MfaRotatePassword1!", "totp_code": "000000"},
            headers=ctx["headers"],
        )
        assert bad_otp.status_code == 401

        # Start rotation (then abandon) -> old secret MUST still work!
        await _rewind_last_used_step(app, ctx["user_id"])
        start1 = await sess1.post(
            "/api/auth/mfa/rotate/start",
            json={"password": "MfaRotatePassword1!", "totp_code": pyotp.TOTP(old_secret).now()},
            headers=ctx["headers"],
        )
        assert start1.status_code == 200, start1.text
        abandoned_secret = start1.json()["secret_manual"]
        assert abandoned_secret != old_secret

        await _rewind_last_used_step(app, ctx["user_id"])
        old_check, old_res = await _login_with_mfa(
            app, "user@studio.local", "MfaRotatePassword1!", old_secret
        )
        try:
            assert old_res["verify_resp"].status_code == 200
        finally:
            await old_check.aclose()

        # Expired pending rotation (>15 min) returns 400 and clears pending columns.
        async with app.state.session_factory() as db:
            mfa_row = await db.get(UserMFA, ctx["user_id"])
            assert mfa_row is not None
            assert mfa_row.pending_totp_secret_enc is not None
            mfa_row.pending_created_at = utcnow() - timedelta(minutes=16)
            await db.commit()

        exp = await sess1.post(
            "/api/auth/mfa/rotate/confirm",
            json={"new_totp_code": pyotp.TOTP(abandoned_secret).now()},
            headers=ctx["headers"],
        )
        assert exp.status_code == 400
        async with app.state.session_factory() as db:
            mfa_row = await db.get(UserMFA, ctx["user_id"])
            assert mfa_row is not None
            assert mfa_row.pending_totp_secret_enc is None
            assert mfa_row.pending_created_at is None

        # Start fresh rotation and confirm with wrong code -> 401; valid code -> atomic swap.
        await _rewind_last_used_step(app, ctx["user_id"])
        start2 = await sess1.post(
            "/api/auth/mfa/rotate/start",
            json={"password": "MfaRotatePassword1!", "totp_code": pyotp.TOTP(old_secret).now()},
            headers=ctx["headers"],
        )
        assert start2.status_code == 200
        new_secret = start2.json()["secret_manual"]

        wrong_confirm = await sess1.post(
            "/api/auth/mfa/rotate/confirm",
            json={"new_totp_code": "000000"},
            headers=ctx["headers"],
        )
        assert wrong_confirm.status_code == 401

        confirm = await sess1.post(
            "/api/auth/mfa/rotate/confirm",
            json={"new_totp_code": pyotp.TOTP(new_secret).now()},
            headers=ctx["headers"],
        )
        assert confirm.status_code == 200, confirm.text
        c_data = confirm.json()
        assert c_data["mfa_verified"] is True
        assert c_data["mfa_enrolled"] is True
        assert c_data["csrf_token"] != ctx["csrf"]
        assert len(c_data["recovery_codes"]) == 10

        # sess2 revoked; sess1 stays alive.
        assert (await sess1.get("/api/workspaces")).status_code == 200
        assert (await sess2.get("/api/workspaces")).status_code == 401

        # Old secret rejected, new secret accepted on fresh login.
        await _rewind_last_used_step(app, ctx["user_id"])
        c_old, r_old = await _login_with_mfa(
            app, "user@studio.local", "MfaRotatePassword1!", old_secret
        )
        c_new, r_new = await _login_with_mfa(
            app, "user@studio.local", "MfaRotatePassword1!", new_secret
        )
        try:
            assert r_old["verify_resp"].status_code == 401
            assert r_new["verify_resp"].status_code == 200
        finally:
            await c_old.aclose()
            await c_new.aclose()
    finally:
        await sess1.aclose()
        await sess2.aclose()


@pytest.mark.asyncio
async def test_admin_reset_password_unlock_self_and_last_admin_guards_and_delete(app) -> None:
    await create_user_in_db(app, email="admin@studio.local", password="AdminPassword123!", role="admin")
    await create_user_in_db(app, email="creator@studio.local", password="CreatorPassword12!", role="user")

    admin, adm_ctx = await login_and_enroll_mfa(app, "admin@studio.local", "AdminPassword123!")
    creator, cr_ctx = await login_and_enroll_mfa(app, "creator@studio.local", "CreatorPassword12!")
    worker_headers = {"Authorization": f"Bearer {app.state.settings.worker_bearer_token}"}

    try:
        # Self-demote, self-disable, and self-delete all blocked (400).
        assert (
            await admin.patch(
                f"/api/admin/users/{adm_ctx['user_id']}",
                json={"role": "user"},
                headers=adm_ctx["headers"],
            )
        ).status_code == 400
        assert (
            await admin.patch(
                f"/api/admin/users/{adm_ctx['user_id']}",
                json={"is_active": False},
                headers=adm_ctx["headers"],
            )
        ).status_code == 400
        assert (
            await admin.post(
                f"/api/admin/users/{adm_ctx['user_id']}/disable",
                headers=adm_ctx["headers"],
            )
        ).status_code == 400
        assert (
            await admin.delete(
                f"/api/admin/users/{adm_ctx['user_id']}",
                headers=adm_ctx["headers"],
            )
        ).status_code == 400

        # Lock creator in DB, verify is_locked=True in GET /api/admin/users, then unlock.
        async with app.state.session_factory() as db:
            u = await db.get(User, cr_ctx["user_id"])
            assert u is not None
            u.failed_login_count = 5
            u.locked_until = utcnow() + timedelta(minutes=15)
            await db.commit()

        users_list = (await admin.get("/api/admin/users")).json()
        cr_row = next(r for r in users_list if r["id"] == cr_ctx["user_id"])
        assert cr_row["is_locked"] is True

        unl = await admin.post(
            f"/api/admin/users/{cr_ctx['user_id']}/unlock",
            headers=adm_ctx["headers"],
        )
        assert unl.status_code == 200
        assert unl.json()["is_locked"] is False

        # Reset password (auto-generated) revokes session, clears lock, sets must_change_password=True.
        rp_gen = await admin.post(
            f"/api/admin/users/{cr_ctx['user_id']}/reset-password",
            json={"generate_temp_password": True},
            headers=adm_ctx["headers"],
        )
        assert rp_gen.status_code == 200
        gen_pw = rp_gen.json()["temp_password"]
        assert gen_pw and len(gen_pw) >= 16
        assert rp_gen.json()["must_change_password"] is True
        assert (await creator.get("/api/workspaces")).status_code == 401

        # Reset password (custom) sets must_change_password=True and returns temp_password=None.
        custom_pw = "CustomResetPass123!"
        rp_custom = await admin.post(
            f"/api/admin/users/{cr_ctx['user_id']}/reset-password",
            json={"password": custom_pw},
            headers=adm_ctx["headers"],
        )
        assert rp_custom.status_code == 200
        assert rp_custom.json()["temp_password"] is None
        assert rp_custom.json()["must_change_password"] is True

        # Create seed + track + active job for creator to test hard delete protections and cascade cleanup.
        await _rewind_last_used_step(app, cr_ctx["user_id"])
        creator2, cr2_res = await _login_with_mfa(
            app, "creator@studio.local", custom_pw, cr_ctx["totp_secret"]
        )
        try:
            assert cr2_res["verify_resp"].status_code == 200
            assert cr2_res["login"]["must_change_password"] is True
            cr2_csrf = cr2_res["verify_resp"].json()["csrf_token"]
            chg = await creator2.post(
                "/api/auth/password/change",
                json={"current_password": custom_pw, "new_password": "FinalCreatorPass99!"},
                headers={"X-CSRF-Token": cr2_csrf},
            )
            assert chg.status_code == 200
            cr2_headers = {"X-CSRF-Token": chg.json()["csrf_token"]}

            wav_bytes = generate_wav_bytes(1.5)
            seed_r = await creator2.post(
                "/api/seeds",
                files={"file": ("s.wav", wav_bytes, "audio/wav")},
                data={"title": "ToDeleteSeed", "workspace_id": cr_ctx["workspace_id"]},
                headers=cr2_headers,
            )
            assert seed_r.status_code == 201
            seed_id = seed_r.json()["id"]
            seed_path = app.state.storage.resolve_safe(
                app.state.storage.seed_rel_path(cr_ctx["user_id"], seed_id)
            )
            assert seed_path.exists()

            j_run_r = await creator2.post(
                "/api/jobs",
                json={"workspace_id": cr_ctx["workspace_id"], "caption": "Active GPU job"},
                headers=cr2_headers,
            )
            j_run_id = j_run_r.json()["job_ids"][0]
            nxt = await admin.get("/api/worker/jobs/next?worker_id=w-del", headers=worker_headers)
            assert nxt.status_code == 200 and nxt.json()["job_id"] == j_run_id

            # Deleting while a GPU job is claimed/running MUST return 409.
            del_blocked = await admin.delete(
                f"/api/admin/users/{cr_ctx['user_id']}",
                headers=adm_ctx["headers"],
            )
            assert del_blocked.status_code == 409

            # Complete the running job so a track exists on disk, then queue one more job.
            comp = await admin.post(
                f"/api/worker/jobs/{j_run_id}/complete",
                data={"worker_id": "w-del", "gpu_infer_ms": "500"},
                files={"audio": ("out.wav", wav_bytes, "audio/wav")},
                headers={**worker_headers, "X-Worker-ID": "w-del"},
            )
            assert comp.status_code == 200
            track_id = comp.json()["track_id"]
            track_path = app.state.storage.resolve_safe(
                app.state.storage.track_rel_path(cr_ctx["user_id"], track_id)
            )
            assert track_path.exists()

            j_q_r = await creator2.post(
                "/api/jobs",
                json={"workspace_id": cr_ctx["workspace_id"], "caption": "Queued job to cancel"},
                headers=cr2_headers,
            )
            assert j_q_r.status_code == 202

            # Hard delete creator succeeds, cascades DB rows, removes files from disk, preserves valid audit chain.
            del_ok = await admin.delete(
                f"/api/admin/users/{cr_ctx['user_id']}",
                headers=adm_ctx["headers"],
            )
            assert del_ok.status_code == 200, del_ok.text
            d_data = del_ok.json()
            assert d_data["deleted"] is True
            assert d_data["reclaimed_bytes"] > 0

            assert not seed_path.exists()
            assert not track_path.exists()

            async with app.state.session_factory() as db:
                assert await db.get(User, cr_ctx["user_id"]) is None
                assert await db.get(UserMFA, cr_ctx["user_id"]) is None
                assert await db.get(UsageQuota, cr_ctx["user_id"]) is None
                assert (
                    await db.execute(select(Workspace).where(Workspace.owner_user_id == cr_ctx["user_id"]))
                ).scalars().all() == []
                assert (
                    await db.execute(select(Job).where(Job.owner_user_id == cr_ctx["user_id"]))
                ).scalars().all() == []
                assert (
                    await db.execute(select(Track).where(Track.owner_user_id == cr_ctx["user_id"]))
                ).scalars().all() == []
                assert (
                    await db.execute(select(TrackStem).where(TrackStem.owner_user_id == cr_ctx["user_id"]))
                ).scalars().all() == []
                assert (
                    await db.execute(select(AudioSeed).where(AudioSeed.owner_user_id == cr_ctx["user_id"]))
                ).scalars().all() == []
                assert (
                    await db.execute(select(DBSession).where(DBSession.user_id == cr_ctx["user_id"]))
                ).scalars().all() == []
                assert (
                    await db.execute(
                        select(MFARecoveryCode).where(MFARecoveryCode.user_id == cr_ctx["user_id"])
                    )
                ).scalars().all() == []

            # Audit chain remains intact and never logs plaintext passwords or creator email.
            ver = await admin.post("/api/admin/audit/verify", headers=adm_ctx["headers"])
            assert ver.status_code == 200
            assert ver.json()["valid"] is True

            audits = (await admin.get("/api/admin/audit")).json()
            raw_audit = json.dumps(audits)
            assert gen_pw not in raw_audit
            assert custom_pw not in raw_audit
            del_events = [e for e in audits if e["action"] == "admin.user_deleted"]
            assert del_events
            assert del_events[0]["metadata_json"]["target_email_sha256"].startswith("email_sha256:")
            assert "creator@studio.local" not in json.dumps(del_events[0])
            init_events = [e for e in audits if e["action"] == "admin.user_delete_initiated"]
            assert init_events
            assert init_events[0]["metadata_json"]["target_email_sha256"].startswith("email_sha256:")
        finally:
            await creator2.aclose()
    finally:
        await admin.aclose()
        await creator.aclose()


@pytest.mark.asyncio
async def test_r2_audit_email_redaction_display_name_and_email_validation(app) -> None:
    await create_user_in_db(app, email="admin@studio.local", password="AdminPassword123!", role="admin")
    admin, adm_ctx = await login_and_enroll_mfa(app, "admin@studio.local", "AdminPassword123!")

    try:
        # Display name with \n / \t is collapsed to single-line spaces.
        created = await admin.post(
            "/api/admin/users",
            json={
                "email": "newline@studio.local",
                "display_name": "Line\nOne\t\tTwo   Three",
                "generate_temp_password": True,
                "role": "user",
            },
            headers=adm_ctx["headers"],
        )
        assert created.status_code == 201, created.text
        c_data = created.json()
        assert c_data["display_name"] == "Line One Two Three"
        assert "\n" not in c_data["display_name"]
        assert "\t" not in c_data["display_name"]

        # admin.user_created audit metadata omits raw email and includes email_sha256.
        audits = (await admin.get("/api/admin/audit?action=admin.user_created")).json()
        assert audits
        meta = audits[0]["metadata_json"]
        assert "email" not in meta
        assert meta["email_sha256"].startswith("email_sha256:")
        assert "newline@studio.local" not in json.dumps(audits[0])

        # PATCH display_name also collapses whitespace to single line.
        patched = await admin.patch(
            f"/api/admin/users/{c_data['id']}",
            json={"display_name": "Alpha\r\nBeta\tGamma"},
            headers=adm_ctx["headers"],
        )
        assert patched.status_code == 200
        assert patched.json()["display_name"] == "Alpha Beta Gamma"

        # Invalid worker_id query param on /api/admin/worker/shutdown rejected with 422.
        for bad_wid in ("bad worker/id", "w\n1", "../escape", "a" * 65):
            r_sd = await admin.post(
                "/api/admin/worker/shutdown",
                params={"worker_id": bad_wid},
                headers=adm_ctx["headers"],
            )
            assert r_sd.status_code == 422, f"Expected 422 for worker_id={bad_wid!r}, got {r_sd.status_code}"

        # Strict email validator rejects control chars, whitespace, angle brackets, leading = + - @, and ..
        for bad_email in (
            "=cmd@studio.local",
            "+evil@studio.local",
            "-evil@studio.local",
            "@evil@studio.local",
            "user name@studio.local",
            "user\nname@studio.local",
            "<user@studio.local>",
            "user..name@studio.local",
            "user\u202e@studio.local",
        ):
            r_create = await admin.post(
                "/api/admin/users",
                json={
                    "email": bad_email,
                    "display_name": "Bad Email",
                    "generate_temp_password": True,
                    "role": "user",
                },
                headers=adm_ctx["headers"],
            )
            assert r_create.status_code == 422, f"Expected 422 for email={bad_email!r}, got {r_create.status_code}"
    finally:
        await admin.aclose()


@pytest.mark.asyncio
async def test_r2_http_lockout_unlock_same_ip_and_shared_ip_bucket_preserved(app) -> None:
    await create_user_in_db(app, email="admin@studio.local", password="AdminPassword123!", role="admin")
    await create_user_in_db(app, email="locked@studio.local", password="LockedPassword123!", role="user")
    admin, adm_ctx = await login_and_enroll_mfa(app, "admin@studio.local", "AdminPassword123!")

    transport = httpx.ASGITransport(app=app)
    victim = httpx.AsyncClient(transport=transport, base_url="http://testserver")
    try:
        # 5 failed logins from same IP trigger per-(IP, email_hash) 429 lockout.
        for _ in range(5):
            r = await victim.post(
                "/api/auth/login",
                json={"email": "locked@studio.local", "password": "WrongPassword999!"},
            )
            assert r.status_code == 401

        r_429 = await victim.post(
            "/api/auth/login",
            json={"email": "locked@studio.local", "password": "LockedPassword123!"},
        )
        assert r_429.status_code == 429

        # Ensure shared login:ip:* bucket is preserved while account-specific login:ip_acct:* is cleared.
        limiter = app.state.rate_limiter
        ip_keys_before = [k for k in limiter._events if k.startswith("login:ip:")]
        assert ip_keys_before

        # Find user id and unlock via admin endpoint.
        users = (await admin.get("/api/admin/users")).json()
        locked_uid = next(u["id"] for u in users if u["email"] == "locked@studio.local")
        unl = await admin.post(f"/api/admin/users/{locked_uid}/unlock", headers=adm_ctx["headers"])
        assert unl.status_code == 200
        assert unl.json()["is_locked"] is False

        ip_keys_after = [k for k in limiter._events if k.startswith("login:ip:")]
        assert ip_keys_after == ip_keys_before

        # Immediate login from the SAME IP now succeeds!
        ok_login = await victim.post(
            "/api/auth/login",
            json={"email": "locked@studio.local", "password": "LockedPassword123!"},
        )
        assert ok_login.status_code == 200, ok_login.text
    finally:
        await admin.aclose()
        await victim.aclose()


@pytest.mark.asyncio
async def test_r2_mfa_rotate_confirm_race_returns_409(app, monkeypatch) -> None:
    import oms.routers.auth as auth_router

    await create_user_in_db(app, email="race@studio.local", password="RacePassword1234!", role="user")
    sess, ctx = await login_and_enroll_mfa(app, "race@studio.local", "RacePassword1234!")
    try:
        await _rewind_last_used_step(app, ctx["user_id"])
        start = await sess.post(
            "/api/auth/mfa/rotate/start",
            json={"password": "RacePassword1234!", "totp_code": pyotp.TOTP(ctx["totp_secret"]).now()},
            headers=ctx["headers"],
        )
        assert start.status_code == 200
        new_secret = start.json()["secret_manual"]

        # Simulate a concurrent confirm/superseded rotation changing pending_totp_secret_enc
        # right before the conditional UPDATE executes.
        orig_decrypt = auth_router.decrypt_totp_secret
        swapped = {"done": False}

        def _racing_decrypt(*args, **kwargs):
            result = orig_decrypt(*args, **kwargs)
            if not swapped["done"]:
                swapped["done"] = True
                import sqlite3

                db_path = app.state.settings.database_url.split("///", 1)[1]
                conn = sqlite3.connect(db_path)
                try:
                    conn.execute(
                        "UPDATE user_mfa SET pending_totp_secret_enc = ? WHERE user_id = ?",
                        ("superseded-pending-value", ctx["user_id"]),
                    )
                    conn.commit()
                finally:
                    conn.close()
            return result

        monkeypatch.setattr(auth_router, "decrypt_totp_secret", _racing_decrypt)

        r_conflict = await sess.post(
            "/api/auth/mfa/rotate/confirm",
            json={"new_totp_code": pyotp.TOTP(new_secret).now()},
            headers=ctx["headers"],
        )
        assert r_conflict.status_code == 409, r_conflict.text
    finally:
        await sess.aclose()


@pytest.mark.asyncio
async def test_r2_two_admin_last_active_admin_protection_and_pending_mfa_cleared(app) -> None:
    from oms.routers.admin import _count_other_active_admins, _lock_active_admins

    await create_user_in_db(app, email="adm1@studio.local", password="AdminOnePassword1!", role="admin")
    await create_user_in_db(app, email="adm2@studio.local", password="AdminTwoPassword1!", role="admin")

    adm1, adm1_ctx = await login_and_enroll_mfa(app, "adm1@studio.local", "AdminOnePassword1!")
    adm2, adm2_ctx = await login_and_enroll_mfa(app, "adm2@studio.local", "AdminTwoPassword1!")
    try:
        # Start a pending MFA rotation on adm2, then verify PATCH password clears it and sets must_change_password=True.
        await _rewind_last_used_step(app, adm2_ctx["user_id"])
        rot = await adm2.post(
            "/api/auth/mfa/rotate/start",
            json={"password": "AdminTwoPassword1!", "totp_code": pyotp.TOTP(adm2_ctx["totp_secret"]).now()},
            headers=adm2_ctx["headers"],
        )
        assert rot.status_code == 200

        pw_patch = await adm1.patch(
            f"/api/admin/users/{adm2_ctx['user_id']}",
            json={"password": "AdminTwoNewPass99!"},
            headers=adm1_ctx["headers"],
        )
        assert pw_patch.status_code == 200
        assert pw_patch.json()["must_change_password"] is True
        async with app.state.session_factory() as db:
            mfa_row = await db.get(UserMFA, adm2_ctx["user_id"])
            assert mfa_row is not None
            assert mfa_row.pending_totp_secret_enc is None
            assert mfa_row.pending_created_at is None

        # Demoting adm2 succeeds because adm1 remains active.
        demote_ok = await adm1.patch(
            f"/api/admin/users/{adm2_ctx['user_id']}",
            json={"role": "user"},
            headers=adm1_ctx["headers"],
        )
        assert demote_ok.status_code == 200

        # Now adm1 is the sole active admin: _lock_active_admins + _count_other_active_admins == 0,
        # and PATCH demote / disable / DELETE on adm1 all fail with 400.
        async with app.state.session_factory() as db:
            await _lock_active_admins(db)
            assert await _count_other_active_admins(db, adm1_ctx["user_id"]) == 0
            await db.rollback()

        assert (
            await adm1.patch(
                f"/api/admin/users/{adm1_ctx['user_id']}",
                json={"role": "user"},
                headers=adm1_ctx["headers"],
            )
        ).status_code == 400
        assert (
            await adm1.post(
                f"/api/admin/users/{adm1_ctx['user_id']}/disable",
                headers=adm1_ctx["headers"],
            )
        ).status_code == 400
        assert (
            await adm1.delete(
                f"/api/admin/users/{adm1_ctx['user_id']}",
                headers=adm1_ctx["headers"],
            )
        ).status_code == 400
    finally:
        await adm1.aclose()
        await adm2.aclose()

