"""Пул текстов отзыва: каждому исполнителю свой текст; отклонённый сгорает, задание открывается снова
со следующим текстом; отказ (отмена) текст возвращает; кончились тексты — менеджеру сообщение."""
from __future__ import annotations

import os

os.environ.setdefault("BOT_TOKEN", "123456:TEST")

from aiohttp import FormData  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402
from aiogram import Bot  # noqa: E402
from sqlalchemy import select  # noqa: E402

from bot import reviewcheck as RC  # noqa: E402
from bot import scheduler as SCH  # noqa: E402
from bot import webapp as W  # noqa: E402
from bot.config import settings  # noqa: E402
from bot.db import ReviewCheck, Submission, make_sessionmaker  # noqa: E402
from conftest import fresh_engine  # noqa: E402
from test_flow import FakeSession  # noqa: E402
from test_webapp import TOKEN, init_data  # noqa: E402

ADMIN, MAN, A, B, C = 1, 300, 501, 502, 503
ORG = "https://yandex.ru/maps/org/kofeynya/167852790123/"
T1 = "Отличная кофейня у дома, капучино вкусный, бариста приветливый, приду ещё"
T2 = "Заходили всей семьёй в выходные, сырники свежие, чай горячий, цены нормальные"
T3 = "Уютно и тихо, можно поработать с ноутбуком, розетки у каждого стола, вайфай быстрый"


