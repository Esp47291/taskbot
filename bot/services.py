"""Бизнес-логика. Не зависит от aiogram: только AsyncSession и модели."""
from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from .db import (
    Event,
    HiddenTask,
    Setting,
    Submission,
    Task,
    Ticket,
    Transaction,
    User,
    Withdrawal,
    utcnow,
)

TZ = ZoneInfo(os.getenv("TZ", "Europe/Moscow"))
CENT = Decimal("0.01")

ACTIVE_SUB = ("in_progress", "submitted", "approved")  # занимают лимит и блокируют повтор
FUNNEL_STEPS = [
    ("start", "Нажал /start"),
    ("subscribed", "Прошёл подписку"),
    ("open_categories", "Открыл задания"),
    ("view_task", "Открыл карточку"),
    ("start_task", "Начал задание"),
    ("submit", "Прислал отчёт"),
    ("approved", "Отчёт принят"),
    ("withdraw", "Заявка на вывод"),
]

# ---------------------------------------------------------------- настройки

DEFAULT_SETTINGS: dict[str, str] = {
    "welcome_text": (
        "👋 Привет! Здесь можно зарабатывать на простых заданиях: оценить дизайн, "
        "пройти UX-тест, ответить на опрос, разметить данные.\n\n"
        "Выбирай задание, выполняй по инструкции и присылай отчёт. "
        "После проверки деньги придут на баланс, а с баланса их можно вывести."
    ),
    "help_text": (
        "🆘 <b>Нужна помощь? Обращайся правильно!</b>\n\n"
        "Правила обращения:\n"
        "• Будь вежлив и точен: опиши проблему чётко и одним сообщением.\n"
        "• Не спрашивай о статусе: обработка занимает до 24 часов.\n"
        "• Одно подробное сообщение лучше десяти коротких.\n\n"
        "Чем точнее опишешь проблему, тем быстрее получишь решение."
    ),
    "support_contact": "",  # например @my_manager
    "channel": "",  # @channel или -100..., пусто = без обязательной подписки
    "channel_link": "",  # ссылка-приглашение, если канал закрытый
    "min_withdraw": "100",
    "ref_l1_percent": "20",
    "ref_l2_percent": "5",
    "review_days": "3",
    "task_timeout_min": "60",
    "reject_bonus": "0",
}

SETTING_LABELS: dict[str, str] = {
    "welcome_text": "Приветствие",
    "help_text": "Текст помощи",
    "support_contact": "Контакт поддержки",
    "channel": "Канал для подписки",
    "channel_link": "Ссылка на канал",
    "min_withdraw": "Мин. вывод, ₽",
    "ref_l1_percent": "Реферал 1 ур., %",
    "ref_l2_percent": "Реферал 2 ур., %",
    "review_days": "Срок проверки, дней",
    "task_timeout_min": "Таймаут задания, мин",
    "reject_bonus": "Бонус за отказ, ₽",
}
NUMERIC_SETTINGS = {"min_withdraw", "ref_l1_percent", "ref_l2_percent", "review_days", "task_timeout_min", "reject_bonus"}


async def get_setting(session: AsyncSession, key: str) -> str:
    row = await session.get(Setting, key)
    return row.value if row else DEFAULT_SETTINGS.get(key, "")


async def get_num(session: AsyncSession, key: str) -> Decimal:
    try:
        return Decimal(await get_setting(session, key) or "0")
    except InvalidOperation:
        return Decimal(DEFAULT_SETTINGS.get(key, "0") or "0")


async def set_setting(session: AsyncSession, key: str, value: str) -> None:
    row = await session.get(Setting, key)
    if row:
        row.value = value
    else:
        session.add(Setting(key=key, value=value))
    await session.flush()


def parse_money(text: str) -> Decimal | None:
    try:
        value = Decimal(text.replace(",", ".").replace("₽", "").strip())
    except (InvalidOperation, AttributeError):
        return None
    if not value.is_finite():
        return None
    return value.quantize(CENT, rounding=ROUND_DOWN)


def fmt_money(value: Decimal | int | float) -> str:
    return f"{Decimal(value).quantize(CENT):,.2f}".replace(",", " ") + " ₽"


def local_day_start_utc(now: datetime | None = None) -> datetime:
    """Начало текущих суток по TZ, в naive UTC."""
    now = now or utcnow()
    local = now.replace(tzinfo=ZoneInfo("UTC")).astimezone(TZ)
    start_local = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return start_local.astimezone(ZoneInfo("UTC")).replace(tzinfo=None)


