"""Фоновые задачи: таймауты заданий, персональные напоминания, регулярные рассылки."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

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
from .db import Reminder, Submission, Task, User, Withdrawal, utcnow
from .utils import broadcast_copy, h, notify_staff, send_safe, user_label

log = logging.getLogger(__name__)


async def check_submissions(bot: Bot, sessionmaker: async_sessionmaker) -> None:
    async with sessionmaker() as session:
        remind, expired = await S.expire_overdue(session)
        titles, timeouts = {}, {}
        for sub in remind + expired:
            if sub.task_id not in titles:
                task = await session.get(Task, sub.task_id)
                titles[sub.task_id] = task.title if task else ""
                timeouts[sub.task_id] = await S.timeout_for(session, task)  # свой таймер задания или общий
        await session.commit()
    for sub in remind:
        left = max(1, timeouts[sub.task_id] - int((utcnow() - S.started_clock(sub)).total_seconds() // 60))
        await send_safe(bot, sub.user_id, T.REMIND_TASK.format(title=h(titles[sub.task_id]), left=left), sessionmaker=sessionmaker)
    for sub in expired:
        await send_safe(bot, sub.user_id, T.TASK_EXPIRED.format(title=h(titles[sub.task_id])), sessionmaker=sessionmaker)


GATE_REMIND_MIN = 30


async def check_gates(bot: Bot, sessionmaker: async_sessionmaker) -> None:
    """Этап ждёт проверки дольше получаса — один раз напоминаем менеджеру: исполнитель стоит."""
    async with sessionmaker() as session:
        due = [s for s in await S.gates_waiting(session)
               if not s.gate_reminded and s.gate_at and utcnow() - s.gate_at >= timedelta(minutes=GATE_REMIND_MIN)]
        for sub in due:
            sub.gate_reminded = True
        await session.commit()
        for sub in due:
            task, user = await session.get(Task, sub.task_id), await session.get(User, sub.user_id)
            if task and user:
                await notify.step_check(bot, session, sub, task, user, sessionmaker, remind=True)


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
    """Зависшие проверки: напоминание менеджеру; срок вышел — админу вопрос с кнопками (или автопринятие, если включено)."""
    async with sessionmaker() as session:
        stale = await S.stale_reviews(session)
        if not (stale["remind"] or stale["decide"] or stale["auto"]):
            await session.commit()
            return
        days_of = stale["days"]  # у каждого задания свой срок проверки
        approved = []
        for sub in stale["auto"]:
            res = await S.approve_submission(session, sub.id, 0)
            if res.ok:
                approved.append(res)
        await session.commit()
        btn = notify.webapp_button("📋 Открыть проверку", "staff/reviews")
        markup = notify._kb([btn]) if btn else None
        for sub in stale["remind"]:
            task = await session.get(Task, sub.task_id)
            worker = await session.get(User, sub.user_id)
            owner = await session.get(User, task.created_by) if task and task.created_by else None
            if not (owner and owner.role == "manager" and not owner.is_banned):
                continue  # по своим заданиям админ получит только вопрос, когда выйдет срок
            hours = int((utcnow() - (sub.submitted_at or sub.started_at)).total_seconds() // 3600)
            text = T.REVIEW_REMIND.format(hours=hours, title=h(task.title), worker=user_label(worker),
                                          days=f"{days_of.get(sub.id, 3):g}")
            await send_safe(bot, owner.id, text, reply_markup=markup, sessionmaker=sessionmaker)
        for sub in stale["decide"]:
            text, kb_ = await notify.overdue_review(session, sub, days_of.get(sub.id, 3))
            await notify_staff(bot, session, text, kb_, admins_only=True)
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


BACKUP_TG_LIMIT = 49 * 1024 * 1024  # бот может отправить файл до 50 МБ


async def check_holds(bot: Bot, sessionmaker: async_sessionmaker) -> None:
    """Удержание: срок вышел — просим исполнителя свежий скрин (и, если в задании заполнена автопроверка,
    агент сам ищет отзыв на Яндекс Картах); молчит 2 дня — решение за менеджером."""
    async with sessionmaker() as session:
        from . import reviewcheck as RC
        due, silent = await S.due_holds(session)
        for sub in due:
            await RC.hold_check_now(session, sub)
            sub.hold_status = "confirm"
        for sub in silent:
            sub.hold_status = "check"
            sub.hold_note = sub.hold_note or "Исполнитель не прислал скрин"
        await session.commit()
        for sub in due:
            await notify.hold_ask(bot, session, sessionmaker, sub)
        for sub in silent:
            await notify.hold_check(bot, session, sub)


async def texts_out(bot: Bot, sessionmaker: async_sessionmaker) -> None:
    """Пул текстов отзыва кончился, а задание ещё нужно — один раз пишем менеджеру, чтобы добавил тексты."""
    async with sessionmaker() as session:
        tasks = (await session.execute(select(Task).where(Task.status == "active", Task.ac_texts != ""))).scalars().all()
        out = []
        for t in tasks:
            pool = S.text_pool(t)
            if not pool:
                continue
            key = f"texts_out_{t.id}"
            st = await S.texts_state(session, t)
            need_more = not t.total_limit or await S.taken_count(session, t) < t.total_limit
            mark = await S.get_setting(session, key)
            if st["free"] == 0 and need_more:
                if mark != str(len(pool)):
                    await S.set_setting(session, key, str(len(pool)))
                    out.append(t)
            elif mark:
                await S.set_setting(session, key, "")
        await session.commit()
        for t in out:
            await notify.texts_out(bot, session, t)


async def announce_autocheck(bot: Bot, sessionmaker: async_sessionmaker) -> None:
    """Один раз: рассказать менеджерам про поля автопроверки в задании."""
    async with sessionmaker() as session:
        if await S.get_setting(session, "ann_autocheck"):
            return
        await S.set_setting(session, "ann_autocheck", "1")
        await session.commit()
        ids = (await session.execute(select(User.id).where(User.role == "manager", User.is_banned.is_(False)))).scalars().all()
    for uid in ids:
        await send_safe(bot, uid, T.AUTOCHECK_ANNOUNCE, sessionmaker=sessionmaker)


async def ensure_training(bot: Bot, sessionmaker: async_sessionmaker) -> None:
    async with sessionmaker() as session:
        if await S.ensure_training_task(session):
            log.info("training task created")
        await session.commit()


async def award_contest(bot: Bot, sessionmaker: async_sessionmaker) -> None:
    """Понедельник: приз конкурса приглашений за прошлую неделю."""
    from . import contest as C
    async with sessionmaker() as session:
        res = await C.award(session)
        await session.commit()
    if res:
        await send_safe(bot, res["user_id"], T.CONTEST_WIN.format(prize=S.fmt_money(res["prize"]), count=res["count"]))
        async with sessionmaker() as session:
            u = await session.get(User, res["user_id"])
            await notify_staff(bot, session, T.CONTEST_ADMIN.format(who=user_label(u), count=res["count"],
                                                                    prize=S.fmt_money(res["prize"])), admins_only=True)


async def send_backup(bot: Bot, sessionmaker: async_sessionmaker) -> None:
    """Свежую ночную копию базы — в Telegram (раз в день), чтобы она была не только на сервере."""
    import glob
    import os

    from aiogram.types import FSInputFile
    files = sorted(glob.glob(os.path.join(settings.BACKUP_DIR, "taskbot-*.sql.gz")))
    if not files:
        return
    path = files[-1]
    name = os.path.basename(path)
    async with sessionmaker() as session:
        if await S.get_setting(session, "backup_sent") == name or await S.get_num(session, "backup_to_telegram") <= 0:
            return
        chat = settings.BACKUP_CHAT_ID or (min(settings.admin_ids) if settings.admin_ids else None)
        if not chat:
            return
        size = os.path.getsize(path)
        try:
            if size > BACKUP_TG_LIMIT:
                await bot.send_message(chat, f"🗄 Копия базы {name}: {size / 1048576:.0f} МБ — больше лимита Telegram, лежит только на сервере в /opt/taskbot/backups")
            else:
                await bot.send_document(chat, FSInputFile(path, filename=name), disable_notification=True,
                                        caption=f"🗄 Копия базы за {name[8:18]} · {size / 1048576:.1f} МБ. Храни этот чат — из файла можно всё восстановить.")
        except Exception as e:  # noqa: BLE001
            log.warning("backup send failed: %s", e)
            return
        await S.set_setting(session, "backup_sent", name)
        await session.commit()


async def cleanup_attachments(bot: Bot, sessionmaker: async_sessionmaker) -> None:
    """Фото из чатов и обращений старше ATTACH_KEEP_DAYS — удаляем (файл и запись)."""
    from . import images as IMG
    async with sessionmaker() as session:
        moved = await IMG.migrate_to_files(session)  # старые фото из базы — в файлы
        n = await IMG.cleanup(session, settings.ATTACH_KEEP_DAYS)
        await session.commit()
    if moved:
        log.info("attachments moved to files: %s", moved)
    if n:
        log.info("attachments cleanup: %s removed", n)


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
    sched.add_job(check_gates, "interval", minutes=5, kwargs=kw, max_instances=1, coalesce=True)
    sched.add_job(check_reviews, "interval", minutes=30, kwargs=kw, max_instances=1, coalesce=True)
    sched.add_job(check_payouts, "interval", minutes=30, kwargs=kw, max_instances=1, coalesce=True)
    sched.add_job(send_backup, "interval", minutes=60, kwargs=kw, max_instances=1, coalesce=True)
    sched.add_job(check_holds, "interval", minutes=30, kwargs=kw, max_instances=1, coalesce=True)
    sched.add_job(award_contest, "interval", minutes=30, kwargs=kw, max_instances=1, coalesce=True)
    sched.add_job(texts_out, "interval", minutes=15, kwargs=kw, max_instances=1, coalesce=True)
    sched.add_job(announce_autocheck, "date", run_date=datetime.now(timezone.utc) + timedelta(minutes=2), kwargs=kw)
    sched.add_job(ensure_training, "date", run_date=datetime.now(timezone.utc) + timedelta(seconds=40), kwargs=kw)
    sched.add_job(cleanup_attachments, "interval", hours=12, kwargs=kw, max_instances=1, coalesce=True,
                  next_run_time=datetime.now(timezone.utc) + timedelta(minutes=3))
    sched.add_job(send_digest, "interval", minutes=10, kwargs=kw, max_instances=1, coalesce=True)
    sched.add_job(announce_new_tasks, "interval", minutes=10, kwargs=kw, max_instances=1, coalesce=True)
    return sched
