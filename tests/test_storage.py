"""Фото из чатов — файлами, старые переносятся из базы и удаляются через 90 дней; ночная копия базы уходит в Telegram."""
from __future__ import annotations

import gzip
import io
import os
from datetime import timedelta

os.environ.setdefault("BOT_TOKEN", "123456:TEST")
from aiogram import Bot  # noqa: E402

from bot import images as IMG  # noqa: E402
from bot import scheduler as SCH  # noqa: E402
from bot import services as S  # noqa: E402
from bot.config import settings  # noqa: E402
from bot.db import Attachment, make_sessionmaker, utcnow  # noqa: E402
from conftest import fresh_engine  # noqa: E402
from test_flow import FakeSession  # noqa: E402

TOKEN = "123456:TEST"


def _png() -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (300, 200), (10, 120, 200)).save(buf, "PNG")
    return buf.getvalue()


async def test_attachments_on_disk_migrate_and_cleanup():
    engine = await fresh_engine()
    sm = make_sessionmaker(engine)
    try:
        async with sm() as s:
            aid = await IMG.store_photo(s, _png(), 1)
            a = await s.get(Attachment, aid)
            assert a.path and a.data is None and os.path.exists(os.path.join(settings.ATTACH_DIR, a.path))
            assert (await IMG.read_photo(a))[:2] == b"\xff\xd8"  # JPEG
            # старая запись с байтами в базе → переносится в файл
            old = Attachment(data=IMG.make_photo(_png()), owner_id=1, created_at=utcnow() - timedelta(days=100))
            s.add(old)
            await s.flush()
            assert await IMG.migrate_to_files(s) == 1
            assert old.path and old.data is None and await IMG.read_photo(old)
            await s.commit()
        async with sm() as s:
            assert await IMG.cleanup(s, 90) == 1  # удалена только старая
            await s.commit()
            assert await s.get(Attachment, old.id) is None and await s.get(Attachment, aid)
            assert not os.path.exists(os.path.join(settings.ATTACH_DIR, old.path))
    finally:
        await engine.dispose()


async def test_backup_sent_to_telegram_once():
    settings.ADMIN_IDS = "1"
    engine = await fresh_engine()
    sm = make_sessionmaker(engine)
    tg = FakeSession()
    bot = Bot(TOKEN, session=tg)
    try:
        for name in ("taskbot-2026-12-10.sql.gz", "taskbot-2026-12-11.sql.gz"):
            with open(os.path.join(settings.BACKUP_DIR, name), "wb") as f:
                f.write(gzip.compress(b"-- dump"))
        await SCH.send_backup(bot, sm)
        await SCH.send_backup(bot, sm)  # тот же файл второй раз не шлём
        docs = [m for m in tg.calls if type(m).__name__ == "SendDocument"]
        assert len(docs) == 1 and docs[0].chat_id == 1 and "2026-12-11" in docs[0].caption
        async with sm() as s:
            await S.set_setting(s, "backup_to_telegram", "0")
            await s.commit()
        with open(os.path.join(settings.BACKUP_DIR, "taskbot-2026-12-12.sql.gz"), "wb") as f:
            f.write(gzip.compress(b"-- dump"))
        await SCH.send_backup(bot, sm)  # выключено в настройках
        assert len([m for m in tg.calls if type(m).__name__ == "SendDocument"]) == 1
    finally:
        await engine.dispose()
