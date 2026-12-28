#!/usr/bin/env python3
"""Loopback-only deterministic demo fixture seeder for Open Music Studio tutorials.

Pure Python stdlib helper that generates an in-memory synthetic sine-wave WAV seed
(no binary audio fixtures committed to git) and optionally uploads it to a local
loopback Open Music Studio instance to prepare Playwright tutorial capture.

Environment variables (preferred over CLI flags; no hardcoded credentials):
  OMS_DEMO_EMAIL       Demo account email on the local loopback instance.
  OMS_DEMO_PASSWORD    Demo account password.
  OMS_DEMO_TOTP_SECRET Optional Base32 TOTP secret (RFC 6238) for MFA verification.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import http.cookiejar
import io
import json
import math
import os
import secrets
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import wave
from typing import Any

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_ALLOWED_SCHEMES = frozenset({"http", "https"})
_MAX_RESPONSE_BYTES = 1024 * 1024
_FORBIDDEN_MULTIPART_CHARS = frozenset({"\r", "\n", "\x00", '"'})


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Fail-closed redirect handler refusing all HTTP redirects."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        raise urllib.error.HTTPError(
            newurl,
            code,
            "Redirects are disabled for loopback seeding",
            headers,
            fp,
        )


def _reject_json_constant(value: str) -> Any:
    raise ValueError(f"Non-standard JSON constant rejected: {value!r}")


def _validate_csrf_token(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("CSRF token must be a string")
    if not value or any(ch in value for ch in ("\r", "\n", "\x00")):
        raise ValueError("CSRF token must be a non-empty single-line string")
    return value


def _validate_multipart_header_value(value: str, field_label: str) -> None:
    if not isinstance(value, str) or any(ch in _FORBIDDEN_MULTIPART_CHARS for ch in value):
        raise ValueError(f"Invalid characters in multipart {field_label}")


def validate_loopback_base_url(raw_url: str) -> str:
    """Validate that --base-url targets a bare loopback HTTP/HTTPS origin only (fail-closed)."""
    if not isinstance(raw_url, str) or not raw_url:
        raise ValueError("base-url must be a non-empty string")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_url):
        raise ValueError("base-url must not contain control characters")
    candidate = raw_url.strip()
    if not candidate or any(ch.isspace() for ch in candidate):
        raise ValueError("base-url must not contain whitespace")
    if "\\" in candidate:
        raise ValueError("base-url must not contain backslashes")

    parsed = urllib.parse.urlparse(candidate)
    scheme = (parsed.scheme or "").lower()
    if scheme not in _ALLOWED_SCHEMES:
        raise ValueError("base-url scheme must be http or https")
    if parsed.path not in ("", "/"):
        raise ValueError("base-url must not include a path")
    if parsed.params or parsed.query or parsed.fragment:
        raise ValueError("base-url must not include params, query, or fragment")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("base-url must not embed credentials")

    if parsed.netloc == "::1":
        return f"{scheme}://[::1]"

    host = (parsed.hostname or "").lower()
    if host not in _LOOPBACK_HOSTS:
        raise ValueError("base-url must target loopback only (127.0.0.1, localhost, or ::1)")

    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("base-url contains an invalid port") from exc
    if port is not None and not (1 <= port <= 65535):
        raise ValueError("base-url port must be between 1 and 65535")

    port_part = f":{port}" if port is not None else ""
    if host == "::1":
        return f"{scheme}://[::1]{port_part}"
    return f"{scheme}://{host}{port_part}"


def generate_sine_wav_bytes(
    *,
    duration_sec: float = 3.0,
    sample_rate: int = 48000,
    freq_hz: float = 440.0,
    amplitude: float = 0.35,
    channels: int = 2,
) -> bytes:
    """Generate a deterministic PCM 16-bit sine-wave WAV payload entirely in memory."""
    if not math.isfinite(duration_sec) or duration_sec <= 0 or duration_sec > 30:
        raise ValueError("duration_sec must be between 0 and 30")
    if sample_rate < 8000 or sample_rate > 96000:
        raise ValueError("sample_rate must be between 8000 and 96000")
    if channels not in (1, 2):
        raise ValueError("channels must be 1 or 2")

    n_frames = int(duration_sec * sample_rate)
    peak = int(max(0.01, min(0.95, amplitude)) * 32767)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        frames = bytearray()
        two_pi_f = 2.0 * math.pi * freq_hz
        for i in range(n_frames):
            # Apply short fade-in/out envelope to avoid clicks.
            env = 1.0
            fade_frames = min(480, n_frames // 10)
            if fade_frames > 0:
                if i < fade_frames:
                    env = i / fade_frames
                elif i >= n_frames - fade_frames:
                    env = (n_frames - 1 - i) / fade_frames
            sample = int(peak * env * math.sin(two_pi_f * (i / sample_rate)))
            packed = struct.pack("<h", sample)
            frames.extend(packed * channels)
        wf.writeframes(bytes(frames))
    return buf.getvalue()


def generate_totp_code(base32_secret: str, *, timestamp: float | None = None, step_sec: int = 30) -> str:
    """Compute a 6-digit RFC 6238 TOTP code using pure Python stdlib."""
    cleaned = "".join(base32_secret.split()).upper()
    padding = (-len(cleaned)) % 8
    key = base64.b32decode(cleaned + ("=" * padding), casefold=True)
    counter = int((time.time() if timestamp is None else timestamp) // step_sec)
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code_int = (struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF) % 1_000_000
    return f"{code_int:06d}"


def build_multipart_form(
    *,
    fields: dict[str, str],
    file_field: str,
    filename: str,
    content_type: str,
    data: bytes,
) -> tuple[bytes, str]:
    """Build a minimal RFC 7578 multipart/form-data payload with header and boundary safety checks."""
    _validate_multipart_header_value(file_field, "file_field")
    _validate_multipart_header_value(filename, "filename")
    _validate_multipart_header_value(content_type, "content_type")
    if not file_field or not filename or not content_type:
        raise ValueError("Multipart file_field, filename, and content_type must be non-empty")

    encoded_fields: list[tuple[str, bytes]] = []
    for name, value in fields.items():
        _validate_multipart_header_value(name, "field name")
        if not name:
            raise ValueError("Multipart field name must be non-empty")
        encoded_fields.append((name, value.encode("utf-8")))

    boundary: str | None = None
    for _ in range(16):
        candidate = f"----oms-demo-{secrets.token_hex(12)}"
        candidate_bytes = candidate.encode("ascii")
        if candidate_bytes in data:
            continue
        if any(candidate_bytes in val_bytes for _, val_bytes in encoded_fields):
            continue
        boundary = candidate
        break
    if boundary is None:
        raise ValueError("Unable to generate collision-free multipart boundary")

    body = bytearray()
    for name, value_bytes in encoded_fields:
        body.extend(f"--{boundary}\r\n".encode("utf-8"))
        body.extend(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8"))
        body.extend(value_bytes)
        body.extend(b"\r\n")
    body.extend(f"--{boundary}\r\n".encode("utf-8"))
    body.extend(
        f'Content-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'.encode("utf-8")
    )
    body.extend(f"Content-Type: {content_type}\r\n\r\n".encode("utf-8"))
    body.extend(data)
    body.extend(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    return bytes(body), f"multipart/form-data; boundary={boundary}"


class LoopbackStudioClient:
    """Minimal cookie-jar urllib client bound strictly to a loopback Open Music Studio origin."""

    def __init__(self, base_url: str) -> None:
        self.base_url = validate_loopback_base_url(base_url)
        self._jar = http.cookiejar.CookieJar()
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            _NoRedirectHandler(),
            urllib.request.HTTPCookieProcessor(self._jar),
        )
        self._csrf_token: str | None = None

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        payload: dict[str, Any] | None = None,
        raw_body: bytes | None = None,
        content_type: str | None = None,
    ) -> Any:
        url = f"{self.base_url}{path}"
        headers: dict[str, str] = {"Accept": "application/json"}
        if self._csrf_token and method.upper() in {"POST", "PUT", "PATCH", "DELETE"}:
            headers["X-CSRF-Token"] = _validate_csrf_token(self._csrf_token)
        body: bytes | None = raw_body
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        elif content_type is not None:
            headers["Content-Type"] = content_type
        req = urllib.request.Request(url, data=body, headers=headers, method=method.upper())
        with self._opener.open(req, timeout=30) as resp:
            raw = resp.read(_MAX_RESPONSE_BYTES + 1)
        if len(raw) > _MAX_RESPONSE_BYTES:
            raise ValueError(f"Loopback API response exceeded {_MAX_RESPONSE_BYTES} bytes")
        if not raw:
            return {}
        try:
            return json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
        except RecursionError as exc:
            raise ValueError("Loopback API JSON response nesting too deep") from exc

    def login(self, email: str, password: str, totp_secret: str | None = None) -> dict[str, Any]:
        login_res = self._request_json(
            "POST",
            "/api/auth/login",
            payload={"email": email, "password": password},
        )
        if not isinstance(login_res, dict):
            raise ValueError("Unexpected login response format")
        self._csrf_token = _validate_csrf_token(login_res.get("csrf_token"))
        if not login_res.get("mfa_verified"):
            if not totp_secret:
                raise RuntimeError(
                    "Account requires MFA verification; set OMS_DEMO_TOTP_SECRET or pass --totp-secret."
                )
            code = generate_totp_code(totp_secret)
            endpoint = "/api/auth/mfa/verify" if login_res.get("mfa_enrolled") else "/api/auth/mfa/verify-enroll"
            verify_res = self._request_json("POST", endpoint, payload={"code": code})
            if not isinstance(verify_res, dict):
                raise ValueError("Unexpected MFA verification response format")
            if verify_res.get("csrf_token") is not None:
                self._csrf_token = _validate_csrf_token(verify_res["csrf_token"])
        return login_res

    def get_default_workspace_id(self) -> str:
        ws_list = self._request_json("GET", "/api/workspaces")
        if not isinstance(ws_list, list) or not ws_list or not all(isinstance(w, dict) for w in ws_list):
            raise RuntimeError("No valid workspace found for demo account")
        default_ws = next((w for w in ws_list if w.get("is_default")), ws_list[0])
        return str(default_ws["id"])

    def upload_audio_seed(
        self,
        *,
        title: str,
        wav_bytes: bytes,
        workspace_id: str | None = None,
        filename: str = "demo-seed.wav",
    ) -> dict[str, Any]:
        fields = {"title": title, "source_type": "upload"}
        if workspace_id:
            fields["workspace_id"] = workspace_id
        body, content_type = build_multipart_form(
            fields=fields,
            file_field="file",
            filename=filename,
            content_type="audio/wav",
            data=wav_bytes,
        )
        res = self._request_json("POST", "/api/seeds", raw_body=body, content_type=content_type)
        if not isinstance(res, dict):
            raise ValueError("Unexpected seed upload response format")
        return res


def _print_capture_instructions(base_url: str, *, seed_id: str | None = None) -> None:
    print(f"Loopback target verified: {base_url}")
    if seed_id:
        print(f"Uploaded synthetic demo audio seed: {seed_id}")
    else:
        print("Dry mode: generated synthetic WAV fixture in memory (nothing uploaded).")
    print("")
    print("Next steps for local Playwright tutorial capture:")
    print("1. Start the local backend and Vite dev server on loopback (127.0.0.1:5173).")
    print("2. Render starter storyboards with tutorial-craft into tutorials/rendered/:")
    print("   tutorial-craft render tutorials/storyboards/01-first-track-create.yaml --out tutorials/rendered")
    print("   tutorial-craft render tutorials/storyboards/02-studio-stems-and-vocal-tune.yaml --out tutorials/rendered")
    print("   tutorial-craft render tutorials/storyboards/03-seeds-covers-and-actions.yaml --out tutorials/rendered")
    print("3. Confirm tutorials/rendered/manifest.json is present, then open Help & Ops Wiki.")


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Seed deterministic synthetic audio fixtures into a loopback-only OMS instance."
    )
    parser.add_argument(
        "--base-url",
        default="http://127.0.0.1:8000",
        help="Loopback OMS backend base URL (127.0.0.1, localhost, or ::1 only).",
    )
    parser.add_argument(
        "--email",
        default=os.environ.get("OMS_DEMO_EMAIL", ""),
        help="Demo user email (defaults to OMS_DEMO_EMAIL env var).",
    )
    parser.add_argument(
        "--password",
        default=os.environ.get("OMS_DEMO_PASSWORD", ""),
        help="Demo user password (prefer OMS_DEMO_PASSWORD env var over CLI flag to avoid shell/process exposure).",
    )
    parser.add_argument(
        "--totp-secret",
        default=os.environ.get("OMS_DEMO_TOTP_SECRET", ""),
        help="Optional Base32 TOTP secret (prefer OMS_DEMO_TOTP_SECRET env var over CLI flag to avoid shell/process exposure).",
    )
    parser.add_argument(
        "--seed-title",
        default="Synthetic Demo Sine Seed",
        help="Title for the uploaded synthetic WAV seed.",
    )
    parser.add_argument(
        "--duration-sec",
        type=float,
        default=3.0,
        help="Duration of generated sine-wave WAV in seconds (default: 3.0).",
    )
    parser.add_argument(
        "--upload",
        action="store_true",
        help="Authenticate and upload the synthetic seed to the loopback backend.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        base_url = validate_loopback_base_url(args.base_url)
        wav_bytes = generate_sine_wav_bytes(duration_sec=args.duration_sec)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if not args.upload:
        print(f"Generated synthetic stereo WAV fixture ({len(wav_bytes)} bytes, {args.duration_sec:.1f}s).")
        _print_capture_instructions(base_url)
        return 0

    if not args.email or not args.password:
        print(
            "Error: --upload requires OMS_DEMO_EMAIL/--email and OMS_DEMO_PASSWORD/--password.",
            file=sys.stderr,
        )
        return 2

    client = LoopbackStudioClient(base_url)
    try:
        client.login(args.email, args.password, totp_secret=args.totp_secret or None)
        workspace_id = client.get_default_workspace_id()
        seed = client.upload_audio_seed(
            title=args.seed_title,
            wav_bytes=wav_bytes,
            workspace_id=workspace_id,
        )
    except urllib.error.HTTPError as exc:
        print(f"Error: loopback API returned HTTP {exc.code}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"Error: demo seeding failed ({type(exc).__name__})", file=sys.stderr)
        return 1

    _print_capture_instructions(base_url, seed_id=str(seed.get("id", "unknown")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