def to_local(dt: datetime) -> datetime:
    return dt.replace(tzinfo=ZoneInfo("UTC")).astimezone(TZ)


def cat_key(category: str) -> str:
    return hashlib.md5(category.encode()).hexdigest()[:10]


# ---------------------------------------------------------------- пользователи


def is_admin(user: User, admin_ids: set[int]) -> bool:
    return user.id in admin_ids or user.role == "admin"


def is_staff(user: User, admin_ids: set[int]) -> bool:
    return is_admin(user, admin_ids) or user.role == "manager"


async def get_or_create_user(
    session: AsyncSession,
    tg_id: int,
    username: str | None,
    full_name: str,
    ref_arg: str | None = None,
    admin_ids: set[int] | None = None,
) -> tuple[User, bool]:
    user = await session.get(User, tg_id)
    if user:
        user.username = username
        user.full_name = full_name[:256]
        user.last_active_at = utcnow()
        if user.bot_blocked:
            user.bot_blocked = False
        return user, False

    referrer_id = None
    if ref_arg and ref_arg.isdigit() and int(ref_arg) != tg_id:
        if await session.get(User, int(ref_arg)):
            referrer_id = int(ref_arg)
    user = User(
        id=tg_id,
        username=username,
        full_name=full_name[:256],
        referrer_id=referrer_id,
        role="admin" if admin_ids and tg_id in admin_ids else "user",
        balance=Decimal("0"),
    )
    session.add(user)
    await session.flush()
    return user, True


async def find_user(session: AsyncSession, query: str) -> User | None:
    query = query.strip()
    if query.lstrip("-").isdigit():
        return await session.get(User, int(query))
    name = query.lstrip("@").lower()
    res = await session.execute(select(User).where(func.lower(User.username) == name))
    return res.scalars().first()


async def log_event(session: AsyncSession, user_id: int, step: str, task_id: int | None = None) -> None:
    session.add(Event(user_id=user_id, step=step, task_id=task_id))


# ---------------------------------------------------------------- баланс


async def change_balance(
    session: AsyncSession,
    user_id: int,
    amount: Decimal,
    kind: str,
    comment: str = "",
    submission_id: int | None = None,
) -> User:
    """Единственное место, где меняется баланс: строка пользователя блокируется, пишется транзакция."""
    res = await session.execute(select(User).where(User.id == user_id).with_for_update())
    user = res.scalar_one()
    user.balance = (Decimal(user.balance) + amount).quantize(CENT)
    session.add(
        Transaction(user_id=user_id, amount=amount, kind=kind, comment=comment[:256], submission_id=submission_id)
    )
    await session.flush()
    return user


# ---------------------------------------------------------------- задания


async def _count(session: AsyncSession, *conds) -> int:
    return (await session.execute(select(func.count(Submission.id)).where(*conds))).scalar_one()


async def task_available(session: AsyncSession, task: Task, user_id: int) -> bool:
    if task.status != "active":
        return False
    if await session.get(HiddenTask, (user_id, task.id)):
        return False
    if task.total_limit and await _count(
        session, Submission.task_id == task.id, Submission.status.in_(ACTIVE_SUB)
    ) >= task.total_limit:
        return False
    if task.daily_limit and await _count(
        session,
        Submission.task_id == task.id,
        Submission.status.in_(ACTIVE_SUB + ("rejected",)),
        Submission.started_at >= local_day_start_utc(),
    ) >= task.daily_limit:
        return False
    last = (
        await session.execute(
            select(func.max(Submission.started_at)).where(
                Submission.task_id == task.id,
                Submission.user_id == user_id,
                Submission.status.in_(ACTIVE_SUB),
            )
        )
    ).scalar_one()
    if last is not None:
        if task.repeat_hours == 0:
            return False
        if last > utcnow() - timedelta(hours=task.repeat_hours):
            return False
    return True


async def active_categories(session: AsyncSession) -> list[str]:
    res = await session.execute(
        select(Task.category).where(Task.status == "active").distinct().order_by(Task.category)
    )
    return list(res.scalars())


async def categories_for_user(session: AsyncSession, user_id: int) -> list[tuple[str, int]]:
    """[(категория, сколько заданий доступно)]"""
    out = []
    for cat in await active_categories(session):
        tasks = await tasks_for_user(session, user_id, cat)
        out.append((cat, len(tasks)))
    return out


async def tasks_for_user(session: AsyncSession, user_id: int, category: str) -> list[Task]:
    res = await session.execute(
        select(Task).where(Task.status == "active", Task.category == category).order_by(Task.price.desc(), Task.id)
    )
    return [t for t in res.scalars() if await task_available(session, t, user_id)]


