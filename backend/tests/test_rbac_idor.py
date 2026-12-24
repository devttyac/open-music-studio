"""L3 tests: RBAC, anti-IDOR ownership isolation, quotas, feature toggles, disable & MFA reset."""

from __future__ import annotations

import pytest

from tests.conftest import (
    create_user_in_db,
    generate_wav_bytes,
    login_and_enroll_mfa,
)


@pytest.mark.asyncio
async def test_rbac_admin_routes_blocked_for_members(app) -> None:
    await create_user_in_db(app, email="member@example.com", password="MemberPassword123!", role="user")
    member_client, member_ctx = await login_and_enroll_mfa(app, "member@example.com", "MemberPassword123!")
    try:
        for method, path in (
            ("GET", "/api/admin/users"),
            ("GET", "/api/admin/audit"),
            ("POST", "/api/admin/housekeeping/dry-run"),
            ("POST", "/api/admin/worker/shutdown"),
            ("GET", "/api/stats/global"),
        ):
            r = await member_client.request(method, path, headers=member_ctx["headers"])
            assert r.status_code == 403, f"Expected 403 for member on {method} {path}, got {r.status_code}"
    finally:
        await member_client.aclose()


@pytest.mark.asyncio
async def test_anti_idor_isolation_across_all_resources(app) -> None:
    await create_user_in_db(app, email="alice@example.com", password="AlicePassword123!", role="user")
    await create_user_in_db(app, email="bob@example.com", password="BobPassword1234!", role="user")

    alice, alice_ctx = await login_and_enroll_mfa(app, "alice@example.com", "AlicePassword123!")
    bob, bob_ctx = await login_and_enroll_mfa(app, "bob@example.com", "BobPassword1234!")
    worker_headers = {"Authorization": f"Bearer {app.state.settings.worker_bearer_token}"}

    try:
        # Alice saves a workspace draft
        draft_put = await alice.put(
            f"/api/workspaces/{alice_ctx['workspace_id']}/draft",
            json={"mode": "custom", "payload": {"lyrics": "[Verse]\nPrivate Alice lyrics", "duration_sec": 60}},
            headers=alice_ctx["headers"],
        )
        assert draft_put.status_code == 200

        # Alice uploads an audio seed
        wav_bytes = generate_wav_bytes(duration_sec=2.5)
        seed_resp = await alice.post(
            "/api/seeds",
            files={"file": ("alice_riff.wav", wav_bytes, "audio/wav")},
            data={"title": "Alice Private Seed", "workspace_id": alice_ctx["workspace_id"]},
            headers=alice_ctx["headers"],
        )
        assert seed_resp.status_code == 201, seed_resp.text
        seed_id = seed_resp.json()["id"]

        # Alice submits a generation job and worker completes it
        job_resp = await alice.post(
            "/api/jobs",
            json={
                "workspace_id": alice_ctx["workspace_id"],
                "job_type": "text2music",
                "mode": "simple",
                "caption": "Warm acoustic guitar morning",
                "duration": 30,
            },
            headers=alice_ctx["headers"],
        )
        assert job_resp.status_code == 202
        job_id = job_resp.json()["job_ids"][0]

        nxt = await alice.get("/api/worker/jobs/next?worker_id=w1", headers=worker_headers)
        assert nxt.status_code == 200
        comp = await alice.post(
            f"/api/worker/jobs/{job_id}/complete",
            data={"worker_id": "w1", "gpu_infer_ms": "1200", "upload_ms": "100"},
            files={"audio": ("out.wav", wav_bytes, "audio/wav")},
            headers={**worker_headers, "X-Worker-ID": "w1"},
        )
        assert comp.status_code == 200
        track_id = comp.json()["track_id"]

        # Bob attempts to access EVERY Alice resource -> MUST receive 404 (no cross-tenant leakage)
        assert (await bob.get(f"/api/workspaces/{alice_ctx['workspace_id']}/draft")).status_code == 404
        assert (
            await bob.patch(
                f"/api/workspaces/{alice_ctx['workspace_id']}",
                json={"name": "Hijacked"},
                headers=bob_ctx["headers"],
            )
        ).status_code == 404
        assert (await bob.get(f"/api/seeds/{seed_id}")).status_code == 404
        assert (await bob.get(f"/api/seeds/{seed_id}/audio")).status_code == 404
        assert (await bob.delete(f"/api/seeds/{seed_id}", headers=bob_ctx["headers"])).status_code == 404
        assert (await bob.get(f"/api/jobs/{job_id}")).status_code == 404
        assert (await bob.post(f"/api/jobs/{job_id}/cancel", headers=bob_ctx["headers"])).status_code == 404
        assert (await bob.get(f"/api/tracks/{track_id}")).status_code == 404
        assert (await bob.get(f"/api/tracks/{track_id}/audio")).status_code == 404
        assert (await bob.get(f"/api/tracks/{track_id}/peaks")).status_code == 404
        assert (await bob.delete(f"/api/tracks/{track_id}", headers=bob_ctx["headers"])).status_code == 404
        assert (
            await bob.put(
                f"/api/tracks/{track_id}/mix-state",
                json={"vocals": {"volume": 0.5, "muted": True, "solo": False}},
                headers=bob_ctx["headers"],
            )
        ).status_code == 404
    finally:
        await alice.aclose()
        await bob.aclose()


