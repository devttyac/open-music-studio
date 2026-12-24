"""L3 tests: Hash-chained audit log + redaction + tamper detect + export, stats p50/p95 & CU, housekeeping dry-run vs execute, /healthz, /readyz, /metrics, /api/wiki."""

from __future__ import annotations

import csv
import io
import json
import os
from datetime import timedelta

import pytest
from sqlalchemy import select, update

from oms.audit import append_audit_event
from oms.models import AuditEvent, Track, TrackStem, utcnow
from tests.conftest import create_user_in_db, generate_wav_bytes, login_and_enroll_mfa


@pytest.mark.asyncio
async def test_audit_hash_chain_redaction_export_and_tamper_detection(app) -> None:
    await create_user_in_db(app, email="auditadmin@example.com", password="AuditPassword123!", role="admin")
    admin, ctx = await login_and_enroll_mfa(app, "auditadmin@example.com", "AuditPassword123!")

    try:
        # Append an audit event containing sensitive keys to verify automatic secret redaction
        async with app.state.session_factory() as db:
            await append_audit_event(
                db,
                action="test.redaction_check",
                actor_user_id=ctx["user_id"],
                metadata={
                    "password": "SuperSecretPassword!",
                    "totp_secret": "JBSWY3DPEHPK3PXP",
                    "recovery_codes": ["AAAA-BBBB-CCCC"],
                    "bearer_header": "Bearer supersecrettoken12345",
                    "safe_note": "visible_value",
                },
            )
            await db.commit()

        # Query audit log & confirm zero secret leakage
        rows = (await admin.get("/api/admin/audit")).json()
        raw_dump = json.dumps(rows)
        assert "SuperSecretPassword!" not in raw_dump
        assert "JBSWY3DPEHPK3PXP" not in raw_dump
        assert "AAAA-BBBB-CCCC" not in raw_dump
        assert "supersecrettoken12345" not in raw_dump
        assert "visible_value" in raw_dump

        # Verify intact hash chain passes
        ver_ok = await admin.post("/api/admin/audit/verify", headers=ctx["headers"])
        assert ver_ok.status_code == 200
        assert ver_ok.json()["valid"] is True
        assert ver_ok.json()["checked_count"] >= 3

        # Export JSONL and CSV
        jsonl = await admin.get("/api/admin/audit/export?format=jsonl")
        assert jsonl.status_code == 200
        parsed_lines = [json.loads(line) for line in jsonl.text.strip().splitlines()]
        assert len(parsed_lines) == ver_ok.json()["checked_count"]

        csv_resp = await admin.get("/api/admin/audit/export?format=csv")
        assert csv_resp.status_code == 200
        csv_rows = list(csv.DictReader(io.StringIO(csv_resp.text)))
        assert len(csv_rows) == ver_ok.json()["checked_count"]

        # Tamper directly with a single DB row -> verify MUST detect the exact broken seq_id!
        target_seq = parsed_lines[1]["seq_id"]
        async with app.state.session_factory() as db:
            await db.execute(
                update(AuditEvent)
                .where(AuditEvent.seq_id == target_seq)
                .values(action="tampered.action")
            )
            await db.commit()

        ver_bad = await admin.post("/api/admin/audit/verify", headers=ctx["headers"])
        assert ver_bad.status_code == 200
        assert ver_bad.json()["valid"] is False
        assert ver_bad.json()["broken_seq_id"] == target_seq
    finally:
        await admin.aclose()


