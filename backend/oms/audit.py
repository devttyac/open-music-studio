"""Tamper-evident append-only hash-chained audit logging with serialized commits, secret redaction & safe export."""

from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import json
import re
from datetime import datetime, timezone
from typing import Any, Iterator

from sqlalchemy import insert, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from oms.models import AuditEvent, new_uuid, utcnow

_GENESIS_HASH = "GENESIS"
_PG_AUDIT_LOCK_KEY = 79194201
MAX_AUDIT_EXPORT_ROWS = 50_000

_SENSITIVE_KEY_RE = re.compile(
    r"(password|passwd|secret|token|cookie|totp|recovery|authorization|api_key|apikey|csrf)",
    re.IGNORECASE,
)
_SENSITIVE_VALUE_RE = re.compile(
    r"(Bearer\s+[A-Za-z0-9\-._~+/]+=*|otpauth://[^\s]+|eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+|gAAAAA[A-Za-z0-9_-]{30,})",
    re.IGNORECASE,
)
_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r", "\n")

# Process-local lock paired with DB-level write serialization (SQLite BEGIN IMMEDIATE / PG advisory lock).
_AUDIT_LOCK = asyncio.Lock()


def redact_metadata(value: Any) -> Any:
    """Recursively strip or mask any secret-bearing keys, JWTs, Fernet tokens, or Bearer/otpauth strings."""
    if isinstance(value, dict):
        sanitized: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if _SENSITIVE_KEY_RE.search(key_str):
                sanitized[key_str] = "[REDACTED]"
            else:
                sanitized[key_str] = redact_metadata(v)
        return sanitized
    if isinstance(value, list):
        return [redact_metadata(item) for item in value]
    if isinstance(value, str):
        return _SENSITIVE_VALUE_RE.sub("[REDACTED]", value)
    return value


def neutralize_csv_cell(value: Any) -> Any:
    """Prevent spreadsheet formula injection by prefixing leading =, +, -, @, TAB, CR, or LF (even after whitespace) with '."""
    if not isinstance(value, str) or not value:
        return value
    stripped_lead = value.lstrip()
    if value.startswith(_CSV_FORMULA_PREFIXES) or stripped_lead.startswith(_CSV_FORMULA_PREFIXES):
        return "'" + value
    return value


def _normalize_iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.isoformat(timespec="microseconds")


