"""Provider-agnostic serverless GPU wake adapters with DNS-pinned SSRF protection, HMAC+nonce signing, and coalescing."""

from __future__ import annotations

import abc
import asyncio
import hashlib
import hmac
import ipaddress
import json
import logging
import re
import secrets
import socket
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Literal
from urllib.parse import quote, urlparse, urlunparse

import httpx
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from oms.config import Settings
from oms.models import WorkerHeartbeat, utcnow
from oms.sse import SSEBroker

logger = logging.getLogger("oms.serverless")

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_FORBIDDEN_HOST_SUFFIXES = (".localhost", ".local", ".internal", ".home.arpa")
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_NAT64_NET = ipaddress.ip_network("64:ff9b::/96")
_NONCANONICAL_NUMERIC_HOST_RE = re.compile(
    r"^(?:0x[0-9a-f]+|\d+|(?:\d+|0x[0-9a-f]+)(?:\.(?:\d+|0x[0-9a-f]+)){1,3})$",
    re.IGNORECASE,
)

WakeStatus = Literal["disabled", "already_online", "coalesced", "dispatched", "failed"]


@dataclass(frozen=True)
class WakeResult:
    triggered: bool
    status: WakeStatus
    provider: str
    detail: str = ""


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _is_public_global_ip(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        elif addr in _NAT64_NET:
            addr = ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF)
    if isinstance(addr, ipaddress.IPv4Address) and addr in _CGNAT_NET:
        return False
    return bool(
        addr.is_global
        and not addr.is_private
        and not addr.is_loopback
        and not addr.is_link_local
        and not addr.is_multicast
        and not addr.is_reserved
        and not addr.is_unspecified
    )


_SAFE_ERROR_CODE_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")


def _sanitize_error_code(value: object, default: str = "wake_failed") -> str:
    """Restrict log/telemetry error codes to a safe single-line identifier allowlist."""
    if not isinstance(value, str):
        return default
    cleaned = value.strip()
    if not cleaned or not _SAFE_ERROR_CODE_RE.fullmatch(cleaned):
        return default
    return cleaned


def _scrub_secret(value: str, secret: str) -> str:
    if not secret:
        return value
    scrubbed = value.replace(secret, "[REDACTED]")
    url_enc = quote(secret, safe="")
    if url_enc != secret:
        scrubbed = scrubbed.replace(url_enc, "[REDACTED]")
    return scrubbed


def validate_serverless_wake_url(url: str, *, allow_insecure_localhost: bool = False) -> str:
    """Validate a serverless wake webhook URL against HTTPS, parser-differential, and SSRF rules."""
    raw = url or ""
    if "\\" in raw or any(
        ch.isspace()
        or ord(ch) < 0x20
        or 0x7F <= ord(ch) <= 0x9F
        or unicodedata.category(ch) == "Cf"
        for ch in raw
    ):
        raise ValueError("SERVERLESS_WAKE_URL contains forbidden characters.")
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError("SERVERLESS_WAKE_URL must not be empty.")
    parsed = urlparse(cleaned)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise ValueError("SERVERLESS_WAKE_URL must include a hostname.")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("SERVERLESS_WAKE_URL must not embed credentials.")
    try:
        hx = httpx.URL(cleaned)
    except (httpx.InvalidURL, ValueError) as exc:
        raise ValueError("SERVERLESS_WAKE_URL is not a valid URL.") from exc
    if hx.username or hx.password:
        raise ValueError("SERVERLESS_WAKE_URL must not embed credentials.")
    if hx.scheme.lower() != scheme:
        raise ValueError("SERVERLESS_WAKE_URL failed scheme consistency check.")
    try:
        expected_hx_host = host if host.isascii() else host.encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise ValueError("SERVERLESS_WAKE_URL contains an invalid hostname.") from exc
    if (hx.host or "").strip().lower().rstrip(".") != expected_hx_host:
        raise ValueError("SERVERLESS_WAKE_URL failed host consistency check.")
    default_port = 443 if scheme == "https" else 80
    if (hx.port or default_port) != (parsed.port or default_port):
        raise ValueError("SERVERLESS_WAKE_URL failed port consistency check.")
    canonical_host = expected_hx_host
    if scheme == "http":
        if not (allow_insecure_localhost and canonical_host in _LOOPBACK_HOSTS):
            raise ValueError(
                "SERVERLESS_WAKE_URL must use https:// (http:// is allowed only for loopback in non-production)."
            )
        return cleaned
    if scheme != "https":
        raise ValueError("SERVERLESS_WAKE_URL must use https://.")
    if canonical_host in _LOOPBACK_HOSTS or canonical_host.endswith(_FORBIDDEN_HOST_SUFFIXES):
        raise ValueError(f"SERVERLESS_WAKE_URL host is not permitted: {canonical_host}")
    try:
        ip_obj = ipaddress.ip_address(canonical_host)
    except ValueError:
        if _NONCANONICAL_NUMERIC_HOST_RE.fullmatch(canonical_host):
            raise ValueError(f"Non-canonical numeric host literal is not permitted: {canonical_host}")
        return cleaned
    if not _is_public_global_ip(ip_obj):
        raise ValueError(f"SERVERLESS_WAKE_URL IP must be publicly routable: {canonical_host}")
    return cleaned


