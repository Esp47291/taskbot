"""Выводы звёздами и через CryptoBot, удаление заданий, общие шаблоны, выплаты в аналитике."""
from __future__ import annotations

import os
from decimal import Decimal

from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer

os.environ.setdefault("BOT_TOKEN", "123456:TEST")
from aiogram import Bot  # noqa: E402

from bot import cryptopay as CP  # noqa: E402
from bot.config import settings  # noqa: E402
from bot.db import Submission, Task, User, Withdrawal, make_sessionmaker  # noqa: E402
from bot.webapp import create_app  # noqa: E402
from conftest import fresh_engine  # noqa: E402
from test_flow import FakeSession  # noqa: E402
from test_webapp import TOKEN, init_data  # noqa: E402

ADMIN, MANAGER, W1, W2 = 1, 300, 501, 502


async def make_env():
    settings.ADMIN_IDS = str(ADMIN)
    engine = await fresh_engine()
    sm = make_sessionmaker(engine)
    tg = FakeSession()
    client = TestClient(TestServer(create_app(Bot(TOKEN, session=tg), sm, TOKEN)))
    await client.start_server()

    async def call(uid, method, path, **kw):
        resp = await client.request(method, path, headers={"X-Init-Data": init_data(uid)}, **kw)
        return resp.status, await resp.json()

    for u in (ADMIN, MANAGER, W1, W2):
        await call(u, "GET", "/api/me")
    await call(ADMIN, "POST", "/api/staff/role", json={"user": str(MANAGER), "role": "manager"})
    async with sm() as s:
        for u in (W1, W2):
            (await s.get(User, u)).balance = Decimal(1000)
        await s.commit()
    return engine, sm, tg, client, call