async def category_by_key(session: AsyncSession, key: str) -> str | None:
    for cat in await active_categories(session):
        if cat_key(cat) == key:
            return cat
    return None


async def current_submission(session: AsyncSession, user_id: int) -> Submission | None:
    res = await session.execute(
        select(Submission).where(Submission.user_id == user_id, Submission.status == "in_progress")
    )
    return res.scalars().first()


async def start_task(session: AsyncSession, user_id: int, task_id: int) -> tuple[Submission | None, str | None]:
    if await current_submission(session, user_id):
        return None, "busy"
    task = (await session.execute(select(Task).where(Task.id == task_id).with_for_update())).scalar_one_or_none()
    if not task or not await task_available(session, task, user_id):
        return None, "unavailable"
    sub = Submission(task_id=task.id, user_id=user_id, reward=task.price, status="in_progress")
    session.add(sub)
    await log_event(session, user_id, "start_task", task.id)
    await session.flush()
    return sub, None


async def hide_task(session: AsyncSession, user_id: int, task_id: int) -> None:
    if not await session.get(HiddenTask, (user_id, task_id)):
        session.add(HiddenTask(user_id=user_id, task_id=task_id))
        await session.flush()


async def cancel_submission(session: AsyncSession, sub: Submission) -> None:
    if sub.status == "in_progress":
        sub.status = "cancelled"
        await session.flush()


async def submit_proof(
    session: AsyncSession, sub: Submission, task: Task, file_id: str | None, text: str | None
) -> str | None:
    """None = принято, иначе код ошибки: wrong_type / too_fast:<сек> / not_active"""
    if sub.status != "in_progress":
        return "not_active"
    if task.proof_type == "photo" and not file_id:
        return "wrong_type"
    if task.proof_type == "text" and not text:
        return "wrong_type"
    if not file_id and not text:
        return "wrong_type"
    passed = (utcnow() - sub.started_at).total_seconds()
    if passed < task.min_seconds:
        return f"too_fast:{int(task.min_seconds - passed) + 1}"
    sub.proof_file_id = file_id
    sub.proof_text = (text or "")[:3500] or None
    sub.status = "submitted"
    sub.submitted_at = utcnow()
    await log_event(session, sub.user_id, "submit", sub.task_id)
    await session.flush()
    return None


@dataclass
class Payout:
    user_id: int
    amount: Decimal
    kind: str


@dataclass
class ReviewResult:
    ok: bool
    submission: Submission | None = None
    payouts: list[Payout] = field(default_factory=list)


async def _lock_submission(session: AsyncSession, sub_id: int) -> Submission | None:
    res = await session.execute(select(Submission).where(Submission.id == sub_id).with_for_update())
    return res.scalar_one_or_none()


async def approve_submission(session: AsyncSession, sub_id: int, reviewer_id: int) -> ReviewResult:
    sub = await _lock_submission(session, sub_id)
    if not sub or sub.status != "submitted":
        return ReviewResult(ok=False, submission=sub)
    sub.status = "approved"
    sub.reviewed_at = utcnow()
    sub.reviewer_id = reviewer_id
    task = await session.get(Task, sub.task_id)
    title = task.title if task else f"#{sub.task_id}"
    reward = Decimal(sub.reward)
    payouts = [Payout(sub.user_id, reward, "task_reward")]
    await change_balance(session, sub.user_id, reward, "task_reward", f"Задание «{title}»", sub.id)

    worker = await session.get(User, sub.user_id)
    l1 = await session.get(User, worker.referrer_id) if worker and worker.referrer_id else None
    if l1 and not l1.is_banned:
        amount = (reward * await get_num(session, "ref_l1_percent") / 100).quantize(CENT, rounding=ROUND_DOWN)
        if amount > 0:
            await change_balance(session, l1.id, amount, "ref_l1", f"Реферал 1 ур. {worker.id}", sub.id)
            payouts.append(Payout(l1.id, amount, "ref_l1"))
    l2 = await session.get(User, l1.referrer_id) if l1 and l1.referrer_id else None
    if l2 and not l2.is_banned:
        amount = (reward * await get_num(session, "ref_l2_percent") / 100).quantize(CENT, rounding=ROUND_DOWN)
        if amount > 0:
            await change_balance(session, l2.id, amount, "ref_l2", f"Реферал 2 ур. {worker.id}", sub.id)
            payouts.append(Payout(l2.id, amount, "ref_l2"))

    await log_event(session, sub.user_id, "approved", sub.task_id)
    await session.flush()
    return ReviewResult(ok=True, submission=sub, payouts=payouts)


