"""Фоновые задачи: таймауты заданий, персональные напоминания, регулярные рассылки."""
from __future__ import annotations

import logging

from aiogram import Bot
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from . import services as S
from . import texts as T
from .db import Reminder, Task, utcnow
from .utils import broadcast_copy, h, send_safe

log = logging.getLogger(__name__)


async def check_submissions(bot: Bot, sessionmaker: async_sessionmaker) -> None:
    async with sessionmaker() as session:
        remind, expired = await S.expire_overdue(session)
        timeout = int(await S.get_num(session, "task_timeout_min")) or 60
        titles = {}
        for sub in remind + expired:
            if sub.task_id not in titles:
                task = await session.get(Task, sub.task_id)
                titles[sub.task_id] = task.title if task else ""
        await session.commit()
    for sub in remind:
        left = max(1, timeout - int((utcnow() - sub.started_at).total_seconds() // 60))
        await send_safe(bot, sub.user_id, T.REMIND_TASK.format(title=h(titles[sub.task_id]), left=left), sessionmaker=sessionmaker)
    for sub in expired:
        await send_safe(bot, sub.user_id, T.TASK_EXPIRED.format(title=h(titles[sub.task_id])), sessionmaker=sessionmaker)


async def run_reminders(bot: Bot, sessionmaker: async_sessionmaker) -> None:
    now_local = S.to_local(utcnow())
    hhmm, today = now_local.strftime("%H:%M"), now_local.date()
    async with sessionmaker() as session:
        rows = (await session.execute(select(Reminder).where(Reminder.is_active.is_(True)))).scalars().all()
        due = [
            r
            for r in rows
            if r.time <= hhmm
            and r.last_sent_on != today
            and (r.kind == "daily" or r.weekday == now_local.weekday())
        ]
        if not due:
            return
        for r in due:
            r.last_sent_on = today
        ids = await S.broadcast_targets(session)
        await session.commit()
    for r in due:
        ok, fail = await broadcast_copy(bot, sessionmaker, ids, text=r.text)
        log.info("reminder #%s sent: ok=%s fail=%s", r.id, ok, fail)


def setup_scheduler(bot: Bot, sessionmaker: async_sessionmaker) -> AsyncIOScheduler:
    sched = AsyncIOScheduler(timezone="UTC")
    kw = {"bot": bot, "sessionmaker": sessionmaker}
    sched.add_job(check_submissions, "interval", minutes=1, kwargs=kw, max_instances=1, coalesce=True)
    sched.add_job(run_reminders, "interval", minutes=1, kwargs=kw, max_instances=1, coalesce=True)
    return sched
