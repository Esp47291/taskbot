"""Сквозной прогон через Dispatcher с поддельной сессией Telegram (без сети)."""
from __future__ import annotations

import itertools
import os
from datetime import datetime
from decimal import Decimal

import pytest

os.environ.setdefault("BOT_TOKEN", "123456:TEST")
os.environ["ADMIN_IDS"] = "1"

from aiogram import Bot  # noqa: E402
from aiogram.client.session.base import BaseSession  # noqa: E402
from aiogram.methods import GetChatMember, GetMe  # noqa: E402
from aiogram.types import (  # noqa: E402
    CallbackQuery,
    Chat,
    ChatMemberLeft,
    Message,
    MessageId,
    PhotoSize,
    Update,
)
from aiogram.types import User as TgUser  # noqa: E402

from bot import texts as T  # noqa: E402
from bot.config import settings  # noqa: E402
from bot.db import Submission, Task, User, Withdrawal, make_sessionmaker  # noqa: E402
from conftest import fresh_engine  # noqa: E402

settings.ADMIN_IDS = "1"
ADMIN, WORKER, INVITER = 1, 500, 400
ids = itertools.count(1)


class FakeSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.calls = []
        self.member_status = None  # None = подписан

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        if isinstance(method, GetMe):
            return TgUser(id=999, is_bot=True, first_name="Bot", username="test_bot")
        if isinstance(method, GetChatMember):
            if self.member_status == "left":
                return ChatMemberLeft(user=TgUser(id=method.user_id, is_bot=False, first_name="x"))
            from aiogram.types import ChatMemberMember
            return ChatMemberMember(user=TgUser(id=method.user_id, is_bot=False, first_name="x"))
        rt = getattr(method, "__returning__", bool)
        text = getattr(method, "text", None) or getattr(method, "caption", None)
        chat_id = getattr(method, "chat_id", None) or 1
        if rt is MessageId:
            return MessageId(message_id=next(ids))
        if rt is Message or "Message" in str(rt):
            photo = None
            if type(method).__name__ == "SendPhoto":
                photo = [PhotoSize(file_id=f"FILE_{next(ids)}", file_unique_id="u", width=10, height=10)]
            return Message(message_id=next(ids), date=datetime.now(), chat=Chat(id=chat_id, type="private"), text=text, photo=photo)
        return True

    async def close(self):
        pass

    async def stream_content(self, *a, **kw):  # pragma: no cover
        yield b""

    def texts_to(self, chat_id):
        out = []
        for m in self.calls:
            if getattr(m, "chat_id", None) == chat_id:
                out.append(getattr(m, "text", None) or getattr(m, "caption", None) or "")
        return out

    def last_markup_data(self):
        for m in reversed(self.calls):
            rm = getattr(m, "reply_markup", None)
            if rm is not None and hasattr(rm, "inline_keyboard"):
                return [b.callback_data for row in rm.inline_keyboard for b in row]
        return []


def tg_user(uid):
    return TgUser(id=uid, is_bot=False, first_name=f"User{uid}", username=f"user{uid}")


def msg(uid, text=None, photo=False):
    kw = {}
    if photo:
        kw["photo"] = [PhotoSize(file_id="PHOTO_FILE", file_unique_id="u", width=10, height=10)]
    return Update(
        update_id=next(ids),
        message=Message(
            message_id=next(ids), date=datetime.now(), chat=Chat(id=uid, type="private"),
            from_user=tg_user(uid), text=text, **kw,
        ),
    )


def cb(uid, data):
    return Update(
        update_id=next(ids),
        callback_query=CallbackQuery(
            id=str(next(ids)), from_user=tg_user(uid), chat_instance="ci", data=data,
            message=Message(message_id=next(ids), date=datetime.now(), chat=Chat(id=uid, type="private"), text="x"),
        ),
    )


@pytest.fixture
async def env():
    engine = await fresh_engine()
    sm = make_sessionmaker(engine)
    session = FakeSession()
    bot = Bot("123456:TEST", session=session)
    # Роутеры aiogram подключаются к диспетчеру один раз: перезагружаем модули для свежих роутеров
    import importlib

    import bot.main as main_mod
    from bot.handlers import admin, admin_tasks, common, messages, tasks, user

    for mod in (common, messages, admin_tasks, admin, user, tasks, main_mod):
        importlib.reload(mod)
    dp = main_mod.build_dispatcher(sm)

    async def feed(update):
        await dp.feed_update(bot, update)

    yield feed, session, sm
    await engine.dispose()


