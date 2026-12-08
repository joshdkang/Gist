from collections.abc import AsyncIterator

from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase
from config import settings

class Base(DeclarativeBase):
    pass

engine = create_async_engine(settings.database_url, echo=False, pool_size=10)
async_session_maker = async_sessionmaker(engine, expire_on_commit=False)

async def get_db() -> AsyncIterator[AsyncSession]:
    """One session per request: FastAPI runs this up to `yield`, hands the session to the endpoint,
    and resumes it after the response so the session is closed."""
    async with async_session_maker() as session:
        yield session