async def reject_submission(session: AsyncSession, sub_id: int, reviewer_id: int, reason: str) -> ReviewResult:
    sub = await _lock_submission(session, sub_id)
    if not sub or sub.status != "submitted":
        return ReviewResult(ok=False, submission=sub)
    sub.status = "rejected"
    sub.reviewed_at = utcnow()
    sub.reviewer_id = reviewer_id
    sub.reject_reason = reason[:1000] or None
    payouts = []
    bonus = await get_num(session, "reject_bonus")
    if bonus > 0:
        await change_balance(session, sub.user_id, bonus, "bonus", "Бонус за попытку", sub.id)
        payouts.append(Payout(sub.user_id, bonus, "bonus"))
    await session.flush()
    return ReviewResult(ok=True, submission=sub, payouts=payouts)


async def next_for_review(session: AsyncSession, after_id: int = 0) -> Submission | None:
    res = await session.execute(
        select(Submission)
        .where(Submission.status == "submitted", Submission.id > after_id)
        .order_by(Submission.id)
        .limit(1)
    )
    return res.scalars().first()


async def count_for_review(session: AsyncSession) -> int:
    return await _count(session, Submission.status == "submitted")


async def recent_reviewed(session: AsyncSession, limit: int = 10) -> list[Submission]:
    res = await session.execute(
        select(Submission)
        .where(Submission.status.in_(("approved", "rejected")))
        .order_by(Submission.reviewed_at.desc())
        .limit(limit)
    )
    return list(res.scalars())


async def expire_overdue(session: AsyncSession) -> tuple[list[Submission], list[Submission]]:
    """Возвращает (кому напомнить, что просрочено). Вызывается планировщиком раз в минуту."""
    timeout = int(await get_num(session, "task_timeout_min")) or 60
    now = utcnow()
    res = await session.execute(select(Submission).where(Submission.status == "in_progress"))
    remind, expired = [], []
    for sub in res.scalars():
        age = now - sub.started_at
        if age >= timedelta(minutes=timeout):
            sub.status = "expired"
            expired.append(sub)
        elif not sub.reminded and age >= timedelta(minutes=timeout / 2):
            sub.reminded = True
            remind.append(sub)
    await session.flush()
    return remind, expired


# ---------------------------------------------------------------- вывод


async def pending_withdrawal(session: AsyncSession, user_id: int) -> Withdrawal | None:
    res = await session.execute(
        select(Withdrawal).where(Withdrawal.user_id == user_id, Withdrawal.status == "pending")
    )
    return res.scalars().first()


async def create_withdrawal(session: AsyncSession, user_id: int, amount: Decimal) -> tuple[Withdrawal | None, str | None]:
    user = (await session.execute(select(User).where(User.id == user_id).with_for_update())).scalar_one()
    if not user.payout_details:
        return None, "no_details"
    if await pending_withdrawal(session, user_id):
        return None, "has_pending"
    if amount < await get_num(session, "min_withdraw"):
        return None, "too_small"
    if amount > Decimal(user.balance):
        return None, "too_big"
    w = Withdrawal(user_id=user_id, amount=amount, details=user.payout_details)
    session.add(w)
    await session.flush()
    await change_balance(session, user_id, -amount, "withdraw", f"Заявка на вывод #{w.id}")
    await log_event(session, user_id, "withdraw")
    return w, None


async def process_withdrawal(session: AsyncSession, w_id: int, admin_id: int, paid: bool) -> Withdrawal | None:
    w = (await session.execute(select(Withdrawal).where(Withdrawal.id == w_id).with_for_update())).scalar_one_or_none()
    if not w or w.status != "pending":
        return None
    w.status = "paid" if paid else "rejected"
    w.processed_at = utcnow()
    w.processed_by = admin_id
    if not paid:
        await change_balance(session, w.user_id, Decimal(w.amount), "withdraw_refund", f"Возврат заявки #{w.id}")
    await session.flush()
    return w


# ---------------------------------------------------------------- статистика


