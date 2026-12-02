"""Оповещения о новых заданиях и кулдаун по отдельным названиям заданий."""
from __future__ import annotations

import os
from datetime import timedelta
from decimal import Decimal

from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer

os.environ.setdefault("BOT_TOKEN", "123456:TEST")
from aiogram import Bot  # noqa: E402

from bot import notify  # noqa: E402
from bot import services as S  # noqa: E402
from bot import webapp as W  # noqa: E402
from bot.config import settings  # noqa: E402
from bot.db import Task, User, make_sessionmaker  # noqa: E402
from conftest import fresh_engine  # noqa: E402
from test_flow import FakeSession  # noqa: E402
from test_webapp import TOKEN, init_data  # noqa: E402

ADMIN, MANAGER, KAZAN, MAN, OFF, FRESH = 1, 300, 501, 502, 503, 504


async def test_new_tasks_notifications():
    settings.ADMIN_IDS = str(ADMIN)
    engine = await fresh_engine()
    sm = make_sessionmaker(engine)
    async with sm() as s:
        long_ago = S.utcnow() - timedelta(days=2)
        for uid, extra in ((MANAGER, {"role": "manager"}), (KAZAN, {"city": "Казань", "gender": "female"}),
                           (MAN, {"gender": "male"}), (OFF, {"notify_new": False})):
            s.add(User(id=uid, full_name=f"U{uid}", created_at=long_ago, **extra))
        s.add(User(id=FRESH, full_name="Новичок"))  # зарегистрировался только что
        old = Task(title="Старое", category="Опросы", price=Decimal(10), status="active", created_by=MANAGER,
                   instruction="", proof_type="text")
        s.add(old)
        await s.flush()
        old.published_at = S.utcnow() - timedelta(days=3)  # вышло до регистрации всех
        await s.commit()

        async def add(title, **kw):
            t = Task(title=title, category=kw.pop("category", "Дизайн"), price=Decimal(kw.pop("price", 50)),
                     created_by=MANAGER, instruction="", proof_type="text", **kw)
            s.add(t)
            await s.flush()
            await S.set_steps(s, t, [{"title": "Ответ", "instruction": "", "proof_type": "text"}])
            return t

        a = await add("Оценить меню", status="active", city="Казань", city_radius=0, price=90)
        b = await add("Оценить меню", status="active")  # та же задача без города — одной строкой
        f = await add("Для девушек", status="active", gender="female")
        d = await add("Черновик", status="draft")
        await s.commit()
        assert a.published_at and d.published_at is None

        batch = {u.id: [t.title for t in ts] for u, ts in await S.new_tasks_for_users(s)}
        assert set(batch) == {KAZAN, MAN}  # менеджер, выключившие и только что пришедшие — без оповещения
        assert batch[KAZAN] == ["Оценить меню", "Для девушек"] and batch[MAN] == ["Оценить меню"]
        text = notify.new_tasks_text(
            [t for u, ts in await S.new_tasks_for_users(s) if u.id == KAZAN for t in ts], "Казань")
        assert "Новые задания для тебя: 2" in text and "«Оценить меню» — <b>90 ₽</b> · Дизайн · 📍 Казань" in text

        # отправили — курсор сдвинулся, повтор не уйдёт; не чаще раза в 3 часа
        for u, _ in await S.new_tasks_for_users(s):
            u.notified_at = S.utcnow()
        await s.commit()
        assert await S.new_tasks_for_users(s) == []
        d.status = "active"  # черновик опубликовали — он новый
        await s.commit()
        assert d.published_at and await S.new_tasks_for_users(s) == []  # пауза между оповещениями
        # прошло 4 часа: прошлое оповещение было тогда, первые задания вышли ещё раньше
        await s.execute(Task.__table__.update().where(Task.id.in_([a.id, b.id, f.id]))
                        .values(published_at=S.utcnow() - timedelta(hours=5)))
        await s.execute(User.__table__.update().values(notified_at=S.utcnow() - timedelta(hours=4)))
        await s.commit()
        s.expire_all()
        batch = {u.id: [t.title for t in ts] for u, ts in await S.new_tasks_for_users(s)}
        assert batch[KAZAN] == ["Черновик"] and batch[MAN] == ["Черновик"] and OFF not in batch

        # окно часов
        await S.set_setting(s, "new_tasks_from", "0")
        await S.set_setting(s, "new_tasks_to", "24")
        assert await S.new_tasks_window_open(s)
        await S.set_setting(s, "new_tasks_notify", "0")
        assert not await S.new_tasks_window_open(s)
    await engine.dispose()


