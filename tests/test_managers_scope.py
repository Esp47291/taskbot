"""Админ и менеджеры: свои отчёты и чаты отдельно, чаты менеджеров — только просмотр, рабочий ник для исполнителей."""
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

ADMIN, MAN, MAN2, WORKER = 1, 310, 311, 520
STAFF_CHAT = -100500


async def test_managers_scope():
    settings.ADMIN_IDS = str(ADMIN)
    settings.STAFF_CHAT_ID = STAFF_CHAT
    engine = await fresh_engine()
    sm = make_sessionmaker(engine)
    tg = FakeSession()
    client = TestClient(TestServer(W.create_app(Bot(TOKEN, session=tg), sm, TOKEN)))
    await client.start_server()

    async def call(uid, method, path, **kw):
        resp = await client.request(method, path, headers={"X-Init-Data": init_data(uid)}, **kw)
        return resp.status, await resp.json()

    async def task(owner, title):
        st, r = await call(owner, "POST", "/api/staff/tasks", json={
            "title": title, "category": "Опросы", "price": "50", "status": "active", "min_seconds": 0,
            "steps": [{"title": "Ответ", "instruction": "Ответь", "proof": "text"}]})
        assert st == 200, r
        return r["task"]["id"]

    try:
        for u in (ADMIN, MAN, MAN2, WORKER):
            await call(u, "GET", "/api/me")
        for m in (MAN, MAN2):
            await call(ADMIN, "POST", "/api/staff/role", json={"user": str(m), "role": "manager"})
        a, m, m2 = await task(ADMIN, "Опрос сервиса"), await task(MAN, "Опрос магазина"), await task(MAN2, "Опрос кафе")

        # ---- отчёты: по заданию менеджера — только ему, не админу и не в служебный чат
        for t in (a, m, m2):
            st, _ = await call(WORKER, "POST", f"/api/tasks/{t}/start", json={})
            assert st == 200
            st, r = await call(WORKER, "POST", "/api/current/step", data=FormData({"text": "Всё понравилось, удобно"}))
            assert st == 200 and r["finished"]
        reports = lambda chat: [x for x in tg.texts_to(chat) if "Новый отчёт" in x]  # noqa: E731
        assert len(reports(MAN)) == 1 and "Опрос магазина" in reports(MAN)[0]
        assert len(reports(STAFF_CHAT)) == 1 and "Опрос сервиса" in reports(STAFF_CHAT)[0]
        assert not reports(ADMIN) and len(reports(MAN2)) == 1

        # ---- проверка: у админа свои отдельно от менеджерских
        _, r = await call(ADMIN, "GET", "/api/staff/reviews?status=submitted")
        assert [x["task"]["id"] for x in r["reviews"]] == [a] and r["reviews"][0]["owner"] is None
        _, r = await call(ADMIN, "GET", "/api/staff/reviews?status=submitted&view=managers")
        assert sorted(x["task"]["id"] for x in r["reviews"]) == sorted([m, m2])
        assert {x["owner"]["id"] for x in r["reviews"]} == {MAN, MAN2}
        _, r = await call(ADMIN, "GET", f"/api/staff/reviews?status=submitted&view={MAN}")
        assert [x["task"]["id"] for x in r["reviews"]] == [m]
        _, r = await call(ADMIN, "GET", "/api/staff/reviews?status=submitted&view=all")
        assert len(r["reviews"]) == 3
        _, r = await call(MAN, "GET", "/api/staff/reviews?status=submitted&view=all")  # менеджеру view не помогает
        assert [x["task"]["id"] for x in r["reviews"]] == [m]
        _, s = await call(ADMIN, "GET", "/api/staff/summary")
        assert s["pending_reviews"] == 1 and s["pending_reviews_managers"] == 2
        _, s = await call(MAN, "GET", "/api/staff/summary")
        assert s["pending_reviews"] == 1 and "pending_reviews_managers" not in s

        # ---- чаты: менеджер видит только свои, админ — свои, а менеджерские отдельно
        for t in (a, m):
            st, _ = await call(WORKER, "POST", f"/api/thread/{t}/{WORKER}", json={"text": "Подскажите, где ссылка?"})
            assert st == 200
        _, r = await call(MAN, "GET", "/api/threads?as=staff&view=all")
        assert [x["task_id"] for x in r["threads"]] == [m]
        st, _ = await call(MAN, "GET", f"/api/thread/{a}/{WORKER}?as=staff")
        assert st == 403
        _, r = await call(ADMIN, "GET", "/api/threads?as=staff")
        assert [x["task_id"] for x in r["threads"]] == [a]
        _, r = await call(ADMIN, "GET", "/api/threads?as=staff&view=managers")
        assert [(x["task_id"], x["owner_name"]) for x in r["threads"]] == [(m, f"User{MAN}")]
        _, s = await call(ADMIN, "GET", "/api/staff/summary")
        assert s["unread"] == 1  # только свой чат
        assert any("Подскажите" in x for x in tg.texts_to(MAN)) and sum("Подскажите" in x for x in tg.texts_to(ADMIN)) == 1

        # админ смотрит чат менеджера: только чтение, непрочитанное у менеджера остаётся
        _, r = await call(ADMIN, "GET", f"/api/thread/{m}/{WORKER}?as=staff")
        assert r["observing"] and r["manager"]["name"] == f"User{MAN}" and len(r["messages"]) == 1
        # сотрудник в чате видит, кто это: ID (юзернейма может не быть) и статистику; исполнитель — нет
        assert r["worker"]["id"] == WORKER and "approved" in r["worker"] and "username" in r["worker"]
        _, rw = await call(WORKER, "GET", f"/api/thread/{m}/{WORKER}")
        assert rw["worker"] is None
        _, lst = await call(ADMIN, "GET", "/api/threads?as=staff&view=managers")
        assert "worker_username" in lst["threads"][0]
        _, s = await call(MAN, "GET", "/api/staff/summary")
        assert s["unread"] == 1
        st, r = await call(ADMIN, "POST", f"/api/thread/{m}/{WORKER}?as=staff", json={"text": "Ссылка в описании"})
        assert st == 403 and r["error"] == "observing"
        st, _ = await call(ADMIN, "POST", f"/api/thread/{m}/{WORKER}?as=staff", json={"text": "Ссылка в описании", "intervene": True})
        assert st == 200
        _, r = await call(ADMIN, "GET", f"/api/thread/{a}/{WORKER}?as=staff")  # свой чат — обычный
        assert not r["observing"]
        # в шапке видно, по какому заданию пишет исполнитель и что с ним
        assert r["task"]["title"] == "Опрос сервиса" and r["task"]["price"] == 50 and r["task"]["sub"]["status"] == "submitted"
        _, s = await call(ADMIN, "GET", "/api/staff/summary")
        assert s["unread"] == 0

        # ---- рабочий ник: только админ, вместо настоящего
        st, _ = await call(MAN, "POST", "/api/staff/public_username", json={"user": str(MAN), "value": "@hacker"})
        assert st == 403
        st, _ = await call(MAN, "POST", "/api/staff/settings", json={"work_username": "@hacker"})
        assert st == 403
        # рабочий ник админа — одна настройка на все его задания
        st, _ = await call(ADMIN, "POST", "/api/staff/settings", json={"work_username": "@team_work"})
        assert st == 200
        await call(ADMIN, "POST", f"/api/thread/{a}/{WORKER}?as=staff", json={"text": "Ссылка во втором этапе"})
        _, r = await call(WORKER, "GET", f"/api/thread/{a}/{WORKER}")
        assert r["peer"]["username"] == "team_work" and r["peer"]["name"] == "Команда сервиса"
        staff_msg = [x for x in r["messages"] if x["from_staff"]][0]
        assert staff_msg["sender"] == {"name": "Команда сервиса", "username": "team_work"}
        last = tg.texts_to(WORKER)[-1]
        assert "@team_work" in last and f"@u{ADMIN}" not in last
        _, r = await call(WORKER, "GET", f"/api/thread/{m}/{WORKER}")  # в чате менеджера — тоже без личного ника админа
        assert all(x["sender"]["username"] != f"u{ADMIN}" for x in r["messages"])
        # менеджеру админ тоже может задать рабочий ник; «-» — скрыть
        await call(ADMIN, "POST", "/api/staff/public_username", json={"user": str(MAN), "value": "-"})
        _, r = await call(WORKER, "GET", f"/api/thread/{m}/{WORKER}")
        assert r["peer"]["username"] is None and r["peer"]["name"] == f"User{MAN}"
        await call(ADMIN, "POST", "/api/staff/settings", json={"work_username": ""})
        _, r = await call(WORKER, "GET", f"/api/thread/{a}/{WORKER}")
        assert r["peer"]["username"] == f"u{ADMIN}"
    finally:
        settings.STAFF_CHAT_ID = None
        await client.close()
        await engine.dispose()


