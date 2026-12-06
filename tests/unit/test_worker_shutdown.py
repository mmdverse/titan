import asyncio

import pytest
from sqlalchemy import select

from titan.db.models import JobLock, JobRun
from titan.workers.locks import JobLockManager
from titan.workers.runner import TitanWorker


@pytest.mark.asyncio
async def test_shutdown_awaits_cancelled_jobs_and_releases_owned_lock(database, settings):
    worker = TitanWorker(settings)
    await worker.database.dispose()
    worker.database = database
    worker.locks = JobLockManager(database)
    started = asyncio.Event()

    async def long_job():
        started.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(worker._run("test-shutdown-job", long_job, 1800))
    await asyncio.wait_for(started.wait(), timeout=2)
    async with database.session() as session:
        assert (
            await session.scalar(select(JobLock).where(JobLock.job_name == "test-shutdown-job")) is not None
        )
    await asyncio.wait_for(worker._cancel_running_jobs(), timeout=2)
    assert task.done()
    async with database.session() as session:
        assert await session.scalar(select(JobLock).where(JobLock.job_name == "test-shutdown-job")) is None
        run = await session.scalar(select(JobRun).where(JobRun.job_name == "test-shutdown-job"))
        assert run is not None and run.status == "CANCELLED" and run.finished_at is not None
    await worker.client.close()


@pytest.mark.asyncio
async def test_shutdown_releases_postgres_lease_if_configured():
    import os
    from uuid import uuid4

    from titan.core.config import Settings

    url = os.getenv("TITAN_TEST_PG_URL")
    if not url:
        pytest.skip("disposable PostgreSQL URL not configured")
    settings = Settings(environment="test", database_url=url)
    worker = TitanWorker(settings)
    name = f"shutdown-{uuid4()}"
    started = asyncio.Event()

    async def job():
        started.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(worker._run(name, job, 1800))
    try:
        # A disposable PostgreSQL can run over a resource-limited SSH tunnel.
        # These bounds allow connection setup without weakening the lease assertion.
        await asyncio.wait_for(started.wait(), timeout=20)
        await asyncio.wait_for(worker._cancel_running_jobs(), timeout=20)
        assert task.done()
        async with worker.database.session() as session:
            assert await session.scalar(select(JobLock).where(JobLock.job_name == name)) is None
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await worker.locks.aclose()
        await worker.client.close()
        await worker.database.dispose()


@pytest.mark.asyncio
async def test_shutdown_refuses_queued_jobs(database, settings):
    worker = TitanWorker(settings)
    await worker.database.dispose()
    worker.database = database
    worker.locks = JobLockManager(database)
    await worker._cancel_running_jobs()
    called = False

    async def job():
        nonlocal called
        called = True

    await worker._run("queued-after-shutdown", job, 30)
    assert not called
    async with database.session() as session:
        assert (
            await session.scalar(select(JobLock).where(JobLock.job_name == "queued-after-shutdown")) is None
        )
    await worker.client.close()


@pytest.mark.asyncio
async def test_pg_dead_owner_lease_is_reclaimed_immediately_and_live_owner_excludes():
    import os
    from datetime import UTC, datetime, timedelta
    from uuid import uuid4

    from sqlalchemy import delete

    from titan.core.config import Settings
    from titan.db.session import Database

    url = os.getenv("TITAN_TEST_PG_URL")
    if not url:
        pytest.skip("disposable PostgreSQL URL not configured")
    db = Database(Settings(environment="test", database_url=url))
    name = f"crash-lock-{uuid4().hex[:12]}"
    a = JobLockManager(db, owner_id="worker-A")
    b = JobLockManager(db, owner_id="worker-B")
    try:
        # 1) Orphaned unexpired row from a dead container (acquired 2 min ago, TTL 30 min).
        async with db.session() as session:
            session.add(
                JobLock(
                    job_name=name,
                    owner_id="dead-container",
                    acquired_at=datetime.now(tz=UTC) - timedelta(minutes=2),
                    expires_at=datetime.now(tz=UTC) + timedelta(minutes=28),
                )
            )
        assert await b.acquire(name, ttl_seconds=180) is True
        async with db.session() as session:
            row = await session.scalar(select(JobLock).where(JobLock.job_name == name))
            assert row is not None and row.owner_id == "worker-B"

        # 2) Live holder excludes a second worker EVEN IF its row disappears or expires,
        #    and excludes same-manager re-entrancy (bootstrap + cron on one JobLockManager).
        async with db.session() as session:
            await session.execute(delete(JobLock).where(JobLock.job_name == name))
        assert await a.acquire(name, ttl_seconds=180) is False
        assert await b.acquire(name, ttl_seconds=180) is False

        # 3) Simulated SIGKILL / connection loss: aclose() drops B's PG session WITHOUT release().
        await b.aclose()
        assert await a.acquire(name, ttl_seconds=180) is True
        async with db.session() as session:
            row = await session.scalar(select(JobLock).where(JobLock.job_name == name))
            assert row is not None and row.owner_id == "worker-A"
        await a.release(name)
        assert await b.acquire(name, ttl_seconds=180) is True
        await b.release(name)
        async with db.session() as session:
            assert await session.scalar(select(JobLock).where(JobLock.job_name == name)) is None
    finally:
        async with db.session() as session:
            await session.execute(delete(JobLock).where(JobLock.job_name == name))
        await a.aclose()
        await b.aclose()
        await db.dispose()


@pytest.mark.asyncio
async def test_release_row_cleanup_failure_does_not_mask_job_error(database, monkeypatch):
    from contextlib import asynccontextmanager

    from sqlalchemy.exc import OperationalError

    from titan.workers.locks import run_tracked_job

    locks = JobLockManager(database, owner_id="flaky-pool")
    real_session = database.session
    calls = {"n": 0}

    @asynccontextmanager
    async def flaky_session():
        calls["n"] += 1
        # acquire(#1) ok; JobRun insert(#2) ok; raise inside operation; JobRun FAILED(#3) fails;
        # release(#4) fails too -> original RuntimeError must still propagate unchanged.
        if calls["n"] >= 3:
            raise OperationalError("SELECT 1", {}, Exception("QueuePool timeout"))
        async with real_session() as s:
            yield s

    monkeypatch.setattr(database, "session", flaky_session)

    async def boom():
        raise RuntimeError("original-job-error")

    with pytest.raises(RuntimeError, match="original-job-error"):
        await run_tracked_job(database, locks, "flaky-release-job", boom, ttl_seconds=60)
    monkeypatch.setattr(database, "session", real_session)
    async with database.session() as session:
        from sqlalchemy import delete

        await session.execute(delete(JobLock).where(JobLock.job_name == "flaky-release-job"))