async def test_cooldown_by_task_titles_and_profile_toggle():
    settings.ADMIN_IDS = str(ADMIN)
    engine = await fresh_engine()
    sm = make_sessionmaker(engine)
    client = TestClient(TestServer(W.create_app(Bot(TOKEN, session=FakeSession()), sm, TOKEN)))
    await client.start_server()

    async def call(uid, method, path, **kw):
        resp = await client.request(method, path, headers={"X-Init-Data": init_data(uid)}, **kw)
        return resp.status, await resp.json()

    async def task(title, cat):
        _, r = await call(MANAGER, "POST", "/api/staff/tasks", json={
            "title": title, "category": cat, "price": "40", "status": "active", "min_seconds": 0,
            "steps": [{"title": "Ответ", "instruction": "", "proof": "text"}]})
        return r["task"]["id"]

    try:
        for u in (ADMIN, MANAGER, KAZAN):
            await call(u, "GET", "/api/me")
        await call(ADMIN, "POST", "/api/staff/role", json={"user": str(MANAGER), "role": "manager"})
        menu1 = await task("Оценить меню кофейни", "Дизайн")
        menu2 = await task("Оценить  меню КОФЕЙНИ", "Дизайн")  # та же задача, другая запись
        logo = await task("Выбрать логотип", "Дизайн")

        _, r = await call(ADMIN, "GET", "/api/staff/cooldowns")
        assert {"Выбрать логотип", "Оценить меню кофейни"} <= set(r["catalog"]["Дизайн"])  # + из шаблонов
        assert r["catalog"]["Дизайн"].count("Оценить меню кофейни") == 1  # копии — одной строкой
        st, r = await call(ADMIN, "POST", "/api/staff/cooldowns", json={
            "title": "Меню", "categories": [], "titles": ["Оценить меню кофейни"], "hours": 72})
        assert st == 200 and r["rule"]["titles"] == ["Оценить меню кофейни"] and r["rule"]["categories"] == []

        await call(KAZAN, "POST", f"/api/tasks/{menu1}/start", json={})
        await call(KAZAN, "POST", "/api/current/step", data=FormData({"text": "Развёрнутый ответ про меню"}))
        _, r = await call(KAZAN, "GET", f"/api/tasks/{menu2}")
        assert r["similar"] and "«Оценить меню кофейни»" in r["similar"]["text"]
        _, r = await call(KAZAN, "GET", f"/api/tasks/{logo}")
        assert r["similar"] is None  # та же сфера, но задание не отмечено

        # оповещения в профиле
        _, me = await call(KAZAN, "GET", "/api/me")
        assert me["notify_new"] is True
        await call(KAZAN, "POST", "/api/profile", json={"notify_new": False})
        _, me = await call(KAZAN, "GET", "/api/me")
        assert me["notify_new"] is False
    finally:
        await client.close()
        await engine.dispose()


