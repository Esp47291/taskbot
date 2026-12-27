"""API Mini App: подпись initData, задание из нескольких этапов, переписка, модерация, рейтинг, права."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
from decimal import Decimal
from urllib.parse import urlencode

import pytest
from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer

os.environ.setdefault("BOT_TOKEN", "123456:TEST")
from aiogram import Bot  # noqa: E402

from bot.config import settings  # noqa: E402
from bot.db import Submission, User, make_sessionmaker  # noqa: E402
from bot.webapp import create_app  # noqa: E402
from conftest import fresh_engine  # noqa: E402
from test_flow import FakeSession  # noqa: E402

TOKEN = "123456:TEST"
ADMIN, MANAGER, OTHER, WORKER = 1, 300, 301, 500


def init_data(uid: int, token: str = TOKEN, age: int = 0, start: str | None = None) -> str:
    fields = {
        "auth_date": str(int(time.time()) - age),
        "query_id": "AAA",
        "user": json.dumps({"id": uid, "first_name": f"User{uid}", "username": f"u{uid}"}, separators=(",", ":")),
    }
    if start:
        fields["start_param"] = start
    check = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


@pytest.fixture
async def env():
    settings.ADMIN_IDS = str(ADMIN)
    engine = await fresh_engine()
    sm = make_sessionmaker(engine)
    tg = FakeSession()
    bot = Bot(TOKEN, session=tg)
    client = TestClient(TestServer(create_app(bot, sm, TOKEN)))
    await client.start_server()

    async def call(uid, method, path, **kw):
        headers = {"X-Init-Data": init_data(uid)}
        resp = await client.request(method, path, headers=headers, **kw)
        return resp.status, (await resp.json() if resp.content_type == "application/json" else await resp.read())

    yield call, tg, sm, client
    await client.close()
    await engine.dispose()


async def test_auth(env):
    call, tg, sm, client = env
    r = await client.get("/api/me", headers={"X-Init-Data": init_data(WORKER, token="999:WRONG")})
    assert r.status == 401
    r = await client.get("/api/me", headers={"X-Init-Data": init_data(WORKER, age=3 * 86400)})
    assert r.status == 401
    r = await client.get("/api/me")
    assert r.status == 401
    st, me = await call(WORKER, "GET", "/api/me")
    assert st == 200 and me["user"]["id"] == WORKER and not me["is_staff"]
    st, _ = await call(WORKER, "GET", "/api/staff/summary")
    assert st == 403
    r = await client.get("/")
    assert r.status == 200 and "taskbot" in await r.text()


async def test_manager_multistep_flow(env):
    call, tg, sm, client = env
    for uid in (ADMIN, MANAGER, OTHER, WORKER):
        await call(uid, "GET", "/api/me")
    # админ назначает менеджеров
    st, _ = await call(MANAGER, "POST", "/api/staff/role", json={"user": "u301", "role": "manager"})
    assert st == 403
    for u in ("u300", str(OTHER)):
        st, r = await call(ADMIN, "POST", "/api/staff/role", json={"user": u, "role": "manager"})
        assert st == 200 and r["user"]["role"] == "manager"

    # менеджер создаёт задание из 3 этапов
    task = {"title": "Оценить лендинг", "category": "UX-тесты", "description": "Посмотри лендинг", "price": "150",
            "duration_min": 15, "min_seconds": 0, "status": "active",
            "steps": [{"title": "Открыть сайт", "instruction": "https://example.com", "proof": "photo"},
                      {"title": "Ответить на вопросы", "instruction": "Что непонятно?", "proof": "text"},
                      {"title": "Закрыть вкладку", "instruction": "", "proof": "none"}]}
    st, r = await call(MANAGER, "POST", "/api/staff/tasks", json={**task, "steps": []})
    assert st == 400
    st, r = await call(MANAGER, "POST", "/api/staff/tasks", json=task)
    assert st == 200 and len(r["task"]["steps"]) == 3
    tid = r["task"]["id"]
    # другой менеджер не видит и не правит чужое задание
    st, r = await call(OTHER, "GET", "/api/staff/tasks")
    assert r["tasks"] == []
    st, _ = await call(OTHER, "POST", f"/api/staff/tasks/{tid}", json={"price": "1"})
    assert st == 403
    # админ видит все
    st, r = await call(ADMIN, "GET", "/api/staff/tasks")
    assert [t["id"] for t in r["tasks"]] == [tid]
    assert r["fee"] == {"percent": 12.0, "min": 15.0}  # мастер показывает менеджеру итог с комиссией

    # исполнитель видит карточку: цена, этапы, менеджер
    st, r = await call(WORKER, "GET", "/api/tasks")
    t = r["categories"][0]["tasks"][0]
    assert t["steps_count"] == 3 and t["price"] == 150 and t["owner"]["name"] == "User300"
    st, r = await call(WORKER, "GET", f"/api/tasks/{tid}")
    # до взятия — только какие отчёты нужны, без названий и инструкций этапов
    assert r["task"]["proofs"] == ["photo", "text", "none"] and "steps" not in r["task"]
    assert "example.com" not in str(r) and "Открыть сайт" not in str(r)

    st, r = await call(WORKER, "POST", f"/api/tasks/{tid}/start")
    assert st == 200 and r["current"]["step_index"] == 0
    assert r["current"]["task"]["steps"][0]["instruction"] == "https://example.com"  # после взятия — всё видно
    # этап 1 требует скриншот
    st, r = await call(WORKER, "POST", "/api/current/step", data=FormData({"text": "без фото"}))
    assert st == 400 and r["error"] == "wrong_type"
    fd = FormData(); fd.add_field("file", b"\x89PNG fake", filename="s.png", content_type="image/png")
    st, r = await call(WORKER, "POST", "/api/current/step", data=fd)
    assert st == 200 and not r["finished"] and r["current"]["step_index"] == 1
    st, r = await call(WORKER, "POST", "/api/current/step", data=FormData({"text": "Непонятна цена"}))
    assert st == 200 and not r["finished"], r
    st, r = await call(WORKER, "POST", "/api/current/step", data=FormData({"x": ""}))
    assert st == 200 and r["finished"]
    # отчёт ушёл менеджеру-владельцу
    assert any(getattr(m, "chat_id", None) == MANAGER and "Новый отчёт" in (getattr(m, "caption", "") or getattr(m, "text", "") or "") for m in tg.calls)

    # переписка: исполнитель пишет, менеджер отвечает, чужой менеджер не видит
    st, _ = await call(WORKER, "POST", f"/api/thread/{tid}/{WORKER}", json={"text": "Когда проверите?"})
    assert st == 200
    assert any(getattr(m, "chat_id", None) == MANAGER and "Когда проверите?" in (getattr(m, "text", "") or "") for m in tg.calls)
    st, _ = await call(OTHER, "GET", f"/api/thread/{tid}/{WORKER}")
    assert st == 403
    st, r = await call(MANAGER, "GET", "/api/threads?as=staff")
    assert r["threads"][0]["unread"] == 1
    st, r = await call(MANAGER, "GET", f"/api/thread/{tid}/{WORKER}")
    assert r["side"] == "staff" and len(r["messages"]) == 1
    st, _ = await call(MANAGER, "POST", f"/api/thread/{tid}/{WORKER}", json={"text": "Сегодня"})
    assert any(getattr(m, "chat_id", None) == WORKER and "Сегодня" in (getattr(m, "text", "") or "") for m in tg.calls)
    st, me = await call(WORKER, "GET", "/api/me")
    assert me["unread"] == 1

    # модерация: видит владелец, чужой не может принять
    st, r = await call(MANAGER, "GET", "/api/staff/reviews")
    rv = r["reviews"][0]
    assert [s["has_photo"] for s in rv["steps"]] == [True, False, False] and rv["steps"][1]["text"] == "Непонятна цена"
    st, _ = await call(OTHER, "POST", f"/api/staff/reviews/{rv['id']}/approve")
    assert st == 403
    st, _ = await call(MANAGER, "POST", f"/api/staff/reviews/{rv['id']}/approve")
    assert st == 200
    st, r = await call(MANAGER, "POST", f"/api/staff/reviews/{rv['id']}/approve")
    assert st == 409
    async with sm() as s:
        assert (await s.get(User, WORKER)).balance == Decimal("150.00")
        assert (await s.get(Submission, rv["id"])).status == "approved"

    # рейтинг менеджера
    st, r = await call(WORKER, "GET", "/api/history?kind=tasks")
    assert r["items"][0]["can_rate"]
    st, _ = await call(WORKER, "POST", "/api/rate", json={"sub_id": rv["id"], "stars": 5})
    assert st == 200
    st, _ = await call(WORKER, "POST", "/api/rate", json={"sub_id": rv["id"], "stars": 1})
    assert st == 400
    await call(ADMIN, "POST", f"/api/staff/ratings/{rv['id']}/approve")  # в рейтинг — после проверки админом
    st, r = await call(ADMIN, "GET", "/api/staff/managers")
    m = next(x for x in r["managers"] if x["id"] == MANAGER)
    assert m["rating"] == 5.0 and m["approved"] == 1 and m["paid"] == 150 and m["approve_rate"] == 100
    st, _ = await call(MANAGER, "GET", "/api/staff/managers")
    assert st == 403
    st, r = await call(WORKER, "GET", "/api/tasks")
    assert r["categories"] == []  # repeat_hours=0: второй раз не выдаётся

    # вывод
    st, r = await call(WORKER, "POST", "/api/withdraw", json={"amount": "100"})
    assert st == 400 and r["error"] == "no_details"
    await call(WORKER, "POST", "/api/details", json={"details": "СБП +7 900 000-00-00"})
    st, r = await call(WORKER, "POST", "/api/withdraw", json={"amount": "100"})
    assert st == 200 and r["balance"] == 50

    # фото этапа отдаётся только владельцу задания
    step_id = rv["steps"][0]["id"]
    st, _ = await call(OTHER, "GET", f"/api/staff/photo/{step_id}")
    assert st == 403


async def test_edit_steps_and_status(env):
    call, tg, sm, client = env
    await call(ADMIN, "GET", "/api/me")
    st, r = await call(ADMIN, "POST", "/api/staff/tasks", json={
        "title": "Опрос", "category": "Опросы", "price": "40", "steps": [{"title": "Ответить", "proof": "text"}]})
    tid = r["task"]["id"]
    assert r["task"]["status"] == "draft"
    await call(WORKER, "GET", "/api/me")
    st, r = await call(WORKER, "GET", "/api/tasks")
    assert r["categories"] == []  # черновик не виден
    st, r = await call(ADMIN, "POST", f"/api/staff/tasks/{tid}", json={
        "status": "active", "steps": [{"title": "А", "proof": "none"}, {"title": "Б", "proof": "any"}]})
    assert st == 200 and [s["title"] for s in r["task"]["steps"]] == ["А", "Б"]
    st, r = await call(WORKER, "GET", "/api/tasks")
    assert r["categories"][0]["tasks"][0]["steps_count"] == 2
    st, r = await call(ADMIN, "POST", f"/api/staff/tasks/{tid}", json={"price": "-5"})
    assert st == 400


async def test_chat_sides_support_templates_admin(env):
    call, tg, sm, client = env
    for uid in (ADMIN, MANAGER, WORKER):
        await call(uid, "GET", "/api/me")
    await call(ADMIN, "POST", "/api/staff/users/300/role", json={"role": "manager"})
    st, r = await call(MANAGER, "GET", "/api/me")
    assert r["is_staff"] and not r["is_admin"]

    # шаблоны: встроенных нет — только те, что сделали люди
    st, r = await call(MANAGER, "GET", "/api/staff/templates")
    assert st == 200 and r["templates"] == []
    st, r = await call(MANAGER, "POST", "/api/staff/templates", json={"name": "Мой опрос", "data": {"title": "Опрос", "price": "50", "steps": [{"title": "А", "proof": "text"}]}})
    assert st == 200
    st, r = await call(MANAGER, "GET", "/api/staff/templates")
    mine = next(t for t in r["templates"] if t["name"] == "Мой опрос")
    assert mine["mine"] and mine["data"]["price"] == "50"
    st, _ = await call(ADMIN, "POST", f"/api/staff/templates/{mine['id']}/delete")
    assert st == 403  # чужой личный шаблон админ не удаляет

    # задание только для девушек, 2 раза на человека
    st, r = await call(MANAGER, "POST", "/api/staff/tasks", json={
        "title": "Оценить платья", "category": "Мода", "price": "130", "status": "active", "min_seconds": 0,
        "gender": "female", "per_user_limit": 2, "steps": [{"title": "Оценить", "proof": "text"}]})
    tid = r["task"]["id"]
    assert r["task"]["gender"] == "female" and r["task"]["per_user_limit"] == 2
    st, r = await call(WORKER, "GET", "/api/tasks")
    assert r["categories"] == []
    st, me = await call(WORKER, "GET", "/api/me")
    assert me["gender"] is None and me["gender_hidden"] == 1
    await call(WORKER, "POST", "/api/profile", json={"gender": "female"})
    st, r = await call(WORKER, "GET", "/api/tasks")
    assert r["categories"][0]["tasks"][0]["gender"] == "female"

    # чат: стороны и ники
    await call(WORKER, "POST", f"/api/thread/{tid}/{WORKER}", json={"text": "Вопрос"})
    await call(MANAGER, "POST", f"/api/thread/{tid}/{WORKER}", json={"text": "Ответ"})
    st, r = await call(WORKER, "GET", f"/api/thread/{tid}/{WORKER}")
    assert [m["mine"] for m in r["messages"]] == [True, False]
    assert r["messages"][1]["sender"]["username"] == "u300" and r["peer"]["role"] == "менеджер"
    st, r = await call(MANAGER, "GET", f"/api/thread/{tid}/{WORKER}")
    assert [m["mine"] for m in r["messages"]] == [False, True] and r["peer"]["username"] == "u500"
    # админ тестирует сам: он и исполнитель, и менеджер своего задания
    st, r = await call(ADMIN, "POST", "/api/staff/tasks", json={"title": "Тест", "category": "Т", "price": "10", "status": "active",
                                                                "min_seconds": 0, "per_user_limit": 0, "steps": [{"title": "А", "proof": "none"}]})
    t2 = r["task"]["id"]
    await call(ADMIN, "POST", f"/api/thread/{t2}/{ADMIN}", json={"text": "я исполнитель"})
    await call(ADMIN, "POST", f"/api/thread/{t2}/{ADMIN}?as=staff", json={"text": "я менеджер"})
    st, r = await call(ADMIN, "GET", f"/api/thread/{t2}/{ADMIN}")
    assert [m["mine"] for m in r["messages"]] == [True, False]
    st, r = await call(ADMIN, "GET", f"/api/thread/{t2}/{ADMIN}?as=staff")
    assert [m["mine"] for m in r["messages"]] == [False, True]

    # поддержка: жалоба на менеджера, ответ админа
    st, r = await call(WORKER, "POST", "/api/support", json={"category": "manager", "task_id": tid, "text": "Не проверяет отчёт"})
    tk = r["ticket"]
    assert st == 200 and tk["target"]["id"] == MANAGER and tk["task"]["id"] == tid
    assert any(getattr(m, "chat_id", None) == ADMIN and "Жалоба на менеджера" in (getattr(m, "text", "") or "") for m in tg.calls)
    st, _ = await call(MANAGER, "GET", "/api/staff/support")
    assert st == 403
    st, r = await call(ADMIN, "GET", "/api/staff/support")
    assert r["tickets"][0]["id"] == tk["id"]
    await call(ADMIN, "POST", f"/api/staff/support/{tk['id']}", json={"text": "Разберёмся сегодня"})
    st, r = await call(WORKER, "GET", "/api/support")
    assert r["tickets"][0]["status"] == "answered" and r["tickets"][0]["messages"][-1]["from_admin"]
    st, r = await call(ADMIN, "GET", "/api/staff/managers")
    assert next(m for m in r["managers"] if m["id"] == MANAGER)["complaints"] == 1

    # админка: пользователи, баланс, бан, настройки, выводы, комиссия
    st, r = await call(ADMIN, "GET", "/api/staff/users?q=u500")
    assert r["users"][0]["id"] == WORKER
    st, r = await call(ADMIN, "POST", f"/api/staff/users/{WORKER}/balance", json={"amount": "200", "comment": "тест"})
    assert r["user"]["balance"] == 200
    st, r = await call(ADMIN, "POST", "/api/staff/settings", json={"min_withdraw": "50", "fee_percent": "10"})
    assert next(x for x in r["settings"] if x["key"] == "min_withdraw")["value"] == "50"
    st, _ = await call(ADMIN, "POST", "/api/staff/settings", json={"fee_percent": "150"})
    assert st == 400
    await call(WORKER, "POST", "/api/details", json={"details": "СБП +7 900"})
    st, r = await call(WORKER, "POST", "/api/withdraw", json={"amount": "60", "method": "crypto"})
    assert st == 400 and r["error"] == "method_soon"
    st, r = await call(WORKER, "POST", "/api/withdraw", json={"amount": "60", "method": "card"})
    assert st == 200
    st, r = await call(ADMIN, "GET", "/api/staff/withdrawals")
    wid = r["withdrawals"][0]["id"]
    st, _ = await call(ADMIN, "POST", f"/api/staff/withdrawals/{wid}/paid")
    assert st == 200
    st, _ = await call(ADMIN, "POST", f"/api/staff/withdrawals/{wid}/paid")
    assert st == 409
    st, r = await call(ADMIN, "GET", "/api/staff/finance")
    assert st == 200 and r["fee_percent"] == 10
    st, r = await call(ADMIN, "POST", f"/api/staff/users/{WORKER}/ban", json={"banned": True})
    st, r = await call(WORKER, "GET", "/api/me")
    assert st == 403
    st, _ = await call(MANAGER, "GET", "/api/staff/users")
    assert st == 403


async def test_welcome_bonus_api(env):
    call, tg, sm, client = env
    from bot import services as S
    async with sm() as s:
        await S.set_setting(s, "welcome_bonus", "20")
        await s.commit()
    st, me = await call(777, "GET", "/api/me")
    assert me["balance"] == 20 and me["locked_bonus"] == 20
    st, me = await call(777, "GET", "/api/me")
    assert me["balance"] == 20  # второй вход не начисляет


async def test_staff_title_only_for_staff(env):
    """«Название для себя»: менеджер видит его в панели, поиске и сообщении о новом отчёте; исполнитель — никогда."""
    call, tg, sm, client = env
    for uid in (ADMIN, WORKER):
        await call(uid, "GET", "/api/me")
    st, r = await call(ADMIN, "POST", "/api/staff/tasks", json={
        "title": "Отзыв о кофейне", "staff_title": "  Зерно — от Стёпы  ", "category": "Отзывы", "price": "100", "status": "active",
        "min_seconds": 0, "steps": [{"title": "Написать отзыв", "proof": "text"}]})
    assert st == 200 and r["task"]["staff_title"] == "Зерно — от Стёпы" and r["task"]["title"] == "Отзыв о кофейне"
    tid = r["task"]["id"]
    st, r = await call(WORKER, "GET", "/api/tasks")
    assert r["categories"][0]["tasks"][0]["title"] == "Отзыв о кофейне" and "Стёпы" not in json.dumps(r, ensure_ascii=False)
    st, r = await call(WORKER, "GET", f"/api/tasks/{tid}")
    assert "Стёпы" not in json.dumps(r, ensure_ascii=False)
    st, r = await call(ADMIN, "GET", "/api/staff/search?q=Стёпы")
    assert [t["id"] for t in r["tasks"]] == [tid] and r["tasks"][0]["staff_title"] == "Зерно — от Стёпы"
    # отчёт: в сообщении менеджеру и в списке отчётов — название для себя
    await call(WORKER, "POST", f"/api/tasks/{tid}/start")
    st, r = await call(WORKER, "POST", "/api/current/step", data=FormData({"text": "Готово, отзыв опубликован"}))
    assert st == 200 and r["finished"]
    assert any("Новый отчёт" in t and "Зерно — от Стёпы" in t for t in tg.texts_to(ADMIN))
    st, r = await call(ADMIN, "GET", f"/api/staff/tasks/{tid}/reports")
    assert r["task"]["title"] == "Зерно — от Стёпы" and r["reports"][0]["task"]["title"] == "Зерно — от Стёпы"
    st, r = await call(WORKER, "GET", "/api/current")
    assert "Стёпы" not in json.dumps(r, ensure_ascii=False)
    # стёрли — в панели снова обычное название
    st, r = await call(ADMIN, "POST", f"/api/staff/tasks/{tid}", json={"staff_title": "   "})
    assert st == 200 and r["task"]["staff_title"] == ""
    st, r = await call(ADMIN, "GET", f"/api/staff/tasks/{tid}/reports")
    assert r["task"]["title"] == "Отзыв о кофейне"