async def test_reviews_filter_by_worker():
    """Проверка: фильтр по исполнителю и сводка по исполнителям; кто и когда принял."""
    settings.ADMIN_IDS = str(ADMIN)
    engine = await fresh_engine()
    sm = make_sessionmaker(engine)
    client = TestClient(TestServer(W.create_app(Bot(TOKEN, session=FakeSession()), sm, TOKEN)))
    await client.start_server()

    async def call(uid, method, path, **kw):
        resp = await client.request(method, path, headers={"X-Init-Data": init_data(uid)}, **kw)
        return resp.status, await resp.json()

    try:
        for u in (ADMIN, WORKER, WORKER + 1):
            await call(u, "GET", "/api/me")
        tids = []
        for i in range(3):
            st, r = await call(ADMIN, "POST", "/api/staff/tasks", json={
                "title": f"Опрос {i}", "category": "Опросы", "price": "40", "status": "active", "min_seconds": 0,
                "steps": [{"title": "Ответ", "instruction": "Ответь", "proof": "text"}]})
            tids.append(r["task"]["id"])
        for uid, ts in ((WORKER, tids), (WORKER + 1, tids[:1])):
            for t in ts:
                await call(uid, "POST", f"/api/tasks/{t}/start", json={})
                await call(uid, "POST", "/api/current/step", data=FormData({"text": "Мой ответ на опрос"}))
        _, r = await call(ADMIN, "GET", "/api/staff/reviews?status=submitted")
        assert len(r["reviews"]) == 4
        assert [(w["id"], w["count"], w["sum"]) for w in r["workers"]] == [(WORKER, 3, 120), (WORKER + 1, 1, 40)]
        _, r = await call(ADMIN, "GET", f"/api/staff/reviews?status=submitted&worker={WORKER + 1}")
        assert [x["worker"]["id"] for x in r["reviews"]] == [WORKER + 1] and len(r["workers"]) == 2
        sid = r["reviews"][0]["id"]
        await call(ADMIN, "POST", f"/api/staff/reviews/{sid}/approve")
        _, r = await call(ADMIN, "GET", "/api/staff/reviews?status=done")
        assert r["reviews"][0]["reviewer"] == f"User{ADMIN}" and r["reviews"][0]["reviewed_at"]
        assert r["workers"] == [{"id": WORKER + 1, "name": f"User{WORKER + 1}", "username": f"u{WORKER + 1}", "count": 1, "sum": 40}]
    finally:
        await client.close()
        await engine.dispose()