async def test_full_flow(env):
    feed, tg, sm = env

    # --- админ создаёт задание мастером
    await feed(msg(ADMIN, "/start"))
    await feed(msg(ADMIN, T.BTN_PANEL))
    assert "a:tasks:0" in tg.last_markup_data()
    await feed(cb(ADMIN, "a:tnew"))
    for text in ["Оценить логотип кофейни", "Оценка дизайна", "Посмотри 3 варианта логотипа", "Открой ссылку, выбери лучший и объясни почему", "100"]:
        await feed(msg(ADMIN, text))
    await feed(cb(ADMIN, "a:tpt:text"))
    await feed(msg(ADMIN, "0"))
    await feed(msg(ADMIN, "0"))
    async with sm() as s:
        task = await s.get(Task, 1)
        assert task.title == "Оценить логотип кофейни" and task.status == "draft" and task.price == Decimal("100")
    await feed(cb(ADMIN, "a:te:1:min_seconds"))
    await feed(msg(ADMIN, "0"))
    await feed(cb(ADMIN, "a:ts:1:active"))

    # --- пользователь приходит по реферальной ссылке
    await feed(msg(INVITER, "/start"))
    await feed(msg(WORKER, f"/start {INVITER}"))
    async with sm() as s:
        assert (await s.get(User, WORKER)).referrer_id == INVITER

    # кнопка меню посреди формы не записывается как ответ
    await feed(cb(WORKER, "details"))
    await feed(msg(WORKER, T.BTN_TASKS))
    async with sm() as s:
        assert (await s.get(User, WORKER)).payout_details is None
    data = tg.last_markup_data()
    cat = [d for d in data if d.startswith("cat:")]
    assert cat, data
    await feed(cb(WORKER, cat[0]))
    assert "task:1" in tg.last_markup_data()
    await feed(cb(WORKER, "task:1"))
    assert "start:1" in tg.last_markup_data()
    await feed(cb(WORKER, "start:1"))
    assert "proof:1" in tg.last_markup_data()
    await feed(cb(WORKER, "proof:1"))
    await feed(msg(WORKER, "Второй вариант: читается с телефона, цвет тёплый"))
    async with sm() as s:
        assert (await s.get(Submission, 1)).status == "submitted"
    assert any("Новый отчёт #1" in t for t in tg.texts_to(ADMIN))

    # --- модерация: принять
    await feed(cb(ADMIN, "m:ok:1"))
    async with sm() as s:
        assert (await s.get(User, WORKER)).balance == Decimal("100.00")
        assert (await s.get(User, INVITER)).balance == Decimal("20.00")
    assert any("принят" in t for t in tg.texts_to(WORKER))
    assert any("Реферальное начисление" in t for t in tg.texts_to(INVITER))
    await feed(cb(ADMIN, "m:ok:1"))  # повтор не начисляет
    async with sm() as s:
        assert (await s.get(User, WORKER)).balance == Decimal("100.00")

    # --- вывод
    await feed(msg(WORKER, T.BTN_WITHDRAW))
    assert "details" in tg.last_markup_data()
    await feed(cb(WORKER, "details"))
    await feed(msg(WORKER, "СБП Т-Банк +7 900 000-00-00"))
    await feed(msg(WORKER, T.BTN_WITHDRAW))
    await feed(msg(WORKER, "100"))
    async with sm() as s:
        w = await s.get(Withdrawal, 1)
        assert w and w.status == "pending" and (await s.get(User, WORKER)).balance == Decimal("0.00")
    await feed(cb(ADMIN, "a:wdpay:1"))
    async with sm() as s:
        assert (await s.get(Withdrawal, 1)).status == "paid"

    # --- кабинет, рефералка, помощь, обращение
    await feed(msg(WORKER, T.BTN_PROFILE))
    await feed(cb(WORKER, "hist_tx"))
    await feed(cb(WORKER, "hist_tasks"))
    await feed(msg(INVITER, T.BTN_REFS))
    assert any("start=400" in t for t in tg.texts_to(INVITER))
    assert any("<b>20%</b>" in t for t in tg.texts_to(INVITER)) and not any("E+" in t for t in tg.texts_to(INVITER))
    await feed(msg(WORKER, "/help"))
    await feed(cb(WORKER, "ticket"))
    await feed(msg(WORKER, "Не пришла выплата"))
    await feed(cb(ADMIN, "a:tans:1"))
    await feed(msg(ADMIN, "Проверили, всё ушло"))
    assert any("Ответ поддержки" in t for t in tg.texts_to(WORKER))

    # --- админские разделы отвечают без ошибок
    for data in ["a:stats", "a:fun:7", "a:fun:0", "a:set", "a:recent", "a:mod:0", "a:wd", "a:rem", f"a:u:{WORKER}"]:
        await feed(cb(ADMIN, data))
    await feed(cb(ADMIN, "a:sk:min_withdraw"))
    await feed(msg(ADMIN, "50"))
    await feed(cb(ADMIN, "a:remk:daily"))
    await feed(msg(ADMIN, "12:00"))
    await feed(msg(ADMIN, "Новые задания уже в боте"))
    await feed(cb(ADMIN, f"a:ub:{WORKER}:+"))
    await feed(msg(ADMIN, "30 бонус"))
    async with sm() as s:
        assert (await s.get(User, WORKER)).balance == Decimal("30.00")

    # --- не админ не попадает в панель
    before = len(tg.calls)
    await feed(cb(WORKER, "a:stats"))
    assert not any("Аналитика" in (getattr(m, "text", "") or "") for m in tg.calls[before:])


