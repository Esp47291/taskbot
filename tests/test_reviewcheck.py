"""Автопроверка Яндекс Карт: поля в задании → проверка через 72 ч после сдачи → итог менеджеру. Сам бот не принимает."""
from __future__ import annotations

import os
from datetime import timedelta
from decimal import Decimal

os.environ.setdefault("BOT_TOKEN", "123456:TEST")

from aiohttp import FormData  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402
from aiogram import Bot  # noqa: E402
from sqlalchemy import select  # noqa: E402

from bot import reviewcheck as RC  # noqa: E402
from bot import webapp as W  # noqa: E402
from bot.config import settings  # noqa: E402
from bot.db import ReviewCheck, Submission, make_sessionmaker  # noqa: E402
from conftest import fresh_engine  # noqa: E402
from test_flow import FakeSession  # noqa: E402
from test_webapp import TOKEN, init_data  # noqa: E402

ADMIN, MAN, WORKER = 1, 300, 888
ORG = "https://yandex.ru/maps/org/kofeynya_zerno/167852790123/?ll=37.6,55.7"
TEXT2 = "Уютное место, кофе на альтернативе отличный, десерты свежие, обязательно вернёмся ещё раз"
TEXT = "Заходили с подругой в субботу, капучино отличный, круассаны свежие и тёплые, персонал вежливый"


def test_links_and_text():
    assert RC.org_url(ORG) == "https://yandex.ru/maps/org/kofeynya_zerno/167852790123/reviews/"
    assert RC.org_url("https://yandex.ru/maps/org/167852790123/reviews?reviews%5BpublicId%5D=x") == \
        "https://yandex.ru/maps/org/167852790123/reviews/"
    assert RC.valid_org_link(ORG) and RC.valid_org_link("https://yandex.ru/maps/-/CDqZaB1x")
    assert not RC.valid_org_link("https://2gis.ru/moscow/firm/1") and not RC.valid_org_link("https://yandex.ru/search/?text=x")
    assert RC.norm_text("Ёлки, ПАЛКИ!!") == "елки палки"