def _resolve_and_verify_public_host(
    hostname: str,
    port: int,
    *,
    allow_insecure_localhost: bool = False,
) -> str:
    """Resolve hostname once, verify every address is public, and return the pinned IP."""
    host = hostname.strip().lower().rstrip(".")
    if allow_insecure_localhost and host in _LOOPBACK_HOSTS:
        return "127.0.0.1" if host != "::1" else "::1"
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(f"Failed to resolve serverless wake host {host}: {exc}") from exc
    if not infos:
        raise ValueError(f"Serverless wake host {host} returned no DNS addresses.")
    pinned_ip: str | None = None
    for info in infos:
        ip_str = str(info[4][0])
        addr = ipaddress.ip_address(ip_str)
        if not _is_public_global_ip(addr):
            raise ValueError(f"Refusing non-public DNS target for serverless wake host {host}: {ip_str}")
        if pinned_ip is None:
            pinned_ip = ip_str
    assert pinned_ip is not None
    return pinned_ip


def _build_pinned_request_target(wake_url: str, pinned_ip: str) -> tuple[str, str, dict[str, Any]]:
    """Build DNS-pinned URL, RFC-compliant Host header, and non-IP IDNA-encoded TLS SNI extension."""
    parsed = urlparse(wake_url)
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    scheme = parsed.scheme.lower()
    port = parsed.port

    is_ip_literal = False
    try:
        ipaddress.ip_address(host)
        is_ip_literal = True
    except ValueError:
        is_ip_literal = False

    if ":" in host:
        host_header = f"[{host}]:{port}" if port else f"[{host}]"
        extensions: dict[str, Any] = {}
    elif is_ip_literal:
        host_header = f"{host}:{port}" if port else host
        extensions = {}
    else:
        ascii_host = host.encode("idna").decode("ascii")
        host_header = f"{ascii_host}:{port}" if port else ascii_host
        # anyio.streams.tls.TLSStream.wrap passes sni_hostname to idna2008_resolve(), which expects str.
        extensions = {"sni_hostname": ascii_host} if scheme == "https" else {}

    ip_netloc = f"[{pinned_ip}]" if ":" in pinned_ip else pinned_ip
    netloc = f"{ip_netloc}:{port}" if port else ip_netloc
    target_url = urlunparse(parsed._replace(netloc=netloc))
    return target_url, host_header, extensions


