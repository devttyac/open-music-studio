"""Headless Google Colab API (`colaboratory.googleapis.com/v1beta`) serverless wake adapter."""

from __future__ import annotations

import asyncio
import base64
import ipaddress
import json
import logging
import math
import os
import re
import secrets
import stat
import unicodedata
import uuid
from collections.abc import Awaitable, Callable, Iterable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse, urlunparse

import httpx
import websockets.asyncio.client as ws_client

from oms.serverless import (
    ServerlessWakeAdapter,
    WakeResult,
    _build_pinned_request_target,
    _resolve_and_verify_public_host,
    _sanitize_error_code,
    validate_serverless_wake_url,
)


class _ColabErrorCode(RuntimeError):
    """Internal adapter error carrying a fixed, log-safe error code."""

logger = logging.getLogger("oms.colab_adapter")

OAUTH_TOKEN_URL = "https://oauth2.googleapis.com/token"
COLAB_API_BASE = "https://colaboratory.googleapis.com/v1beta"
DRIVE_API_FILE_URL = "https://www.googleapis.com/drive/v3/files"

_ALLOWED_COLAB_HOST_SUFFIXES = (
    ".prod.googleusercontent.com",
    ".prod.r.colab.dev",
    ".colab.research.google.com",
    ".colab.google.com",
)
_ALLOWED_GPU_TYPES = frozenset({"T4", "L4", "A100", "V100", "H100"})
_ALLOWED_SHAPES = frozenset({"SHAPE_STANDARD", "SHAPE_HIGHMEM"})
_RUNTIME_ID_RE = re.compile(r"^[a-z][a-z0-9-]{0,61}[a-z0-9]$")
_WORKER_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_DRIVE_FILE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{10,128}$")
_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_OP_NAME_RE = re.compile(r"^operations/(?!\.{1,2}$)[A-Za-z0-9][A-Za-z0-9._-]*$")
_MAX_UPLOAD_FILE_BYTES = 2 * 1024 * 1024
_MAX_API_RESPONSE_BYTES = 2 * 1024 * 1024
_WORKER_FILENAMES = ("oms_worker.py", "requirements-gpu.txt", "requirements-gpu-py313.txt")

WsLauncher = Callable[[str, str, str], Awaitable[None]]


class _NoRedirectWebSocketConnect(ws_client.connect):
    """WebSocket client refusing all HTTP redirects so proxy tokens cannot leak."""

    def process_redirect(self, exc: Exception) -> Exception:
        return exc


def _scrub_all_secrets(text: str, secret_values: Iterable[str]) -> str:
    """Scrub raw, URL-encoded, JSON-escaped, and base64-encoded secret forms."""
    scrubbed = text
    for sec in secret_values:
        if not sec or len(sec) < 4:
            continue
        forms = {sec}
        url_enc = quote(sec, safe="")
        if url_enc != sec:
            forms.add(url_enc)
        json_esc = json.dumps(sec)[1:-1]
        if json_esc != sec:
            forms.add(json_esc)
        b64_enc = base64.b64encode(sec.encode("utf-8")).decode("ascii")
        forms.add(b64_enc)
        for form in forms:
            scrubbed = scrubbed.replace(form, "[REDACTED]")
    return scrubbed


def validate_colab_connection_url(url: str) -> str:
    """Validate a Colab Jupyter connectionInfo.url against strict HTTPS Google runtime proxy allowlist."""
    raw = url or ""
    if "\\" in raw or any(
        ch.isspace()
        or ord(ch) < 0x20
        or 0x7F <= ord(ch) <= 0x9F
        or unicodedata.category(ch) == "Cf"
        for ch in raw
    ):
        raise ValueError("Colab connection URL contains forbidden characters.")
    cleaned = raw.strip().rstrip("/")
    if not cleaned:
        raise ValueError("Colab connection URL must not be empty.")
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() != "https":
        raise ValueError("Colab connection URL must use https://.")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Colab connection URL must not embed credentials.")
    if parsed.params or parsed.query or parsed.fragment:
        raise ValueError("Colab connection URL must not contain params, query, or fragment components.")
    lower_path = parsed.path.lower()
    if ".." in parsed.path.split("/") or "%2f" in lower_path or "%2e" in lower_path or ";" in parsed.path:
        raise ValueError("Colab connection URL contains disallowed path characters.")
    try:
        hx = httpx.URL(cleaned)
    except (httpx.InvalidURL, ValueError) as exc:
        raise ValueError("Colab connection URL is invalid.") from exc
    if hx.username or hx.password or hx.scheme.lower() != "https":
        raise ValueError("Colab connection URL failed parser consistency check.")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise ValueError("Colab connection URL must include a hostname.")
    try:
        ascii_host = host if host.isascii() else host.encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise ValueError("Colab connection URL contains an invalid hostname.") from exc
    if (hx.host or "").strip().lower().rstrip(".") != ascii_host:
        raise ValueError("Colab connection URL failed host consistency check.")
    if parsed.port not in (None, 443) or hx.port not in (None, 443):
        raise ValueError("Colab connection URL must use HTTPS port 443.")
    try:
        ipaddress.ip_address(ascii_host)
    except ValueError:
        pass
    else:
        raise ValueError("Colab connection URL must not be an IP literal.")
    if not any(
        ascii_host.endswith(suffix) and len(ascii_host) > len(suffix)
        for suffix in _ALLOWED_COLAB_HOST_SUFFIXES
    ):
        raise ValueError(f"Colab connection URL host is not allowlisted: {ascii_host}")
    norm_netloc = f"{ascii_host}:443" if parsed.port == 443 else ascii_host
    return urlunparse(("https", norm_netloc, parsed.path.rstrip("/"), "", "", ""))


