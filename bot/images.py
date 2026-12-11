"""Пересборка фото из чатов и обращений: до 1600 px по длинной стороне, JPEG. Наружу уходит только то, что нарисовал Pillow."""
from __future__ import annotations

import io

PHOTO_MAX_SIDE = 1600


def make_photo(raw: bytes) -> bytes:
    """ValueError — битый файл или не картинка."""
    from PIL import Image, ImageOps
    try:
        with Image.open(io.BytesIO(raw)) as im:
            if im.format not in ("PNG", "JPEG", "WEBP", "GIF", "HEIF", "MPO"):
                raise ValueError("bad_image")
            im.seek(0)
            im = ImageOps.exif_transpose(im).convert("RGB")
            im.thumbnail((PHOTO_MAX_SIDE, PHOTO_MAX_SIDE), Image.LANCZOS)
            out = io.BytesIO()
            im.save(out, "JPEG", quality=84, progressive=True)
            return out.getvalue()
    except ValueError:
        raise
    except Exception as e:  # noqa: BLE001
        raise ValueError("bad_image") from e


def _dir() -> str:
    from .config import settings
    return settings.ATTACH_DIR


def _write(rel: str, data: bytes) -> None:
    import os
    full = os.path.join(_dir(), rel)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    tmp = full + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, full)


async def store_photo(session, raw: bytes, owner_id: int) -> int:
    """Сохранить фото файлом (не в базу — копии базы остаются лёгкими), вернуть id вложения."""
    import asyncio

    from .db import Attachment, utcnow
    data = await asyncio.to_thread(make_photo, raw)
    a = Attachment(owner_id=owner_id)
    session.add(a)
    await session.flush()
    rel = f"{utcnow():%Y-%m}/{a.id}.jpg"
    try:
        await asyncio.to_thread(_write, rel, data)
        a.path = rel
    except OSError:  # нет места/прав — не теряем фото, кладём в базу
        a.data = data
    await session.flush()
    return a.id


async def read_photo(a) -> bytes | None:
    """Байты вложения: из файла, у старых — из базы. None — файл уже удалён."""
    import asyncio
    import os
    if a.path:
        full = os.path.join(_dir(), a.path)
        try:
            return await asyncio.to_thread(lambda: open(full, "rb").read())
        except OSError:
            return None
    return a.data


async def migrate_to_files(session, limit: int = 300) -> int:
    """Старые фото из базы — в файлы (порциями, чтобы не нагружать сервер)."""
    import asyncio

    from sqlalchemy import select

    from .db import Attachment
    rows = (await session.execute(select(Attachment).where(Attachment.path.is_(None), Attachment.data.is_not(None))
                                  .limit(limit))).scalars().all()
    for a in rows:
        rel = f"{a.created_at:%Y-%m}/{a.id}.jpg"
        try:
            await asyncio.to_thread(_write, rel, a.data)
        except OSError:
            break
        a.path, a.data = rel, None
    await session.flush()
    return len(rows)


async def cleanup(session, keep_days: int) -> int:
    """Удалить фото старше keep_days: файл и запись. Сообщения остаются, вместо фото — «фото удалено»."""
    import asyncio
    import os
    from datetime import timedelta

    from sqlalchemy import select

    from .db import Attachment, utcnow
    border = utcnow() - timedelta(days=max(1, keep_days))
    rows = (await session.execute(select(Attachment).where(Attachment.created_at < border).limit(2000))).scalars().all()
    for a in rows:
        if a.path:
            try:
                await asyncio.to_thread(os.remove, os.path.join(_dir(), a.path))
            except OSError:
                pass
        await session.delete(a)
    await session.flush()
    return len(rows)
