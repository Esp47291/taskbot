from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    String,
    Text,
)
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy import event, inspect
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    """Naive UTC: одинаково работает в PostgreSQL и SQLite."""
    return datetime.now(UTC).replace(tzinfo=None)


MONEY = Numeric(12, 2)


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)  # Telegram ID
    username: Mapped[str | None] = mapped_column(String(64))
    # ник, который видят исполнители вместо настоящего (например, рабочий аккаунт); «-» — не показывать ник. Меняет только админ
    public_username: Mapped[str | None] = mapped_column(String(64))
    full_name: Mapped[str] = mapped_column(String(256), default="")
    role: Mapped[str] = mapped_column(String(16), default="user")  # user / manager / admin
    balance: Mapped[Decimal] = mapped_column(MONEY, default=Decimal("0"))
    referrer_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("users.id"), index=True)
    payout_details: Mapped[str | None] = mapped_column(String(256))
    is_banned: Mapped[bool] = mapped_column(Boolean, default=False)
    gender: Mapped[str | None] = mapped_column(String(8))  # male / female / None = не указан
    city: Mapped[str | None] = mapped_column(String(64), index=True)  # по желанию; без адреса и геолокации
    bot_blocked: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    last_active_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    # откуда пришёл: код рекламной ссылки (traffic_sources.code), "ref" — по приглашению, None — сам
    source: Mapped[str | None] = mapped_column(String(32), index=True)
    # спросили ли город при первом входе (чтобы не спрашивать снова, даже если человек пропустил)
    city_asked: Mapped[bool] = mapped_column(Boolean, default=False)
    # после лишнего отказа от задания брать новые нельзя до этого времени (UTC)
    take_block_until: Mapped[datetime | None] = mapped_column(DateTime)
    # оповещения о новых заданиях: включены ли и когда отправили последнее (курсор: всё, что опубликовано позже, — новое)
    notify_new: Mapped[bool] = mapped_column(Boolean, default=True)
    notified_at: Mapped[datetime | None] = mapped_column(DateTime)