async def test_ratings_moderation_and_find_worker():
    """Оценки менеджерам: идут в рейтинг только после проверки админом. Поиск исполнителя, чтобы написать."""
    settings.ADMIN_IDS = str(ADMIN)
    engine = await fresh_engine()
    sm = make_sessionmaker(engine)
    client = TestClient(TestServer(W.create_app(Bot(TOKEN, session=FakeSession()), sm, TOKEN)))
    await client.start_server()

    async def call(uid, method, path, **kw):
        resp = await client.request(method, path, headers={"X-Init-Data": init_data(uid)}, **kw)
        return resp.status, await resp.json()

    try:
        for u in (ADMIN, MAN, WORKER, WORKER + 1):
            await call(u, "GET", "/api/me")
        await call(ADMIN, "POST", "/api/staff/role", json={"user": str(MAN), "role": "manager"})
        st, r = await call(MAN, "POST", "/api/staff/tasks", json={
            "title": "Опрос магазина", "category": "Опросы", "price": "40", "status": "active", "min_seconds": 0, "per_user_limit": 1,
            "steps": [{"title": "Ответ", "instruction": "Ответь", "proof": "text"}]})
        tid = r["task"]["id"]
        st, r = await call(ADMIN, "POST", "/api/staff/tasks", json={
            "title": "Опрос сервиса", "category": "Опросы", "price": "40", "status": "active", "min_seconds": 0,
            "steps": [{"title": "Ответ", "instruction": "Ответь", "proof": "text"}]})
        admin_tid = r["task"]["id"]
        sids = []
        for uid in (WORKER, WORKER + 1):
            await call(uid, "POST", f"/api/tasks/{tid}/start", json={})
            await call(uid, "POST", "/api/current/step", data=FormData({"text": "Мой ответ на опрос"}))
        _, r = await call(MAN, "GET", "/api/staff/reviews?status=submitted")
        for x in r["reviews"]:
            sids.append(x["id"])
            await call(MAN, "POST", f"/api/staff/reviews/{x['id']}/approve")
        assert (await call(WORKER, "POST", "/api/rate", json={"sub_id": sids[0], "stars": 5}))[0] == 200
        assert (await call(WORKER + 1, "POST", "/api/rate", json={"sub_id": sids[1], "stars": 1}))[0] == 200

        # пока админ не проверил — в рейтинге менеджера их нет
        _, r = await call(ADMIN, "GET", "/api/staff/managers")
        assert {m["id"]: m["rating_count"] for m in r["managers"]}[MAN] == 0
        st, _ = await call(MAN, "GET", "/api/staff/ratings")
        assert st == 403
        _, r = await call(ADMIN, "GET", "/api/staff/ratings")
        assert r["counts"] == {"pending": 2, "approved": 0, "rejected": 0}
        one = [x for x in r["ratings"] if x["stars"] == 1][0]
        assert one["manager"]["id"] == MAN and one["worker"]["id"] == WORKER + 1 and one["task"]["title"] == "Опрос магазина"
        _, s = await call(ADMIN, "GET", "/api/staff/summary")
        assert s["pending_ratings"] == 2
        _, r = await call(ADMIN, "POST", f"/api/staff/ratings/{one['id']}/reject")
        assert r["status"] == "rejected"
        _, r = await call(ADMIN, "POST", "/api/staff/ratings/approve_all", json={"min_stars": 4})
        assert r["approved"] == 1
        _, r = await call(ADMIN, "GET", "/api/staff/managers")
        m = {x["id"]: x for x in r["managers"]}[MAN]
        assert m["rating_count"] == 1 and m["rating"] == 5
        _, r = await call(ADMIN, "GET", "/api/staff/ratings?status=rejected&stars=1")
        assert [x["id"] for x in r["ratings"]] == [one["id"]]
        await call(ADMIN, "POST", f"/api/staff/ratings/{one['id']}/approve")  # передумал
        _, r = await call(ADMIN, "GET", "/api/staff/managers")
        assert {x["id"]: x["rating_count"] for x in r["managers"]}[MAN] == 2

        # ---- найти исполнителя и написать
        _, r = await call(MAN, "GET", f"/api/staff/find?q=@u{WORKER}")
        assert r["user"]["id"] == WORKER and [t["id"] for t in r["tasks"]] == [tid] and r["tasks"][0]["status"] == "approved"
        assert not r["can_direct"] and all(t["id"] != admin_tid for t in r["active"])
        _, r = await call(ADMIN, "GET", f"/api/staff/find?q={WORKER}")
        assert [t["id"] for t in r["tasks"]] == [tid] and [t["id"] for t in r["active"]] == [admin_tid] and r["can_direct"]
        st, r = await call(ADMIN, "GET", "/api/staff/find?q=@nobody")
        assert st == 404
        st, _ = await call(WORKER, "GET", f"/api/staff/find?q={WORKER + 1}")
        assert st == 403
    finally:
        await client.close()
        await engine.dispose()