async def test_subscription_gate_and_ban(env):
    feed, tg, sm = env
    from bot import services as S

    async with sm() as s:
        await S.set_setting(s, "channel", "@my_channel")
        await s.commit()
    tg.member_status = "left"
    await feed(msg(WORKER, "/start"))
    assert any(T.SUBSCRIBE in t for t in tg.texts_to(WORKER))
    await feed(msg(WORKER, T.BTN_TASKS))
    assert tg.texts_to(WORKER)[-1] == T.SUBSCRIBE
    tg.member_status = None
    await feed(cb(WORKER, "check_sub"))
    await feed(msg(WORKER, T.BTN_TASKS))
    assert tg.texts_to(WORKER)[-1] == T.NO_CATEGORIES

    async with sm() as s:
        (await s.get(User, WORKER)).is_banned = True
        await s.commit()
    await feed(msg(WORKER, T.BTN_PROFILE))
    assert tg.texts_to(WORKER)[-1] == T.BANNED


async def test_photo_proof_without_button(env):
    feed, tg, sm = env
    async with sm() as s:
        s.add(Task(title="Скрин", category="UX", description="", instruction="", price=Decimal("50"),
                   status="active", min_seconds=0, proof_type="photo"))
        await s.commit()
    await feed(msg(WORKER, "/start"))
    await feed(cb(WORKER, "start:1"))
    await feed(msg(WORKER, photo=True))
    async with sm() as s:
        sub = await s.get(Submission, 1)
        assert sub.status == "submitted" and sub.proof_file_id == "PHOTO_FILE"


