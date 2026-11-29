"""Аналитика исполнителей: источник по ссылке, дни активности, прибыль с исполнителя, воронка и права."""
from __future__ import annotations

import os
from datetime import timedelta

from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer

os.environ.setdefault("BOT_TOKEN", "123456:TEST")
from aiogram import Bot  # noqa: E402

from bot import services as S  # noqa: E402
from bot.config import settings  # noqa: E402
from bot.db import User, UserDay, make_sessionmaker, utcnow  # noqa: E402
from bot.webapp import create_app  # noqa: E402
from conftest import fresh_engine  # noqa: E402
from test_flow import FakeSession  # noqa: E402
from test_webapp import TOKEN, init_data  # noqa: E402

ADMIN, MANAGER, W1, W2, W3 = 1, 300, 501, 502, 503


async def test_worker_analytics():
    settings.ADMIN_IDS = str(ADMIN)
    engine = await fresh_engine(no_bonus=False)  # приветственный бонус 20 ₽ — это расход
    sm = make_sessionmaker(engine)
    client = TestClient(TestServer(create_app(Bot(TOKEN, session=FakeSession()), sm, TOKEN)))
    await client.start_server()

    async def call(uid, method, path, start=None, **kw):
        resp = await client.request(method, path, headers={"X-Init-Data": init_data(uid, start=start)}, **kw)
        return resp.status, await resp.json()

    try:
        await call(ADMIN, "GET", "/api/me")
        await call(MANAGER, "GET", "/api/me")
        await call(ADMIN, "POST", "/api/staff/role", json={"user": str(MANAGER), "role": "manager"})
        # ссылка для рекламы
        st, r = await call(ADMIN, "POST", "/api/staff/sources", json={"name": "Канал Мода", "cost": "300"})
        assert st == 200 and r["code"].startswith("kanal-moda-")
        code = r["code"]
        st, _ = await call(ADMIN, "POST", "/api/staff/sources", json={"name": "Дубль", "code": code})
        assert st == 400
        st, _ = await call(MANAGER, "GET", "/api/staff/analytics")
        assert st == 403

        # трое приходят: по рекламе, по приглашению первого и сами
        await call(W1, "GET", "/api/me", start=f"src_{code}")
        await call(W2, "GET", "/api/me", start=str(W1))
        await call(W3, "GET", "/api/me", start="src_unknown")
        async with sm() as s:
            assert [(await s.get(User, u)).source for u in (W1, W2, W3)] == [code, "ref", None]
            # повторный вход в тот же день не дублирует день, а вчерашний визит считается отдельно
            s.add(UserDay(user_id=W1, day=S.to_local(utcnow()).date() - timedelta(days=2)))
            await s.commit()
        await call(W1, "GET", "/api/me", start="src_other")
        async with sm() as s:
            assert (await s.get(User, W1)).source == code  # источник фиксируется при первом входе

        # задание за 130 ₽: двое выполняют, менеджер принимает
        st, r = await call(MANAGER, "POST", "/api/staff/tasks", json={
            "title": "Опрос", "category": "Опросы", "price": "130", "min_seconds": 0, "status": "active",
            "per_user_limit": 1, "steps": [{"title": "Ответить", "instruction": "", "proof": "text"}]})
        tid = r["task"]["id"]
        for w in (W1, W2):
            await call(w, "GET", "/api/tasks")
            await call(w, "POST", f"/api/tasks/{tid}/start")
            st, r = await call(w, "POST", "/api/current/step", data=FormData({"text": "готово"}))
            assert st == 200 and r["finished"]
        st, r = await call(MANAGER, "GET", "/api/staff/reviews?status=submitted")
        for rev in r["reviews"]:
            await call(MANAGER, "POST", f"/api/staff/reviews/{rev['id']}/approve")

        st, r = await call(ADMIN, "GET", "/api/staff/analytics?period=all")
        assert st == 200
        o = r["overview"]
        assert o["workers_total"] == 3 and o["new"] == 3 and o["activated"] == 2 and o["approved"] == 2
        # комиссия 2 × 15,60; расходы: 3 × 20 бонус + 20% от 130 рефереру за задание W2
        assert o["fee"] == 31.2 and o["cost"] == 86.0 and o["profit"] == -54.8
        funnel = {f["name"]: f["count"] for f in o["funnel"]}
        assert funnel["Пришли"] == 3 and funnel["Взяли задание"] == 2 and funnel["Получили оплату"] == 2
        src = {x["key"]: x for x in r["sources"]}
        assert src[code]["users"] == 1 and src[code]["activated"] == 1 and src[code]["fee"] == 15.6
        assert src[code]["ad_cost"] == 300 and src[code]["result"] == round(15.6 - 20 - 300, 2)
        assert src["ref"]["users"] == 1 and src["ref"]["cost"] == 46.0 and src[None]["users"] == 1
        assert src[code]["link"].endswith(f"?start=src_{code}")

        st, r = await call(ADMIN, "GET", "/api/staff/analytics/workers?sort=profit")
        assert [w["id"] for w in r["workers"]] == [W1, W3, W2]  # -4,4 / -20 / -30,4
        st, r = await call(ADMIN, "GET", "/api/staff/analytics/workers?source=")
        assert [w["id"] for w in r["workers"]] == [W3]
        st, r = await call(ADMIN, "GET", "/api/staff/analytics/workers?q=u502")
        assert [w["id"] for w in r["workers"]] == [W2]

        st, r = await call(ADMIN, "GET", f"/api/staff/analytics/workers/{W1}")
        w = r["worker"]
        assert w["days_active"] == 2 and w["avg_gap"] == 2.0 and w["calendar"][-1] and w["calendar"][-3]
        assert w["invited"] == 1 and w["approved"] == 1 and w["earned"] == 130 and w["profit"] == -4.4
        assert w["history"][0]["status"] == "approved" and w["categories"] == [{"name": "Опросы", "count": 1}]
        st, r = await call(ADMIN, "GET", f"/api/staff/analytics/workers/{W2}")
        assert r["worker"]["referrer"]["id"] == W1

        # стоимость и архив источника меняются
        sid = next(x["id"] for x in (await call(ADMIN, "GET", "/api/staff/analytics"))[1]["sources"] if x["key"] == code)
        st, _ = await call(ADMIN, "POST", f"/api/staff/sources/{sid}", json={"cost": "500", "archived": True})
        st, r = await call(ADMIN, "GET", "/api/staff/analytics?period=7")
        s0 = next(x for x in r["sources"] if x["key"] == code)
        assert st == 200 and s0["ad_cost"] == 500 and s0["archived"] and len(r["overview"]["series"]) == 7
    finally:
        await client.close()
        await engine.dispose()