async def test_short_reminders_in_bot():
    """С приложением бот не пересказывает ответы: «есть новое сообщение / ответ — откройте приложение», без спама."""
    settings.ADMIN_IDS = str(ADMIN)
    old_url = settings.WEBAPP_URL
    settings.WEBAPP_URL = "https://example.com/app"
    engine = await fresh_engine()
    sm = make_sessionmaker(engine)
    tg = FakeSession()
    client = TestClient(TestServer(W.create_app(Bot(TOKEN, session=tg), sm, TOKEN)))
    await client.start_server()

    async def call(uid, method, path, **kw):
        resp = await client.request(method, path, headers={"X-Init-Data": init_data(uid)}, **kw)
        return resp.status, await resp.json()

    try:
        for u in (ADMIN, WORKER):
            await call(u, "GET", "/api/me")
        st, r = await call(ADMIN, "POST", "/api/staff/tasks", json={
            "title": "Опрос сервиса", "category": "Опросы", "price": "40", "status": "active", "min_seconds": 0,
            "steps": [{"title": "Ответ", "instruction": "Ответь", "proof": "text"}]})
        tid = r["task"]["id"]
        n = len(tg.texts_to(WORKER))
        for text in ("Секретная ссылка 1", "Секретная ссылка 2"):
            await call(ADMIN, "POST", f"/api/thread/{tid}/{WORKER}?as=staff", json={"text": text})
        got = tg.texts_to(WORKER)[n:]
        assert len(got) == 1 and "Новое сообщение от менеджера" in got[0] and "Секретная" not in got[0]
        await call(WORKER, "GET", f"/api/thread/{tid}/{WORKER}")  # прочитал — следующее снова напомнит
        await call(ADMIN, "POST", f"/api/thread/{tid}/{WORKER}?as=staff", json={"text": "Секретная ссылка 3"})
        got = tg.texts_to(WORKER)[n:]
        assert len(got) == 2 and "Секретная" not in got[1]

        st, r = await call(WORKER, "POST", "/api/support", json={"text": "Не приходит оплата за задание", "category": "question"})
        assert st == 200, r
        _, r = await call(ADMIN, "GET", "/api/staff/support")
        t_id = r["tickets"][0]["id"]
        await call(ADMIN, "POST", f"/api/staff/support/{t_id}", json={"text": "Проверили, оплата ушла вчера"})
        last = tg.texts_to(WORKER)[-1]
        assert "Поддержка ответила" in last and "оплата ушла" not in last
    finally:
        settings.WEBAPP_URL = old_url
        await client.close()
        await engine.dispose()


def _png() -> bytes:
    import io as _io

    from PIL import Image
    buf = _io.BytesIO()
    Image.new("RGB", (2400, 1200), (200, 40, 80)).save(buf, "PNG")
    return buf.getvalue()


async def test_photos_in_chats_and_tickets():
    """Фото в переписке и обращениях: от исполнителя, менеджера и админа; видят только участники."""
    settings.ADMIN_IDS = str(ADMIN)
    engine = await fresh_engine()
    sm = make_sessionmaker(engine)
    tg = FakeSession()
    client = TestClient(TestServer(W.create_app(Bot(TOKEN, session=tg), sm, TOKEN)))
    await client.start_server()

    async def call(uid, method, path, **kw):
        resp = await client.request(method, path, headers={"X-Init-Data": init_data(uid)}, **kw)
        if resp.content_type == "application/json":
            return resp.status, await resp.json()
        return resp.status, await resp.read()

    def form(text="", photo=True, **extra):
        fd = FormData()
        fd.add_field("text", text)
        for k, v in extra.items():
            fd.add_field(k, v)
        if photo:
            fd.add_field("photo", _png(), filename="shot.png", content_type="image/png")
        return fd

    try:
        for u in (ADMIN, MAN, MAN2, WORKER, WORKER + 1):
            await call(u, "GET", "/api/me")
        await call(ADMIN, "POST", "/api/staff/role", json={"user": str(MAN), "role": "manager"})
        await call(ADMIN, "POST", "/api/staff/role", json={"user": str(MAN2), "role": "manager"})
        st, r = await call(MAN, "POST", "/api/staff/tasks", json={
            "title": "Опрос магазина", "category": "Опросы", "price": "40", "status": "active", "min_seconds": 0,
            "steps": [{"title": "Ответ", "instruction": "Ответь", "proof": "text"}]})
        tid = r["task"]["id"]

        # исполнитель — фото без текста; менеджер — фото с подписью
        st, r = await call(WORKER, "POST", f"/api/thread/{tid}/{WORKER}", data=form())
        assert st == 200, r
        assert any(type(m).__name__ == "SendPhoto" and m.chat_id == MAN for m in tg.calls)  # менеджеру фото в бот
        st, _ = await call(MAN, "POST", f"/api/thread/{tid}/{WORKER}?as=staff", data=form("Вот где кнопка"))
        assert st == 200
        _, r = await call(WORKER, "GET", f"/api/thread/{tid}/{WORKER}")
        photos = [m["photo"] for m in r["messages"]]
        assert all(photos) and r["messages"][0]["text"] == "" and r["messages"][1]["text"] == "Вот где кнопка"
        _, r = await call(MAN, "GET", "/api/threads?as=staff")
        assert r["threads"][0]["last_text"] == "Вот где кнопка"

        # фото пересобрано (JPEG до 1600 px) и видно только участникам
        from PIL import Image
        import io as _io
        st, data = await call(MAN, "GET", photos[0])
        assert st == 200 and Image.open(_io.BytesIO(data)).size == (1600, 800)
        assert (await call(ADMIN, "GET", photos[0]))[0] == 200
        assert (await call(WORKER + 1, "GET", photos[0]))[0] == 403
        assert (await call(MAN2, "GET", photos[0]))[0] == 403

        # обращения: создать со скрином, дописать фото, админ отвечает фото
        st, r = await call(WORKER, "POST", "/api/support", data=form("Не открывается задание, вот скрин", category="bug"))
        assert st == 200, r
        t = r["ticket"]
        assert t["messages"][0]["photo"]
        st, _ = await call(WORKER, "POST", f"/api/support/{t['id']}", data=form())
        assert st == 200
        st, _ = await call(ADMIN, "POST", f"/api/staff/support/{t['id']}", data=form("Обновили, попробуй"))
        assert st == 200
        _, r = await call(WORKER, "GET", "/api/support")
        msgs = r["tickets"][0]["messages"]
        assert [bool(m["photo"]) for m in msgs] == [True, True, True] and msgs[2]["from_admin"]
        assert (await call(WORKER, "GET", msgs[2]["photo"]))[0] == 200
        assert (await call(WORKER + 1, "GET", msgs[0]["photo"]))[0] == 403
        # пустое сообщение без фото — нельзя; не картинка — понятная ошибка
        st, r = await call(WORKER, "POST", f"/api/support/{t['id']}", data=form(photo=False))
        assert st == 400 and r["error"] == "empty"
        fd = FormData()
        fd.add_field("photo", b"not an image", filename="x.png", content_type="image/png")
        st, r = await call(WORKER, "POST", f"/api/thread/{tid}/{WORKER}", data=fd)
        assert st == 400 and r["error"] == "bad_image"
    finally:
        await client.close()
        await engine.dispose()