def _read_worker_file_safe(base_dir: Path, filename: str) -> bytes:
    """Read a worker artifact ensuring regular file, no symlink escape, and bounded size."""
    if filename not in _WORKER_FILENAMES:
        raise ValueError(f"Unexpected worker filename: {filename}")
    resolved_base = base_dir.resolve(strict=True)
    candidate = resolved_base / filename
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(candidate), flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Worker artifact is not a regular file: {filename}")
        if st.st_size > _MAX_UPLOAD_FILE_BYTES:
            raise ValueError(f"Worker artifact exceeds size limit: {filename}")
        resolved_candidate = candidate.resolve(strict=True)
        resolved_candidate.relative_to(resolved_base)
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > _MAX_UPLOAD_FILE_BYTES:
                raise ValueError(f"Worker artifact exceeded size limit while reading: {filename}")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _build_bootstrap_script() -> str:
    """Build the self-contained idempotent bootstrapper executed inside the Colab runtime."""
    return r'''"""Open Music Studio headless Colab worker bootstrapper (auto-generated)."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path

LOCK_PATH = Path("/tmp/oms_worker.lock")
CACHE_DIR = Path("/tmp/oms-model-cache")
MANIFEST_DIR = Path("/tmp/oms-manifest")
ACESTEP_DIR = Path("/tmp/ACE-Step-1.5")
ACESTEP_REPO = "https://github.com/ACE-Music/ACE-Step-1.5.git"
MAX_ARCHIVE_BYTES = 50 * 1024 * 1024 * 1024
MAX_TAR_MEMBERS = 4096
MAX_TAR_MEMBER_BYTES = 20 * 1024 * 1024 * 1024
MAX_TAR_TOTAL_BYTES = 50 * 1024 * 1024 * 1024
_ALLOWED_DRIVE_REDIRECT_SUFFIXES = (".googleapis.com", ".googleusercontent.com")


class _SafeGoogleRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Allow HTTPS redirects only to Google download hosts; strip Authorization cross-origin."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        parsed_new = urllib.parse.urlparse(newurl)
        parsed_old = urllib.parse.urlparse(req.full_url)
        if parsed_new.scheme.lower() != "https":
            raise ValueError("Refusing non-HTTPS redirect during Drive download")
        new_host = (parsed_new.hostname or "").strip().lower().rstrip(".")
        if not any(
            new_host.endswith(suf) and len(new_host) > len(suf)
            for suf in _ALLOWED_DRIVE_REDIRECT_SUFFIXES
        ):
            raise ValueError(f"Refusing redirect to non-Google host: {new_host}")
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is not None and new_host != (parsed_old.hostname or "").strip().lower().rstrip("."):
            new_req.remove_header("Authorization")
        return new_req


def _unassign_runtime() -> None:
    try:
        from google.colab import runtime  # type: ignore[import-not-found]
        runtime.unassign()
    except Exception:
        pass


def _validate_tar_member_name(name: str) -> str:
    if not name or "\\" in name or ":" in name:
        raise ValueError(f"Refusing unsafe tar path: {name}")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in name):
        raise ValueError(f"Refusing control character in tar path: {name}")
    if name.startswith("/"):
        raise ValueError(f"Refusing absolute tar path: {name}")
    parts = Path(name).parts
    if any(part in ("..", "") for part in parts):
        raise ValueError(f"Refusing traversal tar path: {name}")
    return name


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(path), flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("Manifest file is not a regular file")
        while True:
            chunk = os.read(fd, 1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    finally:
        os.close(fd)
    return h.hexdigest()


def _safe_extract_tar(
    archive_path: Path,
    *,
    max_members: int = MAX_TAR_MEMBERS,
    max_member_bytes: int = MAX_TAR_MEMBER_BYTES,
    max_total_bytes: int = MAX_TAR_TOTAL_BYTES,
) -> Path:
    """Safely extract tar archive into a clean staging directory with strict bounds, then swap."""
    staging = Path(tempfile.mkdtemp(prefix="oms_extract_", dir="/tmp"))
    os.chmod(staging, 0o700)
    staging_resolved = staging.resolve()
    member_count = 0
    total_bytes = 0
    try:
        with tarfile.open(archive_path, "r:*") as tf:
            for member in tf:
                member_count += 1
                if member_count > max_members:
                    raise ValueError("Tar archive exceeded member count cap")
                if not (member.isreg() or member.isdir()):
                    raise ValueError(f"Refusing non-regular tar member: {member.name}")
                _validate_tar_member_name(member.name)
                if member.size < 0 or member.size > max_member_bytes:
                    raise ValueError(f"Tar member exceeded size cap: {member.name}")
                target = (staging_resolved / member.name).resolve()
                target.relative_to(staging_resolved)
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    src = tf.extractfile(member)
                    if src is None:
                        continue
                    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                    fd = os.open(str(target), flags, 0o600)
                    member_written = 0
                    try:
                        with src, os.fdopen(fd, "wb") as out:
                            while True:
                                chunk = src.read(1024 * 1024)
                                if not chunk:
                                    break
                                member_written += len(chunk)
                                total_bytes += len(chunk)
                                if member_written > max_member_bytes:
                                    raise ValueError(f"Tar member stream exceeded size cap: {member.name}")
                                if total_bytes > max_total_bytes:
                                    raise ValueError("Tar archive exceeded total extracted byte cap")
                                out.write(chunk)
                    except Exception:
                        target.unlink(missing_ok=True)
                        raise
        return staging
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def _install_verified_cache(staging: Path, expected_manifest_sha256: str) -> None:
    """Verify pinned manifest SHA-256, relocate manifest outside cache_root, and swap cache dir."""
    if not re.fullmatch(r"[0-9a-f]{64}", expected_manifest_sha256):
        shutil.rmtree(staging, ignore_errors=True)
        raise ValueError("COLAB_EXPECTED_MANIFEST_SHA256 is required and must be 64 lowercase hex")
    candidate_manifest = staging / "model-manifest.json"
    if not candidate_manifest.is_file() or candidate_manifest.is_symlink():
        shutil.rmtree(staging, ignore_errors=True)
        raise ValueError("Drive weights archive is missing root model-manifest.json")
    actual_sha = _sha256_file(candidate_manifest)
    if actual_sha != expected_manifest_sha256:
        shutil.rmtree(staging, ignore_errors=True)
        raise ValueError("model-manifest.json SHA-256 mismatch against expected pin")
    MANIFEST_DIR.mkdir(parents=True, exist_ok=True)
    dest_manifest = MANIFEST_DIR / "model-manifest.json"
    shutil.move(str(candidate_manifest), str(dest_manifest))
    os.chmod(dest_manifest, 0o600)
    if CACHE_DIR.exists():
        shutil.rmtree(CACHE_DIR)
    shutil.move(str(staging), str(CACHE_DIR))


def _download_drive_archive(
    file_id: str,
    access_token: str,
    expected_manifest_sha256: str,
    *,
    opener: urllib.request.OpenerDirector | None = None,
) -> None:
    if not re.fullmatch(r"[A-Za-z0-9_-]{10,128}", file_id):
        raise ValueError("Invalid Drive archive file ID")
    url = f"https://www.googleapis.com/drive/v3/files/{file_id}?alt=media"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {access_token}"})
    dl_opener = opener or urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _SafeGoogleRedirectHandler(),
    )
    dl_dir = Path(tempfile.mkdtemp(prefix="oms_dl_", dir="/tmp"))
    os.chmod(dl_dir, 0o700)
    archive_path = dl_dir / "weights.tar"
    total = 0
    staging: Path | None = None
    try:
        with dl_opener.open(req, timeout=600) as resp:
            ctype = str(resp.headers.get("Content-Type", "")).lower()
            if "text/html" in ctype:
                raise ValueError("Drive returned HTML interstitial instead of weights archive")
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(str(archive_path), flags, 0o600)
            with os.fdopen(fd, "wb") as out:
                while True:
                    chunk = resp.read(1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_ARCHIVE_BYTES:
                        raise ValueError("Drive weights archive exceeded 50 GiB cap")
                    out.write(chunk)
        staging = _safe_extract_tar(archive_path)
        _install_verified_cache(staging, expected_manifest_sha256)
        staging = None
    finally:
        if staging is not None:
            shutil.rmtree(staging, ignore_errors=True)
        shutil.rmtree(dl_dir, ignore_errors=True)


def _install_dependencies(commit_sha: str) -> None:
    if not re.fullmatch(r"[0-9a-f]{40}", commit_sha):
        raise ValueError("Invalid ACE-Step commit SHA")
    work_dir = Path(__file__).resolve().parent
    req_file = work_dir / (
        "requirements-gpu-py313.txt" if sys.version_info >= (3, 13) else "requirements-gpu.txt"
    )
    if req_file.is_file():
        subprocess.run(
            [sys.executable, "-m", "pip", "install", "--quiet", "--require-hashes", "-r", str(req_file)],
            check=True,
        )
    if not ACESTEP_DIR.exists():
        subprocess.run(
            ["git", "clone", "--depth", "1", ACESTEP_REPO, str(ACESTEP_DIR)],
            check=True,
        )
    subprocess.run(
        ["git", "-C", str(ACESTEP_DIR), "fetch", "--depth", "1", "origin", commit_sha],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(ACESTEP_DIR), "checkout", "--detach", commit_sha],
        check=True,
    )
    pip_cmd = [sys.executable, "-m", "pip", "install", "--quiet", "--no-build-isolation", "--no-deps"]
    if sys.version_info >= (3, 13):
        pip_cmd.append("--ignore-requires-python")
    pip_cmd.append(str(ACESTEP_DIR))
    subprocess.run(pip_cmd, check=True)


def _read_env_file_safe(env_file: Path) -> dict[str, str]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(env_file), flags)
    fd_owned = True
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("env_file is not a regular file")
        fd_owned = False
        with os.fdopen(fd, "rb") as fh:
            data = fh.read(1024 * 1024)
        parsed = json.loads(data.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("env_file payload must be a JSON object")
        return {str(k): str(v) for k, v in parsed.items()}
    except Exception:
        if fd_owned:
            try:
                os.close(fd)
            except OSError:
                pass
        raise


def main() -> int:
    if len(sys.argv) != 2:
        return 2
    env_file = Path(sys.argv[1])
    cfg: dict[str, str] = {}
    try:
        cfg = _read_env_file_safe(env_file)
    finally:
        env_file.unlink(missing_ok=True)

    lock_fd = open(LOCK_PATH, "w", encoding="utf-8")
    try:
        fcntl.flock(lock_fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return 0

    try:
        _install_dependencies(cfg.get("OMS_ACESTEP_COMMIT_SHA", ""))
        drive_file_id = cfg.get("COLAB_WEIGHTS_DRIVE_FILE_ID", "").strip()
        drive_token = cfg.get("COLAB_DRIVE_ACCESS_TOKEN", "").strip()
        expected_manifest_sha = cfg.get("COLAB_EXPECTED_MANIFEST_SHA256", "").strip().lower()
        allow_unverified = cfg.get("OMS_ALLOW_UNVERIFIED_WEIGHTS", "").strip().lower() == "true"

        if drive_file_id:
            if not drive_token or not expected_manifest_sha:
                raise ValueError("Drive mode requires drive.readonly token and expected manifest SHA-256")
            _download_drive_archive(drive_file_id, drive_token, expected_manifest_sha)
        elif not allow_unverified:
            raise ValueError("Refusing to boot without verified Drive archive or explicit opt-in")

        worker_env = os.environ.copy()
        worker_env["TORCH_FORCE_WEIGHTS_ONLY_LOAD"] = "1"
        worker_env["OMS_WORKER_URL"] = cfg["OMS_WORKER_URL"]
        worker_env["OMS_WORKER_TOKEN"] = cfg["OMS_WORKER_TOKEN"]
        worker_env["OMS_WORKER_ID"] = cfg["OMS_WORKER_ID"]
        worker_env["OMS_IDLE_SHUTDOWN_MINUTES"] = str(cfg.get("OMS_IDLE_SHUTDOWN_MINUTES", "15"))
        worker_env["OMS_LOCAL_CACHE_DIR"] = str(CACHE_DIR)
        manifest_path = MANIFEST_DIR / "model-manifest.json"
        if manifest_path.is_file():
            worker_env["OMS_MODEL_SHA256_MANIFEST"] = str(manifest_path)
        elif allow_unverified:
            worker_env["OMS_ALLOW_UNVERIFIED_WEIGHTS"] = "true"

        worker_script = Path(__file__).resolve().parent / "oms_worker.py"
        proc = subprocess.run([sys.executable, str(worker_script), "--engine", "gpu"], env=worker_env)
        return proc.returncode
    finally:
        for job_tmp in Path("/tmp").glob("oms_job_*"):
            shutil.rmtree(job_tmp, ignore_errors=True)
        try:
            fcntl.flock(lock_fd.fileno(), fcntl.LOCK_UN)
            lock_fd.close()
        except Exception:
            pass
        _unassign_runtime()


if __name__ == "__main__":
    raise SystemExit(main())
'''


