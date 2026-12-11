"""Обучающее задание: создаётся само, первым в ленте у новичка, принимается сразу, второй раз не показывается."""
from __future__ import annotations

import io
import os
from datetime import timedelta

os.environ.setdefault("BOT_TOKEN", "123456:TEST")

from aiohttp import FormData  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402
from aiogram import Bot  # noqa: E402
from PIL import Image  # noqa: E402

from bot import scheduler as SCH  # noqa: E402
from bot import services as S  # noqa: E402
from bot import webapp as W  # noqa: E402
from bot.config import settings  # noqa: E402
from bot.db import Submission, Task, make_sessionmaker  # noqa: E402
from conftest import fresh_engine  # noqa: E402
from test_flow import FakeSession  # noqa: E402
from test_webapp import TOKEN, init_data  # noqa: E402

ADMIN, NEWBIE = 1, 777


def png() -> bytes:
    b = io.BytesIO()
    Image.new("RGB", (60, 60), (10, 200, 30)).save(b, "PNG")
    return b.getvalue()


async def test_training_task():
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
        for u in (ADMIN, NEWBIE):
            await call(u, "GET", "/api/me")
        await call(ADMIN, "POST", "/api/staff/settings", json={"welcome_bonus": "0"})
        await call(ADMIN, "POST", "/api/staff/tasks", json={
            "title": "Анкета", "category": "Аанкеты", "price": "30", "status": "active", "min_seconds": 0,
            "steps": [{"title": "Ответ", "instruction": "", "proof": "text"}]})
        await SCH.ensure_training(bot, sm)
        await SCH.ensure_training(bot, sm)  # второй раз не создаёт
        async with sm() as s:
            from sqlalchemy import func, select
            assert (await s.execute(select(func.count(Task.id)).where(Task.newbie_only.is_(True)))).scalar_one() == 1
            tid = int(await S.get_setting(s, "training_task_id"))
        _, feed = await call(NEWBIE, "GET", "/api/tasks")
        assert feed["categories"][0]["name"] == "Обучение"  # первым, хоть по алфавиту и не первое
        await call(NEWBIE, "POST", f"/api/tasks/{tid}/start", json={})
        async with sm() as s:
            sub = (await s.execute(select(Submission).where(Submission.task_id == tid))).scalar_one()
            sub.started_at -= timedelta(minutes=2)
            await s.commit()
        st, r = await call(NEWBIE, "POST", "/api/current/step", data=FormData({}))
        assert st == 200, r
        fd = FormData()
        fd.add_field("file", png(), filename="s.png", content_type="image/png")
        st, r = await call(NEWBIE, "POST", "/api/current/step", data=fd)
        assert st == 200, r
        st, r = await call(NEWBIE, "POST", "/api/current/step", data=FormData({"text": "Исправлю только тот этап, который вернули"}))
        assert st == 200 and r["finished"] and r["accepted"], r
        _, me = await call(NEWBIE, "GET", "/api/me")
        assert me["balance"] == 10  # принято сразу
        assert not any("Новый отчёт" in t for t in tg.texts_to(ADMIN))
        _, rv = await call(ADMIN, "GET", "/api/staff/reviews?status=submitted")
        assert rv["reviews"] == []
        _, feed = await call(NEWBIE, "GET", "/api/tasks")
        names = [c["name"] for c in feed["categories"]]
        assert "Обучение" not in names and all(t["id"] != tid for t in feed["locked"])
    finally:
        await client.close()
        await engine.dispose()