class Task(Base):
    __tablename__ = "tasks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    title: Mapped[str] = mapped_column(String(128))
    # «название для себя»: видят только менеджер и админ (в панели и в сообщениях бота), исполнители — нет
    staff_title: Mapped[str] = mapped_column(String(128), default="")
    category: Mapped[str] = mapped_column(String(64), index=True)
    description: Mapped[str] = mapped_column(Text, default="")
    instruction: Mapped[str] = mapped_column(Text, default="")
    price: Mapped[Decimal] = mapped_column(MONEY)
    duration_min: Mapped[int] = mapped_column(Integer, default=10)
    # таймер на выполнение: сколько минут у исполнителя после «Взять»; NULL — общий из настроек (60 мин)
    timeout_min: Mapped[int | None] = mapped_column(Integer, nullable=True)
    proof_type: Mapped[str] = mapped_column(String(8), default="photo")  # photo / text / any
    daily_limit: Mapped[int] = mapped_column(Integer, default=0)  # 0 = без лимита
    total_limit: Mapped[int] = mapped_column(Integer, default=0)  # 0 = без лимита
    repeat_hours: Mapped[int] = mapped_column(Integer, default=0)  # 0 = только один раз
    min_seconds: Mapped[int] = mapped_column(Integer, default=30)
    per_user_limit: Mapped[int] = mapped_column(Integer, default=1)  # сколько раз один человек; 0 = без лимита
    min_level: Mapped[int] = mapped_column(Integer, default=0)  # 0 — все, 1 — от «Профи», 2 — только «Мастер»
    # за сколько дней проверить отчёт (1–10); пусто — общая настройка review_days
    review_days: Mapped[int | None] = mapped_column(Integer)
    # удержание: через сколько дней после принятия проверить, что результат (отзыв) на месте; 0 — сразу можно вывести
    hold_days: Mapped[int] = mapped_column(Integer, default=0)
    min_quality: Mapped[int] = mapped_column(Integer, default=0)  # качество исполнителя, %: ниже — не возьмёт
    # автопроверка отзыва (Яндекс Карты / 2ГИС / Google Карты): ссылка на заведение и текст, который должен появиться в отзывах
    ac_url: Mapped[str] = mapped_column(String(500), default="")
    ac_text: Mapped[str] = mapped_column(Text, default="")
    # пул готовых текстов отзыва (JSON-список): каждому исполнителю — свой; отклонённый текст сгорает,
    # задание открывается снова, и следующий получает следующий текст
    ac_texts: Mapped[str] = mapped_column(Text, default="")
    newbie_only: Mapped[bool] = mapped_column(Boolean, default=False)  # обучение: только тем, у кого ещё нет принятых
    auto_accept: Mapped[bool] = mapped_column(Boolean, default=False)  # принимается сразу, без проверки
    # когда задание стало «опубликовано» (ставится само при переходе в active) — для оповещений о новых
    published_at: Mapped[datetime | None] = mapped_column(DateTime, index=True)
    # отлёжка: через сколько часов после выполнения человек снова может взять такое же задание (по названию,
    # у любого менеджера) или любое из той же сферы. None — общая настройка cd_default_hours, 0 — без отлёжки
    cd_hours: Mapped[int | None] = mapped_column(Integer)
    cd_scope: Mapped[str] = mapped_column(String(8), default="title")  # title / category
    icon_id: Mapped[int | None] = mapped_column(Integer)  # своя иконка (таблица icons); пусто — значок категории
    gender: Mapped[str] = mapped_column(String(8), default="any")  # any / male / female
    city: Mapped[str | None] = mapped_column(String(64))  # None — любой город
    city_radius: Mapped[int] = mapped_column(Integer, default=200)  # км вокруг города; 0 — только сам город
    status: Mapped[str] = mapped_column(String(16), default="draft", index=True)  # draft (скрыто) / active / archived (скрыто, убрано из списка) / deleted
    created_by: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Submission(Base):
    __tablename__ = "submissions"
    __table_args__ = (
        Index("ix_sub_task_status", "task_id", "status"),
        Index("ix_sub_user_status", "user_id", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id"))
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id"))
    # in_progress / submitted / approved / rejected / cancelled / expired
    status: Mapped[str] = mapped_column(String(16), default="in_progress", index=True)
    proof_file_id: Mapped[str | None] = mapped_column(String(256))
    proof_text: Mapped[str | None] = mapped_column(Text)
    reward: Mapped[Decimal] = mapped_column(MONEY)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime)
    reviewer_id: Mapped[int | None] = mapped_column(BigInteger)
    reject_reason: Mapped[str | None] = mapped_column(Text)
    reminded: Mapped[bool] = mapped_column(Boolean, default=False)
    step_index: Mapped[int] = mapped_column(Integer, default=0)  # сколько этапов уже подтверждено
    worker_rating: Mapped[int | None] = mapped_column(Integer)  # оценка менеджеру 1–5 после проверки
    # оценку проверяет админ: pending — ждёт, approved — учитывается в рейтинге менеджера, rejected — не учитывается
    rating_status: Mapped[str | None] = mapped_column(String(10), index=True)
    rating_at: Mapped[datetime | None] = mapped_column(DateTime)
    # «На доработку»: какой этап вернули, с каким комментарием и когда (таймер идёт заново от revision_at)
    revision_step: Mapped[int | None] = mapped_column(Integer)
    revision_note: Mapped[str | None] = mapped_column(Text)
    # удержание оплаты: holding — ждём срок; confirm — попросили исполнителя прислать свежий скрин;
    # check — решает менеджер; ok — на месте, деньги свободны; failed — удалили, оплату списали
    hold_until: Mapped[datetime | None] = mapped_column(DateTime)
    hold_status: Mapped[str | None] = mapped_column(String(10), index=True)
    hold_auto: Mapped[str | None] = mapped_column(String(10))  # что увидел бот по ссылке: gone / unknown
    hold_photo_id: Mapped[int | None] = mapped_column(Integer)  # свежий скрин от исполнителя (Attachment)
    hold_note: Mapped[str | None] = mapped_column(String(300))
    # оценка качества работы менеджером при приёмке: 2 — отлично, 1 — нормально, 0 — слабо
    quality: Mapped[int | None] = mapped_column(Integer)
    review_text: Mapped[str | None] = mapped_column(Text)  # текст отзыва из пула задания, выданный этому исполнителю
    # автоперепроверка отзыва ботом: последний результат и когда бот решил, что отзыв удалён
    autocheck: Mapped[str | None] = mapped_column(String(12))
    autocheck_gone_at: Mapped[datetime | None] = mapped_column(DateTime)
    no_refill: Mapped[bool] = mapped_column(Boolean, default=False)  # отклонён, и место в ленту не возвращаем
    revision_at: Mapped[datetime | None] = mapped_column(DateTime)
    revisions: Mapped[int] = mapped_column(Integer, default=0)
    # Зависшая проверка: 0 — ничего, 1 — напомнили менеджеру, 2 — сообщили админу
    review_stage: Mapped[int] = mapped_column(Integer, default=0)  # 1 — напомнили менеджеру, 3 — спросили админа
    review_snooze_until: Mapped[datetime | None] = mapped_column(DateTime)  # админ сказал «подождать» — до когда
    # Проверка этапа: исполнитель сдал этап с пометкой «проверить» и ждёт решения — следующий этап закрыт.
    # gate_step — какой этап ждёт (None — ничего не ждёт), gate_note — почему вернули переделать,
    # gate_ok_at — когда решили (таймер на задание идёт заново), gate_reminded — напомнили менеджеру
    gate_step: Mapped[int | None] = mapped_column(Integer, index=True)
    gate_at: Mapped[datetime | None] = mapped_column(DateTime)
    gate_ok_at: Mapped[datetime | None] = mapped_column(DateTime)
    gate_note: Mapped[str | None] = mapped_column(Text)
    gate_reminded: Mapped[bool] = mapped_column(Boolean, default=False)


class CooldownRule(Base):
    """Кулдаун на похожие задания: из этих категорий — не чаще раза в hours часов.
    mode: warn — предупредить перед взятием и пометить отчёт для менеджера; block — не давать взять."""
    __tablename__ = "cooldown_rules"

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(64), default="")
    categories: Mapped[str] = mapped_column(Text, default="[]")  # JSON-список названий категорий
    titles: Mapped[str] = mapped_column(Text, default="[]")  # JSON-список названий заданий (точечно, без всей категории)
    hours: Mapped[int] = mapped_column(Integer, default=48)
    mode: Mapped[str] = mapped_column(String(8), default="warn")
    text: Mapped[str] = mapped_column(Text, default="")
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