def sign_wake_payload(token: str, timestamp: str, nonce: str, body: bytes) -> str:
    """Compute HMAC-SHA256 signature over `<timestamp>.<nonce>.<body>` using the wake secret."""
    signed = f"{timestamp}.{nonce}.".encode("utf-8") + body
    digest = hmac.new(token.encode("utf-8"), signed, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


class ServerlessWakeAdapter(abc.ABC):
    """Provider-agnostic interface for waking a 0-idle serverless GPU worker."""

    provider_name: str = "none"

    @property
    def enabled(self) -> bool:
        return True

    @abc.abstractmethod
    async def wake(self, *, reason: str, job_count: int = 1) -> WakeResult:
        """Dispatch a wake request to the serverless GPU provider."""

    async def stop(self) -> WakeResult:
        """Optional hard-stop hook to terminate a running serverless GPU runtime."""
        return WakeResult(triggered=False, status="disabled", provider=self.provider_name)


class DisabledWakeAdapter(ServerlessWakeAdapter):
    """No-op wake adapter when serverless auto-wake is disabled."""

    provider_name = "none"

    @property
    def enabled(self) -> bool:
        return False

    async def wake(self, *, reason: str, job_count: int = 1) -> WakeResult:  # noqa: ARG002
        return WakeResult(triggered=False, status="disabled", provider=self.provider_name)


class WebhookWakeAdapter(ServerlessWakeAdapter):
    """HTTPS POST webhook adapter with HMAC-SHA256 + nonce signing and single-lookup DNS-pinned SSRF defense."""

    def __init__(
        self,
        *,
        provider_name: str,
        wake_url: str,
        wake_token: str,
        timeout_seconds: float = 10.0,
        allow_insecure_localhost: bool = False,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.provider_name = provider_name
        self.wake_url = validate_serverless_wake_url(
            wake_url, allow_insecure_localhost=allow_insecure_localhost
        )
        if not wake_token or not wake_token.strip():
            raise ValueError("SERVERLESS_WAKE_TOKEN must not be empty.")
        self._wake_token = wake_token.strip()
        self._timeout_seconds = timeout_seconds
        self._allow_insecure_localhost = allow_insecure_localhost
        self._transport = transport

    async def wake(self, *, reason: str, job_count: int = 1) -> WakeResult:
        parsed = urlparse(self.wake_url)
        host = (parsed.hostname or "").strip().lower().rstrip(".")
        default_port = 443 if parsed.scheme.lower() == "https" else 80
        port = parsed.port or default_port

        target_url = self.wake_url
        extensions: dict[str, Any] = {}
        headers: dict[str, str] = {"Content-Type": "application/json"}

        if self._transport is None:
            try:
                pinned_ip = await asyncio.to_thread(
                    _resolve_and_verify_public_host,
                    host,
                    port,
                    allow_insecure_localhost=self._allow_insecure_localhost,
                )
            except ValueError as exc:
                safe_detail = _scrub_secret(str(exc), self._wake_token)
                logger.warning("serverless_wake_blocked", extra={"reason": safe_detail})
                return WakeResult(
                    triggered=False,
                    status="failed",
                    provider=self.provider_name,
                    detail="dns_blocked",
                )
            try:
                target_url, host_header, extensions = _build_pinned_request_target(
                    self.wake_url, pinned_ip
                )
            except (ValueError, UnicodeError) as exc:
                safe_detail = _scrub_secret(f"{type(exc).__name__}: {exc}", self._wake_token)
                logger.warning("serverless_wake_invalid_host", extra={"reason": safe_detail})
                return WakeResult(
                    triggered=False,
                    status="failed",
                    provider=self.provider_name,
                    detail="invalid_host",
                )
            headers["Host"] = host_header

        ts = str(int(time.time()))
        nonce = secrets.token_urlsafe(16)
        body_dict = {
            "event": "oms.worker.wake",
            "reason": reason,
            "queued_jobs": max(0, int(job_count)),
            "timestamp": int(ts),
            "nonce": nonce,
        }
        body_bytes = json.dumps(body_dict, separators=(",", ":")).encode("utf-8")
        signature = sign_wake_payload(self._wake_token, ts, nonce, body_bytes)
        headers["X-OMS-Timestamp"] = ts
        headers["X-OMS-Nonce"] = nonce
        headers["X-OMS-Signature"] = signature

        try:
            async with httpx.AsyncClient(
                timeout=self._timeout_seconds,
                follow_redirects=False,
                trust_env=False,
                transport=self._transport,
            ) as client:
                async with client.stream(
                    "POST",
                    target_url,
                    content=body_bytes,
                    headers=headers,
                    extensions=extensions or None,
                ) as resp:
                    status_code = resp.status_code
        except httpx.TimeoutException as exc:
            logger.warning(
                "serverless_wake_timeout",
                extra={"detail": _scrub_secret(type(exc).__name__, self._wake_token)},
            )
            return WakeResult(
                triggered=False,
                status="failed",
                provider=self.provider_name,
                detail="timeout",
            )
        except Exception as exc:
            logger.warning(
                "serverless_wake_failed",
                extra={"detail": _scrub_secret(f"{type(exc).__name__}: {exc}", self._wake_token)},
            )
            return WakeResult(
                triggered=False,
                status="failed",
                provider=self.provider_name,
                detail="connection_error",
            )

        if 200 <= status_code < 300:
            return WakeResult(
                triggered=True,
                status="dispatched",
                provider=self.provider_name,
                detail=f"HTTP {status_code}",
            )
        logger.warning(
            "serverless_wake_http_error",
            extra={"status_code": status_code},
        )
        return WakeResult(
            triggered=False,
            status="failed",
            provider=self.provider_name,
            detail=f"http_status_{status_code}",
        )


class ServerlessWakeCoordinator:
    """Coalesces serverless GPU wake calls, skips when workers are online, and publishes SSE status."""

    def __init__(
        self,
        *,
        adapter: ServerlessWakeAdapter,
        sse_broker: SSEBroker,
        cooldown_seconds: int = 30,
        offline_threshold_seconds: int = 45,
        failure_backoff_seconds: float = 5.0,
        resume_cooldown_seconds: int = 120,
        reaper_max_consecutive_wakes: int = 3,
    ) -> None:
        self.adapter = adapter
        self.sse_broker = sse_broker
        self.cooldown_seconds = max(5, int(cooldown_seconds))
        self.offline_threshold_seconds = max(5, int(offline_threshold_seconds))
        self.failure_backoff_seconds = max(0.0, float(failure_backoff_seconds))
        self.resume_cooldown_seconds = max(0, int(resume_cooldown_seconds))
        self.reaper_max_consecutive_wakes = max(1, int(reaper_max_consecutive_wakes))
        self._lock = asyncio.Lock()
        self._reservation_seq: int = 0
        self._active_reservation_id: int | None = None
        self._stop_epoch: int = 0
        self._stop_hold_until_monotonic: float | None = None
        self._in_flight_wake: bool = False
        self._last_wake_monotonic: float | None = None
        self._retry_after_monotonic: float | None = None
        self._consecutive_failures: int = 0
        self._reaper_paused_by_admin: bool = False
        self._reaper_consecutive_wakes: int = 0
        self._reaper_next_allowed_monotonic: float | None = None
        self._user_wake_monotonic: dict[str, float] = {}
        self._pending_tasks: set[asyncio.Task[Any]] = set()

    @property
    def enabled(self) -> bool:
        return self.adapter.enabled

    async def has_active_worker(self, db: AsyncSession) -> bool:
        cutoff = utcnow() - timedelta(seconds=self.offline_threshold_seconds)
        rows = (
            await db.execute(
                select(WorkerHeartbeat).where(WorkerHeartbeat.status.in_(("online", "busy")))
            )
        ).scalars().all()
        return any(_as_utc(row.last_seen_at) >= cutoff for row in rows)

    async def has_draining_worker(self, db: AsyncSession) -> bool:
        cutoff = utcnow() - timedelta(seconds=self.offline_threshold_seconds)
        rows = (
            await db.execute(
                select(WorkerHeartbeat).where(
                    or_(
                        WorkerHeartbeat.status == "draining",
                        WorkerHeartbeat.shutdown_requested_at.is_not(None),
                    )
                )
            )
        ).scalars().all()
        return any(_as_utc(row.last_seen_at) >= cutoff for row in rows)

    def _emit_status(self, status: str, reason: str, job_count: int = 0) -> None:
        self.sse_broker.publish_global(
            "worker_status",
            {
                "status": status,
                "provider": self.adapter.provider_name,
                "reason": _sanitize_error_code(reason, "unknown"),
                "queued_jobs": max(0, int(job_count)),
            },
        )

    async def _reserve_wake(
        self,
        db: AsyncSession,
        *,
        force: bool,
        user_id: str | None = None,
        min_user_cooldown_seconds: float | None = None,
    ) -> tuple[WakeStatus | None, int | None, int]:
        if not self.adapter.enabled:
            return "disabled", None, self._stop_epoch
        if not force and await self.has_active_worker(db):
            return "already_online", None, self._stop_epoch
        async with self._lock:
            now_mono = time.monotonic()
            if not force:
                if self._in_flight_wake:
                    return "coalesced", None, self._stop_epoch
                if (
                    self._stop_hold_until_monotonic is not None
                    and now_mono < self._stop_hold_until_monotonic
                ):
                    return "coalesced", None, self._stop_epoch
                if self._retry_after_monotonic is not None and now_mono < self._retry_after_monotonic:
                    return "coalesced", None, self._stop_epoch
                if (
                    self._last_wake_monotonic is not None
                    and (now_mono - self._last_wake_monotonic) < self.cooldown_seconds
                ):
                    return "coalesced", None, self._stop_epoch
                if user_id and min_user_cooldown_seconds and min_user_cooldown_seconds > 0:
                    if len(self._user_wake_monotonic) > 1024:
                        cutoff = now_mono - min_user_cooldown_seconds
                        stale = [k for k, v in self._user_wake_monotonic.items() if v <= cutoff]
                        for k in stale:
                            self._user_wake_monotonic.pop(k, None)
                    last_u = self._user_wake_monotonic.get(user_id)
                    if last_u is not None and (now_mono - last_u) < min_user_cooldown_seconds:
                        return "coalesced", None, self._stop_epoch
            self._reservation_seq += 1
            res_id = self._reservation_seq
            epoch = self._stop_epoch
            self._active_reservation_id = res_id
            self._last_wake_monotonic = now_mono
            self._in_flight_wake = True
            self._stop_hold_until_monotonic = None
            if user_id and min_user_cooldown_seconds and min_user_cooldown_seconds > 0:
                self._user_wake_monotonic[user_id] = now_mono
            return None, res_id, epoch

    async def _record_wake_success(self, res_id: int | None, epoch: int | None = None) -> None:
        async with self._lock:
            eff_epoch = self._stop_epoch if epoch is None else epoch
            if (
                eff_epoch == self._stop_epoch
                and res_id is not None
                and self._active_reservation_id == res_id
            ):
                self._in_flight_wake = False
                self._consecutive_failures = 0
                self._retry_after_monotonic = None

    async def _release_cooldown_on_failure(self, res_id: int | None, epoch: int | None = None) -> bool:
        async with self._lock:
            eff_epoch = self._stop_epoch if epoch is None else epoch
            if eff_epoch != self._stop_epoch or res_id is None or self._active_reservation_id != res_id:
                return False
            self._in_flight_wake = False
            self._last_wake_monotonic = None
            self._consecutive_failures += 1
            if self.failure_backoff_seconds > 0:
                backoff = min(
                    float(self.cooldown_seconds),
                    self.failure_backoff_seconds * (2 ** min(self._consecutive_failures - 1, 6)),
                )
                self._retry_after_monotonic = time.monotonic() + backoff
            else:
                self._retry_after_monotonic = None
            return True

    async def maybe_wake(
        self,
        db: AsyncSession,
        *,
        reason: str,
        job_count: int = 1,
        force: bool = False,
    ) -> WakeResult:
        if force:
            async with self._lock:
                self._reaper_paused_by_admin = False
                self._reaper_consecutive_wakes = 0
                self._reaper_next_allowed_monotonic = None
        skip_status, res_id, epoch = await self._reserve_wake(db, force=force)
        if skip_status is not None:
            return WakeResult(
                triggered=False,
                status=skip_status,
                provider=self.adapter.provider_name,
            )
        self._emit_status("waking", reason, job_count)
        try:
            result = await self.adapter.wake(reason=reason, job_count=job_count)
        except asyncio.CancelledError:
            await self._release_cooldown_on_failure(res_id, epoch)
            raise
        except Exception:
            if await self._release_cooldown_on_failure(res_id, epoch):
                self._emit_status("wake_failed", "wake_failed", 0)
            logger.exception("serverless_wake_foreground_failed")
            return WakeResult(
                triggered=False,
                status="failed",
                provider=self.adapter.provider_name,
                detail="unexpected_error",
            )
        if result.status == "failed":
            if await self._release_cooldown_on_failure(res_id, epoch):
                self._emit_status("wake_failed", "wake_failed", 0)
        else:
            await self._record_wake_success(res_id, epoch)
        return result

    async def maybe_wake_background(
        self,
        db: AsyncSession,
        *,
        reason: str,
        job_count: int = 1,
        user_id: str | None = None,
        min_user_cooldown_seconds: float | None = None,
    ) -> WakeResult:
        skip_status, res_id, epoch = await self._reserve_wake(
            db,
            force=False,
            user_id=user_id,
            min_user_cooldown_seconds=min_user_cooldown_seconds,
        )
        if skip_status is not None:
            return WakeResult(
                triggered=False,
                status=skip_status,
                provider=self.adapter.provider_name,
            )
        self._emit_status("waking", reason, job_count)

        async def _dispatch() -> None:
            try:
                result = await self.adapter.wake(reason=reason, job_count=job_count)
                if result.status == "failed":
                    released = await self._release_cooldown_on_failure(res_id, epoch)
                    safe_detail = _sanitize_error_code(result.detail, "wake_failed")
                    safe_provider = _sanitize_error_code(result.provider, "unknown")
                    logger.warning(
                        "serverless_wake_background_failed_status: %s (provider=%s)",
                        safe_detail,
                        safe_provider,
                        extra={"detail": safe_detail, "provider": safe_provider},
                    )
                    if released:
                        self._emit_status("wake_failed", "wake_failed", 0)
                else:
                    await self._record_wake_success(res_id, epoch)
            except asyncio.CancelledError:
                await self._release_cooldown_on_failure(res_id, epoch)
                raise
            except Exception:
                if await self._release_cooldown_on_failure(res_id, epoch):
                    self._emit_status("wake_failed", "wake_failed", 0)
                logger.exception("serverless_wake_background_failed")

        task = asyncio.create_task(_dispatch())
        self._pending_tasks.add(task)
        task.add_done_callback(self._pending_tasks.discard)
        return WakeResult(
            triggered=True,
            status="dispatched",
            provider=self.adapter.provider_name,
        )

    async def maybe_wake_from_reaper(
        self,
        db: AsyncSession,
        *,
        job_count: int,
    ) -> WakeResult:
        """Self-healing reaper wake with admin drain suppression, sticky pause, and circuit breaker."""
        if not self.adapter.enabled:
            return WakeResult(False, "disabled", self.adapter.provider_name)
        if await self.has_draining_worker(db):
            return WakeResult(
                False,
                "coalesced",
                self.adapter.provider_name,
                detail="worker_draining",
            )
        if await self.has_active_worker(db):
            async with self._lock:
                self._reaper_paused_by_admin = False
                self._reaper_consecutive_wakes = 0
                self._reaper_next_allowed_monotonic = None
            return WakeResult(False, "already_online", self.adapter.provider_name)
        async with self._lock:
            if self._reaper_paused_by_admin:
                return WakeResult(
                    False,
                    "coalesced",
                    self.adapter.provider_name,
                    detail="admin_paused",
                )
            if self._reaper_consecutive_wakes >= self.reaper_max_consecutive_wakes:
                return WakeResult(
                    False,
                    "coalesced",
                    self.adapter.provider_name,
                    detail="reaper_circuit_open",
                )
            now_mono = time.monotonic()
            if (
                self._reaper_next_allowed_monotonic is not None
                and now_mono < self._reaper_next_allowed_monotonic
            ):
                return WakeResult(
                    False,
                    "coalesced",
                    self.adapter.provider_name,
                    detail="reaper_backoff",
                )
        result = await self.maybe_wake_background(
            db,
            reason="queued_jobs_reaper",
            job_count=job_count,
        )
        if result.triggered:
            async with self._lock:
                self._reaper_consecutive_wakes += 1
                backoff = float(self.cooldown_seconds) * (2 ** min(self._reaper_consecutive_wakes, 4))
                self._reaper_next_allowed_monotonic = time.monotonic() + backoff
        return result

    async def force_stop(self, *, hold_seconds: float = 15.0, emit_sse: bool = True) -> WakeResult:
        """Cancel pending wake tasks, advance stop epoch, invoke adapter.stop(), and hold non-admin re-wakes."""
        async with self._lock:
            self._stop_epoch += 1
            self._reaper_paused_by_admin = True
            tasks = list(self._pending_tasks)
            self._pending_tasks.clear()
            self._active_reservation_id = None
            if hold_seconds > 0:
                self._stop_hold_until_monotonic = time.monotonic() + float(hold_seconds)
            stop_epoch = self._stop_epoch
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

        result = await self.adapter.stop()
        async with self._lock:
            if stop_epoch == self._stop_epoch:
                if result.triggered and result.status != "failed":
                    self._in_flight_wake = False
                    self._last_wake_monotonic = None
                    self._retry_after_monotonic = None
                    self._consecutive_failures = 0
                else:
                    self._in_flight_wake = False
                    if self.failure_backoff_seconds > 0:
                        self._consecutive_failures += 1
                        backoff = min(
                            float(self.cooldown_seconds),
                            self.failure_backoff_seconds * (2 ** min(self._consecutive_failures - 1, 6)),
                        )
                        self._retry_after_monotonic = time.monotonic() + backoff
        if emit_sse and result.triggered and result.status != "failed":
            self._emit_status("offline", "force_stopped", 0)
        return result

    async def aclose(self) -> None:
        if not self._pending_tasks:
            return
        tasks = list(self._pending_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._pending_tasks.clear()


def build_wake_coordinator(settings: Settings, sse_broker: SSEBroker) -> ServerlessWakeCoordinator:
    """Build the configured ServerlessWakeCoordinator from Settings."""
    provider = (settings.serverless_provider or "none").strip().lower()
    if provider == "none":
        adapter: ServerlessWakeAdapter = DisabledWakeAdapter()
    elif provider == "colab":
        from oms.colab_adapter import ColabWakeAdapter

        adapter = ColabWakeAdapter(
            client_id=settings.colab_oauth_client_id or "",
            client_secret=settings.colab_oauth_client_secret or "",
            refresh_token=settings.colab_oauth_refresh_token or "",
            public_worker_url=settings.colab_public_worker_url or "",
            worker_token=settings.worker_bearer_token,
            worker_id=settings.colab_worker_id,
            gpu_type=settings.colab_gpu_type,
            runtime_shape=settings.colab_runtime_shape,
            runtime_id=settings.colab_runtime_id,
            idle_shutdown_minutes=settings.default_idle_shutdown_minutes,
            acestep_commit_sha=settings.colab_acestep_commit_sha,
            weights_drive_file_id=settings.colab_weights_drive_file_id,
            drive_refresh_token=settings.colab_drive_oauth_refresh_token,
            expected_manifest_sha256=settings.colab_expected_manifest_sha256,
            allow_unverified_weights=settings.colab_allow_unverified_weights,
            worker_files_dir=settings.colab_worker_files_dir,
            allow_insecure_localhost=not settings.is_production(),
        )
    else:
        adapter = WebhookWakeAdapter(
            provider_name=provider,
            wake_url=settings.serverless_wake_url or "",
            wake_token=settings.serverless_wake_token or "",
            allow_insecure_localhost=not settings.is_production(),
        )
    return ServerlessWakeCoordinator(
        adapter=adapter,
        sse_broker=sse_broker,
        cooldown_seconds=settings.serverless_wake_cooldown_seconds,
        offline_threshold_seconds=settings.worker_offline_threshold_seconds,
    )
