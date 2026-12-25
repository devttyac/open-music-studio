"""Tests for provider-agnostic serverless GPU wake adapter, DNS-pinned SSRF defense, HMAC+nonce signing, and routes."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import secrets
import socket

import httpx
import pytest
from sqlalchemy import select

from oms.config import Settings
from oms.models import AuditEvent, BatchJob, Job, WorkerHeartbeat, utcnow
from oms.serverless import (
    ServerlessWakeCoordinator,
    WebhookWakeAdapter,
    _build_pinned_request_target,
    _resolve_and_verify_public_host,
    sign_wake_payload,
    validate_serverless_wake_url,
)
from oms.sse import SSEBroker

from tests.conftest import create_user_in_db, login_and_enroll_mfa


def test_validate_serverless_wake_url_blocks_ssrf_and_insecure_urls() -> None:
    assert (
        validate_serverless_wake_url("https://demo--oms-wake.modal.run/wake")
        == "https://demo--oms-wake.modal.run/wake"
    )
    assert (
        validate_serverless_wake_url("http://127.0.0.1:8000/wake", allow_insecure_localhost=True)
        == "http://127.0.0.1:8000/wake"
    )

    for bad_url in (
        "",
        "http://example.modal.run/wake",
        "ftp://example.modal.run/wake",
        "https://user:pass@example.com/wake",
        "https://127.0.0.1/wake",
        "https://localhost/wake",
        "https://10.0.0.5/wake",
        "https://192.168.1.10/wake",
        "https://169.254.169.254/latest/meta-data",
        "https://" + ".".join(("100", "64", "0", "1")) + "/wake",
        "https://[::ffff:127.0.0.1]/wake",
        "https://[64:ff9b::10.0.0.1]/wake",
        "https://2130706433/wake",
        "https://0x7f000001/wake",
        "https://worker.local/wake",
        "https://service.internal/wake",
        "https://[::1]/wake",
    ):
        with pytest.raises(ValueError):
            validate_serverless_wake_url(bad_url, allow_insecure_localhost=False)


def test_build_pinned_request_target_handles_dns_ipv4_ipv6_and_idn() -> None:
    from anyio._core._sockets import idna2008_resolve

    target, host_hdr, ext = _build_pinned_request_target(
        "https://demo--oms-wake.modal.run:8443/wake", "93.184.216.34"
    )
    assert target == "https://93.184.216.34:8443/wake"
    assert host_hdr == "demo--oms-wake.modal.run:8443"
    assert ext == {"sni_hostname": "demo--oms-wake.modal.run"}
    assert isinstance(ext["sni_hostname"], str)
    # Regression guard: real anyio TLS calls idna2008_resolve(sni_hostname), which crashes on bytes.
    assert idna2008_resolve(ext["sni_hostname"]) == b"demo--oms-wake.modal.run"

    target_v4, host_v4, ext_v4 = _build_pinned_request_target(
        "https://93.184.216.34:443/wake", "93.184.216.34"
    )
    assert target_v4 == "https://93.184.216.34:443/wake"
    assert host_v4 == "93.184.216.34:443"
    assert ext_v4 == {}

    target_v6, host_v6, ext_v6 = _build_pinned_request_target(
        "https://[2606:2800:220:1:248:1893:25c8:1946]:8443/wake",
        "2606:2800:220:1:248:1893:25c8:1946",
    )
    assert target_v6 == "https://[2606:2800:220:1:248:1893:25c8:1946]:8443/wake"
    assert host_v6 == "[2606:2800:220:1:248:1893:25c8:1946]:8443"
    assert ext_v6 == {}

    target_idn, host_idn, ext_idn = _build_pinned_request_target(
        "https://b\u00fccher.example/wake", "93.184.216.34"
    )
    assert target_idn == "https://93.184.216.34/wake"
    assert host_idn == "xn--bcher-kva.example"
    assert ext_idn == {"sni_hostname": "xn--bcher-kva.example"}
    assert idna2008_resolve(ext_idn["sni_hostname"]) == b"xn--bcher-kva.example"


def test_resolve_and_verify_public_host_pins_public_and_blocks_private(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, type=0: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))],
    )
    assert _resolve_and_verify_public_host("example.modal.run", 443) == "93.184.216.34"

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, type=0: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", port)),
        ],
    )
    with pytest.raises(ValueError, match="non-public"):
        _resolve_and_verify_public_host("rebind.example", 443)

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, type=0: [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("64:ff9b::127.0.0.1", port, 0, 0))],
    )
    with pytest.raises(ValueError, match="non-public"):
        _resolve_and_verify_public_host("nat64.example", 443)


def test_settings_is_production_fails_closed_on_unknown_app_env() -> None:
    for prod_val in ("production", " production ", "prod", "staging", "prd", "live", "prod-eu", ""):
        cfg = Settings(
            app_env=prod_val,
            session_secret=secrets.token_hex(24),
            worker_bearer_token=secrets.token_hex(24),
        )
        assert cfg.is_production() is True
        with pytest.raises(ValueError, match="SERVERLESS_WAKE_TOKEN"):
            Settings(
                app_env=prod_val,
                session_secret=secrets.token_hex(24),
                worker_bearer_token=secrets.token_hex(24),
                serverless_provider="modal",
                serverless_wake_url="https://demo--oms-wake.modal.run/wake",
                serverless_wake_token="too-short",
            )

    for dev_val in ("development", "dev", "test", "testing", "local", " Testing "):
        cfg = Settings(
            app_env=dev_val,
            session_secret="x" * 40,
            worker_bearer_token="y" * 40,
        )
        assert cfg.is_production() is False

    with pytest.raises(ValueError, match="SERVERLESS_PROVIDER"):
        Settings(
            app_env="testing",
            session_secret="x" * 40,
            worker_bearer_token="y" * 40,
            serverless_provider="unknown",
        )


@pytest.mark.asyncio
async def test_webhook_wake_adapter_signs_hmac_nonce_streams_without_buffering_and_sanitizes_errors() -> None:
    token = "super-secret-wake-token-0123456789abcdef"
    captured: list[httpx.Request] = []
    body_consumed = False

    class _TrackingStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            nonlocal body_consumed
            body_consumed = True
            yield b"huge-unneeded-response-body"

        async def aclose(self) -> None:
            return None

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(202, stream=_TrackingStream())

    adapter = WebhookWakeAdapter(
        provider_name="modal",
        wake_url="https://demo--oms-wake.modal.run/wake",
        wake_token=token,
        transport=httpx.MockTransport(handler),
    )
    res = await adapter.wake(reason="job_enqueued", job_count=2)
    assert res.triggered is True
    assert res.status == "dispatched"
    assert body_consumed is False
    assert len(captured) == 1

    req = captured[0]
    assert "authorization" not in req.headers
    ts = req.headers["x-oms-timestamp"]
    nonce = req.headers["x-oms-nonce"]
    sig = req.headers["x-oms-signature"]
    assert len(nonce) >= 16
    assert sig == sign_wake_payload(token, ts, nonce, req.content)
    expected_sig = "sha256=" + hmac.new(
        token.encode("utf-8"), f"{ts}.{nonce}.".encode("utf-8") + req.content, hashlib.sha256
    ).hexdigest()
    assert sig == expected_sig
    payload = json.loads(req.content.decode("utf-8"))
    assert payload["event"] == "oms.worker.wake"
    assert payload["queued_jobs"] == 2
    assert payload["nonce"] == nonce

    # Error responses return generic category and never leak token
    def fail_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"boom while sending {token}")

    failing = WebhookWakeAdapter(
        provider_name="modal",
        wake_url="https://demo--oms-wake.modal.run/wake",
        wake_token=token,
        transport=httpx.MockTransport(fail_handler),
    )
    fail_res = await failing.wake(reason="job_enqueued", job_count=1)
    assert fail_res.triggered is False
    assert fail_res.status == "failed"
    assert fail_res.detail == "connection_error"
    assert token not in fail_res.detail


@pytest.mark.asyncio
async def test_webhook_wake_adapter_invalid_idn_returns_generic_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, type=0: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))],
    )
    bad_label = "a" * 70 + ".example"
    adapter = WebhookWakeAdapter(
        provider_name="webhook",
        wake_url=f"https://{bad_label}/wake",
        wake_token="wake-token-idn-check-0123456789abcdef",
    )
    res = await adapter.wake(reason="job_enqueued", job_count=1)
    assert res.triggered is False
    assert res.status == "failed"
    assert res.detail == "invalid_host"


@pytest.mark.asyncio
async def test_webhook_wake_adapter_refuses_redirects() -> None:
    def redirect_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "https://169.254.169.254/latest"})

    adapter = WebhookWakeAdapter(
        provider_name="webhook",
        wake_url="https://demo--oms-wake.modal.run/wake",
        wake_token="wake-token-redirect-check-0123456789",
        transport=httpx.MockTransport(redirect_handler),
    )
    res = await adapter.wake(reason="job_enqueued", job_count=1)
    assert res.triggered is False
    assert res.status == "failed"
    assert res.detail == "http_status_302"


@pytest.mark.asyncio
async def test_coordinator_backoff_race_safety_and_success_reset(app) -> None:
    should_fail = True
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if should_fail:
            return httpx.Response(503)
        return httpx.Response(202, json={"accepted": True})

    sse = SSEBroker()
    adapter = WebhookWakeAdapter(
        provider_name="modal",
        wake_url="https://demo--oms-wake.modal.run/wake",
        wake_token="wake-token-coord-test-0123456789",
        transport=httpx.MockTransport(handler),
    )
    coord = ServerlessWakeCoordinator(
        adapter=adapter,
        sse_broker=sse,
        cooldown_seconds=25,
        offline_threshold_seconds=45,
        failure_backoff_seconds=10.0,
    )
    events: list[str] = []
    event_payloads: list[dict] = []
    published_orig = sse.publish_global

    def capture_global(event_type: str, data: dict) -> None:
        if event_type == "worker_status":
            events.append(data.get("status", ""))
            event_payloads.append(dict(data))
        published_orig(event_type, data)

    sse.publish_global = capture_global  # type: ignore[method-assign]

    async with app.state.session_factory() as db:
        # First failure engages 10s backoff and emits waking -> wake_failed (without raw operator detail)
        failed = await coord.maybe_wake(db, reason="job_enqueued", job_count=1)
        assert failed.triggered is False
        assert failed.status == "failed"
        assert coord._consecutive_failures == 1
        assert events == ["waking", "wake_failed"]
        assert "detail" not in event_payloads[-1]
        assert calls == 1

        # Immediate retry inside backoff is coalesced
        backoff_coalesced = await coord.maybe_wake(db, reason="job_enqueued", job_count=1)
        assert backoff_coalesced.triggered is False
        assert backoff_coalesced.status == "coalesced"
        assert calls == 1

        # Consecutive failure doubles backoff (10 -> 20) and caps at cooldown_seconds (25)
        failed2 = await coord.maybe_wake(db, reason="manual_admin", job_count=0, force=True)
        assert failed2.status == "failed"
        assert coord._consecutive_failures == 2
        failed3 = await coord.maybe_wake(db, reason="manual_admin", job_count=0, force=True)
        assert failed3.status == "failed"
        assert coord._consecutive_failures == 3
        assert coord._retry_after_monotonic is not None

        # Force success resets consecutive failures and retry backoff
        should_fail = False
        forced = await coord.maybe_wake(db, reason="manual_admin", job_count=0, force=True)
        assert forced.triggered is True
        assert forced.status == "dispatched"
        assert coord._consecutive_failures == 0
        assert coord._retry_after_monotonic is None

        # Stale failure release returns False and must not clobber active reservation
        saved_res_id = coord._active_reservation_id
        assert await coord._release_cooldown_on_failure(saved_res_id - 1 if saved_res_id else 0) is False
        assert coord._active_reservation_id == saved_res_id

        # Subsequent call inside cooldown is coalesced
        second = await coord.maybe_wake(db, reason="job_enqueued", job_count=1)
        assert second.triggered is False
        assert second.status == "coalesced"

        # Background failure superseded by concurrent force=True emits NO stale offline flicker
        bg_started = asyncio.Event()
        bg_release = asyncio.Event()
        bg_events: list[str] = []

        def capture_bg(event_type: str, data: dict) -> None:
            if event_type == "worker_status":
                bg_events.append(data.get("status", ""))
            published_orig(event_type, data)

        class _ControlledAdapter(WebhookWakeAdapter):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.attempt = 0

            async def wake(self, *, reason: str, job_count: int = 1):
                self.attempt += 1
                if self.attempt == 1:
                    bg_started.set()
                    await bg_release.wait()
                    from oms.serverless import WakeResult

                    return WakeResult(False, "failed", self.provider_name, "http_status_503")
                from oms.serverless import WakeResult

                return WakeResult(True, "dispatched", self.provider_name, "HTTP 202")

        sse.publish_global = capture_bg  # type: ignore[method-assign]
        race_coord = ServerlessWakeCoordinator(
            adapter=_ControlledAdapter(
                provider_name="modal",
                wake_url="https://demo--oms-wake.modal.run/wake",
                wake_token="wake-token-race-test-0123456789abcdef",
                transport=httpx.MockTransport(handler),
            ),
            sse_broker=sse,
            cooldown_seconds=60,
            offline_threshold_seconds=45,
            failure_backoff_seconds=10.0,
        )
        bg_res = await race_coord.maybe_wake_background(db, reason="job_enqueued", job_count=1)
        assert bg_res.status == "dispatched"
        await bg_started.wait()
        # Concurrent force=True supersedes reservation #1
        race_forced = await race_coord.maybe_wake(db, reason="manual_admin", job_count=0, force=True)
        assert race_forced.status == "dispatched"
        bg_release.set()
        await asyncio.sleep(0.05)
        await race_coord.aclose()
        assert bg_events == ["waking", "waking"]

        # Fresh online worker heartbeat skips wake
        db.add(
            WorkerHeartbeat(
                worker_id="modal-l4-1",
                gpu_model="L4",
                status="online",
                last_seen_at=utcnow(),
            )
        )
        await db.commit()

        coord2 = ServerlessWakeCoordinator(
            adapter=adapter,
            sse_broker=sse,
            cooldown_seconds=60,
            offline_threshold_seconds=45,
        )
        online_res = await coord2.maybe_wake(db, reason="job_enqueued", job_count=1)
        assert online_res.triggered is False
        assert online_res.status == "already_online"


@pytest.mark.asyncio
async def test_job_create_batch_pause_resume_cooldown_audit_and_admin_wake(app) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(202, json={"accepted": True})

    adapter = WebhookWakeAdapter(
        provider_name="modal",
        wake_url="https://demo--oms-wake.modal.run/wake",
        wake_token="wake-token-route-test-0123456789",
        transport=httpx.MockTransport(handler),
    )
    app.state.wake_coordinator = ServerlessWakeCoordinator(
        adapter=adapter,
        sse_broker=app.state.sse_broker,
        cooldown_seconds=5,
        offline_threshold_seconds=45,
        resume_cooldown_seconds=120,
    )

    await create_user_in_db(app, email="user@example.com", password="UserPass123!@#", role="user")
    await create_user_in_db(app, email="admin@example.com", password="AdminPass123!@#", role="admin")

    user_ac, user_auth = await login_and_enroll_mfa(app, "user@example.com", "UserPass123!@#")
    admin_ac, admin_auth = await login_and_enroll_mfa(app, "admin@example.com", "AdminPass123!@#")
    try:
        sub = await user_ac.post(
            "/api/jobs",
            headers=user_auth["headers"],
            json={
                "workspace_id": user_auth["workspace_id"],
                "job_type": "text2music",
                "caption": "warm acoustic guitar",
                "instrumental": True,
                "duration": 20,
            },
        )
        assert sub.status_code == 202, sub.text
        await asyncio.sleep(0.05)
        await app.state.wake_coordinator.aclose()
        assert calls == 1

        # Fresh coordinator for create_batch + pause/resume audit & per-user 120s cooldown
        app.state.wake_coordinator = ServerlessWakeCoordinator(
            adapter=adapter,
            sse_broker=app.state.sse_broker,
            cooldown_seconds=5,
            offline_threshold_seconds=45,
            resume_cooldown_seconds=120,
        )
        created_batch = await user_ac.post(
            "/api/batches",
            headers=user_auth["headers"],
            json={
                "workspace_id": user_auth["workspace_id"],
                "name": "wake-batch",
                "items": [
                    {
                        "job_type": "text2music",
                        "caption": "piano melody",
                        "instrumental": True,
                        "duration": 20,
                    }
                ],
            },
        )
        assert created_batch.status_code == 202, created_batch.text
        active_batch_id = created_batch.json()["id"]
        await asyncio.sleep(0.05)
        await app.state.wake_coordinator.aclose()
        assert calls == 2

        # Pause and resume record audit events; reset cooldowns from batch create to test resume wake independently
        p1 = await user_ac.post(f"/api/batches/{active_batch_id}/pause", headers=user_auth["headers"])
        assert p1.status_code == 200, p1.text
        app.state.wake_coordinator._last_wake_monotonic = 0.0
        app.state.wake_coordinator._user_wake_monotonic.clear()
        r1 = await user_ac.post(f"/api/batches/{active_batch_id}/resume", headers=user_auth["headers"])
        assert r1.status_code == 200, r1.text
        await asyncio.sleep(0.05)
        await app.state.wake_coordinator.aclose()
        assert calls == 3

        # Rapid second pause/resume by same user is coalesced by 120s per-user resume cooldown
        p2 = await user_ac.post(f"/api/batches/{active_batch_id}/pause", headers=user_auth["headers"])
        assert p2.status_code == 200, p2.text
        app.state.wake_coordinator._last_wake_monotonic = 0.0
        r2 = await user_ac.post(f"/api/batches/{active_batch_id}/resume", headers=user_auth["headers"])
        assert r2.status_code == 200, r2.text
        await asyncio.sleep(0.05)
        await app.state.wake_coordinator.aclose()
        assert calls == 3

        async with app.state.session_factory() as db:
            actions = (await db.execute(select(AuditEvent.action))).scalars().all()
            assert "batch.paused" in actions
            assert "batch.resumed" in actions

        # Resuming a paused batch with 0 queued jobs skips wake
        async with app.state.session_factory() as db:
            empty_batch = BatchJob(
                owner_user_id=user_auth["user_id"],
                workspace_id=user_auth["workspace_id"],
                name="empty-resume",
                source_format="inline",
                status="paused",
                total_items=1,
                completed_items=1,
                failed_items=0,
            )
            db.add(empty_batch)
            await db.flush()
            db.add(
                Job(
                    owner_user_id=user_auth["user_id"],
                    workspace_id=user_auth["workspace_id"],
                    batch_job_id=empty_batch.id,
                    job_type="text2music",
                    engine_id="acestep15",
                    status="completed",
                    payload_json={},
                )
            )
            await db.commit()
            empty_batch_id = empty_batch.id

        app.state.wake_coordinator = ServerlessWakeCoordinator(
            adapter=adapter,
            sse_broker=app.state.sse_broker,
            cooldown_seconds=5,
            offline_threshold_seconds=45,
            resume_cooldown_seconds=120,
        )
        resumed = await user_ac.post(f"/api/batches/{empty_batch_id}/resume", headers=user_auth["headers"])
        assert resumed.status_code == 200, resumed.text
        await asyncio.sleep(0.05)
        await app.state.wake_coordinator.aclose()
        assert calls == 3

        # Normal user cannot call manual wake endpoint
        denied = await user_ac.post("/api/worker-control/wake", headers=user_auth["headers"])
        assert denied.status_code == 403

        # Admin can force manual wake and audit event is recorded
        ok = await admin_ac.post("/api/worker-control/wake", headers=admin_auth["headers"])
        assert ok.status_code == 202, ok.text
        body = ok.json()
        assert body["triggered"] is True
        assert body["status"] == "dispatched"
        assert calls == 4

        async with app.state.session_factory() as db:
            ev = (
                await db.execute(
                    select(AuditEvent).where(AuditEvent.action == "worker.wake_requested")
                )
            ).scalar_one_or_none()
            assert ev is not None
    finally:
        await user_ac.aclose()
        await admin_ac.aclose()


def test_validate_serverless_wake_url_rejects_parser_edge_chars() -> None:
    bad_urls = [
        "https://demo--oms-wake.modal.run\\@evil.example/wake",
        "https://demo--oms-wake.modal.run/wa ke",
        "https://demo--oms-wake.modal.run/wake\t",
        "https://demo--oms-wake.modal.run/wake\n",
        "https://demo--oms-wake.modal.run/wake\x00",
        "https://demo--oms-wake.modal.run/wake\x1f",
        "https://demo--oms-wake.modal.run/wake\x7f",
        "https://demo--oms-wake.modal.run/wake\x80",
        "https://demo--oms-wake.modal.run/wake\x9f",
        "https://local\xadhost/wake",
        "https://demo--oms-wake.modal.run/wake\u200b",
        "https://demo--oms-wake.modal.run/wake\ufeff",
        "https://0x7f\xad000001/wake",
        "https://2130706433\xad/wake",
    ]
    for bad in bad_urls:
        with pytest.raises(ValueError, match="forbidden characters"):
            validate_serverless_wake_url(bad)
    for idna_blocked in (
        "https://127\u30020\u30020\u30021/wake",
        "https://foo\u3002local/wake",
        "https://foo\u3002internal/wake",
    ):
        with pytest.raises(ValueError):
            validate_serverless_wake_url(idna_blocked)
    assert (
        validate_serverless_wake_url("https://demo--oms-wake.modal.run/wake")
        == "https://demo--oms-wake.modal.run/wake"
    )
    assert (
        validate_serverless_wake_url("https://demo--oms-wake.modal.run:443/wake")
        == "https://demo--oms-wake.modal.run:443/wake"
    )


@pytest.mark.asyncio
async def test_enqueue_and_batch_create_enforce_per_user_cooldown(app) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(202, json={"accepted": True})

    adapter = WebhookWakeAdapter(
        provider_name="modal",
        wake_url="https://demo--oms-wake.modal.run/wake",
        wake_token="wake-token-user-cooldown-0123456789",
        transport=httpx.MockTransport(handler),
    )
    app.state.wake_coordinator = ServerlessWakeCoordinator(
        adapter=adapter,
        sse_broker=app.state.sse_broker,
        cooldown_seconds=30,
        offline_threshold_seconds=45,
        resume_cooldown_seconds=120,
    )
    await create_user_in_db(app, email="cduser@example.com", password="UserPass123!@#", role="user")
    user_ac, user_auth = await login_and_enroll_mfa(app, "cduser@example.com", "UserPass123!@#")
    try:
        r1 = await user_ac.post(
            "/api/jobs",
            headers=user_auth["headers"],
            json={
                "workspace_id": user_auth["workspace_id"],
                "job_type": "text2music",
                "caption": "first track",
                "instrumental": True,
                "duration": 20,
            },
        )
        assert r1.status_code == 202, r1.text
        await asyncio.sleep(0.05)
        await app.state.wake_coordinator.aclose()
        assert calls == 1

        # Simulate global cooldown elapsed; per-user cooldown still coalesces second enqueue
        app.state.wake_coordinator._last_wake_monotonic = 0.0
        r2 = await user_ac.post(
            "/api/jobs",
            headers=user_auth["headers"],
            json={
                "workspace_id": user_auth["workspace_id"],
                "job_type": "text2music",
                "caption": "second track",
                "instrumental": True,
                "duration": 20,
            },
        )
        assert r2.status_code == 202, r2.text
        await asyncio.sleep(0.05)
        await app.state.wake_coordinator.aclose()
        assert calls == 1

        # Same per-user cooldown coalesces batch create
        app.state.wake_coordinator._last_wake_monotonic = 0.0
        b1 = await user_ac.post(
            "/api/batches",
            headers=user_auth["headers"],
            json={
                "workspace_id": user_auth["workspace_id"],
                "name": "cooldown-batch",
                "items": [
                    {
                        "job_type": "text2music",
                        "caption": "batch track",
                        "instrumental": True,
                        "duration": 20,
                    }
                ],
            },
        )
        assert b1.status_code == 202, b1.text
        await asyncio.sleep(0.05)
        await app.state.wake_coordinator.aclose()
        assert calls == 1
    finally:
        await user_ac.aclose()


@pytest.mark.asyncio
async def test_run_lease_reaper_once_auto_wakes_queued_jobs(app) -> None:
    from oms.main import _run_lease_reaper_once

    calls: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(202, json={"accepted": True})

    adapter = WebhookWakeAdapter(
        provider_name="modal",
        wake_url="https://demo--oms-wake.modal.run/wake",
        wake_token="wake-token-reaper-0123456789abcdef",
        transport=httpx.MockTransport(handler),
    )
    app.state.wake_coordinator = ServerlessWakeCoordinator(
        adapter=adapter,
        sse_broker=app.state.sse_broker,
        cooldown_seconds=30,
        offline_threshold_seconds=45,
    )

    # No queued jobs -> does not wake
    await _run_lease_reaper_once(app)
    await asyncio.sleep(0.05)
    await app.state.wake_coordinator.aclose()
    assert calls == []

    # Add a queued job with no online worker -> auto-wakes with reason=queued_jobs_reaper
    user, _ = await create_user_in_db(app, email="reaper@example.com", password="UserPass123!@#", role="user")
    user_ac, user_auth = await login_and_enroll_mfa(app, "reaper@example.com", "UserPass123!@#")
    try:
        async with app.state.session_factory() as db:
            db.add(
                Job(
                    owner_user_id=user.id,
                    workspace_id=user_auth["workspace_id"],
                    job_type="text2music",
                    engine_id="ace-step-1.5",
                    status="queued",
                    payload_json={},
                    max_attempts=3,
                )
            )
            await db.commit()

        await _run_lease_reaper_once(app)
        await asyncio.sleep(0.05)
        await app.state.wake_coordinator.aclose()
        assert len(calls) == 1
        assert calls[0]["reason"] == "queued_jobs_reaper"
        assert calls[0]["queued_jobs"] == 1

        # Active online worker skips wake even when cooldown has elapsed
        app.state.wake_coordinator._last_wake_monotonic = 0.0
        async with app.state.session_factory() as db:
            db.add(
                WorkerHeartbeat(
                    worker_id="reaper-live-1",
                    gpu_model="L4",
                    status="online",
                    last_seen_at=utcnow(),
                )
            )
            await db.commit()

        await _run_lease_reaper_once(app)
        await asyncio.sleep(0.05)
        await app.state.wake_coordinator.aclose()
        assert len(calls) == 1
    finally:
        await user_ac.aclose()


@pytest.mark.asyncio
async def test_run_lease_reaper_once_skips_paused_batch_jobs(app) -> None:
    from oms.main import _run_lease_reaper_once

    calls: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(202, json={"accepted": True})

    adapter = WebhookWakeAdapter(
        provider_name="modal",
        wake_url="https://demo--oms-wake.modal.run/wake",
        wake_token="wake-token-reaper-paused-0123456789",
        transport=httpx.MockTransport(handler),
    )
    app.state.wake_coordinator = ServerlessWakeCoordinator(
        adapter=adapter,
        sse_broker=app.state.sse_broker,
        cooldown_seconds=30,
        offline_threshold_seconds=45,
    )
    user, _ = await create_user_in_db(app, email="reaper-paused@example.com", password="UserPass123!@#", role="user")
    user_ac, user_auth = await login_and_enroll_mfa(app, "reaper-paused@example.com", "UserPass123!@#")
    try:
        async with app.state.session_factory() as db:
            batch = BatchJob(
                owner_user_id=user.id,
                workspace_id=user_auth["workspace_id"],
                name="paused-batch",
                status="paused",
                total_items=1,
            )
            db.add(batch)
            await db.flush()
            db.add(
                Job(
                    owner_user_id=user.id,
                    workspace_id=user_auth["workspace_id"],
                    batch_job_id=batch.id,
                    job_type="text2music",
                    engine_id="ace-step-1.5",
                    status="queued",
                    payload_json={},
                    max_attempts=3,
                )
            )
            await db.commit()

        await _run_lease_reaper_once(app)
        await asyncio.sleep(0.05)
        await app.state.wake_coordinator.aclose()
        assert calls == []
    finally:
        await user_ac.aclose()


@pytest.mark.asyncio
async def test_run_lease_reaper_once_skips_wake_when_disabled(app) -> None:
    from oms.main import _run_lease_reaper_once
    from oms.serverless import DisabledWakeAdapter

    app.state.wake_coordinator = ServerlessWakeCoordinator(
        adapter=DisabledWakeAdapter(),
        sse_broker=app.state.sse_broker,
    )
    user, _ = await create_user_in_db(app, email="reaper-off@example.com", password="UserPass123!@#", role="user")
    user_ac, user_auth = await login_and_enroll_mfa(app, "reaper-off@example.com", "UserPass123!@#")
    try:
        async with app.state.session_factory() as db:
            db.add(
                Job(
                    owner_user_id=user.id,
                    workspace_id=user_auth["workspace_id"],
                    job_type="text2music",
                    engine_id="ace-step-1.5",
                    status="queued",
                    payload_json={},
                    max_attempts=3,
                )
            )
            await db.commit()

        reaped = await _run_lease_reaper_once(app)
        assert reaped == 0
    finally:
        await user_ac.aclose()


@pytest.mark.asyncio
async def test_run_lease_reaper_respects_drain_admin_pause_terminal_batches_and_circuit_breaker(app) -> None:
    from oms.main import _run_lease_reaper_once

    calls: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(202, json={"accepted": True})

    adapter = WebhookWakeAdapter(
        provider_name="modal",
        wake_url="https://demo--oms-wake.modal.run/wake",
        wake_token="wake-token-reaper-cb-0123456789abcd",
        transport=httpx.MockTransport(handler),
    )
    app.state.wake_coordinator = ServerlessWakeCoordinator(
        adapter=adapter,
        sse_broker=app.state.sse_broker,
        cooldown_seconds=5,
        offline_threshold_seconds=45,
        reaper_max_consecutive_wakes=2,
    )
    user, _ = await create_user_in_db(app, email="reaper-cb@example.com", password="UserPass123!@#", role="user")
    user_ac, user_auth = await login_and_enroll_mfa(app, "reaper-cb@example.com", "UserPass123!@#")
    try:
        # 1. Terminal batch statuses (cancelled, partial_failed) are excluded
        async with app.state.session_factory() as db:
            for st in ("cancelled", "partial_failed"):
                b = BatchJob(
                    owner_user_id=user.id,
                    workspace_id=user_auth["workspace_id"],
                    name=f"batch-{st}",
                    status=st,
                    total_items=1,
                )
                db.add(b)
                await db.flush()
                db.add(
                    Job(
                        owner_user_id=user.id,
                        workspace_id=user_auth["workspace_id"],
                        batch_job_id=b.id,
                        job_type="text2music",
                        engine_id="ace-step-1.5",
                        status="queued",
                        payload_json={},
                        max_attempts=3,
                    )
                )
            await db.commit()

        await _run_lease_reaper_once(app)
        await asyncio.sleep(0.05)
        await app.state.wake_coordinator.aclose()
        assert calls == []

        # 2. Add standalone queued job + draining worker -> skipped
        async with app.state.session_factory() as db:
            db.add(
                Job(
                    owner_user_id=user.id,
                    workspace_id=user_auth["workspace_id"],
                    job_type="text2music",
                    engine_id="ace-step-1.5",
                    status="queued",
                    payload_json={},
                    max_attempts=3,
                )
            )
            db.add(
                WorkerHeartbeat(
                    worker_id="drain-worker-1",
                    gpu_model="L4",
                    status="online",
                    shutdown_requested_at=utcnow(),
                    last_seen_at=utcnow(),
                )
            )
            await db.commit()

        await _run_lease_reaper_once(app)
        await asyncio.sleep(0.05)
        await app.state.wake_coordinator.aclose()
        assert calls == []

        # 3. Worker goes offline, admin force_stop sets sticky pause -> skipped even after hold expires
        async with app.state.session_factory() as db:
            hb = await db.get(WorkerHeartbeat, "drain-worker-1")
            assert hb is not None
            await db.delete(hb)
            await db.commit()

        await app.state.wake_coordinator.force_stop(hold_seconds=0.0, emit_sse=False)
        await _run_lease_reaper_once(app)
        await asyncio.sleep(0.05)
        await app.state.wake_coordinator.aclose()
        assert calls == []

        # 4. Manual admin wake (force=True) clears sticky pause & counter; circuit breaker caps at 2
        async with app.state.session_factory() as db:
            manual = await app.state.wake_coordinator.maybe_wake(db, reason="admin_manual", force=True)
            assert manual.triggered is True
            assert len(calls) == 1

            # Two reaper wakes allowed (with backoff/cooldown elapsed)
            app.state.wake_coordinator._last_wake_monotonic = 0.0
            app.state.wake_coordinator._reaper_next_allowed_monotonic = 0.0
            await _run_lease_reaper_once(app)
            await asyncio.sleep(0.05)
            await app.state.wake_coordinator.aclose()
            assert len(calls) == 2

            app.state.wake_coordinator._last_wake_monotonic = 0.0
            app.state.wake_coordinator._reaper_next_allowed_monotonic = 0.0
            await _run_lease_reaper_once(app)
            await asyncio.sleep(0.05)
            await app.state.wake_coordinator.aclose()
            assert len(calls) == 3

            # 3rd reaper wake trips circuit breaker even after cooldown/backoff elapse
            app.state.wake_coordinator._last_wake_monotonic = 0.0
            app.state.wake_coordinator._reaper_next_allowed_monotonic = 0.0
            await _run_lease_reaper_once(app)
            await asyncio.sleep(0.05)
            await app.state.wake_coordinator.aclose()
            assert len(calls) == 3

            # Healthy online worker resets circuit breaker
            db.add(
                WorkerHeartbeat(
                    worker_id="recovered-worker-1",
                    gpu_model="L4",
                    status="online",
                    last_seen_at=utcnow(),
                )
            )
            await db.commit()
            res_online = await app.state.wake_coordinator.maybe_wake_from_reaper(db, job_count=1)
            assert res_online.status == "already_online"
            assert app.state.wake_coordinator._reaper_consecutive_wakes == 0
    finally:
        await user_ac.aclose()