@event.listens_for(Task, "before_insert")
@event.listens_for(Task, "before_update")
def _mark_published(mapper, connection, task: Task) -> None:
    """Задание стало «опубликовано» (создано сразу таким или вышло из черновика/архива) — запоминаем когда."""
    if task.status != "active":
        return
    hist = inspect(task).attrs.status.history
    prev = hist.deleted[0] if hist.deleted else None
    if task.published_at is None or (hist.has_changes() and prev is not None and prev != "active"):
        task.published_at = utcnow()


class ReviewCheck(Base):
    """Плановая перепроверка отзыва ботом (через сутки и через неделю после приёмки)."""

    __tablename__ = "review_checks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    submission_id: Mapped[int] = mapped_column(ForeignKey("submissions.id"), index=True)
    url: Mapped[str] = mapped_column(String(600))
    platform: Mapped[str] = mapped_column(String(12))  # yandex / 2gis / google / other
    due_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    label: Mapped[str] = mapped_column(String(8))  # 1d / 7d / now
    # found — отзыв виден; missing — страница открылась, отзыва в ней нет; gone — страницы/отзыва точно нет;
    # captcha — площадка не пустила бота; unclear — страница есть, но по ссылке не понять, какой отзыв;
    # error — сеть/таймаут/сбой площадки. None — ещё не проверяли
    result: Mapped[str | None] = mapped_column(String(10), index=True)
    http_status: Mapped[int | None] = mapped_column(Integer)
    note: Mapped[str | None] = mapped_column(String(300))
    ms: Mapped[int | None] = mapped_column(Integer)
    checked_at: Mapped[datetime | None] = mapped_column(DateTime, index=True)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime)  # агент взял в работу
    agent: Mapped[str | None] = mapped_column(String(40))  # кто проверил: server / имя компьютера
    photo_id: Mapped[int | None] = mapped_column(Integer)  # скрин страницы, сделанный агентом
    # mode: link — ищем номер отзыва по ссылке на отзыв; text — открываем отзывы заведения и ищем текст
    mode: Mapped[str] = mapped_column(String(8), default="link")
    score: Mapped[int | None] = mapped_column(Integer)  # сходство найденного текста, %
    text: Mapped[str | None] = mapped_column(Text)
    # дата найденного отзыва на картах и как она сходится со временем сдачи отчёта:
    # ok — рядом; before — отзыв написан раньше задания (похоже, чужой); after — сильно позже
    review_date: Mapped[date | None] = mapped_column(Date)
    date_flag: Mapped[str | None] = mapped_column(String(8))
    batch_id: Mapped[int | None] = mapped_column(Integer, index=True)  # «Проверить все сейчас» (AutocheckBatch)