async def test_templates_edit_and_archive():
    """Шаблоны: свой меняет автор, общий — только админ. Архива нет — это черновик. У задания видно, чьё оно."""
    settings.ADMIN_IDS = str(ADMIN)
    engine = await fresh_engine()
    sm = make_sessionmaker(engine)
    client = TestClient(TestServer(W.create_app(Bot(TOKEN, session=FakeSession()), sm, TOKEN)))
    await client.start_server()

    async def call(uid, method, path, **kw):
        resp = await client.request(method, path, headers={"X-Init-Data": init_data(uid)}, **kw)
        return resp.status, await resp.json()

    try:
        for u in (ADMIN, MAN, MAN2):
            await call(u, "GET", "/api/me")
        for m in (MAN, MAN2):
            await call(ADMIN, "POST", "/api/staff/role", json={"user": str(m), "role": "manager"})
        data = {"title": "Тайный покупатель", "category": "Проверки", "price": "500",
                "steps": [{"title": "Визит", "instruction": "Зайди и купи кофе", "proof": "photo"}]}
        _, r = await call(MAN, "POST", "/api/staff/templates", json={"name": "Тайник", "data": data})
        mine = r["id"]
        _, r = await call(ADMIN, "POST", "/api/staff/templates", json={"name": "Общий", "data": data, "shared": True})
        shared = r["id"]
        # свой — меняет автор; чужой и общий менеджеру — нельзя
        st, _ = await call(MAN, "POST", "/api/staff/templates", json={"id": mine, "name": "Тайный покупатель кафе",
                                                                     "data": {**data, "price": "600"}})
        assert st == 200
        assert (await call(MAN2, "POST", "/api/staff/templates", json={"id": mine, "name": "x", "data": data}))[0] == 403
        assert (await call(MAN, "POST", "/api/staff/templates", json={"id": shared, "name": "x", "data": data}))[0] == 403
        assert (await call(ADMIN, "POST", "/api/staff/templates", json={"id": shared, "name": "Общий v2", "data": data}))[0] == 200
        _, r = await call(MAN, "GET", "/api/staff/templates")
        by = {x["id"]: x for x in r["templates"] if x["id"]}
        assert by[mine]["name"] == "Тайный покупатель кафе" and by[mine]["data"]["price"] == "600"
        assert by[shared]["name"] == "Общий v2" and by[shared]["shared"]

        # архив: задание убирается из ленты, вернуть можно в черновик; видно, что задание менеджера
        st, r = await call(MAN, "POST", "/api/staff/tasks", json={**data, "status": "draft"})
        assert st == 200 and r["task"]["status"] == "draft"
        assert r["task"]["owner"] == {"id": MAN, "name": f"User{MAN}", "is_manager": True}
        st, r = await call(MAN, "POST", f"/api/staff/tasks/{r['task']['id']}", json={"status": "archived"})
        assert st == 200 and r["task"]["status"] == "archived"
        st, r = await call(MAN, "POST", f"/api/staff/tasks/{r['task']['id']}", json={"status": "draft"})
        assert st == 200 and r["task"]["status"] == "draft"
        _, r = await call(ADMIN, "POST", "/api/staff/tasks", json={**data, "status": "active"})
        assert r["task"]["owner"]["is_manager"] is False
    finally:
        await client.close()
        await engine.dispose()


