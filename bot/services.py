"""Бизнес-логика. Не зависит от aiogram: только AsyncSession и модели."""
from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

import json
import re

from . import geo
from .db import (
    CooldownRule,
    ReviewCheck,
    TaskTemplate,
    TicketMessage,
    Message,
    SubmissionStep,
    TaskStep,
    Event,
    HiddenTask,
    Setting,
    Submission,
    Task,
    Ticket,
    TrafficSource,
    Transaction,
    User,
    UserDay,
    Withdrawal,
    PayoutPart,
    CategoryRule,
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
        "👋 <b>Добро пожаловать!</b>\n\n"
        "Здесь платят за простые задания: оценить дизайн, пройти UX-тест, ответить на опрос, разметить данные.\n\n"
        "1️⃣ Выбери задание — цена и время видны сразу\n"
        "2️⃣ Сделай по шагам и пришли скриншот или ответ\n"
        "3️⃣ После проверки деньги придут на баланс, выводи на карту"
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
    "manager_payout_days": "3",  # за сколько дней менеджер должен сам выплатить на карту за свои задания
    "backup_to_telegram": "1",  # 1 — бот присылает ночную копию базы в Telegram
    "link_once_categories": "[]",  # сферы, где одну и ту же ссылку (место на картах и т.п.) человек делает один раз
    "work_username": "",  # рабочий ник админа: его видят исполнители вместо настоящего во всех заданиях админа
    "channel": "",  # @channel или -100..., пусто = без обязательной подписки
    "channel_link": "",  # ссылка-приглашение, если канал закрытый
    "min_withdraw": "100",
    "min_withdraw_stars": "0",  # мин. вывод звёздами, ₽; 0 — как для карты
    "min_withdraw_crypto": "0",  # мин. вывод через CryptoBot, ₽; 0 — как для карты
    "ref_l1_percent": "20",
    "ref_l2_percent": "5",
    "review_days": "3",
    "task_timeout_min": "60",
    "reject_bonus": "0",
    "welcome_bonus": "20",
    "review_autocheck": "1",
    "review_scan_limit": "100",
    "review_similarity": "70",
    "review_wait_hours": "72",
    "review_date_days": "0",  # дата отзыва и день сдачи отчёта должны совпасть; разница 1+ день — повод отклонить
    "training_reward": "10",
    "contest_prize": "300",
    "welcome_bonus_lock": "1",  # 1 = бонус выводится только после первого принятого задания
    "fee_percent": "12",
    "fee_min": "15",
    "review_remind_hours": "24",  # через сколько часов без проверки напомнить менеджеру
    "auto_approve": "0",  # 1 = через review_days дней непроверенный отчёт принимается сам; 0 — решает админ кнопками
    "level_pro": "10",  # принятых заданий до «Профи»
    "level_master": "50",  # до «Мастера»
    "level_price": "0",  # задания от этой цены только с «Профи»; 0 = выключено
    "digest_hour": "10",  # во сколько слать ежедневную сводку (по TZ); -1 = не слать
    "stars_enabled": "1",  # вывод звёздами: админ отправляет их вручную по @username
    "stars_rub_rate": "1.6",  # сколько рублей баланса стоит 1 звезда
    "crypto_enabled": "1",  # вывод через CryptoBot (работает, только если задан CRYPTO_PAY_TOKEN)
    "new_tasks_notify": "1",  # оповещения о новых заданиях: 0 — выкл, 1 — автоматически, 2 — вручную (кнопкой)
    "new_tasks_gap_hours": "3",  # не чаще раза в N часов одному человеку (новое за это время — одним сообщением)
    "new_tasks_from": "9",  # слать только с этого часа (по местному времени)...
    "new_tasks_to": "22",  # ...и до этого часа
    "nearest_step_hours": "3",  # «Ближайшие исполнители»: раз в N часов радиус задания растёт на ступень
    "parser_enabled": "0",  # кнопка пробного доступа к парсеру в Mini App (нужны ещё PARSER_PORTAL_* в .env)
    "refuse_free": "1",  # отказов от задания за сутки без последствий
    "refuse_block_hours": "24",  # на сколько часов закрыть взятие заданий после лишнего отказа; 0 = выкл.
    # общая отлёжка для заданий без своей: через сколько часов снова можно такое же задание (0 — выкл.)
    "cd_default_hours": "0",
    "cd_default_scope": "title",  # title — такое же задание (по названию), category — любое из той же сферы
}

SETTING_LABELS: dict[str, str] = {
    "welcome_text": "Приветствие",
    "help_text": "Текст помощи",
    "support_contact": "Контакт поддержки",
    "manager_payout_days": "Сколько дней у менеджера на выплату на карту за свои задания",
    "backup_to_telegram": "Присылать ночную копию базы в Telegram (1/0)",
    "work_username": "Рабочий ник для исполнителей (вместо твоего, во всех твоих заданиях), например @team_work",
    "channel": "Канал для подписки",
    "channel_link": "Ссылка на канал",
    "min_withdraw": "Мин. вывод на карту, ₽",
    "min_withdraw_stars": "Мин. вывод звёздами, ₽ (0 — как на карту)",
    "min_withdraw_crypto": "Мин. вывод через CryptoBot, ₽ (0 — как на карту)",
    "ref_l1_percent": "Реферал 1 ур., %",
    "ref_l2_percent": "Реферал 2 ур., %",
    "review_days": "Срок проверки по умолчанию, дней (1–10)",
    "task_timeout_min": "Таймаут задания, мин",
    "reject_bonus": "Бонус за отказ, ₽",
    "welcome_bonus": "Приветственный бонус, ₽",
    "review_scan_limit": "Автопроверка: сколько последних отзывов заведения просматривать (20–200)",
    "review_similarity": "Автопроверка: с какого сходства текста считать отзыв найденным, % (50–95)",
    "review_wait_hours": "Автопроверка: через сколько часов после сдачи отчёта проверять отзыв",
    "review_date_days": "Автопроверка: на сколько дней дата отзыва может отличаться от сдачи отчёта (0 — день в день)",
    "review_autocheck": "Автопроверка отзывов (Яндекс Карты, 2ГИС, Google Карты): 1 — включена, 0 — выключена",
    "training_reward": "Оплата обучающего задания для новичков, ₽ (0 — не создавать)",
    "contest_prize": "Приз конкурса приглашений за неделю, ₽ (0 — конкурса нет)",
    "welcome_bonus_lock": "Бонус только после 1-го задания (1/0)",
    "fee_percent": "Комиссия платформы, %",
    "fee_min": "Минимальная комиссия, ₽",
    "review_remind_hours": "Напомнить о проверке через, ч",
    "auto_approve": "Автопринятие после срока проверки (1/0; 0 — бот спросит тебя)",
    "level_pro": "«Профи» после N принятых",
    "level_master": "«Мастер» после N принятых",
    "level_price": "Задания от ₽ — только с «Профи» (0 — выкл.)",
    "digest_hour": "Час ежедневной сводки (-1 — выкл.)",
    "stars_enabled": "Вывод звёздами (1/0)",
    "stars_rub_rate": "Курс: рублей за 1 звезду",
    "crypto_enabled": "Вывод через CryptoBot (1/0)",
    "new_tasks_notify": "Оповещения о новых: 0 — выкл, 1 — авто, 2 — вручную",
    "new_tasks_gap_hours": "Оповещения о новых: не чаще раза в N часов",
    "new_tasks_from": "Оповещения о новых: с какого часа",
    "new_tasks_to": "Оповещения о новых: до какого часа",
    "nearest_step_hours": "«Ближайшие исполнители»: расширять радиус каждые N часов",
    "parser_enabled": "Кнопка парсера в приложении (1/0)",
    "refuse_free": "Отказов от заданий в сутки без последствий",
    "refuse_block_hours": "Пауза после лишнего отказа, ч (0 — выкл.)",
}
NUMERIC_SETTINGS = {"backup_to_telegram", "review_autocheck", "review_scan_limit", "review_similarity", "review_wait_hours", "review_date_days", "contest_prize", "training_reward", "manager_payout_days", "min_withdraw", "min_withdraw_stars", "min_withdraw_crypto", "ref_l1_percent", "ref_l2_percent", "review_days", "task_timeout_min", "reject_bonus",
                    "welcome_bonus", "welcome_bonus_lock", "fee_percent", "fee_min", "review_remind_hours",
                    "auto_approve", "level_pro", "level_master", "level_price", "digest_hour",
                    "stars_enabled", "stars_rub_rate", "crypto_enabled", "refuse_free", "refuse_block_hours",
                    "new_tasks_notify", "new_tasks_gap_hours", "new_tasks_from", "new_tasks_to",
                    "nearest_step_hours", "parser_enabled"}


async def get_setting(session: AsyncSession, key: str) -> str:
    row = await session.get(Setting, key)
    return row.value if row else DEFAULT_SETTINGS.get(key, "")


async def get_num(session: AsyncSession, key: str) -> Decimal:
    try:
        return Decimal(await get_setting(session, key) or "0")
    except InvalidOperation:
        return Decimal(DEFAULT_SETTINGS.get(key, "0") or "0")


async def set_setting(session: AsyncSession, key: str, value: str) -> None:
    session.info.pop(key, None)
    if key.startswith("cd_default"):
        session.info.pop("cd_general", None)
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
    now = utcnow()
    if user:
        user.username = username
        user.full_name = full_name[:256]
        if user.last_active_at is None or to_local(user.last_active_at).date() != to_local(now).date():
            await mark_active_day(session, user.id, now)
        user.last_active_at = now
        if user.bot_blocked:
            user.bot_blocked = False
        return user, False

    referrer_id, source = None, None
    if ref_arg and ref_arg.isdigit() and int(ref_arg) != tg_id:
        if await session.get(User, int(ref_arg)):
            referrer_id, source = int(ref_arg), "ref"
    elif ref_arg and ref_arg.startswith(SOURCE_PREFIX):
        code = ref_arg[len(SOURCE_PREFIX):].lower()
        if await session.scalar(select(TrafficSource.id).where(TrafficSource.code == code)):
            source = code
    user = User(
        id=tg_id,
        username=username,
        full_name=full_name[:256],
        referrer_id=referrer_id,
        source=source,
        role="admin" if admin_ids and tg_id in admin_ids else "user",
        balance=Decimal("0"),
    )
    session.add(user)
    await session.flush()
    await mark_active_day(session, user.id, now)
    bonus = await get_num(session, "welcome_bonus")
    if bonus > 0:
        await change_balance(session, user.id, bonus.quantize(CENT), "welcome", "Приветственный бонус")
    return user, True


SOURCE_PREFIX = "src_"


async def mark_active_day(session: AsyncSession, user_id: int, now: datetime | None = None) -> None:
    """Отметить, что пользователь заходил сегодня (по TZ). Повторная отметка за день ничего не делает."""
    day = to_local(now or utcnow()).date()
    ins = pg_insert if session.bind.dialect.name == "postgresql" else sqlite_insert
    await session.execute(ins(UserDay).values(user_id=user_id, day=day).on_conflict_do_nothing())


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


LEVELS = ("Новичок", "Профи", "Мастер")


async def user_level(session: AsyncSession, user_id: int) -> dict:
    """Уровень исполнителя по числу принятых заданий: 0 — Новичок, 1 — Профи, 2 — Мастер."""
    approved = await _count(session, Submission.user_id == user_id, Submission.status == "approved")
    pro, master = int(await get_num(session, "level_pro")), int(await get_num(session, "level_master"))
    idx = 2 if approved >= master else 1 if approved >= pro else 0
    nxt = None if idx == 2 else (pro if idx == 0 else master)
    return {"index": idx, "name": LEVELS[idx], "approved": approved, "next_at": nxt,
            "next_name": LEVELS[idx + 1] if idx < 2 else None, "pro": pro, "master": master}


QUALITY_POINTS = {2: 100, 1: 70, 0: 0}
QUALITY_MIN_RATED = 3  # пока оценок меньше — качество не считаем и задания не закрываем


async def user_quality(session: AsyncSession, user_id: int) -> dict:
    """Качество работы по оценкам менеджеров за последние 30 оценённых заданий: % (отлично 100, норм 70, слабо 0)."""
    rows = (await session.execute(
        select(Submission.quality).where(Submission.user_id == user_id, Submission.status == "approved",
                                         Submission.quality.is_not(None))
        .order_by(Submission.reviewed_at.desc()).limit(30))).scalars().all()
    n = len(rows)
    pct = round(sum(QUALITY_POINTS[q] for q in rows) / n) if n else None
    return {"pct": pct if n >= QUALITY_MIN_RATED else None, "count": n,
            "good": rows.count(2), "ok": rows.count(1), "poor": rows.count(0)}


async def required_level(session: AsyncSession, task: Task) -> int:
    """Уровень для задания: выбранный менеджером, а дорогие (от level_price ₽, если задано) — не ниже «Профи»."""
    need = task.min_level or 0
    price_gate = await get_num(session, "level_price")
    if price_gate > 0 and Decimal(task.price) >= price_gate:
        need = max(need, 1)
    return need


