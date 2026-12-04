import asyncio
import json
import resource
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import delete
from sqlalchemy.exc import IntegrityError

from titan.core.logging import get_logger
from titan.db.models import JobLock, JobRun
from titan.db.session import Database


def _memory_mb() -> Decimal:
    # Linux reports KiB; macOS reports bytes. The deployment target is Linux.
    return Decimal(str(round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 3)))


class JobLockManager:
    def __init__(self, database: Database, owner_id: str | None = None):
        self.database = database
        self.owner_id = owner_id or f"{uuid.uuid4()}"

    async def acquire(self, job_name: str, ttl_seconds: int) -> bool:
        now = datetime.now(tz=UTC)
        expires = now + timedelta(seconds=ttl_seconds)
        try:
            async with self.database.session() as session:
                await session.execute(
                    delete(JobLock).where(JobLock.job_name == job_name, JobLock.expires_at <= now)
                )
                session.add(
                    JobLock(
                        job_name=job_name,
                        owner_id=self.owner_id,
                        acquired_at=now,
                        expires_at=expires,
                    )
                )
                await session.flush()
            return True
        except IntegrityError:
            return False

    async def release(self, job_name: str) -> None:
        async with self.database.session() as session:
            await session.execute(
                delete(JobLock).where(JobLock.job_name == job_name, JobLock.owner_id == self.owner_id)
            )


@asynccontextmanager
async def tracked_job(
    database: Database,
    lock_manager: JobLockManager,
    job_name: str,
    operation: Callable[[], Awaitable[Any]],
    *,
    ttl_seconds: int = 3600,
) -> AsyncIterator[dict[str, Any]]:
    """Run one job if no other worker holds its database lock.

    The lock is the cross-process guard; APScheduler's ``max_instances=1`` is only an additional
    in-process guard. A concurrent invocation is recorded as SKIPPED rather than executed twice.
    """
    log = get_logger("jobs")
    started_wall = datetime.now(tz=UTC)
    started = time.perf_counter()
    if not await lock_manager.acquire(job_name, ttl_seconds):
        async with database.session() as session:
            session.add(
                JobRun(
                    job_name=job_name,
                    started_at=started_wall,
                    finished_at=started_wall,
                    status="SKIPPED",
                    duration_ms=0,
                    retry_count=0,
                    details={"reason": "lock_held_by_another_worker"},
                )
            )
        log.info("job_skipped", job=job_name, reason="lock_held")
        yield {"status": "SKIPPED", "reason": "lock_held"}
        return

    run_id: int | None = None
    context: dict[str, Any] = {"status": "RUNNING", "job_run_id": None}
    try:
        async with database.session() as session:
            run = JobRun(
                job_name=job_name,
                started_at=started_wall,
                status="RUNNING",
                retry_count=0,
                details={},
            )
            session.add(run)
            await session.flush()
            run_id = run.id
        result = await operation()
        context = {"status": "SUCCESS", "job_run_id": run_id, "result": result}
        async with database.session() as session:
            run_record = await session.get(JobRun, run_id)
            if run_record is not None:
                run_record.status = "SUCCESS"
                run_record.finished_at = datetime.now(tz=UTC)
                run_record.duration_ms = round((time.perf_counter() - started) * 1000)
                run_record.cpu_seconds = Decimal(str(round(time.process_time(), 4)))
                run_record.memory_mb = _memory_mb()
                run_record.details = json.loads(json.dumps({"result": result}, default=str))
    except asyncio.CancelledError:
        if run_id is not None:
            async with database.session() as session:
                run_record = await session.get(JobRun, run_id)
                if run_record is not None:
                    run_record.status = "CANCELLED"
                    run_record.finished_at = datetime.now(tz=UTC)
                    run_record.duration_ms = round((time.perf_counter() - started) * 1000)
                    run_record.error = "Worker shutdown or job cancelled"
        raise
    except Exception as exc:
        context = {"status": "FAILED", "job_run_id": run_id, "error": str(exc)}
        async with database.session() as session:
            run_record = await session.get(JobRun, run_id) if run_id is not None else None
            if run_record is not None:
                run_record.status = "FAILED"
                run_record.finished_at = datetime.now(tz=UTC)
                run_record.duration_ms = round((time.perf_counter() - started) * 1000)
                run_record.cpu_seconds = Decimal(str(round(time.process_time(), 4)))
                run_record.memory_mb = _memory_mb()
                run_record.error = str(exc)
        log.error("job_failed", job=job_name, error=str(exc))
        raise
    finally:
        await lock_manager.release(job_name)
    yield context


async def run_tracked_job(
    database: Database,
    lock_manager: JobLockManager,
    job_name: str,
    operation: Callable[[], Awaitable[Any]],
    *,
    ttl_seconds: int = 3600,
) -> dict[str, Any]:
    async with tracked_job(database, lock_manager, job_name, operation, ttl_seconds=ttl_seconds) as result:
        return result


__all__ = ["JobLockManager", "run_tracked_job", "tracked_job"]
