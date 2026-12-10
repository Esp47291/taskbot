"""Порядок в ленте: одинаковые задания по очереди и ближе по городу, закончившиеся скрыты.
Панель: «на проверке» / «выполнено». Срок проверки у каждого задания свой (1–10 дней)."""
from __future__ import annotations

import os
from datetime import timedelta

from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer

os.environ.setdefault("BOT_TOKEN", "123456:TEST")
from aiogram import Bot  # noqa: E402

from bot import services as S  # noqa: E402
from bot import webapp as W  # noqa: E402
from bot.config import settings  # noqa: E402
from bot.db import Submission, make_sessionmaker  # noqa: E402
from conftest import fresh_engine  # noqa: E402
from test_flow import FakeSession  # noqa: E402
from test_webapp import TOKEN, init_data  # noqa: E402

ADMIN, MANAGER, KAZAN, NOCITY, OTHER = 1, 300, 501, 502, 503


async def test_feed_order_review_status_and_days():
    settings.ADMIN_IDS = str(ADMIN)
    engine = await fresh_engine()
    sm = make_sessionmaker(engine)
    client = TestClient(TestServer(W.create_app(Bot(TOKEN, session=FakeSession()), sm, TOKEN)))
    await client.start_server()

    async def call(uid, method, path, **kw):
        resp = await client.request(method, path, headers={"X-Init-Data": init_data(uid)}, **kw)
        return resp.status, await resp.json()

    async def task(title, cat="Опросы", **extra):
        st, r = await call(MANAGER, "POST", "/api/staff/tasks", json={
            "title": title, "category": cat, "price": "40", "status": "active", "min_seconds": 0,
            "steps": [{"title": "Ответ", "instruction": "", "proof": "text"}], **extra})
        assert st == 200, r
        return r["task"]["id"]

    async def feed(uid):
        _, r = await call(uid, "GET", "/api/tasks")
        return [t["id"] for c in r["categories"] for t in c["tasks"]], {t["id"]: t["reason"] for t in r["locked"]}

    async def do(uid, tid):
        st, _ = await call(uid, "POST", f"/api/tasks/{tid}/start", json={})
        assert st == 200
        st, r = await call(uid, "POST", "/api/current/step", data=FormData({"text": "Развёрнутый ответ на вопрос"}))
        assert st == 200 and r["finished"]
        return r

    try:
        for u in (ADMIN, MANAGER, KAZAN, NOCITY, OTHER):
            await call(u, "GET", "/api/me")
        await call(ADMIN, "POST", "/api/staff/role", json={"user": str(MANAGER), "role": "manager"})
        await call(KAZAN, "POST", "/api/profile", json={"city": "Казань"})

        msk = await task("Оценить кофейню", city="Москва", city_radius=0)
        kzn = await task("Оценить кофейню", city="Казань", city_radius=0)
        anyc = await task("Оценить кофейню")
        q1 = await task("Анкета", total_limit=1, review_days=7)
        q2 = await task("Анкета", total_limit=1)
        st, r = await call(MANAGER, "POST", "/api/staff/tasks", json={
            "title": "X", "category": "Опросы", "price": "40", "review_days": 11,
            "steps": [{"title": "Ответ", "instruction": "", "proof": "text"}]})
        assert st == 400

        # своё по городу вместо остальных копий; без города — общая копия; первой в очереди — раньше созданная
        open_k, locked_k = await feed(KAZAN)
        assert kzn in open_k and msk not in open_k and anyc not in open_k and msk not in locked_k
        assert q1 in open_k and q2 not in open_k
        open_n, locked_n = await feed(NOCITY)
        assert anyc in open_n and kzn not in locked_n and msk not in locked_n  # копии одного задания не мусорят

        # срок проверки задания видит исполнитель
        _, r = await call(KAZAN, "GET", f"/api/tasks/{q1}")
        assert r["task"]["review_days"] == 7
        r = await do(OTHER, q1)
        assert r["review_days"] == 7
        # q1 разобрано — следующий в очереди q2, а закончившееся q1 не висит в ленте
        open_k, locked_k = await feed(KAZAN)
        assert q2 in open_k and q1 not in open_k and q1 not in locked_k

        # панель: разобранное задание с непроверенным отчётом — «на проверке»
        _, r = await call(MANAGER, "GET", "/api/staff/tasks")
        by = {t["id"]: t for t in r["tasks"]}
        assert by[q1]["view_status"] == "review" and by[q1]["left"] == 0 and by[q1]["review_days"] == 7
        assert by[q2]["view_status"] == "active" and by[q2]["review_days"] is None and by[q2]["review_days_eff"] == 3
        _, r = await call(MANAGER, "GET", "/api/staff/reviews")
        sid = r["reviews"][0]["id"]
        await call(MANAGER, "POST", f"/api/staff/reviews/{sid}/approve", json={})
        _, r = await call(MANAGER, "GET", "/api/staff/tasks")
        assert {t["id"]: t for t in r["tasks"]}[q1]["view_status"] == "done"

        # общий срок не больше 10 дней
        st, _ = await call(ADMIN, "POST", "/api/staff/settings", json={"review_days": "12"})
        assert st == 400

        # автопринятие по сроку задания: 2 дня назад — у задания на 1 день пора, на 7 дней — нет
        short = await task("Быстрая проверка", review_days=1)
        await do(NOCITY, short)
        await do(KAZAN, q2)
        async with sm() as s:
            for sub in (await s.execute(Submission.__table__.select().where(Submission.status == "submitted"))).all():
                row = await s.get(Submission, sub.id)
                row.submitted_at = S.utcnow() - timedelta(days=2)
            await s.execute(W.Task.__table__.update().where(W.Task.id == q2).values(review_days=7))
            await S.set_setting(s, "auto_approve", "1")  # автопринятие включено явно
            await s.commit()
            stale = await S.stale_reviews(s)
            assert [x.task_id for x in stale["auto"]] == [short]
            assert stale["days"] and set(stale["days"].values()) == {1, 7}
    finally:
        await client.close()
        await engine.dispose()