async def task_status(session: AsyncSession, task: Task, user_id: int, level: int | None = None) -> tuple[str | None, str]:
    """Почему задание недоступно этому человеку: (код, пояснение). (None, "") — можно брать.
    hidden — скрыто самим исполнителем, такие в списке не показываем вовсе."""
    if task.status != "active":
        return "inactive", "Задание снято"
    if await session.get(HiddenTask, (user_id, task.id)):
        return "hidden", ""
    if task.newbie_only and await _count(session, Submission.user_id == user_id, Submission.status == "approved",
                                         Submission.task_id != task.id):
        return "newbie", "Только для новичков"
    if task.gender in ("male", "female") or task.city:
        u = await session.get(User, user_id)
        if not u or (task.gender in ("male", "female") and u.gender != task.gender):
            who = "девушек" if task.gender == "female" else "мужчин"
            return "gender", f"Только для {who}" + ("" if u and u.gender else ", укажи пол в профиле")
        if task.city:
            radius = await effective_radius(session, task)
            if radius is not None and not geo.same_or_near(u.city, task.city, radius):
                if task.city_radius == geo.NEAREST:
                    return "city", (f"Сейчас — для живущих ближе к городу {task.city}, круг постепенно расширяется"
                                    + ("" if u.city else ", укажи свой город"))
                near = f" и до {task.city_radius} км вокруг" if task.city_radius else ""
                return "city", f"Для города {task.city}{near}" + ("" if u.city else ", укажи свой город")
    need = await required_level(session, task)
    if need:
        if level is None:
            level = (await user_level(session, user_id))["index"]
        if level < need:
            return "level", f"Откроется на уровне «{LEVELS[need]}»"
    if task.min_quality:
        q = (await user_quality(session, user_id))["pct"]
        if q is not None and q < task.min_quality:
            return "quality", f"Для исполнителей с качеством от {task.min_quality}% — у тебя {q}%"
    if task.total_limit and await taken_count(session, task) >= task.total_limit:
        return "sold_out", "Задания закончились"
    if text_pool(task) and await free_text(session, task) is None:
        return "sold_out", "Тексты закончились"
    if task.daily_limit and await _count(
        session,
        Submission.task_id == task.id,
        Submission.status.in_(ACTIVE_SUB + ("rejected",)),
        Submission.started_at >= local_day_start_utc(),
    ) >= task.daily_limit:
        return "daily", "На сегодня закончились, будут завтра"
    mine = (
        await session.execute(
            select(func.count(Submission.id), func.max(Submission.started_at)).where(
                Submission.task_id == task.id,
                Submission.user_id == user_id,
                Submission.status.in_(ACTIVE_SUB),
            )
        )
    ).one()
    done, last = mine[0], mine[1]
    if done and await _count(session, Submission.task_id == task.id, Submission.user_id == user_id,
                             Submission.status == "in_progress"):
        return "doing", "Ты сейчас выполняешь это задание"
    if task.per_user_limit and done >= task.per_user_limit:
        return "done", "Ты уже выполнил это задание"
    if last is not None and task.repeat_hours:
        wait = last + timedelta(hours=task.repeat_hours) - utcnow()
        if wait.total_seconds() > 0:
            hours = max(1, int(wait.total_seconds() // 3600) + (1 if wait.total_seconds() % 3600 else 0))
            return "cooldown", f"Снова можно через {hours} ч"
    if await link_used(session, task, user_id):
        return "same_link", "Ты уже делал задание по этой ссылке — возьми такое же у другого менеджера"
    hit = await cooldown_hit(session, user_id, task)
    if hit and hit["mode"] == "block":
        when = to_local(hit["until"]).strftime("%d.%m в %H:%M")
        if getattr(hit["rule"], "scope", None) == "title":
            return "similar", f"Такое задание ты делал {ago_text(hit['last'])}, снова можно {when}"
        return "similar", f"Похожее было {ago_text(hit['last'])}, снова можно {when}"
    return None, ""


# ---------------------------------------------------------------- «одна ссылка — один раз» (по сферам)
LINK_SUB = ("in_progress", "submitted", "approved", "rejected")  # брал задание; бросил или время вышло — не считается


def link_key(url: str | None) -> str | None:
    """Ссылка → ключ места: Яндекс Карты и 2ГИС — по id организации, остальное — хост+путь без мусора."""
    from urllib.parse import parse_qs, urlsplit
    url = (url or "").strip()
    if not url:
        return None
    if "://" not in url:
        url = "https://" + url
    try:
        p = urlsplit(url)
    except ValueError:
        return None
    host = (p.hostname or "").lower().removeprefix("www.").removeprefix("m.")
    path = p.path.rstrip("/").lower()
    if not host:
        return None
    if "yandex" in host or host == "ya.ru":
        m = re.search(r"/org/(?:[^/]+/)?(\d+)", path)
        oid = m.group(1) if m else (parse_qs(p.query).get("oid") or [None])[0]
        if oid:
            return f"ya-org:{oid}"
    if "2gis" in host:
        m = re.search(r"/firm/(\d+)", path)
        if m:
            return f"2gis:{m.group(1)}"
    return f"{host}{path}"


async def link_once_categories(session: AsyncSession) -> set[str]:
    if "link_once" not in session.info:
        try:
            cats = json.loads(await get_setting(session, "link_once_categories") or "[]")
        except ValueError:
            cats = []
        session.info["link_once"] = {str(c) for c in cats}
    return session.info["link_once"]


async def task_link_keys(session: AsyncSession, task_id: int) -> set[str]:
    links = (await session.execute(select(TaskStep.link).where(TaskStep.task_id == task_id, TaskStep.link != ""))).scalars()
    return {k for k in map(link_key, links) if k}


async def used_link_keys(session: AsyncSession, user_id: int) -> dict[str, int]:
    """Ссылки из заданий, которые человек уже брал: ключ → id задания. Считаем один раз за запрос."""
    key = ("used_links", user_id)
    if key not in session.info:
        rows = (await session.execute(
            select(TaskStep.link, TaskStep.task_id).join(Submission, Submission.task_id == TaskStep.task_id)
            .where(Submission.user_id == user_id, Submission.status.in_(LINK_SUB), TaskStep.link != ""))).all()
        session.info[key] = {k: tid for link, tid in rows if (k := link_key(link))}
    return session.info[key]


async def link_used(session: AsyncSession, task: Task, user_id: int) -> bool:
    """В сферах с правилом «одна ссылка — один раз»: человек уже брал задание (у любого менеджера) с той же ссылкой."""
    if task.category not in await link_once_categories(session):
        return False
    mine = await task_link_keys(session, task.id)
    if not mine:
        return False
    used = await used_link_keys(session, user_id)
    return any(k in used and used[k] != task.id for k in mine)


NEARBY_MAX_KM = 300  # дальше — уже не «рядом с тобой», даже если задание открылось


async def _nearest_step(session: AsyncSession) -> timedelta:
    if "nearest_step_hours" not in session.info:  # настройку читаем один раз за запрос
        session.info["nearest_step_hours"] = float(await get_num(session, "nearest_step_hours")) or 3
    return timedelta(hours=session.info["nearest_step_hours"])


async def effective_radius(session: AsyncSession, task: Task, now: datetime | None = None) -> int | None:
    """Радиус задания сейчас. Для «Ближайших» растёт со временем после публикации: сначала сам город,
    потом 100, 200, 300, 500, 1000 км; None — круг открыт для всех (в т.ч. без указанного города)."""
    r = task.city_radius or 0
    if r != geo.NEAREST:
        return r
    step = (await _nearest_step(session)).total_seconds()
    k = int(((now or utcnow()) - (task.published_at or task.created_at)).total_seconds() // step)
    return geo.NEAREST_STEPS[k] if k < len(geo.NEAREST_STEPS) else None


async def nearest_open_since(session: AsyncSession, task: Task, user_city: str | None) -> datetime | None:
    """Когда «Ближайшие» открылись для человека из этого города (для оповещений о новом)."""
    if (task.city_radius or 0) != geo.NEAREST or not task.city:
        return task.published_at
    step = await _nearest_step(session)
    d = 0 if user_city and geo.same_or_near(user_city, task.city, 0) else (geo.distance_km(user_city, task.city) if user_city else None)
    k = len(geo.NEAREST_STEPS) if d is None else next((i for i, r in enumerate(geo.NEAREST_STEPS) if d <= r), len(geo.NEAREST_STEPS))
    return (task.published_at or task.created_at) + step * k


def near_km(user_city: str | None, task: Task) -> int | None:
    """Насколько задание для города близко к человеку: 0 — его город, N — км до города задания.
    None — задание без города или город человека не указан/не подходит."""
    if not task.city or not user_city:
        return None
    if task.city_radius == geo.NEAREST:  # доступность уже проверена; здесь — только «рядом ли»
        if not geo.same_or_near(user_city, task.city, NEARBY_MAX_KM):
            return None
    elif not geo.same_or_near(user_city, task.city, task.city_radius or 0):
        return None
    u, t = (geo.canonical(x) or x.strip().lower() for x in (user_city, task.city))
    if u.lower().replace("ё", "е") == t.lower().replace("ё", "е"):
        return 0
    d = geo.distance_km(user_city, task.city)
    return int(round(d)) if d is not None else 0


def title_key(title: str) -> str:
    return " ".join(str(title or "").lower().replace("ё", "е").split())


_NEVER = datetime(2000, 1, 1)


async def rotation(session: AsyncSession, tasks: list[Task]) -> dict[int, tuple]:
    """Очередь выдачи «1 через 1»: кого из менеджеров (и какое его задание) давно не брали — того и показываем первым.
    Ключ задания: (когда последний раз брали задание его автора, когда брали само задание)."""
    ids = [t.id for t in tasks]
    if not ids:
        return {}
    last_task = dict((await session.execute(
        select(Submission.task_id, func.max(Submission.started_at)).where(Submission.task_id.in_(ids))
        .group_by(Submission.task_id))).all())
    owners = {t.created_by for t in tasks}
    last_owner = dict((await session.execute(
        select(Task.created_by, func.max(Submission.started_at)).join(Task, Task.id == Submission.task_id)
        .where(Task.created_by.in_([o for o in owners if o is not None])).group_by(Task.created_by))).all())
    if None in owners:
        last_owner[None] = (await session.execute(
            select(func.max(Submission.started_at)).join(Task, Task.id == Submission.task_id)
            .where(Task.created_by.is_(None)))).scalar()
    return {t.id: (last_owner.get(t.created_by) or _NEVER, last_task.get(t.id) or _NEVER) for t in tasks}


def one_per_title(tasks: list[Task], user_city: str | None, rot: dict[int, tuple] | None = None) -> list[Task]:
    """Задания с одинаковым названием выдаём по одному: ближайшее к человеку по городу, а среди равных —
    по очереди «1 через 1» (rot: чьё давно не брали), без очереди — раньше созданное. Порядок списка сохраняется."""
    best: dict[str, tuple] = {}
    rot = rot or {}
    for t in tasks:
        km = near_km(user_city, t)
        rank = (km is None, km or 0, rot.get(t.id, (_NEVER, _NEVER)), t.id)
        k = title_key(t.title)
        if k not in best or rank < best[k][0]:
            best[k] = (rank, t.id)
    keep = {v[1] for v in best.values()}
    return [t for t in tasks if t.id in keep]


# недоступные по этим причинам в ленту не попадают: закончились или человек уже выполнил
HIDDEN_LOCK = ("hidden", "inactive", "sold_out", "daily", "done", "same_link", "newbie")


async def nearby_tasks_for_user(session: AsyncSession, user_id: int) -> list[Task]:
    """Доступные задания для города человека и соседних — ближние первыми."""
    user = await session.get(User, user_id)
    if not user or not user.city:
        return []
    res = await session.execute(select(Task).where(Task.status == "active", Task.city.is_not(None)))
    out = []
    for t in res.scalars():
        km = near_km(user.city, t)
        if km is not None and await task_available(session, t, user_id):
            out.append((km, t))
    rot = await rotation(session, [t for _, t in out])
    out.sort(key=lambda x: (x[0], rot[x[1].id], -x[1].price, x[1].id))
    return one_per_title([t for _, t in out], user.city, rot)


# ---------------------------------------------------------------- оповещения о новых заданиях

NEW_TASKS_LOOKBACK_DAYS = 7  # старше — уже не «новое»


NEW_TASKS_OFF, NEW_TASKS_AUTO, NEW_TASKS_MANUAL = 0, 1, 2


async def new_tasks_mode(session: AsyncSession) -> int:
    m = int(await get_num(session, "new_tasks_notify"))
    return m if m in (NEW_TASKS_OFF, NEW_TASKS_AUTO, NEW_TASKS_MANUAL) else NEW_TASKS_AUTO


async def new_tasks_window_open(session: AsyncSession) -> bool:
    """Автоматическая рассылка: включена и местное время в разрешённых часах."""
    if await new_tasks_mode(session) != NEW_TASKS_AUTO:
        return False
    start, end = int(await get_num(session, "new_tasks_from")), int(await get_num(session, "new_tasks_to"))
    hour = to_local(utcnow()).hour
    return start <= hour < end if start < end else (hour >= start or hour < end)  # «22–8» — через полночь


ANNOUNCE_SCOPES = ("new", "all", "pick")


async def new_tasks_for_users(session: AsyncSession, respect_gap: bool = True, scope: str = "new",
                              titles: list[str] | None = None) -> list[tuple[User, list[Task]]]:
    """Кому и о каких заданиях сообщить, одинаковые по названию — одной строкой, ближние первыми.
    scope: new — опубликованные после прошлого оповещения человека (или его регистрации);
           all — все, что он может взять прямо сейчас; pick — только задания с этими названиями (например, обновлённые)."""
    now = utcnow()
    # вручную админ сам решает, когда слать, — паузу между оповещениями не ждём
    gap = timedelta(hours=float(await get_num(session, "new_tasks_gap_hours") or 0)) if respect_gap else timedelta(0)
    q = select(Task).where(Task.status == "active").order_by(Task.price.desc(), Task.id)
    if scope == "new":
        q = q.where(Task.published_at.is_not(None), Task.published_at >= now - timedelta(days=NEW_TASKS_LOOKBACK_DAYS))
    tasks = list((await session.execute(q)).scalars())
    if scope == "pick":
        keys = {title_key(t) for t in titles or []}
        tasks = [t for t in tasks if title_key(t.title) in keys]
    if not tasks:
        return []
    uq = select(User).where(User.role == "user", User.is_banned.is_(False), User.bot_blocked.is_(False),
                            User.notify_new.is_(True))
    if scope == "new":
        uq = uq.where(func.coalesce(User.notified_at, User.created_at) < now - max(gap, timedelta(minutes=1)))
    users = (await session.execute(uq)).scalars().all()
    out = []
    for u in users:
        cursor = u.notified_at or u.created_at
        cand = []
        for t in tasks:
            if t.created_by == u.id:
                continue
            if scope == "new":
                since = await nearest_open_since(session, t, u.city)
                if not since or since <= cursor or since > now:
                    continue
            cand.append(t)
        if not cand:
            continue
        level = (await user_level(session, u.id))["index"]
        ok = [t for t in cand if (await task_status(session, t, u.id, level))[0] is None]
        ok = one_per_title(ok, u.city)
        if ok:
            out.append((u, sorted(ok, key=lambda t: near_km(u.city, t) is None)))
    return out


# ---------------------------------------------------------------- кулдаун на похожие задания

COOLDOWN_TEXT = ("Задания из категорий {категории} можно выполнять не чаще раза в {срок}. "
                 "Ты делал похожее {когда}, поэтому отчёт могут отклонить.")
COOLDOWN_SUB = ("submitted", "approved", "rejected")  # участие уже было, даже если отчёт отклонили
CD_SCOPES = ("title", "category")
CD_HOURS_MAX = 24 * 60
TASK_CD_TEXT = {
    "title": "Такое задание можно выполнять не чаще раза в {срок}. Ты делал его {когда}.",
    "category": "Задания из категории {категории} можно выполнять не чаще раза в {срок}. Ты делал похожее {когда}.",
}


async def cd_general(session: AsyncSession) -> tuple[int, str]:
    """Общая отлёжка: часы и на что действует."""
    if "cd_general" not in session.info:
        hours = max(0, int(await get_num(session, "cd_default_hours")))
        scope = await get_setting(session, "cd_default_scope")
        session.info["cd_general"] = (hours, scope if scope in CD_SCOPES else "title")
    return session.info["cd_general"]


async def task_cooldown(session: AsyncSession, task: Task) -> tuple[int, str, bool]:
    """Отлёжка задания: часы, на что (title/category) и своя ли она (False — взята общая)."""
    if task.cd_hours is not None:
        return max(0, task.cd_hours), (task.cd_scope if task.cd_scope in CD_SCOPES else "title"), True
    hours, scope = await cd_general(session)
    return hours, scope, False


async def task_cd_rule(session: AsyncSession, task: Task) -> CooldownRule | None:
    """Отлёжка задания в виде правила кулдауна (в базу не сохраняется) — чтобы проверять её тем же кодом.
    Своя отлёжка считает и повторы этого же задания; общая — нет: их задаёт пауза между повторами."""
    hours, scope, own = await task_cooldown(session, task)
    if hours <= 0:
        return None
    rule = CooldownRule(id=None, title="Отлёжка задания" if own else "Общая отлёжка",
                        categories=json.dumps([task.category] if scope == "category" else [], ensure_ascii=False),
                        titles=json.dumps([task.title] if scope == "title" else [], ensure_ascii=False),
                        hours=hours, mode="block", text=TASK_CD_TEXT[scope], active=True)
    rule.scope = scope
    rule.exclude_task = None if own else task.id
    return rule


def plural(n: int, one: str, few: str, many: str) -> str:
    n = abs(n) % 100
    if 11 <= n <= 19:
        return many
    return one if n % 10 == 1 else few if 2 <= n % 10 <= 4 else many


def period_text(hours: int) -> str:
    if hours % 24 == 0:
        d = hours // 24
        return "день" if d == 1 else f"{d} {plural(d, 'день', 'дня', 'дней')}"
    return f"{hours} {plural(hours, 'час', 'часа', 'часов')}"


def ago_text(dt: datetime, now: datetime | None = None) -> str:
    """«сегодня», «вчера», «3 дня назад» — по местному времени."""
    days = (to_local(now or utcnow()).date() - to_local(dt).date()).days
    if days <= 0:
        return "сегодня"
    if days == 1:
        return "вчера"
    return f"{days} {plural(days, 'день', 'дня', 'дней')} назад"


def rule_categories(rule: CooldownRule) -> list[str]:
    try:
        return [str(c) for c in json.loads(rule.categories or "[]") if str(c).strip()]
    except ValueError:
        return []


def rule_titles(rule: CooldownRule) -> list[str]:
    try:
        return [str(c) for c in json.loads(rule.titles or "[]") if str(c).strip()]
    except ValueError:
        return []


def rule_names(rule: CooldownRule) -> list[str]:
    """Что входит в правило: целые сферы и отдельные задания — для текста и пометок."""
    return rule_categories(rule) + rule_titles(rule)


def rule_matches(rule: CooldownRule, task: Task) -> bool:
    return task.category in rule_categories(rule) or title_key(task.title) in {title_key(x) for x in rule_titles(rule)}


async def _rule_task_ids(session: AsyncSession, rule: CooldownRule) -> list[int]:
    """id всех заданий (любого статуса) с названиями из правила — по ним ищем прошлые отчёты."""
    keys = {title_key(x) for x in rule_titles(rule)}
    if not keys:
        return []
    if "task_titles" not in session.info:
        session.info["task_titles"] = [(i, title_key(t)) for i, t in (await session.execute(select(Task.id, Task.title))).all()]
    return [i for i, k in session.info["task_titles"] if k in keys]


async def cooldown_rules(session: AsyncSession, active_only: bool = True) -> list[CooldownRule]:
    key = "cd_rules" if active_only else "cd_rules_all"
    if key not in session.info:  # в рамках одного запроса правила читаем один раз
        q = select(CooldownRule).order_by(CooldownRule.id)
        if active_only:
            q = q.where(CooldownRule.active.is_(True))
        session.info[key] = list((await session.execute(q)).scalars())
    return session.info[key]


def cooldown_text(rule: CooldownRule, last: datetime, now: datetime | None = None) -> str:
    cats = rule_names(rule)
    text = (rule.text or "").strip() or COOLDOWN_TEXT
    for k, v in {"{категории}": ", ".join(f"«{c}»" for c in cats), "{срок}": period_text(rule.hours),
                 "{когда}": ago_text(last, now), "{правило}": rule.title or ""}.items():
        text = text.replace(k, v)
    return text


async def cooldown_hit(session: AsyncSession, user_id: int, task: Task, at: datetime | None = None,
                       exclude_sub: int | None = None) -> dict | None:
    """Делал ли человек похожее задание слишком недавно. at — момент проверки (для отчёта — его начало).
    Если сработало несколько правил, важнее то, что запрещает, затем то, что дольше держит."""
    rules = [r for r in await cooldown_rules(session) if r.hours > 0 and rule_matches(r, task)]
    own = await task_cd_rule(session, task)
    if own is not None:
        rules.append(own)
    if not rules:
        return None
    now = at or utcnow()
    when = func.coalesce(Submission.submitted_at, Submission.started_at)
    best = None
    for r in rules:
        q = (select(func.max(when)).join(Task, Task.id == Submission.task_id)
             .where(Submission.user_id == user_id, Submission.status.in_(COOLDOWN_SUB),
                    or_(Task.category.in_(rule_categories(r)), Task.id.in_(await _rule_task_ids(session, r))),
                    when >= now - timedelta(hours=r.hours), when <= now))
        if exclude_sub:
            q = q.where(Submission.id != exclude_sub)
        if getattr(r, "exclude_task", None):
            q = q.where(Submission.task_id != r.exclude_task)
        last = (await session.execute(q)).scalar()
        if last is None:
            continue
        hit = {"rule": r, "mode": r.mode, "last": last, "until": last + timedelta(hours=r.hours)}
        if best is None or (hit["mode"] == "block", hit["until"]) > (best["mode"] == "block", best["until"]):
            best = hit
    if best:
        best["text"] = cooldown_text(best["rule"], best["last"], now)
    return best


async def task_available(session: AsyncSession, task: Task, user_id: int) -> bool:
    code, _ = await task_status(session, task, user_id)
    return code is None


async def gender_hidden_count(session: AsyncSession, user: User) -> int:
    """Сколько активных заданий скрыто, потому что пол не указан."""
    if user.gender:
        return 0
    return (await session.execute(
        select(func.count(Task.id)).where(Task.status == "active", Task.gender.in_(("male", "female")))
    )).scalar_one()


POPULAR_CITIES = list(geo.CITIES)  # подсказки при вводе: города из справочника, крупные первыми


def normalize_city(value: str | None) -> str:
    """«  санкт-петербург », «спб», «Питер» → «Санкт-Петербург»; незнакомый город — с заглавной буквы."""
    v = " ".join(str(value or "").split())[:64]
    return geo.canonical(v) or (v[:1].upper() + v[1:])


async def city_hidden_count(session: AsyncSession, user: User) -> int:
    """Сколько активных заданий привязано к городу, пока сам город не указан."""
    if user.city:
        return 0
    return (await session.execute(
        select(func.count(Task.id)).where(Task.status == "active", Task.city.is_not(None))
    )).scalar_one()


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
    user = await session.get(User, user_id)
    tasks = [t for t in res.scalars() if await task_available(session, t, user_id)]
    city = user.city if user else None
    rot = await rotation(session, tasks)
    return sorted(one_per_title(tasks, city, rot), key=lambda t: (near_km(city, t) is None, rot[t.id], -t.price, t.id))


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
    if await take_blocked_until(session, user_id):
        return None, "take_blocked"
    task = (await session.execute(select(Task).where(Task.id == task_id).with_for_update())).scalar_one_or_none()
    if not task or not await task_available(session, task, user_id):
        return None, "unavailable"
    sub = Submission(task_id=task.id, user_id=user_id, reward=task.price, status="in_progress")
    if text_pool(task):  # каждому — свой текст отзыва из пула
        sub.review_text = await free_text(session, task)
        if sub.review_text is None:
            return None, "unavailable"
    session.add(sub)
    await log_event(session, user_id, "start_task", task.id)
    await session.flush()
    return sub, None


# ---------------------------------------------------------------- пул текстов отзыва
def text_pool(task: Task | None) -> list[str]:
    if not task or not task.ac_texts:
        return []
    try:
        items = json.loads(task.ac_texts)
    except ValueError:
        return []
    return [str(x).strip() for x in items if isinstance(x, str) and str(x).strip()] if isinstance(items, list) else []


def _tnorm(t: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w]+", " ", (t or "").lower().replace("ё", "е"))).strip()


async def used_texts(session: AsyncSession, task: Task) -> set[str]:
    """Тексты, которые уже у кого-то в работе, сданы, приняты или отклонены (отклонённый — сгорел)."""
    rows = (await session.execute(select(Submission.review_text).where(
        Submission.task_id == task.id, Submission.review_text.is_not(None),
        Submission.status.in_(ACTIVE_SUB + ("rejected",))))).scalars().all()
    return {_tnorm(x) for x in rows}


async def free_text(session: AsyncSession, task: Task) -> str | None:
    used = await used_texts(session, task)
    return next((t for t in text_pool(task) if _tnorm(t) not in used), None)


async def texts_state(session: AsyncSession, task: Task) -> dict:
    pool = text_pool(task)
    used = await used_texts(session, task)
    return {"total": len(pool), "free": sum(1 for t in pool if _tnorm(t) not in used)}


def in_pool(text: str, pool: list[str]) -> bool:
    n = _tnorm(text)
    return bool(n) and any(_tnorm(t) == n for t in pool)


def _slot_kept():
    """Отчёт занимает место. Отклонённый и удалённый после приёмки место освобождают — если его не закрыли вручную."""
    return or_(and_(Submission.status.in_(ACTIVE_SUB), or_(Submission.hold_status.is_(None), Submission.hold_status != "failed")),
               and_(Submission.no_refill.is_(True), or_(Submission.status == "rejected", Submission.hold_status == "failed")))


async def taken_count(session: AsyncSession, task: Task) -> int:
    """Сколько мест задания занято."""
    return await _count(session, Submission.task_id == task.id, _slot_kept())


async def refill_kind(session: AsyncSession, task: Task, sub: Submission) -> str:
    """Что будет с местом после отказа: slot — вернётся в ленту (можно не возвращать); text — не вернётся,
    потому что текст сгорел, а других свободных нет; more — без лимита, но каждый берёт свой текст;
    open — задание без лимита и так висит в ленте; off — задание не опубликовано."""
    if task.status != "active":
        return "off"
    pool = text_pool(task)
    if pool and await free_text(session, task) is None:
        return "text"
    if task.total_limit:
        return "slot"
    return "more" if pool else "open"


async def close_slot(session: AsyncSession, sub: Submission, closed: bool) -> bool:
    """Не публиковать место отклонённого (или удалённого после приёмки) отзыва заново — или вернуть его в ленту."""
    if not (sub.status == "rejected" or sub.hold_status == "failed"):
        return False
    sub.no_refill = closed
    await session.flush()
    return True


async def hide_task(session: AsyncSession, user_id: int, task_id: int) -> None:
    if not await session.get(HiddenTask, (user_id, task_id)):
        session.add(HiddenTask(user_id=user_id, task_id=task_id))
        await session.flush()


async def cancel_submission(session: AsyncSession, sub: Submission) -> None:
    if sub.status == "in_progress":
        sub.status = "cancelled"
        await session.flush()


# ---------------------------------------------------------------- отказы от заданий
# В сутки можно отказаться refuse_free раз без последствий; следующий отказ закрывает
# взятие новых заданий на refuse_block_hours часов. Истёкшее по таймеру задание отказом не считается.


async def take_blocked_until(session: AsyncSession, user_id: int) -> datetime | None:
    user = await session.get(User, user_id)
    if user and user.take_block_until and user.take_block_until > utcnow():
        return user.take_block_until
    return None


async def refusals_window(session: AsyncSession, user_id: int) -> int:
    """Отказы за последние сутки, но не раньше конца прошлой паузы — после неё счёт начинается заново."""
    user = await session.get(User, user_id)
    since = utcnow() - timedelta(hours=24)
    if user and user.take_block_until and user.take_block_until > since:
        since = user.take_block_until
    return (await session.execute(
        select(func.count()).select_from(Event).where(
            Event.user_id == user_id, Event.step == "refuse", Event.created_at >= since)
    )).scalar_one()


async def refuse_info(session: AsyncSession, user_id: int) -> dict:
    """Что будет при отказе: сколько бесплатных осталось и на сколько закроется взятие."""
    free = int(await get_num(session, "refuse_free"))
    hours = int(await get_num(session, "refuse_block_hours"))
    used = await refusals_window(session, user_id)
    blocked = await take_blocked_until(session, user_id)
    return {"free_left": max(0, free - used) if hours > 0 else None, "block_hours": hours,
            "blocked_until": blocked}


async def refuse_submission(session: AsyncSession, sub: Submission) -> datetime | None:
    """Исполнитель сам отказался от задания. Возвращает время, до которого брать задания нельзя, если отказ лишний."""
    if sub.status != "in_progress":
        return None
    if sub.gate_step is not None:  # устал ждать проверку этапа — это не отказ, без последствий
        sub.status, sub.gate_step = "cancelled", None
        await log_event(session, sub.user_id, "gate_cancel", sub.task_id)
        await session.flush()
        return None
    info = await refuse_info(session, sub.user_id)
    sub.status = "cancelled"
    await log_event(session, sub.user_id, "refuse", sub.task_id)
    until = None
    if info["block_hours"] > 0 and info["free_left"] == 0:
        until = utcnow() + timedelta(hours=info["block_hours"])
        (await session.get(User, sub.user_id)).take_block_until = until
    await session.flush()
    return until


@dataclass
class StepView:
    position: int
    title: str
    instruction: str
    proof_type: str  # photo / text / any / none
    link: str = ""
    copy_text: str = ""
    gate: bool = False  # проверить этап, прежде чем открыть следующий


async def get_steps(session: AsyncSession, task: Task) -> list[StepView]:
    """Этапы задания. Без явных этапов задание = один этап из его инструкции."""
    rows = (
        await session.execute(select(TaskStep).where(TaskStep.task_id == task.id).order_by(TaskStep.position))
    ).scalars().all()
    if rows:
        last = len(rows) - 1  # последний этап и так уходит на проверку целым отчётом
        return [StepView(i, r.title, r.instruction, r.proof_type, r.link or "", r.copy_text or "", bool(r.gate) and i < last)
                for i, r in enumerate(rows)]
    return [StepView(0, "Выполнить задание", task.instruction, task.proof_type)]


def first_gate(steps: list[StepView]) -> int | None:
    """Первый этап с approve (менеджер проверяет его, прежде чем открыть следующий), если он есть."""
    return next((s.position for s in steps if s.gate), None)


def materials_open(sub: Submission, steps: list[StepView]) -> bool:
    """Ссылку и текст отзыва задания исполнитель видит только после первого «ок» менеджера.
    Этап с approve обычно проверяет аккаунт («пришли скрин профиля»): если выдать ссылку и текст сразу,
    отзыв напишут ещё до проверки. Нужна ссылка раньше — менеджер пишет её прямо в инструкции этапа."""
    g = first_gate(steps)
    return g is None or (sub.step_index > g and (sub.gate_step is None or sub.gate_step > g))


async def set_steps(session: AsyncSession, task: Task, steps: list[dict]) -> None:
    """Полностью заменяет этапы задания. steps: [{title, instruction, proof_type}]"""
    for old in (await session.execute(select(TaskStep).where(TaskStep.task_id == task.id))).scalars():
        await session.delete(old)
    await session.flush()
    for i, st in enumerate(steps):
        session.add(TaskStep(
            task_id=task.id,
            position=i,
            title=str(st.get("title") or f"Этап {i + 1}")[:128],
            instruction=str(st.get("instruction") or "")[:3000],
            proof_type=st.get("proof_type") if st.get("proof_type") in ("photo", "text", "any", "none") else "photo",
            link=str(st.get("link") or "").strip()[:500],
            copy_text=str(st.get("copy_text") or "").strip()[:2000],
            gate=bool(st.get("gate")) and i < len(steps) - 1,
        ))
    if steps:  # для бота и старых экранов: первая инструкция и тип отчёта последнего этапа
        task.instruction = str(steps[0].get("instruction") or "")[:3000]
        task.proof_type = steps[-1].get("proof_type") if steps[-1].get("proof_type") in ("photo", "text", "any") else "any"
    await session.flush()


def check_step_proof(proof_type: str, has_file: bool, has_text: bool) -> str | None:
    if proof_type == "none":
        return None
    if proof_type == "photo" and not has_file:
        return "wrong_type"
    if proof_type == "text" and not has_text:
        return "wrong_type"
    if not has_file and not has_text:
        return "wrong_type"
    return None


async def precheck_step(session: AsyncSession, sub: Submission, task: Task, has_file: bool, has_text: bool) -> str | None:
    """Проверка подтверждения текущего этапа до сохранения: not_active / wrong_type / too_fast:<сек>"""
    if sub.status != "in_progress":
        return "not_active"
    if sub.gate_step is not None:  # этап на проверке — следующий откроется после решения менеджера
        return "step_check"
    steps = await get_steps(session, task)
    idx = min(sub.step_index, len(steps) - 1)
    err = check_step_proof(steps[idx].proof_type, has_file, has_text)
    if err:
        return err
    if idx == len(steps) - 1 and sub.revision_step is None:
        passed = (utcnow() - sub.started_at).total_seconds()
        if passed < task.min_seconds:
            return f"too_fast:{int(task.min_seconds - passed) + 1}"
    return None


async def submit_step(
    session: AsyncSession, sub: Submission, task: Task, file_id: str | None, text: str | None, phash: str | None = None
) -> tuple[str | None, bool]:
    """Подтверждает текущий этап. Возвращает (ошибка, отчёт ушёл на проверку)."""
    err = await precheck_step(session, sub, task, bool(file_id), bool(text))
    if err:
        return err, False
    steps = await get_steps(session, task)
    idx = min(sub.step_index, len(steps) - 1)
    session.add(SubmissionStep(
        submission_id=sub.id, position=idx, title=steps[idx].title,
        proof_file_id=file_id, proof_text=(text or "")[:3500] or None, phash=phash,
    ))
    sub.step_index = idx + 1
    revision = sub.revision_step is not None
    if revision:  # переделан возвращённый этап — остальные уже есть
        sub.step_index = len(steps)
        sub.revision_step = None
    if steps[idx].gate and not revision and sub.step_index < len(steps):
        # этап с проверкой: ждём решения менеджера, таймер на это время стоит
        sub.gate_step, sub.gate_at, sub.gate_reminded, sub.gate_note = idx, utcnow(), False, None
    if file_id:
        sub.proof_file_id = sub.proof_file_id or file_id
    if text:
        sub.proof_text = ((sub.proof_text + "\n\n") if sub.proof_text else "") + (text if len(steps) == 1 else f"[{steps[idx].title}] {text}")
        sub.proof_text = sub.proof_text[:3500]
    finished = sub.step_index >= len(steps)
    if finished:
        sub.status = "submitted"
        sub.submitted_at = utcnow()
        sub.review_stage = 0
        await log_event(session, sub.user_id, "submit", sub.task_id)
        from . import reviewcheck as RC  # автопроверка отзыва на Яндекс Картах через 72 ч
        await RC.schedule_submit(session, sub)
    await session.flush()
    return None, finished


async def submit_proof(
    session: AsyncSession, sub: Submission, task: Task, file_id: str | None, text: str | None
) -> str | None:
    """Совместимость: подтвердить текущий этап. None = принято."""
    err, _ = await submit_step(session, sub, task, file_id, text)
    return err


async def submission_steps(session: AsyncSession, sub_id: int) -> list[SubmissionStep]:
    return list(
        (await session.execute(
            select(SubmissionStep).where(SubmissionStep.submission_id == sub_id).order_by(SubmissionStep.position)
        )).scalars()
    )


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


async def approve_submission(session: AsyncSession, sub_id: int, reviewer_id: int, quality: int | None = None) -> ReviewResult:
    sub = await _lock_submission(session, sub_id)
    if not sub or sub.status != "submitted":
        return ReviewResult(ok=False, submission=sub)
    sub.status = "approved"
    if quality in (0, 1, 2):
        sub.quality = quality
    sub.reviewed_at = utcnow()
    sub.reviewer_id = reviewer_id
    task = await session.get(Task, sub.task_id)
    title = task.title if task else f"#{sub.task_id}"
    reward = Decimal(sub.reward)
    payouts = [Payout(sub.user_id, reward, "task_reward")]
    await change_balance(session, sub.user_id, reward, "task_reward", f"Задание «{title}»", sub.id)
    if task and task.hold_days:  # деньги на балансе, но вывести можно после проверки, что результат на месте
        sub.hold_until = utcnow() + timedelta(days=task.hold_days)
        sub.hold_status = "holding"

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


def snooze_review(sub: Submission, hours: float = 24) -> None:
    """Админ решил подождать: спросим ещё раз через hours часов, если отчёт так и не проверят."""
    sub.review_stage = 1
    sub.review_snooze_until = utcnow() + timedelta(hours=hours)


REVISION_LIMIT = 3  # больше трёх возвратов — уже повод отклонить или поговорить
REVISION_DEFAULT_NOTE = "Переделай этот этап по инструкции"


async def return_for_revision(session: AsyncSession, sub_id: int, reviewer_id: int, step: int, note: str) -> tuple[Submission | None, str | None]:
    """Вернуть один этап на доработку: исполнитель переделывает только его, остальные этапы сохраняются."""
    sub = await _lock_submission(session, sub_id)
    if not sub or sub.status != "submitted":
        return sub, "already_reviewed"
    task = await session.get(Task, sub.task_id)
    steps = await get_steps(session, task)
    if not 0 <= step < len(steps):
        return sub, "bad_field"
    if sub.revisions >= REVISION_LIMIT:
        return sub, "too_many_revisions"
    note = (note or "").strip()[:1000] or REVISION_DEFAULT_NOTE  # без комментария — просто вернуть этап
    if len(note) < 3:
        return sub, "short_text"
    for old in (await session.execute(select(SubmissionStep).where(
            SubmissionStep.submission_id == sub.id, SubmissionStep.position == step))).scalars():
        await session.delete(old)
    sub.status = "in_progress"
    sub.step_index = step
    sub.revision_step = step
    sub.revision_note = note
    sub.revision_at = utcnow()
    sub.revisions += 1
    sub.reminded = False
    sub.reviewer_id = reviewer_id
    await log_event(session, sub.user_id, "revision", sub.task_id)
    await session.flush()
    return sub, None


# ---------------------------------------------------------------- проверка этапа до следующего


async def gate_approve(session: AsyncSession, sub_id: int, reviewer_id: int) -> tuple[Submission | None, str | None]:
    """Этап хороший — открываем исполнителю следующий, таймер начинается заново."""
    sub = await _lock_submission(session, sub_id)
    if not sub or sub.status != "in_progress" or sub.gate_step is None:
        return sub, "already_reviewed"
    sub.gate_step, sub.gate_note, sub.gate_ok_at, sub.reminded = None, None, utcnow(), False
    sub.reviewer_id = reviewer_id
    await log_event(session, sub.user_id, "gate_ok", sub.task_id)
    await session.flush()
    return sub, None


async def gate_redo(session: AsyncSession, sub_id: int, reviewer_id: int, note: str) -> tuple[Submission | None, str | None]:
    """Этап не тот — исполнитель переделывает его же (с комментарием), дальше пока не пускаем."""
    sub = await _lock_submission(session, sub_id)
    if not sub or sub.status != "in_progress" or sub.gate_step is None:
        return sub, "already_reviewed"
    step = sub.gate_step
    for old in (await session.execute(select(SubmissionStep).where(
            SubmissionStep.submission_id == sub.id, SubmissionStep.position == step))).scalars():
        await session.delete(old)
    sub.step_index, sub.gate_step = step, None
    sub.gate_note = (note or "").strip()[:1000] or REVISION_DEFAULT_NOTE
    sub.gate_ok_at, sub.reminded, sub.reviewer_id = utcnow(), False, reviewer_id
    await log_event(session, sub.user_id, "gate_redo", sub.task_id)
    await session.flush()
    return sub, None


async def gate_reject(session: AsyncSession, sub_id: int, reviewer_id: int, reason: str) -> ReviewResult:
    """Этап провален совсем — задание закрывается отказом, как обычный отклонённый отчёт."""
    sub = await _lock_submission(session, sub_id)
    if not sub or sub.status != "in_progress" or sub.gate_step is None:
        return ReviewResult(ok=False, submission=sub)
    task = await session.get(Task, sub.task_id)
    if sub.review_text and task and not materials_open(sub, await get_steps(session, task)):
        sub.review_text = None  # текст отзыва ему так и не показали — вернётся в пул, его получит следующий
    sub.status, sub.submitted_at, sub.gate_step = "submitted", utcnow(), None
    await session.flush()
    return await reject_submission(session, sub_id, reviewer_id, reason)


async def gates_waiting(session: AsyncSession, owner_id=None) -> list[Submission]:
    """Этапы, которые ждут проверки. owner_id — как у отчётов: id менеджера, mine / managers / all или None (все)."""
    q = select(Submission).where(Submission.status == "in_progress", Submission.gate_step.is_not(None))
    return list((await session.execute(_owned(q, owner_id).order_by(Submission.gate_at))).scalars())


REVIEW_DAYS_MAX = 10


async def review_days_for(session: AsyncSession, task: Task | None) -> int:
    """Срок проверки отчёта по заданию: свой у задания или общий из настроек, от 1 до 10 дней."""
    if task is not None and task.review_days:
        days = task.review_days
    else:
        if "review_days" not in session.info:  # общую настройку читаем один раз за запрос
            session.info["review_days"] = int(await get_num(session, "review_days") or 3)
        days = session.info["review_days"]
    return max(1, min(REVIEW_DAYS_MAX, days))


async def stale_reviews(session: AsyncSession) -> dict[str, list[Submission]]:
    """Зависшие проверки, раз в полчаса: менеджеру — напоминание; когда срок проверки вышел — админу вопрос
    с кнопками (или автопринятие, если оно включено). Срок у каждого задания свой: out["days"][sub.id]."""
    remind_h = float(await get_num(session, "review_remind_hours")) or 24
    auto = await get_num(session, "auto_approve") > 0
    now = utcnow()
    out: dict = {"remind": [], "decide": [], "auto": [], "days": {}}
    subs = (await session.execute(select(Submission).where(Submission.status == "submitted"))).scalars().all()
    for sub in subs:
        days = await review_days_for(session, await session.get(Task, sub.task_id))
        out["days"][sub.id] = days
        hours = (now - (sub.submitted_at or sub.started_at)).total_seconds() / 3600
        if hours >= days * 24:
            if auto:
                out["auto"].append(sub)
            elif sub.review_stage < 3 and (sub.review_snooze_until is None or now >= sub.review_snooze_until):
                sub.review_stage = 3
                out["decide"].append(sub)
        elif sub.review_stage < 1 and hours >= remind_h:
            sub.review_stage = 1
            out["remind"].append(sub)
    await session.flush()
    return out


async def step_funnel(session: AsyncSession, task: Task) -> list[dict]:
    """Где бросают: сколько человек дошли до каждого этапа и сколько сдали отчёт."""
    steps = await get_steps(session, task)
    rows = (await session.execute(select(Submission.step_index, Submission.status).where(Submission.task_id == task.id))).all()
    total = len(rows)
    sent = sum(1 for _, st in rows if st in ("submitted", "approved", "rejected"))
    out = []
    for i, s in enumerate(steps):
        reached = total if i == 0 else sum(1 for idx, st in rows if idx >= i or st in ("submitted", "approved", "rejected"))
        out.append({"title": s.title, "reached": reached})
    out.append({"title": "Сдали отчёт", "reached": sent})
    return out


VIEWS = ("mine", "managers", "all")


def _manager_ids():
    return select(User.id).where(User.role == "manager")


def view_cond(view):
    """Чьи задания: "all" / None — все; "mine" — админские (без автора или автор не менеджер);
    "managers" — всех менеджеров; число — одного менеджера (или свои у менеджера)."""
    if view is None or view == "all":
        return None
    if view == "mine":
        return or_(Task.created_by.is_(None), Task.created_by.not_in(_manager_ids()))
    if view == "managers":
        return Task.created_by.in_(_manager_ids())
    return Task.created_by == int(view)


def _owned(q, owner_id):
    """owner_id — вид из view_cond: None/"all", "mine", "managers" или id менеджера."""
    cond = view_cond(owner_id)
    if cond is None:
        return q
    return q.join(Task, Task.id == Submission.task_id).where(cond)


async def next_for_review(session: AsyncSession, after_id: int = 0, owner_id: int | None = None) -> Submission | None:
    q = select(Submission).where(Submission.status == "submitted", Submission.id > after_id)
    res = await session.execute(_owned(q, owner_id).order_by(Submission.id).limit(1))
    return res.scalars().first()


async def count_for_review(session: AsyncSession, owner_id: int | None = None) -> int:
    q = select(func.count(Submission.id)).where(Submission.status == "submitted")
    return (await session.execute(_owned(q, owner_id))).scalar_one()


async def recent_reviewed(session: AsyncSession, limit: int = 10, owner_id: int | None = None) -> list[Submission]:
    q = select(Submission).where(Submission.status.in_(("approved", "rejected")))
    res = await session.execute(_owned(q, owner_id).order_by(Submission.reviewed_at.desc()).limit(limit))
    return list(res.scalars())


def owner_scope(user: User, admin_ids: set[int]) -> int | None:
    """Чьи задания видит сотрудник: админ все (None), менеджер свои."""
    return None if is_admin(user, admin_ids) else user.id


def review_scope(user: User, admin_ids: set[int]):
    """Чьи отчёты и чаты по умолчанию: админ — свои (задания не менеджеров), менеджер — свои.
    Отчёты менеджеров админ смотрит отдельно, чтобы не путать со своими."""
    return "mine" if is_admin(user, admin_ids) else user.id


async def is_admin_task(session: AsyncSession, task: Task) -> bool:
    """Задание админское: без автора или автор не менеджер."""
    if not task.created_by:
        return True
    owner = await session.get(User, task.created_by)
    return not owner or owner.role != "manager"


async def work_nick(session: AsyncSession) -> str | None:
    """Рабочий ник админа из настроек (без @)."""
    v = (await get_setting(session, "work_username")).strip().lstrip("@")
    return v if v and v != "-" else None


def public_nick(u: User | None, work: str | None = None, admin: bool = False) -> str | None:
    """Ник сотрудника, который видят исполнители: у админа — рабочий из настроек, иначе свой; «-» — без ника."""
    if not u:
        return None
    if u.public_username:
        return None if u.public_username == "-" else u.public_username
    if admin and work:
        return work
    return u.username


def can_manage_task(user: User, task: Task | None, admin_ids: set[int]) -> bool:
    if task is None:
        return False
    return is_admin(user, admin_ids) or (user.role == "manager" and task.created_by == user.id)


TIMEOUT_MIN, TIMEOUT_MAX = 5, 1440  # свой таймер задания: от 5 минут до суток


async def timeout_for(session: AsyncSession, task: Task | None) -> int:
    """Сколько минут у исполнителя на задание после «Взять»: свой таймер задания или общий из настроек."""
    if task is not None and task.timeout_min:
        return int(task.timeout_min)
    return int(await get_num(session, "task_timeout_min")) or 60


def started_clock(sub: Submission) -> datetime:
    """С какого момента идёт таймер на задание: старт, возврат на доработку или решение по этапу."""
    return max(sub.started_at, sub.revision_at or sub.started_at, sub.gate_ok_at or sub.started_at)


async def expire_overdue(session: AsyncSession) -> tuple[list[Submission], list[Submission]]:
    """Возвращает (кому напомнить, что просрочено). Вызывается планировщиком раз в минуту."""
    general = int(await get_num(session, "task_timeout_min")) or 60
    now = utcnow()
    subs = list((await session.execute(select(Submission).where(Submission.status == "in_progress"))).scalars())
    ids = {s.task_id for s in subs}
    own = dict((await session.execute(select(Task.id, Task.timeout_min).where(Task.id.in_(ids)))).all()) if ids else {}
    remind, expired = [], []
    for sub in subs:
        if sub.gate_step is not None:  # ждёт проверки этапа — не его вина, таймер стоит
            continue
        timeout = own.get(sub.task_id) or general  # у задания может быть свой таймер
        age = now - started_clock(sub)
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


PAYOUT_METHODS = {"card": "Карта или СБП", "stars": "Telegram Stars", "crypto": "CryptoBot (USDT)"}
CRYPTO_ASSET = "USDT"
USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{4,31}$")


async def live_methods(session: AsyncSession) -> set[str]:
    """Какими способами сейчас можно выводить: карта всегда, звёзды и крипта — если включены."""
    from . import cryptopay
    out = {"card"}
    if await get_num(session, "stars_enabled") > 0 and await get_num(session, "stars_rub_rate") > 0:
        out.add("stars")
    if cryptopay.enabled() and await get_num(session, "crypto_enabled") > 0:
        out.add("crypto")
    return out


async def min_withdraw_for(session: AsyncSession, method: str = "card") -> Decimal:
    """Минимальная сумма заявки для способа вывода. У звёзд и крипты своя, 0 — как для карты."""
    base = await get_num(session, "min_withdraw")
    if method in ("stars", "crypto"):
        own = await get_num(session, f"min_withdraw_{method}")
        if own > 0:
            return own
    return base


async def min_withdraw_lowest(session: AsyncSession) -> Decimal:
    """С какой суммы можно вывести хоть каким-то способом — для «до вывода осталось»."""
    return min([await min_withdraw_for(session, m) for m in await live_methods(session)])


async def stars_for(session: AsyncSession, rub: Decimal) -> int:
    rate = await get_num(session, "stars_rub_rate")
    return int(Decimal(rub) / rate) if rate > 0 else 0


# ---------------------------------------------------------------- удержание: проверка, что отзыв на месте
HOLD_OPEN = ("holding", "confirm", "check")
HOLD_CONFIRM_HOURS = 48  # столько ждём свежий скрин от исполнителя, потом решает менеджер


async def held_amount(session: AsyncSession, user_id: int) -> Decimal:
    """Сколько на балансе ждёт проверки (вывести пока нельзя)."""
    v = (await session.execute(select(func.coalesce(func.sum(Submission.reward), 0)).where(
        Submission.user_id == user_id, Submission.status == "approved", Submission.hold_status.in_(HOLD_OPEN)))).scalar_one()
    return Decimal(v)


async def holds_of(session: AsyncSession, user_id: int) -> list[Submission]:
    return list((await session.execute(select(Submission).where(
        Submission.user_id == user_id, Submission.status == "approved", Submission.hold_status.in_(HOLD_OPEN))
        .order_by(Submission.hold_until))).scalars())


def links_in(text: str | None) -> list[str]:
    return re.findall(r"https?://\S+", text or "")


async def due_holds(session: AsyncSession) -> tuple[list[Submission], list[Submission]]:
    """(срок удержания вышел — проверить; исполнитель не прислал скрин за 48 ч — к менеджеру)."""
    now = utcnow()
    due = list((await session.execute(select(Submission).where(
        Submission.status == "approved", Submission.hold_status == "holding", Submission.hold_until <= now))).scalars())
    silent = list((await session.execute(select(Submission).where(
        Submission.status == "approved", Submission.hold_status == "confirm",
        Submission.hold_until <= now - timedelta(hours=HOLD_CONFIRM_HOURS)))).scalars())
    return due, silent


async def hold_confirm(session: AsyncSession, sub: Submission, photo_id: int | None, note: str = "") -> None:
    """Исполнитель прислал свежий скрин — решает менеджер."""
    sub.hold_photo_id = photo_id or sub.hold_photo_id
    sub.hold_note = (note or "").strip()[:300] or sub.hold_note
    sub.hold_status = "check"
    await session.flush()


async def hold_resolve(session: AsyncSession, sub_id: int, ok: bool, by_id: int | None) -> Submission | None:
    """Менеджер: отзыв на месте — деньги свободны; удалён — оплату за задание списываем."""
    sub = (await session.execute(select(Submission).where(Submission.id == sub_id).with_for_update())).scalar_one_or_none()
    if not sub or sub.hold_status not in HOLD_OPEN:
        return None
    sub.hold_status = "ok" if ok else "failed"
    if not ok:
        task = await session.get(Task, sub.task_id)
        await change_balance(session, sub.user_id, -Decimal(sub.reward), "hold_fail",
                             f"Отзыв удалён: «{task.title if task else sub.task_id}»", sub.id)
    if by_id:
        await log_event(session, by_id, "hold_ok" if ok else "hold_fail", sub.task_id)
    await session.flush()
    return sub


async def locked_bonus(session: AsyncSession, user_id: int) -> Decimal:
    """Приветственный бонус нельзя вывести, пока нет ни одного принятого задания."""
    if await get_num(session, "welcome_bonus_lock") <= 0:
        return Decimal(0)
    if await _count(session, Submission.user_id == user_id, Submission.status == "approved"):
        return Decimal(0)
    val = (await session.execute(
        select(func.coalesce(func.sum(Transaction.amount), 0)).where(Transaction.user_id == user_id, Transaction.kind == "welcome")
    )).scalar_one()
    return Decimal(val or 0)


async def create_withdrawal(
    session: AsyncSession, user_id: int, amount: Decimal, method: str = "card", target: str | None = None
) -> tuple[Withdrawal | None, str | None]:
    """card — на реквизиты из профиля; stars — звёзды на @username (target или свой);
    crypto — USDT через CryptoBot на Telegram ID, курс берётся в момент выплаты."""
    if method not in PAYOUT_METHODS:
        return None, "bad_method"
    if method not in await live_methods(session):
        return None, "method_soon"
    user = (await session.execute(select(User).where(User.id == user_id).with_for_update())).scalar_one()
    asset, coins = "RUB", amount
    if method == "card":
        if not user.payout_details:
            return None, "no_details"
        details = user.payout_details
    elif method == "stars":
        name = str(target or user.username or "").strip().lstrip("@")
        if not USERNAME_RE.match(name):
            return None, "no_username"
        asset, coins = "XTR", Decimal(await stars_for(session, amount))
        if coins < 1:
            return None, "too_small"
        details = f"@{name}"
    else:
        asset, coins = CRYPTO_ASSET, None
        details = f"CryptoBot, Telegram ID {user_id}"
    if await pending_withdrawal(session, user_id):
        return None, "has_pending"
    if amount < await min_withdraw_for(session, method):
        return None, "too_small"
    if amount > Decimal(user.balance):
        return None, "too_big"
    if amount > Decimal(user.balance) - await locked_bonus(session, user_id) - await held_amount(session, user_id):
        return None, "bonus_locked"
    w = Withdrawal(user_id=user_id, amount=amount, details=details, method=method,
                   payout_asset=asset, payout_amount=coins)
    session.add(w)
    await session.flush()
    days = float(await get_num(session, "manager_payout_days")) or 3
    for payer, part in await payout_shares(session, user_id, amount):
        session.add(PayoutPart(withdrawal_id=w.id, payer_id=payer, amount=part,
                               due_at=utcnow() + timedelta(days=days) if payer and method == "card" else None))
    await change_balance(session, user_id, -amount, "withdraw", f"Заявка на вывод #{w.id}")
    await log_event(session, user_id, "withdraw")
    return w, None


# ---------------------------------------------------------------- кто платит: менеджеры за свои задания

PART_DONE = ("paid", "owed", "settled")


async def payout_shares(session: AsyncSession, user_id: int, amount: Decimal) -> list[tuple[int | None, Decimal]]:
    """Делим вывод: каждый менеджер платит за принятые задания у него, которые ещё не попали в прошлые выводы;
    остаток (задания админа, бонусы, рефералка) — админ (None)."""
    mgr = _manager_ids()
    earned = dict((await session.execute(
        select(Task.created_by, func.sum(Submission.reward)).join(Task, Task.id == Submission.task_id)
        .where(Submission.user_id == user_id, Submission.status == "approved", Task.created_by.in_(mgr),
               or_(Submission.hold_status.is_(None), Submission.hold_status != "failed"))
        .group_by(Task.created_by))).all())
    taken = dict((await session.execute(
        select(PayoutPart.payer_id, func.sum(PayoutPart.amount)).join(Withdrawal, Withdrawal.id == PayoutPart.withdrawal_id)
        .where(Withdrawal.user_id == user_id, PayoutPart.payer_id.is_not(None), PayoutPart.status != "canceled")
        .group_by(PayoutPart.payer_id))).all())
    out, left = [], Decimal(amount)
    owed = sorted(((m, Decimal(e) - Decimal(taken.get(m) or 0)) for m, e in earned.items()), key=lambda x: (-x[1], x[0]))
    for m, rest in owed:
        if left <= 0 or rest <= 0:
            continue
        part = min(rest, left)
        out.append((m, part))
        left -= part
    if left > 0:
        out.append((None, left))
    return out


async def admin_contact(session: AsyncSession, admin_ids: set[int]) -> str:
    """Кому менеджер скидывает деньги: рабочий ник админа, контакт поддержки или ник первого админа."""
    nick = await work_nick(session)
    if nick:
        return "@" + nick
    contact = (await get_setting(session, "support_contact")).strip()
    if contact:
        return contact
    for aid in sorted(admin_ids):
        u = await session.get(User, aid)
        if u and u.username:
            return "@" + u.username
    return "админу"


async def withdrawal_parts(session: AsyncSession, w_id: int) -> list[PayoutPart]:
    return list((await session.execute(
        select(PayoutPart).where(PayoutPart.withdrawal_id == w_id).order_by(PayoutPart.payer_id.is_(None), PayoutPart.id))).scalars())


async def _finish_if_done(session: AsyncSession, w: Withdrawal, by_id: int) -> bool:
    """Заявка выплачена, когда не осталось частей в ожидании."""
    if w.status != "pending":
        return False
    if any(p.status == "pending" for p in await withdrawal_parts(session, w.id)):
        return False
    w.status, w.processed_at, w.processed_by = "paid", utcnow(), by_id
    return True


async def pay_part(session: AsyncSession, part_id: int, actor: User, actor_is_admin: bool
                   ) -> tuple[PayoutPart | None, Withdrawal | None, bool, str | None]:
    """Отметить часть выплаченной. Менеджер — свою; админ — свою или за менеджера (тогда менеджер ему должен).
    Возвращает (часть, заявка, заявка закрыта целиком, ошибка)."""
    part = (await session.execute(select(PayoutPart).where(PayoutPart.id == part_id).with_for_update())).scalar_one_or_none()
    if not part:
        return None, None, False, "not_found"
    w = (await session.execute(select(Withdrawal).where(Withdrawal.id == part.withdrawal_id).with_for_update())).scalar_one()
    if part.status != "pending" or w.status != "pending":
        return part, w, False, "already_processed"
    if part.payer_id == actor.id:
        part.status = "paid"
    elif actor_is_admin:
        part.status = "owed" if part.payer_id else "paid"
    else:
        return part, w, False, "forbidden"
    part.paid_at, part.paid_by = utcnow(), actor.id
    await session.flush()
    done = await _finish_if_done(session, w, actor.id)
    await session.flush()
    return part, w, done, None


async def settle_parts(session: AsyncSession, part_ids: list[int]) -> list[PayoutPart]:
    """Админ получил от менеджера деньги за выплаты, которые сделал вместо него."""
    parts = list((await session.execute(
        select(PayoutPart).where(PayoutPart.id.in_(part_ids), PayoutPart.status == "owed").with_for_update())).scalars())
    for p in parts:
        p.status, p.settled_at = "settled", utcnow()
    await session.flush()
    return parts


async def manager_payouts(session: AsyncSession, manager_id: int) -> dict:
    """Что менеджер должен выплатить исполнителям и сколько вернуть админу."""
    rows = (await session.execute(
        select(PayoutPart, Withdrawal).join(Withdrawal, Withdrawal.id == PayoutPart.withdrawal_id)
        .where(PayoutPart.payer_id == manager_id, PayoutPart.status.in_(("pending", "owed", "paid", "settled")))
        .order_by(PayoutPart.id.desc()).limit(200))).all()
    return {"to_pay": [(p, w) for p, w in rows if p.status == "pending" and w.status == "pending"],
            "owed": [(p, w) for p, w in rows if p.status == "owed"],
            "done": [(p, w) for p, w in rows if p.status in ("paid", "settled")][:30]}


async def overdue_parts(session: AsyncSession) -> list[PayoutPart]:
    """Менеджер не выплатил на карту в срок — сказать админу (один раз)."""
    return list((await session.execute(
        select(PayoutPart).join(Withdrawal, Withdrawal.id == PayoutPart.withdrawal_id)
        .where(PayoutPart.status == "pending", PayoutPart.payer_id.is_not(None), PayoutPart.escalated.is_(False),
               PayoutPart.due_at.is_not(None), PayoutPart.due_at < utcnow(), Withdrawal.status == "pending"))).scalars())


async def process_withdrawal(session: AsyncSession, w_id: int, admin_id: int, paid: bool,
                             payout_amount: Decimal | None = None, payout_ref: str | None = None) -> Withdrawal | None:
    """Админ выплатил заявку целиком (или отклонил). Части менеджеров, которые админ оплатил за них, — их долг админу.
    Отклонить нельзя, если менеджер уже выплатил свою часть."""
    w = (await session.execute(select(Withdrawal).where(Withdrawal.id == w_id).with_for_update())).scalar_one_or_none()
    if not w or w.status != "pending":
        return None
    parts = await withdrawal_parts(session, w.id)
    if not paid and any(p.status in PART_DONE for p in parts):
        return None
    now = utcnow()
    for p in parts:
        if p.status == "pending":
            p.status = "canceled" if not paid else ("owed" if p.payer_id else "paid")
            if paid:
                p.paid_at, p.paid_by = now, admin_id
    w.status = "paid" if paid else "rejected"
    if paid and payout_amount is not None:
        w.payout_amount = payout_amount
    if paid and payout_ref:
        w.payout_ref = payout_ref
    w.processed_at = now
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
        "in_work": rows.get("in_progress", 0),
        "slots": await _count(session, Submission.task_id == task_id, _slot_kept()),
        "completion": round(sent / taken * 100) if taken else 0,
        "today": await _count(session, Submission.task_id == task_id, Submission.started_at >= local_day_start_utc()),
    }


async def broadcast_targets(session: AsyncSession) -> list[int]:
    res = await session.execute(
        select(User.id).where(and_(User.is_banned.is_(False), User.bot_blocked.is_(False)))
    )
    return list(res.scalars())


async def friends_list(session: AsyncSession, user_id: int, limit: int = 50) -> list[dict]:
    """Рефералы 1 и 2 уровня и сколько каждый принёс пользователю."""
    earned = dict(
        (
            await session.execute(
                select(Submission.user_id, func.sum(Transaction.amount))
                .join(Submission, Submission.id == Transaction.submission_id)
                .where(Transaction.user_id == user_id, Transaction.kind.in_(("ref_l1", "ref_l2")))
                .group_by(Submission.user_id)
            )
        ).all()
    )
    l1 = list(
        (await session.execute(select(User).where(User.referrer_id == user_id).order_by(User.created_at.desc()).limit(limit))).scalars()
    )
    l2 = list(
        (
            await session.execute(
                select(User).where(User.referrer_id.in_([u.id for u in l1] or [-1])).order_by(User.created_at.desc()).limit(limit)
            )
        ).scalars()
    )
    names = {u.id: u.full_name for u in l1}
    out = []
    for level, users in ((1, l1), (2, l2)):
        for u in users:
            done = await _count(session, Submission.user_id == u.id, Submission.status == "approved")
            out.append({
                "name": (u.full_name or "Без имени")[:40],
                "level": level,
                "via": names.get(u.referrer_id, "") if level == 2 else "",
                "tasks": done,
                "earned": float(Decimal(earned.get(u.id, 0) or 0)),
            })
    out.sort(key=lambda x: (-x["earned"], x["level"]))
    return out[:limit]


TICKET_CATEGORIES = {"bug": "Баг", "question": "Вопрос", "manager": "Жалоба на менеджера", "worker": "Жалоба на исполнителя"}


async def open_ticket(
    session: AsyncSession, user_id: int, text: str, category: str = "question",
    task_id: int | None = None, target_user_id: int | None = None, photo_id: int | None = None,
) -> Ticket:
    if category not in TICKET_CATEGORIES:
        category = "question"
    if task_id and target_user_id is None and category == "manager":
        task = await session.get(Task, task_id)
        target_user_id = task.created_by if task else None
    t = Ticket(user_id=user_id, text=text[:3500], category=category, task_id=task_id, target_user_id=target_user_id)
    session.add(t)
    await session.flush()
    session.add(TicketMessage(ticket_id=t.id, sender_id=user_id, from_admin=False, text=text[:3500], photo_id=photo_id))
    await session.flush()
    return t


async def ticket_add(session: AsyncSession, ticket: Ticket, sender_id: int, text: str, from_admin: bool,
                     photo_id: int | None = None) -> TicketMessage:
    m = TicketMessage(ticket_id=ticket.id, sender_id=sender_id, from_admin=from_admin, text=(text or "").strip()[:3500],
                      photo_id=photo_id)
    session.add(m)
    ticket.status = "answered" if from_admin else "open"
    if from_admin:
        ticket.answered_at = utcnow()
    await session.flush()
    return m


async def ticket_messages(session: AsyncSession, ticket_id: int) -> list[TicketMessage]:
    return list((await session.execute(
        select(TicketMessage).where(TicketMessage.ticket_id == ticket_id).order_by(TicketMessage.id)
    )).scalars())


async def complaints_count(session: AsyncSession, user_id: int) -> int:
    return (await session.execute(select(func.count(Ticket.id)).where(Ticket.target_user_id == user_id))).scalar_one()


# ---------------------------------------------------------------- шаблоны заданий

TEMPLATE_FIELDS = ("title", "category", "description", "price", "duration_min", "daily_limit", "total_limit",
                   "repeat_hours", "min_seconds", "per_user_limit", "gender", "city", "city_radius", "min_level", "icon_id", "cd_hours", "cd_scope", "hold_days", "min_quality", "ac_url", "ac_text", "ac_texts", "steps", "timeout_min",
                   "platform")  # platform — площадка шаблона (yandex / 2gis / google) для кнопок быстрого создания

BOT_USERNAME = ""  # заполняется при запуске (bot.get_me) — для ссылки на бота в шаблонах


def staff_name(task) -> str:
    """Как задание называется для менеджера: «название для себя», если задано, иначе обычное."""
    return (getattr(task, "staff_title", "") or "").strip() or task.title


def fill_bot(value):
    """{бот} в текстах шаблона → ссылка на нашего бота."""
    link = f"t.me/{BOT_USERNAME}" if BOT_USERNAME else "ссылка на бота"
    if isinstance(value, str):
        return value.replace("{бот}", link)
    if isinstance(value, list):
        return [fill_bot(v) for v in value]
    if isinstance(value, dict):
        return {k: fill_bot(v) for k, v in value.items()}
    return value


PROMO_TIKTOK = {"name": "Ролик в TikTok о боте", "hint": "Исполнитель снимает и выкладывает ролик про наш бот",
                "data": {
    "title": "Снять ролик в TikTok про наш бот", "category": "Продвижение", "price": "300",
    "duration_min": 30, "per_user_limit": 1, "min_seconds": 120, "review_days": 3,
    "description": "Сними короткий ролик о нашем боте и выложи в TikTok. Платим за честный ролик "
                   "с отметкой рекламы и ссылкой на бота.",
    "steps": [
        {"title": "Сними ролик", "proof": "none", "instruction":
            "Ролик на 15–60 секунд о нашем боте. Проще всего — запись экрана телефона: открой бота {бот}, "
            "покажи список заданий, одно задание и кошелёк. Можно и слайд-шоу из скриншотов.\n"
            "Расскажи своими словами, что это за бот и сколько ты в нём получил. Говори только о том, что было у тебя."},
        {"title": "Опубликуй в TikTok", "proof": "none", "instruction":
            "Аккаунт должен быть открытым. В описание ролика вставь:\n"
            "[[Платят за простые задания: опросы, оценка дизайна, тесты приложений. Бот: {бот}]]\n"
            "Можно добавить свою ссылку из раздела «Друзья» — будешь получать процент с заданий приглашённых.\n"
            "Перед публикацией включи «Раскрытие информации о контенте» → «Брендированный контент»: "
            "так ролик честно помечен как реклама, и TikTok его не скроет."},
        {"title": "Ссылка на ролик", "proof": "text", "instruction":
            "Пришли ссылку на опубликованный ролик. Не удаляй его минимум 14 дней."},
        {"title": "Скриншот ролика", "proof": "photo", "instruction":
            "Скриншот ролика в твоём профиле, чтобы было видно описание со ссылкой."},
    ]}}


async def seed_promo_task(session: AsyncSession, owner_id: int | None) -> Task | None:
    """Один раз кладём черновик «ролик в TikTok» в админку — проверить и опубликовать одной кнопкой."""
    if not owner_id or await get_setting(session, "seed_promo_tiktok") == "1":
        return None
    d = fill_bot(PROMO_TIKTOK["data"])
    task = Task(title=d["title"], category=d["category"], description=d["description"],
                price=Decimal(d["price"]), duration_min=d["duration_min"], per_user_limit=d["per_user_limit"],
                min_seconds=d["min_seconds"], review_days=d["review_days"], status="draft", created_by=owner_id,
                instruction="", proof_type="any")
    session.add(task)
    await session.flush()
    await set_steps(session, task, [{"title": s["title"], "instruction": s["instruction"], "proof_type": s["proof"]}
                                    for s in d["steps"]])
    await set_setting(session, "seed_promo_tiktok", "1")
    return task


async def list_templates(session: AsyncSession, user: User, admin_ids: set[int]) -> list[dict]:
    q = select(TaskTemplate).where((TaskTemplate.owner_id == user.id) | (TaskTemplate.owner_id.is_(None)))
    rows = (await session.execute(q.order_by(TaskTemplate.id.desc()))).scalars().all()
    # только шаблоны, которые сделали люди: свои и общие (встроенных больше нет — понадобится, создадут сами)
    out = []
    for r in rows:
        try:
            data = json.loads(r.data)
        except ValueError:
            continue
        out.insert(0, {"id": r.id, "name": r.name, "data": data, "builtin": False,
                       "mine": r.owner_id == user.id, "shared": r.owner_id is None})
    return out


async def delete_task(session: AsyncSession, task_id: int) -> tuple[str | None, dict]:
    """Удалить задание. Если по нему никому не платили — стирается целиком. Если были принятые или отклонённые
    отчёты — пропадает отовсюду (status=deleted), а в базе остаются только эти отчёты: без них сломаются
    балансы и история выплат. Непроверенные отчёты блокируют удаление, начатые — отменяются."""
    task = (await session.execute(select(Task).where(Task.id == task_id).with_for_update())).scalar_one_or_none()
    if not task or task.status == "deleted":
        return "not_found", {}
    pending = await _count(session, Submission.task_id == task.id, Submission.status == "submitted")
    if pending:
        return "task_has_pending", {"count": pending}
    subs = (await session.execute(select(Submission).where(Submission.task_id == task.id))).scalars().all()
    keep = [s for s in subs if s.status in ("approved", "rejected")]
    drop = [s for s in subs if s.status not in ("approved", "rejected")]
    if drop:  # сначала всё, что ссылается на отчёт (этапы, автопроверки отзыва), потом сами отчёты
        ids = [s.id for s in drop]
        await session.execute(delete(SubmissionStep).where(SubmissionStep.submission_id.in_(ids)))
        await session.execute(delete(ReviewCheck).where(ReviewCheck.submission_id.in_(ids)))
        for s in drop:
            await session.delete(s)
        await session.flush()
    await session.execute(delete(Message).where(Message.task_id == task.id))
    await session.execute(delete(HiddenTask).where(HiddenTask.task_id == task.id))
    if keep:
        task.status = "deleted"
        await session.flush()
        return None, {"full": False, "kept": len(keep)}
    await session.execute(delete(TaskStep).where(TaskStep.task_id == task.id))
    await session.flush()
    await session.delete(task)
    await session.flush()
    return None, {"full": True, "kept": 0}


async def share_template(session: AsyncSession, tpl_id: int, admin_id: int, shared: bool) -> TaskTemplate | None:
    """Админ делает свой шаблон общим (видят все менеджеры) или забирает обратно себе."""
    t = await session.get(TaskTemplate, tpl_id)
    if not t or not (t.owner_id is None or t.owner_id == admin_id):
        return None
    t.owner_id = None if shared else admin_id
    await session.flush()
    return t


async def update_template(session: AsyncSession, tpl_id: int, user_id: int, is_admin: bool, name: str,
                          data: dict) -> TaskTemplate | None:
    """Поменять шаблон: свой — всегда, общий — только админ."""
    t = await session.get(TaskTemplate, tpl_id)
    if not t or not (t.owner_id == user_id or (t.owner_id is None and is_admin)):
        return None
    t.name = name.strip()[:64] or t.name
    t.data = json.dumps(_tpl_clean(data), ensure_ascii=False, default=str)
    await session.flush()
    return t


def _tpl_clean(data: dict) -> dict:
    """Только поля задания; площадка — одна из трёх или никакой (тогда её угадают по ссылке и названию)."""
    clean = {k: data[k] for k in TEMPLATE_FIELDS if k in data}
    if clean.get("platform") not in ("yandex", "2gis", "google"):
        clean.pop("platform", None)
    return clean


async def save_template(session: AsyncSession, owner_id: int | None, name: str, data: dict) -> TaskTemplate:
    clean = _tpl_clean(data)
    t = TaskTemplate(owner_id=owner_id, name=name.strip()[:64] or "Шаблон", data=json.dumps(clean, ensure_ascii=False, default=str))
    session.add(t)
    await session.flush()
    return t


# ---------------------------------------------------------------- рейтинг и аналитика менеджеров


async def rate_manager(session: AsyncSession, sub_id: int, user_id: int, stars: int) -> bool:
    sub = await session.get(Submission, sub_id)
    if not sub or sub.user_id != user_id or sub.status not in ("approved", "rejected") or sub.worker_rating:
        return False
    if not 1 <= stars <= 5:
        return False
    sub.worker_rating = stars
    sub.rating_status = "pending"  # в рейтинг менеджера попадёт после проверки админом
    sub.rating_at = utcnow()
    await session.flush()
    return True


async def moderate_rating(session: AsyncSession, sub_id: int, approve: bool) -> Submission | None:
    """Админ принимает оценку (идёт в рейтинг менеджера) или отклоняет (не учитывается)."""
    sub = await session.get(Submission, sub_id)
    if not sub or not sub.worker_rating:
        return None
    sub.rating_status = "approved" if approve else "rejected"
    await session.flush()
    return sub


async def manager_stats(session: AsyncSession, owner_id: int | None, days: int | None = None) -> dict:
    """Сводка по заданиям одного менеджера (owner_id) или по заданиям без владельца (None = создал бот/админ).
    days — только отчёты, проверенные за последние N дней (для аналитики по периоду)."""
    own = Task.created_by == owner_id if owner_id is not None else Task.created_by.is_(None)
    owner_cond = own
    if days:
        owner_cond = and_(own, or_(Submission.reviewed_at.is_(None), Submission.reviewed_at >= utcnow() - timedelta(days=days)))
    base = select(func.count(Submission.id)).join(Task, Task.id == Submission.task_id).where(owner_cond)

    async def cnt(*conds) -> int:
        return (await session.execute(base.where(*conds))).scalar_one()

    approved = await cnt(Submission.status == "approved")
    rejected = await cnt(Submission.status == "rejected")
    rating = (
        await session.execute(
            select(func.avg(Submission.worker_rating), func.count(Submission.worker_rating))
            .join(Task, Task.id == Submission.task_id)
            .where(owner_cond, Submission.worker_rating.is_not(None), Submission.rating_status == "approved")
        )
    ).one()
    paid = (
        await session.execute(
            select(func.coalesce(func.sum(Submission.reward), 0))
            .join(Task, Task.id == Submission.task_id)
            .where(owner_cond, Submission.status == "approved")
        )
    ).scalar_one()
    reviewed = (
        await session.execute(
            select(Submission.submitted_at, Submission.reviewed_at)
            .join(Task, Task.id == Submission.task_id)
            .where(owner_cond, Submission.reviewed_at.is_not(None), Submission.submitted_at.is_not(None))
            .order_by(Submission.reviewed_at.desc())
            .limit(200)
        )
    ).all()
    hours = [(r - s).total_seconds() / 3600 for s, r in reviewed]
    rewards = (await session.execute(
        select(Submission.reward).join(Task, Task.id == Submission.task_id).where(owner_cond, Submission.status == "approved")
    )).scalars().all()
    pct, fmin = await get_num(session, "fee_percent"), await get_num(session, "fee_min")
    fee = sum((fee_for(Decimal(r), pct, fmin) for r in rewards), Decimal(0))
    tasks_total = (await session.execute(select(func.count(Task.id)).where(own, Task.status != "deleted"))).scalar_one()
    tasks_active = (await session.execute(select(func.count(Task.id)).where(own, Task.status == "active"))).scalar_one()
    now = utcnow()
    stale = await cnt(Submission.status == "submitted", Submission.submitted_at < now - timedelta(hours=48))
    workers = (await session.execute(
        select(func.count(func.distinct(Submission.user_id))).join(Task, Task.id == Submission.task_id)
        .where(owner_cond, Submission.status == "approved"))).scalar_one()
    holds_failed = await cnt(Submission.hold_status == "failed")
    debt = {"owed": Decimal(0), "card_pending": Decimal(0), "card_overdue": Decimal(0)}
    if owner_id is not None:
        for st_, amount, due in (await session.execute(
                select(PayoutPart.status, PayoutPart.amount, PayoutPart.due_at)
                .where(PayoutPart.payer_id == owner_id, PayoutPart.status.in_(("pending", "owed"))))).all():
            if st_ == "owed":
                debt["owed"] += amount
            else:
                debt["card_pending"] += amount
                if due and due < now:
                    debt["card_overdue"] += amount
    return {
        "tasks_total": tasks_total,
        "tasks_active": tasks_active,
        "pending": await cnt(Submission.status == "submitted"),
        "in_progress": await cnt(Submission.status == "in_progress"),
        "approved": approved,
        "rejected": rejected,
        "approve_rate": round(approved / (approved + rejected) * 100) if approved + rejected else None,
        "rating": round(float(rating[0]), 2) if rating[0] is not None else None,
        "rating_count": rating[1],
        "paid": Decimal(paid or 0),
        "avg_review_hours": round(sum(hours) / len(hours), 1) if hours else None,
        "fee": fee,
        "stale": stale,
        "workers": workers,
        "holds_failed": holds_failed,
        **debt,
    }


def fee_for(reward: Decimal, pct: Decimal, fmin: Decimal) -> Decimal:
    """Комиссия платформы за одно принятое задание: процент от выплаты исполнителю, не меньше минимума."""
    return max((reward * pct / 100).quantize(CENT), fmin)


async def owner_public(session: AsyncSession, task: Task, admin_ids: set[int]) -> dict:
    """Что видит исполнитель о менеджере задания."""
    owner = await session.get(User, task.created_by) if task.created_by else None
    st = await manager_stats(session, task.created_by)
    if owner is None or is_admin(owner, admin_ids):
        name = "Команда сервиса"
    else:
        name = (owner.full_name or "Менеджер").split(" ")[0][:30]
    return {"name": name, "rating": st["rating"], "rating_count": st["rating_count"], "approve_rate": st["approve_rate"]}


async def managers(session: AsyncSession) -> list[User]:
    return list((await session.execute(select(User).where(User.role == "manager").order_by(User.created_at))).scalars())


# ---------------------------------------------------------------- переписка исполнитель ↔ менеджер


async def thread_staff_ids(session: AsyncSession, task: Task, admin_ids: set[int]) -> list[int]:
    """Кому из сотрудников уходят сообщения исполнителя по заданию: менеджеру-владельцу, иначе админам."""
    if task.created_by:
        owner = await session.get(User, task.created_by)
        if owner and owner.role in ("manager", "admin") and not owner.is_banned:
            return [owner.id]
    ids = set(admin_ids)
    ids.update((await session.execute(select(User.id).where(User.role == "admin"))).scalars())
    return sorted(ids)


async def add_message(
    session: AsyncSession, task_id: int, worker_id: int, sender_id: int, text: str, from_staff: bool | None = None,
    photo_id: int | None = None,
) -> Message:
    if from_staff is None:
        from_staff = sender_id != worker_id
    m = Message(
        task_id=task_id, worker_id=worker_id, sender_id=sender_id, text=(text or "").strip()[:2000], from_staff=from_staff,
        read_by_worker=not from_staff, read_by_staff=from_staff, photo_id=photo_id,
    )
    session.add(m)
    await session.flush()
    return m


async def thread_messages(session: AsyncSession, task_id: int, worker_id: int, reader: str) -> list[Message]:
    """reader: worker / staff — отмечает прочитанным для этой стороны."""
    rows = list(
        (await session.execute(
            select(Message).where(Message.task_id == task_id, Message.worker_id == worker_id).order_by(Message.id).limit(300)
        )).scalars()
    )
    for m in rows:
        if reader == "worker":
            m.read_by_worker = True
        elif reader == "staff":  # "observer" — админ смотрит чат менеджера: непрочитанное у менеджера не трогаем
            m.read_by_staff = True
    await session.flush()
    return rows


async def _owner_name(session: AsyncSession, task: Task | None) -> str | None:
    """Имя менеджера-автора задания (для админа, который смотрит чаты менеджеров)."""
    if not task or not task.created_by:
        return None
    owner = await session.get(User, task.created_by)
    return (owner.full_name or "Менеджер") if owner and owner.role == "manager" else None


async def threads(session: AsyncSession, worker_id: int | None = None, owner_id=None, all_threads: bool = False) -> list[dict]:
    """Список тредов: для исполнителя (worker_id) или сотрудника; owner_id — вид из view_cond."""
    q = select(Message.task_id, Message.worker_id, func.max(Message.id)).group_by(Message.task_id, Message.worker_id)
    if worker_id is not None:
        q = q.where(Message.worker_id == worker_id)
    elif not all_threads and view_cond(owner_id) is not None:
        q = q.join(Task, Task.id == Message.task_id).where(view_cond(owner_id))
    out = []
    for task_id, wid, last_id in (await session.execute(q)).all():
        last = await session.get(Message, last_id)
        task = await session.get(Task, task_id)
        worker = await session.get(User, wid)
        unread_cond = Message.read_by_worker.is_(False) if worker_id is not None else Message.read_by_staff.is_(False)
        unread = (await session.execute(
            select(func.count(Message.id)).where(Message.task_id == task_id, Message.worker_id == wid, unread_cond)
        )).scalar_one()
        out.append({
            "task_id": task_id,
            "worker_id": wid,
            "task_title": task.title if task else "",
            "worker_name": (worker.full_name if worker else "") or "Исполнитель",
            "worker_username": worker.username if worker and worker_id is None else None,
            "owner_id": task.created_by if task else None,
            "owner_name": await _owner_name(session, task),
            "last_text": last.text[:120] or ("📷 Фото" if last.photo_id else ""),
            "last_at": last.created_at,
            "last_from_worker": not last.from_staff,
            "unread": unread,
        })
    out.sort(key=lambda x: x["last_at"], reverse=True)
    return out


async def unread_count(session: AsyncSession, user: User, admin_ids: set[int]) -> int:
    as_worker = (await session.execute(
        select(func.count(Message.id)).where(Message.worker_id == user.id, Message.read_by_worker.is_(False))
    )).scalar_one()
    as_staff = 0
    if is_staff(user, admin_ids):
        # админу — только его чаты: переписку менеджеров он смотрит отдельно, и она не висит у него непрочитанной
        q = select(func.count(Message.id)).where(Message.read_by_staff.is_(False), Message.worker_id != user.id)
        q = q.join(Task, Task.id == Message.task_id).where(view_cond(review_scope(user, admin_ids)))
        as_staff = (await session.execute(q)).scalar_one()
    return as_worker + as_staff


TRAINING_CATEGORY = "Обучение"
TRAINING_STEPS = [
    {"title": "Как устроены задания", "proof_type": "none", "instruction":
        "Каждое задание — это несколько этапов. Следующий откроется, когда подтвердишь текущий: "
        "скриншотом, текстом или просто кнопкой.\n\n"
        "Читай инструкцию этапа до конца — в ней всё, что нужно для приёмки. Ссылки и текст для копирования "
        "стоят в отдельных полях: нажми, чтобы открыть или скопировать.\n\n"
        "Деньги приходят на баланс, когда менеджер проверит отчёт. Вопросы — кнопкой «Написать» в задании."},
    {"title": "Сделай скриншот", "proof_type": "photo", "instruction":
        "Сделай скриншот этого экрана и прикрепи его.\n\n"
        "Android: одновременно зажми кнопку питания и «громкость вниз».\n"
        "iPhone без кнопки «Домой»: боковая кнопка + «громкость вверх».\n"
        "iPhone с кнопкой «Домой»: «Домой» + боковая кнопка.\n\n"
        "Скрин должен быть целым, свежим и твоим — не обрезай его и не присылай старые."},
    {"title": "Почему отклоняют отчёты", "proof_type": "text", "instruction":
        "Чаще всего отклоняют, когда:\n"
        "• на скрине не то, что просили, или он обрезан;\n"
        "• скрин чужой, старый или один и тот же в разных этапах;\n"
        "• сделана только часть задания;\n"
        "• отзыв или подписку удалили после оплаты — за такое оплату списывают.\n\n"
        "Если отчёт вернули на доработку — исправь только указанный этап, остальное сохранится.\n\n"
        "Ответь своими словами: что сделаешь, если отчёт вернули на доработку?"},
]


async def ensure_training_task(session: AsyncSession) -> Task | None:
    """Обучающее задание создаём один раз; дальше админ правит или снимает его как обычное."""
    if await get_setting(session, "training_task_id"):
        return None
    reward = await get_num(session, "training_reward")
    if reward <= 0:
        return None
    task = Task(title="Обучение: как выполнять задания", category=TRAINING_CATEGORY, price=reward, status="active",
                description="Короткое обучение для новичков: 3 простых этапа, оплата сразу после выполнения.",
                instruction="", proof_type="any", duration_min=3, min_seconds=20, per_user_limit=1,
                newbie_only=True, auto_accept=True)
    session.add(task)
    await session.flush()
    await set_steps(session, task, [dict(st) for st in TRAINING_STEPS])
    await set_setting(session, "training_task_id", str(task.id))
    return task


RULES_EXAMPLE = (
    "• Отзыв нельзя удалять и менять — никогда. Удалённый отзыв — списание оплаты и блок.\n"
    "• Один отзыв на одно место. На одной площадке — не чаще раза в 3 дня.\n"
    "• Пиши своими словами, без копирования примеров и чужих отзывов.\n"
    "• Только со своего аккаунта, где видно имя. Аккаунт не новый и не пустой.\n"
    "• Скрин — после публикации: виден отзыв, имя и дата."
)


async def category_rules(session: AsyncSession, category: str) -> str:
    row = await session.get(CategoryRule, (category or "")[:64])
    return row.text if row else ""


async def all_rules(session: AsyncSession) -> list[dict]:
    rows = (await session.execute(select(CategoryRule).order_by(CategoryRule.category))).scalars().all()
    return [{"category": r.category, "text": r.text} for r in rows]


async def set_category_rules(session: AsyncSession, category: str, text: str) -> None:
    category = category.strip()[:64]
    row = await session.get(CategoryRule, category)
    text = text.strip()[:3000]
    if not text:
        if row:
            await session.delete(row)
    elif row:
        row.text = text
    else:
        session.add(CategoryRule(category=category, text=text))
    await session.flush()


def task_auto_rules(task: Task) -> list[str]:
    """Правила, которые следуют из настроек задания."""
    out = []
    if task.hold_days:
        out.append(f"Оплата ждёт {task.hold_days} {plural_days(task.hold_days)}: потом проверим, что отзыв на месте. "
                   "Удалишь — оплату спишем.")
    return out


def plural_days(n: int) -> str:
    return "день" if n % 10 == 1 and n % 100 != 11 else "дня" if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14 else "дней"


async def first_in_category(session: AsyncSession, user_id: int, task: Task) -> bool:
    """Первое задание этой сферы у человека (не считая текущего)."""
    n = (await session.execute(
        select(func.count(Submission.id)).join(Task, Task.id == Submission.task_id)
        .where(Submission.user_id == user_id, Task.category == task.category))).scalar_one()
    return n <= 1


FEED_VIEW_GAP = timedelta(minutes=10)


async def log_feed_view(session: AsyncSession, user_id: int, available: int, locked: int = 0) -> None:
    """Запомнить заход в ленту (для аналитики «хватает ли заданий»). Чаще раза в 10 минут — не пишем."""
    from .db import FeedView
    last = (await session.execute(select(FeedView.created_at).where(FeedView.user_id == user_id)
                                  .order_by(FeedView.created_at.desc()).limit(1))).scalar_one_or_none()
    if last and utcnow() - last < FEED_VIEW_GAP:
        return
    session.add(FeedView(user_id=user_id, available=available, locked=locked))
