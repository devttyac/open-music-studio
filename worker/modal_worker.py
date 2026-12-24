"""Open Music Studio — Serverless 0-Idle GPU Worker (Modal Adapter).

Wraps the existing hardened `oms_worker.py` outbound-HTTPS worker inside a Modal L4 GPU
container that wakes on signed webhook dispatch, renders queued jobs, and scales back
to 0 containers ($0/hr idle) automatically.

Pure-Python verification helpers (`verify_wake_request`, `validate_wake_payload`,
`check_and_record_shared_nonce`, `verify_manifest_file_sha256`, `handle_wake_http_request`,
`build_modal_worker_env`) have zero Modal SDK dependency so CI tests run without Modal installed.

Deployment (run from repo root; prefer Modal dashboard UI or --from-dotenv with chmod 600 files):
  # 1. Public wake endpoint secret (least-privilege — SERVERLESS_WAKE_TOKEN ONLY):
  modal secret create oms-wake-secrets --from-dotenv /path/to/modal-wake.env
  # 2. One-time weight bootstrap (prints manifest_sha256; refuses overwrite unless --force):
  modal run worker/modal_worker.py::bootstrap_weights
  # 3. GPU worker secret (OMS_WORKER_URL, OMS_WORKER_TOKEN, OMS_EXPECTED_MANIFEST_SHA256):
  modal secret create oms-worker-secrets --from-dotenv /path/to/modal-worker.env
  # 4. Deploy CPU wake endpoint + L4 GPU worker:
  modal deploy worker/modal_worker.py
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import stat
import threading
import time
from collections.abc import Callable, MutableMapping
from pathlib import Path
from typing import Any

LOGGER = logging.getLogger("oms_modal_worker")

BASE_IMAGE_REF = (
    "python:3.12.9-slim-bookworm"
    "@sha256:48a11b7ba705fd53bf15248d1f94d36c39549903c5d59edcfa2f3f84126e7b44"
)
APT_GIT_VERSION = "1:2.39.5-0+deb12u3"
APT_FFMPEG_VERSION = "7:5.1.9-0+deb12u1"
ACESTEP_REPO = "https://github.com/ACE-Music/ACE-Step-1.5.git"
ACESTEP_COMMIT_SHA = "2e59c9d00d62c86ddb3d3b779203a20663f001f7"
CACHE_MOUNT = "/cache"
MANIFEST_MOUNT = "/manifest"
MANIFEST_PATH = f"{MANIFEST_MOUNT}/model-manifest.json"
DEFAULT_MAX_SKEW_SECONDS = 30
DEFAULT_WAKE_DEDUP_SECONDS = 90
MAX_WAKE_BODY_BYTES = 4096
WAKE_BODY_READ_TIMEOUT_SECONDS = 5.0
_MAX_SEEN_NONCES = 1024
_MAX_SHARED_PRUNE_PER_REQUEST = 8
_NONCE_KEY_PREFIX = "n:"
_ACTIVE_WAKE_KEY = "oms:active_wake"
_WAKE_BUCKET_PREFIX = "oms:wake_bucket:"
_MAX_CONTENT_LENGTH_DIGITS = 20
_EXPECTED_WAKE_EVENT = "oms.worker.wake"
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_WEAK_SECRET_PREFIXES = (
    "replace-with",
    "changeme",
    "change-me",
    "dev-",
    "test-",
    "example",
    "secret",
    "password",
)
_NONCE_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
_SEEN_NONCES: dict[str, int] = {}
_SHARED_NONCE_PRUNE_QUEUE: dict[str, int] = {}
_SHARED_NONCE_LOCK = threading.Lock()
_MAX_MANIFEST_BYTES = 16 * 1024 * 1024


class _BodyTooLargeError(Exception):
    """Raised when an incoming wake request stream exceeds MAX_WAKE_BODY_BYTES."""


def _is_strong_wake_secret(secret: str) -> bool:
    if len(secret) < 32:
        return False
    lowered = secret.lower()
    if any(lowered.startswith(prefix) for prefix in _WEAK_SECRET_PREFIXES):
        return False
    return len(set(secret)) >= 8


def _prune_and_record_nonce(nonce: str, ts_int: int, max_skew_seconds: int, store: dict[str, int]) -> bool:
    """Return True if nonce is fresh and recorded, False if replayed within the skew window."""
    cutoff = ts_int - max(1, int(max_skew_seconds)) * 2
    expired = [k for k, v in store.items() if v < cutoff]
    for k in expired:
        store.pop(k, None)
    if nonce in store:
        return False
    while len(store) >= _MAX_SEEN_NONCES:
        oldest_key = min(store, key=store.__getitem__)
        store.pop(oldest_key, None)
    store[nonce] = ts_int
    return True


def check_and_record_shared_nonce(
    nonce: str,
    ts_int: int,
    max_skew_seconds: int,
    shared_store: MutableMapping[str, Any],
) -> bool:
    """Atomic per-nonce replay check compatible with modal.Dict.put(skip_if_exists=True) and plain dicts."""
    if not _NONCE_RE.fullmatch(nonce):
        return False
    namespaced_key = f"{_NONCE_KEY_PREFIX}{nonce}"
    cutoff = ts_int - max(1, int(max_skew_seconds)) * 2
    put_fn = getattr(shared_store, "put", None)
    if callable(put_fn):
        if not bool(put_fn(namespaced_key, ts_int, skip_if_exists=True)):
            return False
    else:
        with _SHARED_NONCE_LOCK:
            existing = shared_store.get(namespaced_key)
            if type(existing) is int and existing >= cutoff:
                return False
            shared_store[namespaced_key] = ts_int

    to_prune: list[str] = []
    with _SHARED_NONCE_LOCK:
        _SHARED_NONCE_PRUNE_QUEUE[namespaced_key] = ts_int
        for key, seen_ts in _SHARED_NONCE_PRUNE_QUEUE.items():
            if seen_ts < cutoff:
                to_prune.append(key)
                if len(to_prune) >= _MAX_SHARED_PRUNE_PER_REQUEST:
                    break
        while len(_SHARED_NONCE_PRUNE_QUEUE) > _MAX_SEEN_NONCES:
            oldest_key = min(_SHARED_NONCE_PRUNE_QUEUE, key=_SHARED_NONCE_PRUNE_QUEUE.__getitem__)
            _SHARED_NONCE_PRUNE_QUEUE.pop(oldest_key, None)
            if oldest_key != namespaced_key and len(to_prune) < _MAX_SHARED_PRUNE_PER_REQUEST:
                to_prune.append(oldest_key)
        for key in to_prune:
            _SHARED_NONCE_PRUNE_QUEUE.pop(key, None)

    for old_key in to_prune:
        try:
            shared_store.pop(old_key, None)
        except Exception:  # noqa: BLE001
            LOGGER.debug("wake_shared_nonce_prune_failed")
    return True


def _try_acquire_wake_slot(
    shared_store: MutableMapping[str, Any],
    now_ts: int,
    dedup_seconds: int,
) -> tuple[bool, str, str | None]:
    """Acquire a bounded wake deduplication slot so cold starts do not queue duplicate GPU runs."""
    window = max(1, int(dedup_seconds))
    existing = shared_store.get(_ACTIVE_WAKE_KEY)
    if (
        isinstance(existing, dict)
        and type(existing.get("expires_at")) is int
        and existing["expires_at"] > now_ts
    ):
        return False, str(existing.get("call_id", "")), None

    bucket_key = f"{_WAKE_BUCKET_PREFIX}{now_ts // window}"
    put_fn = getattr(shared_store, "put", None)
    if callable(put_fn):
        acquired = bool(put_fn(bucket_key, now_ts + window, skip_if_exists=True))
        if not acquired:
            refreshed = shared_store.get(_ACTIVE_WAKE_KEY)
            call_id = str(refreshed.get("call_id", "")) if isinstance(refreshed, dict) else ""
            return False, call_id, None
        return True, "", bucket_key

    with _SHARED_NONCE_LOCK:
        existing_bucket = shared_store.get(bucket_key)
        if type(existing_bucket) is int and existing_bucket > now_ts:
            return False, "", None
        shared_store[bucket_key] = now_ts + window
        return True, "", bucket_key


def prune_expired_shared_state(
    shared_store: MutableMapping[str, Any],
    *,
    now_ts: int | None = None,
    max_skew_seconds: int = DEFAULT_MAX_SKEW_SECONDS,
    dedup_seconds: int = DEFAULT_WAKE_DEDUP_SECONDS,  # noqa: ARG001
    max_deletes: int = 512,
) -> int:
    """Sweep expired nonce, wake-bucket, and active-wake entries across scale-to-zero restarts."""
    current = int(time.time()) if now_ts is None else int(now_ts)
    cutoff = current - max(1, int(max_skew_seconds)) * 2
    cap = max(1, int(max_deletes))
    expired_keys: list[str] = []
    for key, val in list(shared_store.items()):
        if not isinstance(key, str):
            continue
        is_expired = (
            (key.startswith(_NONCE_KEY_PREFIX) and type(val) is int and val < cutoff)
            or (key.startswith(_WAKE_BUCKET_PREFIX) and type(val) is int and val <= current)
            or (
                key == _ACTIVE_WAKE_KEY
                and isinstance(val, dict)
                and type(val.get("expires_at")) is int
                and val["expires_at"] <= current
            )
        )
        if is_expired:
            expired_keys.append(key)
            if len(expired_keys) >= cap:
                break
    for key in expired_keys:
        shared_store.pop(key, None)
    return len(expired_keys)


def validate_wake_payload(body: bytes, header_nonce: str) -> tuple[bool, str]:
    """Validate that the authenticated JSON payload matches the wake event and header nonce."""
    try:
        parsed = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False, "invalid_json_payload"
    if not isinstance(parsed, dict):
        return False, "invalid_payload_type"
    if parsed.get("event") != _EXPECTED_WAKE_EVENT:
        return False, "invalid_wake_event"
    body_nonce = parsed.get("nonce")
    if not isinstance(body_nonce, str) or not hmac.compare_digest(
        body_nonce.encode("utf-8"),
        header_nonce.strip().encode("utf-8"),
    ):
        return False, "nonce_mismatch"
    return True, "ok"


def verify_wake_request(
    *,
    signature: str | None,
    timestamp: str | None,
    nonce: str | None,
    body: bytes,
    expected_token: str,
    now_ts: int | None = None,
    max_skew_seconds: int = DEFAULT_MAX_SKEW_SECONDS,
    seen_nonces: dict[str, int] | None = None,
    record_nonce: bool = True,
) -> tuple[bool, str]:
    """Fail-closed constant-time verification of timestamp, nonce replay, and HMAC-SHA256."""
    secret = (expected_token or "").strip()
    if not secret:
        return False, "wake_secret_not_configured"
    if not _is_strong_wake_secret(secret):
        return False, "weak_wake_secret"
    if len(body) > MAX_WAKE_BODY_BYTES:
        return False, "body_too_large"

    ts_raw = (timestamp or "").strip()
    if (
        not ts_raw
        or len(ts_raw) > _MAX_CONTENT_LENGTH_DIGITS
        or not (ts_raw.isascii() and ts_raw.isdigit())
    ):
        return False, "invalid_timestamp"
    ts_int = int(ts_raw)
    current = int(time.time()) if now_ts is None else int(now_ts)
    skew = max(1, int(max_skew_seconds))
    if abs(current - ts_int) > skew:
        return False, "timestamp_out_of_range"

    nonce_raw = (nonce or "").strip()
    if not _NONCE_RE.fullmatch(nonce_raw):
        return False, "invalid_nonce"

    sig_val = (signature or "").strip().lower()
    if not sig_val.startswith("sha256="):
        return False, "missing_hmac_signature"
    expected_hex = hmac.new(
        secret.encode("utf-8"),
        f"{ts_raw}.{nonce_raw}.".encode("utf-8") + body,
        hashlib.sha256,
    ).hexdigest()
    expected_sig = f"sha256={expected_hex}"
    if not hmac.compare_digest(sig_val.encode("utf-8"), expected_sig.encode("utf-8")):
        return False, "invalid_hmac_signature"

    store = _SEEN_NONCES if seen_nonces is None else seen_nonces
    if record_nonce:
        if not _prune_and_record_nonce(nonce_raw, ts_int, skew, store):
            return False, "replayed_nonce"
    else:
        cutoff = ts_int - skew * 2
        existing = store.get(nonce_raw)
        if type(existing) is int and existing >= cutoff:
            return False, "replayed_nonce"

    return True, "ok"


async def read_bounded_wake_body(
    request: Any,
    *,
    max_bytes: int = MAX_WAKE_BODY_BYTES,
    timeout_seconds: float = WAKE_BODY_READ_TIMEOUT_SECONDS,
) -> bytes:
    """Read request stream with a strict byte cap and pre-auth timeout."""
    async def _collect() -> bytes:
        chunks: list[bytes] = []
        total = 0
        async for chunk in request.stream():
            total += len(chunk)
            if total > max_bytes:
                raise _BodyTooLargeError("Incoming wake body exceeded size cap.")
            chunks.append(chunk)
        return b"".join(chunks)

    return await asyncio.wait_for(_collect(), timeout=timeout_seconds)


async def handle_wake_http_request(
    request: Any,
    *,
    expected_token: str,
    spawn_fn: Callable[[], Any],
    seen_nonces: dict[str, int] | None = None,
    shared_nonces: MutableMapping[str, Any] | None = None,
    now_ts: int | None = None,
    body_timeout_seconds: float = WAKE_BODY_READ_TIMEOUT_SECONDS,
    max_skew_seconds: int = DEFAULT_MAX_SKEW_SECONDS,
    dedup_seconds: int = DEFAULT_WAKE_DEDUP_SECONDS,
) -> tuple[int, dict[str, Any]]:
    """Framework-agnostic wake webhook handler returning (http_status, json_body)."""
    cl_raw = (request.headers.get("content-length") or "").strip()
    if cl_raw and cl_raw.isascii() and cl_raw.isdigit():
        if len(cl_raw) > _MAX_CONTENT_LENGTH_DIGITS or int(cl_raw) > MAX_WAKE_BODY_BYTES:
            return 413, {"error": "payload_too_large"}

    sig_header = request.headers.get("x-oms-signature")
    ts_header = request.headers.get("x-oms-timestamp")
    nonce_header = request.headers.get("x-oms-nonce")
    if not (sig_header and ts_header and nonce_header):
        LOGGER.warning("wake_auth_rejected", extra={"reason": "missing_required_headers"})
        return 401, {"error": "unauthorized"}

    try:
        body = await read_bounded_wake_body(
            request,
            max_bytes=MAX_WAKE_BODY_BYTES,
            timeout_seconds=body_timeout_seconds,
        )
    except _BodyTooLargeError:
        return 413, {"error": "payload_too_large"}
    except asyncio.TimeoutError:
        LOGGER.warning("wake_body_read_timeout")
        return 408, {"error": "request_timeout"}

    ok, reason = verify_wake_request(
        signature=sig_header,
        timestamp=ts_header,
        nonce=nonce_header,
        body=body,
        expected_token=expected_token,
        now_ts=now_ts,
        max_skew_seconds=max_skew_seconds,
        seen_nonces=seen_nonces,
        record_nonce=False,
    )
    if not ok:
        LOGGER.warning("wake_auth_rejected", extra={"reason": reason})
        return 401, {"error": "unauthorized"}

    payload_ok, payload_reason = validate_wake_payload(body, nonce_header or "")
    if not payload_ok:
        LOGGER.warning("wake_payload_rejected", extra={"reason": payload_reason})
        return 400, {"error": "invalid_request"}

    nonce_raw = (nonce_header or "").strip()
    ts_int = int((ts_header or "").strip())
    current_ts = int(time.time()) if now_ts is None else int(now_ts)
    skew = max(1, int(max_skew_seconds))
    local_store = _SEEN_NONCES if seen_nonces is None else seen_nonces

    if shared_nonces is not None:
        try:
            fresh = await asyncio.to_thread(
                check_and_record_shared_nonce,
                nonce_raw,
                ts_int,
                skew,
                shared_nonces,
            )
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("wake_shared_nonce_unavailable", extra={"error_type": type(exc).__name__})
            return 503, {"error": "service_unavailable"}
        if not fresh:
            LOGGER.warning("wake_auth_rejected", extra={"reason": "replayed_nonce_shared"})
            return 401, {"error": "unauthorized"}

    bucket_key: str | None = None
    if shared_nonces is not None and dedup_seconds > 0:
        try:
            acquired, existing_call_id, bucket_key = await asyncio.to_thread(
                _try_acquire_wake_slot,
                shared_nonces,
                current_ts,
                dedup_seconds,
            )
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("wake_dedup_unavailable", extra={"error_type": type(exc).__name__})
            return 503, {"error": "service_unavailable"}
        if not acquired:
            _prune_and_record_nonce(nonce_raw, ts_int, skew, local_store)
            return 202, {"accepted": True, "deduplicated": True, "call_id": existing_call_id}

    try:
        call = await asyncio.to_thread(spawn_fn)
    except Exception as exc:  # noqa: BLE001
        if shared_nonces is not None and bucket_key is not None:
            try:
                await asyncio.to_thread(shared_nonces.pop, bucket_key, None)
            except Exception:  # noqa: BLE001
                LOGGER.debug("wake_dedup_release_failed")
        LOGGER.warning("wake_spawn_failed", extra={"error_type": type(exc).__name__})
        return 503, {"error": "service_unavailable"}

    call_id = str(getattr(call, "object_id", ""))
    _prune_and_record_nonce(nonce_raw, ts_int, skew, local_store)
    if shared_nonces is not None and dedup_seconds > 0:
        def _record_active_wake() -> None:
            shared_nonces[_ACTIVE_WAKE_KEY] = {
                "expires_at": current_ts + max(1, int(dedup_seconds)),
                "call_id": call_id,
            }

        try:
            await asyncio.to_thread(_record_active_wake)
        except Exception:  # noqa: BLE001
            LOGGER.debug("wake_active_marker_write_failed")

    return 202, {"accepted": True, "call_id": call_id}


def build_modal_worker_env(
    *,
    cache_dir: str = CACHE_MOUNT,
    manifest_path: str = MANIFEST_PATH,
    allow_unverified: bool = False,
) -> dict[str, str]:
    """Return hardened worker environment variables for Modal GPU execution."""
    env = {
        "TORCH_FORCE_WEIGHTS_ONLY_LOAD": "1",
        "HF_HUB_DISABLE_TELEMETRY": "1",
        "OMS_LOCAL_CACHE_DIR": cache_dir,
        "OMS_ALLOW_UNVERIFIED_WEIGHTS": "true" if allow_unverified else "false",
    }
    if allow_unverified:
        env["OMS_MODEL_SHA256_MANIFEST"] = ""
    else:
        env["OMS_MODEL_SHA256_MANIFEST"] = manifest_path
        env["HF_HUB_OFFLINE"] = "1"
        env["TRANSFORMERS_OFFLINE"] = "1"
    return env


def verify_manifest_file_sha256(manifest_file: Path, expected_sha256: str) -> str:
    """Fail-closed verification using O_NOFOLLOW + fstat + size cap against expected SHA-256."""
    expected = (expected_sha256 or "").strip().lower()
    if not _SHA256_HEX_RE.fullmatch(expected):
        raise ValueError("OMS_EXPECTED_MANIFEST_SHA256 must be a 64-character lowercase hex SHA-256 digest.")
    if manifest_file.is_symlink():
        raise ValueError(f"Refusing symlink manifest file: {manifest_file}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(manifest_file), flags)
    except OSError as exc:
        raise ValueError(f"Manifest file does not exist or cannot be opened safely: {manifest_file}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Manifest file is not a regular file: {manifest_file}")
        if st.st_size > _MAX_MANIFEST_BYTES:
            raise ValueError(f"Manifest file exceeds {_MAX_MANIFEST_BYTES} byte limit.")
        digest = hashlib.sha256()
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > _MAX_MANIFEST_BYTES:
                raise ValueError(f"Manifest file exceeds {_MAX_MANIFEST_BYTES} byte limit.")
            digest.update(chunk)
        actual = digest.hexdigest()
    finally:
        os.close(fd)
    if not hmac.compare_digest(actual.encode("ascii"), expected.encode("ascii")):
        raise ValueError("Model manifest SHA-256 mismatch against OMS_EXPECTED_MANIFEST_SHA256.")
    return actual


def _generate_manifest_for_cache(
    cache_root: Path,
    manifest_file: Path,
    *,
    allow_overwrite: bool = False,
) -> int:
    """Hash every non-.lock regular file under cache_root into an atomically written JSON manifest."""
    if manifest_file.is_symlink():
        raise ValueError(f"Refusing symlink manifest output path: {manifest_file}")
    if manifest_file.parent.is_symlink():
        raise ValueError(f"Refusing symlink manifest parent directory: {manifest_file.parent}")
    if manifest_file.resolve().is_relative_to(cache_root.resolve()):
        raise ValueError("Manifest file must reside outside cache_root.")
    if manifest_file.exists() and not allow_overwrite:
        raise FileExistsError("Manifest file already exists; pass allow_overwrite=True to regenerate.")
    no_follow = getattr(os, "O_NOFOLLOW", 0)
    manifest: dict[str, str] = {}
    for dirpath, dirnames, filenames in os.walk(cache_root, followlinks=False):
        dirnames.sort()
        for dname in dirnames:
            dpath = Path(dirpath) / dname
            if dpath.is_symlink():
                raise ValueError(f"Refusing symlink directory inside model cache: {dpath}")
        for fname in sorted(filenames):
            fpath = Path(dirpath) / fname
            if fpath.is_symlink():
                raise ValueError(f"Refusing symlink inside model cache: {fpath}")
            suffixes = [ext.lower() for ext in fpath.suffixes]
            if len(suffixes) == 1 and suffixes[0] == ".lock":
                continue
            digest = hashlib.sha256()
            try:
                fd = os.open(str(fpath), os.O_RDONLY | no_follow)
            except OSError as exc:
                raise ValueError(f"Cannot safely open cache file: {fpath}") from exc
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    raise ValueError(f"Refusing non-regular file inside model cache: {fpath}")
                while True:
                    chunk = os.read(fd, 1024 * 1024)
                    if not chunk:
                        break
                    digest.update(chunk)
            finally:
                os.close(fd)
            rel_posix = fpath.relative_to(cache_root).as_posix()
            manifest[rel_posix] = digest.hexdigest()
    if not manifest:
        raise ValueError("No model files found in cache_root to hash.")
    manifest_file.parent.mkdir(parents=True, exist_ok=True)
    if manifest_file.parent.is_symlink():
        raise ValueError(f"Refusing symlink manifest parent directory: {manifest_file.parent}")
    if manifest_file.is_symlink():
        raise ValueError(f"Refusing symlink manifest output path: {manifest_file}")
    payload_bytes = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
    tmp_path = manifest_file.parent / f".{manifest_file.name}.{secrets.token_hex(8)}.tmp"
    out_fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | no_follow, 0o644)
    try:
        view = memoryview(payload_bytes)
        written = 0
        while written < len(view):
            n = os.write(out_fd, view[written:])
            if n <= 0:
                raise OSError("Short write while writing model manifest temp file.")
            written += n
        os.fsync(out_fd)
    except Exception:
        os.close(out_fd)
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    os.close(out_fd)
    try:
        os.replace(str(tmp_path), str(manifest_file))
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return len(manifest)


try:
    import modal  # type: ignore[import-not-found]
except ImportError:
    modal = None


if modal is not None:
    _REPO_ROOT = Path(__file__).resolve().parents[1]
    _REQ_LOCK = _REPO_ROOT / "worker" / "requirements-gpu.txt"
    _WAKE_REQ_LOCK = _REPO_ROOT / "worker" / "requirements-wake.txt"
    _WORKER_PY = _REPO_ROOT / "worker" / "oms_worker.py"

    # Dedicated lightweight CPU image for wake_worker (hash-locked, no PyTorch/CUDA, no unused worker source).
    wake_image = (
        modal.Image.from_registry(BASE_IMAGE_REF)
        .add_local_file(str(_WAKE_REQ_LOCK), "/tmp/requirements-wake.txt", copy=True)
        .run_commands("pip install --no-cache-dir --require-hashes -r /tmp/requirements-wake.txt")
    )
    with wake_image.imports():
        from fastapi import Request  # Bound inside container globals for @modal.fastapi_endpoint injection.

    image = (
        modal.Image.from_registry(BASE_IMAGE_REF)
        .apt_install(f"git={APT_GIT_VERSION}", f"ffmpeg={APT_FFMPEG_VERSION}")
        .add_local_file(str(_REQ_LOCK), "/tmp/requirements-gpu.txt", copy=True)
        .run_commands(
            "pip install --no-cache-dir --require-hashes -r /tmp/requirements-gpu.txt",
            "git init /opt/ACE-Step-1.5",
            f"git -C /opt/ACE-Step-1.5 remote add origin {ACESTEP_REPO}",
            f"git -C /opt/ACE-Step-1.5 fetch --depth 1 origin {ACESTEP_COMMIT_SHA}",
            f"git -C /opt/ACE-Step-1.5 checkout --detach {ACESTEP_COMMIT_SHA}",
            "pip install --no-cache-dir --no-build-isolation --no-deps /opt/ACE-Step-1.5",
        )
        .add_local_file(str(_WORKER_PY), "/opt/oms/oms_worker.py", copy=True)
        .add_local_file(str(Path(__file__).resolve()), "/opt/oms/modal_worker.py", copy=True)
    )

    cache_volume = modal.Volume.from_name("oms-model-cache", create_if_missing=True)
    manifest_volume = modal.Volume.from_name("oms-model-manifest", create_if_missing=True)
    # Least-privilege secret split: public wake endpoint never receives OMS_WORKER_TOKEN or OMS_WORKER_URL.
    wake_secret = modal.Secret.from_name("oms-wake-secrets")
    worker_secret = modal.Secret.from_name("oms-worker-secrets")
    nonce_dict = modal.Dict.from_name("oms-wake-nonces", create_if_missing=True)

    app = modal.App("open-music-studio-worker", image=image)

    @app.function(
        gpu="L4",
        max_containers=1,
        scaledown_window=60,
        timeout=1800,
        secrets=[worker_secret],
        volumes={
            CACHE_MOUNT: cache_volume.read_only(),
            MANIFEST_MOUNT: manifest_volume.read_only(),
        },
    )
    def run_oms_worker_session() -> dict[str, Any]:
        """Run one bounded outbound-HTTPS worker session and scale back to 0 when idle."""
        import sys

        if "/opt/oms" not in sys.path:
            sys.path.insert(0, "/opt/oms")

        for key, value in build_modal_worker_env(allow_unverified=False).items():
            os.environ[key] = value

        # Pin and verify the manifest file itself before initializing worker/models.
        verify_manifest_file_sha256(
            Path(MANIFEST_PATH),
            os.environ.get("OMS_EXPECTED_MANIFEST_SHA256", ""),
        )

        import oms_worker  # type: ignore[import-not-found]

        worker_url = os.environ.get("OMS_WORKER_URL", "").strip()
        worker_token = os.environ.get("OMS_WORKER_TOKEN", "").strip()
        worker_id = os.environ.get("OMS_WORKER_ID", "modal-l4-1").strip() or "modal-l4-1"

        cfg = oms_worker.WorkerConfig(
            base_url=oms_worker.validate_worker_url(worker_url, allow_insecure_localhost=False),
            token=worker_token,
            worker_id=worker_id,
            idle_shutdown_minutes=1,
            max_session_cu=float(os.environ.get("OMS_MAX_SESSION_CU", "5.0")),
            max_session_wall_seconds=1500,
        )
        cache_dir = Path(CACHE_MOUNT)
        acestep = oms_worker.AceStep15Engine(local_cache_dir=cache_dir)
        demucs = oms_worker.DemucsEngine(local_cache_dir=cache_dir, before_load_hook=acestep.unload)
        router = oms_worker.EngineRouter([acestep, demucs])
        with oms_worker.WorkerClient(cfg) as client:
            return oms_worker.run_worker_loop(client, router, unassign_fn=lambda: None)

    @app.function(
        image=wake_image,
        cpu=0.25,
        memory=256,
        max_containers=1,
        scaledown_window=90,
        timeout=30,
        secrets=[wake_secret],
    )
    @modal.fastapi_endpoint(method="POST")
    async def wake_worker(request: Request) -> Any:
        """CPU-only authenticated wake webhook spawning the single L4 GPU worker container."""
        from fastapi.responses import JSONResponse

        status_code, content = await handle_wake_http_request(
            request,
            expected_token=os.environ.get("SERVERLESS_WAKE_TOKEN", ""),
            spawn_fn=run_oms_worker_session.spawn,
            shared_nonces=nonce_dict,
        )
        return JSONResponse(status_code=status_code, content=content)

    @app.function(
        image=wake_image,
        cpu=0.25,
        memory=256,
        max_containers=1,
        timeout=60,
        schedule=modal.Cron("0 * * * *"),
    )
    def prune_expired_wake_state() -> dict[str, int]:
        """Hourly sweep of expired nonce and wake-bucket keys in oms-wake-nonces across scale-to-zero restarts."""
        pruned = prune_expired_shared_state(nonce_dict)
        return {"pruned": pruned}

    @app.function(
        gpu="L4",
        timeout=1800,
        volumes={CACHE_MOUNT: cache_volume, MANIFEST_MOUNT: manifest_volume},
    )
    def bootstrap_weights(force: bool = False) -> dict[str, Any]:
        """One-time manual weight download and SHA-256 manifest generation into separate Modal Volumes."""
        import sys

        if "/opt/oms" not in sys.path:
            sys.path.insert(0, "/opt/oms")

        manifest_file = Path(MANIFEST_PATH)
        if manifest_file.is_symlink():
            raise ValueError(f"Refusing symlink manifest output path: {manifest_file}")
        if manifest_file.exists() and not force:
            raise FileExistsError(
                "Manifest file already exists; pass --force only for an intentional re-bootstrap."
            )

        for key, value in build_modal_worker_env(allow_unverified=True).items():
            os.environ[key] = value
        os.environ["HF_HOME"] = CACHE_MOUNT
        os.environ["TORCH_HOME"] = f"{CACHE_MOUNT}/torch"

        import oms_worker  # type: ignore[import-not-found]

        cache_dir = Path(CACHE_MOUNT)
        cache_dir.mkdir(parents=True, exist_ok=True)
        acestep = oms_worker.AceStep15Engine(local_cache_dir=cache_dir)
        acestep.load()
        acestep.unload()
        oms_worker.DemucsEngine(local_cache_dir=cache_dir).load()
        count = _generate_manifest_for_cache(cache_dir, manifest_file, allow_overwrite=force)
        manifest_sha256 = hashlib.sha256(manifest_file.read_bytes()).hexdigest()
        cache_volume.commit()
        manifest_volume.commit()
        return {
            "manifest_path": MANIFEST_PATH,
            "files_hashed": count,
            "manifest_sha256": manifest_sha256,
        }
