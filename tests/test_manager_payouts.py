"""Выводы: менеджер сам платит на карту за свои задания, звёзды/крипту — админ, а менеджер скидывает ему; досье."""
from __future__ import annotations

import os
from datetime import timedelta

from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer

os.environ.setdefault("BOT_TOKEN", "123456:TEST")
from aiogram import Bot  # noqa: E402

from bot import scheduler as SCH  # noqa: E402
from bot import webapp as W  # noqa: E402
from bot.config import settings  # noqa: E402
from bot.db import PayoutPart, Withdrawal, make_sessionmaker, utcnow  # noqa: E402
from conftest import fresh_engine  # noqa: E402
from test_flow import FakeSession  # noqa: E402
from test_webapp import TOKEN, init_data  # noqa: E402

ADMIN, MAN1, MAN2, WORKER = 1, 310, 311, 520


async def test_manager_payouts():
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

    async def earn(owner, title, price):
        st, r = await call(owner, "POST", "/api/staff/tasks", json={
            "title": title, "category": "Опросы", "price": str(price), "status": "active", "min_seconds": 0,
            "steps": [{"title": "Ответ", "instruction": "Ответь", "proof": "text"}]})
        assert st == 200, r
        tid = r["task"]["id"]
        assert (await call(WORKER, "POST", f"/api/tasks/{tid}/start", json={}))[0] == 200
        st, r = await call(WORKER, "POST", "/api/current/step", data=FormData({"text": "Ответ на опрос, всё понятно"}))
        assert st == 200 and r["finished"]
        _, r = await call(owner, "GET", "/api/staff/reviews?status=submitted&view=all")
        sid = [x for x in r["reviews"] if x["task"]["id"] == tid][0]["id"]
        assert (await call(owner, "POST", f"/api/staff/reviews/{sid}/approve"))[0] == 200

    async def wd(amount, method="card"):
        st, r = await call(WORKER, "POST", "/api/withdraw", json={"amount": str(amount), "method": method, "target": "worker_520"})
        assert st == 200, r
        _, r = await call(ADMIN, "GET", "/api/staff/withdrawals?status=pending")
        return r["withdrawals"][0]

    texts = lambda uid: tg.texts_to(uid)  # noqa: E731

    try:
        for u in (ADMIN, MAN1, MAN2, WORKER):
            await call(u, "GET", "/api/me")
        for m in (MAN1, MAN2):
            await call(ADMIN, "POST", "/api/staff/role", json={"user": str(m), "role": "manager"})
        await call(ADMIN, "POST", "/api/staff/settings", json={"welcome_bonus": "0", "min_withdraw": "50"})
        await call(WORKER, "POST", "/api/details", json={"details": "Т-Банк 2200 0000 0000 0000"})
        await earn(ADMIN, "Опрос сервиса", 50)
        await earn(MAN1, "Опрос магазина", 100)
        await earn(MAN2, "Опрос кафе", 70)

        # ---- вывод на карту 200: МАН1 — 100, МАН2 — 70, админ — 30
        w = await wd(200)
        parts = {(p["payer"]["id"] if p["payer"] else None): p for p in w["parts"]}
        assert {k: p["amount"] for k, p in parts.items()} == {MAN1: 100, MAN2: 70, None: 30}
        assert parts[MAN1]["due"] and parts[None]["due"] is None
        assert any("Выплата исполнителю" in t and "2200 0000" in t and "100" in t for t in texts(MAN1))
        admin_msg = [t for t in texts(ADMIN) if "Заявка на вывод" in t][-1]
        assert "Твоя часть: <b>30" in admin_msg and "переводят менеджеры" in admin_msg

        _, r = await call(MAN1, "GET", "/api/staff/payouts")
        assert [x["amount"] for x in r["to_pay"]] == [100] and r["to_pay"][0]["worker"]["id"] == WORKER and r["days"] == 3
        st, _ = await call(MAN2, "POST", f"/api/staff/payouts/{parts[MAN1]['id']}/paid")
        assert st == 403
        st, r = await call(MAN1, "POST", f"/api/staff/payouts/{parts[MAN1]['id']}/paid")
        assert st == 200 and r["status"] == "paid" and not r["done"]
        assert any("Часть вывода" in t and "100" in t for t in texts(WORKER))
        st, _ = await call(MAN1, "POST", f"/api/staff/payouts/{parts[MAN1]['id']}/paid")
        assert st == 409
        # менеджер уже перевёл — отклонить заявку целиком нельзя
        st, r = await call(ADMIN, "POST", f"/api/staff/withdrawals/{w['id']}/reject")
        assert st == 409 and r["error"] == "part_paid"

        # ---- досье: админ видит всё, менеджер — только свои задания
        _, d = await call(ADMIN, "GET", f"/api/staff/withdrawals/{w['id']}/dossier")
        assert {s["name"]: s["amount"] for s in d["sources"]} == {
            f"Задания менеджера User{MAN1}": 100, f"Задания менеджера User{MAN2}": 70, "Твои задания": 50}
        rewards = [x for x in d["items"] if x["kind"] == "task_reward"]
        assert {x["task"]["title"] for x in rewards} == {"Опрос сервиса", "Опрос магазина", "Опрос кафе"}
        shop = [x for x in rewards if x["task"]["title"] == "Опрос магазина"][0]
        assert shop["task"]["manager"] == f"User{MAN1}" and shop["submission"]["reviewer"] == f"User{MAN1}"
        assert any(x["kind"] == "withdraw" and x["amount"] == -200 for x in d["items"])
        assert d["worker"]["id"] == WORKER and not d["only_mine"]
        _, d = await call(MAN1, "GET", f"/api/staff/withdrawals/{w['id']}/dossier")
        assert d["only_mine"] and [x["task"]["title"] for x in d["items"]] == ["Опрос магазина"]

        # ---- админ платит за МАН2 → долг МАН2 админу; своя часть → заявка закрыта
        st, r = await call(ADMIN, "POST", f"/api/staff/payouts/{parts[MAN2]['id']}/paid")
        assert st == 200 and r["status"] == "owed" and not r["done"]
        assert any("Скинь" in t and "70" in t for t in texts(MAN2))
        st, r = await call(ADMIN, "POST", f"/api/staff/payouts/{parts[None]['id']}/paid")
        assert r["done"]
        assert "выплачена" in texts(WORKER)[-1]
        async with sm() as s:
            assert (await s.get(Withdrawal, w["id"])).status == "paid"
        _, r = await call(ADMIN, "GET", "/api/staff/payouts")
        assert [(d["manager"]["id"], d["total"]) for d in r["debts"]] == [(MAN2, 70)]
        _, r = await call(MAN2, "GET", "/api/staff/payouts")
        assert [x["amount"] for x in r["owed"]] == [70] and not r["to_pay"]
        st, r = await call(ADMIN, "POST", "/api/staff/payouts/settle", json={"manager": MAN2})
        assert r["settled"] == 1 and r["amount"] == 70
        _, r = await call(ADMIN, "GET", "/api/staff/payouts")
        assert r["debts"] == []

        # ---- звёзды: всё платит админ, менеджеры потом скидывают ему
        await earn(MAN1, "Опрос аптеки", 60)
        w = await wd(80, "stars")  # 20 осталось с прошлого (50 + 100 + 70 − 200) + 60
        assert {(p["payer"]["id"] if p["payer"] else None): p["amount"] for p in w["parts"]} == {MAN1: 60, None: 20}
        assert not any("Выплата исполнителю #" + str(w["id"]) in t for t in texts(MAN1))
        assert "скинут тебе" in [t for t in texts(ADMIN) if "Заявка на вывод" in t][-1]
        st, _ = await call(ADMIN, "POST", f"/api/staff/withdrawals/{w['id']}/paid")
        assert st == 200
        assert any("звёздами" in t and "Скинь" in t and "60" in t for t in texts(MAN1))
        _, r = await call(ADMIN, "GET", "/api/staff/payouts")
        assert [(d["manager"]["id"], d["total"]) for d in r["debts"]] == [(MAN1, 60)]

        # ---- просрочка: менеджер не перевёл за 3 дня → напоминание ему и сигнал админу, один раз
        await earn(MAN2, "Опрос салона", 90)
        w = await wd(90)
        async with sm() as s:
            p = (await s.get(PayoutPart, w["parts"][0]["id"]))
            assert p.payer_id == MAN2
            p.due_at = utcnow() - timedelta(hours=1)
            await s.commit()
        n_admin = len(texts(ADMIN))
        await SCH.check_payouts(bot, sm)
        await SCH.check_payouts(bot, sm)
        late = [t for t in texts(ADMIN)[n_admin:] if "не выплатил в срок" in t]
        assert len(late) == 1 and "90" in late[0]
        assert any("Срок выплаты" in t for t in texts(MAN2))
        # отклонить можно, пока никто не платил — части отменяются, деньги возвращаются
        st, _ = await call(ADMIN, "POST", f"/api/staff/withdrawals/{w['id']}/reject")
        assert st == 200
        _, r = await call(MAN2, "GET", "/api/staff/payouts")
        assert not r["to_pay"]
        # следующий вывод снова отдаёт эти 90 менеджеру: отменённая часть не считается
        w = await wd(90)
        assert [(p["payer"]["id"], p["amount"]) for p in w["parts"]] == [(MAN2, 90)]
    finally:
        await client.close()
        await engine.dispose()
