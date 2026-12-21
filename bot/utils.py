from __future__ import annotations

import asyncio
import logging
from html import escape

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import InlineKeyboardMarkup
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from .config import settings
from .db import User

log = logging.getLogger(__name__)

h = escape  # короткий алиас для экранирования пользовательского текста в HTML


async def send_safe(bot: Bot, chat_id: int, text: str, reply_markup: InlineKeyboardMarkup | None = None, sessionmaker: async_sessionmaker | None = None) -> bool:
    """Отправка одному пользователю. Если он заблокировал бота, помечаем это в БД."""
    try:
        await bot.send_message(chat_id, text, reply_markup=reply_markup)
        return True
    except TelegramRetryAfter as e:
        await asyncio.sleep(e.retry_after)
        return await send_safe(bot, chat_id, text, reply_markup, sessionmaker)
    except TelegramForbiddenError:
        if sessionmaker:
            async with sessionmaker() as s:
                await s.execute(update(User).where(User.id == chat_id).values(bot_blocked=True))
                await s.commit()
        return False
    except TelegramBadRequest as e:
        log.warning("send to %s failed: %s", chat_id, e)
        return False


async def staff_recipients(session: AsyncSession, admins_only: bool) -> list[int]:
    if settings.STAFF_CHAT_ID:
        return [settings.STAFF_CHAT_ID]
    roles = ("admin",) if admins_only else ("admin", "manager")
    ids = set(settings.admin_ids)
    ids.update((await session.execute(select(User.id).where(User.role.in_(roles)))).scalars())
    return sorted(ids)


async def notify_staff(
    bot: Bot,
    session: AsyncSession,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    photo: str | None = None,
    admins_only: bool = False,
) -> None:
    for chat_id in await staff_recipients(session, admins_only):
        try:
            if photo:
                await bot.send_photo(chat_id, photo, caption=text[:1024], reply_markup=reply_markup)
            else:
                await bot.send_message(chat_id, text, reply_markup=reply_markup)
        except Exception as e:  # noqa: BLE001
            log.warning("staff notify to %s failed: %s", chat_id, e)


async def broadcast_copy(
    bot: Bot,
    sessionmaker: async_sessionmaker,
    user_ids: list[int],
    from_chat_id: int | None = None,
    message_id: int | None = None,
    text: str | None = None,
) -> tuple[int, int]:
    """Рассылка копией сообщения или текстом, ~25 сообщений в секунду. Возвращает (доставлено, нет)."""
    ok = fail = 0
    for uid in user_ids:
        try:
            if message_id is not None:
                await bot.copy_message(uid, from_chat_id, message_id)
            else:
                await bot.send_message(uid, text)
            ok += 1
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after)
            try:
                if message_id is not None:
                    await bot.copy_message(uid, from_chat_id, message_id)
                else:
                    await bot.send_message(uid, text)
                ok += 1
            except Exception:  # noqa: BLE001
                fail += 1
        except TelegramForbiddenError:
            fail += 1
            async with sessionmaker() as s:
                await s.execute(update(User).where(User.id == uid).values(bot_blocked=True))
                await s.commit()
        except Exception:  # noqa: BLE001
            fail += 1
        await asyncio.sleep(0.04)
    return ok, fail


def user_label(user: User) -> str:
    # имя — ссылка на профиль по ID (работает и без юзернейма, если человек не закрыл это в приватности);
    # ID моноширинным — копируется нажатием, по нему же исполнителя находят в «Чатах» → «Написать исполнителю»
    name = f'<a href="tg://user?id={user.id}">{h(user.full_name or "без имени")}</a>'
    un = f" @{h(user.username)}" if user.username else " · без юзернейма"
    return f"{name}{un} · ID <code>{user.id}</code>"
