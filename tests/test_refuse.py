"""Отказы: один в сутки без последствий, второй закрывает взятие заданий на сутки. Город спрашиваем один раз."""
from __future__ import annotations

import os
from aiohttp.test_utils import TestClient, TestServer

os.environ.setdefault("BOT_TOKEN", "123456:TEST")
from aiogram import Bot  # noqa: E402

from bot import webapp as W  # noqa: E402
from bot.config import settings  # noqa: E402
from bot.db import make_sessionmaker  # noqa: E402
from conftest import fresh_engine  # noqa: E402
from test_flow import FakeSession  # noqa: E402
from test_webapp import TOKEN, init_data  # noqa: E402

ADMIN, MANAGER, WORKER = 1, 300, 501


async def test_refusal_limit_and_city_prompt():
    settings.ADMIN_IDS = str(ADMIN)
    engine = await fresh_engine()
    sm = make_sessionmaker(engine)
    client = TestClient(TestServer(W.create_app(Bot(TOKEN, session=FakeSession()), sm, TOKEN)))
    await client.start_server()

    async def call(uid, method, path, **kw):
        resp = await client.request(method, path, headers={"X-Init-Data": init_data(uid)}, **kw)
        return resp.status, await resp.json()

    try:
        for u in (ADMIN, MANAGER, WORKER):
            await call(u, "GET", "/api/me")
        await call(ADMIN, "POST", "/api/staff/role", json={"user": str(MANAGER), "role": "manager"})
        _, r = await call(MANAGER, "POST", "/api/staff/tasks", json={
            "title": "Опрос", "category": "Опросы", "price": "50", "status": "active", "per_user_limit": 0,
            "steps": [{"title": "Секретный шаг", "instruction": "внутренняя ссылка", "proof": "text"}]})
        tid = r["task"]["id"]
        assert r["task"]["min_seconds"] == 30  # базовая защита от спешки — 30 секунд

        # город: при первом входе спрашиваем, после «пропустить» больше не спрашиваем
        _, me = await call(WORKER, "GET", "/api/me")
        assert me["city"] is None and me["city_asked"] is False
        assert me["refuse"]["free_left"] == 1 and me["refuse"]["blocked_until"] is None
        await call(WORKER, "POST", "/api/profile", json={"city_skip": True})
        _, me = await call(WORKER, "GET", "/api/me")
        assert me["city_asked"] is True and me["city"] is None

        # первый отказ — без последствий
        st, _ = await call(WORKER, "POST", f"/api/tasks/{tid}/start")
        assert st == 200
        _, r = await call(WORKER, "POST", "/api/current/cancel")
        assert r["blocked_until"] is None
        _, me = await call(WORKER, "GET", "/api/me")
        assert me["refuse"]["free_left"] == 0
        # второй — пауза на сутки
        st, _ = await call(WORKER, "POST", f"/api/tasks/{tid}/start")
        assert st == 200
        _, r = await call(WORKER, "POST", "/api/current/cancel")
        assert r["blocked_until"]
        st, r = await call(WORKER, "POST", f"/api/tasks/{tid}/start")
        assert st == 409 and r["error"] == "take_blocked" and r["until"]
        # админ снимает паузу
        _, u = await call(ADMIN, "GET", f"/api/staff/users?q={WORKER}")
        assert u["users"][0]["take_block_until"]
        st, _ = await call(ADMIN, "POST", f"/api/staff/users/{WORKER}/unblock", json={})
        assert st == 200
        st, _ = await call(WORKER, "POST", f"/api/tasks/{tid}/start")
        assert st == 200

        # после снятия паузы счёт начинается заново: следующий отказ снова бесплатный
        _, r = await call(WORKER, "POST", "/api/current/cancel")
        assert r["blocked_until"] is None

        # пауза выключена настройкой — отказы без последствий
        await call(ADMIN, "POST", "/api/staff/settings", json={"refuse_block_hours": "0"})
        for _ in range(3):
            await call(WORKER, "POST", f"/api/tasks/{tid}/start")
            _, r = await call(WORKER, "POST", "/api/current/cancel")
            assert r["blocked_until"] is None
    finally:
        await client.close()
        await engine.dispose()