def _build_kernel_launcher_code(env_filename: str) -> str:
    """Build a short secret-free launcher that chmods the uploaded env file to 0600 and detaches bootstrap."""
    if not re.fullmatch(r"\.oms_env_[0-9a-f]{24}\.json", env_filename):
        raise ValueError("Invalid ephemeral bootstrap env filename.")
    return (
        "import os, subprocess, sys\n"
        f"_p = os.path.abspath({env_filename!r})\n"
        "try:\n"
        "    os.chmod(_p, 0o600)\n"
        "    _script = os.path.abspath('oms_bootstrap.py')\n"
        "    subprocess.Popen([sys.executable, _script, _p], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, "
        "start_new_session=True, close_fds=True)\n"
        "except Exception:\n"
        "    try:\n"
        "        os.unlink(_p)\n"
        "    except OSError:\n"
        "        pass\n"
        "    raise\n"
    )


async def _default_ws_launcher(ws_url: str, proxy_token: str, code: str) -> None:
    """Execute one launcher cell over Jupyter Kernel WSS (no proxy, no redirects, strict host validation)."""
    if not ws_url.startswith("wss://"):
        raise ValueError("Colab kernel WebSocket URL must use wss://")
    parsed_ws = urlparse(ws_url)
    # Re-validate full URL including params/query/fragment against Colab Google runtime proxy allowlist
    validate_colab_connection_url(
        urlunparse(("https", parsed_ws.netloc, parsed_ws.path, parsed_ws.params, parsed_ws.query, parsed_ws.fragment))
    )
    host = (parsed_ws.hostname or "").strip().lower().rstrip(".")
    port = parsed_ws.port or 443
    pinned_ip = await asyncio.to_thread(
        _resolve_and_verify_public_host, host, port, allow_insecure_localhost=False
    )

    msg_id = str(uuid.uuid4())
    session_id = str(uuid.uuid4())
    ws_connect_url = f"{ws_url}?session_id={session_id}"
    execute_msg = {
        "header": {
            "msg_id": msg_id,
            "username": "oms",
            "session": session_id,
            "date": datetime.now(timezone.utc).isoformat(),
            "msg_type": "execute_request",
            "version": "5.3",
        },
        "parent_header": {},
        "metadata": {},
        "content": {
            "code": code,
            "silent": False,
            "store_history": False,
            "user_expressions": {},
            "allow_stdin": False,
            "stop_on_error": True,
        },
        "channel": "shell",
        "buffers": [],
    }
    async with _NoRedirectWebSocketConnect(
        ws_connect_url,
        additional_headers={
            "X-Colab-Runtime-Proxy-Token": proxy_token,
            "X-Colab-Client-Agent": "oms",
        },
        proxy=None,
        host=pinned_ip,
        server_hostname=host,
        open_timeout=30.0,
        close_timeout=5.0,
        max_size=1024 * 1024,
    ) as ws:
        await ws.send(json.dumps(execute_msg))
        deadline = asyncio.get_running_loop().time() + 30.0
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise TimeoutError("Timed out waiting for Jupyter execute_reply")
            raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
            if isinstance(raw, bytes):
                continue
            frame = json.loads(raw)
            if (
                frame.get("parent_header", {}).get("msg_id") == msg_id
                and frame.get("header", {}).get("msg_type") == "execute_reply"
            ):
                if frame.get("content", {}).get("status") != "ok":
                    raise _ColabErrorCode("colab_kernel_execute_error")
                return