class AutocheckBatch(Base):
    """Нажатие «Проверить все отзывы сейчас»: когда проверки закончатся — одна сводка тому, кто нажал."""

    __tablename__ = "autocheck_batches"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    owner_id: Mapped[int | None] = mapped_column(BigInteger)  # чьи задания: менеджер — свои, None — все (админ)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    done_at: Mapped[datetime | None] = mapped_column(DateTime, index=True)


class CategoryRule(Base):
    """Правила сферы (категории заданий): показываем перед взятием, на этапе и в боте при первом задании сферы."""

    __tablename__ = "category_rules"

    category: Mapped[str] = mapped_column(String(64), primary_key=True)
    text: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class Attachment(Base):
    """Фото в чате или обращении: пересобранный JPEG (до 1600 px) файлом на диске (path), отдаём только участникам.
    data — у старых записей, пока их не перенесли в файлы."""
    __tablename__ = "attachments"

    id: Mapped[int] = mapped_column(primary_key=True)
    data: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    path: Mapped[str | None] = mapped_column(String(200))
    owner_id: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Icon(Base):
    """Иконка задания, загруженная менеджером. Хранится уже пересобранной: квадрат 160×160, WebP."""
    __tablename__ = "icons"

    id: Mapped[int] = mapped_column(primary_key=True)
    data: Mapped[bytes] = mapped_column(LargeBinary)
    sha: Mapped[str] = mapped_column(String(64), index=True)
    owner_id: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class HiddenTask(Base):
    __tablename__ = "hidden_tasks"

    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id"), primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id"), primary_key=True)


class Transaction(Base):
    __tablename__ = "transactions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id"), index=True)
    amount: Mapped[Decimal] = mapped_column(MONEY)
    # task_reward / ref_l1 / ref_l2 / bonus / admin_adjust / withdraw / withdraw_refund
    kind: Mapped[str] = mapped_column(String(16), index=True)
    comment: Mapped[str] = mapped_column(String(256), default="")
    submission_id: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class Withdrawal(Base):
    __tablename__ = "withdrawals"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id"), index=True)
    amount: Mapped[Decimal] = mapped_column(MONEY)
    details: Mapped[str] = mapped_column(String(256))
    method: Mapped[str] = mapped_column(String(16), default="card")  # card / crypto / stars
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)  # pending/paid/rejected
    # Что фактически ушло: RUB / XTR (звёзды) / USDT…, сколько и номер перевода CryptoBot
    payout_asset: Mapped[str | None] = mapped_column(String(8))
    payout_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 6))
    payout_ref: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime)
    processed_by: Mapped[int | None] = mapped_column(BigInteger)


class PayoutPart(Base):
    """Кто платит какую часть заявки на вывод. Менеджер — за свои принятые задания, админ — за остальное
    (свои задания, бонусы, рефералка). На карту менеджер платит сам; звёзды и CryptoBot платит админ,
    а менеджер потом скидывает ему свою часть."""

    __tablename__ = "payout_parts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    withdrawal_id: Mapped[int] = mapped_column(ForeignKey("withdrawals.id"), index=True)
    payer_id: Mapped[int | None] = mapped_column(BigInteger, index=True)  # менеджер; None — админ
    amount: Mapped[Decimal] = mapped_column(MONEY)
    # pending — ждёт выплаты; paid — выплачено исполнителю тем, кто должен; owed — админ выплатил за менеджера,
    # менеджер должен ему; settled — менеджер вернул админу; canceled — заявку отклонили
    status: Mapped[str] = mapped_column(String(12), default="pending", index=True)
    due_at: Mapped[datetime | None] = mapped_column(DateTime)  # до когда менеджер должен выплатить на карту
    paid_at: Mapped[datetime | None] = mapped_column(DateTime)
    paid_by: Mapped[int | None] = mapped_column(BigInteger)
    settled_at: Mapped[datetime | None] = mapped_column(DateTime)
    escalated: Mapped[bool] = mapped_column(Boolean, default=False)  # админу уже написали о просрочке