async def test_flow_72h_notifies_never_accepts():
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

    async def agent(method, path, **kw):
        resp = await client.request(method, path, headers={"X-Agent-Token": token, "X-Agent-Name": "home"}, **kw)
        return resp.status, await resp.json()
    try:
        for u in (ADMIN, MAN, WORKER):
            await call(u, "GET", "/api/me")
        await call(ADMIN, "POST", "/api/staff/role", json={"user": str(MAN), "role": "manager"})
        base = {"title": "Отзыв о кофейне", "category": "Отзывы", "price": "100", "status": "active", "min_seconds": 0,
                "per_user_limit": 3, "steps": [{"title": "Скрин отзыва", "instruction": "", "proof": "text"}]}
        # поля проверяются: не Яндекс / без текста — ошибка
        st, r = await call(MAN, "POST", "/api/staff/tasks", json={**base, "ac_url": "https://2gis.ru/moscow/firm/1", "ac_text": TEXT})
        assert st == 400 and r["field"] == "ac_url"
        st, r = await call(MAN, "POST", "/api/staff/tasks", json={**base, "ac_url": ORG, "ac_text": "коротко"})
        assert st == 400 and r["field"] == "ac_texts"
        st, r = await call(MAN, "POST", "/api/staff/tasks", json={**base, "ac_url": ORG, "ac_texts": [TEXT, TEXT2]})
        assert st == 200 and r["task"]["ac_url"] == ORG
        tid = r["task"]["id"]
        # задание без полей автопроверки — не проверяется
        _, r2 = await call(MAN, "POST", "/api/staff/tasks", json={**base, "title": "Без автопроверки"})
        plain = r2["task"]["id"]

        async with sm() as s:
            token = await RC.agent_token(s)
            await s.commit()
        sids = []
        for t in (tid, tid, plain):
            await call(WORKER, "POST", f"/api/tasks/{t}/start", json={})
            await call(WORKER, "POST", "/api/current/step", data=FormData({"text": "Готово, отзыв опубликовал"}))
            async with sm() as s:
                sids.append((await s.execute(select(Submission.id).order_by(Submission.id.desc()))).scalars().first())
        async with sm() as s:
            rows = (await s.execute(select(ReviewCheck))).scalars().all()
            assert sorted(r.submission_id for r in rows) == sids[:2]  # третье — без полей
            assert sorted(r.text for r in rows) == sorted([TEXT, TEXT2])  # у каждого — свой текст из пула
            assert all(r.label == "72h" and r.mode == "text" and
                       r.url.endswith("/167852790123/reviews/") for r in rows)
            assert all(timedelta(hours=71) < r.due_at - S_now() < timedelta(hours=73) for r in rows)
        # рано — агенту пусто
        st, r = await agent("GET", "/agent/checks")
        assert st == 200 and r["checks"] == []
        assert (await client.get("/agent/checks", headers={"X-Agent-Token": "x"})).status == 401
        async with sm() as s:
            for r in (await s.execute(select(ReviewCheck))).scalars():
                r.due_at -= timedelta(hours=73)
            await s.commit()
        st, r = await agent("GET", "/agent/checks")
        got = {c["id"]: c for c in r["checks"]}
        assert len(got) == 2 and all(c["text"] in (TEXT, TEXT2) and c["limit"] == 100 and c["similarity"] == 80 for c in got.values())
        first, second = sorted(got)
        # 1-й: нашёл → менеджеру скрин с кнопкой «Принять», отчёт по-прежнему ждёт решения
        fd = FormData({"result": "found", "note": "совпадение 93%", "score": "93", "http": "200", "ms": "9000"})
        fd.add_field("shot", _jpeg(), filename="s.jpg", content_type="image/jpeg")
        st, _ = await agent("POST", f"/agent/checks/{first}", data=fd)
        assert st == 200
        sent = [m for m in tg.calls if getattr(m, "chat_id", None) == MAN
                and "Автопроверка: отзыв на месте" in (getattr(m, "caption", None) or getattr(m, "text", None) or "")]
        assert sent and type(sent[-1]).__name__ == "SendPhoto" and "Принять" in str(sent[-1].reply_markup)
        async with sm() as s:
            chk = await s.get(ReviewCheck, first)
            sub = await s.get(Submission, chk.submission_id)
            assert sub.status == "submitted" and sub.autocheck == "found" and chk.photo_id and chk.score == 93
        # 2-й: не нашёл → повтор через сутки, менеджеру пока ничего
        await agent("POST", f"/agent/checks/{second}", data=FormData({"result": "missing", "note": "просмотрел 100"}))
        async with sm() as s:
            retry = (await s.execute(select(ReviewCheck).where(ReviewCheck.label == "retry"))).scalar_one()
            assert retry.result is None and timedelta(hours=23) < retry.due_at - S_now() < timedelta(hours=25)
            retry.due_at -= timedelta(hours=25)
            await s.commit()
        assert not any("не найден" in t for t in tg.texts_to(MAN))
        _, r = await agent("GET", "/agent/checks")
        await agent("POST", f"/agent/checks/{r['checks'][0]['id']}", data=FormData({"result": "missing", "note": "просмотрел 100"}))
        assert any("Автопроверка: отзыв не найден" in t for t in tg.texts_to(MAN))
        # капча — повтор через час, без сообщений
        async with sm() as s:
            s.add(ReviewCheck(submission_id=sids[0], url=RC.org_url(ORG), platform="yandex", mode="text", text=TEXT,
                              due_at=S_now(), label="72h"))
            await s.commit()
        _, r = await agent("GET", "/agent/checks")
        await agent("POST", f"/agent/checks/{r['checks'][0]['id']}", data=FormData({"result": "captcha"}))
        async with sm() as s:
            nxt = (await s.execute(select(ReviewCheck).where(ReviewCheck.result.is_(None)))).scalars().all()
            assert len(nxt) == 1 and nxt[0].due_at > S_now() + timedelta(minutes=50)
        # статистика и настройки — только админу
        assert (await call(MAN, "GET", "/api/staff/autocheck"))[0] == 403
        _, st_ = await call(ADMIN, "GET", "/api/staff/autocheck")
        assert st_["counts"]["found"] == 1 and st_["counts"]["missing"] == 2 and st_["agent_name"] == "home"
        _, a = await call(ADMIN, "POST", "/api/staff/autocheck/agent", json={"similarity": "90", "wait": "48", "limit": "500"})
        assert a["token"] == token
        _, st_ = await call(ADMIN, "GET", "/api/staff/autocheck")
        assert (st_["similarity"], st_["wait_hours"], st_["scan_limit"]) == (90, 48, 200)
    finally:
        await client.close()
        await engine.dispose()


def S_now():
    from bot import services as S
    return S.utcnow()


def _jpeg() -> bytes:
    import io

    from PIL import Image
    b = io.BytesIO()
    Image.new("RGB", (80, 60), (200, 30, 30)).save(b, "JPEG")
    return b.getvalue()
