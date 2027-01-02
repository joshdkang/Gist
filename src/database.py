import uuid
from collections.abc import AsyncIterator
from typing import Any

from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase
from config import settings

# Supabase's transaction pooler (port 6543) hands each transaction to any server connection, so a
# statement prepared on one connection may be missing on the next; the session pooler (5432) and a
# direct connection keep one server connection per client.
TRANSACTION_POOLER_PORT = ":6543/"


def connect_args(database_url: str) -> dict[str, Any]:
    arguments: dict[str, Any] = {
        # date_trunc on a timestamptz cuts in the session's time zone, so the trends, the period
        # filter and the comparison need it fixed rather than taken from the database's default.
        "server_settings": {"timezone": "UTC"},
    }
    if TRANSACTION_POOLER_PORT in database_url:
        # asyncpg and SQLAlchemy's asyncpg dialect each cache prepared statements per connection;
        # through the transaction pooler, turn both caches off and give each statement a unique
        # name so two never clash (SQLAlchemy's "Prepared Statement Name with PGBouncer").
        arguments["statement_cache_size"] = 0
        arguments["prepared_statement_cache_size"] = 0
        arguments["prepared_statement_name_func"] = lambda: f"__asyncpg_{uuid.uuid4()}__"
    return arguments


class Base(DeclarativeBase):
    pass

engine = create_async_engine(
    settings.database_url,
    echo=False,
    pool_size=10,
    # Test a pooled connection before using it, so one the database or a proxy has dropped is
    # replaced instead of failing the request.
    pool_pre_ping=True,
    connect_args=connect_args(settings.database_url),
)
async_session_maker = async_sessionmaker(engine, expire_on_commit=False)

async def get_db() -> AsyncIterator[AsyncSession]:
    """One session per request: FastAPI runs this up to `yield`, hands the session to the endpoint,
    and resumes it after the response so the session is closed."""
    async with async_session_maker() as session:
        yield session
