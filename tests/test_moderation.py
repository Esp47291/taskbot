"""Модерация по автопроверке: «Рекомендую отклонить» (дата отзыва не та или текст не найден), кнопка отклонения
одним нажатием, страницы списка отчётов, площадка шаблона. Сам бот по-прежнему ничего не принимает и не отклоняет."""
from __future__ import annotations

import json
import os
from datetime import date, timedelta
from decimal import Decimal

os.environ.setdefault("BOT_TOKEN", "123456:TEST")

from aiohttp.test_utils import TestClient, TestServer  # noqa: E402
from aiogram import Bot  # noqa: E402

from bot import reviewcheck as RC  # noqa: E402
from bot import services as S  # noqa: E402
from bot import webapp as W  # noqa: E402
from bot.config import settings  # noqa: E402
from bot.db import ReviewCheck, Submission, Task, TaskTemplate, User, make_sessionmaker  # noqa: E402
from conftest import fresh_engine  # noqa: E402
from test_agent import load_agent  # noqa: E402
from test_flow import ADMIN, WORKER, FakeSession, cb, env, msg  # noqa: E402,F401
from test_webapp import TOKEN, init_data  # noqa: E402

ORG = "https://yandex.ru/maps/org/kofeynya_zerno/167852790123/"


def _chk(sub, **kw) -> ReviewCheck:
    base = dict(submission_id=sub.id, url=ORG, platform="yandex", mode="text", text="т", due_at=sub.submitted_at,
                label="72h", result="found", checked_at=sub.submitted_at + timedelta(hours=72))
    base.update(kw)
    return ReviewCheck(**base)


def test_reject_why_rules():
    sub = Submission(id=5, task_id=1, user_id=2, reward=Decimal(1), status="submitted",
                     submitted_at=S.utcnow() - timedelta(days=5))
    assert RC.reject_why(_chk(sub, date_flag="ok"), sub) is None  # на месте, дата та же
    assert RC.reject_why(_chk(sub, date_flag=None), sub) is None  # дату не нашли — не повод
    why = RC.reject_why(_chk(sub, date_flag="before", review_date=date(2026, 12, 1)), sub)
    assert why.startswith("Дата отзыва на Яндекс Картах (01.12) не совпадает с днём сдачи отчёта") and "раньше" in why
    assert "позже" in RC.reject_why(_chk(sub, date_flag="after", platform="2gis"), sub)
    assert "в 2ГИС" in RC.reject_why(_chk(sub, date_flag="after", platform="2gis"), sub)
    # текст не найден: после первой проверки (72 ч) ещё ждём повтор, после повтора — рекомендуем
    assert RC.reject_why(_chk(sub, result="missing"), sub) is None
    why = RC.reject_why(_chk(sub, result="missing", label="retry"), sub, 70)
    assert why == "Отзыв не найден на Яндекс Картах: текст похож на выданный меньше чем на 70%"
    # «Проверить сейчас»: рано — ещё не повод, позже 72 ч + сутки — повод
    early = _chk(sub, result="missing", label="now", checked_at=sub.submitted_at + timedelta(hours=10))
    late = _chk(sub, result="missing", label="now", checked_at=sub.submitted_at + timedelta(hours=97))
    assert RC.reject_why(early, sub) is None and RC.reject_why(late, sub)
    # удержание, решённый отчёт, непроверенная проверка — не трогаем
    assert RC.reject_why(_chk(sub, date_flag="before", label="hold"), sub) is None
    assert RC.reject_why(_chk(sub, date_flag="before", checked_at=None), sub) is None
    sub.status = "approved"
    assert RC.reject_why(_chk(sub, date_flag="before"), sub) is None
    assert RC.reject_why(None, sub) is None


def test_agent_date_days_from_server():
    A = load_agent()
    one = lambda d: (d, d)  # noqa: E731
    done = date(2027, 1, 2)
    # бот прислал date_days=0: день в день, разница 1+ день — флаг
    assert A.date_flag(one(date(2027, 1, 2)), done, 0) == "ok"
    assert A.date_flag(one(date(2027, 1, 1)), done, 0) == "before"
    assert A.date_flag(one(date(2027, 1, 3)), done, 0) == "after"
    assert A.date_flag(one(date(2027, 1, 1)), done, 1) == "ok"
    # Google знает дату примерно («3 недели назад») — флаг, только если весь промежуток мимо
    assert A.date_flag((date(2026, 12, 20), date(2027, 1, 3)), done, 0) == "ok"
    # старый бот без date_days — прежний запас (день до, четыре после)
    assert A.date_flag(one(date(2027, 1, 1)), done) == "ok" and A.date_flag(one(date(2027, 1, 5)), done) == "ok"
    p = A.pick_match([{"i": 0, "score": 99, "date": "1 января"}, {"i": 1, "score": 90, "date": "2 января"}], done, date(2027, 1, 5), 0)
    assert p["i"] == 1 and p["flag"] == "ok"