async def test_round_robin_feed():
    """Выдача «1 через 1»: одинаковые задания разных менеджеров и вся категория — по очереди, а не кто раньше выложил."""
    settings.ADMIN_IDS = str(ADMIN)
    engine = await fresh_engine()
    sm = make_sessionmaker(engine)
    client = TestClient(TestServer(W.create_app(Bot(TOKEN, session=FakeSession()), sm, TOKEN)))
    await client.start_server()

    async def call(uid, method, path, **kw):
        resp = await client.request(method, path, headers={"X-Init-Data": init_data(uid)}, **kw)
        return resp.status, await resp.json()

    async def task(owner, title, price="100"):
        st, r = await call(owner, "POST", "/api/staff/tasks", json={
            "title": title, "category": "Отзывы", "price": price, "status": "active", "min_seconds": 0, "per_user_limit": 1,
            "steps": [{"title": "Отзыв", "instruction": "Оставь отзыв", "proof": "text"}]})
        assert st == 200, r
        return r["task"]["id"]

    async def feed(uid):
        _, r = await call(uid, "GET", "/api/tasks")
        return [t["id"] for c in r["categories"] for t in c["tasks"]]

    workers = [WORKER + i for i in range(6)]
    try:
        for u in (ADMIN, MAN, MAN2, *workers):
            await call(u, "GET", "/api/me")
        for m in (MAN, MAN2):
            await call(ADMIN, "POST", "/api/staff/role", json={"user": str(m), "role": "manager"})
        a = await task(MAN, "Отзыв на Яндекс Картах")      # выложен первым
        b = await task(MAN2, "Отзыв на Яндекс Картах", "90")
        got = []
        for w in workers[:4]:
            ids = await feed(w)
            mine = [x for x in ids if x in (a, b)]
            assert len(mine) == 1  # одинаковые — по одному
            got.append(mine[0])
            assert (await call(w, "POST", f"/api/tasks/{mine[0]}/start", json={}))[0] == 200
        assert got == [a, b, a, b]  # по очереди, а не всё первому

        # вся категория: у МАН1 три разных задания, у МАН2 одно — после взятия у МАН1 первым идёт МАН2
        x1, x2 = await task(MAN, "Отзыв о салоне", "300"), await task(MAN, "Отзыв о кафе", "300")
        y = await task(MAN2, "Отзыв об аптеке", "50")
        ids = await feed(workers[4])
        order = [i for i in ids if i in (x1, x2, y)]
        assert order[0] in (x1, x2)  # последним брали МАН2 — первым идёт МАН1
        await call(workers[4], "POST", f"/api/tasks/{order[0]}/start", json={})
        ids = await feed(workers[5])
        order = [i for i in ids if i in (x1, x2, y)]
        assert order[0] == y  # теперь очередь МАН2, хотя у МАН1 больше заданий и они дороже
    finally:
        await client.close()
        await engine.dispose()


def test_link_key():
    from bot import services as S
    k = S.link_key
    assert k("https://yandex.ru/maps/org/kofe_taym/1234567/?ll=49.1%2C55.7&z=16") == "ya-org:1234567"
    assert k("yandex.ru/maps/org/1234567/reviews/") == "ya-org:1234567"
    assert k("https://yandex.com/maps/?oid=1234567&ol=biz") == "ya-org:1234567"
    assert k("https://2gis.ru/kazan/firm/70000001012345678?m=49") == "2gis:70000001012345678"
    assert k("https://www.Example.com/Page/?utm=1") == "example.com/page" and k("") is None


