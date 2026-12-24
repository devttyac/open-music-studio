"""Fair round-robin per-user job scheduler, per-claim quota/active re-check, and crash-safe lease reaper."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from oms.auth import evaluate_claim_eligibility
from oms.config import Settings
from oms.models import BatchJob, Job, UsageQuota, User, WorkerHeartbeat, utcnow
from oms.sse import SSEBroker


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


class FairJobScheduler:
    """Tracks per-user round-robin fairness order and coordinates atomic job claiming."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._last_claimed_seq: dict[str, int] = {}
        self._turn_counter = 0

    async def reap_expired_leases(self, db: AsyncSession, sse_broker: SSEBroker) -> int:
        """Re-queue stuck jobs whose lease expired (up to `max_attempts`), else mark `failed`."""
        now = utcnow()
        stmt = select(Job).where(
            Job.status.in_(["claimed", "running"]),
            Job.lease_expires_at.is_not(None),
            Job.lease_expires_at < now,
        )
        expired = (await db.execute(stmt)).scalars().all()
        reaped = 0
        for job in expired:
            job.attempt_count += 1
            job.worker_id = None
            job.lease_expires_at = None
            if job.attempt_count < job.max_attempts:
                job.status = "queued"
                job.error_code = None
                job.error_message = None
            else:
                job.status = "failed"
                job.error_code = "WORKER_LEASE_EXPIRED"
                job.error_message = "Worker lease expired and maximum retry attempts reached"
                job.completed_at = now
                if job.batch_job_id:
                    await refresh_batch_status(db, job.batch_job_id)
            reaped += 1
            sse_broker.publish(
                job.owner_user_id,
                "job_update",
                {
                    "job_id": job.id,
                    "status": job.status,
                    "attempt_count": job.attempt_count,
                    "error_code": job.error_code,
                },
            )
        if reaped:
            await db.flush()
        return reaped

    async def claim_next_job(
        self,
        db: AsyncSession,
        *,
        worker_id: str,
        settings: Settings,
        sse_broker: SSEBroker,
    ) -> Job | None:
        """Atomically claim the next eligible queued job using round-robin fairness + per-claim quota/active check."""
        async with self._lock:
            await self.reap_expired_leases(db, sse_broker)

            hb = await db.get(WorkerHeartbeat, worker_id)
            if hb is not None and (hb.shutdown_requested_at is not None or hb.status == "draining"):
                return None

            paused_batch_ids = set(
                (await db.execute(select(BatchJob.id).where(BatchJob.status == "paused"))).scalars().all()
            )

            stmt = (
                select(Job)
                .where(Job.status == "queued")
                .order_by(Job.priority.desc(), Job.created_at.asc())
            )
            queued_jobs = (await db.execute(stmt)).scalars().all()
            eligible = [
                j for j in queued_jobs if j.batch_job_id is None or j.batch_job_id not in paused_batch_ids
            ]
            if not eligible:
                return None

            # Group candidate jobs per user in priority/FIFO order and enforce active + quota checks (`CR-007`).
            jobs_by_user: dict[str, list[Job]] = {}
            for job in eligible:
                jobs_by_user.setdefault(job.owner_user_id, []).append(job)

            oldest_eligible_per_user: dict[str, Job] = {}
            cancelled_any = False
            now = utcnow()

            for uid, user_jobs in jobs_by_user.items():
                user = await db.get(User, uid)
                quota = await db.get(UsageQuota, uid)
                if user is None or not user.is_active:
                    # Cancel queued jobs belonging to disabled/missing accounts so they never execute.
                    affected_batches: set[str] = set()
                    for uj in user_jobs:
                        uj.status = "cancelled"
                        uj.error_code = "USER_DISABLED"
                        uj.error_message = "Account disabled before job execution"
                        uj.completed_at = now
                        cancelled_any = True
                        if uj.batch_job_id:
                            affected_batches.add(uj.batch_job_id)
                        sse_broker.publish(
                            uid,
                            "job_update",
                            {"job_id": uj.id, "status": "cancelled", "error_code": "USER_DISABLED"},
                        )
                    for bid in affected_batches:
                        await refresh_batch_status(db, bid)
                    continue

                for uj in user_jobs:
                    ok, _reason = await evaluate_claim_eligibility(
                        db,
                        user=user,
                        quota=quota,
                        job_type=uj.job_type,
                    )
                    if ok:
                        oldest_eligible_per_user[uid] = uj
                        break

            if not oldest_eligible_per_user:
                if cancelled_any:
                    await db.commit()
                return None

            chosen_user = min(
                oldest_eligible_per_user.keys(),
                key=lambda uid: (
                    self._last_claimed_seq.get(uid, -1),
                    _as_utc(oldest_eligible_per_user[uid].created_at),
                ),
            )
            candidate = oldest_eligible_per_user[chosen_user]

            lease_until = now + timedelta(seconds=settings.worker_lease_seconds)
            queue_wait_ms = max(0, int((now - _as_utc(candidate.created_at)).total_seconds() * 1000))

            res = await db.execute(
                update(Job)
                .where(Job.id == candidate.id, Job.status == "queued")
                .values(
                    status="claimed",
                    worker_id=worker_id,
                    claimed_at=now,
                    lease_expires_at=lease_until,
                    queue_wait_ms=queue_wait_ms,
                )
            )
            if res.rowcount != 1:
                if cancelled_any:
                    await db.commit()
                return None

            self._turn_counter += 1
            self._last_claimed_seq[chosen_user] = self._turn_counter

            if candidate.batch_job_id:
                batch = await db.get(BatchJob, candidate.batch_job_id)
                if batch is not None and batch.status == "queued":
                    batch.status = "running"

            await db.commit()
            claimed = await db.get(Job, candidate.id)
            if claimed is not None:
                sse_broker.publish(
                    claimed.owner_user_id,
                    "job_update",
                    {
                        "job_id": claimed.id,
                        "status": claimed.status,
                        "worker_id": claimed.worker_id,
                        "queue_wait_ms": claimed.queue_wait_ms,
                    },
                )
            return claimed


async def refresh_batch_status(db: AsyncSession, batch_id: str) -> BatchJob | None:
    """Recompute batch counters and terminal status from child jobs."""
    batch = await db.get(BatchJob, batch_id)
    if batch is None:
        return None
    jobs = (await db.execute(select(Job).where(Job.batch_job_id == batch_id))).scalars().all()
    if not jobs:
        return batch

    completed = sum(1 for j in jobs if j.status == "completed")
    failed = sum(1 for j in jobs if j.status in {"failed", "dismissed"})
    cancelled = sum(1 for j in jobs if j.status == "cancelled")
    active = sum(1 for j in jobs if j.status in {"queued", "claimed", "running"})

    batch.total_items = len(jobs)
    batch.completed_items = completed
    batch.failed_items = failed

    if active == 0:
        if cancelled == len(jobs):
            batch.status = "cancelled"
        elif failed > 0 and completed > 0:
            batch.status = "partial_failed"
        elif failed == len(jobs):
            batch.status = "partial_failed"
        elif cancelled > 0 and completed > 0:
            batch.status = "cancelled"
        else:
            batch.status = "completed"
    elif batch.status != "paused":
        if any(j.status in {"claimed", "running"} for j in jobs) or completed > 0 or failed > 0:
            batch.status = "running"
        else:
            batch.status = "queued"

    await db.flush()
    return batch
