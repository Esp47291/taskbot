"""Правила сферы: админ задаёт, исполнитель видит в задании, бот присылает при первом задании сферы."""
from __future__ import annotations

import os

os.environ.setdefault("BOT_TOKEN", "123456:TEST")

from aiohttp.test_utils import TestClient, TestServer  # noqa: E402
from aiogram import Bot  # noqa: E402

from bot import webapp as W  # noqa: E402
from bot.config import settings  # noqa: E402
from bot.db import make_sessionmaker  # noqa: E402
from conftest import fresh_engine  # noqa: E402
from test_flow import FakeSession  # noqa: E402
from test_webapp import TOKEN, init_data  # noqa: E402

ADMIN, MAN, WORKER = 1, 300, 888


async def test_category_rules():
    settings.ADMIN_IDS = str(ADMIN)
    engine = await fresh_engine()
    sm = make_sessionmaker(engine)
    tg = FakeSession()
    bot = Bot(TOKEN, session=tg)
    client = TestClient(TestServer(W.create_app(bot, sm, TOKEN)))
    await client.start_server()

    async def call(uid, method, path, **kw):
        resp = await client.request(method, path, headers={"X-Init-Data": init_data(uid)}, **kw)
        return resp.status, await resp.json()
    try:
        for u in (ADMIN, MAN, WORKER):
            await call(u, "GET", "/api/me")
        await call(ADMIN, "POST", "/api/staff/role", json={"user": str(MAN), "role": "manager"})
        ids = []
        for title in ("Отзыв о кафе", "Отзыв о салоне"):
            _, r = await call(ADMIN, "POST", "/api/staff/tasks", json={
                "title": title, "category": "Отзывы", "price": "50", "status": "active", "min_seconds": 0, "hold_days": 3,
                "steps": [{"title": "Ответ", "instruction": "", "proof": "text"}]})
            ids.append(r["task"]["id"])
        assert (await call(MAN, "GET", "/api/staff/rules"))[0] == 403
        st, r = await call(ADMIN, "GET", "/api/staff/rules")
        assert st == 200 and r["categories"] == ["Отзывы"] and "нельзя удалять" in r["example"]
        await call(ADMIN, "POST", "/api/staff/rules", json={"category": "Отзывы", "text": "Отзыв нельзя удалять."})
        _, t = await call(WORKER, "GET", f"/api/tasks/{ids[0]}")
        assert t["task"]["rules"] == "Отзыв нельзя удалять." and "3 дня" in t["task"]["rules_auto"][0]
        _, pub = await call(WORKER, "GET", "/api/rules")
        assert pub["rules"] == [{"category": "Отзывы", "text": "Отзыв нельзя удалять."}]
        await call(WORKER, "POST", f"/api/tasks/{ids[0]}/start", json={})
        got = [x for x in tg.texts_to(WORKER) if "Правила сферы" in x]
        assert len(got) == 1 and "нельзя удалять" in got[0]
        await call(WORKER, "POST", "/api/current/cancel", json={})
        # второе задание той же сферы — правила уже были, не повторяем
        await call(WORKER, "POST", f"/api/tasks/{ids[1]}/start", json={})
        assert len([x for x in tg.texts_to(WORKER) if "Правила сферы" in x]) == 1
        # пустой текст — правила убраны
        await call(ADMIN, "POST", "/api/staff/rules", json={"category": "Отзывы", "text": ""})
        assert (await call(WORKER, "GET", "/api/rules"))[1]["rules"] == []
    finally:
        await client.close()
        await engine.dispose()