def compute_entry_hash(
    *,
    prev_hash: str,
    event_id: str,
    timestamp_utc: datetime,
    actor_user_id: str | None,
    action: str,
    target_type: str | None,
    target_id: str | None,
    ip_address: str | None,
    correlation_id: str | None,
    metadata_json: dict[str, Any],
) -> str:
    """Compute SHA-256(prev_hash || '|' || canonical_payload)."""
    payload = {
        "event_id": event_id,
        "timestamp_utc": _normalize_iso(timestamp_utc),
        "actor_user_id": actor_user_id,
        "action": action,
        "target_type": target_type,
        "target_id": target_id,
        "ip_address": ip_address,
        "correlation_id": correlation_id,
        "metadata_json": metadata_json,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    digest_input = f"{prev_hash}|{canonical}".encode("utf-8")
    return hashlib.sha256(digest_input).hexdigest()


async def append_audit_event(
    db: AsyncSession,
    *,
    action: str,
    actor_user_id: str | None = None,
    target_type: str | None = None,
    target_id: str | None = None,
    ip_address: str | None = None,
    correlation_id: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> AuditEvent:
    """Append a single tamper-evident event to `audit_events`, serialized across commits and processes."""
    safe_meta = redact_metadata(metadata or {})
    event_id = new_uuid()
    ts = utcnow()
    dialect_name = db.bind.dialect.name if db.bind is not None else ""

    async with _AUDIT_LOCK:
        if dialect_name == "sqlite" and db.bind is not None:
            # Finalize any pending outer session state so this session does not hold a conflicting
            # SQLite writer lock or a stale WAL read snapshot.
            if db.in_transaction():
                await db.commit()

            # Execute the hash-chain read + insert atomically inside a cross-process BEGIN IMMEDIATE transaction.
            async with db.bind.connect() as conn:
                ac_conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
                await ac_conn.exec_driver_sql("BEGIN IMMEDIATE")
                try:
                    last_res = await ac_conn.execute(
                        select(AuditEvent.entry_hash).order_by(AuditEvent.seq_id.desc()).limit(1)
                    )
                    prev_hash = last_res.scalar_one_or_none() or _GENESIS_HASH
                    entry_hash = compute_entry_hash(
                        prev_hash=prev_hash,
                        event_id=event_id,
                        timestamp_utc=ts,
                        actor_user_id=actor_user_id,
                        action=action,
                        target_type=target_type,
                        target_id=target_id,
                        ip_address=ip_address,
                        correlation_id=correlation_id,
                        metadata_json=safe_meta,
                    )
                    ins = await ac_conn.execute(
                        insert(AuditEvent).values(
                            event_id=event_id,
                            timestamp_utc=ts,
                            actor_user_id=actor_user_id,
                            action=action,
                            target_type=target_type,
                            target_id=target_id,
                            ip_address=ip_address,
                            correlation_id=correlation_id,
                            metadata_json=safe_meta,
                            prev_hash=prev_hash,
                            entry_hash=entry_hash,
                        )
                    )
                    seq_id = ins.inserted_primary_key[0] if ins.inserted_primary_key else None
                    await ac_conn.exec_driver_sql("COMMIT")
                except Exception:
                    await ac_conn.exec_driver_sql("ROLLBACK")
                    raise

            return AuditEvent(
                seq_id=seq_id,
                event_id=event_id,
                timestamp_utc=ts,
                actor_user_id=actor_user_id,
                action=action,
                target_type=target_type,
                target_id=target_id,
                ip_address=ip_address,
                correlation_id=correlation_id,
                metadata_json=safe_meta,
                prev_hash=prev_hash,
                entry_hash=entry_hash,
            )

        # PostgreSQL (or non-SQLite fallback): acquire transaction-scoped advisory lock and commit inside lock.
        if dialect_name == "postgresql":
            await db.execute(text(f"SELECT pg_advisory_xact_lock({_PG_AUDIT_LOCK_KEY})"))

        last_stmt = select(AuditEvent.entry_hash).order_by(AuditEvent.seq_id.desc()).limit(1)
        last_result = await db.execute(last_stmt)
        prev_hash = last_result.scalar_one_or_none() or _GENESIS_HASH

        entry_hash = compute_entry_hash(
            prev_hash=prev_hash,
            event_id=event_id,
            timestamp_utc=ts,
            actor_user_id=actor_user_id,
            action=action,
            target_type=target_type,
            target_id=target_id,
            ip_address=ip_address,
            correlation_id=correlation_id,
            metadata_json=safe_meta,
        )

        event = AuditEvent(
            event_id=event_id,
            timestamp_utc=ts,
            actor_user_id=actor_user_id,
            action=action,
            target_type=target_type,
            target_id=target_id,
            ip_address=ip_address,
            correlation_id=correlation_id,
            metadata_json=safe_meta,
            prev_hash=prev_hash,
            entry_hash=entry_hash,
        )
        db.add(event)
        await db.commit()
        return event


async def verify_audit_chain(db: AsyncSession) -> dict[str, Any]:
    """Recompute every entry hash in order and flag any broken link or tampered row."""
    stmt = select(AuditEvent).order_by(AuditEvent.seq_id.asc())
    rows = (await db.execute(stmt)).scalars().all()

    expected_prev = _GENESIS_HASH
    for row in rows:
        if row.prev_hash != expected_prev:
            return {
                "valid": False,
                "checked_count": len(rows),
                "broken_seq_id": row.seq_id,
                "reason": "prev_hash mismatch (missing or reordered row)",
            }
        expected_hash = compute_entry_hash(
            prev_hash=row.prev_hash,
            event_id=row.event_id,
            timestamp_utc=row.timestamp_utc,
            actor_user_id=row.actor_user_id,
            action=row.action,
            target_type=row.target_type,
            target_id=row.target_id,
            ip_address=row.ip_address,
            correlation_id=row.correlation_id,
            metadata_json=row.metadata_json,
        )
        if row.entry_hash != expected_hash:
            return {
                "valid": False,
                "checked_count": len(rows),
                "broken_seq_id": row.seq_id,
                "reason": "entry_hash mismatch (row content modified)",
            }
        expected_prev = row.entry_hash

    return {
        "valid": True,
        "checked_count": len(rows),
        "broken_seq_id": None,
        "head_hash": expected_prev if rows else _GENESIS_HASH,
    }


def serialize_audit_row(row: AuditEvent) -> dict[str, Any]:
    return {
        "seq_id": row.seq_id,
        "event_id": row.event_id,
        "timestamp_utc": _normalize_iso(row.timestamp_utc),
        "actor_user_id": row.actor_user_id,
        "action": row.action,
        "target_type": row.target_type,
        "target_id": row.target_id,
        "ip_address": row.ip_address,
        "correlation_id": row.correlation_id,
        "metadata_json": row.metadata_json,
        "prev_hash": row.prev_hash,
        "entry_hash": row.entry_hash,
    }


def iter_audit_jsonl(rows: list[AuditEvent]) -> Iterator[str]:
    for row in rows:
        yield json.dumps(serialize_audit_row(row), sort_keys=True, ensure_ascii=False) + "\n"


def export_audit_jsonl(rows: list[AuditEvent]) -> str:
    return "".join(iter_audit_jsonl(rows))


def iter_audit_csv(rows: list[AuditEvent]) -> Iterator[str]:
    fieldnames = [
        "seq_id",
        "event_id",
        "timestamp_utc",
        "actor_user_id",
        "action",
        "target_type",
        "target_id",
        "ip_address",
        "correlation_id",
        "metadata_json",
        "prev_hash",
        "entry_hash",
    ]
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fieldnames)
    writer.writeheader()
    yield buf.getvalue()
    buf.seek(0)
    buf.truncate(0)

    for row in rows:
        data = serialize_audit_row(row)
        data["metadata_json"] = json.dumps(data["metadata_json"], sort_keys=True, ensure_ascii=False)
        safe_row = {k: neutralize_csv_cell(v) for k, v in data.items()}
        writer.writerow(safe_row)
        yield buf.getvalue()
        buf.seek(0)
        buf.truncate(0)


def export_audit_csv(rows: list[AuditEvent]) -> str:
    return "".join(iter_audit_csv(rows))
