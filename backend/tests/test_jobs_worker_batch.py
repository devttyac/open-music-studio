"""L3 tests: Worker protocol auth, job lifecycle, fair scheduling, lease reaper, batches, repaint A/B, 4-stem mixer, drafts, GPU shutdown."""

from __future__ import annotations

import io
import zipfile
from datetime import timedelta

import pytest
from sqlalchemy import select

from oms.models import AuditEvent, Job, utcnow
from tests.conftest import create_user_in_db, generate_wav_bytes, login_and_enroll_mfa


@pytest.mark.asyncio
async def test_worker_auth_rejection_and_audit_log(app, client) -> None:
    r_missing = await client.get("/api/worker/jobs/next")
    assert r_missing.status_code == 401

    r_bad = await client.post(
        "/api/worker/heartbeat",
        json={"worker_id": "rogue-1", "gpu_model": "L4", "status": "online"},
        headers={"Authorization": "Bearer wrong-token-value"},
    )
    assert r_bad.status_code == 401

    async with app.state.session_factory() as db:
        events = (
            await db.execute(select(AuditEvent).where(AuditEvent.action == "worker.auth_failed"))
        ).scalars().all()
        assert len(events) >= 2


@pytest.mark.asyncio
async def test_full_job_lifecycle_repaint_ab_extend_stems_mix_state_and_drafts(app) -> None:
    await create_user_in_db(app, email="admin@example.com", password="AdminPassword123!", role="admin")
    ac, ctx = await login_and_enroll_mfa(app, "admin@example.com", "AdminPassword123!")
    worker_headers = {"Authorization": f"Bearer {app.state.settings.worker_bearer_token}"}
    wav_bytes = generate_wav_bytes(duration_sec=5.0)

    try:
        # 1. Composer Draft save & resume
        draft_payload = {
            "mode": "custom",
            "payload": {
                "caption": "Midnight city groove",
                "lyrics": "[Verse]\nNeon rain on warm stone",
                "style_prompt": "indie synth, analog bass",
                "exclude_styles": "heavy metal",
                "bpm": 116,
                "duration_sec": 90,
                "batch_size": 2,
            },
        }
        put_d = await ac.put(
            f"/api/workspaces/{ctx['workspace_id']}/draft",
            json=draft_payload,
            headers=ctx["headers"],
        )
        assert put_d.status_code == 200
        get_d = await ac.get(f"/api/workspaces/{ctx['workspace_id']}/draft")
        assert get_d.status_code == 200
        assert get_d.json()["payload"]["lyrics"] == "[Verse]\nNeon rain on warm stone"

        # 2. Worker heartbeat online
        hb = await ac.post(
            "/api/worker/heartbeat",
            json={
                "worker_id": "colab-l4-1",
                "gpu_model": "L4",
                "status": "online",
                "vram_used_mb": 4200,
                "vram_total_mb": 24576,
                "uptime_sec": 120,
                "idle_sec": 5,
                "estimated_cu_session": 0.1,
            },
            headers=worker_headers,
        )
        assert hb.status_code == 200
        assert hb.json()["command"] == "continue"

        # 3. Enqueue text2music job -> worker claims -> progress -> completes
        sub = await ac.post(
            "/api/jobs",
            json={
                "workspace_id": ctx["workspace_id"],
                "job_type": "text2music",
                "mode": "custom",
                "title": "Warm Stone Groove",
                "lyrics": "[Verse]\nNeon rain",
                "style_prompt": "warm synthwave",
                "bpm": 116,
                "duration": 60,
            },
            headers=ctx["headers"],
        )
        assert sub.status_code == 202
        job_id = sub.json()["job_ids"][0]

        claimed = await ac.get("/api/worker/jobs/next?worker_id=colab-l4-1", headers=worker_headers)
        assert claimed.status_code == 200
        assert claimed.json()["job_id"] == job_id

        prog = await ac.post(
            f"/api/worker/jobs/{job_id}/progress",
            json={"worker_id": "colab-l4-1", "phase": "gpu_infer", "progress_pct": 55.0},
            headers=worker_headers,
        )
        assert prog.status_code == 200

        comp = await ac.post(
            f"/api/worker/jobs/{job_id}/complete",
            data={"worker_id": "colab-l4-1", "gpu_infer_ms": "18000", "upload_ms": "350"},
            files={"audio": ("master.wav", wav_bytes, "audio/wav")},
            headers={**worker_headers, "X-Worker-ID": "colab-l4-1"},
        )
        assert comp.status_code == 200, comp.text
        parent_track_id = comp.json()["track_id"]

        # Verify split phase timings and CU calculation recorded on job
        j_detail = await ac.get(f"/api/jobs/{job_id}")
        assert j_detail.status_code == 200
        jd = j_detail.json()
        assert jd["status"] == "completed"
        assert jd["gpu_infer_ms"] == 18000
        assert jd["upload_ms"] == 350
        assert jd["queue_wait_ms"] is not None
        assert jd["total_ms"] is not None
        assert jd["estimated_cu"] > 0

        # 4. Studio Replace Section (repaint) -> creates candidate -> A/B commit promotes child track
        rep = await ac.post(
            f"/api/tracks/{parent_track_id}/repaint",
            json={
                "start_sec": 1.0,
                "end_sec": 3.5,
                "lyrics": "[Chorus]\nBrighter vocal hook",
                "style_prompt": "warm synthwave, brass",
            },
            headers=ctx["headers"],
        )
        assert rep.status_code == 202
        rep_job_id = rep.json()["id"]

        rep_claim = await ac.get("/api/worker/jobs/next?worker_id=colab-l4-1", headers=worker_headers)
        assert rep_claim.status_code == 200
        assert rep_claim.json()["job_id"] == rep_job_id

        # Worker fetches source audio input (wrong worker gets 403, lease holder gets 200)
        wrong_inp = await ac.get(
            f"/api/worker/jobs/{rep_job_id}/input?worker_id=other-worker",
            headers=worker_headers,
        )
        assert wrong_inp.status_code == 403
        ok_inp = await ac.get(
            f"/api/worker/jobs/{rep_job_id}/input?worker_id=colab-l4-1",
            headers=worker_headers,
        )
        assert ok_inp.status_code == 200
        assert ok_inp.content[:4] == b"RIFF"

        rep_comp = await ac.post(
            f"/api/worker/jobs/{rep_job_id}/complete",
            data={"worker_id": "colab-l4-1", "gpu_infer_ms": "9000", "upload_ms": "200"},
            files={"audio": ("candidate.wav", wav_bytes, "audio/wav")},
            headers={**worker_headers, "X-Worker-ID": "colab-l4-1"},
        )
        assert rep_comp.status_code == 200
        candidate_id = rep_comp.json()["track_id"]

        # Candidate starts in status='candidate' until committed
        cand_detail = await ac.get(f"/api/tracks/{candidate_id}")
        assert cand_detail.status_code == 200
        assert cand_detail.json()["status"] == "candidate"
        assert cand_detail.json()["parent_track_id"] == parent_track_id

        # Commit A/B candidate -> becomes immutable child track in 'ready' status
        committed = await ac.post(
            f"/api/tracks/{candidate_id}/commit-repaint",
            headers=ctx["headers"],
        )
        assert committed.status_code == 200
        assert committed.json()["status"] == "ready"

        # Lineage tree links parent -> child
        lineage = (await ac.get(f"/api/tracks/{candidate_id}")).json()["lineage"]
        lineage_ids = {n["id"] for n in lineage}
        assert parent_track_id in lineage_ids
        assert candidate_id in lineage_ids

        # 5. Demucs 4-stem split upload + Range stream + stems.zip + mix-state save/resume
        split = await ac.post(f"/api/tracks/{parent_track_id}/stems", headers=ctx["headers"])
        assert split.status_code == 202
        split_job_id = split.json()["id"]

        # Duplicate split while active returns 409
        dup_split = await ac.post(f"/api/tracks/{parent_track_id}/stems", headers=ctx["headers"])
        assert dup_split.status_code == 409

        split_claim = await ac.get("/api/worker/jobs/next?worker_id=colab-l4-1", headers=worker_headers)
        assert split_claim.status_code == 200
        assert split_claim.json()["job_id"] == split_job_id

        split_comp = await ac.post(
            f"/api/worker/jobs/{split_job_id}/complete",
            data={"worker_id": "colab-l4-1", "gpu_infer_ms": "7500", "upload_ms": "600"},
            files={
                "vocals": ("vocals.wav", wav_bytes, "audio/wav"),
                "drums": ("drums.wav", wav_bytes, "audio/wav"),
                "bass": ("bass.wav", wav_bytes, "audio/wav"),
                "other": ("other.wav", wav_bytes, "audio/wav"),
            },
            headers={**worker_headers, "X-Worker-ID": "colab-l4-1"},
        )
        assert split_comp.status_code == 200, split_comp.text
        assert set(split_comp.json()["stems"]) == {"vocals", "drums", "bass", "other"}

        # Stream vocals stem via HTTP 206
        stem_206 = await ac.get(
            f"/api/tracks/{parent_track_id}/stems/vocals/audio",
            headers={"Range": "bytes=0-511"},
        )
        assert stem_206.status_code == 206
        assert len(stem_206.content) == 512

        # Download stems.zip and verify all 4 non-empty WAV files inside
        zip_resp = await ac.get(f"/api/tracks/{parent_track_id}/stems.zip")
        assert zip_resp.status_code == 200
        with zipfile.ZipFile(io.BytesIO(zip_resp.content)) as zf:
            names = set(zf.namelist())
            assert names == {"vocals.wav", "drums.wav", "bass.wav", "other.wav"}
            for name in names:
                assert len(zf.read(name)) > 100

        # Save & reload mix-state verbatim
        mix_state = {
            "vocals": {"volume": 1.2, "muted": False, "solo": True},
            "drums": {"volume": 0.85, "muted": False, "solo": False},
            "bass": {"volume": 1.0, "muted": True, "solo": False},
            "other": {"volume": 0.7, "muted": False, "solo": False},
        }
        put_mix = await ac.put(
            f"/api/tracks/{parent_track_id}/mix-state",
            json=mix_state,
            headers=ctx["headers"],
        )
        assert put_mix.status_code == 200
        reloaded = await ac.get(f"/api/tracks/{parent_track_id}")
        assert reloaded.json()["stem_mix_state_json"] == mix_state

        # 6. Worker shutdown flag propagation (busy -> drain, idle -> shutdown)
        await ac.post(
            "/api/worker/heartbeat",
            json={"worker_id": "colab-l4-1", "gpu_model": "L4", "status": "busy", "active_job_id": "fake-active"},
            headers=worker_headers,
        )
        sd = await ac.post("/api/admin/worker/shutdown", headers=ctx["headers"])
        assert sd.status_code == 200
        hb_busy = await ac.post(
            "/api/worker/heartbeat",
            json={"worker_id": "colab-l4-1", "gpu_model": "L4", "status": "busy", "active_job_id": "fake-active"},
            headers=worker_headers,
        )
        assert hb_busy.json()["command"] == "drain"

        hb_idle = await ac.post(
            "/api/worker/heartbeat",
            json={"worker_id": "colab-l4-1", "gpu_model": "L4", "status": "online", "active_job_id": None},
            headers=worker_headers,
        )
        assert hb_idle.json()["command"] == "shutdown"
    finally:
        await ac.aclose()


