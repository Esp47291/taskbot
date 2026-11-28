from __future__ import annotations

import time
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware, Bot
from aiogram.types import CallbackQuery, Message, TelegramObject, Update
from sqlalchemy.ext.asyncio import async_sessionmaker

from . import keyboards as kb
from . import services as S
from . import texts as T
from .config import settings


class DbSessionMiddleware(BaseMiddleware):
    """Одна сессия БД на апдейт; коммит после хендлера, откат при ошибке."""

    def __init__(self, sessionmaker: async_sessionmaker):
        self.sessionmaker = sessionmaker

    async def __call__(self, handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]], event: TelegramObject, data: dict[str, Any]) -> Any:
        async with self.sessionmaker() as session:
            data["session"] = session
            try:
                result = await handler(event, data)
                await session.commit()
                return result
            except Exception:
                await session.rollback()
                raise


class UserMiddleware(BaseMiddleware):
    """Регистрирует пользователя (с рефералом из /start), проверяет бан, кладёт роли в data."""

    async def __call__(self, handler, event: TelegramObject, data: dict[str, Any]) -> Any:
        tg_user = data.get("event_from_user")
        if tg_user is None or tg_user.is_bot:
            return await handler(event, data)
        update = event
        session = data["session"]
        # Висит на уровне Update: достаём само сообщение / колбэк
        if isinstance(event, Update):
            event = event.message or event.callback_query or event
        ref_arg = None
        if isinstance(event, Message) and event.text and event.text.startswith("/start"):
            parts = event.text.split(maxsplit=1)
            ref_arg = parts[1] if len(parts) > 1 else None
        user, created = await S.get_or_create_user(
            session, tg_user.id, tg_user.username, tg_user.full_name, ref_arg, settings.admin_ids
        )
        data["user"] = user
        data["is_new_user"] = created
        data["is_admin"] = S.is_admin(user, settings.admin_ids)
        data["is_staff"] = S.is_staff(user, settings.admin_ids)
        if user.is_banned and not data["is_staff"]:
            if isinstance(event, Message):
                await event.answer(T.BANNED)
            elif isinstance(event, CallbackQuery):
                await event.answer(T.BANNED, show_alert=True)
            return None
        return await handler(update, data)


_sub_cache: dict[int, float] = {}
SUB_CACHE_SEC = 600


async def is_subscribed(bot: Bot, session, user_id: int) -> bool:
    channel = (await S.get_setting(session, "channel")).strip()
    if not channel:
        return True
    if _sub_cache.get(user_id, 0) > time.monotonic():
        return True
    try:
        member = await bot.get_chat_member(channel, user_id)
    except Exception:
        # Бот не админ в канале или канал указан неверно: не блокируем пользователей
        return True
    ok = member.status in ("member", "administrator", "creator") or (
        member.status == "restricted" and getattr(member, "is_member", False)
    )
    if ok:
        _sub_cache[user_id] = time.monotonic() + SUB_CACHE_SEC
    return ok


async def subscribe_link(session) -> str:
    link = (await S.get_setting(session, "channel_link")).strip()
    channel = (await S.get_setting(session, "channel")).strip()
    if not link and channel.startswith("@"):
        link = f"https://t.me/{channel[1:]}"
    return link


class SubscriptionMiddleware(BaseMiddleware):
    """Вешается на роутер с заданиями/кабинетом: без подписки дальше не пускает."""

    async def __call__(self, handler, event: TelegramObject, data: dict[str, Any]) -> Any:
        user = data.get("user")
        if user is None or data.get("is_staff"):
            return await handler(event, data)
        bot: Bot = data["bot"]
        session = data["session"]
        if await is_subscribed(bot, session, user.id):
            return await handler(event, data)
        markup = kb.subscribe(await subscribe_link(session))
        if isinstance(event, Message):
            await event.answer(T.SUBSCRIBE, reply_markup=markup)
        elif isinstance(event, CallbackQuery):
            await event.answer()
            await event.message.answer(T.SUBSCRIBE, reply_markup=markup)
        return None
