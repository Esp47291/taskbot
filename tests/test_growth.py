"""Аналитика роста: зарабатывающие, путь новичка, пустая лента, ушедшие и оставшиеся, скорость денег, выводы."""
from __future__ import annotations

import os
from datetime import timedelta
from decimal import Decimal

os.environ.setdefault("BOT_TOKEN", "123456:TEST")

from aiohttp.test_utils import TestClient, TestServer  # noqa: E402
from aiogram import Bot  # noqa: E402
from sqlalchemy import select  # noqa: E402

from bot import growth as G  # noqa: E402
from bot import services as S  # noqa: E402
from bot import webapp as W  # noqa: E402
from bot.config import settings  # noqa: E402
from bot.db import Event, FeedView, Submission, Task, User, Withdrawal, make_sessionmaker  # noqa: E402
from conftest import fresh_engine  # noqa: E402
from test_flow import FakeSession  # noqa: E402
from test_webapp import TOKEN, init_data  # noqa: E402

ADMIN, MAN = 1, 300


async def test_growth_report():
    settings.ADMIN_IDS = str(ADMIN)
    engine = await fresh_engine()
    sm = make_sessionmaker(engine)
    now = S.utcnow()
    H = lambda h: now - timedelta(hours=h)  # noqa: E731
    async with sm() as s:
        s.add_all([User(id=ADMIN, full_name="Админ", role="admin"), User(id=MAN, full_name="Маша", role="manager")])
        t = Task(title="Отзыв", category="Отзывы", price=Decimal(100), status="active", instruction="", proof_type="any",
                 created_by=MAN, created_at=H(24 * 40))
        fresh_task = Task(title="Новое", category="Отзывы", price=Decimal(50), status="active", instruction="",
                          proof_type="any", created_at=H(30), total_limit=1)
        s.add_all([t, fresh_task])
        await s.flush()
        uid = 1000
        # 6 ушедших: пришли 40 дней назад, первый отчёт отклонён, долго ждали проверку, видели пустую ленту
        for i in range(6):
            uid += 1
            s.add(User(id=uid, full_name=f"Ушёл {i}", created_at=H(24 * 40), last_active_at=H(24 * 30)))
            await s.flush()
            s.add(Submission(task_id=t.id, user_id=uid, reward=Decimal(100), status="rejected" if i < 5 else "approved",
                             started_at=H(24 * 39), submitted_at=H(24 * 39 - 1), reviewed_at=H(24 * 39 - 1 - 60)))
            for k in range(3):
                s.add(FeedView(user_id=uid, available=0, created_at=H(24 * 35 + k)))
        # 6 оставшихся: первый отчёт принят быстро, заходят сейчас
        for i in range(6):
            uid += 1
            s.add(User(id=uid, full_name=f"Остался {i}", created_at=H(24 * 40), last_active_at=H(5)))
            await s.flush()
            s.add(Submission(task_id=t.id, user_id=uid, reward=Decimal(100), status="approved" if i else "rejected",
                             started_at=H(24 * 39), submitted_at=H(24 * 39 - 1), reviewed_at=H(24 * 39 - 3)))
            s.add(Submission(task_id=t.id, user_id=uid, reward=Decimal(100), status="approved",
                             started_at=H(30), submitted_at=H(29), reviewed_at=H(5)))
            s.add(Event(user_id=uid, step="open_categories", created_at=H(5)))
        # 4 новичка за 30 дней: 4 открыли ленту, 3 взяли, 2 сдали, 1 получил деньги и вывел
        for i in range(4):
            uid += 1
            s.add(User(id=uid, full_name=f"Новый {i}", created_at=H(24 * 5)))
            await s.flush()
            s.add(Event(user_id=uid, step="open_categories", created_at=H(24 * 5 - 1)))
            s.add(FeedView(user_id=uid, available=0 if i < 2 else 3, created_at=H(24 * 2 + i)))
            if i < 3:
                s.add(Submission(task_id=fresh_task.id if i == 0 else t.id, user_id=uid, reward=Decimal(100),
                                 status="approved" if i == 0 else ("submitted" if i == 1 else "cancelled"),
                                 started_at=H(24 * 5 - 2 if i else 29), submitted_at=H(24 * 5 - 3) if i < 2 else None,
                                 reviewed_at=H(24 * 2) if i == 0 else None))
            if i == 0:
                s.add(Withdrawal(user_id=uid, amount=Decimal(100), details="x", status="paid",
                                 created_at=H(40), processed_at=H(10)))
        s.add(Withdrawal(user_id=1001, amount=Decimal(50), details="x", status="pending", created_at=H(72)))
        await s.commit()

    async with sm() as s:
        r = await G.report(s)
    assert r["workers"] == 16
    # 1. зарабатывающие: на этой неделе — 6 оставшихся и новичок
    assert r["earners"][-1]["partial"] and r["earners"][-1]["earners"] >= 6
    # 2. путь новичка
    steps = {x["name"]: x for x in r["path"]["steps"]}
    assert r["path"]["joined"] == 4
    assert steps["Открыли задания"]["count"] == 4 and steps["Взяли первое задание"]["count"] == 3
    assert steps["Сдали первый отчёт"]["count"] == 2 and steps["Получили первые деньги"]["count"] == 1
    assert steps["Вывели деньги"]["count"] == 1 and steps["Взяли первое задание"]["median_h"] is not None
    # 3. пустая лента: 2 из 4 заходов за 14 дней пустые; новое задание разобрали быстро
    f = r["feed"]
    assert f["views"] == 4 and f["empty_pct"] == 50 and f["taken_new"] == 1 and f["take_median_h"] == 1.0
    assert f["open_now"] == 1  # «Новое» занято (лимит 1)
    # 4. ушедшие и оставшиеся
    c = r["churn"]
    assert (c["left"], c["stayed"], c["enough"]) == (6, 6, True)
    rows = {x["key"]: x for x in c["rows"]}
    assert rows["first_rejected"]["left"] == 83 and rows["first_rejected"]["stayed"] == 17
    assert rows["first_review_h"]["left"] == 60 and rows["first_review_h"]["stayed"] == 2
    assert rows["empty_views"]["left"] == 3 and rows["empty_views"]["stayed"] == 0
    # 5. скорость денег
    sp = r["speed"]
    assert sp["pending_payouts"] == 1 and sp["oldest_pending_h"] >= 71 and sp["payout_median_h"] == 30
    assert sp["managers"] and any(m["name"] == "Маша" for m in sp["managers"])
    # выводы
    text = " ".join(i["text"] for i in r["insights"])
    assert "первый отчёт отклоняли в 83%" in text and "пустую ленту" in text and "заявка на вывод ждёт" in text