async def test_stars_and_cryptobot_payouts(monkeypatch):
    engine, sm, tg, client, call = await make_env()
    calls = []
    fail = {"code": None}

    async def fake_call(method, **params):
        calls.append((method, params))
        if method == "getExchangeRates":
            return [{"source": "TON", "target": "RUB", "rate": "300", "is_valid": True},
                    {"source": "USDT", "target": "RUB", "rate": "90", "is_valid": True}]
        if method == "getBalance":
            return [{"currency_code": "USDT", "available": "42.5", "onhold": "0"}]
        if method == "transfer":
            if fail["code"]:
                raise CP.CryptoPayError(fail["code"])
            return {"transfer_id": 77, "status": "completed", **params}
        raise AssertionError(method)

    monkeypatch.setattr(CP, "call", fake_call)
    CP._rates.clear()
    old_token = settings.CRYPTO_PAY_TOKEN
    try:
        # без ключа CryptoBot «скоро», звёзды включены
        settings.CRYPTO_PAY_TOKEN = ""
        st, me = await call(W1, "GET", "/api/me")
        live = {m["id"]: m["live"] for m in me["payout_methods"]}
        assert live == {"card": True, "stars": True, "crypto": False} and me["stars_rate"] == 1.6
        assert me["min_withdraw"] == 100 and all(m["min"] == 100 for m in me["payout_methods"])

        # своя минимальная сумма для звёзд и CryptoBot; 0 — как на карту
        st, _ = await call(ADMIN, "POST", "/api/staff/settings", json={"min_withdraw_stars": "400", "min_withdraw_crypto": "50"})
        assert st == 200
        st, me = await call(W1, "GET", "/api/me")
        mins = {m["id"]: m["min"] for m in me["payout_methods"]}
        assert mins == {"card": 100, "stars": 400, "crypto": 50} and me["min_withdraw"] == 100  # крипта ещё «скоро»
        st, r = await call(W1, "POST", "/api/withdraw", json={"amount": "300", "method": "stars", "target": "anna_501"})
        assert st == 400 and r["error"] == "too_small" and r["min"] == 400

        # звёзды: на свой @username или на указанный, количество по курсу
        st, r = await call(W1, "POST", "/api/withdraw", json={"amount": "500", "method": "stars", "target": "@ab"})
        assert st == 400 and r["error"] == "no_username"
        st, r = await call(W1, "POST", "/api/withdraw", json={"amount": "500", "method": "stars", "target": "anna_501"})
        assert st == 200, r
        st, r = await call(ADMIN, "GET", "/api/staff/withdrawals?status=pending")
        w = r["withdrawals"][0]
        assert w["details"] == "@anna_501" and w["payout_asset"] == "XTR" and w["payout_amount"] == 312  # 500 / 1,6
        st, _ = await call(ADMIN, "POST", f"/api/staff/withdrawals/{w['id']}/paid")
        assert any("312 звёзд" in t and "@anna_501" in t for t in tg.texts_to(W1))

        # CryptoBot: курс из API, перевод по кнопке, повтор не платит второй раз
        settings.CRYPTO_PAY_TOKEN = "test-token"
        st, me = await call(W2, "GET", "/api/me")
        assert {m["id"]: m["live"] for m in me["payout_methods"]}["crypto"] and me["crypto_rate"] == 90
        assert me["min_withdraw"] == 50  # теперь самый низкий порог — у CryptoBot
        st, r = await call(W2, "POST", "/api/withdraw", json={"amount": "500", "method": "crypto"})
        assert st == 200
        st, r = await call(ADMIN, "GET", "/api/staff/withdrawals?status=pending")
        w = r["withdrawals"][0]
        assert w["payout_amount"] == 5.55 and r["crypto_balance"] == 42.5 and w["crypto_ready"]
        fail["code"] = "USER_NOT_FOUND"
        st, r = await call(ADMIN, "POST", f"/api/staff/withdrawals/{w['id']}/cryptopay")
        assert st == 502 and "@CryptoBot" in r["hint"]
        assert any("открой @CryptoBot" in t for t in tg.texts_to(W2))
        fail["code"] = None
        st, r = await call(ADMIN, "POST", f"/api/staff/withdrawals/{w['id']}/cryptopay")
        assert st == 200 and r["coins"] == 5.55
        transfer = [p for m, p in calls if m == "transfer"][-1]
        assert transfer["user_id"] == W2 and transfer["asset"] == "USDT" and transfer["amount"] == "5.55"
        assert transfer["spend_id"] == f"taskbot-wd-{w['id']}"
        st, _ = await call(ADMIN, "POST", f"/api/staff/withdrawals/{w['id']}/cryptopay")
        assert st == 409
        async with sm() as s:
            row = await s.get(Withdrawal, w["id"])
            assert row.status == "paid" and row.payout_ref == "77" and row.payout_amount == Decimal("5.55")

        # аналитика: сколько выведено и чем
        st, r = await call(ADMIN, "GET", "/api/staff/analytics?period=7")
        pays = {p["method"]: p for p in r["overview"]["payouts"]}
        assert r["overview"]["payouts_total"] == 1000
        assert pays["stars"]["native"] == 312 and pays["stars"]["asset"] == "XTR" and pays["stars"]["rub"] == 500
        assert pays["crypto"]["native"] == 5.55 and pays["crypto"]["asset"] == "USDT"
    finally:
        settings.CRYPTO_PAY_TOKEN = old_token
        CP._rates.clear()
        await client.close()
        await engine.dispose()