async def test_revise_in_chat(env):
    """Вернуть этап на доработку прямо из чата: выбрать этап, причину или свой комментарий, или без комментария."""
    from bot import services as S
    from bot.db import SubmissionStep

    feed, tg, sm = env
    await feed(msg(ADMIN, "/start"))
    await feed(msg(WORKER, "/start"))
    async with sm() as s:
        t = Task(title="Объявление на Авито", category="Объявления", description="", price=Decimal(80), status="active",
                 created_by=ADMIN, min_seconds=0, instruction="", proof_type="any")
        s.add(t)
        await s.flush()
        await S.set_steps(s, t, [{"title": "Выложить объявление", "instruction": "", "proof_type": "text"},
                                 {"title": "Скрин объявления", "instruction": "", "proof_type": "text"}])
        for _ in range(2):
            sub = Submission(task_id=t.id, user_id=WORKER, reward=Decimal(80), status="submitted", submitted_at=S.utcnow(), step_index=2)
            s.add(sub)
            await s.flush()
            s.add_all([SubmissionStep(submission_id=sub.id, position=i, title=f"Этап {i}", proof_text="готово") for i in (0, 1)])
        await s.commit()

    await feed(cb(ADMIN, "m:rv:1"))
    assert tg.last_markup_data()[:2] == ["m:rs:1:0", "m:rs:1:1"]
    await feed(cb(ADMIN, "m:rs:1:1"))
    data = tg.last_markup_data()
    assert "m:rq:1:1:0" in data and "m:rw:1:1" in data and "m:rq:1:1:-1" in data and "m:rx:1" in data
    await feed(cb(ADMIN, "m:rq:1:1:-1"))  # без комментария
    async with sm() as s:
        sub = await s.get(Submission, 1)
        assert sub.status == "in_progress" and sub.revision_step == 1 and sub.step_index == 1
        assert sub.revision_note == S.REVISION_DEFAULT_NOTE and sub.revisions == 1
        assert [x.position for x in await S.submission_steps(s, 1)] == [0]  # первый этап сохранён
    assert any("вернули на доработку" in t and "Скрин объявления" in t for t in tg.texts_to(WORKER))
    await feed(cb(ADMIN, "m:rv:1"))  # уже не на проверке — ничего не меняется
    async with sm() as s:
        assert (await s.get(Submission, 1)).revisions == 1

    # свой комментарий
    await feed(cb(ADMIN, "m:rw:2:0"))
    await feed(msg(ADMIN, "Ссылка не открывается, пришли новую"))
    async with sm() as s:
        sub = await s.get(Submission, 2)
        assert sub.status == "in_progress" and sub.revision_step == 0 and sub.revision_note == "Ссылка не открывается, пришли новую"
    assert any("Этап 1 вернули на доработку" in t for t in tg.texts_to(ADMIN))


async def test_overdue_review_buttons(env):
    """Отчёт ждёт дольше срока: админ решает кнопками — напомнить менеджеру, отклонить, принять."""
    from bot import services as S
    from bot.db import SubmissionStep

    feed, tg, sm = env
    MAN = INVITER
    for uid in (ADMIN, MAN, WORKER):
        await feed(msg(uid, "/start"))
    async with sm() as s:
        (await s.get(User, MAN)).role = "manager"
        t = Task(title="Отзыв о салоне", category="Отзывы", description="", price=Decimal(90), status="active",
                 created_by=MAN, min_seconds=0, instruction="", proof_type="any")
        s.add(t)
        await s.flush()
        await S.set_steps(s, t, [{"title": "Отзыв", "instruction": "", "proof_type": "text"}])
        for _ in range(2):
            sub = Submission(task_id=t.id, user_id=WORKER, reward=Decimal(90), status="submitted",
                             submitted_at=S.utcnow() - S.timedelta(days=5), step_index=1)
            s.add(sub)
            await s.flush()
            s.add(SubmissionStep(submission_id=sub.id, position=0, title="Отзыв", proof_text="Готово"))
        await s.commit()

    await feed(cb(MAN, "sr:ok:1"))  # кнопки — только у админа
    async with sm() as s:
        assert (await s.get(Submission, 1)).status == "submitted"

    await feed(cb(ADMIN, "sr:nudge:1"))
    assert any("Админ просит проверить" in t for t in tg.texts_to(MAN))
    async with sm() as s:
        sub = await s.get(Submission, 1)
        assert sub.status == "submitted" and sub.review_snooze_until and sub.review_stage == 1

    await feed(cb(ADMIN, "sr:no:1"))
    assert "sr:rr:1:0" in tg.last_markup_data() and "sr:back:1" in tg.last_markup_data()
    await feed(cb(ADMIN, "sr:rr:1:0"))
    async with sm() as s:
        sub = await s.get(Submission, 1)
        assert sub.status == "rejected" and sub.reject_reason == "Не по инструкции"

    await feed(cb(ADMIN, "sr:ok:2"))
    await feed(cb(ADMIN, "sr:ok:2"))  # повтор не начисляет дважды
    async with sm() as s:
        assert (await s.get(Submission, 2)).status == "approved"
        assert (await s.get(User, WORKER)).balance == Decimal("90.00")