class Setting(Base):
    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text)


class Reminder(Base):
    __tablename__ = "reminders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    text: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(String(8))  # daily / weekly
    weekday: Mapped[int | None] = mapped_column(Integer)  # 0 = понедельник
    time: Mapped[str] = mapped_column(String(5))  # ЧЧ:ММ
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    last_sent_on: Mapped[date | None] = mapped_column(Date)


class Event(Base):
    __tablename__ = "events"
    __table_args__ = (Index("ix_events_step_created", "step", "created_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    step: Mapped[str] = mapped_column(String(32))
    task_id: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class FeedView(Base):
    """Заход исполнителя в ленту заданий: сколько он мог взять. Пустая лента — сигнал, что заданий не хватает.
    Пишем не чаще раза в 10 минут на человека."""

    __tablename__ = "feed_views"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    available: Mapped[int] = mapped_column(Integer, default=0)
    locked: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class Ticket(Base):
    __tablename__ = "tickets"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id"), index=True)
    text: Mapped[str] = mapped_column(Text)
    category: Mapped[str] = mapped_column(String(16), default="question")  # bug / question / manager / worker
    task_id: Mapped[int | None] = mapped_column(Integer)
    target_user_id: Mapped[int | None] = mapped_column(BigInteger)  # на кого жалоба
    status: Mapped[str] = mapped_column(String(16), default="open")  # open / answered / closed
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    answered_at: Mapped[datetime | None] = mapped_column(DateTime)


class TaskStep(Base):
    """Этап задания. Задание без этапов = один этап из task.instruction / task.proof_type."""

    __tablename__ = "task_steps"
    __table_args__ = (Index("ix_step_task_pos", "task_id", "position"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id", ondelete="CASCADE"))
    position: Mapped[int] = mapped_column(Integer)
    title: Mapped[str] = mapped_column(String(128))
    instruction: Mapped[str] = mapped_column(Text, default="")
    proof_type: Mapped[str] = mapped_column(String(8), default="photo")  # photo / text / any / none
    link: Mapped[str] = mapped_column(String(500), default="")  # ссылка этапа — отдельной кнопкой
    copy_text: Mapped[str] = mapped_column(Text, default="")  # текст, который исполнитель копирует одним нажатием
    gate: Mapped[bool] = mapped_column(Boolean, default=False)  # проверить этап, прежде чем открыть следующий


class SubmissionStep(Base):
    """Подтверждение одного этапа в отчёте исполнителя."""

    __tablename__ = "submission_steps"
    __table_args__ = (Index("ix_substep_sub", "submission_id", "position"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    submission_id: Mapped[int] = mapped_column(ForeignKey("submissions.id", ondelete="CASCADE"))
    position: Mapped[int] = mapped_column(Integer)
    title: Mapped[str] = mapped_column(String(128))
    proof_file_id: Mapped[str | None] = mapped_column(String(256))
    proof_text: Mapped[str | None] = mapped_column(Text)
    phash: Mapped[str | None] = mapped_column(String(16), index=True)  # «отпечаток» скриншота для поиска повторов
    done_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Message(Base):
    """Переписка исполнителя и менеджера. Тред = (задание, исполнитель)."""

    __tablename__ = "messages"
    __table_args__ = (Index("ix_msg_thread", "task_id", "worker_id", "id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id"))
    worker_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id"))
    sender_id: Mapped[int] = mapped_column(BigInteger)
    from_staff: Mapped[bool] = mapped_column(Boolean, default=False)  # сторона отправителя в треде
    text: Mapped[str] = mapped_column(Text)
    photo_id: Mapped[int | None] = mapped_column(Integer, index=True)  # Attachment
    read_by_worker: Mapped[bool] = mapped_column(Boolean, default=False)
    read_by_staff: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class TicketMessage(Base):
    __tablename__ = "ticket_messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ticket_id: Mapped[int] = mapped_column(ForeignKey("tickets.id", ondelete="CASCADE"), index=True)
    sender_id: Mapped[int] = mapped_column(BigInteger)
    from_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    text: Mapped[str] = mapped_column(Text)
    photo_id: Mapped[int | None] = mapped_column(Integer, index=True)  # Attachment
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class TaskTemplate(Base):
    """Шаблон задания: поля + этапы в JSON. owner_id=None — общий шаблон от админа."""

    __tablename__ = "task_templates"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_id: Mapped[int | None] = mapped_column(BigInteger, index=True)
    name: Mapped[str] = mapped_column(String(64))
    data: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class TrafficSource(Base):
    """Отслеживаемая ссылка t.me/<bot>?start=src_<code> — канал, реклама, блогер."""

    __tablename__ = "traffic_sources"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(String(32), unique=True)
    name: Mapped[str] = mapped_column(String(64))
    cost: Mapped[Decimal] = mapped_column(MONEY, default=Decimal("0"))  # сколько потрачено на этот источник
    archived: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class UserDay(Base):
    """День, в который пользователь заходил в бота или Mini App (по местному времени)."""

    __tablename__ = "user_days"
    __table_args__ = (Index("ix_user_days_day", "day"),)

    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)


def make_engine(url: str) -> AsyncEngine:
    kwargs = {}
    if url.startswith("postgresql"):
        kwargs = {"pool_size": 10, "max_overflow": 10, "pool_pre_ping": True}
    return create_async_engine(url, **kwargs)


def make_sessionmaker(engine: AsyncEngine) -> async_sessionmaker:
    return async_sessionmaker(engine, expire_on_commit=False)


MIGRATIONS_PG = [
    # колонки, появившиеся после первого релиза (create_all не добавляет их в существующие таблицы)
    "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS staff_title VARCHAR(128) NOT NULL DEFAULT ''",
    "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS timeout_min INTEGER",
    "ALTER TABLE submissions ADD COLUMN IF NOT EXISTS step_index INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE submissions ADD COLUMN IF NOT EXISTS worker_rating INTEGER",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS gender VARCHAR(8)",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS city_asked BOOLEAN NOT NULL DEFAULT FALSE",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS take_block_until TIMESTAMP",
    "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS gender VARCHAR(8) NOT NULL DEFAULT 'any'",
    "ALTER TABLE withdrawals ADD COLUMN IF NOT EXISTS method VARCHAR(16) NOT NULL DEFAULT 'card'",
    "ALTER TABLE tickets ADD COLUMN IF NOT EXISTS category VARCHAR(16) NOT NULL DEFAULT 'question'",
    "ALTER TABLE tickets ADD COLUMN IF NOT EXISTS task_id INTEGER",
    "ALTER TABLE tickets ADD COLUMN IF NOT EXISTS target_user_id BIGINT",
    "ALTER TABLE messages ADD COLUMN IF NOT EXISTS from_staff BOOLEAN NOT NULL DEFAULT FALSE",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS source VARCHAR(32)",
    "CREATE INDEX IF NOT EXISTS ix_users_source ON users (source)",
    "UPDATE users SET source = 'ref' WHERE source IS NULL AND referrer_id IS NOT NULL",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS city VARCHAR(64)",
    "CREATE INDEX IF NOT EXISTS ix_users_city ON users (city)",
    "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS city VARCHAR(64)",
    "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS min_level INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS review_days INTEGER",
    # уже существующие задания и пользователи считаются «оповещёнными» — иначе первая рассылка пришлёт всё старое
    "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS published_at TIMESTAMP DEFAULT NOW()",
    "ALTER TABLE tasks ALTER COLUMN published_at DROP DEFAULT",
    "CREATE INDEX IF NOT EXISTS ix_tasks_published_at ON tasks (published_at)",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS notify_new BOOLEAN NOT NULL DEFAULT TRUE",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS notified_at TIMESTAMP DEFAULT NOW()",
    "ALTER TABLE users ALTER COLUMN notified_at DROP DEFAULT",
    "ALTER TABLE cooldown_rules ADD COLUMN IF NOT EXISTS titles TEXT NOT NULL DEFAULT '[]'",
    "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS icon_id INTEGER",
    "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS cd_hours INTEGER",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS public_username VARCHAR(64)",
    "ALTER TABLE submissions ADD COLUMN IF NOT EXISTS rating_status VARCHAR(10)",
    "ALTER TABLE messages ADD COLUMN IF NOT EXISTS photo_id INTEGER",
    "ALTER TABLE task_steps ADD COLUMN IF NOT EXISTS link VARCHAR(500) NOT NULL DEFAULT ''",
    "ALTER TABLE attachments ADD COLUMN IF NOT EXISTS path VARCHAR(200)",
    "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS hold_days INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS min_quality INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS newbie_only BOOLEAN NOT NULL DEFAULT FALSE",
    "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS auto_accept BOOLEAN NOT NULL DEFAULT FALSE",
    "ALTER TABLE submissions ADD COLUMN IF NOT EXISTS quality INTEGER",
    "ALTER TABLE submissions ADD COLUMN IF NOT EXISTS autocheck VARCHAR(12)",
    "ALTER TABLE review_checks ADD COLUMN IF NOT EXISTS claimed_at TIMESTAMP",
    "ALTER TABLE review_checks ADD COLUMN IF NOT EXISTS agent VARCHAR(40)",
    "ALTER TABLE review_checks ADD COLUMN IF NOT EXISTS photo_id INTEGER",
    "ALTER TABLE review_checks ADD COLUMN IF NOT EXISTS mode VARCHAR(8) NOT NULL DEFAULT 'link'",
    "ALTER TABLE review_checks ADD COLUMN IF NOT EXISTS text TEXT",
    "ALTER TABLE review_checks ADD COLUMN IF NOT EXISTS score INTEGER",
    "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS ac_url VARCHAR(500) NOT NULL DEFAULT ''",
    "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS ac_text TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS ac_texts TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE submissions ADD COLUMN IF NOT EXISTS review_text TEXT",
    "ALTER TABLE submissions ADD COLUMN IF NOT EXISTS autocheck_gone_at TIMESTAMP",
    "ALTER TABLE submissions ADD COLUMN IF NOT EXISTS hold_until TIMESTAMP",
    "ALTER TABLE submissions ADD COLUMN IF NOT EXISTS hold_status VARCHAR(10)",
    "ALTER TABLE submissions ADD COLUMN IF NOT EXISTS hold_auto VARCHAR(10)",
    "ALTER TABLE submissions ADD COLUMN IF NOT EXISTS hold_photo_id INTEGER",
    "ALTER TABLE submissions ADD COLUMN IF NOT EXISTS hold_note VARCHAR(300)",
    "CREATE INDEX IF NOT EXISTS ix_submissions_hold_status ON submissions (hold_status)",
    "ALTER TABLE attachments ALTER COLUMN data DROP NOT NULL",
    "ALTER TABLE task_steps ADD COLUMN IF NOT EXISTS copy_text TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE task_steps ADD COLUMN IF NOT EXISTS gate BOOLEAN NOT NULL DEFAULT FALSE",
    "ALTER TABLE submissions ADD COLUMN IF NOT EXISTS gate_step INTEGER",
    "ALTER TABLE submissions ADD COLUMN IF NOT EXISTS gate_at TIMESTAMP",
    "ALTER TABLE submissions ADD COLUMN IF NOT EXISTS gate_ok_at TIMESTAMP",
    "ALTER TABLE submissions ADD COLUMN IF NOT EXISTS gate_note TEXT",
    "ALTER TABLE submissions ADD COLUMN IF NOT EXISTS gate_reminded BOOLEAN NOT NULL DEFAULT FALSE",
    "CREATE INDEX IF NOT EXISTS ix_submissions_gate_step ON submissions (gate_step)",
    "ALTER TABLE review_checks ADD COLUMN IF NOT EXISTS batch_id INTEGER",
    "ALTER TABLE submissions ADD COLUMN IF NOT EXISTS no_refill BOOLEAN NOT NULL DEFAULT FALSE",
    "CREATE INDEX IF NOT EXISTS ix_review_checks_batch_id ON review_checks (batch_id)",
    "ALTER TABLE ticket_messages ADD COLUMN IF NOT EXISTS photo_id INTEGER",
    "ALTER TABLE submissions ADD COLUMN IF NOT EXISTS rating_at TIMESTAMP",
    "CREATE INDEX IF NOT EXISTS ix_submissions_rating_status ON submissions (rating_status)",
    # старые оценки уже учитывались — считаем принятыми
    "UPDATE submissions SET rating_status = 'approved' WHERE worker_rating IS NOT NULL AND rating_status IS NULL",
    "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS cd_scope VARCHAR(8) NOT NULL DEFAULT 'title'",
    "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS city_radius INTEGER NOT NULL DEFAULT 200",
    "ALTER TABLE withdrawals ADD COLUMN IF NOT EXISTS payout_asset VARCHAR(8)",
    "ALTER TABLE withdrawals ADD COLUMN IF NOT EXISTS payout_amount NUMERIC(18, 6)",
    "ALTER TABLE withdrawals ADD COLUMN IF NOT EXISTS payout_ref VARCHAR(64)",
    "UPDATE withdrawals SET payout_asset = 'RUB', payout_amount = amount WHERE status = 'paid' AND payout_asset IS NULL AND method = 'card'",
    "ALTER TABLE submissions ADD COLUMN IF NOT EXISTS revision_step INTEGER",
    "ALTER TABLE submissions ADD COLUMN IF NOT EXISTS revision_note TEXT",
    "ALTER TABLE submissions ADD COLUMN IF NOT EXISTS revision_at TIMESTAMP",
    "ALTER TABLE submissions ADD COLUMN IF NOT EXISTS revisions INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE submissions ADD COLUMN IF NOT EXISTS review_stage INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE submissions ADD COLUMN IF NOT EXISTS review_snooze_until TIMESTAMP",
    "ALTER TABLE submission_steps ADD COLUMN IF NOT EXISTS phash VARCHAR(16)",
    "CREATE INDEX IF NOT EXISTS ix_submission_steps_phash ON submission_steps (phash)",
    "ALTER TABLE review_checks ADD COLUMN IF NOT EXISTS review_date DATE",
    "ALTER TABLE review_checks ADD COLUMN IF NOT EXISTS date_flag VARCHAR(8)",
]

# История посещений до появления user_days: восстанавливаем по действиям (один раз, пока таблица пустая).
# Дни считаются по Москве, как и новые записи (TZ по умолчанию).
BACKFILL_DAYS_PG = """
INSERT INTO user_days (user_id, day)
SELECT DISTINCT user_id, CAST((ts AT TIME ZONE 'UTC') AT TIME ZONE :tz AS DATE) FROM (
    SELECT user_id, created_at AS ts FROM events
    UNION ALL SELECT user_id, started_at FROM submissions
    UNION ALL SELECT user_id, submitted_at FROM submissions WHERE submitted_at IS NOT NULL
    UNION ALL SELECT id, created_at FROM users
    UNION ALL SELECT id, last_active_at FROM users
) t
ON CONFLICT DO NOTHING
"""


async def init_db(engine: AsyncEngine) -> None:
    from sqlalchemy import text

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        if engine.dialect.name == "postgresql":
            for sql in MIGRATIONS_PG:
                await conn.execute(text(sql))
            # per_user_limit: раньше «один раз» задавалось repeat_hours=0, а повторяемые задания
            # (repeat_hours>0) не имели лимита — переносим это правило при первом добавлении колонки
            has = (await conn.execute(text(
                "SELECT 1 FROM information_schema.columns WHERE table_name='tasks' AND column_name='per_user_limit'"
            ))).first()
            if not has:
                await conn.execute(text("ALTER TABLE tasks ADD COLUMN per_user_limit INTEGER NOT NULL DEFAULT 1"))
                await conn.execute(text("UPDATE tasks SET per_user_limit = 0 WHERE repeat_hours > 0"))
            if not (await conn.execute(text("SELECT 1 FROM user_days LIMIT 1"))).first():
                import os
                await conn.execute(text(BACKFILL_DAYS_PG), {"tz": os.getenv("TZ", "Europe/Moscow")})
            # курс звёзд 1,65 → 1,6 ₽ (один раз; если админ потом поменяет — не трогаем)
            if not (await conn.execute(text("SELECT 1 FROM settings WHERE key = 'mig_stars_16'"))).first():
                await conn.execute(text("UPDATE settings SET value = '1.6' WHERE key = 'stars_rub_rate' AND value = '1.65'"))
                await conn.execute(text("INSERT INTO settings (key, value) VALUES ('mig_stars_16', '1')"))
            # автопринятие выключаем: просроченные отчёты решает админ кнопками (один раз; включить можно в настройках)
            if not (await conn.execute(text("SELECT 1 FROM settings WHERE key = 'mig_auto_off'"))).first():
                await conn.execute(text("UPDATE settings SET value = '0' WHERE key = 'auto_approve'"))
                await conn.execute(text("INSERT INTO settings (key, value) VALUES ('mig_auto_off', '1')"))
            # старые сообщения: сторона по отправителю
            await conn.execute(text(
                "UPDATE messages SET from_staff = TRUE WHERE from_staff = FALSE AND sender_id <> worker_id"
            ))
