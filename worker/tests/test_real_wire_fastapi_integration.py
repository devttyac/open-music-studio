"""Real-wire FastAPI <-> WorkerClient integration test (L3 contract verification).

Drives the REAL synchronous `WorkerClient` + `run_worker_loop` against the REAL
FastAPI application (`oms.main:create_app`) via `httpx.ASGITransport` with live
SQLite WAL, real `ffmpeg`, real StruQ envelopes, real bearer auth, and real
bare-stem uploads — zero backend mocks.
"""

from __future__ import annotations

import asyncio
import sys
import threading
from pathlib import Path
from typing import Any

import httpx
import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKER_DIR = REPO_ROOT / "worker"
BACKEND_DIR = REPO_ROOT / "backend"

if str(WORKER_DIR) not in sys.path:
    sys.path.insert(0, str(WORKER_DIR))
if BACKEND_DIR.exists() and str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

try:
    import pyotp
    from oms.config import Settings
    from oms.main import create_app
    from oms.models import Base, UsageQuota, User, Workspace
    from oms.security import hash_password

    BACKEND_AVAILABLE = True
except Exception:
    BACKEND_AVAILABLE = False

from oms_worker import (  # noqa: E402
    EngineExecutionError,
    EngineRouter,
    GpuTelemetry,
    MockEngine,
    WorkerClient,
    WorkerConfig,
    WorkerJob,
    extract_struq_fields,
    run_worker_loop,
)

pytestmark = pytest.mark.skipif(
    not BACKEND_AVAILABLE,
    reason="Backend package `oms` and its runtime dependencies must be installed to run real-wire integration test.",
)