async def test_feed_view_logged_and_endpoint():
    settings.ADMIN_IDS = str(ADMIN)
    engine = await fresh_engine()
    sm = make_sessionmaker(engine)
    bot = Bot(TOKEN, session=FakeSession())
    client = TestClient(TestServer(W.create_app(bot, sm, TOKEN)))
    await client.start_server()

    async def call(uid, method, path, **kw):
        resp = await client.request(method, path, headers={"X-Init-Data": init_data(uid)}, **kw)
        return resp.status, await resp.json()
    try:
        for u in (ADMIN, 777):
            await call(u, "GET", "/api/me")
        await call(777, "GET", "/api/tasks")
        await call(777, "GET", "/api/tasks")  # второй заход за 10 минут не пишем
        await call(ADMIN, "GET", "/api/tasks")  # админа не считаем
        async with sm() as s:
            rows = (await s.execute(select(FeedView))).scalars().all()
            assert [(x.user_id, x.available) for x in rows] == [(777, 0)]
        assert (await call(777, "GET", "/api/staff/analytics/growth"))[0] == 403
        st, r = await call(ADMIN, "GET", "/api/staff/analytics/growth")
        assert st == 200 and r["feed"]["views"] == 1 and r["feed"]["empty_pct"] == 100 and r["insights"]
    finally:
        await client.close()
        await engine.dispose()
