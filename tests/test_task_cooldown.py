"""Отлёжка: своя у задания (такое же задание или вся сфера) и общая для всех заданий без своей."""
from __future__ import annotations

import os

from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer

os.environ.setdefault("BOT_TOKEN", "123456:TEST")
from aiogram import Bot  # noqa: E402

from bot import webapp as W  # noqa: E402
from bot.config import settings  # noqa: E402
from bot import services as S  # noqa: E402
from bot.db import Task, make_sessionmaker  # noqa: E402
from conftest import fresh_engine  # noqa: E402
from test_flow import FakeSession  # noqa: E402
from test_webapp import TOKEN, init_data  # noqa: E402

ADMIN, MAN_A, MAN_B, WORKER = 1, 310, 311, 520


async def test_task_cooldown():
    settings.ADMIN_IDS = str(ADMIN)
    engine = await fresh_engine()
    sm = make_sessionmaker(engine)
    client = TestClient(TestServer(W.create_app(Bot(TOKEN, session=FakeSession()), sm, TOKEN)))
    await client.start_server()

    async def call(uid, method, path, **kw):
        resp = await client.request(method, path, headers={"X-Init-Data": init_data(uid)}, **kw)
        return resp.status, await resp.json()

    async def task(owner, cat, title, **extra):
        st, r = await call(owner, "POST", "/api/staff/tasks", json={
            "title": title, "category": cat, "price": "60", "status": "active", "min_seconds": 0,
            "steps": [{"title": "Ссылка", "instruction": "Пришли ссылку", "proof": "text"}], **extra})
        assert st == 200, r
        return r["task"]

    async def do(tid):
        st, r = await call(WORKER, "POST", f"/api/tasks/{tid}/start", json={})
        if st != 200:
            return st, r
        return await call(WORKER, "POST", "/api/current/step", data=FormData({"text": "https://example.com/ad/1"}))

    async def why(t):
        """Почему исполнитель не может взять задание: (код, текст) или (None, "")."""
        async with sm() as session:
            return await S.task_status(session, await session.get(Task, t["id"]), WORKER)

    try:
        for u in (ADMIN, MAN_A, MAN_B, WORKER):
            await call(u, "GET", "/api/me")
        for m in (MAN_A, MAN_B):
            await call(ADMIN, "POST", "/api/staff/role", json={"user": str(m), "role": "manager"})

        # неверные значения
        st, r = await call(MAN_A, "POST", "/api/staff/tasks", json={
            "title": "X", "category": "Y", "price": "10", "cd_hours": -1,
            "steps": [{"title": "s", "proof": "text"}]})
        assert st == 400 and r["field"] == "cd_hours"
        st, r = await call(MAN_A, "POST", "/api/staff/tasks", json={
            "title": "X", "category": "Y", "price": "10", "cd_scope": "all",
            "steps": [{"title": "s", "proof": "text"}]})
        assert st == 400 and r["field"] == "cd_scope"

        b = await task(MAN_B, "Объявления", "Объявление на Авито")  # без своей отлёжки
        a = await task(MAN_A, "Объявления", "объявление  на авито", cd_hours=72)  # такое же, у другого менеджера
        c = await task(MAN_A, "Объявления", "Пост в группе", cd_hours=48, cd_scope="category")
        d = await task(MAN_A, "Объявления", "Объявление на Авито", cd_hours=0)  # отлёжка выключена
        other = await task(MAN_A, "Опросы", "Опрос", cd_hours=48, cd_scope="category")
        assert a["cd_hours"] == 72 and a["cd_scope"] == "title" and b["cd_hours"] is None and c["cd_scope"] == "category"

        _, r = await call(WORKER, "GET", f"/api/tasks/{a['id']}")
        assert r["task"]["cooldown"] == {"hours": 72, "scope": "title", "category": "Объявления"}
        _, r = await call(WORKER, "GET", f"/api/tasks/{b['id']}")
        assert r["task"]["cooldown"] is None

        st, r = await do(b["id"])
        assert st == 200 and r["finished"]
        # такое же задание у другого менеджера — нельзя, пока не пройдёт отлёжка
        code, text = await why(a)
        assert code == "similar" and text.startswith("Такое задание ты делал сегодня, снова можно")
        st, r = await call(WORKER, "POST", f"/api/tasks/{a['id']}/start", json={"ack_similar": True})
        assert st == 409
        st, _ = await call(WORKER, "GET", f"/api/tasks/{a['id']}")
        assert st == 404
        # вся сфера — тоже нельзя, с другим текстом
        code, text = await why(c)
        assert code == "similar" and text.startswith("Похожее было")
        # отлёжка выключена у задания — можно; другая сфера — можно
        assert (await why(d))[0] is None and (await why(other))[0] is None

        # общая отлёжка: только админ, действует на задания без своей
        st, _ = await call(MAN_A, "POST", "/api/staff/cooldowns/general", json={"hours": 48})
        assert st == 403
        st, r = await call(ADMIN, "POST", "/api/staff/cooldowns/general", json={"hours": 48, "scope": "title"})
        assert r["general"] == {"hours": 48, "scope": "title"}
        _, r = await call(ADMIN, "GET", "/api/staff/cooldowns")
        assert r["general"] == {"hours": 48, "scope": "title"}
        _, r = await call(MAN_A, "GET", "/api/staff/tasks")
        assert r["cd_general"] == {"hours": 48, "scope": "title"}
        e = await task(MAN_A, "Объявления", "Объявление на Авито")
        rep = await task(MAN_A, "Отзывы", "Фото витрины", per_user_limit=2)
        assert (await why(e))[0] == "similar" and (await why(d))[0] is None
        _, r = await call(WORKER, "GET", f"/api/tasks/{rep['id']}")
        assert r["task"]["cooldown"] == {"hours": 48, "scope": "title", "category": "Отзывы"}
        # общая отлёжка не мешает повторять то же задание: повторы задаёт «пауза между повторами»
        assert (await do(rep["id"]))[0] == 200
        assert (await do(rep["id"]))[0] == 200

        # своя отлёжка считает и повторы этого же задания
        f = await task(MAN_B, "Фото", "Фото подъезда", per_user_limit=3, cd_hours=24)
        assert (await do(f["id"]))[0] == 200
        assert (await why(f))[0] == "similar"

        # снять своё значение — вернуться к общей
        st, r = await call(MAN_A, "POST", f"/api/staff/tasks/{d['id']}", json={"cd_hours": None})
        assert st == 200 and r["task"]["cd_hours"] is None
        assert (await why(d))[0] == "similar"
    finally:
        await client.close()
        await engine.dispose()
