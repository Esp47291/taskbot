from __future__ import annotations

import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.types import BotCommand

from .config import settings
from .db import init_db, make_engine, make_sessionmaker
from .handlers import admin, admin_tasks, common, tasks, user
from .middlewares import DbSessionMiddleware, SubscriptionMiddleware, UserMiddleware
from .scheduler import setup_scheduler


def build_dispatcher(sessionmaker) -> Dispatcher:
    dp = Dispatcher(sessionmaker=sessionmaker)
    # outer-middleware срабатывают до фильтров: фильтрам ролей нужны user / is_staff
    dp.update.outer_middleware(DbSessionMiddleware(sessionmaker))
    dp.update.outer_middleware(UserMiddleware())

    for r in (user.router, tasks.router):
        r.message.middleware(SubscriptionMiddleware())
        r.callback_query.middleware(SubscriptionMiddleware())

    # Порядок важен: админские формы раньше, чем «ловушка» скриншотов в tasks
    dp.include_routers(common.router, admin_tasks.router, admin.router, user.router, tasks.router)
    return dp


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    engine = make_engine(settings.DATABASE_URL)
    await init_db(engine)
    sessionmaker = make_sessionmaker(engine)

    bot = Bot(settings.BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    await bot.set_my_commands(
        [
            BotCommand(command="start", description="Запуск бота"),
            BotCommand(command="menu", description="Главное меню"),
            BotCommand(command="help", description="Помощь"),
        ]
    )
    dp = build_dispatcher(sessionmaker)
    sched = setup_scheduler(bot, sessionmaker)
    sched.start()
    try:
        await bot.delete_webhook(drop_pending_updates=False)
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        sched.shutdown(wait=False)
        await bot.session.close()
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