async def test_step_link_copy_and_link_once():
    """Ссылка и текст для копирования — отдельными полями этапа. «Одна ссылка — один раз» в выбранных сферах:
    то же место у другого менеджера скрыто, вместо него — такое же задание с другой ссылкой."""
    settings.ADMIN_IDS = str(ADMIN)
    engine = await fresh_engine()
    sm = make_sessionmaker(engine)
    client = TestClient(TestServer(W.create_app(Bot(TOKEN, session=FakeSession()), sm, TOKEN)))
    await client.start_server()

    async def call(uid, method, path, **kw):
        resp = await client.request(method, path, headers={"X-Init-Data": init_data(uid)}, **kw)
        return resp.status, await resp.json()

    async def task(owner, link, cat="Отзывы", title="Отзыв на Яндекс Картах"):
        st, r = await call(owner, "POST", "/api/staff/tasks", json={
            "title": title, "category": cat, "price": "100", "status": "active", "min_seconds": 0,
            "steps": [{"title": "Отзыв", "instruction": "Оставь отзыв", "proof": "text", "link": link,
                       "copy_text": "Отличное место, рекомендую!"}]})
        assert st == 200, r
        return r["task"]["id"]

    async def feed(uid):
        _, r = await call(uid, "GET", "/api/tasks")
        return [t["id"] for c in r["categories"] for t in c["tasks"]]

    try:
        for u in (ADMIN, MAN, MAN2, WORKER):
            await call(u, "GET", "/api/me")
        for m in (MAN, MAN2):
            await call(ADMIN, "POST", "/api/staff/role", json={"user": str(m), "role": "manager"})
        st, r = await call(MAN, "POST", "/api/staff/tasks", json={
            "title": "X", "category": "Отзывы", "price": "10", "steps": [{"title": "s", "proof": "text", "link": "javascript:alert(1)"}]})
        assert st == 400 and r["field"] == "step_link"

        a = await task(MAN, "https://yandex.ru/maps/org/kofe_taym/1234567/?ll=49.1")
        _, r = await call(WORKER, "GET", f"/api/tasks/{a}")
        assert "steps" not in r["task"]  # до взятия ссылку не видно
        assert (await call(WORKER, "POST", f"/api/tasks/{a}/start", json={}))[0] == 200
        _, me = await call(WORKER, "GET", "/api/me")
        st0 = me["current"]["task"]["steps"][0]
        assert st0["link"].startswith("https://yandex.ru/maps/org/") and st0["copy_text"] == "Отличное место, рекомендую!"
        await call(WORKER, "POST", "/api/current/step", data=FormData({"text": "Оставила отзыв"}))

        b = await task(MAN2, "https://yandex.ru/maps/org/1234567/reviews/")   # то же место у другого менеджера
        other = await task(MAN2, "https://yandex.ru/maps/org/drugoe/7654321/", title="Отзыв о салоне")
        # правило выключено — то же место взять можно
        assert b in await feed(WORKER)
        _, r = await call(ADMIN, "POST", "/api/staff/cooldowns/links", json={"categories": ["Отзывы"]})
        assert r["link_once"] == ["Отзывы"]
        _, r = await call(ADMIN, "GET", "/api/staff/cooldowns")
        assert r["link_once"] == ["Отзывы"]
        ids = await feed(WORKER)
        assert b not in ids and other in ids
        st, r = await call(WORKER, "POST", f"/api/tasks/{b}/start", json={})
        assert st == 409
        c = await task(MAN2, "https://yandex.ru/maps/org/novoe/5555555/")  # такое же задание, но другое место
        assert c in await feed(WORKER)
        # в другой сфере правило не действует
        d = await task(MAN2, "https://yandex.ru/maps/org/1234567/", cat="Фото", title="Фото витрины")
        assert d in await feed(WORKER)
        st, _ = await call(MAN, "POST", "/api/staff/cooldowns/links", json={"categories": ["Отзывы"]})
        assert st == 403
    finally:
        await client.close()
        await engine.dispose()


async def test_gender_variants_same_title():
    """Одинаковые задания для девушек, для мужчин и для всех: человек видит то, которое может взять,
    а не «только для девушек»; если взять нельзя — видит настоящую причину."""
    settings.ADMIN_IDS = str(ADMIN)
    engine = await fresh_engine()
    sm = make_sessionmaker(engine)
    client = TestClient(TestServer(W.create_app(Bot(TOKEN, session=FakeSession()), sm, TOKEN)))
    await client.start_server()

    async def call(uid, method, path, **kw):
        resp = await client.request(method, path, headers={"X-Init-Data": init_data(uid)}, **kw)
        return resp.status, await resp.json()

    async def task(gender, price, cd=None):
        body = {"title": "Отзыв на Яндекс Картах", "category": "Отзывы", "price": str(price), "status": "active",
                "min_seconds": 0, "gender": gender, "steps": [{"title": "Отзыв", "instruction": "Оставь отзыв", "proof": "text"}]}
        if cd is not None:
            body["cd_hours"] = cd
        st, r = await call(ADMIN, "POST", "/api/staff/tasks", json=body)
        assert st == 200, r
        return r["task"]["id"]

    async def feed(uid):
        _, r = await call(uid, "GET", "/api/tasks")
        return [t["id"] for c in r["categories"] for t in c["tasks"]], {x["id"]: x for x in r["locked"]}

    MALE, NOGENDER = WORKER, WORKER + 1
    try:
        for u in (ADMIN, MALE, NOGENDER):
            await call(u, "GET", "/api/me")
        st, r = await call(MALE, "POST", "/api/profile", json={"gender": "male"})
        assert st == 200, r
        girls = await task("female", 200, cd=72)   # дороже и выложено первым
        boys = await task("male", 100, cd=72)
        anyone = await task("any", 100, cd=72)

        ids, locked = await feed(MALE)
        assert girls not in ids and girls not in locked  # чужой пол — не показываем вовсе
        assert len({boys, anyone} & set(ids)) == 1
        ids, locked = await feed(NOGENDER)
        assert ids.count(anyone) == 1 and boys not in ids and girls not in ids

        # сделал одно — остальные закрыты отлёжкой: показываем её, а не «только для девушек»
        cur_ids = (await feed(MALE))[0]
        took = next(x for x in (boys, anyone) if x in cur_ids)
        await call(MALE, "POST", f"/api/tasks/{took}/start", json={})
        await call(MALE, "POST", "/api/current/step", data=FormData({"text": "Оставил отзыв"}))
        ids, locked = await feed(MALE)
        assert not ({girls, boys, anyone} & set(ids))
        shown = [x for x in locked.values() if x["title"] == "Отзыв на Яндекс Картах"]
        assert len(shown) == 1 and shown[0]["reason"] == "similar" and shown[0]["id"] != girls
    finally:
        await client.close()
        await engine.dispose()