async def test_text_pool_rotation():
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

    async def feed_ids(uid):
        _, f = await call(uid, "GET", "/api/tasks")
        return {t["id"] for c in f["categories"] for t in c["tasks"]}

    async def take(uid, tid):
        st, r = await call(uid, "POST", f"/api/tasks/{tid}/start", json={})
        assert st == 200, r
        return r["current"]

    async def finish(uid):
        await call(uid, "POST", "/api/current/step", data=FormData({"text": "Опубликовал отзыв, вот ссылка"}))
        async with sm() as s:
            return (await s.execute(select(Submission).where(Submission.user_id == uid)
                                    .order_by(Submission.id.desc()))).scalars().first().id
    try:
        for u in (ADMIN, MAN, A, B, C):
            await call(u, "GET", "/api/me")
        await call(ADMIN, "POST", "/api/staff/role", json={"user": str(MAN), "role": "manager"})
        base = {"title": "Отзыв о кофейне", "category": "Отзывы", "price": "100", "status": "active", "min_seconds": 0,
                "total_limit": 1, "steps": [{"title": "Напиши отзыв", "instruction": "Опубликуй текст", "proof": "text",
                                             "copy_text": T1}]}
        st, r = await call(MAN, "POST", "/api/staff/tasks", json={**base, "ac_url": ORG, "ac_texts": [T1, "коротко"]})
        assert st == 400 and r["field"] == "ac_texts" and r["index"] == 1
        assert r["min"] == RC.TEXT_MIN and r["text"] == "коротко"  # телефон напишет, какой текст и сколько нужно
        st, r = await call(MAN, "POST", "/api/staff/tasks", json={**base, "ac_url": ORG, "ac_texts": [T1 + str(i) for i in range(101)]})
        assert st == 400 and r["field"] == "ac_texts" and r["max"] == 100
        st, r = await call(MAN, "POST", "/api/staff/tasks", json={**base, "ac_url": ORG, "ac_texts": [T1, T2, T3, T2]})
        assert st == 200 and r["task"]["ac_texts"] == [T1, T2, T3] and r["task"]["texts"] == {"total": 3, "free": 3}
        tid = r["task"]["id"]

        # A берёт — получает текст 1 (в этапе стоит именно он)
        cur = await take(A, tid)
        assert cur["task"]["steps"][0]["copy_text"] == T1 and cur["my_text"] is None
        assert tid not in await feed_ids(B)  # место одно — пока A работает, другим не видно
        # A отказался — текст 1 вернулся в пул, B получает его же
        await call(A, "POST", "/api/current/cancel", json={})
        cur = await take(B, tid)
        assert cur["task"]["steps"][0]["copy_text"] == T1
        sid_b = await finish(B)
        # автопроверка ищет выданный B текст
        async with sm() as s:
            chk = (await s.execute(select(ReviewCheck).where(ReviewCheck.submission_id == sid_b))).scalar_one()
            assert chk.text == T1
        # менеджер отклонил — текст 1 сгорел, задание снова в ленте, следующий получает текст 2
        st, _ = await call(MAN, "POST", f"/api/staff/reviews/{sid_b}/reject", json={"reason": "Отзыв не появился"})
        assert st == 200
        assert tid in await feed_ids(C)
        cur = await take(C, tid)
        assert cur["task"]["steps"][0]["copy_text"] == T2  # в этапе — его текст, не общий
        sid_c = await finish(C)
        _, rv = await call(MAN, "GET", "/api/staff/reviews?status=submitted")
        assert next(x for x in rv["reviews"] if x["id"] == sid_c)["review_text"] == T2
        async with sm() as s:
            assert (await s.execute(select(ReviewCheck.text).where(ReviewCheck.submission_id == sid_c))).scalar_one() == T2
        # отклонили и C — остался текст 3
        await call(MAN, "POST", f"/api/staff/reviews/{sid_c}/reject", json={"reason": "Не прошёл модерацию"})
        _, t = await call(MAN, "GET", f"/api/staff/tasks/{tid}")
        assert t["task"]["texts"] == {"total": 3, "free": 1}
        cur = await take(A, tid)
        assert cur["task"]["steps"][0]["copy_text"] == T3
        sid_a = await finish(A)
        await call(MAN, "POST", f"/api/staff/reviews/{sid_a}/reject", json={"reason": "Нет отзыва"})
        # тексты кончились: задание никто не видит, менеджеру — одно сообщение
        assert tid not in await feed_ids(B)
        await SCH.texts_out(bot, sm)
        await SCH.texts_out(bot, sm)
        assert sum("закончились тексты отзыва" in x for x in tg.texts_to(MAN)) == 1
        # в панели это видно: метка «тексты закончились» и пункт на «Главной»
        _, t = await call(MAN, "GET", f"/api/staff/tasks/{tid}")
        assert t["task"]["view_status"] == "texts_out"
        _, sm_ = await call(MAN, "GET", "/api/staff/summary")
        assert sm_["texts_out"] == 1
        # менеджер добавил текст — задание снова открыто
        st, _ = await call(MAN, "POST", f"/api/staff/tasks/{tid}", json={"ac_url": ORG, "ac_texts": [T1, T2, T3,
                           "Хорошее место для завтрака, омлет пышный, кофе свежий, обслуживание быстрое"]})
        assert st == 200
        assert tid in await feed_ids(B)
        _, t = await call(MAN, "GET", f"/api/staff/tasks/{tid}")
        assert t["task"]["view_status"] == "active"
        _, sm_ = await call(MAN, "GET", "/api/staff/summary")
        assert sm_["texts_out"] == 0
    finally:
        await client.close()
        await engine.dispose()


