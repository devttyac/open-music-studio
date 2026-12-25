"""Tests for headless Google Colab API (`v1beta`) serverless wake adapter, hardening, and hard-stop routes."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import re
import tarfile
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from oms.colab_adapter import (
    COLAB_API_BASE,
    OAUTH_TOKEN_URL,
    ColabWakeAdapter,
    _NoRedirectWebSocketConnect,
    _OP_NAME_RE,
    _build_bootstrap_script,
    _build_kernel_launcher_code,
    _default_ws_launcher,
    _read_worker_file_safe,
    _scrub_all_secrets,
    validate_colab_connection_url,
)
from oms.config import Settings
from oms.models import AuditEvent
from oms.serverless import ServerlessWakeCoordinator, WakeResult, build_wake_coordinator
from oms.sse import SSEBroker

from tests.conftest import create_user_in_db, login_and_enroll_mfa

_SAMPLE_MANIFEST_BYTES = b'{"model.safetensors":"' + (b"a" * 64) + b'"}'
_SAMPLE_MANIFEST_SHA256 = hashlib.sha256(_SAMPLE_MANIFEST_BYTES).hexdigest()


def _base_colab_settings(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "app_env": "production",
        "session_secret": "s" * 32 + "1234567890abcdef",
        "worker_bearer_token": "w" * 32 + "abcdefghij012345",
        "serverless_provider": "colab",
        "colab_oauth_client_id": "client-id-1234567890.apps.googleusercontent.com",
        "colab_oauth_client_secret": "GOCSPX-ValidClientSecretValue12345",
        "colab_oauth_refresh_token": "1//0gValidRefreshTokenValue1234567890",
        "colab_public_worker_url": "https://worker.example.com",
        "colab_gpu_type": "L4",
        "colab_runtime_shape": "SHAPE_STANDARD",
        "colab_runtime_id": "oms-worker",
        "colab_worker_id": "colab-auto-1",
        "colab_weights_drive_file_id": "1AbCdEfGhIjKlMnOpQrStUvWxYz",
        "colab_drive_oauth_refresh_token": "1//0gSeparateDriveReadonlyToken12345",
        "colab_expected_manifest_sha256": _SAMPLE_MANIFEST_SHA256,
    }
    data.update(overrides)
    return data


def _make_worker_dir(tmp_path: Path) -> Path:
    d = tmp_path / "worker"
    d.mkdir()
    (d / "oms_worker.py").write_text("print('worker')\n", encoding="utf-8")
    (d / "requirements-gpu.txt").write_text("torch==2.5.1\n", encoding="utf-8")
    (d / "requirements-gpu-py313.txt").write_text("torch==2.6.0\n", encoding="utf-8")
    return d


def _load_bootstrap_namespace(tmp_path: Path) -> dict[str, Any]:
    script = _build_bootstrap_script()
    ns: dict[str, Any] = {"__name__": "oms_bootstrap_test"}
    exec(compile(script, "oms_bootstrap.py", "exec"), ns)
    ns["CACHE_DIR"] = tmp_path / "cache"
    ns["MANIFEST_DIR"] = tmp_path / "manifest"
    return ns


def test_colab_config_validation_and_alias_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = Settings(**_base_colab_settings())
    assert cfg.serverless_provider == "colab"
    assert cfg.serverless_wake_url is None
    assert cfg.serverless_wake_token is None

    broker = SSEBroker()
    coord = build_wake_coordinator(cfg, broker)
    assert coord.adapter.provider_name == "colab"
    assert coord.enabled is True

    # Blank Drive without explicit opt-in fails closed
    with pytest.raises(ValueError, match="COLAB_ALLOW_UNVERIFIED_WEIGHTS"):
        Settings(
            **_base_colab_settings(
                colab_weights_drive_file_id=None,
                colab_drive_oauth_refresh_token=None,
                colab_expected_manifest_sha256=None,
                colab_allow_unverified_weights=False,
            )
        )

    # Blank Drive WITH explicit opt-in succeeds
    cfg_hf = Settings(
        **_base_colab_settings(
            colab_weights_drive_file_id=None,
            colab_drive_oauth_refresh_token=None,
            colab_expected_manifest_sha256=None,
            colab_allow_unverified_weights=True,
        )
    )
    assert cfg_hf.colab_allow_unverified_weights is True

    # Drive mode requires BOTH separate drive token and manifest SHA pin
    with pytest.raises(ValueError):
        Settings(**_base_colab_settings(colab_drive_oauth_refresh_token=None))
    with pytest.raises(ValueError):
        Settings(**_base_colab_settings(colab_expected_manifest_sha256=None))

    # OMS_ACESTEP_COMMIT_SHA env alias propagates cleanly
    alt_sha = "b" * 40
    monkeypatch.setenv("OMS_ACESTEP_COMMIT_SHA", alt_sha)
    cfg_alias = Settings(**_base_colab_settings())
    assert cfg_alias.colab_acestep_commit_sha == alt_sha
    monkeypatch.delenv("OMS_ACESTEP_COMMIT_SHA")

    # Invalid enum/format values
    for bad in (
        {"colab_gpu_type": "RTX4090"},
        {"colab_runtime_shape": "SHAPE_GIANT"},
        {"colab_runtime_id": "BAD_ID"},
        {"colab_runtime_id": "-starts-dash"},
        {"colab_worker_id": "bad worker id"},
        {"colab_weights_drive_file_id": "short"},
        {"colab_expected_manifest_sha256": "not-sha256"},
        {"colab_acestep_commit_sha": "not-a-sha"},
        {"colab_oauth_refresh_token": "replace-with-real-token-1234567890"},
        {"colab_public_worker_url": "http://worker.example.com"},
    ):
        with pytest.raises(ValueError):
            Settings(**_base_colab_settings(**bad))


def test_validate_colab_connection_url_and_op_name_regex() -> None:
    assert (
        validate_colab_connection_url("https://abc123-496f.prod.googleusercontent.com/")
        == "https://abc123-496f.prod.googleusercontent.com"
    )
    assert (
        validate_colab_connection_url("https://8080-gpu-l4-s-abc123.asia-southeast1.prod.r.colab.dev")
        == "https://8080-gpu-l4-s-abc123.asia-southeast1.prod.r.colab.dev"
    )
    assert (
        validate_colab_connection_url("https://m-s-123.colab.research.google.com:443")
        == "https://m-s-123.colab.research.google.com:443"
    )
    assert (
        validate_colab_connection_url("https://runtime-1.colab.google.com")
        == "https://runtime-1.colab.google.com"
    )

    for bad_url in (
        "",
        "http://abc.prod.googleusercontent.com",
        "https://prod.googleusercontent.com",
        "https://other.googleusercontent.com",  # narrowed out!
        "https://prod.r.colab.dev",
        "https://evil.colab.dev",
        "https://abc.prod.r.colab.dev.evil.example.com",
        "https://evil.example.com",
        "https://prod.googleusercontent.com.evil.example.com",
        "https://user:" + "pass@" + "abc.prod.googleusercontent.com",
        "https://abc.prod.googleusercontent.com?redirect=https://evil.example.com",
        "https://abc.prod.googleusercontent.com#frag",
        "https://abc.prod.googleusercontent.com/foo/../bar",
        "https://abc.prod.googleusercontent.com/foo%2fbar",
        "https://abc.prod.googleusercontent.com/foo;bar",
        "https://abc.prod.googleusercontent.com:8443",
        "https://93.184.216.34",
        "https://abc.prod.googleusercontent.com\n",
        "https://abc.prod.googleusercontent.com\\@evil.example.com",
    ):
        with pytest.raises(ValueError):
            validate_colab_connection_url(bad_url)

    assert _OP_NAME_RE.fullmatch("operations/op-123.abc_1")
    for bad_op in ("operations/..", "operations/.", "operations/../runtimes", "other/op-1", "operations/"):
        assert not _OP_NAME_RE.fullmatch(bad_op)


def test_secret_scrubbing_encoded_forms() -> None:
    secret = '1//0gToken/"quoted"&val'
    raw_msg = f"err raw={secret} url={urllib.parse.quote(secret, safe='')} json={json.dumps(secret)[1:-1]} b64={base64.b64encode(secret.encode()).decode()}"
    scrubbed = _scrub_all_secrets(raw_msg, [secret])
    assert secret not in scrubbed
    assert urllib.parse.quote(secret, safe="") not in scrubbed
    assert json.dumps(secret)[1:-1] not in scrubbed
    assert base64.b64encode(secret.encode()).decode() not in scrubbed
    assert scrubbed.count("[REDACTED]") == 4


def test_read_worker_file_safe_blocks_symlink_and_unexpected_name(tmp_path: Path) -> None:
    wdir = _make_worker_dir(tmp_path)
    secret_file = tmp_path / "secret.txt"
    secret_file.write_text("TOP_SECRET", encoding="utf-8")
    (wdir / "oms_worker.py").unlink()
    (wdir / "oms_worker.py").symlink_to(secret_file)

    with pytest.raises(OSError):
        _read_worker_file_safe(wdir, "oms_worker.py")

    with pytest.raises(ValueError):
        _read_worker_file_safe(wdir, "../secret.txt")


def test_bootstrap_tar_extraction_manifest_pin_and_drive_redirect(tmp_path: Path) -> None:
    ns = _load_bootstrap_namespace(tmp_path)

    # 1. Valid archive with pinned manifest extracts and swaps cleanly
    valid_tar = tmp_path / "valid.tar"
    with tarfile.open(valid_tar, "w") as tf:
        for name, data in (("model-manifest.json", _SAMPLE_MANIFEST_BYTES), ("model.safetensors", b"weights")):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))

    staging = ns["_safe_extract_tar"](valid_tar)
    ns["_install_verified_cache"](staging, _SAMPLE_MANIFEST_SHA256)
    assert (ns["MANIFEST_DIR"] / "model-manifest.json").read_bytes() == _SAMPLE_MANIFEST_BYTES
    assert (ns["CACHE_DIR"] / "model.safetensors").read_bytes() == b"weights"
    assert not (ns["CACHE_DIR"] / "model-manifest.json").exists()

    # 2. Mismatched manifest SHA pin fails closed
    staging_bad = ns["_safe_extract_tar"](valid_tar)
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        ns["_install_verified_cache"](staging_bad, "0" * 64)

    # 3. Tar path traversal, backslash, and symlink members rejected
    for bad_name, member_type in (
        ("../escape.txt", tarfile.REGTYPE),
        ("sub\\evil.txt", tarfile.REGTYPE),
        ("/abs.txt", tarfile.REGTYPE),
        ("link.txt", tarfile.SYMTYPE),
    ):
        bad_tar = tmp_path / f"bad_{abs(hash(bad_name))}.tar"
        with tarfile.open(bad_tar, "w") as tf:
            info = tarfile.TarInfo(bad_name)
            info.type = member_type
            if member_type == tarfile.SYMTYPE:
                info.linkname = "/etc/passwd"
            else:
                info.size = 1
            tf.addfile(info, io.BytesIO(b"x") if member_type == tarfile.REGTYPE else None)
        with pytest.raises(ValueError):
            ns["_safe_extract_tar"](bad_tar)

    # 4. Member count cap & total extracted byte cap enforced
    with pytest.raises(ValueError, match="member count cap"):
        ns["_safe_extract_tar"](valid_tar, max_members=1)
    with pytest.raises(ValueError, match="size cap|byte cap"):
        ns["_safe_extract_tar"](valid_tar, max_member_bytes=4)

    # 5. Drive redirect handler rejects non-Google / HTTP and strips Authorization cross-origin
    rh = ns["_SafeGoogleRedirectHandler"]()
    orig_req = urllib.request.Request(
        "https://www.googleapis.com/drive/v3/files/abc123456789?alt=media",
        headers={"Authorization": "Bearer secret"},
    )
    with pytest.raises(ValueError, match="non-HTTPS"):
        rh.redirect_request(orig_req, None, 302, "Found", {}, "http://dl.googleusercontent.com/file")
    with pytest.raises(ValueError, match="non-Google"):
        rh.redirect_request(orig_req, None, 302, "Found", {}, "https://evil.example.com/file")
    red_req = rh.redirect_request(
        orig_req, None, 302, "Found", {}, "https://doc-1.googleusercontent.com/download"
    )
    assert red_req is not None
    assert not red_req.has_header("Authorization")

    # 6. HTML virus-scan interstitial rejected
    class _HtmlResp:
        headers = {"Content-Type": "text/html; charset=utf-8"}

        def __enter__(self) -> "_HtmlResp":
            return self

        def __exit__(self, *args: Any) -> None:
            pass

    class _FakeOpener:
        def open(self, req: Any, timeout: int = 600) -> _HtmlResp:  # noqa: ARG002
            return _HtmlResp()

    with pytest.raises(ValueError, match="HTML interstitial"):
        ns["_download_drive_archive"](
            "1AbCdEfGhIjKlMnOpQrStUvWxYz",
            "ya29.drive-only-token",
            _SAMPLE_MANIFEST_SHA256,
            opener=_FakeOpener(),
        )


def test_launcher_code_cleans_env_file_on_spawn_error() -> None:
    env_name = ".oms_env_" + ("a" * 24) + ".json"
    code = _build_kernel_launcher_code(env_name)
    assert "os.chmod(_p, 0o600)" in code
    assert "os.unlink(_p)" in code
    assert "os.path.abspath('oms_bootstrap.py')" in code
    assert "b64decode" not in code
    with pytest.raises(ValueError):
        _build_kernel_launcher_code("../bad.json")


def test_no_redirect_websocket_aborts_redirects() -> None:
    conn = _NoRedirectWebSocketConnect("wss://r1.prod.googleusercontent.com/api/kernels/1/channels")
    sentinel = RuntimeError("redirect refused")
    assert conn.process_redirect(sentinel) is sentinel


@pytest.mark.asyncio
async def test_default_ws_launcher_rejects_bad_scheme_host_and_query() -> None:
    with pytest.raises(ValueError):
        await _default_ws_launcher("ws://abc.prod.googleusercontent.com/api/kernels/1/channels", "tok", "pass")
    with pytest.raises(ValueError):
        await _default_ws_launcher("wss://evil.example.com/api/kernels/1/channels", "tok", "pass")
    with pytest.raises(ValueError):
        await _default_ws_launcher("wss://r1.prod.googleusercontent.com/api/kernels/1/channels?x=1", "tok", "pass")
    with pytest.raises(ValueError):
        await _default_ws_launcher("wss://r1.prod.googleusercontent.com/api/kernels/1/channels#frag", "tok", "pass")
    with pytest.raises(ValueError):
        await _default_ws_launcher("wss://r1.prod.googleusercontent.com/api/kernels/1/channels;p=1", "tok", "pass")


@pytest.mark.asyncio
async def test_colab_adapter_wake_golden_contract_and_token_isolation(tmp_path: Path) -> None:
    """Lane A sanitized golden contract test verifying separate drive.readonly token isolation."""
    wdir = _make_worker_dir(tmp_path)
    state: dict[str, Any] = {"get_count": 0, "oauth_tokens_requested": [], "uploaded": {}}
    captured_code: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.method == "POST" and url == OAUTH_TOKEN_URL:
            body_text = request.content.decode("utf-8")
            state["oauth_tokens_requested"].append(body_text)
            if "refresh-drive-only-12345" in body_text:
                return httpx.Response(200, json={"access_token": "ya29.drive-readonly-only", "token_type": "Bearer"})
            return httpx.Response(200, json={"access_token": "ya29.colab-control-only", "token_type": "Bearer"})
        if request.method == "GET" and url.startswith(f"{COLAB_API_BASE}/runtimes/oms-worker"):
            state["get_count"] += 1
            if state["get_count"] == 1:
                return httpx.Response(404)
            # Sanitized Google Colab v1beta Runtime contract fixture
            return httpx.Response(
                200,
                json={
                    "name": "runtimes/oms-worker",
                    "runtimeSpec": {"variant": "VARIANT_GPU", "accelerator": "L4", "shape": "SHAPE_STANDARD"},
                    "connectionInfo": {
                        "url": "https://r2.prod.googleusercontent.com",
                        "token": "proxy-tok-456",
                        "expireTime": "2026-12-24T12:00:00Z",
                    },
                },
            )
        if request.method == "POST" and "/v1beta/runtimes?" in url:
            body = json.loads(request.content.decode("utf-8"))
            assert body["runtimeSpec"] == {
                "variant": "VARIANT_GPU",
                "accelerator": "L4",
                "shape": "SHAPE_STANDARD",
            }
            # Sanitized Google Colab v1beta Operation contract fixture
            return httpx.Response(200, json={"name": "operations/op-123", "done": False})
        if request.method == "GET" and "/v1beta/operations/op-123:wait" in url:
            return httpx.Response(200, json={"name": "operations/op-123", "done": True, "error": {"code": 6}})
        if request.method == "PUT" and "/api/contents/" in url:
            fname = url.rsplit("/", 1)[-1]
            state["uploaded"][fname] = json.loads(request.content.decode("utf-8"))["content"]
            return httpx.Response(201, json={"status": "ok"})
        if request.method == "POST" and url.endswith("/api/kernels"):
            return httpx.Response(201, json={"id": "kernel-xyz-9", "name": "python3", "execution_state": "idle"})
        return httpx.Response(404)

    async def fake_ws(ws_url: str, proxy_token: str, code: str) -> None:  # noqa: ARG001
        captured_code.append(code)

    adapter = ColabWakeAdapter(
        client_id="client-id-1234567890",
        client_secret="client-secret-1234567890",
        refresh_token="refresh-colab-control-12345",
        drive_refresh_token="refresh-drive-only-12345",
        public_worker_url="https://worker.example.com",
        worker_token="worker-bearer-token-1234567890",
        weights_drive_file_id="1AbCdEfGhIjKlMnOpQrStUvWxYz",
        expected_manifest_sha256=_SAMPLE_MANIFEST_SHA256,
        worker_files_dir=wdir,
        transport=httpx.MockTransport(handler),
        ws_launcher=fake_ws,
    )
    res = await adapter.wake(reason="job_queued", job_count=1)
    assert res == WakeResult(triggered=True, status="dispatched", provider="colab", detail="runtime:oms-worker")
    assert state["get_count"] == 2
    assert len(state["oauth_tokens_requested"]) == 2
    # Zero secrets embedded in kernel execute_request code
    assert "worker-bearer-token-1234567890" not in captured_code[0]
    assert "ya29.drive-readonly-only" not in captured_code[0]
    assert "ya29.colab-control-only" not in captured_code[0]
    # Ephemeral .oms_env_*.json uploaded via Contents API with separate drive.readonly token
    env_files = [k for k in state["uploaded"] if k.startswith(".oms_env_") and k.endswith(".json")]
    assert len(env_files) == 1
    env_payload = json.loads(state["uploaded"][env_files[0]])
    assert env_payload["COLAB_DRIVE_ACCESS_TOKEN"] == "ya29.drive-readonly-only"
    assert env_payload["COLAB_DRIVE_ACCESS_TOKEN"] != "ya29.colab-control-only"
    assert env_payload["COLAB_EXPECTED_MANIFEST_SHA256"] == _SAMPLE_MANIFEST_SHA256


@pytest.mark.asyncio
async def test_force_stop_cancels_in_flight_background_wake(app, tmp_path: Path) -> None:
    started = asyncio.Event()
    cancelled = asyncio.Event()
    stop_called = asyncio.Event()

    class _SlowAdapter:
        provider_name = "colab"
        enabled = True

        async def wake(self, *, reason: str, job_count: int = 1) -> WakeResult:  # noqa: ARG002
            started.set()
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                cancelled.set()
                raise
            return WakeResult(triggered=True, status="dispatched", provider="colab")

        async def stop(self) -> WakeResult:
            stop_called.set()
            return WakeResult(triggered=True, status="dispatched", provider="colab", detail="runtime_deleted")

    coord = ServerlessWakeCoordinator(adapter=_SlowAdapter(), sse_broker=app.state.sse_broker)  # type: ignore[arg-type]
    async with app.state.session_factory() as db:
        res = await coord.maybe_wake_background(db, reason="job_queued", job_count=1)
        assert res.triggered is True
        await asyncio.wait_for(started.wait(), timeout=2.0)

        stop_res = await coord.force_stop(hold_seconds=30.0)
        assert stop_res.triggered is True
        assert cancelled.is_set()
        assert stop_called.is_set()

        # Non-admin re-wake immediately after force_stop is held back (coalesced)
        held = await coord.maybe_wake_background(db, reason="job_queued", job_count=1)
        assert held.triggered is False
        assert held.status == "coalesced"


@pytest.mark.asyncio
async def test_shutdown_routes_scope_worker_id_and_force_stop(app, tmp_path: Path) -> None:
    wdir = _make_worker_dir(tmp_path)
    stop_calls = {"count": 0}

    async def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.method == "POST" and url == OAUTH_TOKEN_URL:
            return httpx.Response(200, json={"access_token": "ya29.tok"})
        if request.method == "DELETE" and url == f"{COLAB_API_BASE}/runtimes/oms-worker":
            stop_calls["count"] += 1
            return httpx.Response(204)
        return httpx.Response(404)

    adapter = ColabWakeAdapter(
        client_id="client-id-1234567890",
        client_secret="client-secret-1234567890",
        refresh_token="refresh-token-1234567890",
        public_worker_url="https://worker.example.com",
        worker_token="worker-bearer-token-1234567890",
        allow_unverified_weights=True,
        worker_files_dir=wdir,
        transport=httpx.MockTransport(handler),
    )
    coord = ServerlessWakeCoordinator(adapter=adapter, sse_broker=app.state.sse_broker)
    app.state.wake_coordinator = coord

    await create_user_in_db(app, email="admin@example.com", password="StrongAdminPass!99", role="admin")
    admin_ac, admin_auth = await login_and_enroll_mfa(app, "admin@example.com", "StrongAdminPass!99")
    try:
        # Targeting a non-Colab worker_id must NOT delete COLAB_RUNTIME_ID
        r_other = await admin_ac.post(
            "/api/worker-control/shutdown?worker_id=local-gpu-1&force=true",
            headers=admin_auth["headers"],
        )
        assert r_other.status_code == 200, r_other.text
        assert r_other.json()["status"] == "offline"
        assert stop_calls["count"] == 0

        r1 = await admin_ac.post("/api/worker-control/shutdown?force=true", headers=admin_auth["headers"])
        assert r1.status_code == 200, r1.text
        assert r1.json()["status"] == "stopped"
        assert r1.json()["serverless_stop"]["detail"] == "runtime_deleted"
        assert stop_calls["count"] == 1

        r2 = await admin_ac.post("/api/admin/worker/shutdown?force=true", headers=admin_auth["headers"])
        assert r2.status_code == 200, r2.text
        assert r2.json()["status"] == "stopped"
        assert stop_calls["count"] == 2
    finally:
        await admin_ac.aclose()

    async with app.state.session_factory() as db:
        evts = (
            await db.execute(
                select(AuditEvent).where(
                    AuditEvent.action.in_(("worker.shutdown_requested", "admin.worker_shutdown_requested"))
                )
            )
        ).scalars().all()
        assert len(evts) == 3


@pytest.mark.asyncio
async def test_default_ws_launcher_session_id_and_execute_envelope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import oms.colab_adapter as ca

    captured: dict[str, Any] = {}

    class _FakeWS:
        def __init__(self, url: str, **kwargs: Any) -> None:
            captured["url"] = url
            captured["headers"] = kwargs.get("additional_headers") or {}
            captured["proxy"] = kwargs.get("proxy")
            captured["sent"] = []
            self._msg_id = ""

        async def __aenter__(self) -> "_FakeWS":
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        async def send(self, payload: str) -> None:
            msg = json.loads(payload)
            captured["sent"].append(msg)
            self._msg_id = msg["header"]["msg_id"]

        async def recv(self) -> str:
            return json.dumps(
                {
                    "header": {"msg_type": "execute_reply"},
                    "parent_header": {"msg_id": self._msg_id},
                    "content": {"status": "ok"},
                }
            )

    monkeypatch.setattr(ca, "_resolve_and_verify_public_host", lambda *a, **kw: "203.0.113.10")
    monkeypatch.setattr(ca, "_NoRedirectWebSocketConnect", _FakeWS)

    await _default_ws_launcher(
        "wss://8080-gpu-l4-s-abc123.asia-southeast1.prod.r.colab.dev/api/kernels/k-1/channels",
        "proxy-tok-secret-1234",
        "print('hello')",
    )

    parsed = urllib.parse.urlparse(captured["url"])
    qs = urllib.parse.parse_qs(parsed.query)
    assert "session_id" in qs and len(qs["session_id"][0]) == 36
    assert captured["headers"]["X-Colab-Runtime-Proxy-Token"] == "proxy-tok-secret-1234"
    assert captured["headers"]["X-Colab-Client-Agent"] == "oms"
    assert captured["proxy"] is None
    assert len(captured["sent"]) == 1
    env = captured["sent"][0]
    assert env["header"]["session"] == qs["session_id"][0]
    assert "date" in env["header"] and "T" in env["header"]["date"]
    assert env["buffers"] == []
    assert env["content"]["code"] == "print('hello')"


@pytest.mark.asyncio
async def test_colab_retries_once_on_failed_precondition_error_9(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Contract regression for live Colab v1beta FAILED_PRECONDITION (gRPC code 9).

    Observed live on 2026-12-25T15:21:39Z (after shutdown at 15:19:09Z), with subsequent
    retry returning 202 Accepted at 15:22:44Z.
    """
    import oms.colab_adapter as ca

    wdir = tmp_path / "worker"
    wdir.mkdir()
    (wdir / "oms_worker.py").write_text("print('worker')\n", encoding="utf-8")
    (wdir / "requirements-gpu.txt").write_text("", encoding="utf-8")
    (wdir / "requirements-gpu-py313.txt").write_text("", encoding="utf-8")

    async def _noop_ws(_url: str, _token: str, _code: str) -> None:
        return None

    sleep_calls: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        sleep_calls.append(delay)

    monkeypatch.setattr(ca.asyncio, "sleep", _fake_sleep)

    async def _run_case(
        op_errors: list[dict[str, Any] | None],
        *,
        runtime_appears_on_get: int = 999,
        retry_delay: float = 0.0,
    ):
        create_calls = {"count": 0}
        request_ids: list[str] = []
        get_calls = {"count": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url).split("?", 1)[0]
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(str(request.url)).query)
            if request.method == "POST" and url == OAUTH_TOKEN_URL:
                return httpx.Response(200, json={"access_token": "tok-1"})
            if request.method == "GET" and url == f"{COLAB_API_BASE}/runtimes/oms-worker":
                get_calls["count"] += 1
                if get_calls["count"] >= runtime_appears_on_get:
                    return httpx.Response(
                        200,
                        json={
                            "state": "RUNNING",
                            "connectionInfo": {
                                "url": "https://8080-gpu-l4-s-abc123.asia-southeast1.prod.r.colab.dev",
                                "token": "proxy-tok-refetched",
                            },
                        },
                    )
                return httpx.Response(404)
            if request.method == "POST" and url == f"{COLAB_API_BASE}/runtimes":
                idx = create_calls["count"]
                create_calls["count"] += 1
                request_ids.append(qs.get("requestId", [""])[0])
                err = op_errors[idx]
                if err is not None:
                    return httpx.Response(200, json={"done": True, "error": err})
                return httpx.Response(
                    200,
                    json={
                        "done": True,
                        "response": {
                            "connectionInfo": {
                                "url": "https://8080-gpu-l4-s-abc123.asia-southeast1.prod.r.colab.dev",
                                "token": "proxy-tok-xyz",
                            }
                        },
                    },
                )
            if request.method == "PUT" and "/api/contents/" in url:
                return httpx.Response(201, json={"ok": True})
            if request.method == "POST" and url.endswith("/api/kernels"):
                return httpx.Response(201, json={"id": "k-1"})
            return httpx.Response(404)

        adapter = ColabWakeAdapter(
            client_id="client-id-1234567890",
            client_secret="client-secret-1234567890",
            refresh_token="refresh-token-1234567890",
            public_worker_url="https://worker.example.com",
            worker_token="worker-bearer-token-1234567890",
            allow_unverified_weights=True,
            worker_files_dir=wdir,
            precondition_retry_delay_seconds=retry_delay,
            transport=httpx.MockTransport(handler),
            ws_launcher=_noop_ws,
        )
        res = await adapter.wake(reason="test", job_count=1)
        return res, create_calls["count"], request_ids

    # 1. Transient code 9 -> sleeps configured delay, retries once with distinct requestId, succeeds
    res_ok, attempts_ok, rids_ok = await _run_case([{"code": 9, "message": "FAILED_PRECONDITION"}, None], retry_delay=12.0)
    assert res_ok.triggered is True
    assert res_ok.status == "dispatched"
    assert attempts_ok == 2
    assert len(set(rids_ok)) == 2 and all(rids_ok)
    assert sleep_calls == [12.0]

    # 2. Code 9 where runtime appears during sleep -> re-fetches and skips second POST
    sleep_calls.clear()
    res_refetch, attempts_refetch, _ = await _run_case(
        [{"code": 9, "message": "FAILED_PRECONDITION"}],
        runtime_appears_on_get=2,
        retry_delay=5.0,
    )
    assert res_refetch.triggered is True
    assert attempts_refetch == 1
    assert sleep_calls == [5.0]

    # 3. Persistent code 9 -> bounded to exactly 2 attempts, then fails
    res_fail, attempts_fail, _ = await _run_case([{"code": 9}, {"code": 9}])
    assert res_fail.triggered is False
    assert res_fail.status == "failed"
    assert res_fail.detail == "colab_operation_error_9"
    assert attempts_fail == 2

    # 4. Non-9 error (e.g. code 8 RESOURCE_EXHAUSTED) -> does NOT retry
    res_other, attempts_other, _ = await _run_case([{"code": 8}])
    assert res_other.triggered is False
    assert res_other.status == "failed"
    assert res_other.detail == "colab_operation_error_8"
    assert attempts_other == 1

    # 5. Non-finite or out-of-range delay rejected
    for bad_delay in (float("inf"), float("nan"), -1.0, 61.0):
        with pytest.raises(ValueError, match="precondition_retry_delay_seconds"):
            ColabWakeAdapter(
                client_id="client-id-1234567890",
                client_secret="client-secret-1234567890",
                refresh_token="refresh-token-1234567890",
                public_worker_url="https://worker.example.com",
                worker_token="worker-bearer-token-1234567890",
                allow_unverified_weights=True,
                worker_files_dir=wdir,
                precondition_retry_delay_seconds=bad_delay,
            )
