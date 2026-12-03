from __future__ import annotations

import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.types import BotCommand, MenuButtonWebApp, WebAppInfo

from . import services as S
from .config import settings
from .db import init_db, make_engine, make_sessionmaker
from .handlers import admin, admin_tasks, common, messages, tasks, user
from .middlewares import DbSessionMiddleware, SubscriptionMiddleware, UserMiddleware
from .scheduler import setup_scheduler
from .webapp import start_webapp


def build_dispatcher(sessionmaker) -> Dispatcher:
    dp = Dispatcher(sessionmaker=sessionmaker)
    # outer-middleware срабатывают до фильтров: фильтрам ролей нужны user / is_staff
    dp.update.outer_middleware(DbSessionMiddleware(sessionmaker))
    dp.update.outer_middleware(UserMiddleware())

    for r in (user.router, tasks.router):
        r.message.middleware(SubscriptionMiddleware())
        r.callback_query.middleware(SubscriptionMiddleware())

    # Порядок важен: админские формы раньше, чем «ловушка» скриншотов в tasks
    dp.include_routers(common.router, messages.router, admin_tasks.router, admin.router, user.router, tasks.router)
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
    if settings.WEBAPP_URL:
        await bot.set_chat_menu_button(
            menu_button=MenuButtonWebApp(text="Открыть", web_app=WebAppInfo(url=settings.WEBAPP_URL))
        )
    try:
        S.BOT_USERNAME = (await bot.get_me()).username or ""
        async with sessionmaker() as session:  # один раз: черновик «ролик в TikTok» в админку
            if await S.seed_promo_task(session, min(settings.admin_ids, default=None)):
                await session.commit()
    except Exception:  # noqa: BLE001 — не мешаем запуску бота
        logging.getLogger(__name__).exception("promo seed failed")
    dp = build_dispatcher(sessionmaker)
    sched = setup_scheduler(bot, sessionmaker)
    sched.start()
    web_runner = await start_webapp(bot, sessionmaker)
    try:
        await bot.delete_webhook(drop_pending_updates=False)
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        sched.shutdown(wait=False)
        await web_runner.cleanup()
        await bot.session.close()
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
