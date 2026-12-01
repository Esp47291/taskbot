"""Слабая сеть: повтор отправки этапа не засчитывает лишнего, ответы сжаты, скрипт Telegram с нашего сервера."""
from __future__ import annotations

import os

from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer

os.environ.setdefault("BOT_TOKEN", "123456:TEST")
from aiogram import Bot  # noqa: E402

from bot import webapp as W  # noqa: E402
from bot.config import settings  # noqa: E402
from bot.db import SubmissionStep, make_sessionmaker  # noqa: E402
from conftest import fresh_engine  # noqa: E402
from test_flow import FakeSession  # noqa: E402
from test_webapp import TOKEN, init_data  # noqa: E402

ADMIN, MANAGER, WORKER = 1, 300, 501


async def test_step_retry_is_idempotent_and_responses_are_light(monkeypatch):
    settings.ADMIN_IDS = str(ADMIN)
    engine = await fresh_engine()
    sm = make_sessionmaker(engine)
    client = TestClient(TestServer(W.create_app(Bot(TOKEN, session=FakeSession()), sm, TOKEN)))
    await client.start_server()

    async def call(uid, method, path, **kw):
        resp = await client.request(method, path, headers={"X-Init-Data": init_data(uid), **kw.pop("headers", {})}, **kw)
        return resp, await resp.json()

    try:
        for u in (ADMIN, MANAGER, WORKER):
            await call(u, "GET", "/api/me")
        await call(ADMIN, "POST", "/api/staff/role", json={"user": str(MANAGER), "role": "manager"})
        _, r = await call(MANAGER, "POST", "/api/staff/tasks", json={
            "title": "Опрос", "category": "Опросы", "price": "50", "min_seconds": 0, "status": "active",
            "steps": [{"title": "Первый", "instruction": "", "proof": "text"}, {"title": "Второй", "instruction": "", "proof": "text"}]})
        tid = r["task"]["id"]
        await call(WORKER, "POST", f"/api/tasks/{tid}/start")

        def form(text, idx):
            return FormData({"text": text, "idx": str(idx), "task": str(tid)})

        resp, r = await call(WORKER, "POST", "/api/current/step", data=form("Ответ на первый", 0))
        assert resp.status == 200 and not r.get("duplicate") and r["current"]["step_index"] == 1
        # связь оборвалась после отправки — человек жмёт ещё раз: второй этап не засчитывается тем же ответом
        resp, r = await call(WORKER, "POST", "/api/current/step", data=form("Ответ на первый", 0))
        assert resp.status == 200 and r["duplicate"] and not r["finished"] and r["current"]["step_index"] == 1
        resp, r = await call(WORKER, "POST", "/api/current/step", data=form("Ответ на второй", 1))
        assert r["finished"] and not r.get("duplicate")
        resp, r = await call(WORKER, "POST", "/api/current/step", data=form("Ответ на второй", 1))
        assert resp.status == 200 and r["duplicate"] and r["finished"]
        async with sm() as s:
            rows = (await s.execute(SubmissionStep.__table__.select())).all()
            assert [x.proof_text for x in rows] == ["Ответ на первый", "Ответ на второй"]

        # ответы и страница сжаты
        resp, r = await call(WORKER, "GET", "/api/me", headers={"Accept-Encoding": "gzip"})
        assert resp.headers.get("Content-Encoding") == "gzip"
        resp = await client.get("/", headers={"Accept-Encoding": "gzip"})
        assert resp.status == 200 and resp.headers.get("Content-Encoding") == "gzip" and "<html" in await resp.text()

        # скрипт Telegram: своя копия, а если её нет — перенаправление на telegram.org
        async def no_net():
            return False

        monkeypatch.setattr(W, "refresh_tg_js", no_net)
        W._tg_js.update(body=None, at=0)
        resp = await client.get("/tg.js", allow_redirects=False)
        assert resp.status == 302 and resp.headers["Location"] == W.TG_JS_URL
        W._tg_js.update(body=b"window.Telegram={WebApp:{}};" + b" " * 20000, at=__import__("time").time())
        resp = await client.get("/tg.js", headers={"Accept-Encoding": "gzip"})
        assert resp.status == 200 and resp.headers.get("Content-Encoding") == "gzip" and "Telegram" in await resp.text()
    finally:
        W._tg_js.update(body=None, at=0)
        await client.close()
        await engine.dispose()