async def test_texts_without_link_and_hold_failed_frees_slot():
    """Тексты можно раздавать и без автопроверки; принятый, но удалённый отзыв (удержание не прошло) место освобождает."""
    settings.ADMIN_IDS = str(ADMIN)
    engine = await fresh_engine()
    sm = make_sessionmaker(engine)
    bot = Bot(TOKEN, session=FakeSession())
    client = TestClient(TestServer(W.create_app(bot, sm, TOKEN)))
    await client.start_server()

    async def call(uid, method, path, **kw):
        resp = await client.request(method, path, headers={"X-Init-Data": init_data(uid)}, **kw)
        return resp.status, await resp.json()
    try:
        for u in (ADMIN, A, B):
            await call(u, "GET", "/api/me")
        st, r = await call(ADMIN, "POST", "/api/staff/tasks", json={
            "title": "Отзыв", "category": "Отзывы", "price": "50", "status": "active", "min_seconds": 0, "total_limit": 1,
            "ac_texts": [T1, T2], "steps": [{"title": "Отзыв", "instruction": "", "proof": "text"}]})
        assert st == 200 and r["task"]["ac_url"] == ""
        tid = r["task"]["id"]
        _, r = await call(A, "POST", f"/api/tasks/{tid}/start", json={})
        assert r["current"]["my_text"] == T1  # в этапах текста нет — показываем отдельным блоком
        await call(A, "POST", "/api/current/step", data=FormData({"text": "Готово, опубликовал"}))
        async with sm() as s:
            sub = (await s.execute(select(Submission))).scalar_one()
            assert not (await s.execute(select(ReviewCheck))).scalars().all()  # без ссылки — без автопроверки
        _, rv = await call(ADMIN, "GET", "/api/staff/reviews?status=submitted")
        await call(ADMIN, "POST", f"/api/staff/reviews/{rv['reviews'][0]['id']}/approve")
        assert (await call(B, "POST", f"/api/tasks/{tid}/start", json={}))[0] == 409  # место занято принятым
        async with sm() as s:
            (await s.get(Submission, sub.id)).hold_status = "failed"
            await s.commit()
        st, r = await call(B, "POST", f"/api/tasks/{tid}/start", json={})
        assert st == 200 and r["current"]["my_text"] == T2
    finally:
        await client.close()
        await engine.dispose()


async def test_texts_used_and_accepted_is_done():
    """Все тексты разобраны: пока что-то ждёт проверки — «тексты закончились», все приняты — «выполнено»."""
    settings.ADMIN_IDS = str(ADMIN)
    engine = await fresh_engine()
    sm = make_sessionmaker(engine)
    client = TestClient(TestServer(W.create_app(Bot(TOKEN, session=FakeSession()), sm, TOKEN)))
    await client.start_server()

    async def call(uid, method, path, **kw):
        resp = await client.request(method, path, headers={"X-Init-Data": init_data(uid)}, **kw)
        return resp.status, await resp.json()
    try:
        for u in (ADMIN, MAN, A, B):
            await call(u, "GET", "/api/me")
        await call(ADMIN, "POST", "/api/staff/role", json={"user": str(MAN), "role": "manager"})
        st, r = await call(MAN, "POST", "/api/staff/tasks", json={
            "title": "Отзыв о кофейне", "category": "Отзывы", "price": "100", "status": "active", "min_seconds": 0,
            "total_limit": 10, "ac_url": ORG, "ac_texts": [T1, T2],
            "steps": [{"title": "Напиши отзыв", "instruction": "Опубликуй текст", "proof": "text"}]})
        assert st == 200
        tid = r["task"]["id"]
        subs = []
        for u in (A, B):
            st, _ = await call(u, "POST", f"/api/tasks/{tid}/start", json={})
            assert st == 200
            await call(u, "POST", "/api/current/step", data=FormData({"text": "Опубликовал отзыв, вот ссылка"}))
            async with sm() as s:
                subs.append((await s.execute(select(Submission.id).where(Submission.user_id == u))).scalar_one())
        _, t = await call(MAN, "GET", f"/api/staff/tasks/{tid}")
        assert t["task"]["view_status"] == "texts_out" and t["task"]["left"] == 8  # мест ещё 8, а текстов нет
        await call(MAN, "POST", f"/api/staff/reviews/{subs[0]}/approve", json={})
        _, t = await call(MAN, "GET", f"/api/staff/tasks/{tid}")
        assert t["task"]["view_status"] == "texts_out"  # второй ещё ждёт проверки
        await call(MAN, "POST", f"/api/staff/reviews/{subs[1]}/approve", json={})
        _, t = await call(MAN, "GET", f"/api/staff/tasks/{tid}")
        assert t["task"]["view_status"] == "done"
        _, sm_ = await call(MAN, "GET", "/api/staff/summary")
        assert sm_["texts_out"] == 0
    finally:
        await client.close()
        await engine.dispose()