class ColabWakeAdapter(ServerlessWakeAdapter):
    """Official Google Colab API (`v1beta`) adapter with single-runtime reuse and explicit stop()."""

    provider_name = "colab"

    def __init__(
        self,
        *,
        client_id: str,
        client_secret: str,
        refresh_token: str,
        public_worker_url: str,
        worker_token: str,
        worker_id: str = "colab-auto-1",
        gpu_type: str = "L4",
        runtime_shape: str = "SHAPE_STANDARD",
        runtime_id: str = "oms-worker",
        idle_shutdown_minutes: int = 15,
        acestep_commit_sha: str = "2e59c9d00d62c86ddb3d3b779203a20663f001f7",
        weights_drive_file_id: str | None = None,
        drive_refresh_token: str | None = None,
        expected_manifest_sha256: str | None = None,
        allow_unverified_weights: bool = False,
        worker_files_dir: Path | None = None,
        allow_insecure_localhost: bool = False,
        timeout_seconds: float = 20.0,
        operation_wait_seconds: float = 90.0,
        precondition_retry_delay_seconds: float = 12.0,
        transport: httpx.AsyncBaseTransport | None = None,
        ws_launcher: WsLauncher | None = None,
    ) -> None:
        self._client_id = (client_id or "").strip()
        self._client_secret = (client_secret or "").strip()
        self._refresh_token = (refresh_token or "").strip()
        self._worker_token = (worker_token or "").strip()
        self._drive_refresh_token = (drive_refresh_token or "").strip() or None
        if not self._client_id or not self._client_secret or not self._refresh_token:
            raise ValueError("Colab OAuth credentials must not be empty.")
        if not self._worker_token:
            raise ValueError("WORKER_BEARER_TOKEN must not be empty for Colab auto-wake.")
        self.public_worker_url = validate_serverless_wake_url(
            public_worker_url, allow_insecure_localhost=allow_insecure_localhost
        )
        self.worker_id = (worker_id or "").strip()
        if not _WORKER_ID_RE.fullmatch(self.worker_id):
            raise ValueError("Invalid COLAB_WORKER_ID.")
        self.gpu_type = (gpu_type or "L4").strip().upper()
        if self.gpu_type not in _ALLOWED_GPU_TYPES:
            raise ValueError("Invalid COLAB_GPU_TYPE.")
        self.runtime_shape = (runtime_shape or "SHAPE_STANDARD").strip().upper()
        if self.runtime_shape not in _ALLOWED_SHAPES:
            raise ValueError("Invalid COLAB_RUNTIME_SHAPE.")
        self.runtime_id = (runtime_id or "oms-worker").strip()
        if not _RUNTIME_ID_RE.fullmatch(self.runtime_id):
            raise ValueError("Invalid COLAB_RUNTIME_ID.")
        self.idle_shutdown_minutes = max(1, min(240, int(idle_shutdown_minutes)))
        self.acestep_commit_sha = (acestep_commit_sha or "").strip().lower()
        if not _COMMIT_SHA_RE.fullmatch(self.acestep_commit_sha):
            raise ValueError("Invalid COLAB_ACESTEP_COMMIT_SHA.")
        cleaned_drive = (weights_drive_file_id or "").strip() or None
        if cleaned_drive is not None and not _DRIVE_FILE_ID_RE.fullmatch(cleaned_drive):
            raise ValueError("Invalid COLAB_WEIGHTS_DRIVE_FILE_ID.")
        cleaned_manifest_sha = (expected_manifest_sha256 or "").strip().lower() or None
        if cleaned_manifest_sha is not None and not _SHA256_HEX_RE.fullmatch(cleaned_manifest_sha):
            raise ValueError("Invalid COLAB_EXPECTED_MANIFEST_SHA256.")
        self.weights_drive_file_id = cleaned_drive
        self.expected_manifest_sha256 = cleaned_manifest_sha
        self.allow_unverified_weights = bool(allow_unverified_weights)
        if self.weights_drive_file_id:
            if not self._drive_refresh_token:
                raise ValueError(
                    "Separate COLAB_DRIVE_OAUTH_REFRESH_TOKEN (drive.readonly) is required when COLAB_WEIGHTS_DRIVE_FILE_ID is set."
                )
            if not self.expected_manifest_sha256:
                raise ValueError(
                    "COLAB_EXPECTED_MANIFEST_SHA256 is required when COLAB_WEIGHTS_DRIVE_FILE_ID is set."
                )
        elif not self.allow_unverified_weights:
            raise ValueError(
                "Either provide verified Drive weights + manifest pin or set allow_unverified_weights=True."
            )
        self.worker_files_dir = worker_files_dir or (Path(__file__).resolve().parents[2] / "worker")
        self._timeout_seconds = timeout_seconds
        self._operation_wait_seconds = operation_wait_seconds
        delay = float(precondition_retry_delay_seconds)
        if not math.isfinite(delay) or delay < 0.0 or delay > 60.0:
            raise ValueError("precondition_retry_delay_seconds must be finite and between 0 and 60.")
        self._precondition_retry_delay_seconds = delay
        self._transport = transport
        self._ws_launcher = ws_launcher or _default_ws_launcher

    def _secrets(self, *extra: str) -> tuple[str, ...]:
        base = [self._client_id, self._client_secret, self._refresh_token, self._worker_token]
        if self._drive_refresh_token:
            base.append(self._drive_refresh_token)
        base.extend(extra)
        return tuple(base)

    async def _read_json_capped(self, resp: httpx.Response) -> dict[str, Any]:
        chunks: list[bytes] = []
        total = 0
        async for chunk in resp.aiter_bytes():
            total += len(chunk)
            if total > _MAX_API_RESPONSE_BYTES:
                raise ValueError("Upstream Colab API response exceeded size limit.")
            chunks.append(chunk)
        if not chunks:
            return {}
        data = json.loads(b"".join(chunks).decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Upstream Colab API response was not a JSON object.")
        return data

    async def _pin_conn_url(self, url: str) -> tuple[str, dict[str, str], dict[str, Any]]:
        if self._transport is not None:
            return url, {}, {}
        parsed = urlparse(url)
        host = (parsed.hostname or "").strip().lower().rstrip(".")
        port = parsed.port or 443
        pinned_ip = await asyncio.to_thread(
            _resolve_and_verify_public_host, host, port, allow_insecure_localhost=False
        )
        target_url, host_header, extensions = _build_pinned_request_target(url, pinned_ip)
        return target_url, {"Host": host_header}, extensions

    async def _refresh_access_token(self, client: httpx.AsyncClient, refresh_token: str) -> str:
        async with client.stream(
            "POST",
            OAUTH_TOKEN_URL,
            data={
                "grant_type": "refresh_token",
                "client_id": self._client_id,
                "client_secret": self._client_secret,
                "refresh_token": refresh_token,
            },
            timeout=15.0,
        ) as resp:
            if resp.status_code != 200:
                raise _ColabErrorCode(f"oauth_refresh_http_{resp.status_code}")
            data = await self._read_json_capped(resp)
        token = str(data.get("access_token") or "").strip()
        if not token:
            raise _ColabErrorCode("oauth_refresh_missing_token")
        return token

    async def _fetch_runtime(
        self, client: httpx.AsyncClient, auth_headers: dict[str, str]
    ) -> dict[str, Any] | None:
        async with client.stream(
            "GET",
            f"{COLAB_API_BASE}/runtimes/{self.runtime_id}",
            headers=auth_headers,
            timeout=self._timeout_seconds,
        ) as resp:
            if resp.status_code == 404:
                return None
            if resp.status_code != 200:
                raise _ColabErrorCode(f"colab_get_runtime_http_{resp.status_code}")
            return await self._read_json_capped(resp)

    async def _wait_for_operation(
        self, client: httpx.AsyncClient, auth_headers: dict[str, str], op: dict[str, Any]
    ) -> dict[str, Any]:
        current = op
        deadline = asyncio.get_running_loop().time() + self._operation_wait_seconds
        while not current.get("done", False):
            op_name = str(current.get("name") or "").strip()
            if ".." in op_name.split("/") or not _OP_NAME_RE.fullmatch(op_name):
                raise _ColabErrorCode("colab_invalid_operation_name")
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise TimeoutError("colab_operation_timeout")
            wait_sec = min(20.0, remaining)
            async with client.stream(
                "GET",
                f"{COLAB_API_BASE}/{op_name}:wait",
                headers=auth_headers,
                params={"timeout": f"{int(max(1, wait_sec))}s"},
                timeout=wait_sec + 10.0,
            ) as resp:
                status_code = resp.status_code
                data = await self._read_json_capped(resp) if status_code == 200 else {}
            if status_code in (404, 501):
                async with client.stream(
                    "GET",
                    f"{COLAB_API_BASE}/{op_name}",
                    headers=auth_headers,
                    timeout=self._timeout_seconds,
                ) as fb_resp:
                    if fb_resp.status_code != 200:
                        raise _ColabErrorCode(f"colab_operation_http_{fb_resp.status_code}")
                    current = await self._read_json_capped(fb_resp)
            elif status_code != 200:
                raise _ColabErrorCode(f"colab_operation_http_{status_code}")
            else:
                current = data
            if not current.get("done", False):
                await asyncio.sleep(min(2.0, max(0.1, remaining)))
        err = current.get("error")
        if isinstance(err, dict):
            code = err.get("code")
            if code == 6:  # ALREADY_EXISTS
                return {"_already_exists": True}
            safe_code = code if (isinstance(code, int) and not isinstance(code, bool)) else "unknown"
            raise _ColabErrorCode(f"colab_operation_error_{safe_code}")
        resp_obj = current.get("response")
        return resp_obj if isinstance(resp_obj, dict) else {}

    async def _get_or_create_runtime(
        self, client: httpx.AsyncClient, access_token: str
    ) -> tuple[str, str]:
        auth_headers = {"Authorization": f"Bearer {access_token}"}
        runtime = await self._fetch_runtime(client, auth_headers)
        if runtime is None:
            for attempt in range(2):
                request_id = str(uuid.uuid4())
                async with client.stream(
                    "POST",
                    f"{COLAB_API_BASE}/runtimes",
                    headers=auth_headers,
                    params={"runtimeId": self.runtime_id, "requestId": request_id},
                    json={
                        "runtimeSpec": {
                            "variant": "VARIANT_GPU",
                            "accelerator": self.gpu_type,
                            "shape": self.runtime_shape,
                        }
                    },
                    timeout=self._timeout_seconds,
                ) as resp:
                    if resp.status_code not in (200, 201, 202):
                        raise _ColabErrorCode(f"colab_create_runtime_http_{resp.status_code}")
                    op = await self._read_json_capped(resp)
                try:
                    op_result = await self._wait_for_operation(client, auth_headers, op)
                except _ColabErrorCode as exc:
                    if attempt == 0 and str(exc) == "colab_operation_error_9":
                        if self._precondition_retry_delay_seconds > 0:
                            await asyncio.sleep(self._precondition_retry_delay_seconds)
                        runtime = await self._fetch_runtime(client, auth_headers)
                        if runtime is not None:
                            break
                        continue
                    raise
                if op_result.get("_already_exists") or not op_result.get("connectionInfo"):
                    runtime = await self._fetch_runtime(client, auth_headers)
                else:
                    runtime = op_result
                break
        if not runtime or not isinstance(runtime.get("connectionInfo"), dict):
            raise _ColabErrorCode("colab_missing_connection_info")
        conn_info = runtime["connectionInfo"]
        conn_url = validate_colab_connection_url(str(conn_info.get("url") or ""))
        proxy_token = str(conn_info.get("token") or "").strip()
        if not proxy_token:
            raise _ColabErrorCode("colab_missing_proxy_token")
        return conn_url, proxy_token

    async def _upload_text_file(
        self,
        client: httpx.AsyncClient,
        conn_url: str,
        proxy_token: str,
        remote_name: str,
        content: str,
    ) -> None:
        target_url, pin_headers, ext = await self._pin_conn_url(f"{conn_url}/api/contents/{remote_name}")
        headers = {"X-Colab-Runtime-Proxy-Token": proxy_token, **pin_headers}
        resp = await client.put(
            target_url,
            headers=headers,
            json={"type": "file", "format": "text", "content": content},
            extensions=ext or None,
            timeout=self._timeout_seconds,
        )
        if resp.status_code not in (200, 201):
            raise _ColabErrorCode(f"colab_upload_http_{resp.status_code}")

    async def _upload_and_launch_worker(
        self,
        client: httpx.AsyncClient,
        conn_url: str,
        proxy_token: str,
        drive_access_token: str,
    ) -> None:
        for filename in _WORKER_FILENAMES:
            raw = await asyncio.to_thread(_read_worker_file_safe, self.worker_files_dir, filename)
            await self._upload_text_file(
                client, conn_url, proxy_token, filename, raw.decode("utf-8")
            )
        await self._upload_text_file(
            client, conn_url, proxy_token, "oms_bootstrap.py", _build_bootstrap_script()
        )
        target_url, pin_headers, ext = await self._pin_conn_url(f"{conn_url}/api/kernels")
        headers = {"X-Colab-Runtime-Proxy-Token": proxy_token, **pin_headers}
        async with client.stream(
            "POST",
            target_url,
            headers=headers,
            json={"name": "python3"},
            extensions=ext or None,
            timeout=self._timeout_seconds,
        ) as k_resp:
            if k_resp.status_code not in (200, 201):
                raise _ColabErrorCode(f"colab_kernel_create_http_{k_resp.status_code}")
            kernel_data = await self._read_json_capped(k_resp)
        kernel_id = str(kernel_data.get("id") or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9-]+", kernel_id):
            raise _ColabErrorCode("colab_invalid_kernel_id")

        env_payload: dict[str, str] = {
            "OMS_WORKER_URL": self.public_worker_url,
            "OMS_WORKER_TOKEN": self._worker_token,
            "OMS_WORKER_ID": self.worker_id,
            "OMS_IDLE_SHUTDOWN_MINUTES": str(self.idle_shutdown_minutes),
            "OMS_ACESTEP_COMMIT_SHA": self.acestep_commit_sha,
        }
        if self.weights_drive_file_id:
            env_payload["COLAB_WEIGHTS_DRIVE_FILE_ID"] = self.weights_drive_file_id
            env_payload["COLAB_DRIVE_ACCESS_TOKEN"] = drive_access_token
            env_payload["COLAB_EXPECTED_MANIFEST_SHA256"] = self.expected_manifest_sha256 or ""
        elif self.allow_unverified_weights:
            env_payload["OMS_ALLOW_UNVERIFIED_WEIGHTS"] = "true"

        env_filename = f".oms_env_{secrets.token_hex(12)}.json"
        await self._upload_text_file(
            client,
            conn_url,
            proxy_token,
            env_filename,
            json.dumps(env_payload, separators=(",", ":")),
        )

        ws_url = "wss://" + conn_url.removeprefix("https://") + f"/api/kernels/{kernel_id}/channels"
        code = _build_kernel_launcher_code(env_filename)
        await self._ws_launcher(ws_url, proxy_token, code)

    async def wake(self, *, reason: str, job_count: int = 1) -> WakeResult:  # noqa: ARG002
        access_token = ""
        drive_access_token = ""
        proxy_token = ""
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout_seconds,
                follow_redirects=False,
                trust_env=False,
                transport=self._transport,
            ) as client:
                access_token = await self._refresh_access_token(client, self._refresh_token)
                conn_url, proxy_token = await self._get_or_create_runtime(client, access_token)
                if self.weights_drive_file_id and self._drive_refresh_token:
                    drive_access_token = await self._refresh_access_token(
                        client, self._drive_refresh_token
                    )
                await self._upload_and_launch_worker(
                    client, conn_url, proxy_token, drive_access_token
                )
            return WakeResult(
                triggered=True,
                status="dispatched",
                provider=self.provider_name,
                detail=f"runtime:{self.runtime_id}",
            )
        except Exception as exc:
            raw_code = (
                _scrub_all_secrets(str(exc), self._secrets(access_token, drive_access_token, proxy_token))
                if isinstance(exc, _ColabErrorCode)
                else type(exc).__name__
            )
            error_code = _sanitize_error_code(raw_code, "colab_wake_error")
            logger.warning("colab_wake_failed: %s", error_code, extra={"error_code": error_code})
            return WakeResult(
                triggered=False,
                status="failed",
                provider=self.provider_name,
                detail=error_code,
            )

    async def stop(self) -> WakeResult:
        access_token = ""
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout_seconds,
                follow_redirects=False,
                trust_env=False,
                transport=self._transport,
            ) as client:
                access_token = await self._refresh_access_token(client, self._refresh_token)
                resp = await client.delete(
                    f"{COLAB_API_BASE}/runtimes/{self.runtime_id}",
                    headers={"Authorization": f"Bearer {access_token}"},
                    timeout=self._timeout_seconds,
                )
            if resp.status_code == 404:
                return WakeResult(
                    triggered=True,
                    status="dispatched",
                    provider=self.provider_name,
                    detail="already_stopped",
                )
            if resp.status_code in (200, 204):
                return WakeResult(
                    triggered=True,
                    status="dispatched",
                    provider=self.provider_name,
                    detail="runtime_deleted",
                )
            return WakeResult(
                triggered=False,
                status="failed",
                provider=self.provider_name,
                detail=f"http_status_{resp.status_code}",
            )
        except Exception as exc:
            raw_code = (
                _scrub_all_secrets(str(exc), self._secrets(access_token))
                if isinstance(exc, _ColabErrorCode)
                else type(exc).__name__
            )
            error_code = _sanitize_error_code(raw_code, "colab_stop_error")
            logger.warning("colab_stop_failed: %s", error_code, extra={"error_code": error_code})
            return WakeResult(
                triggered=False,
                status="failed",
                provider=self.provider_name,
                detail=error_code,
            )
