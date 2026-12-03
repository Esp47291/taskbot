"""«Ближайшие исполнители» (растущий радиус), свои иконки заданий, черновик «ролик в TikTok»."""
from __future__ import annotations

import io
import os
from datetime import timedelta
from decimal import Decimal

from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer

os.environ.setdefault("BOT_TOKEN", "123456:TEST")
from aiogram import Bot  # noqa: E402

from bot import geo  # noqa: E402
from bot import services as S  # noqa: E402
from bot import webapp as W  # noqa: E402
from bot.config import settings  # noqa: E402
from bot.db import Task, User, make_sessionmaker  # noqa: E402
from conftest import fresh_engine  # noqa: E402
from test_flow import FakeSession  # noqa: E402
from test_webapp import TOKEN, init_data  # noqa: E402

ADMIN, MANAGER, KAZAN, CHELNY, SAMARA, MOSCOW, NOCITY = 1, 300, 501, 502, 503, 504, 505


async def test_nearest_radius_grows_and_notifies():
    engine = await fresh_engine()
    sm = make_sessionmaker(engine)
    async with sm() as s:
        long_ago = S.utcnow() - timedelta(days=5)
        s.add(User(id=MANAGER, full_name="M", role="manager", created_at=long_ago))
        for uid, city in ((KAZAN, "Казань"), (CHELNY, "Набережные Челны"), (SAMARA, "Самара"), (MOSCOW, "Москва"), (NOCITY, None)):
            s.add(User(id=uid, full_name=f"U{uid}", city=city, created_at=long_ago, notified_at=long_ago))
        t = Task(title="Сходить в кафе", category="Офлайн", price=Decimal(200), status="active", created_by=MANAGER,
                 instruction="", proof_type="text", city="Казань", city_radius=geo.NEAREST)
        s.add(t)
        await s.flush()
        await S.set_steps(s, t, [{"title": "Сходить", "instruction": "", "proof_type": "text"}])
        await s.commit()

        async def who():
            s.info.clear()
            return {u for u in (KAZAN, CHELNY, SAMARA, MOSCOW, NOCITY) if await S.task_available(s, t, u)}

        assert await who() == {KAZAN}  # сначала только сам город
        code, why = await S.task_status(s, t, CHELNY)
        assert code == "city" and "круг постепенно расширяется" in why
        # сдвигаем публикацию в прошлое: шаг — 3 часа
        # Челны ~206 км, Самара ~296 км → ступень 300 км (9 ч); Москва ~718 км → 1000 км (15 ч); потом — все
        for hours, expect in ((3, {KAZAN}), (6, {KAZAN}), (9, {KAZAN, CHELNY, SAMARA}), (12, {KAZAN, CHELNY, SAMARA}),
                              (15, {KAZAN, CHELNY, SAMARA, MOSCOW}), (18, {KAZAN, CHELNY, SAMARA, MOSCOW, NOCITY})):
            t.published_at = S.utcnow() - timedelta(hours=hours, minutes=1)
            await s.commit()
            assert await who() == expect, (hours, await who())
        # «рядом с тобой» — только в пределах 300 км, даже когда круг открыт всем
        assert S.near_km("Казань", t) == 0 and S.near_km("Набережные Челны", t) is not None
        assert S.near_km("Москва", t) is None

        # оповещение «новое» приходит, когда круг дошёл до человека
        t.published_at = S.utcnow() - timedelta(hours=9, minutes=1)  # круг дошёл до 300 км
        await s.commit()
        s.info.clear()
        await s.execute(User.__table__.update().values(notified_at=S.utcnow() - timedelta(hours=4)))
        await s.commit()
        s.expire_all()
        got = {u.id for u, _ in await S.new_tasks_for_users(s)}
        assert got == {CHELNY, SAMARA}  # Казани круг открылся раньше прошлого оповещения; Москва ещё не видит
    await engine.dispose()


async def test_icon_field_tiktok_draft_and_template():
    settings.ADMIN_IDS = str(ADMIN)
    engine = await fresh_engine()
    sm = make_sessionmaker(engine)
    client = TestClient(TestServer(W.create_app(Bot(TOKEN, session=FakeSession()), sm, TOKEN)))
    await client.start_server()

    async def call(uid, method, path, **kw):
        resp = await client.request(method, path, headers={"X-Init-Data": init_data(uid)}, **kw)
        return resp.status, await resp.json()

    try:
        for u in (ADMIN, MANAGER, KAZAN):
            await call(u, "GET", "/api/me")
        await call(ADMIN, "POST", "/api/staff/role", json={"user": str(MANAGER), "role": "manager"})
        base = {"title": "Опрос", "category": "Опросы", "price": "40", "status": "active",
                "steps": [{"title": "Ответ", "instruction": "", "proof": "text"}]}

        # своя иконка: любая картинка → квадрат 160×160 WebP; та же картинка второй раз не дублируется
        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", (900, 500), (200, 60, 110)).save(buf, "JPEG")

        async def upload(uid, raw, name="i.jpg"):
            fd = FormData()
            fd.add_field("file", raw, filename=name, content_type="image/jpeg")
            return await call(uid, "POST", "/api/staff/icons", data=fd)

        st, _ = await upload(KAZAN, buf.getvalue())
        assert st == 403  # исполнитель не загружает
        st, ic = await upload(MANAGER, buf.getvalue())
        assert st == 200 and ic["url"] == f"/icons/{ic['id']}.webp"
        st, ic2 = await upload(MANAGER, buf.getvalue())
        assert ic2["id"] == ic["id"]
        st, r = await upload(MANAGER, b"<svg onload=alert(1)>", "x.svg")
        assert st == 400 and r["error"] == "bad_image"
        resp = await client.get(ic["url"])
        assert resp.status == 200 and resp.headers["Content-Type"] == "image/webp"
        with Image.open(io.BytesIO(await resp.read())) as im:
            assert im.size == (160, 160) and im.format == "WEBP"
        _, r = await call(MANAGER, "GET", "/api/staff/icons")
        assert [x["id"] for x in r["icons"]] == [ic["id"]]

        st, r = await call(MANAGER, "POST", "/api/staff/tasks", json={**base, "icon_id": ic["id"], "city": "Казань", "city_radius": -1})
        assert st == 200 and r["task"]["icon_url"] == ic["url"] and r["task"]["city_radius"] == -1
        await call(KAZAN, "POST", "/api/profile", json={"city": "Казань"})
        _, r = await call(KAZAN, "GET", "/api/tasks")
        assert r["categories"][0]["tasks"][0]["icon_url"] == ic["url"]

        # черновик «ролик в TikTok» — один раз, со ссылкой на бота
        S.BOT_USERNAME = "Jobinside_bot"
        async with sm() as s:
            t = await S.seed_promo_task(s, ADMIN)
            await s.commit()
            assert t and t.status == "draft" and t.price == Decimal(300)
            steps = await S.get_steps(s, t)
            assert "t.me/Jobinside_bot" in steps[0].instruction and "[[" in steps[1].instruction
            assert await S.seed_promo_task(s, ADMIN) is None  # второй раз не создаёт
        _, r = await call(MANAGER, "GET", "/api/staff/templates")
        tpl = next(x for x in r["templates"] if x["name"] == "Ролик в TikTok о боте")
        assert tpl["data"]["price"] == "300" and "t.me/Jobinside_bot" in tpl["data"]["steps"][1]["instruction"]
    finally:
        S.BOT_USERNAME = ""
        await client.close()
        await engine.dispose()