@pytest.mark.asyncio
async def test_lease_expiry_auto_requeue_and_fair_user_scheduling(app) -> None:
    await create_user_in_db(app, email="heavy@example.com", password="HeavyPassword123!", role="user")
    await create_user_in_db(app, email="quick@example.com", password="QuickPassword123!", role="user")

    heavy, heavy_ctx = await login_and_enroll_mfa(app, "heavy@example.com", "HeavyPassword123!")
    quick, quick_ctx = await login_and_enroll_mfa(app, "quick@example.com", "QuickPassword123!")
    worker_headers = {"Authorization": f"Bearer {app.state.settings.worker_bearer_token}"}

    try:
        # Heavy user queues 3 jobs via batch; quick user queues 1 interactive job
        b_resp = await heavy.post(
            "/api/batches",
            json={
                "workspace_id": heavy_ctx["workspace_id"],
                "name": "Heavy Bulk Batch",
                "items": [
                    {"caption": "Track 1"},
                    {"caption": "Track 2"},
                    {"caption": "Track 3"},
                ],
            },
            headers=heavy_ctx["headers"],
        )
        assert b_resp.status_code == 202
        batch_id = b_resp.json()["id"]

        q_resp = await quick.post(
            "/api/jobs",
            json={"workspace_id": quick_ctx["workspace_id"], "caption": "Quick interactive track"},
            headers=quick_ctx["headers"],
        )
        assert q_resp.status_code == 202
        quick_job_id = q_resp.json()["job_ids"][0]

        # Claim #1 goes to heavy user (oldest queued), Claim #2 MUST go to quick user (fair round-robin!)
        c1 = await heavy.get("/api/worker/jobs/next?worker_id=w-fair", headers=worker_headers)
        assert c1.status_code == 200
        c1_id = c1.json()["job_id"]
        assert c1_id != quick_job_id

        c2 = await heavy.get("/api/worker/jobs/next?worker_id=w-fair", headers=worker_headers)
        assert c2.status_code == 200
        assert c2.json()["job_id"] == quick_job_id

        # Simulate worker crash on quick_job_id by backdating lease_expires_at -> next poll re-queues it!
        async with app.state.session_factory() as db:
            job = await db.get(Job, quick_job_id)
            assert job is not None
            job.lease_expires_at = utcnow() - timedelta(seconds=60)
            await db.commit()

        # Pause heavy batch so only re-queued quick_job_id is eligible
        pause = await heavy.post(f"/api/batches/{batch_id}/pause", headers=heavy_ctx["headers"])
        assert pause.status_code == 200
        assert pause.json()["status"] == "paused"

        reclaimed = await heavy.get("/api/worker/jobs/next?worker_id=w-fair-2", headers=worker_headers)
        assert reclaimed.status_code == 200
        assert reclaimed.json()["job_id"] == quick_job_id
        assert reclaimed.json()["attempt_count"] == 1

        # Cancel remaining queued jobs in heavy batch
        cancel = await heavy.post(
            f"/api/batches/{batch_id}/cancel-remaining",
            headers=heavy_ctx["headers"],
        )
        assert cancel.status_code == 200

        # Invalid CSV batch fails atomically with row errors and enqueues zero jobs
        bad_csv = "caption,bpm,duration\nValid Song,120,60\nBroken Song,999,60\n"
        csv_err = await heavy.post(
            "/api/batches",
            json={
                "workspace_id": heavy_ctx["workspace_id"],
                "name": "Bad CSV",
                "source_format": "csv",
                "csv_text": bad_csv,
            },
            headers=heavy_ctx["headers"],
        )
        assert csv_err.status_code == 422
        assert csv_err.json()["detail"]["row_errors"][0]["row"] == 3
    finally:
        await heavy.aclose()
        await quick.aclose()


