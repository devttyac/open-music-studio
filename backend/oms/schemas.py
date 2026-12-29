"""Strict Pydantic v2 request and response schemas with explicit validation bounds."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_EMAIL_LOCAL_DOMAIN_RE = re.compile(
    r"^[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9-]+(?:\.[a-z0-9-]+)+$"
)
_EMAIL_FORBIDDEN_LEADING = ("=", "+", "-", "@")


def _normalize_and_validate_email(value: str) -> str:
    cleaned = value.strip().lower()
    if not cleaned or len(cleaned) > 255:
        raise ValueError("Invalid email address")
    if cleaned.startswith(_EMAIL_FORBIDDEN_LEADING):
        raise ValueError("Invalid email address")
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned):
        raise ValueError("Invalid email address")
    if ".." in cleaned or "<" in cleaned or ">" in cleaned:
        raise ValueError("Invalid email address")
    if not _EMAIL_LOCAL_DOMAIN_RE.fullmatch(cleaned):
        raise ValueError("Invalid email address")
    local, domain = cleaned.split("@", 1)
    if not local or len(local) > 64 or local.startswith(".") or local.endswith("."):
        raise ValueError("Invalid email address")
    if any(not label or label.startswith("-") or label.endswith("-") for label in domain.split(".")):
        raise ValueError("Invalid email address")
    return cleaned

# ---------------------------------------------------------------------------
# Auth & MFA
# ---------------------------------------------------------------------------


class LoginRequest(BaseModel):
    email: str = Field(min_length=3, max_length=255)
    password: str = Field(min_length=1, max_length=256)

    @field_validator("email")
    @classmethod
    def _normalize_email(cls, value: str) -> str:
        return _normalize_and_validate_email(value)


class LoginResponse(BaseModel):
    user_id: str
    email: str
    display_name: str
    role: str
    mfa_enrolled: bool
    mfa_verified: bool
    must_change_password: bool = False
    csrf_token: str


class PasswordChangeRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=12, max_length=256)
    totp_code: str | None = Field(default=None, min_length=6, max_length=10)


class PasswordChangeResponse(BaseModel):
    password_changed: bool
    csrf_token: str


class MFARotateStartRequest(BaseModel):
    password: str = Field(min_length=1, max_length=256)
    totp_code: str = Field(min_length=6, max_length=10)


class MFARotateConfirmRequest(BaseModel):
    new_totp_code: str = Field(min_length=6, max_length=10)


class MFASetupResponse(BaseModel):
    otpauth_uri: str
    secret_manual: str
    issuer: str
    account_name: str


class MFAVerifyRequest(BaseModel):
    code: str | None = Field(default=None, min_length=6, max_length=16)
    recovery_code: str | None = Field(default=None, min_length=8, max_length=32)

    @model_validator(mode="after")
    def _check_one_code(self) -> "MFAVerifyRequest":
        if not self.code and not self.recovery_code:
            raise ValueError("Either 'code' (6-digit TOTP) or 'recovery_code' must be provided")
        return self


class MFARecoveryRequest(BaseModel):
    recovery_code: str = Field(min_length=8, max_length=32)


class MFAVerifyResponse(BaseModel):
    mfa_verified: bool
    mfa_enrolled: bool
    csrf_token: str | None = None
    recovery_codes: list[str] | None = None
    remaining_recovery_codes: int | None = None
    warning: str | None = None


class RegenerateRecoveryCodesRequest(BaseModel):
    password: str = Field(min_length=1, max_length=256)
    totp_code: str = Field(min_length=6, max_length=10)


class RegenerateRecoveryCodesResponse(BaseModel):
    recovery_codes: list[str]


class QuotaOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    daily_job_limit: int
    monthly_job_limit: int
    max_batch_size: int
    monthly_cu_budget: float
    monthly_gpu_minutes_budget: int
    storage_quota_mb: int
    can_use_covers: bool
    can_use_stems: bool
    can_use_batch: bool


class UserProfileOut(BaseModel):
    id: str
    email: str
    display_name: str
    role: str
    is_active: bool
    mfa_enabled: bool
    mfa_verified: bool
    must_change_password: bool = False
    csrf_token: str | None = None
    quota: QuotaOut


# ---------------------------------------------------------------------------
# Workspaces & Composer Drafts
# ---------------------------------------------------------------------------


class WorkspaceCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=1000)


class WorkspaceUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=1000)


class WorkspaceOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    owner_user_id: str
    name: str
    description: str | None
    is_default: bool
    created_at: datetime
    updated_at: datetime


class ComposerDraftPayload(BaseModel):
    caption: str = Field(default="", max_length=1000)
    lyrics: str = Field(default="", max_length=8000)
    style_prompt: str = Field(default="", max_length=1000)
    exclude_styles: str = Field(default="", max_length=1000)
    instrumental: bool = Field(default=False)
    bpm: int | None = Field(default=None, ge=40, le=240)
    duration_sec: int = Field(default=60, ge=10, le=300)
    seed: int | None = Field(default=None, ge=0, le=2_147_483_647)
    batch_size: int = Field(default=1, ge=1, le=4)
    parent_seed_id: str | None = Field(default=None, max_length=36)
    cover_strength: float | None = Field(default=None, ge=0.0, le=1.0)


class ComposerDraftPut(BaseModel):
    mode: Literal["simple", "custom"] = "simple"
    payload: ComposerDraftPayload


class ComposerDraftOut(BaseModel):
    workspace_id: str
    mode: str
    payload: dict[str, Any]
    updated_at: datetime | None


# ---------------------------------------------------------------------------
# Audio Seeds
# ---------------------------------------------------------------------------


class AudioSeedUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=160)
    workspace_id: str | None = Field(default=None, max_length=36)


class AudioSeedOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    owner_user_id: str
    workspace_id: str | None
    title: str
    source_type: str
    original_mime: str
    duration_sec: float
    size_bytes: int
    sha256: str
    created_at: datetime


class VocalTuneSeedOut(AudioSeedOut):
    parent_seed_id: str
    detected_key: str
    applied_key: str
    scale: str
    processing_ms: int


# ---------------------------------------------------------------------------
# Jobs, Tracks, Stems & Batches
# ---------------------------------------------------------------------------


class JobSubmitRequest(BaseModel):
    workspace_id: str = Field(min_length=1, max_length=36)
    job_type: Literal["text2music", "cover", "repaint", "extend", "stem_split", "stems"] = "text2music"
    mode: Literal["simple", "custom"] = "simple"
    engine_id: Literal["ace-step-1.5", "demucs-htdemucs"] | None = Field(default=None)
    title: str | None = Field(default=None, max_length=160)
    caption: str = Field(default="", max_length=1000)
    lyrics: str = Field(default="", max_length=8000)
    style_prompt: str = Field(default="", max_length=1000)
    exclude_styles: str = Field(default="", max_length=1000)
    instrumental: bool = Field(default=False)
    bpm: int | None = Field(default=None, ge=40, le=240)
    duration: int = Field(default=60, ge=10, le=300)
    seed: int | None = Field(default=None, ge=0, le=2_147_483_647)
    batch_size: int = Field(default=1, ge=1, le=4)
    parent_track_id: str | None = Field(default=None, max_length=36)
    parent_seed_id: str | None = Field(default=None, max_length=36)
    cover_strength: float = Field(default=0.6, ge=0.0, le=1.0)
    repainting_start: float | None = Field(default=None, ge=0.0, le=480.0)
    repainting_end: float | None = Field(default=None, ge=0.0, le=480.0)
    extend_from_sec: float | None = Field(default=None, ge=0.0, le=480.0)
    force: bool = Field(default=False)

    @model_validator(mode="after")
    def _validate_job_bounds(self) -> "JobSubmitRequest":
        normalized_type = "stem_split" if self.job_type == "stems" else self.job_type
        self.job_type = normalized_type

        if self.engine_id is None:
            self.engine_id = "demucs-htdemucs" if normalized_type == "stem_split" else "ace-step-1.5"
        elif normalized_type == "stem_split" and self.engine_id != "demucs-htdemucs":
            raise ValueError("stem_split jobs require engine_id='demucs-htdemucs'")
        elif normalized_type != "stem_split" and self.engine_id != "ace-step-1.5":
            raise ValueError(f"{normalized_type} jobs require engine_id='ace-step-1.5'")

        if normalized_type == "text2music":
            if self.mode == "simple" and not self.caption.strip() and not self.style_prompt.strip():
                raise ValueError("Simple mode requires a non-empty 'caption' (song description)")
            if self.mode == "custom" and not (
                self.lyrics.strip() or self.style_prompt.strip() or self.caption.strip()
            ):
                raise ValueError("Custom mode requires lyrics or style_prompt")
        elif normalized_type == "cover":
            if not self.parent_seed_id:
                raise ValueError("Cover jobs require 'parent_seed_id'")
        elif normalized_type == "repaint":
            if not self.parent_track_id:
                raise ValueError("Repaint jobs require 'parent_track_id'")
            if self.repainting_start is None or self.repainting_end is None:
                raise ValueError("Repaint jobs require both 'repainting_start' and 'repainting_end'")
            if self.repainting_start >= self.repainting_end:
                raise ValueError("'repainting_start' must be strictly less than 'repainting_end'")
            if (self.repainting_end - self.repainting_start) < 2.0:
                raise ValueError("Repaint region must be at least 2.0 seconds long")
        elif normalized_type == "extend":
            if not self.parent_track_id:
                raise ValueError("Extend jobs require 'parent_track_id'")
        elif normalized_type == "stem_split":
            if not self.parent_track_id:
                raise ValueError("Stem split jobs require 'parent_track_id'")
        return self


class RepaintRequest(BaseModel):
    start_sec: float = Field(ge=0.0, le=480.0)
    end_sec: float = Field(ge=0.0, le=480.0)
    lyrics: str = Field(default="", max_length=8000)
    style_prompt: str = Field(default="", max_length=1000)
    exclude_styles: str = Field(default="", max_length=1000)
    seed: int | None = Field(default=None, ge=0, le=2_147_483_647)

    @model_validator(mode="after")
    def _validate_range(self) -> "RepaintRequest":
        if self.start_sec >= self.end_sec:
            raise ValueError("'start_sec' must be strictly less than 'end_sec'")
        if (self.end_sec - self.start_sec) < 2.0:
            raise ValueError("Repaint section must be at least 2.0 seconds")
        return self


class ExtendRequest(BaseModel):
    extend_from_sec: float | None = Field(default=None, ge=0.0, le=480.0)
    duration: int = Field(default=30, ge=10, le=300)
    lyrics: str = Field(default="", max_length=8000)
    style_prompt: str = Field(default="", max_length=1000)
    exclude_styles: str = Field(default="", max_length=1000)
    seed: int | None = Field(default=None, ge=0, le=2_147_483_647)


class StemSplitRequest(BaseModel):
    force: bool = False


VocalTuneKey = Literal[
    "Auto", "C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"
]
VocalTuneScale = Literal[
    "Major",
    "Minor",
    "Chromatic",
    "Pentatonic Major",
    "Pentatonic Minor",
    "Dorian",
    "Mixolydian",
]


class VocalTuneRequest(BaseModel):
    key: VocalTuneKey = "Auto"
    scale: VocalTuneScale = "Major"
    retune_speed: float = Field(default=0.25, ge=0.0, le=1.0)
    correction_strength: float = Field(default=0.85, ge=0.0, le=1.0)
    transpose_semitones: int = Field(default=0, ge=-12, le=12)
    preserve_formants: bool = True
    allow_full_track: bool = False
    create_candidate: bool = True


class VocalTuneSeedRequest(BaseModel):
    key: VocalTuneKey = "Auto"
    scale: VocalTuneScale = "Major"
    retune_speed: float = Field(default=0.25, ge=0.0, le=1.0)
    correction_strength: float = Field(default=0.85, ge=0.0, le=1.0)
    transpose_semitones: int = Field(default=0, ge=-12, le=12)
    preserve_formants: bool = True
    title: str | None = Field(default=None, min_length=1, max_length=160)


class JobOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    owner_user_id: str
    workspace_id: str
    batch_job_id: str | None
    job_type: str
    engine_id: str
    status: str
    priority: int
    payload_json: dict[str, Any]
    attempt_count: int
    max_attempts: int
    worker_id: str | None
    lease_expires_at: datetime | None
    error_code: str | None
    error_message: str | None
    queue_wait_ms: int | None
    gpu_infer_ms: int | None
    upload_ms: int | None
    total_ms: int | None
    estimated_cu: float | None
    created_at: datetime
    claimed_at: datetime | None
    completed_at: datetime | None


class JobEnqueueResponse(BaseModel):
    batch_job_id: str | None
    job_ids: list[str]
    jobs: list[JobOut]


class BatchItemSpec(BaseModel):
    job_type: Literal["text2music", "cover", "stem_split"] = "text2music"
    mode: Literal["simple", "custom"] = "simple"
    title: str | None = Field(default=None, max_length=160)
    caption: str = Field(default="", max_length=1000)
    lyrics: str = Field(default="", max_length=8000)
    style_prompt: str = Field(default="", max_length=1000)
    exclude_styles: str = Field(default="", max_length=1000)
    instrumental: bool = False
    bpm: int | None = Field(default=None, ge=40, le=240)
    duration: int = Field(default=60, ge=10, le=300)
    seed: int | None = Field(default=None, ge=0, le=2_147_483_647)
    parent_seed_id: str | None = Field(default=None, max_length=36)
    parent_track_id: str | None = Field(default=None, max_length=36)
    cover_strength: float = Field(default=0.6, ge=0.0, le=1.0)

    @model_validator(mode="after")
    def _check_item(self) -> "BatchItemSpec":
        if self.job_type == "text2music":
            if self.mode == "simple" and not (self.caption.strip() or self.style_prompt.strip()):
                raise ValueError("text2music simple item requires caption or style_prompt")
            if self.mode == "custom" and not (
                self.lyrics.strip() or self.style_prompt.strip() or self.caption.strip()
            ):
                raise ValueError("text2music custom item requires lyrics or style_prompt")
        elif self.job_type == "cover" and not self.parent_seed_id:
            raise ValueError("cover item requires parent_seed_id")
        elif self.job_type == "stem_split" and not self.parent_track_id:
            raise ValueError("stem_split item requires parent_track_id")
        return self


class BatchCreateRequest(BaseModel):
    workspace_id: str = Field(min_length=1, max_length=36)
    name: str = Field(min_length=1, max_length=160)
    source_format: Literal["inline", "json", "csv"] = "json"
    auto_shutdown_gpu: bool = False
    items: list[BatchItemSpec] | None = None
    csv_text: str | None = Field(default=None, max_length=200_000)

    @model_validator(mode="after")
    def _check_payload_present(self) -> "BatchCreateRequest":
        if not self.items and not (self.csv_text and self.csv_text.strip()):
            raise ValueError("Either 'items' or 'csv_text' must be provided")
        return self


class BatchJobOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    owner_user_id: str
    workspace_id: str
    name: str
    source_format: str
    status: str
    total_items: int
    completed_items: int
    failed_items: int
    auto_shutdown_gpu: bool
    created_at: datetime
    updated_at: datetime


class BatchDetailOut(BatchJobOut):
    jobs: list[JobOut]


class StemChannelState(BaseModel):
    volume: float = Field(default=1.0, ge=0.0, le=1.5)
    muted: bool = False
    solo: bool = False


class StemMixStatePut(BaseModel):
    vocals: StemChannelState = Field(default_factory=StemChannelState)
    drums: StemChannelState = Field(default_factory=StemChannelState)
    bass: StemChannelState = Field(default_factory=StemChannelState)
    other: StemChannelState = Field(default_factory=StemChannelState)


class TrackUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=160)
    is_starred: bool | None = None
    workspace_id: str | None = Field(default=None, max_length=36)
    notes: str | None = Field(default=None, max_length=4000)
    stem_mix_state: StemMixStatePut | None = None


class TrackStemOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    track_id: str
    stem_name: str
    size_bytes: int
    last_accessed_at: datetime
    created_at: datetime


class TrackOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    owner_user_id: str
    workspace_id: str
    job_id: str
    parent_track_id: str | None
    parent_seed_id: str | None
    operation: str
    status: str
    title: str
    lyrics: str | None
    style_prompt: str | None
    exclude_style: str | None
    bpm: int | None
    duration_sec: float
    seed_value: int | None
    engine_id: str
    edit_region_json: dict[str, Any] | None
    size_bytes: int
    is_starred: bool
    stem_mix_state_json: dict[str, Any] | None
    notes: str | None
    created_at: datetime
    updated_at: datetime


class VocalTuneTrackOut(TrackOut):
    detected_key: str
    applied_key: str
    scale: str
    source_mode: Literal["stems_remix", "full_track"]
    processing_ms: int


class TrackLineageNode(BaseModel):
    id: str
    title: str
    operation: str
    status: str
    parent_track_id: str | None
    parent_seed_id: str | None
    created_at: datetime


class TrackDetailOut(TrackOut):
    stems: list[TrackStemOut]
    lineage: list[TrackLineageNode]


# ---------------------------------------------------------------------------
# Worker Protocol
# ---------------------------------------------------------------------------


_SAFE_IDENT_PATTERN = r"^[A-Za-z0-9._-]{1,64}$"


class WorkerHeartbeatRequest(BaseModel):
    worker_id: str = Field(pattern=_SAFE_IDENT_PATTERN)
    gpu_model: str = Field(default="L4", pattern=_SAFE_IDENT_PATTERN)
    status: Literal["online", "busy", "draining", "offline"] = "online"
    active_job_id: str | None = Field(default=None, max_length=36)
    vram_used_mb: int = Field(default=0, ge=0, le=1_000_000)
    vram_total_mb: int = Field(default=0, ge=0, le=1_000_000)
    uptime_sec: int = Field(default=0, ge=0)
    idle_sec: int = Field(default=0, ge=0)
    estimated_cu_session: float = Field(default=0.0, ge=0.0)


class WorkerHeartbeatResponse(BaseModel):
    command: Literal["continue", "drain", "shutdown"]
    idle_shutdown_minutes: int
    server_time: datetime


class WorkerPollRequest(BaseModel):
    worker_id: str = Field(pattern=_SAFE_IDENT_PATTERN)
    wait: int | None = Field(default=None, ge=0, le=60)


class WorkerProgressRequest(BaseModel):
    worker_id: str = Field(pattern=_SAFE_IDENT_PATTERN)
    phase: str = Field(default="running", pattern=_SAFE_IDENT_PATTERN)
    progress_pct: float = Field(default=0.0, ge=0.0, le=100.0)


class WorkerCompleteJsonRequest(BaseModel):
    worker_id: str = Field(pattern=_SAFE_IDENT_PATTERN)
    gpu_infer_ms: int = Field(default=0, ge=0, le=86_400_000)
    upload_ms: int = Field(default=0, ge=0, le=86_400_000)
    estimated_cu: float | None = Field(default=None, ge=0.0, le=10_000.0)
    title: str | None = Field(default=None, max_length=160)
    seed_value: int | None = Field(default=None, ge=0, le=2_147_483_647)
    bpm: int | None = Field(default=None, ge=40, le=240)
    lyrics: str | None = Field(default=None, max_length=8000)
    style_prompt: str | None = Field(default=None, max_length=1000)


class WorkerFailRequest(BaseModel):
    worker_id: str = Field(pattern=_SAFE_IDENT_PATTERN)
    error_code: str = Field(default="WORKER_ERROR", pattern=_SAFE_IDENT_PATTERN)
    error_message: str = Field(default="Worker execution failed", max_length=2000)
    retryable: bool = True


# ---------------------------------------------------------------------------
# Admin, Audit & Housekeeping
# ---------------------------------------------------------------------------


class AdminUserCreate(BaseModel):
    email: str = Field(min_length=3, max_length=255)
    display_name: str = Field(min_length=1, max_length=120)
    password: str | None = Field(default=None, min_length=12, max_length=256)
    generate_temp_password: bool = False
    role: Literal["admin", "user"] = "user"

    @field_validator("email")
    @classmethod
    def _normalize_email(cls, value: str) -> str:
        return _normalize_and_validate_email(value)

    @model_validator(mode="after")
    def _check_password_source(self) -> "AdminUserCreate":
        if not self.password and not self.generate_temp_password:
            raise ValueError("Either 'password' or 'generate_temp_password=True' must be provided")
        if self.password is not None and self.generate_temp_password:
            raise ValueError("Provide either 'password' or 'generate_temp_password=True', not both")
        return self


class AdminPasswordResetRequest(BaseModel):
    password: str | None = Field(default=None, min_length=12, max_length=256)
    generate_temp_password: bool = False

    @model_validator(mode="after")
    def _check_password_source(self) -> "AdminPasswordResetRequest":
        if not self.password and not self.generate_temp_password:
            raise ValueError("Either 'password' or 'generate_temp_password=True' must be provided")
        if self.password is not None and self.generate_temp_password:
            raise ValueError("Provide either 'password' or 'generate_temp_password=True', not both")
        return self


class AdminUserUpdate(BaseModel):
    display_name: str | None = Field(default=None, min_length=1, max_length=120)
    role: Literal["admin", "user"] | None = None
    is_active: bool | None = None
    password: str | None = Field(default=None, min_length=12, max_length=256)


class AdminQuotaUpdate(BaseModel):
    daily_job_limit: int | None = Field(default=None, ge=0, le=10000)
    monthly_job_limit: int | None = Field(default=None, ge=0, le=100000)
    max_batch_size: int | None = Field(default=None, ge=1, le=100)
    monthly_cu_budget: float | None = Field(default=None, ge=0.0, le=100000.0)
    monthly_gpu_minutes_budget: int | None = Field(default=None, ge=0, le=100000)
    storage_quota_mb: int | None = Field(default=None, ge=1, le=1048576)
    can_use_covers: bool | None = None
    can_use_stems: bool | None = None
    can_use_batch: bool | None = None


class RetentionPolicyUpdate(BaseModel):
    policy_key: Literal[
        "failed_temp_artifacts",
        "unstarred_tracks",
        "unused_stems",
        "expired_sessions",
    ]
    enabled: bool = True
    retention_value: int = Field(ge=0, le=8760)
    retention_unit: Literal["hours", "days"]


class RetentionPolicyPatch(BaseModel):
    enabled: bool | None = None
    retention_value: int | None = Field(default=None, ge=0, le=8760)
    retention_unit: Literal["hours", "days"] | None = None


class HousekeepingExecuteRequest(BaseModel):
    dry_run_token: str = Field(min_length=16, max_length=512)