async def test_gate_in_bot_chat(env):
    """Проверка этапа целиком в боте: исполнитель шлёт этап → ждёт; менеджер «Переделать» со своим комментарием,
    потом «Пустить дальше» — исполнитель сразу получает следующий этап."""
    from bot import services as S

    feed, tg, sm = env
    await feed(msg(ADMIN, "/start"))
    await feed(msg(WORKER, "/start"))
    async with sm() as s:
        t = Task(title="Регистрация в сервисе", category="Регистрации", description="", price=Decimal(90), status="active",
                 created_by=ADMIN, min_seconds=0, instruction="", proof_type="any")
        s.add(t)
        await s.flush()
        await S.set_steps(s, t, [{"title": "Создать аккаунт", "proof_type": "text", "gate": True},
                                 {"title": "Заполнить профиль", "proof_type": "text"}])
        sub = Submission(task_id=t.id, user_id=WORKER, reward=Decimal(90), status="in_progress")
        s.add(sub)
        await s.commit()
        sid = sub.id
    await feed(cb(WORKER, f"proof:{sid}"))
    await feed(msg(WORKER, "Почта test@example.com"))
    assert any("отправлен на проверку" in x for x in tg.texts_to(WORKER))
    assert any("Проверь этап 1 из 2" in x for x in tg.texts_to(ADMIN))
    assert f"g:ok:{sid}" in tg.last_markup_data()
    await feed(msg(WORKER, "Профиль заполнил"))  # раньше времени — снова экран ожидания, этап не засчитан
    async with sm() as s:
        assert (await s.get(Submission, sid)).step_index == 1

    await feed(cb(ADMIN, f"g:re:{sid}"))
    assert f"g:rew:{sid}" in tg.last_markup_data()
    await feed(cb(ADMIN, f"g:rew:{sid}"))
    await feed(msg(ADMIN, "Нужен скрин письма"))
    async with sm() as s:
        sub = await s.get(Submission, sid)
        assert sub.gate_step is None and sub.step_index == 0 and sub.gate_note == "Нужен скрин письма"
    assert any("нужно переделать" in x and "Нужен скрин письма" in x for x in tg.texts_to(WORKER))
    await feed(cb(WORKER, f"proof:{sid}"))
    await feed(msg(WORKER, "Почта и письмо подтверждены"))
    await feed(cb(ADMIN, f"g:ok:{sid}"))
    last = tg.texts_to(WORKER)[-1]
    assert "проверен — открыт следующий" in last and "Заполнить профиль" in last
    await feed(cb(WORKER, f"proof:{sid}"))
    await feed(msg(WORKER, "Профиль заполнил"))
    async with sm() as s:
        assert (await s.get(Submission, sid)).status == "submitted"


async def test_close_slot_from_bot_chat(env):
    """Отклонил в чате бота → кнопка «Не публиковать место заново» → место закрыто, и его можно вернуть."""
    from bot import services as S

    feed, tg, sm = env
    await feed(msg(ADMIN, "/start"))
    await feed(msg(WORKER, "/start"))
    async with sm() as s:
        t = Task(title="Отзыв", category="Отзывы", description="", price=Decimal(90), status="active", created_by=ADMIN,
                 min_seconds=0, instruction="", proof_type="any", total_limit=1)
        s.add(t)
        await s.flush()
        sub = Submission(task_id=t.id, user_id=WORKER, reward=Decimal(90), status="submitted", submitted_at=S.utcnow())
        s.add(sub)
        await s.commit()
        tid, sid = t.id, sub.id

    async def taken():
        async with sm() as s:
            return await S.taken_count(s, await s.get(Task, tid))
    await feed(cb(ADMIN, f"m:rr:{sid}:0"))
    assert await taken() == 0 and f"m:nf:{sid}:1" in str([getattr(c, "reply_markup", None) for c in tg.calls])
    await feed(cb(WORKER, f"m:nf:{sid}:1"))  # исполнитель чужой кнопкой ничего не закроет
    assert await taken() == 0
    await feed(cb(ADMIN, f"m:nf:{sid}:1"))
    assert await taken() == 1
    await feed(cb(ADMIN, f"m:nf:{sid}:0"))
    assert await taken() == 0