async def test_announce_modes_and_manual_send():
    """Режимы: авто — шлёт планировщик; вручную — только по кнопке админа (без паузы и в любое время); выкл."""
    settings.ADMIN_IDS = str(ADMIN)
    engine = await fresh_engine()
    sm = make_sessionmaker(engine)
    fake = FakeSession()
    app = W.create_app(Bot(TOKEN, session=fake), sm, TOKEN)
    client = TestClient(TestServer(app))
    await client.start_server()

    async def call(uid, method, path, **kw):
        resp = await client.request(method, path, headers={"X-Init-Data": init_data(uid)}, **kw)
        return resp.status, await resp.json()

    try:
        for u in (ADMIN, MANAGER):
            await call(u, "GET", "/api/me")
        async with sm() as s:
            s.add(User(id=KAZAN, full_name="Исполнитель", created_at=S.utcnow() - timedelta(days=1),
                       notified_at=S.utcnow() - timedelta(minutes=30)))  # недавно уже оповещали
            await s.commit()
        await call(ADMIN, "POST", "/api/staff/role", json={"user": str(MANAGER), "role": "manager"})
        await call(MANAGER, "POST", "/api/staff/tasks", json={
            "title": "Свежее задание", "category": "Опросы", "price": "40", "status": "active",
            "steps": [{"title": "Ответ", "instruction": "", "proof": "text"}]})

        st, _ = await call(MANAGER, "GET", "/api/staff/announce")
        assert st == 403
        _, a = await call(ADMIN, "GET", "/api/staff/announce")
        assert a["mode"] == 1 and a["users"] == 1 and a["titles"] == ["Свежее задание"] and a["last"] is None

        # «вручную»: планировщик молчит даже днём
        _, a = await call(ADMIN, "POST", "/api/staff/announce", json={"mode": 2})
        assert a["mode"] == 2
        async with sm() as s:
            await S.set_setting(s, "new_tasks_from", "0")
            await S.set_setting(s, "new_tasks_to", "24")
            await s.commit()
            assert not await S.new_tasks_window_open(s)
            assert await S.new_tasks_for_users(s) == []  # по автоматике пауза 3 ч ещё не прошла

        fake.calls.clear()
        st, r = await call(ADMIN, "POST", "/api/staff/announce/send", json={})
        assert st == 200 and r["users"] == 1
        await app[W.ANNOUNCING]["task"]
        texts = [m.text for m in fake.calls if getattr(m, "chat_id", None) == KAZAN]
        assert any("Новое задание для тебя" in t and "Свежее задание" in t for t in texts)
        _, a = await call(ADMIN, "GET", "/api/staff/announce")
        assert a["users"] == 0 and a["last"]["sent"] == 1 and a["last"]["how"] == "manual" and not a["running"]
        st, r = await call(ADMIN, "POST", "/api/staff/announce/send", json={})
        assert st == 409 and r["error"] == "announce_empty"

        # уже существующие задания: «все доступные» и «выбранные» — без оглядки на прошлые оповещения
        await call(MANAGER, "POST", "/api/staff/tasks", json={
            "title": "Другое задание", "category": "Мода", "price": "20", "status": "active",
            "steps": [{"title": "Ответ", "instruction": "", "proof": "text"}]})
        async with sm() as s:
            await s.execute(User.__table__.update().where(User.id == KAZAN).values(notified_at=S.utcnow()))
            await s.commit()
        _, a = await call(ADMIN, "POST", "/api/staff/announce/preview", json={"scope": "all"})
        assert a["users"] == 1 and set(a["titles"]) == {"Свежее задание", "Другое задание"}
        _, a = await call(ADMIN, "POST", "/api/staff/announce/preview", json={"scope": "pick", "titles": ["свежее  ЗАДАНИЕ"]})
        assert a["users"] == 1 and a["titles"] == ["Свежее задание"]
        st, _ = await call(ADMIN, "POST", "/api/staff/announce/preview", json={"scope": "spam"})
        assert st == 400
        fake.calls.clear()
        await call(ADMIN, "POST", "/api/staff/announce/send", json={"scope": "pick", "titles": ["Свежее задание"]})
        await app[W.ANNOUNCING]["task"]
        texts = [m.text for m in fake.calls if getattr(m, "chat_id", None) == KAZAN]
        assert any("Задание, которое ждёт тебя" in t and "Свежее задание" in t and "Другое" not in t for t in texts)
        _, a = await call(ADMIN, "GET", "/api/staff/announce")
        assert a["last"]["how"] == "manual-pick"
        await call(ADMIN, "POST", "/api/staff/announce/send", json={"scope": "all"})
        await app[W.ANNOUNCING]["task"]
        texts = [m.text for m in fake.calls if getattr(m, "chat_id", None) == KAZAN]
        assert any("Задания, которые ждут тебя: 2" in t for t in texts)

        # выкл и проверка значения
        _, a = await call(ADMIN, "POST", "/api/staff/announce", json={"mode": 0})
        assert a["mode"] == 0
        st, _ = await call(ADMIN, "POST", "/api/staff/announce", json={"mode": 5})
        assert st == 400
    finally:
        await client.close()
        await engine.dispose()
