from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from titan.core.config import Settings


class Database:
    def __init__(
        self,
        settings: Settings,
        *,
        pool_size: int | None = None,
        max_overflow: int | None = None,
        application_name: str = "titan-worker",
    ):
        options: dict[str, object] = {"echo": settings.database_echo, "pool_pre_ping": True}
        if settings.is_sqlite:
            options["connect_args"] = {"timeout": 30}
        else:
            options["pool_size"] = pool_size if pool_size is not None else settings.db_pool_size
            options["max_overflow"] = max_overflow if max_overflow is not None else settings.db_max_overflow
            options["pool_timeout"] = settings.db_pool_timeout
            options["pool_recycle"] = settings.db_pool_recycle
            # Connection-level safety rails apply immediately on new connections (no PG restart):
            # - statement_timeout: 120s ceiling for hot-path queries (retention uses bounded batches)
            # - lock_timeout: 5s so DDL/row contention never piles up
            # - idle_in_transaction_session_timeout: 15s defense-in-depth against leaked tx
            # - jit=off: sub-second OLTP queries pay JIT compilation cost on PG17 defaults
            options["connect_args"] = {
                "command_timeout": 150,
                "server_settings": {
                    "application_name": application_name,
                    "statement_timeout": "120000",
                    "lock_timeout": "5000",
                    "idle_in_transaction_session_timeout": "15000",
                    "jit": "off",
                },
            }
        self.engine: AsyncEngine = create_async_engine(settings.database_url, **options)
        self.session_factory = async_sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        async with self.session_factory() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    async def dispose(self) -> None:
        await self.engine.dispose()
