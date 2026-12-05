import asyncio
import hashlib
import json
import resource
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import delete, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from titan.core.logging import get_logger
from titan.db.models import JobLock, JobRun
from titan.db.session import Database


def _memory_mb() -> Decimal:
    # Linux reports KiB; macOS reports bytes. The deployment target is Linux.
    return Decimal(str(round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 3)))


def _advisory_key(job_name: str) -> int:
    """Deterministic signed 64-bit key for session-scoped pg_advisory_lock(bigint)."""
    digest = hashlib.blake2b(f"titan-job:{job_name}".encode(), digest_size=8).digest()
    return int.from_bytes(digest, "big", signed=True)


class JobLockManager:
    """Cross-process job lock anchored to a live PostgreSQL session when on PG.

    Table-only ``job_locks`` leases cannot distinguish a crashed/SIGKILLed worker from a live
    one, so a dead owner's row blocked jobs until ``expires_at`` (up to 30 minutes). On PG we
    hold session-scoped advisory locks on ONE dedicated connection (``titan-job-locks``):
    PostgreSQL releases them immediately on crash/SIGKILL/disconnect, and ``acquire`` can then
    safely replace any orphaned ``job_locks`` row on the very next tick. ``job_locks`` remains
    as the human-readable lease table and the sole lock mechanism on SQLite.
    """

    def __init__(self, database: Database, owner_id: str | None = None):
        self.database = database
        self.owner_id = owner_id or f"{uuid.uuid4()}"
        self._is_pg = database.engine.dialect.name == "postgresql"
        self._mu = asyncio.Lock()
        self._lock_engine: AsyncEngine | None = None
        self._lock_conn: AsyncConnection | None = None
        self._held_pg: set[str] = set()

    async def _reset_pg_conn(self) -> None:
        if self._lock_conn is not None:
            try:
                await self._lock_conn.close()
            except Exception:
                pass
        self._lock_conn = None
        # If the session died, PostgreSQL already released every advisory lock it held.
        self._held_pg.clear()

    async def _ensure_pg_conn(self) -> AsyncConnection:
        if self._lock_engine is None:
            self._lock_engine = create_async_engine(
                self.database.engine.url,
                pool_size=1,
                max_overflow=0,
                pool_pre_ping=True,
                connect_args={
                    "command_timeout": 30,
                    "server_settings": {
                        "application_name": "titan-job-locks",
                        "statement_timeout": "15000",
                        "lock_timeout": "3000",
                        "idle_in_transaction_session_timeout": "15000",
                        "jit": "off",
                    },
                },
            )
        if self._lock_conn is None or self._lock_conn.closed or self._lock_conn.invalidated:
            await self._reset_pg_conn()
            self._lock_conn = await self._lock_engine.connect()
        return self._lock_conn

    async def _unlock_pg(self, job_name: str, key: int) -> None:
        async with self._mu:
            if job_name not in self._held_pg:
                return
            self._held_pg.discard(job_name)
            if self._lock_conn is None or self._lock_conn.closed or self._lock_conn.invalidated:
                await self._reset_pg_conn()
                return
            try:
                conn = self._lock_conn
                await conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": key})
                # Never leave the lock session idle-in-transaction (15s session timeout would
                # otherwise kill the connection and drop every other held advisory lock).
                await conn.commit()
            except SQLAlchemyError as exc:
                get_logger("jobs").warning(
                    "job_advisory_unlock_conn_reset", job=job_name, error=str(exc)[:200]
                )
                await self._reset_pg_conn()

    async def aclose(self) -> None:
        async with self._mu:
            # Return the checked-out AsyncConnection explicitly BEFORE engine.dispose();
            # dispose() alone leaves checked-out connections to GC (SAWarning).
            await self._reset_pg_conn()
            if self._lock_engine is not None:
                await self._lock_engine.dispose()
                self._lock_engine = None

    async def acquire(self, job_name: str, ttl_seconds: int) -> bool:
        now = datetime.now(tz=UTC)
        expires = now + timedelta(seconds=ttl_seconds)
        if self._is_pg:
            key = _advisory_key(job_name)
            async with self._mu:
                # Session-scoped PG advisory locks are re-entrant on the SAME connection:
                # without this guard, _bootstrap and cron sharing one JobLockManager both
                # acquire the same job concurrently (observed: duplicate 10:06:02 SMD runs).
                if job_name in self._held_pg:
                    return False
                try:
                    conn = await self._ensure_pg_conn()
                    got = bool(await conn.scalar(text("SELECT pg_try_advisory_lock(:k)"), {"k": key}))
                    await conn.commit()
                except SQLAlchemyError:
                    await self._reset_pg_conn()
                    raise
                if got:
                    self._held_pg.add(job_name)
            if not got:
                return False
            try:
                async with self.database.session() as session:
                    # Holding the live advisory lock proves no active worker owns this job;
                    # clear any dead owner's unexpired lease row immediately.
                    await session.execute(delete(JobLock).where(JobLock.job_name == job_name))
                    session.add(
                        JobLock(
                            job_name=job_name,
                            owner_id=self.owner_id,
                            acquired_at=now,
                            expires_at=expires,
                        )
                    )
                return True
            except Exception:
                await self._unlock_pg(job_name, key)
                raise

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
        try:
            async with self.database.session() as session:
                await session.execute(
                    delete(JobLock).where(JobLock.job_name == job_name, JobLock.owner_id == self.owner_id)
                )
        except SQLAlchemyError as exc:
            # Pool exhaustion during cleanup must never mask the job's exception or prevent
            # releasing the PG advisory lock; any leftover row is replaced on next acquire.
            get_logger("jobs").warning("job_lock_row_cleanup_deferred", job=job_name, error=str(exc)[:200])
        finally:
            if self._is_pg:
                await self._unlock_pg(job_name, _advisory_key(job_name))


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
            try:
                async with database.session() as session:
                    run_record = await session.get(JobRun, run_id)
                    if run_record is not None:
                        run_record.status = "CANCELLED"
                        run_record.finished_at = datetime.now(tz=UTC)
                        run_record.duration_ms = round((time.perf_counter() - started) * 1000)
                        run_record.error = "Worker shutdown or job cancelled"
            except SQLAlchemyError as exc:
                log.warning("job_run_cancel_record_failed", job=job_name, error=str(exc)[:200])
        raise
    except Exception as exc:
        context = {"status": "FAILED", "job_run_id": run_id, "error": str(exc)}
        try:
            async with database.session() as session:
                run_record = await session.get(JobRun, run_id) if run_id is not None else None
                if run_record is not None:
                    run_record.status = "FAILED"
                    run_record.finished_at = datetime.now(tz=UTC)
                    run_record.duration_ms = round((time.perf_counter() - started) * 1000)
                    run_record.cpu_seconds = Decimal(str(round(time.process_time(), 4)))
                    run_record.memory_mb = _memory_mb()
                    run_record.error = str(exc)
        except SQLAlchemyError as db_exc:
            log.warning("job_run_failure_record_failed", job=job_name, error=str(db_exc)[:200])
        log.error("job_failed", job=job_name, error=str(exc))
        raise
    finally:
        try:
            await lock_manager.release(job_name)
        except Exception as rel_exc:
            log.warning("job_lock_release_failed", job=job_name, error=str(rel_exc)[:200])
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