async def test_delete_tasks_and_shared_templates():
    engine, sm, tg, client, call = await make_env()
    try:
        base = {"category": "Опросы", "price": "50", "min_seconds": 0, "status": "active", "per_user_limit": 1,
                "steps": [{"title": "Ответ", "instruction": "", "proof": "text"}]}
        _, r = await call(MANAGER, "POST", "/api/staff/tasks", json={**base, "title": "Пустое"})
        empty = r["task"]["id"]
        _, r = await call(MANAGER, "POST", "/api/staff/tasks", json={**base, "title": "С историей"})
        paid = r["task"]["id"]
        await call(W1, "POST", f"/api/tasks/{paid}/start")
        await call(W1, "POST", "/api/current/step", data=FormData({"text": "Ответ готов"}))

        st, r = await call(MANAGER, "POST", f"/api/staff/tasks/{paid}/delete")
        assert st == 409 and r["error"] == "task_has_pending" and r["count"] == 1
        _, r = await call(MANAGER, "GET", "/api/staff/reviews?status=submitted")
        await call(MANAGER, "POST", f"/api/staff/reviews/{r['reviews'][0]['id']}/approve")
        await call(W2, "POST", f"/api/tasks/{paid}/start")  # начатое — отменится при удалении

        st, r = await call(W1, "POST", f"/api/staff/tasks/{empty}/delete")
        assert st == 403
        st, r = await call(MANAGER, "POST", f"/api/staff/tasks/{empty}/delete")
        assert st == 200 and r["full"] is True
        st, r = await call(MANAGER, "POST", f"/api/staff/tasks/{paid}/delete")
        assert st == 200 and r["full"] is False and r["kept"] == 1
        st, _ = await call(MANAGER, "GET", f"/api/staff/tasks/{paid}")
        assert st == 404
        _, r = await call(MANAGER, "GET", "/api/staff/tasks")
        assert r["tasks"] == []
        async with sm() as s:
            assert await s.get(Task, empty) is None
            assert (await s.get(Task, paid)).status == "deleted"
            subs = (await s.execute(Submission.__table__.select().where(Submission.task_id == paid))).all()
            assert [x.status for x in subs] == ["approved"]  # история выплаты осталась, брошенная попытка — нет
            assert (await s.get(User, W1)).balance == Decimal(1050)

        # общие шаблоны: админ делится, менеджер пользуется, но не управляет
        st, r = await call(ADMIN, "POST", "/api/staff/templates", json={"name": "Опрос для всех", "data": base, "shared": True})
        shared_id = r["id"]
        st, r = await call(MANAGER, "POST", "/api/staff/templates", json={"name": "Мой", "data": base, "shared": True})
        mine_id = r["id"]
        _, r = await call(MANAGER, "GET", "/api/staff/templates")
        tpls = {t["id"]: t for t in r["templates"] if t["id"]}
        assert tpls[shared_id]["shared"] and not tpls[shared_id]["mine"]
        assert not tpls[mine_id]["shared"]  # менеджер не может сделать общим
        st, _ = await call(MANAGER, "POST", f"/api/staff/templates/{shared_id}/share", json={"shared": False})
        assert st == 403
        st, _ = await call(MANAGER, "POST", f"/api/staff/templates/{shared_id}/delete")
        assert st == 403
        _, r = await call(ADMIN, "POST", "/api/staff/templates", json={"name": "Черновик админа", "data": base})
        own = r["id"]
        st, r = await call(ADMIN, "POST", f"/api/staff/templates/{own}/share", json={"shared": True})
        assert st == 200 and r["shared"]
        _, r = await call(MANAGER, "GET", "/api/staff/templates")
        assert own in {t["id"] for t in r["templates"]}
        st, r = await call(ADMIN, "POST", f"/api/staff/templates/{own}/share", json={"shared": False})
        _, r = await call(MANAGER, "GET", "/api/staff/templates")
        assert own not in {t["id"] for t in r["templates"]}
    finally:
        await client.close()
        await engine.dispose()


async def test_archive_and_delete_with_autocheck():
    """Архив: исполнители не видят, отчёты проверить можно. Удаление не падает, если у брошенного отчёта осталась автопроверка."""
    from bot.db import ReviewCheck
    from bot.services import utcnow
    engine, sm, tg, client, call = await make_env()
    try:
        base = {"category": "Отзывы", "price": "50", "min_seconds": 0, "status": "active", "per_user_limit": 1,
                "ac_url": "https://yandex.ru/maps/org/kofe/555/", "ac_texts": ["Уютное место, капучино отличный, персонал вежливый"],
                "steps": [{"title": "Ответ", "instruction": "", "proof": "text"}]}
        _, r = await call(MANAGER, "POST", "/api/staff/tasks", json={**base, "title": "Отзыв"})
        tid = r["task"]["id"]
        await call(W1, "POST", f"/api/tasks/{tid}/start")
        await call(W1, "POST", "/api/current/step", data=FormData({"text": "Ответ готов"}))
        st, r = await call(MANAGER, "POST", f"/api/staff/tasks/{tid}", json={"status": "archived"})
        assert st == 200 and r["task"]["status"] == "archived" and r["task"]["view_status"] == "archived"
        st, _ = await call(W2, "POST", f"/api/tasks/{tid}/start")
        assert st >= 400
        _, r = await call(MANAGER, "GET", "/api/staff/reviews?status=submitted")
        rid = r["reviews"][0]["id"]
        # вернули на доработку, исполнитель бросил — автопроверка осталась в базе; раньше тут была «Ошибка сервера»
        st, _ = await call(MANAGER, "POST", f"/api/staff/reviews/{rid}/revise", json={"step": 0, "note": "Переделай"})
        assert st == 200
        async with sm() as s:
            (await s.get(Submission, rid)).status = "expired"
            assert (await s.execute(ReviewCheck.__table__.select())).all()
            await s.commit()
        st, r = await call(MANAGER, "POST", f"/api/staff/tasks/{tid}/delete")
        assert st == 200 and r["full"] is True, r
        async with sm() as s:
            assert not (await s.execute(ReviewCheck.__table__.select())).all() and await s.get(Task, tid) is None
    finally:
        await client.close()
        await engine.dispose()