@pytest.mark.asyncio
async def test_housekeeping_dry_run_vs_execute_preserves_starred_and_asof_hook(app, tmp_path) -> None:
    await create_user_in_db(app, email="hkadmin@example.com", password="HkAdminPassword1!", role="admin")
    admin, ctx = await login_and_enroll_mfa(app, "hkadmin@example.com", "HkAdminPassword1!")
    worker_headers = {"Authorization": f"Bearer {app.state.settings.worker_bearer_token}"}
    wav_bytes = generate_wav_bytes(duration_sec=2.0)

    # Enable ASOF spool directory for this test to verify 3-state telemetry emission
    asof_dir = tmp_path / "asof_spool"
    app.state.settings.asof_spool_dir = str(asof_dir)

    try:
        # Create 2 completed tracks: Track A (unstarred, aged 45 days) and Track B (starred, aged 45 days)
        track_ids: list[str] = []
        for title in ("Old Unstarred Draft", "Old Starred Masterpiece"):
            j = await admin.post(
                "/api/jobs",
                json={"workspace_id": ctx["workspace_id"], "title": title, "caption": title},
                headers=ctx["headers"],
            )
            jid = j.json()["job_ids"][0]
            await admin.get("/api/worker/jobs/next?worker_id=w-hk", headers=worker_headers)
            c = await admin.post(
                f"/api/worker/jobs/{jid}/complete",
                data={"worker_id": "w-hk", "gpu_infer_ms": "5000", "upload_ms": "100"},
                files={"audio": ("t.wav", wav_bytes, "audio/wav")},
                headers={**worker_headers, "X-Worker-ID": "w-hk"},
            )
            track_ids.append(c.json()["track_id"])

        unstarred_id, starred_id = track_ids

        # Star Track B
        star_resp = await admin.patch(
            f"/api/tracks/{starred_id}",
            json={"is_starred": True},
            headers=ctx["headers"],
        )
        assert star_resp.status_code == 200

        # Add an expired unused stem on Track B (aged 25 days -> >14d unused_stems policy)
        split = await admin.post(f"/api/tracks/{starred_id}/stems", headers=ctx["headers"])
        sjid = split.json()["id"]
        await admin.get("/api/worker/jobs/next?worker_id=w-hk", headers=worker_headers)
        await admin.post(
            f"/api/worker/jobs/{sjid}/complete",
            data={"worker_id": "w-hk", "gpu_infer_ms": "4000", "upload_ms": "100"},
            files={
                "vocals": ("v.wav", wav_bytes, "audio/wav"),
                "drums": ("d.wav", wav_bytes, "audio/wav"),
                "bass": ("b.wav", wav_bytes, "audio/wav"),
                "other": ("o.wav", wav_bytes, "audio/wav"),
            },
            headers={**worker_headers, "X-Worker-ID": "w-hk"},
        )

        # Backdate tracks & stems and create an aged temp file (> 24h)
        old_ts = utcnow() - timedelta(days=45)
        async with app.state.session_factory() as db:
            for tid in (unstarred_id, starred_id):
                tr = await db.get(Track, tid)
                assert tr is not None
                tr.created_at = old_ts
            stems = (await db.execute(select(TrackStem).where(TrackStem.track_id == starred_id))).scalars().all()
            for st in stems:
                st.last_accessed_at = utcnow() - timedelta(days=25)
            await db.commit()

        aged_tmp = app.state.storage.root / "tmp" / "stale-job-tmp"
        aged_tmp.mkdir(parents=True, exist_ok=True)
        stale_file = aged_tmp / "orphan.bin"
        stale_file.write_bytes(b"X" * 4096)
        old_epoch = (utcnow() - timedelta(hours=48)).timestamp()
        os.utime(aged_tmp, (old_epoch, old_epoch))
        os.utime(stale_file, (old_epoch, old_epoch))

        unstarred_wav = app.state.storage.resolve_safe(
            app.state.storage.track_rel_path(ctx["user_id"], unstarred_id)
        )
        starred_wav = app.state.storage.resolve_safe(
            app.state.storage.track_rel_path(ctx["user_id"], starred_id)
        )

        # Execute with forged token MUST fail (400)
        bad_exec = await admin.post(
            "/api/admin/housekeeping/execute",
            json={"dry_run_token": "forged.tokenvalue1234567890"},
            headers=ctx["headers"],
        )
        assert bad_exec.status_code == 400

        # Dry-Run preview: reports candidates & reclaimable bytes, deletes NOTHING on disk
        dry = await admin.post("/api/admin/housekeeping/dry-run", headers=ctx["headers"])
        assert dry.status_code == 200
        dry_data = dry.json()
        assert dry_data["dry_run"] is True
        assert dry_data["candidate_count"] >= 6  # 1 tmp + 1 unstarred track + 4 unused stems
        assert dry_data["reclaimable_bytes"] > 4096
        assert stale_file.exists()
        assert unstarred_wav.exists()
        assert starred_wav.exists()

        # Ensure starred track is NOT in candidates
        cand_ids = {c["item_id"] for c in dry_data["candidates"]}
        assert starred_id not in cand_ids
        assert unstarred_id in cand_ids

        # Execute cleanup with valid dry_run_token
        exe = await admin.post(
            "/api/admin/housekeeping/execute",
            json={"dry_run_token": dry_data["dry_run_token"]},
            headers=ctx["headers"],
        )
        assert exe.status_code == 200, exe.text
        exe_data = exe.json()
        assert exe_data["executed"] is True
        assert exe_data["reclaimed_bytes"] > 4096
        assert exe_data["deleted_counts"]["temp_artifact"] == 1
        assert exe_data["deleted_counts"]["track"] == 1
        assert exe_data["deleted_counts"]["track_stem"] == 4

        # Verify on-disk deletions & starred track preservation
        assert not stale_file.exists()
        assert not unstarred_wav.exists()
        assert starred_wav.exists()

        # Verify ASOF 3-state telemetry spool emitted started + succeeded events
        spool_files = list((asof_dir / "oms-housekeeping").glob("*.json"))
        states = {json.loads(p.read_text(encoding="utf-8"))["state"] for p in spool_files}
        assert states == {"started", "succeeded"}

        # Verify Stats endpoints (user + global admin) return p50/p95 latencies and CU burn
        my_stats = await admin.get("/api/stats/me")
        assert my_stats.status_code == 200
        ms = my_stats.json()
        assert ms["completed_jobs"] >= 3
        assert ms["estimated_cu_total"] > 0
        assert ms["latencies"]["gpu_infer_ms"]["p50"] >= 4000
        assert ms["latencies"]["gpu_infer_ms"]["p95"] >= 4000

        glob_stats = await admin.get("/api/stats/global")
        assert glob_stats.status_code == 200
        gs = glob_stats.json()
        assert gs["total_users"] >= 1
        assert len(gs["per_user"]) >= 1
    finally:
        await admin.aclose()


