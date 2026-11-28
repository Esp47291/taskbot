import os

from bot.db import Base, init_db, make_engine

# По умолчанию SQLite в памяти; для PostgreSQL:
# TEST_DATABASE_URL=postgresql+asyncpg://user:pass@host:5432/db pytest -q
DB_URL = os.getenv("TEST_DATABASE_URL", "sqlite+aiosqlite:///:memory:")


async def fresh_engine():
    engine = make_engine(DB_URL)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await init_db(engine)
    return engine