async def test_city_targeting():
    settings.ADMIN_IDS = str(ADMIN)
    engine = await fresh_engine()
    sm = make_sessionmaker(engine)
    client = TestClient(TestServer(create_app(Bot(TOKEN, session=FakeSession()), sm, TOKEN)))
    await client.start_server()

    async def call(uid, method, path, **kw):
        resp = await client.request(method, path, headers={"X-Init-Data": init_data(uid)}, **kw)
        return resp.status, await resp.json()

    try:
        for u in (ADMIN, MANAGER, W1, W2, W3):
            await call(u, "GET", "/api/me")
        await call(ADMIN, "POST", "/api/staff/role", json={"user": str(MANAGER), "role": "manager"})
        # город необязательный; название приводится к общему виду, пол при этом не стирается
        await call(W1, "POST", "/api/profile", json={"gender": "female"})
        st, r = await call(W1, "POST", "/api/profile", json={"city": "  санкт-петербург "})
        assert st == 200 and r["city"] == "Санкт-Петербург" and r["gender"] == "female"
        st, r = await call(W2, "POST", "/api/profile", json={"city": "Казань"})
        st, r = await call(W2, "POST", "/api/profile", json={"city": ""})
        assert r["city"] is None
        st, _ = await call(W3, "POST", "/api/profile", json={"city": "К"})
        assert st == 400

        st, r = await call(MANAGER, "POST", "/api/staff/tasks", json={
            "title": "Фото витрины", "category": "Опросы", "price": "200", "min_seconds": 0, "status": "active",
            "city": "санкт-петербург", "steps": [{"title": "Сфотографировать", "instruction": "", "proof": "photo"}]})
        assert st == 200 and r["task"]["city"] == "Санкт-Петербург"
        tid = r["task"]["id"]

        async def visible(uid):
            st, r = await call(uid, "GET", "/api/tasks")
            return [t["id"] for c in r["categories"] for t in c["tasks"]]

        assert tid in await visible(W1)
        assert tid not in await visible(W2) and tid not in await visible(W3)
        st, me = await call(W2, "GET", "/api/me")
        assert me["city_hidden"] == 1 and "Москва" in me["cities"]
        st, r = await call(W2, "POST", f"/api/tasks/{tid}/start")
        assert st == 409 and r["error"] == "unavailable"

        st, r = await call(ADMIN, "GET", "/api/staff/analytics")
        c = r["cities"]
        assert c["rows"] == [{"name": "Санкт-Петербург", "users": 1, "active_7": 1, "activated": 0}]
        assert c["unknown"] == 2 and c["total"] == 3
        st, r = await call(ADMIN, "GET", "/api/staff/analytics/workers?q=санкт-петербург")
        assert [w["id"] for w in r["workers"]] == [W1] and r["workers"][0]["city"] == "Санкт-Петербург"
    finally:
        await client.close()
        await engine.dispose()
