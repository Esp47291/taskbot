import os
import tempfile

os.environ.setdefault("BOT_TOKEN", "123456:TEST")
from bot.config import settings  # noqa: E402
from bot.db import Base, init_db, make_engine  # noqa: E402

# фото из чатов в тестах — во временную папку
settings.ATTACH_DIR = tempfile.mkdtemp(prefix="taskbot-att-")
settings.BACKUP_DIR = tempfile.mkdtemp(prefix="taskbot-bak-")

# По умолчанию SQLite в памяти; для PostgreSQL:
# TEST_DATABASE_URL=postgresql+asyncpg://user:pass@host:5432/db pytest -q
DB_URL = os.getenv("TEST_DATABASE_URL", "sqlite+aiosqlite:///:memory:")


async def fresh_engine(no_bonus: bool = True):
    engine = make_engine(DB_URL)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await init_db(engine)
    if no_bonus:
        # большинство тестов считают балансы без приветственного бонуса
        from bot import services as S
        from bot.db import make_sessionmaker

        async with make_sessionmaker(engine)() as s:
            await S.set_setting(s, "welcome_bonus", "0")
            await s.commit()
    return engine