async def test_reject_without_republishing():
    """Отказ «не публиковать»: место не возвращается в ленту, но вернуть его можно; без лимита — снимается задание."""
    engine, sm, tg, client, call = await make_env()
    try:
        base = {"category": "Опросы", "price": "50", "min_seconds": 0, "status": "active", "per_user_limit": 1,
                "steps": [{"title": "Ответ", "instruction": "", "proof": "text"}]}

        async def submit(tid):
            await call(W1, "POST", f"/api/tasks/{tid}/start")
            await call(W1, "POST", "/api/current/step", data=FormData({"text": "Ответ готов"}))
            _, r = await call(MANAGER, "GET", "/api/staff/reviews?status=submitted")
            return r["reviews"][0]

        async def left(tid):
            return (await call(MANAGER, "GET", f"/api/staff/tasks/{tid}"))[1]["task"]

        _, r = await call(MANAGER, "POST", "/api/staff/tasks", json={**base, "title": "Одно место", "total_limit": 1})
        tid = r["task"]["id"]
        rv = await submit(tid)
        assert rv["refill"] == "slot" and not rv["no_refill"]
        await call(MANAGER, "POST", f"/api/staff/reviews/{rv['id']}/reject", json={"reason": "Нет отзыва", "close": True})
        t = await left(tid)
        assert t["left"] == 0 and t["view_status"] == "done"
        assert (await call(W2, "POST", f"/api/tasks/{tid}/start"))[0] >= 400
        # передумал — место снова в ленте
        assert (await call(W2, "POST", f"/api/staff/reviews/{rv['id']}/slot", json={"closed": False}))[0] == 403
        st, r = await call(MANAGER, "POST", f"/api/staff/reviews/{rv['id']}/slot", json={"closed": False})
        assert st == 200 and (await left(tid))["left"] == 1
        assert (await call(W2, "POST", f"/api/tasks/{tid}/start"))[0] == 200

        # обычный отказ — как раньше: место возвращается
        _, r = await call(MANAGER, "POST", "/api/staff/tasks", json={**base, "title": "Обычное", "total_limit": 1})
        tid2 = r["task"]["id"]
        rv = await submit(tid2)
        await call(MANAGER, "POST", f"/api/staff/reviews/{rv['id']}/reject", json={"reason": "Нет"})
        assert (await left(tid2))["left"] == 1

        # без лимита закрывать нечего — снимается само задание
        _, r = await call(MANAGER, "POST", "/api/staff/tasks", json={**base, "title": "Без лимита"})
        tid3 = r["task"]["id"]
        rv = await submit(tid3)
        assert rv["refill"] == "open"
        assert (await call(MANAGER, "POST", f"/api/staff/reviews/{rv['id']}/slot", json={"closed": True}))[0] == 400
        await call(MANAGER, "POST", f"/api/staff/reviews/{rv['id']}/reject", json={"reason": "Нет", "close": True})
        assert (await left(tid3))["status"] == "draft"
    finally:
        await client.close()
        await engine.dispose()


async def test_delete_does_not_hang_on_busy_task():
    """Задание занято другим запросом: удаление отвечает «занято», а не висит; потом удаляется, повтор — «не найдено»."""
    import asyncio

    import pytest
    from sqlalchemy import select

    engine, sm, tg, client, call = await make_env()
    try:
        if engine.dialect.name != "postgresql":
            pytest.skip("блокировки строк есть только в PostgreSQL")
        _, r = await call(MANAGER, "POST", "/api/staff/tasks", json={
            "title": "Занято", "category": "Опросы", "price": "50", "min_seconds": 0, "status": "active",
            "steps": [{"title": "Ответ", "instruction": "", "proof": "text"}]})
        tid = r["task"]["id"]
        async with sm() as s:
            await s.execute(select(Task).where(Task.id == tid).with_for_update())
            st, r = await asyncio.wait_for(call(MANAGER, "POST", f"/api/staff/tasks/{tid}/delete"), 12)
            assert st == 409 and r["error"] == "busy"
        assert (await call(MANAGER, "POST", f"/api/staff/tasks/{tid}/delete"))[0] == 200
        assert (await call(MANAGER, "POST", f"/api/staff/tasks/{tid}/delete"))[0] == 404
    finally:
        await client.close()
        await engine.dispose()
