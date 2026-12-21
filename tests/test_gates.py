"""Проверка этапа до следующего: исполнитель сдал этап с пометкой «проверить» и ждёт, менеджер пускает дальше,
возвращает переделать или отклоняет задание. Пока ждёт — таймер стоит, отказ без штрафа."""
from __future__ import annotations

import os
from datetime import timedelta

from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer

os.environ.setdefault("BOT_TOKEN", "123456:TEST")
from aiogram import Bot  # noqa: E402

from bot import services as S  # noqa: E402
from bot import webapp as W  # noqa: E402
from bot.config import settings  # noqa: E402
from bot.db import Submission, TaskStep, make_sessionmaker  # noqa: E402
from conftest import fresh_engine  # noqa: E402
from sqlalchemy import select  # noqa: E402
from test_flow import FakeSession  # noqa: E402
from test_webapp import TOKEN, init_data  # noqa: E402

ADMIN, MAN, MAN2, WORKER, WORKER2 = 1, 330, 331, 540, 541


async def test_gate_flow():
    settings.ADMIN_IDS = str(ADMIN)
    settings.STAFF_CHAT_ID = None
    engine = await fresh_engine()
    sm = make_sessionmaker(engine)
    tg = FakeSession()
    client = TestClient(TestServer(W.create_app(Bot(TOKEN, session=tg), sm, TOKEN)))
    await client.start_server()

    async def call(uid, method, path, **kw):
        resp = await client.request(method, path, headers={"X-Init-Data": init_data(uid)}, **kw)
        return resp.status, await resp.json()

    async def step(uid, text):
        return await call(uid, "POST", "/api/current/step", data=FormData({"text": text}))

    try:
        for u in (ADMIN, MAN, MAN2, WORKER, WORKER2):
            await call(u, "GET", "/api/me")
        for m in (MAN, MAN2):
            await call(ADMIN, "POST", "/api/staff/role", json={"user": str(m), "role": "manager"})
        st, r = await call(MAN, "POST", "/api/staff/tasks", json={
            "title": "Регистрация и отзыв", "category": "Отзывы", "price": "120", "status": "active", "min_seconds": 0,
            "per_user_limit": 1, "steps": [
                {"title": "Зарегистрироваться", "instruction": "Создай аккаунт", "proof": "text", "gate": True},
                {"title": "Оставить отзыв", "instruction": "Напиши отзыв", "proof": "text", "gate": False},
                {"title": "Скрин отзыва", "instruction": "Пришли ссылку", "proof": "text", "gate": True}]})  # у последнего не бывает
        assert st == 200, r
        tid = r["task"]["id"]
        async with sm() as s:
            gates = [x.gate for x in (await s.execute(select(TaskStep).where(TaskStep.task_id == tid)
                                                      .order_by(TaskStep.position))).scalars()]
        assert gates == [True, False, False]
        _, t = await call(MAN, "GET", f"/api/staff/tasks/{tid}")
        assert [x["gate"] for x in (t.get("task") or t)["steps"]] == [True, False, False]

        # ---- этап 1 сдан → ждёт проверки, следующий закрыт, менеджеру ушёл этап с кнопками
        await call(WORKER, "POST", f"/api/tasks/{tid}/start", json={})
        st, r = await step(WORKER, "Логин worker540")
        assert st == 200 and not r["finished"] and r["current"]["gate"]["step"] == 0
        msgs = [x for x in tg.texts_to(MAN) if "Проверь этап 1 из 3" in x]
        assert msgs and "Логин worker540" in msgs[-1] and "ID" in msgs[-1]
        assert "g:ok:" in str(tg.calls[-1].reply_markup)
        st, r = await step(WORKER, "Отзыв раньше времени")
        assert st == 400 and r["error"] == "step_check"
        # таймер стоит: даже через сутки задание не сгорает
        async with sm() as s:
            sub = (await s.execute(select(Submission).where(Submission.user_id == WORKER))).scalar_one()
            sub.started_at -= timedelta(days=1)
            await s.commit()
            _, expired = await S.expire_overdue(s)
            assert not expired
            await s.commit()
        sid = sub.id

        # ---- кто видит: свой менеджер и админ — да, чужой менеджер — нет
        _, g = await call(MAN, "GET", "/api/staff/gates")
        assert [x["id"] for x in g["gates"]] == [sid] and g["gates"][0]["step_title"] == "Зарегистрироваться"
        assert g["gates"][0]["worker"]["id"] == WORKER and g["gates"][0]["steps"][-1]["text"] == "Логин worker540"
        _, g2 = await call(MAN2, "GET", "/api/staff/gates")
        assert g2["gates"] == []
        st, _ = await call(MAN2, "POST", f"/api/staff/gates/{sid}", json={"action": "ok"})
        assert st == 403
        _, summ = await call(MAN, "GET", "/api/staff/summary")
        assert summ["gates"] == 1

        # ---- переделать: этап снова открыт, с комментарием; после повтора — снова на проверку
        st, _ = await call(MAN, "POST", f"/api/staff/gates/{sid}", json={"action": "redo", "note": "Нужен скрин профиля"})
        assert st == 200
        assert any("нужно переделать" in x and "Нужен скрин профиля" in x for x in tg.texts_to(WORKER))
        _, me = await call(WORKER, "GET", "/api/me")
        assert me["current"]["step_index"] == 0 and me["current"]["gate"] is None
        assert me["current"]["gate_note"] == "Нужен скрин профиля" and me["current"]["seconds_left"] > 0
        st, r = await step(WORKER, "Логин worker540, профиль заполнен")
        assert r["current"]["gate"]["step"] == 0
        st, _ = await call(MAN, "POST", f"/api/staff/gates/{sid}", json={"action": "redo", "note": "x"})  # ещё раз можно
        st, r = await step(WORKER, "Логин worker540, профиль заполнен и подтверждён")
        # ---- пустить дальше: открыт этап 2, без этапа проверки дальше всё как обычно
        st, _ = await call(MAN, "POST", f"/api/staff/gates/{sid}", json={"action": "ok"})
        assert st == 200
        st, _ = await call(MAN, "POST", f"/api/staff/gates/{sid}", json={"action": "ok"})
        assert st == 409  # уже решено
        assert any("проверен — открыт следующий" in x for x in tg.texts_to(WORKER))
        _, me = await call(WORKER, "GET", "/api/me")
        assert me["current"]["step_index"] == 1 and me["current"]["gate"] is None and not me["current"]["gate_note"]
        st, r = await step(WORKER, "Отличный сервис, всё быстро")
        assert st == 200 and not r["finished"] and r["current"]["gate"] is None  # этап 2 без проверки
        st, r = await step(WORKER, "https://example.com/review/1")
        assert st == 200 and r["finished"]
        async with sm() as s:
            steps = await S.submission_steps(s, sid)
            assert [x.position for x in steps] == [0, 1, 2] and steps[0].proof_text.endswith("подтверждён")

        # ---- отклонить задание прямо на этапе: обычный отказ с причиной
        st, r = await call(MAN, "POST", "/api/staff/tasks", json={
            "title": "Вторая регистрация", "category": "Отзывы", "price": "80", "status": "active", "min_seconds": 0,
            "steps": [{"title": "Регистрация", "proof": "text", "gate": True}, {"title": "Отзыв", "proof": "text"}]})
        t2 = r["task"]["id"]
        await call(WORKER2, "POST", f"/api/tasks/{t2}/start", json={})
        await step(WORKER2, "Зарегистрировался")
        _, g = await call(ADMIN, "GET", "/api/staff/gates")  # админ видит этапы и по заданиям менеджеров
        sid2 = next(x["id"] for x in g["gates"] if x["task"]["id"] == t2)
        st, _ = await call(ADMIN, "POST", f"/api/staff/gates/{sid2}", json={"action": "reject", "note": "Фейковый аккаунт"})
        assert st == 200
        async with sm() as s:
            sub2 = await s.get(Submission, sid2)
            assert sub2.status == "rejected" and sub2.reject_reason == "Фейковый аккаунт" and sub2.gate_step is None
        _, me = await call(WORKER2, "GET", "/api/me")
        assert me["current"] is None

        # ---- устал ждать: отказ без штрафа (не считается отказом)
        st, r = await call(MAN, "POST", "/api/staff/tasks", json={
            "title": "Третья", "category": "Опросы", "price": "30", "status": "active", "min_seconds": 0,
            "steps": [{"title": "А", "proof": "text", "gate": True}, {"title": "Б", "proof": "text"}]})
        t3 = r["task"]["id"]
        await call(WORKER2, "POST", f"/api/tasks/{t3}/start", json={})
        await step(WORKER2, "Готово первое")
        _, before = await call(WORKER2, "GET", "/api/me")
        st, r = await call(WORKER2, "POST", "/api/current/cancel")
        assert st == 200 and not r.get("blocked_until")
        _, after = await call(WORKER2, "GET", "/api/me")
        assert after["refuse"] == before["refuse"]
    finally:
        await client.close()
        await engine.dispose()
