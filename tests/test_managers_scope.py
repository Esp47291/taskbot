"""Админ и менеджеры: свои отчёты и чаты отдельно, чаты менеджеров — только просмотр, рабочий ник для исполнителей."""
from __future__ import annotations

import os

from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer

os.environ.setdefault("BOT_TOKEN", "123456:TEST")
from aiogram import Bot  # noqa: E402

from bot import webapp as W  # noqa: E402
from bot.config import settings  # noqa: E402
from bot.db import make_sessionmaker  # noqa: E402
from conftest import fresh_engine  # noqa: E402
from test_flow import FakeSession  # noqa: E402
from test_webapp import TOKEN, init_data  # noqa: E402

ADMIN, MAN, MAN2, WORKER = 1, 310, 311, 520
STAFF_CHAT = -100500


async def test_managers_scope():
    settings.ADMIN_IDS = str(ADMIN)
    settings.STAFF_CHAT_ID = STAFF_CHAT
    engine = await fresh_engine()
    sm = make_sessionmaker(engine)
    tg = FakeSession()
    client = TestClient(TestServer(W.create_app(Bot(TOKEN, session=tg), sm, TOKEN)))
    await client.start_server()

    async def call(uid, method, path, **kw):
        resp = await client.request(method, path, headers={"X-Init-Data": init_data(uid)}, **kw)
        return resp.status, await resp.json()

    async def task(owner, title):
        st, r = await call(owner, "POST", "/api/staff/tasks", json={
            "title": title, "category": "Опросы", "price": "50", "status": "active", "min_seconds": 0,
            "steps": [{"title": "Ответ", "instruction": "Ответь", "proof": "text"}]})
        assert st == 200, r
        return r["task"]["id"]

    try:
        for u in (ADMIN, MAN, MAN2, WORKER):
            await call(u, "GET", "/api/me")
        for m in (MAN, MAN2):
            await call(ADMIN, "POST", "/api/staff/role", json={"user": str(m), "role": "manager"})
        a, m, m2 = await task(ADMIN, "Опрос сервиса"), await task(MAN, "Опрос магазина"), await task(MAN2, "Опрос кафе")

        # ---- отчёты: по заданию менеджера — только ему, не админу и не в служебный чат
        for t in (a, m, m2):
            st, _ = await call(WORKER, "POST", f"/api/tasks/{t}/start", json={})
            assert st == 200
            st, r = await call(WORKER, "POST", "/api/current/step", data=FormData({"text": "Всё понравилось, удобно"}))
            assert st == 200 and r["finished"]
        reports = lambda chat: [x for x in tg.texts_to(chat) if "Новый отчёт" in x]  # noqa: E731
        assert len(reports(MAN)) == 1 and "Опрос магазина" in reports(MAN)[0]
        assert len(reports(STAFF_CHAT)) == 1 and "Опрос сервиса" in reports(STAFF_CHAT)[0]
        assert not reports(ADMIN) and len(reports(MAN2)) == 1

        # ---- проверка: у админа свои отдельно от менеджерских
        _, r = await call(ADMIN, "GET", "/api/staff/reviews?status=submitted")
        assert [x["task"]["id"] for x in r["reviews"]] == [a] and r["reviews"][0]["owner"] is None
        _, r = await call(ADMIN, "GET", "/api/staff/reviews?status=submitted&view=managers")
        assert sorted(x["task"]["id"] for x in r["reviews"]) == sorted([m, m2])
        assert {x["owner"]["id"] for x in r["reviews"]} == {MAN, MAN2}
        _, r = await call(ADMIN, "GET", f"/api/staff/reviews?status=submitted&view={MAN}")
        assert [x["task"]["id"] for x in r["reviews"]] == [m]
        _, r = await call(ADMIN, "GET", "/api/staff/reviews?status=submitted&view=all")
        assert len(r["reviews"]) == 3
        _, r = await call(MAN, "GET", "/api/staff/reviews?status=submitted&view=all")  # менеджеру view не помогает
        assert [x["task"]["id"] for x in r["reviews"]] == [m]
        _, s = await call(ADMIN, "GET", "/api/staff/summary")
        assert s["pending_reviews"] == 1 and s["pending_reviews_managers"] == 2
        _, s = await call(MAN, "GET", "/api/staff/summary")
        assert s["pending_reviews"] == 1 and "pending_reviews_managers" not in s

        # ---- чаты: менеджер видит только свои, админ — свои, а менеджерские отдельно
        for t in (a, m):
            st, _ = await call(WORKER, "POST", f"/api/thread/{t}/{WORKER}", json={"text": "Подскажите, где ссылка?"})
            assert st == 200
        _, r = await call(MAN, "GET", "/api/threads?as=staff&view=all")
        assert [x["task_id"] for x in r["threads"]] == [m]
        st, _ = await call(MAN, "GET", f"/api/thread/{a}/{WORKER}?as=staff")
        assert st == 403
        _, r = await call(ADMIN, "GET", "/api/threads?as=staff")
        assert [x["task_id"] for x in r["threads"]] == [a]
        _, r = await call(ADMIN, "GET", "/api/threads?as=staff&view=managers")
        assert [(x["task_id"], x["owner_name"]) for x in r["threads"]] == [(m, f"User{MAN}")]
        _, s = await call(ADMIN, "GET", "/api/staff/summary")
        assert s["unread"] == 1  # только свой чат
        assert any("Подскажите" in x for x in tg.texts_to(MAN)) and sum("Подскажите" in x for x in tg.texts_to(ADMIN)) == 1

        # админ смотрит чат менеджера: только чтение, непрочитанное у менеджера остаётся
        _, r = await call(ADMIN, "GET", f"/api/thread/{m}/{WORKER}?as=staff")
        assert r["observing"] and r["manager"]["name"] == f"User{MAN}" and len(r["messages"]) == 1
        _, s = await call(MAN, "GET", "/api/staff/summary")
        assert s["unread"] == 1
        st, r = await call(ADMIN, "POST", f"/api/thread/{m}/{WORKER}?as=staff", json={"text": "Ссылка в описании"})
        assert st == 403 and r["error"] == "observing"
        st, _ = await call(ADMIN, "POST", f"/api/thread/{m}/{WORKER}?as=staff", json={"text": "Ссылка в описании", "intervene": True})
        assert st == 200
        _, r = await call(ADMIN, "GET", f"/api/thread/{a}/{WORKER}?as=staff")  # свой чат — обычный
        assert not r["observing"]
        _, s = await call(ADMIN, "GET", "/api/staff/summary")
        assert s["unread"] == 0

        # ---- рабочий ник: только админ, вместо настоящего
        st, _ = await call(MAN, "POST", "/api/staff/public_username", json={"user": str(MAN), "value": "@hacker"})
        assert st == 403
        st, _ = await call(MAN, "POST", "/api/staff/settings", json={"work_username": "@hacker"})
        assert st == 403
        # рабочий ник админа — одна настройка на все его задания
        st, _ = await call(ADMIN, "POST", "/api/staff/settings", json={"work_username": "@team_work"})
        assert st == 200
        await call(ADMIN, "POST", f"/api/thread/{a}/{WORKER}?as=staff", json={"text": "Ссылка во втором этапе"})
        _, r = await call(WORKER, "GET", f"/api/thread/{a}/{WORKER}")
        assert r["peer"]["username"] == "team_work" and r["peer"]["name"] == "Команда сервиса"
        staff_msg = [x for x in r["messages"] if x["from_staff"]][0]
        assert staff_msg["sender"] == {"name": "Команда сервиса", "username": "team_work"}
        last = tg.texts_to(WORKER)[-1]
        assert "@team_work" in last and f"@u{ADMIN}" not in last
        _, r = await call(WORKER, "GET", f"/api/thread/{m}/{WORKER}")  # в чате менеджера — тоже без личного ника админа
        assert all(x["sender"]["username"] != f"u{ADMIN}" for x in r["messages"])
        # менеджеру админ тоже может задать рабочий ник; «-» — скрыть
        await call(ADMIN, "POST", "/api/staff/public_username", json={"user": str(MAN), "value": "-"})
        _, r = await call(WORKER, "GET", f"/api/thread/{m}/{WORKER}")
        assert r["peer"]["username"] is None and r["peer"]["name"] == f"User{MAN}"
        await call(ADMIN, "POST", "/api/staff/settings", json={"work_username": ""})
        _, r = await call(WORKER, "GET", f"/api/thread/{a}/{WORKER}")
        assert r["peer"]["username"] == f"u{ADMIN}"
    finally:
        settings.STAFF_CHAT_ID = None
        await client.close()
        await engine.dispose()


