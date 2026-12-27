"""Таймер на выполнение: у задания может быть своё время (от 5 минут), иначе — общий таймер из настроек.
Его видит исполнитель, по нему считается остаток, напоминание и просрочка. «Ближайшие исполнители» — видно, докуда дошёл круг."""
from __future__ import annotations

import os
from datetime import timedelta

from aiohttp.test_utils import TestClient, TestServer

os.environ.setdefault("BOT_TOKEN", "123456:TEST")
from aiogram import Bot  # noqa: E402

from bot import geo  # noqa: E402
from bot import services as S  # noqa: E402
from bot import webapp as W  # noqa: E402
from bot.config import settings  # noqa: E402
from bot.db import Submission, Task, make_sessionmaker  # noqa: E402
from conftest import fresh_engine  # noqa: E402
from sqlalchemy import select  # noqa: E402
from test_flow import FakeSession  # noqa: E402
from test_webapp import TOKEN, init_data  # noqa: E402

ADMIN, MAN, WORKER, WORKER2 = 1, 360, 560, 561


async def test_own_timer_and_general():
    settings.ADMIN_IDS = str(ADMIN)
    settings.STAFF_CHAT_ID = None
    engine = await fresh_engine()
    sm = make_sessionmaker(engine)
    client = TestClient(TestServer(W.create_app(Bot(TOKEN, session=FakeSession()), sm, TOKEN)))
    await client.start_server()

    async def call(uid, method, path, **kw):
        resp = await client.request(method, path, headers={"X-Init-Data": init_data(uid)}, **kw)
        return resp.status, await resp.json()

    try:
        for u in (ADMIN, MAN, WORKER, WORKER2):
            await call(u, "GET", "/api/me")
        await call(ADMIN, "POST", "/api/staff/role", json={"user": str(MAN), "role": "manager"})
        _, me = await call(MAN, "GET", "/api/me")
        assert me["timeout_general"] == 60 and me["nearest_steps"] == list(geo.NEAREST_STEPS)

        base = {"category": "Отзывы", "price": "50", "status": "active", "min_seconds": 0, "duration_min": 5,
                "steps": [{"title": "Сделать", "instruction": "", "proof": "text"}]}
        # своё время: меньше 5 минут, больше суток и не число — понятная ошибка
        for bad in (3, 2000, "abc"):
            st, r = await call(MAN, "POST", "/api/staff/tasks", json={**base, "title": "x", "timeout_min": bad})
            assert st == 400 and r.get("field") == "timeout_min", (bad, r)
        st, r = await call(MAN, "POST", "/api/staff/tasks", json={**base, "title": "Быстрое", "timeout_min": 5})
        assert st == 200 and r["task"]["timeout_min"] == 5, r
        fast = r["task"]["id"]
        st, r = await call(MAN, "POST", "/api/staff/tasks", json={**base, "title": "Обычное"})
        assert st == 200 and r["task"]["timeout_min"] is None
        usual = r["task"]["id"]

        # исполнитель видит своё время задания до старта
        _, d = await call(WORKER, "GET", f"/api/tasks/{fast}")
        assert d["timeout_min"] == 5
        _, d = await call(WORKER2, "GET", f"/api/tasks/{usual}")
        assert d["timeout_min"] == 60

        await call(WORKER, "POST", f"/api/tasks/{fast}/start", json={})
        await call(WORKER2, "POST", f"/api/tasks/{usual}/start", json={})
        _, m1 = await call(WORKER, "GET", "/api/me")
        _, m2 = await call(WORKER2, "GET", "/api/me")
        assert 280 <= m1["current"]["seconds_left"] <= 300, m1["current"]
        assert 3580 <= m2["current"]["seconds_left"] <= 3600, m2["current"]

        # 3 минуты: у «быстрого» напоминание (половина срока), у обычного — тишина
        async with sm() as s:
            for sub in (await s.execute(select(Submission))).scalars():
                sub.started_at = S.utcnow() - timedelta(minutes=3)
            await s.commit()
            remind, expired = await S.expire_overdue(s)
            await s.commit()
            assert [x.user_id for x in remind] == [WORKER] and not expired
        # 6 минут: «быстрое» просрочено, обычное идёт дальше
        async with sm() as s:
            for sub in (await s.execute(select(Submission))).scalars():
                sub.started_at = S.utcnow() - timedelta(minutes=6)
            await s.commit()
            remind, expired = await S.expire_overdue(s)
            await s.commit()
            assert [x.user_id for x in expired] == [WORKER] and not remind
            assert (await s.get(Task, fast)).timeout_min == 5

        # вернуть общий таймер: пустое значение
        st, r = await call(MAN, "POST", f"/api/staff/tasks/{fast}", json={"timeout_min": ""})
        assert st == 200 and r["task"]["timeout_min"] is None, r
        # шаблон помнит своё время
        st, r = await call(MAN, "POST", "/api/staff/templates", json={"name": "С таймером", "data": {**base, "title": "Т", "timeout_min": 15}})
        assert st == 200, r
        _, lst = await call(MAN, "GET", "/api/staff/templates")
        assert any(t["data"].get("timeout_min") == 15 for t in lst["templates"]), lst
    finally:
        await client.close()
        await engine.dispose()


async def test_nearest_circle_on_card():
    """В карточке задания видно, докуда сейчас дошёл круг «Ближайших» и когда станет шире."""
    settings.ADMIN_IDS = str(ADMIN)
    engine = await fresh_engine()
    sm = make_sessionmaker(engine)
    client = TestClient(TestServer(W.create_app(Bot(TOKEN, session=FakeSession()), sm, TOKEN)))
    await client.start_server()

    async def call(uid, method, path, **kw):
        resp = await client.request(method, path, headers={"X-Init-Data": init_data(uid)}, **kw)
        return resp.status, await resp.json()

    try:
        await call(ADMIN, "GET", "/api/me")
        base = {"category": "Офлайн", "price": "100", "status": "active", "city": "Казань",
                "steps": [{"title": "Сходить", "instruction": "", "proof": "text"}]}
        _, r = await call(ADMIN, "POST", "/api/staff/tasks", json={**base, "title": "Кафе", "city_radius": -1})
        tid = r["task"]["id"]
        assert r["task"]["near"]["km"] == 0 and r["task"]["near"]["next"]
        _, r = await call(ADMIN, "POST", "/api/staff/tasks", json={**base, "title": "Кафе 2", "city_radius": 100})
        assert r["task"]["near"] is None  # обычный радиус — без круга
        step = float(await _num(sm, "nearest_step_hours"))
        async with sm() as s:
            t = await s.get(Task, tid)
            t.published_at = S.utcnow() - timedelta(hours=step * 2, minutes=1)
            await s.commit()
        _, r = await call(ADMIN, "GET", f"/api/staff/tasks/{tid}")
        assert r["task"]["near"]["km"] == geo.NEAREST_STEPS[2], r["task"]["near"]
        async with sm() as s:
            t = await s.get(Task, tid)
            t.published_at = S.utcnow() - timedelta(hours=step * (len(geo.NEAREST_STEPS) + 1))
            await s.commit()
        _, r = await call(ADMIN, "GET", f"/api/staff/tasks/{tid}")
        assert r["task"]["near"] == {"km": None, "next": None}  # круг открыт всем
    finally:
        await client.close()
        await engine.dispose()


async def _num(sm, key):
    async with sm() as s:
        return await S.get_num(s, key)
