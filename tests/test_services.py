"""Смоук-тест бизнес-логики на SQLite в памяти: python -m pytest -q"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest

from bot import services as S
from bot.db import Submission, Task, User, make_sessionmaker
from conftest import fresh_engine


@pytest.fixture
async def session():
    engine = await fresh_engine()
    async with make_sessionmaker(engine)() as s:
        yield s
    await engine.dispose()


async def mk_user(s, uid, ref=None):
    u, _ = await S.get_or_create_user(s, uid, f"u{uid}", f"User {uid}", ref, {1})
    return u


async def mk_task(s, **kw):
    kw.setdefault("proof_type", "any")
    t = Task(title="Оценить логотип", category="Дизайн", description="d", instruction="i",
             price=Decimal("100"), status="active", min_seconds=0, **kw)
    s.add(t)
    await s.flush()
    return t


async def do_task(s, uid, task):
    sub, err = await S.start_task(s, uid, task.id)
    assert err is None, err
    assert await S.submit_proof(s, sub, task, None, "мой отзыв о дизайне") is None
    return sub


async def test_referral_chain_and_payouts(session):
    s = session
    admin = await mk_user(s, 1)
    assert admin.role == "admin"
    r2 = await mk_user(s, 10)
    r1 = await mk_user(s, 11, "10")
    w = await mk_user(s, 12, "11")
    self_ref = await mk_user(s, 13, "13")
    assert r1.referrer_id == 10 and w.referrer_id == 11 and self_ref.referrer_id is None
    # повторный /start с чужой ссылкой не меняет реферера
    again, created = await S.get_or_create_user(s, 12, "u12", "User 12", "10", {1})
    assert not created and again.referrer_id == 11

    task = await mk_task(s)
    sub = await do_task(s, w.id, task)
    res = await S.approve_submission(s, sub.id, admin.id)
    assert res.ok
    assert w.balance == Decimal("100.00")
    assert r1.balance == Decimal("20.00")
    assert r2.balance == Decimal("5.00")
    # повторное одобрение ничего не начисляет
    assert not (await S.approve_submission(s, sub.id, admin.id)).ok
    assert w.balance == Decimal("100.00")
    # repeat_hours=0: второй раз задание не выдаётся
    assert not await S.task_available(s, task, w.id)
    st = await S.user_stats(s, r2.id)
    assert st["ref_l1"] == 1 and st["ref_l2"] == 1 and st["earned_refs"] == Decimal("5")


async def test_limits_hide_and_repeat(session):
    s = session
    for uid in (1, 2, 3, 4):
        await mk_user(s, uid)
    task = await mk_task(s, daily_limit=2, repeat_hours=24, per_user_limit=0)
    await do_task(s, 2, task)
    await do_task(s, 3, task)
    assert not await S.task_available(s, task, 4)  # дневной лимит
    task.daily_limit = 0
    assert await S.task_available(s, task, 4)
    await S.hide_task(s, 4, task.id)
    assert not await S.task_available(s, task, 4)  # скрыто
    assert not await S.task_available(s, task, 2)  # интервал повтора 24 ч
    sub2 = (await s.get(Submission, 1))
    sub2.started_at -= timedelta(hours=25)
    assert await S.task_available(s, task, 2)
    # нельзя взять два задания сразу
    t2 = await mk_task(s)
    sub, _ = await S.start_task(s, 2, t2.id)
    _, err = await S.start_task(s, 2, task.id)
    assert err == "busy"


async def test_proof_rules_and_reject_bonus(session):
    s = session
    await mk_user(s, 1)
    await mk_user(s, 2)
    task = await mk_task(s, proof_type="photo")
    task.min_seconds = 60
    sub, _ = await S.start_task(s, 2, task.id)
    assert await S.submit_proof(s, sub, task, None, "текст") == "wrong_type"
    assert (await S.submit_proof(s, sub, task, "file123", None)).startswith("too_fast")
    sub.started_at -= timedelta(seconds=61)
    assert await S.submit_proof(s, sub, task, "file123", None) is None
    await S.set_setting(s, "reject_bonus", "20")
    res = await S.reject_submission(s, sub.id, 1, "Скриншот не подходит")
    assert res.ok and res.payouts[0].amount == Decimal("20")
    assert (await s.get(User, 2)).balance == Decimal("20.00")
    # после отказа можно попробовать снова
    assert await S.task_available(s, task, 2)


async def test_withdrawals(session):
    s = session
    await mk_user(s, 1)
    u = await mk_user(s, 2)
    await S.change_balance(s, 2, Decimal("150"), "admin_adjust")
    _, err = await S.create_withdrawal(s, 2, Decimal("100"))
    assert err == "no_details"
    u.payout_details = "СБП +7900"
    _, err = await S.create_withdrawal(s, 2, Decimal("50"))
    assert err == "too_small"
    _, err = await S.create_withdrawal(s, 2, Decimal("500"))
    assert err == "too_big"
    w, err = await S.create_withdrawal(s, 2, Decimal("120"))
    assert err is None and u.balance == Decimal("30.00")
    _, err = await S.create_withdrawal(s, 2, Decimal("10"))
    assert err == "has_pending"
    assert await S.process_withdrawal(s, w.id, 1, paid=False)
    assert u.balance == Decimal("150.00")
    assert await S.process_withdrawal(s, w.id, 1, paid=True) is None  # уже обработана


async def test_expire_and_analytics(session):
    s = session
    await mk_user(s, 1)
    await mk_user(s, 2)
    await S.log_event(s, 2, "start")
    task = await mk_task(s)
    sub, _ = await S.start_task(s, 2, task.id)
    sub.started_at -= timedelta(minutes=35)
    remind, expired = await S.expire_overdue(s)
    assert [x.id for x in remind] == [sub.id] and not expired
    remind, _ = await S.expire_overdue(s)
    assert not remind  # напоминание одно
    sub.started_at -= timedelta(minutes=30)
    _, expired = await S.expire_overdue(s)
    assert expired and sub.status == "expired"
    assert await S.task_available(s, task, 2)  # просроченное не блокирует
    summary = await S.analytics_summary(s)
    assert summary["users_total"] == 2
    funnel = await S.funnel(s, 7)
    assert funnel[0] == ("Нажал /start", 1)
    assert (await S.task_stats(s, task.id))["taken"] == 1


def test_money_parsing():
    assert S.parse_money("100,5") == Decimal("100.50")
    assert S.parse_money("abc") is None
    assert S.parse_money("NaN") is None
    assert S.fmt_money(Decimal("1234.5")) == "1 234.50 ₽"


async def test_per_user_limit_and_gender(session):
    s = session
    await mk_user(s, 1)
    u = await mk_user(s, 2)
    task = await mk_task(s, per_user_limit=2, repeat_hours=0)
    for _ in range(2):
        sub = await do_task(s, 2, task)
        assert (await S.approve_submission(s, sub.id, 1)).ok
    assert not await S.task_available(s, task, 2)  # лимит 2 раза исчерпан
    t2 = await mk_task(s, gender="female")
    assert not await S.task_available(s, t2, 2)  # пол не указан
    assert await S.gender_hidden_count(s, u) == 1
    u.gender = "male"
    assert not await S.task_available(s, t2, 2)
    u.gender = "female"
    assert await S.task_available(s, t2, 2)


async def test_welcome_bonus_locked_until_first_task(session):
    s = session
    await S.set_setting(s, "welcome_bonus", "20")
    await mk_user(s, 1)
    u = await mk_user(s, 2)
    assert u.balance == Decimal("20.00")
    await S.set_setting(s, "min_withdraw", "10")
    u.payout_details = "СБП +7900"
    _, err = await S.create_withdrawal(s, 2, Decimal("20"))
    assert err == "bonus_locked"
    _, err = await S.create_withdrawal(s, 2, Decimal("20"), method="stars")
    assert err == "no_username"  # звёзды включены, но у пользователя нет @username
    _, err = await S.create_withdrawal(s, 2, Decimal("20"), method="crypto")
    assert err == "method_soon"  # без CRYPTO_PAY_TOKEN CryptoBot недоступен
    sub = await do_task(s, 2, await mk_task(s))
    await S.approve_submission(s, sub.id, 1)
    w, err = await S.create_withdrawal(s, 2, Decimal("120"))
    assert err is None and u.balance == Decimal("0.00")
    again, created = await S.get_or_create_user(s, 2, "u2", "User 2", None, {1})
    assert not created  # повторный вход бонус не даёт


async def test_fee_in_manager_stats(session):
    s = session
    await mk_user(s, 1)
    mgr = await mk_user(s, 3)
    mgr.role = "manager"
    await mk_user(s, 2)
    await mk_user(s, 4)
    for price, uid in ((Decimal("130"), 2), (Decimal("40"), 4)):
        t = await mk_task(s)
        t.price, t.created_by = price, 3
        sub = await do_task(s, uid, t)
        await S.approve_submission(s, sub.id, 3)
    st = await S.manager_stats(s, 3)
    # 12% от 130 = 15.60; от 40 = 4.80 -> минимум 15
    assert st["fee"] == Decimal("30.60") and st["paid"] == Decimal("170")
