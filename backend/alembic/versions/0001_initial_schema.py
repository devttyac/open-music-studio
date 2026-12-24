"""Initial Open Music Studio schema (all 15 tables + default retention policies).

Revision ID: 0001_initial_schema
Revises: None
Create Date: 2026-12-23
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0001_initial_schema"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_SEQ_ID_TYPE = sa.BigInteger().with_variant(sa.Integer, "sqlite")


def upgrade() -> None:
    # 1. users
    op.create_table(
        "users",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("email", sa.String(length=255), nullable=False, unique=True),
        sa.Column("display_name", sa.String(length=120), nullable=False),
        sa.Column("password_hash", sa.String(length=512), nullable=False),
        sa.Column("role", sa.String(length=16), nullable=False, server_default="user"),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("mfa_required", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("mfa_enrolled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("failed_login_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("locked_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("idx_users_email", "users", ["email"])

    # 2. user_mfa
    op.create_table(
        "user_mfa",
        sa.Column(
            "user_id",
            sa.String(length=36),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("totp_secret_enc", sa.Text(), nullable=False),
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_used_step", sa.Integer(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )

    # 3. mfa_recovery_codes
    op.create_table(
        "mfa_recovery_codes",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "user_id",
            sa.String(length=36),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("code_hash", sa.String(length=512), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("idx_mfa_recovery_user", "mfa_recovery_codes", ["user_id"])

    # 4. sessions
    op.create_table(
        "sessions",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "user_id",
            sa.String(length=36),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("token_hash", sa.String(length=128), nullable=False, unique=True),
        sa.Column("csrf_token_hash", sa.String(length=128), nullable=False),
        sa.Column("mfa_verified", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("ip_address", sa.String(length=64), nullable=True),
        sa.Column("user_agent", sa.String(length=512), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("idx_sessions_user", "sessions", ["user_id"])
    op.create_index("idx_sessions_expires", "sessions", ["expires_at"])

    # 5. workspaces
    op.create_table(
        "workspaces",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "owner_user_id",
            sa.String(length=36),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("is_default", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("idx_workspaces_owner", "workspaces", ["owner_user_id"])

    # 6. composer_drafts
    op.create_table(
        "composer_drafts",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "owner_user_id",
            sa.String(length=36),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "workspace_id",
            sa.String(length=36),
            sa.ForeignKey("workspaces.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("mode", sa.String(length=16), nullable=False, server_default="simple"),
        sa.Column("payload_json", sa.JSON(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("owner_user_id", "workspace_id", name="uq_drafts_owner_ws"),
    )
    op.create_index("idx_drafts_owner_ws", "composer_drafts", ["owner_user_id", "workspace_id"])

    # 7. audio_seeds
    op.create_table(
        "audio_seeds",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "owner_user_id",
            sa.String(length=36),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "workspace_id",
            sa.String(length=36),
            sa.ForeignKey("workspaces.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("title", sa.String(length=160), nullable=False),
        sa.Column("source_type", sa.String(length=32), nullable=False, server_default="upload"),
        sa.Column("original_mime", sa.String(length=120), nullable=False),
        sa.Column("storage_rel_path", sa.String(length=512), nullable=False),
        sa.Column("peaks_rel_path", sa.String(length=512), nullable=False),
        sa.Column("duration_sec", sa.Float(), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("persona_metadata_json", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("idx_seeds_owner_created", "audio_seeds", ["owner_user_id", "created_at"])

    # 8. batch_jobs
    op.create_table(
        "batch_jobs",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "owner_user_id",
            sa.String(length=36),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "workspace_id",
            sa.String(length=36),
            sa.ForeignKey("workspaces.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("name", sa.String(length=160), nullable=False),
        sa.Column("source_format", sa.String(length=16), nullable=False, server_default="inline"),
        sa.Column("status", sa.String(length=24), nullable=False, server_default="queued"),
        sa.Column("total_items", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("completed_items", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("failed_items", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("auto_shutdown_gpu", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("idx_batches_owner_created", "batch_jobs", ["owner_user_id", "created_at"])

    # 9. jobs
    op.create_table(
        "jobs",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "owner_user_id",
            sa.String(length=36),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "workspace_id",
            sa.String(length=36),
            sa.ForeignKey("workspaces.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "batch_job_id",
            sa.String(length=36),
            sa.ForeignKey("batch_jobs.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("job_type", sa.String(length=32), nullable=False),
        sa.Column("engine_id", sa.String(length=64), nullable=False, server_default="ace-step-1.5"),
        sa.Column("status", sa.String(length=24), nullable=False, server_default="queued"),
        sa.Column("priority", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("payload_json", sa.JSON(), nullable=False),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("max_attempts", sa.Integer(), nullable=False, server_default="3"),
        sa.Column("worker_id", sa.String(length=128), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("queue_wait_ms", sa.Integer(), nullable=True),
        sa.Column("gpu_infer_ms", sa.Integer(), nullable=True),
        sa.Column("upload_ms", sa.Integer(), nullable=True),
        sa.Column("total_ms", sa.Integer(), nullable=True),
        sa.Column("estimated_cu", sa.Float(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("idx_jobs_status_created", "jobs", ["status", "created_at"])
    op.create_index("idx_jobs_owner_created", "jobs", ["owner_user_id", "created_at"])
    op.create_index("idx_jobs_lease", "jobs", ["status", "lease_expires_at"])
    op.create_index("idx_jobs_batch", "jobs", ["batch_job_id"])

    # 10. tracks
    op.create_table(
        "tracks",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "owner_user_id",
            sa.String(length=36),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "workspace_id",
            sa.String(length=36),
            sa.ForeignKey("workspaces.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "job_id",
            sa.String(length=36),
            sa.ForeignKey("jobs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "parent_track_id",
            sa.String(length=36),
            sa.ForeignKey("tracks.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "parent_seed_id",
            sa.String(length=36),
            sa.ForeignKey("audio_seeds.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("operation", sa.String(length=32), nullable=False, server_default="text2music"),
        sa.Column("status", sa.String(length=24), nullable=False, server_default="ready"),
        sa.Column("title", sa.String(length=160), nullable=False),
        sa.Column("lyrics", sa.Text(), nullable=True),
        sa.Column("style_prompt", sa.Text(), nullable=True),
        sa.Column("exclude_style", sa.Text(), nullable=True),
        sa.Column("bpm", sa.Integer(), nullable=True),
        sa.Column("duration_sec", sa.Float(), nullable=False, server_default="0"),
        sa.Column("seed_value", sa.BigInteger(), nullable=True),
        sa.Column("engine_id", sa.String(length=64), nullable=False, server_default="ace-step-1.5"),
        sa.Column("edit_region_json", sa.JSON(), nullable=True),
        sa.Column("audio_wav_path", sa.String(length=512), nullable=False),
        sa.Column("audio_mp3_path", sa.String(length=512), nullable=True),
        sa.Column("peaks_rel_path", sa.String(length=512), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("is_starred", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("stem_mix_state_json", sa.JSON(), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "idx_tracks_owner_ws_created", "tracks", ["owner_user_id", "workspace_id", "created_at"]
    )
    op.create_index("idx_tracks_parent", "tracks", ["parent_track_id"])
    op.create_index("idx_tracks_starred", "tracks", ["owner_user_id", "is_starred"])

    # 11. track_stems
    op.create_table(
        "track_stems",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "track_id",
            sa.String(length=36),
            sa.ForeignKey("tracks.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "owner_user_id",
            sa.String(length=36),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("stem_name", sa.String(length=16), nullable=False),
        sa.Column("storage_rel_path", sa.String(length=512), nullable=False),
        sa.Column("peaks_rel_path", sa.String(length=512), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("last_accessed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("track_id", "stem_name", name="uq_track_stem_name"),
    )
    op.create_index("idx_stems_track", "track_stems", ["track_id"])
    op.create_index("idx_stems_last_accessed", "track_stems", ["last_accessed_at"])

    # 12. worker_heartbeats
    op.create_table(
        "worker_heartbeats",
        sa.Column("worker_id", sa.String(length=128), primary_key=True),
        sa.Column("gpu_model", sa.String(length=64), nullable=False, server_default="L4"),
        sa.Column("status", sa.String(length=24), nullable=False, server_default="online"),
        sa.Column("active_job_id", sa.String(length=36), nullable=True),
        sa.Column("vram_used_mb", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("vram_total_mb", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("uptime_sec", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("idle_sec", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("idle_shutdown_minutes", sa.Integer(), nullable=False, server_default="15"),
        sa.Column("estimated_cu_session", sa.Float(), nullable=False, server_default="0"),
        sa.Column("shutdown_requested_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("shutdown_requested_by", sa.String(length=36), nullable=True),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("idx_workers_last_seen", "worker_heartbeats", ["last_seen_at"])

    # 13. usage_quotas
    op.create_table(
        "usage_quotas",
        sa.Column(
            "user_id",
            sa.String(length=36),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("daily_job_limit", sa.Integer(), nullable=False, server_default="25"),
        sa.Column("monthly_job_limit", sa.Integer(), nullable=False, server_default="500"),
        sa.Column("max_batch_size", sa.Integer(), nullable=False, server_default="4"),
        sa.Column("monthly_cu_budget", sa.Float(), nullable=False, server_default="100"),
        sa.Column("monthly_gpu_minutes_budget", sa.Integer(), nullable=False, server_default="600"),
        sa.Column("storage_quota_mb", sa.Integer(), nullable=False, server_default="2048"),
        sa.Column("can_use_covers", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("can_use_stems", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("can_use_batch", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("updated_by", sa.String(length=36), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )

    # 14. audit_events
    op.create_table(
        "audit_events",
        sa.Column("seq_id", _SEQ_ID_TYPE, primary_key=True, autoincrement=True),
        sa.Column("event_id", sa.String(length=36), nullable=False, unique=True),
        sa.Column("timestamp_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("actor_user_id", sa.String(length=36), nullable=True),
        sa.Column("action", sa.String(length=64), nullable=False),
        sa.Column("target_type", sa.String(length=64), nullable=True),
        sa.Column("target_id", sa.String(length=128), nullable=True),
        sa.Column("ip_address", sa.String(length=64), nullable=True),
        sa.Column("correlation_id", sa.String(length=64), nullable=True),
        sa.Column("metadata_json", sa.JSON(), nullable=False),
        sa.Column("prev_hash", sa.String(length=64), nullable=False),
        sa.Column("entry_hash", sa.String(length=64), nullable=False),
    )
    op.create_index("idx_audit_ts", "audit_events", ["timestamp_utc"])
    op.create_index("idx_audit_action", "audit_events", ["action"])

    # 15. retention_policies
    retention_table = op.create_table(
        "retention_policies",
        sa.Column("policy_key", sa.String(length=64), primary_key=True),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("retention_value", sa.Integer(), nullable=False),
        sa.Column("retention_unit", sa.String(length=16), nullable=False),
        sa.Column("last_run_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_reclaimed_bytes", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("updated_by", sa.String(length=36), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )

    now = datetime.now(timezone.utc)
    op.bulk_insert(
        retention_table,
        [
            {
                "policy_key": "failed_temp_artifacts",
                "enabled": True,
                "retention_value": 24,
                "retention_unit": "hours",
                "last_run_at": None,
                "last_reclaimed_bytes": 0,
                "updated_by": None,
                "updated_at": now,
            },
            {
                "policy_key": "unstarred_tracks",
                "enabled": True,
                "retention_value": 30,
                "retention_unit": "days",
                "last_run_at": None,
                "last_reclaimed_bytes": 0,
                "updated_by": None,
                "updated_at": now,
            },
            {
                "policy_key": "unused_stems",
                "enabled": True,
                "retention_value": 14,
                "retention_unit": "days",
                "last_run_at": None,
                "last_reclaimed_bytes": 0,
                "updated_by": None,
                "updated_at": now,
            },
            {
                "policy_key": "expired_sessions",
                "enabled": True,
                "retention_value": 7,
                "retention_unit": "days",
                "last_run_at": None,
                "last_reclaimed_bytes": 0,
                "updated_by": None,
                "updated_at": now,
            },
        ],
    )


def downgrade() -> None:
    op.drop_table("retention_policies")
    op.drop_index("idx_audit_action", table_name="audit_events")
    op.drop_index("idx_audit_ts", table_name="audit_events")
    op.drop_table("audit_events")
    op.drop_table("usage_quotas")
    op.drop_index("idx_workers_last_seen", table_name="worker_heartbeats")
    op.drop_table("worker_heartbeats")
    op.drop_index("idx_stems_last_accessed", table_name="track_stems")
    op.drop_index("idx_stems_track", table_name="track_stems")
    op.drop_table("track_stems")
    op.drop_index("idx_tracks_starred", table_name="tracks")
    op.drop_index("idx_tracks_parent", table_name="tracks")
    op.drop_index("idx_tracks_owner_ws_created", table_name="tracks")
    op.drop_table("tracks")
    op.drop_index("idx_jobs_batch", table_name="jobs")
    op.drop_index("idx_jobs_lease", table_name="jobs")
    op.drop_index("idx_jobs_owner_created", table_name="jobs")
    op.drop_index("idx_jobs_status_created", table_name="jobs")
    op.drop_table("jobs")
    op.drop_index("idx_batches_owner_created", table_name="batch_jobs")
    op.drop_table("batch_jobs")
    op.drop_index("idx_seeds_owner_created", table_name="audio_seeds")
    op.drop_table("audio_seeds")
    op.drop_index("idx_drafts_owner_ws", table_name="composer_drafts")
    op.drop_table("composer_drafts")
    op.drop_index("idx_workspaces_owner", table_name="workspaces")
    op.drop_table("workspaces")
    op.drop_index("idx_sessions_expires", table_name="sessions")
    op.drop_index("idx_sessions_user", table_name="sessions")
    op.drop_table("sessions")
    op.drop_index("idx_mfa_recovery_user", table_name="mfa_recovery_codes")
    op.drop_table("mfa_recovery_codes")
    op.drop_table("user_mfa")
    op.drop_index("idx_users_email", table_name="users")
    op.drop_table("users")