async def test_reviews_filter_by_worker():
    """Проверка: фильтр по исполнителю и сводка по исполнителям; кто и когда принял."""
    settings.ADMIN_IDS = str(ADMIN)
    engine = await fresh_engine()
    sm = make_sessionmaker(engine)
    client = TestClient(TestServer(W.create_app(Bot(TOKEN, session=FakeSession()), sm, TOKEN)))
    await client.start_server()

    async def call(uid, method, path, **kw):
        resp = await client.request(method, path, headers={"X-Init-Data": init_data(uid)}, **kw)
        return resp.status, await resp.json()

    try:
        for u in (ADMIN, WORKER, WORKER + 1):
            await call(u, "GET", "/api/me")
        tids = []
        for i in range(3):
            st, r = await call(ADMIN, "POST", "/api/staff/tasks", json={
                "title": f"Опрос {i}", "category": "Опросы", "price": "40", "status": "active", "min_seconds": 0,
                "steps": [{"title": "Ответ", "instruction": "Ответь", "proof": "text"}]})
            tids.append(r["task"]["id"])
        for uid, ts in ((WORKER, tids), (WORKER + 1, tids[:1])):
            for t in ts:
                await call(uid, "POST", f"/api/tasks/{t}/start", json={})
                await call(uid, "POST", "/api/current/step", data=FormData({"text": "Мой ответ на опрос"}))
        _, r = await call(ADMIN, "GET", "/api/staff/reviews?status=submitted")
        assert len(r["reviews"]) == 4
        assert [(w["id"], w["count"], w["sum"]) for w in r["workers"]] == [(WORKER, 3, 120), (WORKER + 1, 1, 40)]
        _, r = await call(ADMIN, "GET", f"/api/staff/reviews?status=submitted&worker={WORKER + 1}")
        assert [x["worker"]["id"] for x in r["reviews"]] == [WORKER + 1] and len(r["workers"]) == 2
        sid = r["reviews"][0]["id"]
        await call(ADMIN, "POST", f"/api/staff/reviews/{sid}/approve")
        _, r = await call(ADMIN, "GET", "/api/staff/reviews?status=done")
        assert r["reviews"][0]["reviewer"] == f"User{ADMIN}" and r["reviews"][0]["reviewed_at"]
        assert r["workers"] == [{"id": WORKER + 1, "name": f"User{WORKER + 1}", "username": f"u{WORKER + 1}", "count": 1, "sum": 40}]
    finally:
        await client.close()
        await engine.dispose()
