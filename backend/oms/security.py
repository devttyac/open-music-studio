"""Security primitives: Argon2id, MultiFernet TOTP MFA, recovery codes, sessions, CSRF, rate limiting, StruQ."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import string
import time
import unicodedata
from collections import deque
from typing import Any

import pyotp
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError
from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

# Strong Argon2id parameters (OWASP-aligned; memory-hard).
_ARGON2 = PasswordHasher(
    time_cost=2,
    memory_cost=65536,
    parallelism=2,
    hash_len=32,
    salt_len=16,
)

# Dedicated lighter Argon2id parameters for single-use high-entropy 48-bit recovery codes.
_RECOVERY_ARGON2 = PasswordHasher(
    time_cost=2,
    memory_cost=16384,
    parallelism=1,
    hash_len=32,
    salt_len=16,
)

# Precomputed valid Argon2id dummy hash for constant-time unknown-user login verification.
_DUMMY_PASSWORD_HASH = _ARGON2.hash("oms-dummy-constant-time-sentinel-value")

_RECOVERY_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_TEMP_PASSWORD_SYMBOLS = "!@#$%^&*-_+="

# Case-insensitive XML delimiter & Qwen/LLM control tags with optional whitespace/attributes.
_XML_DELIMITER_TAG_RE = re.compile(
    r"<\s*(/?)\s*(oms_user_data|oms_system|untrusted_[a-z0-9_-]*|system|assistant|user|think|tool_call|tool_response|tools|developer|instruction|prompt|context)\b([^>]*)>",
    re.IGNORECASE,
)

# Bracketed Llama/Mistral/LLM control markers (`[INST]`, `[/INST]`, `<<SYS>>`, `<</SYS>>`).
_INST_MARKER_RE = re.compile(r"\[\s*(/?)\s*INST\s*\]", re.IGNORECASE)
_SYS_MARKER_RE = re.compile(r"<<\s*(/?)\s*SYS\s*>>", re.IGNORECASE)

# Qwen / ChatML / LLM control token patterns (`<|im_start|>`, `<|im_end|>`, `<|endoftext|>`, etc.).
_CHATML_TOKEN_RE = re.compile(r"<\|\s*([^|<>]{1,64})\s*\|>")

_EXTRA_FORBIDDEN_CODEPOINTS = frozenset(
    {
        0x0085,  # NEL
        0x2028,  # Line Separator
        0x2029,  # Paragraph Separator
        0xFEFF,  # BOM / ZWNBSP
    }
)


def _is_forbidden_unicode_char(ch: str) -> bool:
    cp = ord(ch)
    if ch in ("\n", "\t"):
        return False
    if cp in _EXTRA_FORBIDDEN_CODEPOINTS:
        return True
    # C0/C1 controls
    if cp <= 0x1F or 0x7F <= cp <= 0x9F:
        return True
    # Zero-width & bidi marks/overrides/isolates
    if 0x200B <= cp <= 0x200F or 0x202A <= cp <= 0x202E or 0x2066 <= cp <= 0x2069:
        return True
    # Unicode Tags block (invisible ASCII smuggling)
    if 0xE0000 <= cp <= 0xE007F:
        return True
    cat = unicodedata.category(ch)
    if cat in ("Cc", "Cf"):
        return True
    return False


# ---------------------------------------------------------------------------
# Passwords
# ---------------------------------------------------------------------------


def validate_password_policy(password: str) -> None:
    """Enforce baseline password strength policy."""
    if len(password) < 12:
        raise ValueError("Password must be at least 12 characters long")
    has_upper = any(c.isupper() for c in password)
    has_lower = any(c.islower() for c in password)
    has_digit = any(c.isdigit() for c in password)
    if not (has_upper and has_lower and has_digit):
        raise ValueError("Password must include uppercase, lowercase, and numeric characters")


def generate_temp_password(length: int = 16) -> str:
    """Generate a CSPRNG temporary password satisfying the password policy."""
    if length < 16:
        raise ValueError("Temporary password length must be at least 16 characters")
    alphabet = string.ascii_uppercase + string.ascii_lowercase + string.digits + _TEMP_PASSWORD_SYMBOLS
    chars = [
        secrets.choice(string.ascii_uppercase),
        secrets.choice(string.ascii_lowercase),
        secrets.choice(string.digits),
        secrets.choice(_TEMP_PASSWORD_SYMBOLS),
    ]
    chars.extend(secrets.choice(alphabet) for _ in range(length - len(chars)))
    secrets.SystemRandom().shuffle(chars)
    password = "".join(chars)
    validate_password_policy(password)
    return password


def hash_password(password: str) -> str:
    return _ARGON2.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return _ARGON2.verify(password_hash, password)
    except (VerifyMismatchError, InvalidHashError):
        return False


def verify_dummy_password(password: str) -> None:
    """Perform a constant-time Argon2id check when the target account does not exist."""
    verify_password(password, _DUMMY_PASSWORD_HASH)


# ---------------------------------------------------------------------------
# HKDF + MultiFernet TOTP Secret Encryption & RFC 6238 TOTP
# ---------------------------------------------------------------------------


def _derive_fernet(raw_key: str, info: bytes = b"oms-totp-secret-v1") -> Fernet:
    hkdf = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=b"open-music-studio-hkdf-salt-v1",
        info=info,
    )
    key = base64.urlsafe_b64encode(hkdf.derive(raw_key.encode("utf-8")))
    return Fernet(key)


def build_mfa_multifernet(
    session_secret: str,
    mfa_encryption_key: str | None = None,
    mfa_encryption_key_previous: str | None = None,
) -> MultiFernet:
    """Build a MultiFernet supporting dedicated MFA key + seamless previous/fallback rotation."""
    ordered_raw_keys: list[str] = []
    primary = (mfa_encryption_key or "").strip() or session_secret
    ordered_raw_keys.append(primary)

    prev = (mfa_encryption_key_previous or "").strip()
    if prev and prev not in ordered_raw_keys:
        ordered_raw_keys.append(prev)

    if session_secret and session_secret not in ordered_raw_keys:
        ordered_raw_keys.append(session_secret)

    return MultiFernet([_derive_fernet(k) for k in ordered_raw_keys])


def generate_totp_secret() -> str:
    return pyotp.random_base32(length=32)


def encrypt_totp_secret(
    secret: str,
    session_secret: str,
    *,
    mfa_encryption_key: str | None = None,
    mfa_encryption_key_previous: str | None = None,
) -> str:
    mf = build_mfa_multifernet(
        session_secret,
        mfa_encryption_key=mfa_encryption_key,
        mfa_encryption_key_previous=mfa_encryption_key_previous,
    )
    return mf.encrypt(secret.encode("utf-8")).decode("ascii")


def decrypt_totp_secret(
    encrypted_secret: str,
    session_secret: str,
    *,
    mfa_encryption_key: str | None = None,
    mfa_encryption_key_previous: str | None = None,
) -> str:
    mf = build_mfa_multifernet(
        session_secret,
        mfa_encryption_key=mfa_encryption_key,
        mfa_encryption_key_previous=mfa_encryption_key_previous,
    )
    try:
        return mf.decrypt(encrypted_secret.encode("ascii")).decode("utf-8")
    except InvalidToken as exc:
        raise ValueError("Failed to decrypt TOTP secret") from exc


def rotate_totp_ciphertext(
    encrypted_secret: str,
    session_secret: str,
    *,
    mfa_encryption_key: str | None = None,
    mfa_encryption_key_previous: str | None = None,
) -> str:
    """Re-encrypt an existing TOTP ciphertext under the current primary MFA key via MultiFernet.rotate()."""
    mf = build_mfa_multifernet(
        session_secret,
        mfa_encryption_key=mfa_encryption_key,
        mfa_encryption_key_previous=mfa_encryption_key_previous,
    )
    try:
        return mf.rotate(encrypted_secret.encode("ascii")).decode("ascii")
    except InvalidToken as exc:
        raise ValueError("Failed to rotate TOTP secret ciphertext") from exc


def build_totp_uri(secret: str, email: str, issuer: str) -> str:
    totp = pyotp.TOTP(secret)
    return totp.provisioning_uri(name=email, issuer_name=issuer)


def verify_totp_code(
    secret: str,
    code: str,
    last_used_step: int | None = None,
    valid_window: int = 1,
    now_ts: float | None = None,
) -> tuple[bool, int | None]:
    """Verify RFC 6238 TOTP with replay prevention via time-step tracking."""
    cleaned = re.sub(r"[\s-]+", "", code or "")
    if not cleaned.isdigit() or len(cleaned) != 6:
        return False, None

    totp = pyotp.TOTP(secret)
    ts = time.time() if now_ts is None else now_ts
    current_step = int(ts // totp.interval)

    for offset in range(-valid_window, valid_window + 1):
        step = current_step + offset
        if last_used_step is not None and step <= last_used_step:
            continue
        expected = totp.at(step * totp.interval)
        if hmac.compare_digest(expected, cleaned):
            return True, step
    return False, None


# ---------------------------------------------------------------------------
# Single-use CSPRNG Recovery Codes (`XXXX-XXXX-XXXX`)
# ---------------------------------------------------------------------------


def generate_recovery_codes(count: int = 10) -> list[str]:
    codes: list[str] = []
    for _ in range(count):
        groups = [
            "".join(secrets.choice(_RECOVERY_ALPHABET) for _ in range(4))
            for _ in range(3)
        ]
        codes.append("-".join(groups))
    return codes


def normalize_recovery_code(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9]", "", raw or "").upper()
    if len(cleaned) != 12:
        return cleaned
    return f"{cleaned[0:4]}-{cleaned[4:8]}-{cleaned[8:12]}"


def hash_recovery_code(code: str) -> str:
    normalized = normalize_recovery_code(code)
    return _RECOVERY_ARGON2.hash(normalized)


def verify_recovery_code(code: str, code_hash: str) -> bool:
    normalized = normalize_recovery_code(code)
    try:
        return _RECOVERY_ARGON2.verify(code_hash, normalized)
    except (VerifyMismatchError, InvalidHashError):
        return False


# ---------------------------------------------------------------------------
# Opaque Session & CSRF Tokens + Worker Bearer Verification
# ---------------------------------------------------------------------------


def generate_opaque_token(nbytes: int = 32) -> str:
    return secrets.token_urlsafe(nbytes)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def verify_hashed_token(token: str, expected_hash: str) -> bool:
    actual = hash_token(token)
    return hmac.compare_digest(actual, expected_hash)


def verify_worker_bearer(
    authorization_header: str | None,
    expected_token: str,
    *,
    next_token: str | None = None,
    worker_tokens: dict[str, str] | None = None,
    worker_id: str | None = None,
) -> bool:
    """Verify worker Bearer token via constant-time checks (primary, rotation-next, or worker-bound token)."""
    if not authorization_header:
        return False
    parts = authorization_header.split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return False
    presented = parts[1].strip()
    if not presented:
        return False

    presented_bytes = presented.encode("utf-8")
    matched = False

    if expected_token:
        if hmac.compare_digest(presented_bytes, expected_token.encode("utf-8")):
            matched = True

    if next_token and next_token.strip():
        if hmac.compare_digest(presented_bytes, next_token.strip().encode("utf-8")):
            matched = True

    if worker_tokens and worker_id:
        bound_token = worker_tokens.get(worker_id)
        if bound_token and hmac.compare_digest(presented_bytes, bound_token.encode("utf-8")):
            matched = True

    return matched


# ---------------------------------------------------------------------------
# Signed Short-Lived Dry-Run Tokens (Housekeeping)
# ---------------------------------------------------------------------------


def sign_dry_run_token(payload: dict[str, Any], session_secret: str) -> str:
    encoded = base64.urlsafe_b64encode(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).decode("ascii")
    sig = hmac.new(
        session_secret.encode("utf-8"),
        b"oms-housekeeping-dry-run:" + encoded.encode("ascii"),
        hashlib.sha256,
    ).hexdigest()
    return f"{encoded}.{sig}"


def verify_dry_run_token(token: str, session_secret: str) -> dict[str, Any]:
    if "." not in token:
        raise ValueError("Malformed dry_run_token")
    encoded, presented_sig = token.rsplit(".", 1)
    expected_sig = hmac.new(
        session_secret.encode("utf-8"),
        b"oms-housekeeping-dry-run:" + encoded.encode("ascii"),
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(presented_sig, expected_sig):
        raise ValueError("Invalid dry_run_token signature")
    try:
        raw = base64.urlsafe_b64decode(encoded.encode("ascii"))
        payload = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise ValueError("Corrupt dry_run_token payload") from exc
    exp = payload.get("exp")
    if not isinstance(exp, (int, float)) or time.time() > float(exp):
        raise ValueError("dry_run_token has expired")
    return payload


# ---------------------------------------------------------------------------
# Bounded In-Memory Sliding-Window Rate Limiter (Auth / MFA)
# ---------------------------------------------------------------------------


class SlidingWindowRateLimiter:
    """Memory-bounded sliding-window rate limiter with periodic expired-key eviction."""

    def __init__(
        self,
        max_attempts: int = 5,
        window_seconds: int = 900,
        max_keys: int = 10_000,
        evict_interval_seconds: float = 60.0,
    ) -> None:
        self.max_attempts = max_attempts
        self.window_seconds = window_seconds
        self.max_keys = max(16, max_keys)
        self._evict_interval = evict_interval_seconds
        self._last_evict = time.monotonic()
        self._events: dict[str, deque[float]] = {}

    def _evict_expired(self, now: float, force: bool = False) -> None:
        if not force and (now - self._last_evict) < self._evict_interval and len(self._events) < self.max_keys:
            return
        self._last_evict = now
        cutoff = now - self.window_seconds
        stale_keys: list[str] = []
        for k, bucket in self._events.items():
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if not bucket:
                stale_keys.append(k)
        for k in stale_keys:
            self._events.pop(k, None)

        # Hard cap protection against key-flooding memory exhaustion.
        if len(self._events) >= self.max_keys:
            overflow = len(self._events) - self.max_keys + 1
            oldest_keys = sorted(
                self._events.keys(),
                key=lambda key: self._events[key][-1] if self._events[key] else 0.0,
            )[:overflow]
            for k in oldest_keys:
                self._events.pop(k, None)

    def _prune(self, key: str, now: float) -> deque[float] | None:
        bucket = self._events.get(key)
        if bucket is None:
            return None
        cutoff = now - self.window_seconds
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if not bucket:
            self._events.pop(key, None)
            return None
        return bucket

    def is_limited(
        self,
        key: str,
        now: float | None = None,
        *,
        max_attempts: int | None = None,
    ) -> tuple[bool, int]:
        ts = time.monotonic() if now is None else now
        self._evict_expired(ts)
        bucket = self._prune(key, ts)
        limit = self.max_attempts if max_attempts is None else max_attempts
        if bucket is not None and len(bucket) >= limit:
            retry_after = max(1, int(self.window_seconds - (ts - bucket[0])))
            return True, retry_after
        return False, 0

    def record_failure(self, key: str, now: float | None = None) -> int:
        ts = time.monotonic() if now is None else now
        self._evict_expired(ts)
        bucket = self._prune(key, ts)
        if bucket is None:
            if len(self._events) >= self.max_keys:
                self._evict_expired(ts, force=True)
            bucket = deque()
            self._events[key] = bucket
        bucket.append(ts)
        return len(bucket)

    def reset(self, key: str) -> None:
        self._events.pop(key, None)

    def reset_matching_suffix(self, suffix: str, *, prefix: str = "") -> int:
        """Remove rate-limiter keys matching optional prefix and suffix; return count removed."""
        if not suffix:
            return 0
        matched = [k for k in self._events if k.startswith(prefix) and k.endswith(suffix)]
        for k in matched:
            self._events.pop(k, None)
        return len(matched)


# ---------------------------------------------------------------------------
# Prompt Injection / Untrusted Text Sanitizer & StruQ Delimiter Framing
# ---------------------------------------------------------------------------


def sanitize_untrusted_text(
    text: str,
    max_length: int,
    *,
    single_line: bool = False,
) -> str:
    """Normalize NFKC, strip unsafe Unicode Cc/Cf/bidi/tag chars, and neutralize XML/LLM control tokens."""
    if not text:
        return ""
    normalized = unicodedata.normalize("NFKC", text)
    cleaned = "".join(ch for ch in normalized if not _is_forbidden_unicode_char(ch))
    cleaned = _XML_DELIMITER_TAG_RE.sub(lambda m: f"[{m.group(1)}{m.group(2)}{m.group(3)}]", cleaned)
    cleaned = _INST_MARKER_RE.sub(lambda m: f"({m.group(1)}INST)", cleaned)
    cleaned = _SYS_MARKER_RE.sub(lambda m: f"(({m.group(1)}SYS))", cleaned)
    cleaned = _CHATML_TOKEN_RE.sub(lambda m: f"[|{m.group(1)}|]", cleaned)
    if single_line:
        cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned[:max_length].strip()


def build_struq_envelope(
    *,
    task: str,
    caption: str = "",
    lyrics: str = "",
    style_prompt: str = "",
    exclude_styles: str = "",
) -> dict[str, Any]:
    """Wrap user-authored music text in a StruQ structured envelope + ASCII/angle-escaped XML data block."""
    safe_caption = sanitize_untrusted_text(caption, 1000)
    safe_lyrics = sanitize_untrusted_text(lyrics, 8000)
    safe_style = sanitize_untrusted_text(style_prompt, 1000)
    safe_exclude = sanitize_untrusted_text(exclude_styles, 1000)

    structured_json = {
        "schema": "oms.struq.v1",
        "task": sanitize_untrusted_text(task, 64),
        "user_prompt": safe_caption,
        "lyrics": safe_lyrics,
        "style_tags": safe_style,
        "exclude_tags": safe_exclude,
    }
    json_str = json.dumps(structured_json, ensure_ascii=True, separators=(",", ":"))
    json_str = json_str.replace("<", "\\u003c").replace(">", "\\u003e")
    xml_delimited = f"<oms_user_data>\n{json_str}\n</oms_user_data>"
    return {
        "schema": "oms.struq.v1",
        "data": structured_json,
        "xml_envelope": xml_delimited,
    }
