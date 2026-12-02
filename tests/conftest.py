from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from titan.core.config import Settings
from titan.db.base import Base
from titan.db.session import Database
from titan.main import create_app


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(
        environment="test",
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'test.db'}",
        admin_api_key="test-admin-key",
        log_level="WARNING",
        telegram_enabled=False,
    )


@pytest_asyncio.fixture
async def database(settings: Settings) -> AsyncIterator[Database]:
    db = Database(settings)
    async with db.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield db
    await db.dispose()


class FakeToobit:
    base_url = "https://api.toobit.com"
    settings = Settings(environment="test", admin_api_key="test-admin-key")
    metrics = {"last_latency_ms": 1.0}

    async def close(self) -> None:
        return None


@pytest_asyncio.fixture
async def api_client(settings: Settings, database: Database) -> AsyncIterator[AsyncClient]:
    app = create_app(settings, database=database, toobit=FakeToobit())
    transport = ASGITransport(app=app)
    async with AsyncClient(
        transport=transport,
        base_url="http://test",
        headers={"X-API-Key": "test-admin-key"},
    ) as client:
        yield client