async def test_report_person_search_and_recheck_links():
    """Переходы по панели: отчёт, карточка исполнителя, отчёты задания, поиск — менеджер видит только своё."""
    from bot import reviewcheck as RC
    from bot import services as S
    from bot.db import Submission, Task, User
    from decimal import Decimal
    settings.ADMIN_IDS = str(ADMIN)
    engine = await fresh_engine()
    sm = make_sessionmaker(engine)
    tg = FakeSession()
    client = TestClient(TestServer(W.create_app(Bot(TOKEN, session=tg), sm, TOKEN)))
    await client.start_server()

    async def call(uid, method, path, **kw):
        resp = await client.request(method, path, headers={"X-Init-Data": init_data(uid)}, **kw)
        return resp.status, await resp.json()
    man, other = 7301, 7302
    text = "Уютное место, капучино отличный, круассаны свежие, персонал вежливый"
    try:
        for u in (ADMIN, man, other, WORKER, 7400):
            await call(u, "GET", "/api/me")
        for m in (man, other):
            await call(ADMIN, "POST", "/api/staff/role", json={"user": str(m), "role": "manager"})
        async with sm() as s:
            ids = []
            for owner, url in ((man, "https://yandex.ru/maps/org/kofe/555/"), (other, None)):
                t = Task(title=f"Отзыв {owner}", category="Отзывы", price=Decimal(10), status="active", instruction="",
                         proof_type="any", created_by=owner, ac_url=url or "", ac_text=text if url else "")
                s.add(t)
                await s.flush()
                sub = Submission(task_id=t.id, user_id=WORKER, reward=Decimal(10), status="approved" if url else "submitted",
                                 submitted_at=S.utcnow())
                s.add(sub)
                await s.flush()
                ids.append((t.id, sub.id))
            token = await RC.agent_token(s)
            await s.commit()
        (t1, s1), (t2, s2) = ids
        # отчёт целиком: свой — да, чужой — нет, админ — любой
        st, r = await call(man, "GET", f"/api/staff/reviews/{s1}")
        assert st == 200 and r["review"]["worker"]["id"] == WORKER and r["review"]["autocheck"]["can"]
        assert (await call(man, "GET", f"/api/staff/reviews/{s2}"))[0] == 403
        assert (await call(ADMIN, "GET", f"/api/staff/reviews/{s2}"))[0] == 200
        # карточка человека
        st, r = await call(man, "GET", f"/api/staff/people/{WORKER}")
        assert st == 200 and [x["id"] for x in r["reports"]] == [s1] and r["admin"] is None
        assert (await call(man, "GET", "/api/staff/people/7400"))[0] == 403
        st, r = await call(ADMIN, "GET", f"/api/staff/people/{WORKER}")
        assert [x["id"] for x in r["reports"]] == [s2, s1] and r["admin"]["user"]["id"] == WORKER  # ждущий — первым
        assert (await call(ADMIN, "GET", f"/api/staff/people/{man}"))[0] == 200  # карточка сотрудника не падает
        assert (await call(WORKER, "GET", f"/api/staff/people/{WORKER}"))[0] == 403
        # кто брал задание
        st, r = await call(man, "GET", f"/api/staff/tasks/{t1}/reports")
        assert st == 200 and r["reports"][0]["worker"]["id"] == WORKER
        assert (await call(man, "GET", f"/api/staff/tasks/{t2}/reports"))[0] == 403
        # поиск: по ID, по номерам, по названию; длинный ID из Telegram не роняет
        _, r = await call(man, "GET", f"/api/staff/search?q={WORKER}")
        assert [x["id"] for x in r["people"]] == [WORKER]
        _, r = await call(man, "GET", f"/api/staff/search?q=%23{s2}")
        assert all(x["id"] != s2 for x in r["reports"]) and all(x["id"] != t2 for x in r["tasks"])
        _, r = await call(ADMIN, "GET", f"/api/staff/search?q={s2}")
        assert [x["id"] for x in r["reports"]] == [s2]
        _, r = await call(ADMIN, "GET", "/api/staff/search?q=Отзыв")
        assert {x["id"] for x in r["tasks"]} == {t1, t2}
        assert (await call(ADMIN, "GET", "/api/staff/search?q=8078794373555"))[0] == 200
        # «Перепроверить» — и у принятого отчёта; итог приходит нажавшему, повтор не плодит проверки
        assert (await call(man, "POST", f"/api/staff/reviews/{s2}/recheck"))[0] == 403
        st, r = await call(ADMIN, "POST", f"/api/staff/reviews/{s2}/recheck")
        assert st == 409 and r["error"] == "nothing_to_check"
        for _ in range(2):
            assert (await call(man, "POST", f"/api/staff/reviews/{s1}/recheck"))[0] == 200
        hdr = {"X-Agent-Token": token, "X-Agent-Name": "home"}
        got = (await (await client.get("/agent/checks", headers=hdr)).json())["checks"]
        assert len(got) == 1
        n = len(tg.texts_to(man))
        await client.post(f"/agent/checks/{got[0]['id']}", headers=hdr, json={"result": "missing", "note": "просмотрено 60"})
        msgs = tg.texts_to(man)[n:]
        assert len(msgs) == 1 and "отзыв не найден на Яндекс Картах" in msgs[0] and f"Отчёт №{s1}" in msgs[0]
        async with sm() as s:
            sub = await s.get(Submission, s1)
            assert sub.status == "approved" and sub.autocheck == "missing"
    finally:
        await client.close()
        await engine.dispose()
