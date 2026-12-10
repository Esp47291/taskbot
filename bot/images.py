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


async def store_photo(session, raw: bytes, owner_id: int) -> int:
    """Сохранить фото во вложения, вернуть id."""
    import asyncio

    from .db import Attachment
    data = await asyncio.to_thread(make_photo, raw)
    a = Attachment(data=data, owner_id=owner_id)
    session.add(a)
    await session.flush()
    return a.id
