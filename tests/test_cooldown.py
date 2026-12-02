"""Кулдаун на похожие задания (предупредить / не давать взять) и рекомендации по городу."""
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


async def test_cooldown_rules_and_nearby():
    settings.ADMIN_IDS = str(ADMIN)
    engine = await fresh_engine()
    sm = make_sessionmaker(engine)
    client = TestClient(TestServer(W.create_app(Bot(TOKEN, session=FakeSession()), sm, TOKEN)))
    await client.start_server()

    async def call(uid, method, path, **kw):
        resp = await client.request(method, path, headers={"X-Init-Data": init_data(uid)}, **kw)
        return resp.status, await resp.json()

    async def task(cat, title, **extra):
        _, r = await call(MANAGER, "POST", "/api/staff/tasks", json={
            "title": title, "category": cat, "price": "40", "status": "active", "min_seconds": 0,
            "steps": [{"title": "Ответ", "instruction": "Введи [[промокод SALE]]", "proof": "text"}], **extra})
        return r["task"]["id"]

    async def do(tid, ack=False):
        st, r = await call(WORKER, "POST", f"/api/tasks/{tid}/start", json={"ack_similar": True} if ack else {})
        if st != 200:
            return st, r
        return await call(WORKER, "POST", "/api/current/step", data=FormData({"text": "Мой развёрнутый ответ"}))

    try:
        for u in (ADMIN, MANAGER, WORKER):
            await call(u, "GET", "/api/me")
        await call(ADMIN, "POST", "/api/staff/role", json={"user": str(MANAGER), "role": "manager"})
        a = await task("Опросы", "Опрос А")
        b = await task("Мода", "Оценка одежды")
        c = await task("UX-тесты", "Сценарий")
        near = await task("UX-тесты", "Офлайн-тест", city="Казань", city_radius=0)
        await task("UX-тесты", "В Москве", city="Москва", city_radius=0)

        # категории для выбора — из существующих заданий
        st, r = await call(WORKER, "GET", "/api/staff/cooldowns")
        assert st == 403
        _, r = await call(ADMIN, "GET", "/api/staff/cooldowns")
        assert {"Опросы", "Мода", "UX-тесты"} <= set(r["categories"]) and r["rules"] == []
        st, r = await call(ADMIN, "POST", "/api/staff/cooldowns", json={"title": "Опросы и мода", "categories": []})
        assert st == 400
        _, r = await call(ADMIN, "POST", "/api/staff/cooldowns", json={
            "title": "Опросы и мода", "categories": ["Опросы", "Мода", "Опросы"], "hours": 48, "mode": "warn"})
        rule = r["rule"]
        assert rule["categories"] == ["Опросы", "Мода"] and rule["mode"] == "warn"

        # рекомендации по городу
        await call(WORKER, "POST", "/api/profile", json={"city": "Казань"})
        _, r = await call(WORKER, "GET", "/api/tasks")
        assert [t["id"] for t in r["nearby"]] == [near] and r["nearby"][0]["near_km"] == 0
        ux = next(x for x in r["categories"] if x["name"] == "UX-тесты")["tasks"]
        assert ux[0]["id"] == near  # своё в категории — первым

        # без похожих — без предупреждения
        _, r = await call(WORKER, "GET", f"/api/tasks/{b}")
        assert r["similar"] is None
        st, r = await do(a)
        assert st == 200 and r["finished"]
        # похожее (другая категория из того же правила) — предупреждение
        _, r = await call(WORKER, "GET", f"/api/tasks/{b}")
        assert "не чаще раза в 2 дня" in r["similar"]["text"] and "сегодня" in r["similar"]["text"]
        st, r = await call(WORKER, "POST", f"/api/tasks/{b}/start", json={})
        assert st == 409 and r["error"] == "similar_warn" and "«Опросы», «Мода»" in r["text"]
        st, r = await do(b, ack=True)
        assert st == 200 and r["finished"]
        # менеджер видит пометку на проверке
        _, r = await call(MANAGER, "GET", "/api/staff/reviews")
        flags = {x["task"]["title"]: x["similar"] for x in r["reviews"]}
        assert flags["Опрос А"] is None and "Опросы и мода" in flags["Оценка одежды"]
        # задание вне правила — без предупреждения
        _, r = await call(WORKER, "GET", f"/api/tasks/{c}")
        assert r["similar"] is None

        # режим «не давать взять» и свой текст
        await call(ADMIN, "POST", "/api/staff/cooldowns", json={
            **rule, "mode": "block", "text": "Не чаще раза в {срок}, было {когда}"})
        b2 = await task("Мода", "Ещё одежда")
        _, r = await call(WORKER, "GET", "/api/tasks")
        locked = {t["id"]: t for t in r["locked"]}
        assert locked[b2]["reason"] == "similar" and "Похожее было сегодня" in locked[b2]["reason_text"]
        st, _ = await call(WORKER, "POST", f"/api/tasks/{b2}/start", json={"ack_similar": True})
        assert st == 409

        # выключили правило — снова можно
        await call(ADMIN, "POST", "/api/staff/cooldowns", json={**rule, "active": False})
        _, r = await call(WORKER, "GET", f"/api/tasks/{b2}")
        assert r["similar"] is None
        await call(ADMIN, "POST", f"/api/staff/cooldowns/{rule['id']}/delete", json={})
        _, r = await call(ADMIN, "GET", "/api/staff/cooldowns")
        assert r["rules"] == []
    finally:
        await client.close()
        await engine.dispose()


def test_copy_text_in_chat():
    from bot import texts as T
    assert T.rich("Найди [[кроссовки <nike>]] и `SALE10`") == "Найди <code>кроссовки &lt;nike&gt;</code> и <code>SALE10</code>"
