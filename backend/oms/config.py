"""Application configuration with fail-closed production secret checks."""

from __future__ import annotations

import ipaddress
import json
import re
from pathlib import Path

from pydantic import AliasChoices, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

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
_NON_PROD_ENVS = frozenset({"development", "dev", "test", "testing", "local"})

_DEFAULT_REPO_ROOT = Path(__file__).resolve().parents[2]

IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network


class Settings(BaseSettings):
    """Typed control-plane configuration loaded from environment and `.env`."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # 1. Application & Database
    app_env: str = Field(default="development")
    app_host: str = Field(default="0.0.0.0")
    app_port: int = Field(default=8000, ge=1, le=65535)
    storage_root: Path = Field(default=Path("./storage"))
    oms_static_dir: str | None = Field(default=None)
    wiki_root: Path = Field(default=_DEFAULT_REPO_ROOT / "docs" / "wiki")
    tutorials_root: Path = Field(default=_DEFAULT_REPO_ROOT / "tutorials" / "rendered")
    database_url: str = Field(default="sqlite+aiosqlite:///./data/oms.db")

    # 2. Authentication, Sessions, MFA Encryption & Trusted Proxies
    session_secret: str = Field(default="")
    mfa_encryption_key: str | None = Field(default=None)
    mfa_encryption_key_previous: str | None = Field(default=None)
    mfa_issuer: str = Field(default="Open Music Studio")
    session_ttl_hours: int = Field(default=24, ge=1, le=720)
    bootstrap_admin_email: str = Field(default="admin@example.com")
    cookie_secure: bool = Field(default=True)
    cookie_samesite: str = Field(default="lax")
    rate_limit_max_attempts: int = Field(default=5, ge=1, le=100)
    account_lockout_max_attempts: int = Field(default=25, ge=1, le=500)
    rate_limit_window_seconds: int = Field(default=900, ge=10, le=86400)
    trusted_proxies: str = Field(default="127.0.0.1,::1,172.16.0.0/12")

    # 3. Worker HTTPS Protocol & CU Guard
    worker_bearer_token: str = Field(default="")
    worker_bearer_token_next: str | None = Field(default=None)
    worker_tokens_json: str | None = Field(default=None)
    worker_long_poll_seconds: int = Field(default=20, ge=0, le=60)
    worker_lease_seconds: int = Field(default=90, ge=5, le=3600)
    worker_offline_threshold_seconds: int = Field(default=45, ge=5, le=600)
    default_idle_shutdown_minutes: int = Field(default=15, ge=1, le=240)
    cu_rate_l4_per_hour: float = Field(default=3.0, gt=0.0, le=100.0)
    cu_rate_a100_per_hour: float = Field(default=11.0, gt=0.0, le=200.0)

    # 3b. Optional Serverless 0-Idle GPU Auto-Wake Adapter
    serverless_provider: str = Field(default="none")
    serverless_wake_url: str | None = Field(default=None)
    serverless_wake_token: str | None = Field(default=None)
    serverless_wake_cooldown_seconds: int = Field(default=30, ge=5, le=600)

    # 3c. Optional Headless Google Colab Auto-Wake (`SERVERLESS_PROVIDER=colab`)
    colab_oauth_client_id: str | None = Field(default=None)
    colab_oauth_client_secret: str | None = Field(default=None)
    colab_oauth_refresh_token: str | None = Field(default=None)
    colab_gpu_type: str = Field(default="L4")
    colab_runtime_shape: str = Field(default="SHAPE_STANDARD")
    colab_runtime_id: str = Field(default="oms-worker")
    colab_public_worker_url: str | None = Field(default=None)
    colab_worker_id: str = Field(default="colab-auto-1")
    colab_weights_drive_file_id: str | None = Field(default=None)
    colab_drive_oauth_refresh_token: str | None = Field(default=None)
    colab_expected_manifest_sha256: str | None = Field(default=None)
    colab_allow_unverified_weights: bool = Field(default=False)
    colab_acestep_commit_sha: str = Field(
        default="2e59c9d00d62c86ddb3d3b779203a20663f001f7",
        validation_alias=AliasChoices("COLAB_ACESTEP_COMMIT_SHA", "OMS_ACESTEP_COMMIT_SHA"),
    )
    colab_worker_files_dir: Path = Field(default=_DEFAULT_REPO_ROOT / "worker")

    # 4. Media & Upload Limits
    max_upload_bytes: int = Field(default=50 * 1024 * 1024, ge=1024)
    max_worker_artifact_bytes: int = Field(default=150 * 1024 * 1024, ge=1024)
    max_audio_duration_seconds: float = Field(default=480.0, gt=0.0, le=3600.0)

    # 5. Default Per-User Quotas & Automated Retention Policies
    default_daily_job_limit: int = Field(default=25, ge=1, le=10000)
    default_monthly_job_limit: int = Field(default=500, ge=1, le=100000)
    default_max_batch_size: int = Field(default=4, ge=1, le=100)
    default_monthly_cu_budget: float = Field(default=100.0, gt=0.0, le=100000.0)
    default_monthly_gpu_minutes_budget: int = Field(default=600, ge=1, le=100000)
    default_storage_quota_mb: int = Field(default=2048, ge=1, le=1048576)
    retention_failed_temp_hours: int = Field(default=24, ge=0, le=8760)
    retention_unstarred_days: int = Field(default=30, ge=0, le=3650)
    retention_unused_stems_days: int = Field(default=14, ge=0, le=3650)
    retention_expired_sessions_days: int = Field(default=7, ge=0, le=365)
    housekeeping_token_ttl_seconds: int = Field(default=600, ge=30, le=3600)

    # 6. Observability & Optional External Scheduler Telemetry
    log_level: str = Field(default="INFO")
    prometheus_metrics_enabled: bool = Field(default=True)
    metrics_bearer_token: str | None = Field(default=None)
    asof_spool_dir: str = Field(default="")
    min_free_disk_bytes: int = Field(default=100 * 1024 * 1024, ge=0)
    enable_background_tasks: bool = Field(default=True)

    @field_validator("cookie_samesite")
    @classmethod
    def _validate_samesite(cls, value: str) -> str:
        lowered = value.lower()
        if lowered not in {"lax", "strict", "none"}:
            raise ValueError("COOKIE_SAMESITE must be one of: lax, strict, none")
        return lowered

    @field_validator("worker_tokens_json")
    @classmethod
    def _validate_worker_tokens_json(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValueError("WORKER_TOKENS_JSON must be valid JSON") from exc
        if not isinstance(parsed, dict) or not all(
            isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip()
            for k, v in parsed.items()
        ):
            raise ValueError("WORKER_TOKENS_JSON must be a JSON object mapping non-empty worker_id to token")
        return value

    @field_validator("serverless_provider")
    @classmethod
    def _validate_serverless_provider(cls, value: str) -> str:
        lowered = (value or "none").strip().lower()
        if lowered not in {"none", "colab", "modal", "webhook"}:
            raise ValueError("SERVERLESS_PROVIDER must be one of: none, colab, modal, webhook")
        return lowered

    @field_validator("colab_gpu_type")
    @classmethod
    def _validate_colab_gpu_type(cls, value: str) -> str:
        upper = (value or "L4").strip().upper()
        if upper not in {"T4", "L4", "A100", "V100", "H100"}:
            raise ValueError("COLAB_GPU_TYPE must be one of: T4, L4, A100, V100, H100")
        return upper

    @field_validator("colab_runtime_shape")
    @classmethod
    def _validate_colab_runtime_shape(cls, value: str) -> str:
        upper = (value or "SHAPE_STANDARD").strip().upper()
        if upper not in {"SHAPE_STANDARD", "SHAPE_HIGHMEM"}:
            raise ValueError("COLAB_RUNTIME_SHAPE must be one of: SHAPE_STANDARD, SHAPE_HIGHMEM")
        return upper

    @field_validator("colab_runtime_id")
    @classmethod
    def _validate_colab_runtime_id(cls, value: str) -> str:
        cleaned = (value or "").strip()
        if not re.fullmatch(r"[a-z][a-z0-9-]{0,61}[a-z0-9]", cleaned):
            raise ValueError(
                "COLAB_RUNTIME_ID must conform to RFC-1034 (2-63 lowercase letters, digits, hyphens; start with letter, end with letter/digit)"
            )
        return cleaned

    @field_validator("colab_worker_id")
    @classmethod
    def _validate_colab_worker_id(cls, value: str) -> str:
        cleaned = (value or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", cleaned):
            raise ValueError("COLAB_WORKER_ID must match ^[A-Za-z0-9._-]{1,64}$")
        return cleaned

    @field_validator("colab_weights_drive_file_id")
    @classmethod
    def _validate_colab_weights_drive_file_id(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        cleaned = value.strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{10,128}", cleaned):
            raise ValueError("COLAB_WEIGHTS_DRIVE_FILE_ID must match ^[A-Za-z0-9_-]{10,128}$")
        return cleaned

    @field_validator("colab_expected_manifest_sha256")
    @classmethod
    def _validate_colab_expected_manifest_sha256(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        cleaned = value.strip().lower()
        if not re.fullmatch(r"[0-9a-f]{64}", cleaned):
            raise ValueError(
                "COLAB_EXPECTED_MANIFEST_SHA256 must be an exact 64-character lowercase hex SHA-256 digest"
            )
        return cleaned

    @field_validator("colab_acestep_commit_sha")
    @classmethod
    def _validate_colab_acestep_commit_sha(cls, value: str) -> str:
        cleaned = (value or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{40}", cleaned):
            raise ValueError("COLAB_ACESTEP_COMMIT_SHA must be an exact 40-character lowercase hex SHA")
        return cleaned

    def is_production(self) -> bool:
        """Fail closed: any APP_ENV outside the explicit non-production allowlist enforces production guards."""
        return (self.app_env or "").strip().lower() not in _NON_PROD_ENVS

    @model_validator(mode="after")
    def _validate_secrets(self) -> "Settings":
        is_prod = self.is_production()

        if is_prod:
            if not self._is_strong_secret(self.session_secret, min_len=32):
                raise ValueError(
                    "SESSION_SECRET must be set to a non-placeholder random string of at least 32 characters in production"
                )
            if not self._is_strong_secret(self.worker_bearer_token, min_len=32):
                raise ValueError(
                    "WORKER_BEARER_TOKEN must be set to a non-placeholder random string of at least 32 characters in production"
                )
            if self.mfa_encryption_key and not self._is_strong_secret(self.mfa_encryption_key, min_len=32):
                raise ValueError(
                    "MFA_ENCRYPTION_KEY must be a strong non-placeholder secret of at least 32 characters"
                )
        else:
            if not self.session_secret:
                raise ValueError(
                    "SESSION_SECRET must be provided explicitly (no hardcoded default secret)"
                )
            if not self.worker_bearer_token:
                raise ValueError(
                    "WORKER_BEARER_TOKEN must be provided explicitly (no hardcoded default token)"
                )

        if self.serverless_provider in {"modal", "webhook"}:
            from oms.serverless import validate_serverless_wake_url

            validate_serverless_wake_url(
                self.serverless_wake_url or "",
                allow_insecure_localhost=not is_prod,
            )
            if is_prod:
                if not self._is_strong_secret(self.serverless_wake_token or "", min_len=32):
                    raise ValueError(
                        "SERVERLESS_WAKE_TOKEN must be a non-placeholder random string of at least 32 characters in production"
                    )
            elif not (self.serverless_wake_token or "").strip():
                raise ValueError(
                    "SERVERLESS_WAKE_TOKEN must be provided when SERVERLESS_PROVIDER is enabled"
                )
        elif self.serverless_provider == "colab":
            from oms.serverless import validate_serverless_wake_url

            validate_serverless_wake_url(
                self.colab_public_worker_url or "",
                allow_insecure_localhost=not is_prod,
            )
            for field_name, val in (
                ("COLAB_OAUTH_CLIENT_ID", self.colab_oauth_client_id),
                ("COLAB_OAUTH_CLIENT_SECRET", self.colab_oauth_client_secret),
                ("COLAB_OAUTH_REFRESH_TOKEN", self.colab_oauth_refresh_token),
            ):
                if is_prod:
                    if not self._is_strong_secret(val or "", min_len=16):
                        raise ValueError(
                            f"{field_name} must be a non-placeholder credential of at least 16 characters in production"
                        )
                elif not (val or "").strip():
                    raise ValueError(
                        f"{field_name} must be provided when SERVERLESS_PROVIDER=colab"
                    )
            if self.colab_weights_drive_file_id:
                if is_prod:
                    if not self._is_strong_secret(self.colab_drive_oauth_refresh_token or "", min_len=16):
                        raise ValueError(
                            "COLAB_DRIVE_OAUTH_REFRESH_TOKEN must be a separate drive.readonly credential (>=16 chars) when COLAB_WEIGHTS_DRIVE_FILE_ID is set"
                        )
                elif not (self.colab_drive_oauth_refresh_token or "").strip():
                    raise ValueError(
                        "COLAB_DRIVE_OAUTH_REFRESH_TOKEN must be provided when COLAB_WEIGHTS_DRIVE_FILE_ID is set"
                    )
                if not self.colab_expected_manifest_sha256:
                    raise ValueError(
                        "COLAB_EXPECTED_MANIFEST_SHA256 is required (fail-closed) when COLAB_WEIGHTS_DRIVE_FILE_ID is set"
                    )
            elif not self.colab_allow_unverified_weights:
                raise ValueError(
                    "Set COLAB_WEIGHTS_DRIVE_FILE_ID (with COLAB_DRIVE_OAUTH_REFRESH_TOKEN and "
                    "COLAB_EXPECTED_MANIFEST_SHA256) for verified weights, or explicitly set "
                    "COLAB_ALLOW_UNVERIFIED_WEIGHTS=true for initial Hugging Face download."
                )
        return self

    def parsed_trusted_proxy_networks(self) -> tuple[IPNetwork, ...]:
        """Parse comma-separated CIDRs/IPs from `trusted_proxies` into ip_network objects."""
        nets: list[IPNetwork] = []
        for raw in (self.trusted_proxies or "").split(","):
            item = raw.strip()
            if not item:
                continue
            try:
                nets.append(ipaddress.ip_network(item, strict=False))
            except ValueError:
                continue
        return tuple(nets)

    def parsed_worker_tokens(self) -> dict[str, str]:
        """Return per-worker token mapping from `worker_tokens_json`."""
        if not self.worker_tokens_json or not self.worker_tokens_json.strip():
            return {}
        parsed = json.loads(self.worker_tokens_json)
        return {str(k).strip(): str(v).strip() for k, v in parsed.items()}

    @staticmethod
    def _is_strong_secret(value: str, min_len: int = 32) -> bool:
        stripped = (value or "").strip()
        if len(stripped) < min_len:
            return False
        lowered = stripped.lower()
        if any(lowered.startswith(prefix) for prefix in _WEAK_SECRET_PREFIXES):
            return False
        if len(set(stripped)) < 8:
            return False
        return True
