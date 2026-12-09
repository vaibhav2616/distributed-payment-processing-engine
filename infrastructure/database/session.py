from __future__ import annotations

import asyncio
from typing import Any, Callable

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from core.config import settings

# In production and standard development, keep echo=False to prevent terminal flood.
# Set LOG_LEVEL=DEBUG in .env to enable detailed SQL statement echoing.
engine = create_async_engine(
    settings.DATABASE_URL,
    echo=(settings.LOG_LEVEL.upper() == "DEBUG"),
    future=True,
)
async_session_maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

_app_stores: dict[str, Any] = {}


def get_app_store(db_path: str | None = None):
    """
    Return a process-wide LocalSqliteStore singleton keyed by database path.
    Used both as the zero-config offline fallback and for local persistence.
    """
    from infrastructure.database.sqlite_store import LocalSqliteStore

    resolved_path = db_path or settings.LOCAL_DB_PATH
    store = _app_stores.get(resolved_path)
    if store is None:
        store = LocalSqliteStore(db_path=resolved_path)
        _app_stores[resolved_path] = store
    return store


async def is_postgres_available(timeout_seconds: float = 1.5) -> bool:
    """
    Probe whether the configured PostgreSQL database is reachable.
    Returns False cleanly without raising if Postgres is offline.
    """
    try:
        async def _ping() -> None:
            async with engine.connect() as conn:
                await conn.execute(text("SELECT 1"))

        await asyncio.wait_for(_ping(), timeout=timeout_seconds)
        return True
    except Exception:
        return False


async def resolve_uow_factory() -> Callable[[], Any]:
    """
    Return SqlAlchemyUnitOfWork when PostgreSQL is reachable, otherwise fall back
    to a SqliteUnitOfWork factory backed by LocalSqliteStore.
    """
    if await is_postgres_available():
        from application.uow import SqlAlchemyUnitOfWork

        return SqlAlchemyUnitOfWork

    from infrastructure.database.sqlite_store import SqliteUnitOfWork

    store = get_app_store()
    await store.ensure_initialized()
    return lambda: SqliteUnitOfWork(store)