async def _setup_sub(sm, flag="before", result="found", label="72h"):
    async with sm() as s:
        t = Task(title="Отзыв", category="Отзывы", description="", price=Decimal(90), status="active", created_by=ADMIN,
                 min_seconds=0, instruction="", proof_type="any", ac_url=ORG, ac_text="т" * 40)
        s.add(t)
        await s.flush()
        sub = Submission(task_id=t.id, user_id=WORKER, reward=Decimal(90), status="submitted",
                         submitted_at=S.utcnow() - timedelta(days=4))
        s.add(sub)
        await s.flush()
        s.add(_chk(sub, date_flag=flag, result=result, label=label, review_date=date(2026, 12, 1)))
        await s.commit()
        return sub.id


async def test_one_tap_reject_button(env):
    feed, tg, sm = env
    await feed(msg(ADMIN, "/start"))
    await feed(msg(WORKER, "/start"))
    sid = await _setup_sub(sm)
    await feed(cb(WORKER, f"m:ar:{sid}"))  # чужой кнопкой не отклонить
    async with sm() as s:
        assert (await s.get(Submission, sid)).status == "submitted"
    await feed(cb(ADMIN, f"m:ar:{sid}"))
    async with sm() as s:
        sub = await s.get(Submission, sid)
        assert sub.status == "rejected" and sub.reject_reason.startswith("Дата отзыва на Яндекс Картах (01.12)")
    assert any("Дата отзыва на Яндекс Картах" in t for t in tg.texts_to(WORKER))  # исполнитель видит причину
    # отзыв на месте и дата та же — кнопка ничего не делает
    ok_sid = await _setup_sub(sm, flag="ok")
    await feed(cb(ADMIN, f"m:ar:{ok_sid}"))
    async with sm() as s:
        assert (await s.get(Submission, ok_sid)).status == "submitted"


async def test_reviews_pages_and_template_platform():
    settings.ADMIN_IDS = str(ADMIN)
    engine = await fresh_engine()
    sm = make_sessionmaker(engine)
    client = TestClient(TestServer(W.create_app(Bot(TOKEN, session=FakeSession()), sm, TOKEN)))
    await client.start_server()

    async def call(uid, method, path, **kw):
        resp = await client.request(method, path, headers={"X-Init-Data": init_data(uid)}, **kw)
        return resp.status, await resp.json()
    try:
        for u in (ADMIN, WORKER):
            await call(u, "GET", "/api/me")
        ids = [await _setup_sub(sm) for _ in range(5)]
        async with sm() as s:
            (await s.get(Submission, ids[0])).status = "approved"
            await s.commit()
        _, r = await call(ADMIN, "GET", "/api/staff/reviews?status=submitted&view=all")
        assert r["total"] == 4 and len(r["reviews"]) == 4 and (r["page"], r["per"]) == (1, 100)
        assert all(x["autocheck"]["reject"].startswith("Дата отзыва") for x in r["reviews"])
        _, p1 = await call(ADMIN, "GET", "/api/staff/reviews?status=submitted&view=all&per=3")
        _, p2 = await call(ADMIN, "GET", "/api/staff/reviews?status=submitted&view=all&per=3&page=2")
        assert [x["id"] for x in p1["reviews"]] == ids[1:4] and [x["id"] for x in p2["reviews"]] == ids[4:]
        assert p2["total"] == 4
        _, d = await call(ADMIN, "GET", "/api/staff/reviews?status=done&view=all")
        assert d["total"] == 1 and d["reviews"][0]["autocheck"]["reject"] is None  # принятый — без рекомендации

        # шаблон помнит площадку; чужое значение не сохраняем
        st, t1 = await call(ADMIN, "POST", "/api/staff/templates", json={"name": "Яндекс карты", "shared": True,
                                                                         "data": {"title": "Отзыв", "platform": "yandex"}})
        st2, t2 = await call(ADMIN, "POST", "/api/staff/templates", json={"name": "Что-то", "data": {"title": "X", "platform": "vk"}})
        assert st == st2 == 200
        async with sm() as s:
            assert json.loads((await s.get(TaskTemplate, t1["id"])).data)["platform"] == "yandex"
            assert "platform" not in json.loads((await s.get(TaskTemplate, t2["id"])).data)
        _, lst = await call(ADMIN, "GET", "/api/staff/templates")
        mine = {x["name"]: x for x in lst["templates"]}
        assert mine["Яндекс карты"]["shared"] and mine["Яндекс карты"]["data"]["platform"] == "yandex"
        # настройка «дата отзыва»: 0–7 дней, уходит агенту
        await call(ADMIN, "POST", "/api/staff/autocheck/agent", json={"date_days": "9"})
        _, a = await call(ADMIN, "GET", "/api/staff/autocheck")
        assert a["date_days"] == 7 and a["similarity"] == 70
    finally:
        await client.close()
        await engine.dispose()


def test_setting_defaults():
    assert S.DEFAULT_SETTINGS["review_similarity"] == "70" and S.DEFAULT_SETTINGS["review_date_days"] == "0"
    assert "review_date_days" in S.NUMERIC_SETTINGS
    assert User  # модель на месте (импорт для фикстур)
