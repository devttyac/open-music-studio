"""Unit tests for pure-Python Modal serverless worker verification, replay defense, manifest pinning, and HTTP handler."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
from pathlib import Path
from typing import Any

import pytest

from modal_worker import (
    APT_FFMPEG_VERSION,
    APT_GIT_VERSION,
    BASE_IMAGE_REF,
    DEFAULT_MAX_SKEW_SECONDS,
    DEFAULT_WAKE_DEDUP_SECONDS,
    MAX_WAKE_BODY_BYTES,
    _MAX_SEEN_NONCES,
    _SHARED_NONCE_PRUNE_QUEUE,
    _generate_manifest_for_cache,
    _prune_and_record_nonce,
    build_modal_worker_env,
    check_and_record_shared_nonce,
    handle_wake_http_request,
    prune_expired_shared_state,
    validate_wake_payload,
    verify_manifest_file_sha256,
    verify_wake_request,
)
from oms_worker import verify_model_weight_manifest


def _sign(secret: str, ts: str, nonce: str, body: bytes) -> str:
    return "sha256=" + hmac.new(
        secret.encode("utf-8"),
        f"{ts}.{nonce}.".encode("utf-8") + body,
        hashlib.sha256,
    ).hexdigest()


class _FakeRequest:
    def __init__(self, headers: dict[str, str], chunks: list[bytes], delay_seconds: float = 0.0) -> None:
        self.headers = {k.lower(): v for k, v in headers.items()}
        self._chunks = chunks
        self._delay_seconds = delay_seconds

    async def stream(self):
        for chunk in self._chunks:
            if self._delay_seconds > 0:
                await asyncio.sleep(self._delay_seconds)
            yield chunk


def test_pinned_base_image_and_apt_versions() -> None:
    assert "@sha256:" in BASE_IMAGE_REF
    assert len(APT_GIT_VERSION.strip()) > 0
    assert len(APT_FFMPEG_VERSION.strip()) > 0
    assert DEFAULT_MAX_SKEW_SECONDS == 30


def test_verify_wake_request_hmac_nonce_replay_and_malformed_headers() -> None:
    secret = "wake-secret-token-for-modal-tests-0123456789"
    body = b'{"event":"oms.worker.wake","reason":"job_enqueued","queued_jobs":1}'
    now_ts = int(time.time())
    ts = str(now_ts)
    nonce = "abcDEF_0123456789-nonce"
    sig = _sign(secret, ts, nonce, body)
    seen: dict[str, int] = {}

    ok, reason = verify_wake_request(
        signature=sig,
        timestamp=ts,
        nonce=nonce,
        body=body,
        expected_token=secret,
        now_ts=now_ts,
        seen_nonces=seen,
    )
    assert ok is True
    assert reason == "ok"

    # Replaying the exact same nonce within the skew window is rejected
    assert verify_wake_request(
        signature=sig,
        timestamp=ts,
        nonce=nonce,
        body=body,
        expected_token=secret,
        now_ts=now_ts,
        seen_nonces=seen,
    ) == (False, "replayed_nonce")

    # Empty and weak secrets fail closed
    assert verify_wake_request(
        signature=sig,
        timestamp=ts,
        nonce="fresh_nonce_0123456789",
        body=body,
        expected_token="",
        now_ts=now_ts,
        seen_nonces={},
    ) == (False, "wake_secret_not_configured")
    for weak in ("short", "changeme-" + "x" * 30, "a" * 40):
        assert verify_wake_request(
            signature=sig,
            timestamp=ts,
            nonce="fresh_nonce_0123456789",
            body=body,
            expected_token=weak,
            now_ts=now_ts,
            seen_nonces={},
        ) == (False, "weak_wake_secret")

    # Oversized body rejected
    assert verify_wake_request(
        signature=sig,
        timestamp=ts,
        nonce="fresh_nonce_0123456789",
        body=b"x" * (MAX_WAKE_BODY_BYTES + 1),
        expected_token=secret,
        now_ts=now_ts,
        seen_nonces={},
    ) == (False, "body_too_large")

    # Non-ASCII signature and Unicode digits never raise TypeError/ValueError
    assert verify_wake_request(
        signature="sha256=caf\u00e9",
        timestamp=ts,
        nonce="fresh_nonce_0123456789",
        body=body,
        expected_token=secret,
        now_ts=now_ts,
        seen_nonces={},
    ) == (False, "invalid_hmac_signature")
    assert verify_wake_request(
        signature=sig,
        timestamp="\u00b2\u00b2\u00b2",
        nonce="fresh_nonce_0123456789",
        body=body,
        expected_token=secret,
        now_ts=now_ts,
        seen_nonces={},
    ) == (False, "invalid_timestamp")
    assert verify_wake_request(
        signature=sig,
        timestamp="9" * 5000,
        nonce="fresh_nonce_0123456789",
        body=body,
        expected_token=secret,
        now_ts=now_ts,
        seen_nonces={},
    ) == (False, "invalid_timestamp")

    # Stale/future timestamp (>30s default) rejected
    assert verify_wake_request(
        signature=_sign(secret, str(now_ts - 45), "fresh_nonce_0123456789", body),
        timestamp=str(now_ts - 45),
        nonce="fresh_nonce_0123456789",
        body=body,
        expected_token=secret,
        now_ts=now_ts,
        seen_nonces={},
    ) == (False, "timestamp_out_of_range")

    # Tampered body rejected
    assert verify_wake_request(
        signature=sig,
        timestamp=ts,
        nonce=nonce,
        body=body + b" ",
        expected_token=secret,
        now_ts=now_ts,
        seen_nonces={},
    ) == (False, "invalid_hmac_signature")


def test_validate_wake_payload_and_nonce_eviction_and_shared_store() -> None:
    nonce = "abcDEF_0123456789-nonce"
    good = json.dumps({"event": "oms.worker.wake", "reason": "job_enqueued", "nonce": nonce}).encode("utf-8")
    assert validate_wake_payload(good, nonce) == (True, "ok")
    assert validate_wake_payload(b"not-json", nonce) == (False, "invalid_json_payload")
    assert validate_wake_payload(b"[]", nonce) == (False, "invalid_payload_type")
    assert validate_wake_payload(
        json.dumps({"event": "other.event", "nonce": nonce}).encode("utf-8"), nonce
    ) == (False, "invalid_wake_event")
    assert validate_wake_payload(
        json.dumps({"event": "oms.worker.wake", "nonce": "different_nonce_1234"}).encode("utf-8"), nonce
    ) == (False, "nonce_mismatch")

    now_ts = int(time.time())
    oldest = "nonce_0000_0123456789"
    store: dict[str, int] = {
        f"nonce_{i:04d}_0123456789": now_ts - (_MAX_SEEN_NONCES - i) for i in range(_MAX_SEEN_NONCES)
    }
    assert _prune_and_record_nonce("nonce_new_0123456789", now_ts, 3600, store) is True
    assert len(store) == _MAX_SEEN_NONCES
    assert "nonce_new_0123456789" in store
    assert oldest not in store

    # Shared nonce store rejects replay, invalid key, and evicts oldest entry at cap without oms:nonce_index
    _SHARED_NONCE_PRUNE_QUEUE.clear()
    shared: dict[str, Any] = {}
    assert check_and_record_shared_nonce("oms:nonce_index", now_ts, 30, shared) is False
    assert check_and_record_shared_nonce("shared_first_012345", now_ts, 30, shared) is True
    assert check_and_record_shared_nonce("shared_first_012345", now_ts, 30, shared) is False
    assert "n:shared_first_012345" in shared
    assert "oms:nonce_index" not in shared
    _SHARED_NONCE_PRUNE_QUEUE.clear()
    capped_shared: dict[str, Any] = {}
    for i in range(_MAX_SEEN_NONCES + 5):
        assert check_and_record_shared_nonce(f"s_{i:04d}_0123456789", now_ts + i, 3600, capped_shared) is True
    assert "n:s_0000_0123456789" not in capped_shared
    assert f"n:s_{_MAX_SEEN_NONCES + 4:04d}_0123456789" in capped_shared


@pytest.mark.asyncio
async def test_handle_wake_http_request_status_codes() -> None:
    secret = "wake-secret-http-handler-tests-0123456789"
    now_ts = int(time.time())
    ts = str(now_ts)
    spawned: list[int] = []

    class _DummyCall:
        object_id = "fc-test-123"

    def _spawn():
        spawned.append(1)
        return _DummyCall()

    nonce_ok = "nonce_valid_0123456789"
    body_ok = json.dumps({"event": "oms.worker.wake", "reason": "job_enqueued", "nonce": nonce_ok}).encode("utf-8")
    sig_ok = _sign(secret, ts, nonce_ok, body_ok)
    shared: dict[str, Any] = {}

    # 202 accepted
    st, payload = await handle_wake_http_request(
        _FakeRequest(
            {"x-oms-signature": sig_ok, "x-oms-timestamp": ts, "x-oms-nonce": nonce_ok},
            [body_ok],
        ),
        expected_token=secret,
        spawn_fn=_spawn,
        seen_nonces={},
        shared_nonces=shared,
        now_ts=now_ts,
    )
    assert st == 202
    assert payload == {"accepted": True, "call_id": "fc-test-123"}
    assert len(spawned) == 1

    # 401 on shared-store replay (even with fresh in-memory dict simulating cold start)
    st, payload = await handle_wake_http_request(
        _FakeRequest(
            {"x-oms-signature": sig_ok, "x-oms-timestamp": ts, "x-oms-nonce": nonce_ok},
            [body_ok],
        ),
        expected_token=secret,
        spawn_fn=_spawn,
        seen_nonces={},
        shared_nonces=shared,
        now_ts=now_ts,
    )
    assert st == 401
    assert payload == {"error": "unauthorized"}
    assert len(spawned) == 1

    # 401 missing headers & bad signature
    st, _ = await handle_wake_http_request(
        _FakeRequest({}, [body_ok]),
        expected_token=secret,
        spawn_fn=_spawn,
        seen_nonces={},
        now_ts=now_ts,
    )
    assert st == 401

    st, _ = await handle_wake_http_request(
        _FakeRequest(
            {"x-oms-signature": "sha256=" + "0" * 64, "x-oms-timestamp": ts, "x-oms-nonce": "nonce_bad_sig_012345"},
            [body_ok],
        ),
        expected_token=secret,
        spawn_fn=_spawn,
        seen_nonces={},
        now_ts=now_ts,
    )
    assert st == 401

    # 400 invalid event / nonce mismatch
    nonce_bad_ev = "nonce_bad_evt_01234567"
    body_bad_ev = json.dumps({"event": "wrong.event", "nonce": nonce_bad_ev}).encode("utf-8")
    st, payload = await handle_wake_http_request(
        _FakeRequest(
            {"x-oms-signature": _sign(secret, ts, nonce_bad_ev, body_bad_ev), "x-oms-timestamp": ts, "x-oms-nonce": nonce_bad_ev},
            [body_bad_ev],
        ),
        expected_token=secret,
        spawn_fn=_spawn,
        seen_nonces={},
        now_ts=now_ts,
    )
    assert st == 400
    assert payload == {"error": "invalid_request"}

    # 413 oversized Content-Length, huge digit-count Content-Length, and oversized stream
    st, _ = await handle_wake_http_request(
        _FakeRequest(
            {
                "content-length": "9" * 5000,
                "x-oms-signature": sig_ok,
                "x-oms-timestamp": ts,
                "x-oms-nonce": "nonce_cl_huge_012345",
            },
            [],
        ),
        expected_token=secret,
        spawn_fn=_spawn,
        seen_nonces={},
        now_ts=now_ts,
    )
    assert st == 413

    st, _ = await handle_wake_http_request(
        _FakeRequest(
            {
                "content-length": str(MAX_WAKE_BODY_BYTES + 1),
                "x-oms-signature": sig_ok,
                "x-oms-timestamp": ts,
                "x-oms-nonce": "nonce_cl_big_01234567",
            },
            [],
        ),
        expected_token=secret,
        spawn_fn=_spawn,
        seen_nonces={},
        now_ts=now_ts,
    )
    assert st == 413

    st, _ = await handle_wake_http_request(
        _FakeRequest(
            {"x-oms-signature": sig_ok, "x-oms-timestamp": ts, "x-oms-nonce": "nonce_strm_big_012345"},
            [b"a" * (MAX_WAKE_BODY_BYTES + 1)],
        ),
        expected_token=secret,
        spawn_fn=_spawn,
        seen_nonces={},
        now_ts=now_ts,
    )
    assert st == 413

    # 408 slow request body read timeout
    st, payload = await handle_wake_http_request(
        _FakeRequest(
            {"x-oms-signature": sig_ok, "x-oms-timestamp": ts, "x-oms-nonce": "nonce_slow_0123456789"},
            [b"{"],
            delay_seconds=0.2,
        ),
        expected_token=secret,
        spawn_fn=_spawn,
        seen_nonces={},
        now_ts=now_ts,
        body_timeout_seconds=0.05,
    )
    assert st == 408
    assert payload == {"error": "request_timeout"}

    # 401 on 5000-digit X-OMS-Timestamp (no HTTP 500 ValueError)
    st, payload = await handle_wake_http_request(
        _FakeRequest(
            {"x-oms-signature": sig_ok, "x-oms-timestamp": "9" * 5000, "x-oms-nonce": "nonce_ts_big_0123456"},
            [body_ok],
        ),
        expected_token=secret,
        spawn_fn=_spawn,
        seen_nonces={},
        now_ts=now_ts,
    )
    assert st == 401
    assert payload == {"error": "unauthorized"}

    # Concurrent requests sharing one nonce store keep every recorded nonce
    conc_shared: dict[str, Any] = {}

    async def _send_one(idx: int) -> tuple[int, dict[str, Any]]:
        n = f"conc_nonce_{idx:04d}_012345"
        b = json.dumps({"event": "oms.worker.wake", "reason": "job_enqueued", "nonce": n}).encode("utf-8")
        return await handle_wake_http_request(
            _FakeRequest(
                {"x-oms-signature": _sign(secret, ts, n, b), "x-oms-timestamp": ts, "x-oms-nonce": n},
                [b],
            ),
            expected_token=secret,
            spawn_fn=_spawn,
            seen_nonces={},
            shared_nonces=conc_shared,
            now_ts=now_ts,
        )

    results = await asyncio.gather(*[_send_one(i) for i in range(10)])
    assert all(code == 202 for code, _ in results)
    assert len([k for k in conc_shared if k.startswith("n:")]) == 10
    assert "oms:nonce_index" not in conc_shared
    # Worker-side wake dedup ensures only 1 GPU spawn inside the dedup window
    assert sum(1 for _, p in results if not p.get("deduplicated")) == 1
    assert sum(1 for _, p in results if p.get("deduplicated") is True) == 9
    assert len(spawned) == 2


class _FakeModalDict(dict):
    """Test double implementing modal.Dict.put(..., skip_if_exists=True)."""

    def __init__(self) -> None:
        super().__init__()
        self.put_calls: list[tuple[str, bool]] = []
        self.fail_on_put: Exception | None = None

    def put(self, key: str, value: Any, skip_if_exists: bool = False) -> bool:
        self.put_calls.append((key, skip_if_exists))
        if self.fail_on_put is not None:
            raise self.fail_on_put
        if skip_if_exists and key in self:
            return False
        self[key] = value
        return True


@pytest.mark.asyncio
async def test_atomic_modal_dict_dedup_and_transient_503_errors() -> None:
    _SHARED_NONCE_PRUNE_QUEUE.clear()
    secret = "wake-secret-atomic-modal-dict-0123456789"
    now_ts = int(time.time())
    ts = str(now_ts)
    fake_dict = _FakeModalDict()
    spawn_calls: list[int] = []

    class _DummyCall:
        object_id = "fc-atomic-1"

    def _spawn():
        spawn_calls.append(1)
        return _DummyCall()

    # Atomic put(skip_if_exists=True) used and no shared index key created
    assert check_and_record_shared_nonce("atomic_nonce_012345", now_ts, 30, fake_dict) is True
    assert check_and_record_shared_nonce("atomic_nonce_012345", now_ts, 30, fake_dict) is False
    assert ("n:atomic_nonce_012345", True) in fake_dict.put_calls
    assert "oms:nonce_index" not in fake_dict

    # Bounded inline pruning removes at most 8 expired entries per call
    for i in range(12):
        old_key = f"n:old_{i:02d}_0123456789"
        fake_dict[old_key] = now_ts - 500
        _SHARED_NONCE_PRUNE_QUEUE[old_key] = now_ts - 500
    assert check_and_record_shared_nonce("prune_trigger_012345", now_ts, 30, fake_dict) is True
    remaining_old = [k for k in fake_dict if k.startswith("n:old_")]
    assert len(remaining_old) == 4

    # Transient shared_nonces error returns 503 WITHOUT burning local nonce; retry succeeds
    local_seen: dict[str, int] = {}
    n_retry = "transient_nonce_012345"
    b_retry = json.dumps({"event": "oms.worker.wake", "nonce": n_retry}).encode("utf-8")
    req_retry = _FakeRequest(
        {"x-oms-signature": _sign(secret, ts, n_retry, b_retry), "x-oms-timestamp": ts, "x-oms-nonce": n_retry},
        [b_retry],
    )
    fake_dict.fail_on_put = RuntimeError("modal_rpc_timeout")
    st, payload = await handle_wake_http_request(
        req_retry,
        expected_token=secret,
        spawn_fn=_spawn,
        seen_nonces=local_seen,
        shared_nonces=fake_dict,
        now_ts=now_ts,
        dedup_seconds=DEFAULT_WAKE_DEDUP_SECONDS,
    )
    assert st == 503
    assert payload == {"error": "service_unavailable"}
    assert n_retry not in local_seen
    assert len(spawn_calls) == 0

    # Once shared_nonces recovers, retrying the same nonce succeeds
    fake_dict.fail_on_put = None
    st, payload = await handle_wake_http_request(
        req_retry,
        expected_token=secret,
        spawn_fn=_spawn,
        seen_nonces=local_seen,
        shared_nonces=fake_dict,
        now_ts=now_ts,
    )
    assert st == 202
    assert payload == {"accepted": True, "call_id": "fc-atomic-1"}
    assert n_retry in local_seen
    assert len(spawn_calls) == 1

    # Duplicate wake with fresh nonce inside dedup window returns 202 deduplicated without spawning
    n_dup = "dedup_second_0123456"
    b_dup = json.dumps({"event": "oms.worker.wake", "nonce": n_dup}).encode("utf-8")
    st, payload = await handle_wake_http_request(
        _FakeRequest(
            {"x-oms-signature": _sign(secret, ts, n_dup, b_dup), "x-oms-timestamp": ts, "x-oms-nonce": n_dup},
            [b_dup],
        ),
        expected_token=secret,
        spawn_fn=_spawn,
        seen_nonces=local_seen,
        shared_nonces=fake_dict,
        now_ts=now_ts,
    )
    assert st == 202
    assert payload == {"accepted": True, "deduplicated": True, "call_id": "fc-atomic-1"}
    assert len(spawn_calls) == 1

    # Transient spawn_fn error returns 503, does NOT record local nonce, and releases dedup bucket
    spawn_shared = _FakeModalDict()
    spawn_local: dict[str, int] = {}
    n_sp = "spawn_fail_012345678"
    b_sp = json.dumps({"event": "oms.worker.wake", "nonce": n_sp}).encode("utf-8")

    def _boom():
        raise ConnectionError("internal modal rpc error")

    st, payload = await handle_wake_http_request(
        _FakeRequest(
            {"x-oms-signature": _sign(secret, ts, n_sp, b_sp), "x-oms-timestamp": ts, "x-oms-nonce": n_sp},
            [b_sp],
        ),
        expected_token=secret,
        spawn_fn=_boom,
        seen_nonces=spawn_local,
        shared_nonces=spawn_shared,
        now_ts=now_ts,
    )
    assert st == 503
    assert payload == {"error": "service_unavailable"}
    assert n_sp not in spawn_local
    assert not any(k.startswith("oms:wake_bucket:") for k in spawn_shared)

    # Fresh wake after failed spawn can immediately acquire the released bucket and succeed
    n_sp2 = "spawn_ok_01234567890"
    b_sp2 = json.dumps({"event": "oms.worker.wake", "nonce": n_sp2}).encode("utf-8")
    st, payload = await handle_wake_http_request(
        _FakeRequest(
            {"x-oms-signature": _sign(secret, ts, n_sp2, b_sp2), "x-oms-timestamp": ts, "x-oms-nonce": n_sp2},
            [b_sp2],
        ),
        expected_token=secret,
        spawn_fn=_spawn,
        seen_nonces=spawn_local,
        shared_nonces=spawn_shared,
        now_ts=now_ts,
    )
    assert st == 202
    assert payload == {"accepted": True, "call_id": "fc-atomic-1"}


def test_requirements_wake_lockfile_and_wake_image_hardening() -> None:
    worker_dir = Path(__file__).resolve().parents[1]
    lock_text = (worker_dir / "requirements-wake.txt").read_text(encoding="utf-8")
    assert "fastapi==0.168.4" in lock_text
    assert "--hash=sha256:" in lock_text
    assert ("/" + "Users/") not in lock_text

    src = (worker_dir / "modal_worker.py").read_text(encoding="utf-8")
    assert "--require-hashes -r /tmp/requirements-wake.txt" in src
    assert '.pip_install("fastapi==0.168.4")' not in src
    assert 'modal.Cron("0 * * * *")' in src
    assert "def prune_expired_wake_state()" in src


def test_prune_expired_shared_state_across_cold_starts() -> None:
    _SHARED_NONCE_PRUNE_QUEUE.clear()
    now_ts = int(time.time())
    shared: dict[str, Any] = {
        "n:expired_0123456789": now_ts - 120,
        "n:fresh_0123456789ab": now_ts - 10,
        "oms:wake_bucket:1": now_ts - 10,
        "oms:wake_bucket:2": now_ts + 60,
        "oms:active_wake": {"expires_at": now_ts - 1, "call_id": "old"},
        "unrelated_key": "keep",
    }
    # Even with an empty process-local prune queue (cold start), expired keys are swept
    deleted = prune_expired_shared_state(shared, now_ts=now_ts, max_skew_seconds=30, max_deletes=2)
    assert deleted == 2
    # Sweep remaining expired key
    deleted += prune_expired_shared_state(shared, now_ts=now_ts, max_skew_seconds=30, max_deletes=10)
    assert deleted == 3
    assert "n:expired_0123456789" not in shared
    assert "oms:wake_bucket:1" not in shared
    assert "oms:active_wake" not in shared
    assert "n:fresh_0123456789ab" in shared
    assert "oms:wake_bucket:2" in shared
    assert shared["unrelated_key"] == "keep"


def test_build_modal_worker_env_strict_and_bootstrap_passes_manifest_check(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    strict = build_modal_worker_env(allow_unverified=False)
    assert strict["TORCH_FORCE_WEIGHTS_ONLY_LOAD"] == "1"
    assert strict["HF_HUB_DISABLE_TELEMETRY"] == "1"
    assert strict["OMS_ALLOW_UNVERIFIED_WEIGHTS"] == "false"
    assert strict["OMS_MODEL_SHA256_MANIFEST"] == "/manifest/model-manifest.json"
    assert strict["HF_HUB_OFFLINE"] == "1"
    assert strict["TRANSFORMERS_OFFLINE"] == "1"

    bootstrap = build_modal_worker_env(allow_unverified=True)
    assert bootstrap["OMS_ALLOW_UNVERIFIED_WEIGHTS"] == "true"
    assert bootstrap["OMS_MODEL_SHA256_MANIFEST"] == ""
    assert "HF_HUB_OFFLINE" not in bootstrap
    assert "TRANSFORMERS_OFFLINE" not in bootstrap

    # Bootstrap env must pass verify_model_weight_manifest with zero pre-existing manifest
    cache = tmp_path / "cache"
    cache.mkdir()
    monkeypatch.setenv("OMS_ALLOW_UNVERIFIED_WEIGHTS", bootstrap["OMS_ALLOW_UNVERIFIED_WEIGHTS"])
    monkeypatch.setenv("OMS_MODEL_SHA256_MANIFEST", bootstrap["OMS_MODEL_SHA256_MANIFEST"])
    assert verify_model_weight_manifest(cache) == 0


def test_generate_and_verify_manifest_overwrite_refusal_and_symlinks(
    tmp_path: Path,
) -> None:
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "model.safetensors").write_bytes(b"weights")
    (cache / "tokenizer_config.json").write_bytes(b"{}")
    (cache / "download.lock").write_bytes(b"")

    manifest_file = tmp_path / "manifest" / "model-manifest.json"
    count = _generate_manifest_for_cache(cache, manifest_file)
    assert count == 2
    data = json.loads(manifest_file.read_text(encoding="utf-8"))
    assert set(data.keys()) == {"model.safetensors", "tokenizer_config.json"}
    assert data["model.safetensors"] == hashlib.sha256(b"weights").hexdigest()

    # Overwriting existing manifest refuses by default; succeeds with allow_overwrite=True
    with pytest.raises(FileExistsError, match="already exists"):
        _generate_manifest_for_cache(cache, manifest_file)
    assert _generate_manifest_for_cache(cache, manifest_file, allow_overwrite=True) == 2

    # Symlink manifest output path refused even when allow_overwrite=True
    sym_out = tmp_path / "sym-out.json"
    sym_out.symlink_to(manifest_file)
    with pytest.raises(ValueError, match="symlink manifest output"):
        _generate_manifest_for_cache(cache, sym_out, allow_overwrite=True)

    # verify_manifest_file_sha256 checks digest, format, missing file, and symlink refusal
    expected = hashlib.sha256(manifest_file.read_bytes()).hexdigest()
    assert verify_manifest_file_sha256(manifest_file, expected) == expected
    with pytest.raises(ValueError, match="mismatch"):
        verify_manifest_file_sha256(manifest_file, "0" * 64)
    with pytest.raises(ValueError, match="64-character"):
        verify_manifest_file_sha256(manifest_file, "not-a-sha256")
    with pytest.raises(ValueError, match="does not exist"):
        verify_manifest_file_sha256(tmp_path / "missing.json", expected)
    sym_manifest = tmp_path / "sym-manifest.json"
    sym_manifest.symlink_to(manifest_file)
    with pytest.raises(ValueError, match="symlink"):
        verify_manifest_file_sha256(sym_manifest, expected)

    # Manifest inside cache_root rejected
    with pytest.raises(ValueError, match="outside cache_root"):
        _generate_manifest_for_cache(cache, cache / "bad.json")

    # Symlink file inside cache_root rejected
    link_file = cache / "link.json"
    link_file.symlink_to("tokenizer_config.json")
    with pytest.raises(ValueError, match="symlink"):
        _generate_manifest_for_cache(cache, manifest_file, allow_overwrite=True)
    link_file.unlink()

    # Symlink directory inside cache_root rejected
    real_sub = cache / "subdir"
    real_sub.mkdir()
    dir_link = cache / "sublink"
    dir_link.symlink_to("subdir", target_is_directory=True)
    with pytest.raises(ValueError, match="symlink directory"):
        _generate_manifest_for_cache(cache, manifest_file, allow_overwrite=True)
    dir_link.unlink()

    # Symlink parent directory for manifest output refused
    real_parent = tmp_path / "real_manifest_dir"
    real_parent.mkdir()
    parent_link = tmp_path / "sym_manifest_dir"
    parent_link.symlink_to(real_parent, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink manifest parent"):
        _generate_manifest_for_cache(cache, parent_link / "model-manifest.json")

    # Atomic write leaves no sibling .tmp files behind
    assert not list(manifest_file.parent.glob("*.tmp"))