@pytest.mark.asyncio
async def test_sse_isolation_cover_extend_seed_in_use_and_library_search(app) -> None:
    import asyncio

    await create_user_in_db(app, email="sse_a@example.com", password="SseUserAPassword1!", role="user")
    await create_user_in_db(app, email="sse_b@example.com", password="SseUserBPassword1!", role="user")

    user_a, ctx_a = await login_and_enroll_mfa(app, "sse_a@example.com", "SseUserAPassword1!")
    user_b, ctx_b = await login_and_enroll_mfa(app, "sse_b@example.com", "SseUserBPassword1!")
    worker_headers = {"Authorization": f"Bearer {app.state.settings.worker_bearer_token}"}
    wav_bytes = generate_wav_bytes(duration_sec=3.0)

    received_a: list[str] = []
    received_b: list[str] = []

    async def _collect(user_id: str, sink: list[str], count: int) -> None:
        async for chunk in app.state.sse_broker.subscribe(user_id, heartbeat_interval=0.2, max_events=count):
            sink.append(chunk)

    task_a = asyncio.create_task(_collect(ctx_a["user_id"], received_a, 3))
    task_b = asyncio.create_task(_collect(ctx_b["user_id"], received_b, 1))
    await asyncio.sleep(0.05)

    try:
        # Upload seed for User A and submit a cover job
        seed_r = await user_a.post(
            "/api/seeds",
            files={"file": ("hook.wav", wav_bytes, "audio/wav")},
            data={"title": "Vocal Hook Seed", "workspace_id": ctx_a["workspace_id"]},
            headers=ctx_a["headers"],
        )
        assert seed_r.status_code == 201
        seed_id = seed_r.json()["id"]

        cover_r = await user_a.post(
            "/api/jobs",
            json={
                "workspace_id": ctx_a["workspace_id"],
                "job_type": "cover",
                "title": "Acoustic Cover",
                "parent_seed_id": seed_id,
                "style_prompt": "indie folk acoustic",
                "cover_strength": 0.7,
            },
            headers=ctx_a["headers"],
        )
        assert cover_r.status_code == 202
        cover_job_id = cover_r.json()["job_ids"][0]

        # Seed deletion MUST be blocked (409 SEED_IN_USE) while cover job is active
        del_blocked = await user_a.delete(f"/api/seeds/{seed_id}", headers=ctx_a["headers"])
        assert del_blocked.status_code == 409
        assert del_blocked.json()["detail"]["code"] == "SEED_IN_USE"

        # Worker claims cover job, downloads seed input, completes
        cl = await user_a.get("/api/worker/jobs/next?worker_id=w-sse", headers=worker_headers)
        assert cl.status_code == 200
        assert cl.json()["job_id"] == cover_job_id
        inp = await user_a.get(f"/api/worker/jobs/{cover_job_id}/input?worker_id=w-sse", headers=worker_headers)
        assert inp.status_code == 200
        assert inp.content[:4] == b"RIFF"

        comp = await user_a.post(
            f"/api/worker/jobs/{cover_job_id}/complete",
            data={"worker_id": "w-sse", "gpu_infer_ms": "3000", "upload_ms": "120"},
            files={"audio": ("cover.wav", wav_bytes, "audio/wav")},
            headers={**worker_headers, "X-Worker-ID": "w-sse"},
        )
        assert comp.status_code == 200
        cover_track_id = comp.json()["track_id"]

        await asyncio.wait_for(task_a, timeout=2.0)
        task_b.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task_b

        joined_a = "".join(received_a)
        joined_b = "".join(received_b)
        assert cover_job_id in joined_a
        assert "completed" in joined_a
        assert cover_job_id not in joined_b

        # Extend cover track -> immutable child track with parent_track_id
        ext = await user_a.post(
            f"/api/tracks/{cover_track_id}/extend",
            json={"duration": 30, "lyrics": "[Outro]\nFading chords", "style_prompt": "indie folk"},
            headers=ctx_a["headers"],
        )
        assert ext.status_code == 202
        ext_job_id = ext.json()["id"]
        await user_a.get("/api/worker/jobs/next?worker_id=w-sse", headers=worker_headers)
        ext_comp = await user_a.post(
            f"/api/worker/jobs/{ext_job_id}/complete",
            data={"worker_id": "w-sse", "gpu_infer_ms": "2500", "upload_ms": "90"},
            files={"audio": ("ext.wav", wav_bytes, "audio/wav")},
            headers={**worker_headers, "X-Worker-ID": "w-sse"},
        )
        assert ext_comp.status_code == 200
        ext_track_id = ext_comp.json()["track_id"]

        # Library search & multi-facet filter
        search = await user_a.get("/api/tracks?q=Acoustic&operation=cover")
        assert search.status_code == 200
        assert [t["id"] for t in search.json()] == [cover_track_id]

        search_ext = await user_a.get("/api/tracks?operation=extend")
        assert [t["id"] for t in search_ext.json()] == [ext_track_id]
    finally:
        if not task_a.done():
            task_a.cancel()
        if not task_b.done():
            task_b.cancel()
        await user_a.aclose()
        await user_b.aclose()