class _SyncASGITransport(httpx.BaseTransport):
    """Bridges synchronous httpx.Client to async httpx.ASGITransport on one dedicated event loop."""

    def __init__(self, app: Any) -> None:
        self._app = app
        self._closed = False
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True)
        self._thread.start()
        self._async_transport = httpx.ASGITransport(app=app)
        self._lifespan_cm = app.router.lifespan_context(app)
        self._run(self._lifespan_cm.__aenter__())

    def _run(self, coro: Any) -> Any:
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result(timeout=30.0)

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        # Bridge synchronous streaming request bodies (SyncByteStream) to async ASGITransport.
        raw_body = request.read()
        async_req = httpx.Request(
            method=request.method,
            url=request.url,
            headers=request.headers,
            content=raw_body,
        )

        async def _send() -> httpx.Response:
            resp = await self._async_transport.handle_async_request(async_req)
            body = await resp.aread()
            return httpx.Response(
                status_code=resp.status_code,
                headers=resp.headers,
                content=body,
                request=request,
            )

        return self._run(_send())

    def close(self) -> None:
        # Shared across user_client and worker_client; torn down explicitly via shutdown().
        return None

    def shutdown(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._run(self._lifespan_cm.__aexit__(None, None, None))
            self._run(self._async_transport.aclose())
        finally:
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join(timeout=5.0)
            self._loop.close()


class _StruQVerifyingMockEngine(MockEngine):
    """MockEngine subclass that enforces StruQ extraction on ACE-Step tasks just like AceStep15Engine."""

    def __init__(self) -> None:
        self.seen_struq_prompts: list[str] = []

    def run(self, job: WorkerJob, input_path: Path | None, output_dir: Path) -> Any:
        if job.job_type in {"text2music", "cover", "repaint", "extend"}:
            struq = extract_struq_fields(job.payload)
            self.seen_struq_prompts.append(struq.caption)
            if struq.caption == "FORCE_WORKER_FAIL":
                raise EngineExecutionError("SIMULATED_OOM", "Simulated GPU OOM for fail_job check", retryable=False)
        return super().run(job, input_path, output_dir)


def _seed_admin_and_authenticate(transport: _SyncASGITransport, app: Any) -> tuple[httpx.Client, str]:
    """Create an admin user, complete TOTP MFA enrollment, and return authenticated client + workspace_id."""
    admin_email = "admin@example.com"
    admin_pass = "StrongAdminPass123!"

    async def _seed() -> str:
        async with app.state.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with app.state.session_factory() as db:
            user = User(
                email=admin_email,
                display_name="Test Admin",
                password_hash=hash_password(admin_pass),
                role="admin",
                is_active=True,
                mfa_required=True,
            )
            db.add(user)
            await db.flush()
            db.add(UsageQuota(user_id=user.id))
            ws = Workspace(owner_user_id=user.id, name="Default Studio", is_default=True)
            db.add(ws)
            await db.commit()
            return ws.id

    workspace_id = transport._run(_seed())

    user_client = httpx.Client(base_url="http://testserver", transport=transport)
    login = user_client.post("/api/auth/login", json={"email": admin_email, "password": admin_pass})
    assert login.status_code == 200, login.text
    csrf = login.json()["csrf_token"]
    user_client.headers["X-CSRF-Token"] = csrf

    enroll = user_client.post("/api/auth/mfa/enroll")
    assert enroll.status_code == 200, enroll.text
    totp_secret = enroll.json()["secret_manual"]
    code = pyotp.TOTP(totp_secret).now()

    verify = user_client.post("/api/auth/mfa/verify", json={"code": code})
    assert verify.status_code == 200, verify.text
    verify_body = verify.json()
    assert verify_body["mfa_verified"] is True
    if verify_body.get("csrf_token"):
        user_client.headers["X-CSRF-Token"] = verify_body["csrf_token"]
    return user_client, workspace_id


def test_real_wire_worker_to_fastapi_end_to_end(tmp_path: Path) -> None:
    worker_token = "tok_real_wire_integration_secret_48bytes_0123456789"
    cfg_kwargs: dict[str, Any] = {
        "database_url": f"sqlite+aiosqlite:///{tmp_path / 'oms.db'}",
        "storage_root": str(tmp_path / "storage"),
        "session_secret": "a" * 64,
        "worker_bearer_token": worker_token,
        "cookie_secure": False,
        "enable_background_tasks": False,
    }
    # Support optional mfa_encryption_key if added by Track 1
    if "mfa_encryption_key" in Settings.model_fields:
        cfg_kwargs["mfa_encryption_key"] = "b" * 64

    app = create_app(Settings(**cfg_kwargs))
    transport = _SyncASGITransport(app)
    user_client: httpx.Client | None = None

    try:
        user_client, workspace_id = _seed_admin_and_authenticate(transport, app)

        worker_cfg = WorkerConfig(
            base_url="http://127.0.0.1:8000",
            token=worker_token,
            worker_id="real-wire-l4-1",
            poll_wait_seconds=0,
            heartbeat_interval_seconds=0.5,
            allow_insecure_localhost=True,
        )
        engine = _StruQVerifyingMockEngine()
        router = EngineRouter([engine])

        with WorkerClient(worker_cfg, transport=transport) as worker_client:
            # 1. Submit text2music job through real FastAPI API (creates StruQ envelope)
            gen_resp = user_client.post(
                "/api/jobs/generate",
                json={
                    "workspace_id": workspace_id,
                    "job_type": "text2music",
                    "mode": "simple",
                    "caption": "warm acoustic guitar sunset",
                    "duration": 15,
                    "batch_size": 1,
                },
            )
            assert gen_resp.status_code == 202, gen_resp.text
            gen_job_id = gen_resp.json()["job_ids"][0]

            # Run 1 worker loop iteration: heartbeat + poll + StruQ text2music + complete
            summary1 = run_worker_loop(
                worker_client,
                router,
                unassign_fn=lambda: None,
                telemetry_fn=lambda: GpuTelemetry(gpu_model="L4", vram_used_mb=2048, vram_total_mb=24576),
                max_iterations=1,
            )
            assert summary1 == {"jobs_completed": 1, "jobs_failed": 0, "shutdown_triggered": False}
            assert engine.seen_struq_prompts == ["warm acoustic guitar sunset"]

            job_after = user_client.get(f"/api/jobs/{gen_job_id}")
            assert job_after.status_code == 200
            assert job_after.json()["status"] == "completed"

            tracks = user_client.get("/api/tracks").json()
            assert len(tracks) == 1
            track_id = tracks[0]["id"]

            # 2. Submit stem_split job and verify 4 bare stems upload cleanly
            stem_resp = user_client.post(f"/api/tracks/{track_id}/stems", json={"force": False})
            assert stem_resp.status_code in {200, 202}, stem_resp.text

            summary2 = run_worker_loop(
                worker_client,
                router,
                unassign_fn=lambda: None,
                telemetry_fn=lambda: GpuTelemetry(gpu_model="L4", vram_used_mb=4096, vram_total_mb=24576),
                max_iterations=1,
            )
            assert summary2 == {"jobs_completed": 1, "jobs_failed": 0, "shutdown_triggered": False}

            track_detail = user_client.get(f"/api/tracks/{track_id}").json()
            stem_names = {s["stem_name"] for s in track_detail["stems"]}
            assert stem_names == {"vocals", "drums", "bass", "other"}

            # 3. Submit a job that triggers fail_job on the worker
            fail_submit = user_client.post(
                "/api/jobs/generate",
                json={
                    "workspace_id": workspace_id,
                    "job_type": "text2music",
                    "mode": "simple",
                    "caption": "FORCE_WORKER_FAIL",
                    "duration": 15,
                    "batch_size": 1,
                },
            )
            assert fail_submit.status_code == 202
            fail_job_id = fail_submit.json()["job_ids"][0]

            summary3 = run_worker_loop(
                worker_client,
                router,
                unassign_fn=lambda: None,
                max_iterations=1,
            )
            assert summary3 == {"jobs_completed": 0, "jobs_failed": 1, "shutdown_triggered": False}
            failed_job = user_client.get(f"/api/jobs/{fail_job_id}").json()
            assert failed_job["status"] == "failed"
            assert failed_job["error_code"] == "SIMULATED_OOM"

            # 4. Trigger admin remote GPU shutdown via /api/worker-control/shutdown
            sd_resp = user_client.post("/api/worker-control/shutdown", params={"worker_id": "real-wire-l4-1"})
            assert sd_resp.status_code == 200, sd_resp.text

            unassign_called = False

            def _mark_unassign() -> None:
                nonlocal unassign_called
                unassign_called = True

            summary4 = run_worker_loop(
                worker_client,
                router,
                unassign_fn=_mark_unassign,
                max_iterations=2,
            )
            assert unassign_called is True
            assert summary4["shutdown_triggered"] is True

            # 5. Shutdown -> restart regression: a fresh worker session with the SAME worker_id
            # (uptime_sec=0, status="online") must receive command="continue" (no re-shutdown loop!).
            restarted_unassigned = False

            def _mark_restarted_unassign() -> None:
                nonlocal restarted_unassigned
                restarted_unassigned = True

            summary5 = run_worker_loop(
                worker_client,
                router,
                unassign_fn=_mark_restarted_unassign,
                max_iterations=1,
            )
            assert restarted_unassigned is False
            assert summary5["shutdown_triggered"] is False
    finally:
        if user_client is not None:
            user_client.close()
        transport.shutdown()
