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
        await asyncio.wait_for(started.wait(), timeout=3)
        await asyncio.wait_for(worker._cancel_running_jobs(), timeout=3)
        assert task.done()
        async with worker.database.session() as session:
            assert await session.scalar(select(JobLock).where(JobLock.job_name == name)) is None
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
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