@pytest.mark.asyncio
async def test_dismiss_failed_jobs_preserves_owner_isolation_stats_and_quotas(app) -> None:
    await create_user_in_db(app, email="u1@example.com", password="UserPassword123!", role="user")
    await create_user_in_db(app, email="u2@example.com", password="UserPassword123!", role="user")
    ac1, ctx1 = await login_and_enroll_mfa(app, "u1@example.com", "UserPassword123!")
    ac2, ctx2 = await login_and_enroll_mfa(app, "u2@example.com", "UserPassword123!")

    try:
        # Enqueue 3 jobs for u1 and 1 job for u2
        res1 = await ac1.post(
            "/api/jobs/generate",
            json={
                "workspace_id": ctx1["workspace_id"],
                "job_type": "text2music",
                "mode": "simple",
                "caption": "ambient synth test",
                "duration": 30,
                "batch_size": 3,
            },
            headers=ctx1["headers"],
        )
        assert res1.status_code == 202
        j1, j2, j3 = res1.json()["job_ids"]

        res2 = await ac2.post(
            "/api/jobs/generate",
            json={
                "workspace_id": ctx2["workspace_id"],
                "job_type": "text2music",
                "mode": "simple",
                "caption": "other user job",
                "duration": 30,
                "batch_size": 1,
            },
            headers=ctx2["headers"],
        )
        assert res2.status_code == 202
        other_job_id = res2.json()["job_ids"][0]

        # Cannot dismiss a queued job (409)
        r_conflict = await ac1.post(f"/api/jobs/{j1}/dismiss", headers=ctx1["headers"])
        assert r_conflict.status_code == 409

        # Mark j1, j2, and u2's job as failed in DB
        async with app.state.session_factory() as db:
            for jid in (j1, j2, other_job_id):
                row = await db.get(Job, jid)
                assert row is not None
                row.status = "failed"
                row.error_message = "Simulated worker failure"
            await db.commit()

        # Cross-user IDOR attempt returns 404
        r_idor = await ac1.post(f"/api/jobs/{other_job_id}/dismiss", headers=ctx1["headers"])
        assert r_idor.status_code == 404

        # Single dismiss transitions j1 -> dismissed (and idempotent on repeat)
        r_d1 = await ac1.post(f"/api/jobs/{j1}/dismiss", headers=ctx1["headers"])
        assert r_d1.status_code == 200
        assert r_d1.json()["status"] == "dismissed"
        r_d1_repeat = await ac1.post(f"/api/jobs/{j1}/dismiss", headers=ctx1["headers"])
        assert r_d1_repeat.status_code == 200
        assert r_d1_repeat.json()["status"] == "dismissed"

        # Bulk dismiss-failed dismisses remaining failed job j2 for u1 without touching j3 (queued) or u2's job
        r_bulk = await ac1.post(
            f"/api/jobs/dismiss-failed?workspace_id={ctx1['workspace_id']}",
            headers=ctx1["headers"],
        )
        assert r_bulk.status_code == 200
        assert r_bulk.json()["dismissed_count"] == 1

        # Verify stats still count failed + dismissed jobs (no stats/quota tampering)
        r_stats = await ac1.get("/api/stats/me")
        assert r_stats.status_code == 200
        assert r_stats.json()["jobs_total"] == 3
        assert r_stats.json()["failed_jobs"] == 2

        # Verify u2's failed job was untouched
        r_u2 = await ac2.get(f"/api/jobs/{other_job_id}")
        assert r_u2.status_code == 200
        assert r_u2.json()["status"] == "failed"
    finally:
        await ac1.aclose()
        await ac2.aclose()