@pytest.mark.asyncio
async def test_quotas_feature_toggles_and_admin_disable_mfa_reset(app) -> None:
    await create_user_in_db(app, email="admin@example.com", password="AdminPassword123!", role="admin")
    await create_user_in_db(app, email="u1@example.com", password="User1Password123!", role="user")

    admin, admin_ctx = await login_and_enroll_mfa(app, "admin@example.com", "AdminPassword123!")
    u1, u1_ctx = await login_and_enroll_mfa(app, "u1@example.com", "User1Password123!")

    try:
        # Admin restricts u1: daily limit=1, max_batch_size=1, covers/stems/batch disabled
        q_resp = await admin.put(
            f"/api/admin/users/{u1_ctx['user_id']}/quota",
            json={
                "daily_job_limit": 1,
                "max_batch_size": 1,
                "can_use_covers": False,
                "can_use_stems": False,
                "can_use_batch": False,
            },
            headers=admin_ctx["headers"],
        )
        assert q_resp.status_code == 200

        # Covers upload blocked (403)
        seed_try = await u1.post(
            "/api/seeds",
            files={"file": ("clip.wav", generate_wav_bytes(2.0), "audio/wav")},
            data={"title": "Blocked Seed"},
            headers=u1_ctx["headers"],
        )
        assert seed_try.status_code == 403

        # Bulk batch blocked (403)
        batch_try = await u1.post(
            "/api/batches",
            json={
                "workspace_id": u1_ctx["workspace_id"],
                "name": "Blocked Batch",
                "items": [{"caption": "Lo-fi piano"}],
            },
            headers=u1_ctx["headers"],
        )
        assert batch_try.status_code == 403

        # Inline batch_size=2 blocked (422)
        cap_try = await u1.post(
            "/api/jobs",
            json={
                "workspace_id": u1_ctx["workspace_id"],
                "caption": "Two takes",
                "batch_size": 2,
            },
            headers=u1_ctx["headers"],
        )
        assert cap_try.status_code == 422

        # 1st job allowed
        ok_job = await u1.post(
            "/api/jobs",
            json={"workspace_id": u1_ctx["workspace_id"], "caption": "One allowed take"},
            headers=u1_ctx["headers"],
        )
        assert ok_job.status_code == 202

        # 2nd job exceeds daily_job_limit -> 429
        over_daily = await u1.post(
            "/api/jobs",
            json={"workspace_id": u1_ctx["workspace_id"], "caption": "Second take"},
            headers=u1_ctx["headers"],
        )
        assert over_daily.status_code == 429

        # Admin disables u1 -> active session immediately returns 401
        dis = await admin.post(
            f"/api/admin/users/{u1_ctx['user_id']}/disable",
            headers=admin_ctx["headers"],
        )
        assert dis.status_code == 200
        assert (await u1.get("/api/workspaces")).status_code == 401

        # Re-enable and reset MFA -> login requires fresh MFA enrollment
        await admin.post(f"/api/admin/users/{u1_ctx['user_id']}/enable", headers=admin_ctx["headers"])
        reset = await admin.post(f"/api/admin/users/{u1_ctx['user_id']}/reset-mfa", headers=admin_ctx["headers"])
        assert reset.status_code == 200
        assert reset.json()["mfa_enabled"] is False

        relogin = await u1.post(
            "/api/auth/login",
            json={"email": "u1@example.com", "password": "User1Password123!"},
        )
        assert relogin.status_code == 200
        assert relogin.json()["mfa_enrolled"] is False
        assert (await u1.get("/api/workspaces")).status_code == 403
    finally:
        await admin.aclose()
        await u1.aclose()