async def user_stats(session: AsyncSession, user_id: int) -> dict:
    async def tx_sum(*kinds: str) -> Decimal:
        val = (
            await session.execute(
                select(func.coalesce(func.sum(Transaction.amount), 0)).where(
                    Transaction.user_id == user_id, Transaction.kind.in_(kinds)
                )
            )
        ).scalar_one()
        return Decimal(val)

    l1_ids = select(User.id).where(User.referrer_id == user_id)
    return {
        "approved": await _count(session, Submission.user_id == user_id, Submission.status == "approved"),
        "rejected": await _count(session, Submission.user_id == user_id, Submission.status == "rejected"),
        "pending": await _count(session, Submission.user_id == user_id, Submission.status == "submitted"),
        "earned_tasks": await tx_sum("task_reward", "bonus"),
        "earned_refs": await tx_sum("ref_l1", "ref_l2"),
        "withdrawn": -(await tx_sum("withdraw", "withdraw_refund")),
        "ref_l1": (await session.execute(select(func.count()).select_from(l1_ids.subquery()))).scalar_one(),
        "ref_l2": (
            await session.execute(select(func.count(User.id)).where(User.referrer_id.in_(l1_ids)))
        ).scalar_one(),
    }


async def analytics_summary(session: AsyncSession) -> dict:
    now = utcnow()
    day0 = local_day_start_utc(now)

    async def users_where(*conds) -> int:
        return (await session.execute(select(func.count(User.id)).where(*conds))).scalar_one()

    async def money(*conds) -> Decimal:
        return Decimal((await session.execute(select(func.coalesce(func.sum(Transaction.amount), 0)).where(*conds))).scalar_one())

    subs = dict(
        (await session.execute(select(Submission.status, func.count(Submission.id)).group_by(Submission.status))).all()
    )
    return {
        "users_total": await users_where(),
        "users_today": await users_where(User.created_at >= day0),
        "users_7d": await users_where(User.created_at >= now - timedelta(days=7)),
        "active_24h": await users_where(User.last_active_at >= now - timedelta(hours=24)),
        "active_7d": await users_where(User.last_active_at >= now - timedelta(days=7)),
        "blocked_bot": await users_where(User.bot_blocked.is_(True)),
        "by_ref": await users_where(User.referrer_id.is_not(None)),
        "subs": subs,
        "paid_tasks": await money(Transaction.kind.in_(("task_reward", "bonus"))),
        "paid_refs": await money(Transaction.kind.in_(("ref_l1", "ref_l2"))),
        "withdrawn": Decimal(
            (await session.execute(select(func.coalesce(func.sum(Withdrawal.amount), 0)).where(Withdrawal.status == "paid"))).scalar_one()
        ),
        "pending_withdraw": Decimal(
            (await session.execute(select(func.coalesce(func.sum(Withdrawal.amount), 0)).where(Withdrawal.status == "pending"))).scalar_one()
        ),
        "on_balances": Decimal((await session.execute(select(func.coalesce(func.sum(User.balance), 0)))).scalar_one()),
    }


async def last_users(session: AsyncSession, limit: int = 5) -> list[User]:
    return list((await session.execute(select(User).order_by(User.created_at.desc()).limit(limit))).scalars())


async def funnel(session: AsyncSession, days: int | None) -> list[tuple[str, int]]:
    """Когорта: пользователи, пришедшие за период; сколько из них дошло до каждого шага."""
    cohort = select(User.id)
    if days:
        cohort = cohort.where(User.created_at >= utcnow() - timedelta(days=days))
    out = []
    for step, label in FUNNEL_STEPS:
        n = (
            await session.execute(
                select(func.count(func.distinct(Event.user_id))).where(Event.step == step, Event.user_id.in_(cohort))
            )
        ).scalar_one()
        out.append((label, n))
    return out


async def task_stats(session: AsyncSession, task_id: int) -> dict:
    rows = dict(
        (
            await session.execute(
                select(Submission.status, func.count(Submission.id))
                .where(Submission.task_id == task_id)
                .group_by(Submission.status)
            )
        ).all()
    )
    taken = sum(rows.values())
    sent = rows.get("submitted", 0) + rows.get("approved", 0) + rows.get("rejected", 0)
    return {
        "taken": taken,
        "sent": sent,
        "approved": rows.get("approved", 0),
        "rejected": rows.get("rejected", 0),
        "pending": rows.get("submitted", 0),
        "completion": round(sent / taken * 100) if taken else 0,
        "today": await _count(session, Submission.task_id == task_id, Submission.started_at >= local_day_start_utc()),
    }


async def broadcast_targets(session: AsyncSession) -> list[int]:
    res = await session.execute(
        select(User.id).where(and_(User.is_banned.is_(False), User.bot_blocked.is_(False)))
    )
    return list(res.scalars())


async def open_ticket(session: AsyncSession, user_id: int, text: str) -> Ticket:
    t = Ticket(user_id=user_id, text=text[:3500])
    session.add(t)
    await session.flush()
    return t
