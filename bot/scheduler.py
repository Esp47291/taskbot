"""Фоновые задачи: таймауты заданий, персональные напоминания, регулярные рассылки."""
from __future__ import annotations

import logging

from aiogram import Bot
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from . import digest as D
from . import keyboards as kb
from . import notify
from . import services as S
from . import texts as T
from .config import settings
from .db import Reminder, Task, User, Withdrawal, utcnow
from .utils import broadcast_copy, h, notify_staff, send_safe, user_label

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


async def check_reviews(bot: Bot, sessionmaker: async_sessionmaker) -> None:
    """Зависшие проверки: напоминание менеджеру → сигнал админу → автопринятие."""
    async with sessionmaker() as session:
        stale = await S.stale_reviews(session)
        if not (stale["remind"] or stale["escalate"] or stale["auto"]):
            await session.commit()
            return
        days_of = stale["days"]  # у каждого задания свой срок проверки
        auto_on = await S.get_num(session, "auto_approve") > 0
        approved = []
        for sub in stale["auto"]:
            res = await S.approve_submission(session, sub.id, 0)
            if res.ok:
                approved.append(res)
        await session.commit()
        btn = notify.webapp_button("📋 Открыть проверку", "staff/reviews")
        markup = notify._kb([btn]) if btn else None
        for sub in stale["remind"] + stale["escalate"]:
            task = await session.get(Task, sub.task_id)
            worker = await session.get(User, sub.user_id)
            owner = await session.get(User, task.created_by) if task and task.created_by else None
            hours = int((utcnow() - (sub.submitted_at or sub.started_at)).total_seconds() // 3600)
            days = days_of.get(sub.id, 3)
            if sub in stale["remind"]:
                text = T.REVIEW_REMIND.format(hours=hours, title=h(task.title), worker=user_label(worker), days=f"{days:g}")
                if owner and owner.role == "manager" and not owner.is_banned:
                    await send_safe(bot, owner.id, text, reply_markup=markup, sessionmaker=sessionmaker)
                else:
                    await notify_staff(bot, session, text, markup, admins_only=True)
            else:
                left = max(1, int(days * 24 - hours))
                auto = T.REVIEW_AUTO_NOTE.format(left=left) if auto_on else T.REVIEW_AUTO_OFF
                text = T.REVIEW_ESCALATE.format(title=h(task.title), worker=user_label(worker),
                                                manager=user_label(owner) if owner else "—", hours=hours, auto=auto)
                await notify_staff(bot, session, text, markup, admins_only=True)
        for res in approved:
            await notify.review_result(bot, session, sessionmaker, res, approved=True)
            task = await session.get(Task, res.submission.task_id)
            worker = await session.get(User, res.submission.user_id)
            text = T.AUTO_APPROVED_STAFF.format(title=h(task.title), worker=user_label(worker),
                                                days=days_of.get(res.submission.id, 3))
            owner = await session.get(User, task.created_by) if task.created_by else None
            if owner and owner.role == "manager":
                await send_safe(bot, owner.id, text, sessionmaker=sessionmaker)
            await notify_staff(bot, session, text, admins_only=True)


async def check_payouts(bot: Bot, sessionmaker: async_sessionmaker) -> None:
    """Менеджер не перевёл исполнителю свою часть вывода в срок: напомнить ему и сказать админу (один раз)."""
    async with sessionmaker() as session:
        late = await S.overdue_parts(session)
        for p in late:
            p.escalated = True
        await session.commit()
        btn = notify.webapp_button("📱 Выводы", "staff/payouts")
        for p in late:
            w = await session.get(Withdrawal, p.withdrawal_id)
            worker = await session.get(User, w.user_id)
            manager = await session.get(User, p.payer_id)
            due = f"{S.to_local(p.due_at):%d.%m %H:%M}"
            await send_safe(bot, p.payer_id, T.MGR_PAYOUT_LATE.format(id=w.id, worker=h(worker.full_name or "—"),
                                                                       amount=S.fmt_money(p.amount)),
                            reply_markup=notify._kb([kb.ib("✅ Выплатил", f"mp:pay:{p.id}")]), sessionmaker=sessionmaker)
            await notify_staff(bot, session, T.MGR_PAYOUT_LATE_ADMIN.format(
                manager=user_label(manager) if manager else "—", amount=S.fmt_money(p.amount),
                worker=user_label(worker), id=w.id, due=due),
                notify._kb([kb.ib("✅ Выплатил сам", f"mp:pay:{p.id}")], [btn] if btn else []), admins_only=True)


async def send_digest(bot: Bot, sessionmaker: async_sessionmaker) -> None:
    """Раз в день в digest_hour по местному времени. Каждому — только если есть о чём."""
    now_local = S.to_local(utcnow())
    async with sessionmaker() as session:
        hour = int(await S.get_num(session, "digest_hour"))
        today = now_local.date().isoformat()
        if hour < 0 or now_local.hour != hour or await S.get_setting(session, "digest_sent_on") == today:
            return
        await S.set_setting(session, "digest_sent_on", today)
        await session.commit()
        btn = notify.webapp_button("📊 Открыть панель", "staff")
        markup = notify._kb([btn]) if btn else None
        managers = (await session.execute(
            select(User).where(User.role == "manager", User.is_banned.is_(False)))).scalars().all()
        for m in managers:
            if m.id in settings.admin_ids:
                continue
            text = await D.manager_digest(session, m)
            if text:
                await send_safe(bot, m.id, text, reply_markup=markup, sessionmaker=sessionmaker)
        text = await D.admin_digest(session)
        if text:
            for uid in settings.admin_ids:
                await send_safe(bot, uid, text, reply_markup=markup, sessionmaker=sessionmaker)
    log.info("daily digest sent")


async def announce_new_tasks(bot: Bot, sessionmaker: async_sessionmaker) -> None:
    """Оповещения о новых заданиях: раз в 10 минут, только в разрешённые часы, каждому не чаще раза в N часов."""
    async with sessionmaker() as session:
        if not await S.new_tasks_window_open(session):  # выключено, «вручную» или ночь
            return
    await notify.announce_new_tasks(bot, sessionmaker)


def setup_scheduler(bot: Bot, sessionmaker: async_sessionmaker) -> AsyncIOScheduler:
    sched = AsyncIOScheduler(timezone="UTC")
    kw = {"bot": bot, "sessionmaker": sessionmaker}
    sched.add_job(check_submissions, "interval", minutes=1, kwargs=kw, max_instances=1, coalesce=True)
    sched.add_job(run_reminders, "interval", minutes=1, kwargs=kw, max_instances=1, coalesce=True)
    sched.add_job(check_reviews, "interval", minutes=30, kwargs=kw, max_instances=1, coalesce=True)
    sched.add_job(check_payouts, "interval", minutes=30, kwargs=kw, max_instances=1, coalesce=True)
    sched.add_job(send_digest, "interval", minutes=10, kwargs=kw, max_instances=1, coalesce=True)
    sched.add_job(announce_new_tasks, "interval", minutes=10, kwargs=kw, max_instances=1, coalesce=True)
    return sched
