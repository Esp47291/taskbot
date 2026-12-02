"""Поздравление исполнителю при принятии: задание, сфера, сумма, баланс, уровень.
На проверке видно описание задания и инструкции этапов."""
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

ADMIN, MANAGER, WORKER = 1, 300, 501


async def test_review_shows_instructions_and_approve_congratulates():
    settings.ADMIN_IDS = str(ADMIN)
    engine = await fresh_engine()
    sm = make_sessionmaker(engine)
    fake = FakeSession()
    client = TestClient(TestServer(W.create_app(Bot(TOKEN, session=fake), sm, TOKEN)))
    await client.start_server()

    async def call(uid, method, path, **kw):
        resp = await client.request(method, path, headers={"X-Init-Data": init_data(uid)}, **kw)
        return resp.status, await resp.json()

    try:
        for u in (ADMIN, MANAGER, WORKER):
            await call(u, "GET", "/api/me")
        await call(ADMIN, "POST", "/api/staff/role", json={"user": str(MANAGER), "role": "manager"})
        _, r = await call(MANAGER, "POST", "/api/staff/tasks", json={
            "title": "Оценить меню кофейни", "category": "Дизайн", "description": "Посмотри меню", "price": "90",
            "status": "active", "min_seconds": 0, "city": "Казань", "city_radius": 200,
            "steps": [{"title": "Открыть меню", "instruction": "Найди [[кофейня Зерно]]", "proof": "none"},
                      {"title": "Ответ", "instruction": "Что непонятно в меню?", "proof": "text"}]})
        tid = r["task"]["id"]
        await call(WORKER, "POST", "/api/profile", json={"city": "Казань"})
        await call(WORKER, "POST", f"/api/tasks/{tid}/start", json={})
        await call(WORKER, "POST", "/api/current/step", data=FormData({"text": ""}))
        st, r = await call(WORKER, "POST", "/api/current/step", data=FormData({"text": "Непонятны размеры напитков"}))
        assert r["finished"]

        _, r = await call(MANAGER, "GET", "/api/staff/reviews")
        rv = r["reviews"][0]
        assert rv["task"]["description"] == "Посмотри меню" and rv["task"]["category"] == "Дизайн"
        assert [s["instruction"] for s in rv["task"]["steps"]] == ["Найди [[кофейня Зерно]]", "Что непонятно в меню?"]
        ans = next(s for s in rv["steps"] if s["text"])
        assert ans["instruction"] == "Что непонятно в меню?" and ans["proof"] == "text"

        fake.calls.clear()
        await call(MANAGER, "POST", f"/api/staff/reviews/{rv['id']}/approve", json={})
        msgs = [m.text for m in fake.calls if getattr(m, "chat_id", None) == WORKER and getattr(m, "text", None)]
        text = next(m for m in msgs if "засчитано" in m)
        for part in ("«Оценить меню кофейни»", "Дизайн · Казань", "+90 ₽", "Баланс", "Принятых заданий: 1", "Оцените работу"):
            assert part in text, (part, text)
    finally:
        await client.close()
        await engine.dispose()