@pytest.mark.asyncio
async def test_observability_healthz_readyz_metrics_and_wiki_defense(app) -> None:
    await create_user_in_db(app, email="obs@example.com", password="ObsPassword12345!", role="user")
    await create_user_in_db(app, email="obsadmin@example.com", password="ObsAdminPassword1!", role="admin")
    ac, _ = await login_and_enroll_mfa(app, "obs@example.com", "ObsPassword12345!")
    admin_ac, _ = await login_and_enroll_mfa(app, "obsadmin@example.com", "ObsAdminPassword1!")
    try:
        hz = await ac.get("/healthz")
        assert hz.status_code == 200
        assert hz.json()["status"] == "ok"
        assert "x-request-id" in hz.headers

        rz = await ac.get("/readyz")
        assert rz.status_code == 200
        assert rz.json()["status"] == "ready"
        assert rz.json()["checks"]["database"] is True
        assert rz.json()["checks"]["storage_writable"] is True

        # Non-admin member is blocked from /metrics (403); admin succeeds (200)
        met_denied = await ac.get("/metrics")
        assert met_denied.status_code == 403

        met = await admin_ac.get("/metrics")
        assert met.status_code == 200
        body = met.text
        assert "oms_http_requests_total" in body
        assert "oms_job_queue_depth" in body
        assert "oms_worker_online" in body
        assert "oms_estimated_cu_burned_total" in body
        assert "oms_storage_free_disk_bytes" in body
        assert "oms_auth_failures_total" in body
        assert "oms_worker_auth_failures_total" in body

        # Wiki allowlisted pages load cleanly
        wiki_list = await ac.get("/api/wiki")
        assert wiki_list.status_code == 200
        slugs = {p["slug"] for p in wiki_list.json()}
        assert slugs == {"user-guide", "ops-deployment", "security-and-mfa"}

        ug = await ac.get("/api/wiki/user-guide")
        assert ug.status_code == 200
        assert ug.json()["slug"] == "user-guide"
        assert len(ug.json()["markdown"]) > 100

        # Path traversal attempts against /api/wiki/* MUST return 404
        for bad_slug in ("../../.env", "../PRD.md", "..%2F..%2F.env", "etc/passwd", "nonexistent"):
            r = await ac.get(f"/api/wiki/{bad_slug}")
            assert r.status_code == 404, f"Expected 404 for wiki slug {bad_slug}, got {r.status_code}"
    finally:
        await ac.aclose()
        await admin_ac.aclose()


@pytest.mark.asyncio
async def test_admin_user_crud_and_retention_policy_updates(app) -> None:
    await create_user_in_db(app, email="rootadmin@example.com", password="RootAdminPassword1!", role="admin")
    admin, ctx = await login_and_enroll_mfa(app, "rootadmin@example.com", "RootAdminPassword1!")
    try:
        # Admin creates a new studio member
        created = await admin.post(
            "/api/admin/users",
            json={
                "email": "newcreator@example.com",
                "display_name": "New Creator",
                "password": "CreatorPassword123!",
                "role": "user",
            },
            headers=ctx["headers"],
        )
        assert created.status_code == 201
        new_uid = created.json()["id"]
        assert created.json()["mfa_enabled"] is False

        # Admin lists and updates user display name
        listed = await admin.get("/api/admin/users")
        assert listed.status_code == 200
        assert any(u["id"] == new_uid for u in listed.json())

        patched = await admin.patch(
            f"/api/admin/users/{new_uid}",
            json={"display_name": "Renamed Creator"},
            headers=ctx["headers"],
        )
        assert patched.status_code == 200
        assert patched.json()["display_name"] == "Renamed Creator"

        # Retention policy list + update
        pols = await admin.get("/api/admin/retention-policies")
        assert pols.status_code == 200
        assert len(pols.json()) == 4

        upd = await admin.put(
            "/api/admin/retention-policies/unstarred_tracks",
            json={"enabled": True, "retention_value": 15, "retention_unit": "days"},
            headers=ctx["headers"],
        )
        assert upd.status_code == 200
        assert upd.json()["retention_value"] == 15
    finally:
        await admin.aclose()


@pytest.mark.asyncio
async def test_spa_static_mount_fallback_api_404_csp_and_traversal_defense(test_settings, tmp_path) -> None:
    import httpx
    from oms.main import create_app

    static_dir = tmp_path / "static_dist"
    assets_dir = static_dir / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)
    (static_dir / "index.html").write_text(
        "<!doctype html><html><body><div id='root'>OMS SPA</div></body></html>",
        encoding="utf-8",
    )
    (assets_dir / "app.js").write_text("console.log('oms-bundle');", encoding="utf-8")

    spa_settings = test_settings.model_copy(update={"oms_static_dir": str(static_dir)})
    spa_app = create_app(spa_settings)

    async with spa_app.router.lifespan_context(spa_app):
        transport = httpx.ASGITransport(app=spa_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
            # 1. Root and client-side SPA routes serve index.html (200) with CSP header
            r_root = await ac.get("/")
            assert r_root.status_code == 200
            assert "OMS SPA" in r_root.text
            assert "default-src 'self'" in r_root.headers.get("content-security-policy", "")
            assert "frame-ancestors 'none'" in r_root.headers.get("content-security-policy", "")

            r_studio = await ac.get("/studio")
            assert r_studio.status_code == 200
            assert "OMS SPA" in r_studio.text

            # 2. Static asset inside OMS_STATIC_DIR serves verbatim
            r_asset = await ac.get("/assets/app.js")
            assert r_asset.status_code == 200
            assert "oms-bundle" in r_asset.text

            # 3. /api/nonexistent MUST return JSON 404 (never index.html)
            r_api_404 = await ac.get("/api/nonexistent")
            assert r_api_404.status_code == 404
            assert r_api_404.headers["content-type"].startswith("application/json")
            assert r_api_404.json()["detail"] == "Not Found"

            # 4. /healthz, /readyz, /metrics remain untouched by SPA fallback
            assert (await ac.get("/healthz")).json() == {"status": "ok"}

            # 5. Path traversal attempts MUST NOT escape OMS_STATIC_DIR
            for bad_url in (
                "/..%2F..%2Fetc%2Fpasswd",
                "/assets/..%2F..%2Fetc%2Fpasswd",
                "/%2e%2e/%2e%2e/etc/passwd",
            ):
                r_bad = await ac.get(bad_url)
                assert r_bad.status_code == 404, f"Expected 404 for {bad_url}, got {r_bad.status_code}"
                assert "root:" not in r_bad.text


