"""Качество проверки и защита: доработка этапа, повторы скриншотов, уровни, радиус города,
зависшие проверки, подозрительные приглашения, «где бросают», недоступные задания с причиной, сводка."""
from __future__ import annotations

import io
import os
import random
from datetime import timedelta
from decimal import Decimal

from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer

os.environ.setdefault("BOT_TOKEN", "123456:TEST")
from aiogram import Bot  # noqa: E402
from PIL import Image  # noqa: E402

from bot import antifraud as AF  # noqa: E402
from bot import digest as D  # noqa: E402
from bot import services as S  # noqa: E402
from bot import scheduler as SCH  # noqa: E402
from bot.config import settings  # noqa: E402
from bot.db import Submission, Task, User, make_sessionmaker, utcnow  # noqa: E402
from bot.webapp import create_app  # noqa: E402
from conftest import fresh_engine  # noqa: E402
from test_flow import FakeSession  # noqa: E402
from test_webapp import TOKEN, init_data  # noqa: E402

ADMIN, MANAGER, W1, W2, W3 = 1, 300, 501, 502, 503


def picture(seed: int) -> bytes:
    rnd = random.Random(seed)
    im = Image.new("RGB", (120, 90))
    im.putdata([(rnd.randrange(256), rnd.randrange(256), rnd.randrange(256)) for _ in range(120 * 90)])
    im = im.resize((360, 270))
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


def photo_form(data: bytes) -> FormData:
    fd = FormData()
    fd.add_field("file", data, filename="s.png", content_type="image/png")
    return fd


async def make_env():
    settings.ADMIN_IDS = str(ADMIN)
    engine = await fresh_engine()
    sm = make_sessionmaker(engine)
    tg = FakeSession()
    bot = Bot(TOKEN, session=tg)
    client = TestClient(TestServer(create_app(bot, sm, TOKEN)))
    await client.start_server()

    async def call(uid, method, path, **kw):
        resp = await client.request(method, path, headers={"X-Init-Data": init_data(uid)}, **kw)
        return resp.status, await resp.json()

    for u in (ADMIN, MANAGER, W1, W2, W3):
        await call(u, "GET", "/api/me")
    await call(ADMIN, "POST", "/api/staff/role", json={"user": str(MANAGER), "role": "manager"})
    return engine, sm, tg, bot, client, call


STEPS3 = [{"title": "Скрин", "instruction": "", "proof": "photo"},
          {"title": "Ответ", "instruction": "", "proof": "text"},
          {"title": "Готово", "instruction": "", "proof": "none"}]


async def do_task(call, uid, tid, img: bytes):
    st, r = await call(uid, "POST", f"/api/tasks/{tid}/start")
    assert st == 200, r
    await call(uid, "POST", "/api/current/step", data=photo_form(img))
    await call(uid, "POST", "/api/current/step", data=FormData({"text": "Понравился второй вариант"}))
    st, r = await call(uid, "POST", "/api/current/step", data=FormData({"x": ""}))
    assert r["finished"], r


async def test_revision_duplicates_and_funnel():
    engine, sm, tg, bot, client, call = await make_env()
    try:
        st, r = await call(MANAGER, "POST", "/api/staff/tasks", json={
            "title": "Оценить лендинг", "category": "UX-тесты", "price": "150", "min_seconds": 0,
            "status": "active", "per_user_limit": 1, "steps": STEPS3})
        tid = r["task"]["id"]
        same = picture(7)
        await do_task(call, W1, tid, same)
        await do_task(call, W2, tid, same)  # тот же скриншот у другого человека
        # третий человек бросил на втором этапе
        await call(W3, "POST", f"/api/tasks/{tid}/start")
        await call(W3, "POST", "/api/current/step", data=photo_form(picture(9)))
        await call(W3, "POST", "/api/current/cancel")

        st, r = await call(MANAGER, "GET", "/api/staff/reviews?status=submitted")
        by_worker = {x["worker"]["id"]: x for x in r["reviews"]}
        dups = by_worker[W2]["steps"][0]["dups"]
        assert [d["user_id"] for d in dups] == [W1] and by_worker[W2]["steps"][1]["dups"] == []
        assert by_worker[W1]["steps"][0]["dups"][0]["user_id"] == W2

        # «где бросают»: начали 3, до второго этапа дошли 3, до третьего 2, сдали 2
        st, r = await call(MANAGER, "GET", f"/api/staff/tasks/{tid}")
        assert [x["reached"] for x in r["task"]["funnel"]] == [3, 3, 2, 2]

        # вернуть на доработку только первый этап
        sid = by_worker[W1]["id"]
        st, r = await call(MANAGER, "POST", f"/api/staff/reviews/{sid}/revise", json={"step": 0, "note": "ок"})
        assert st == 400 and r["error"] == "short_text"
        st, r = await call(MANAGER, "POST", f"/api/staff/reviews/{sid}/revise", json={"step": 0, "note": "Скрин обрезан, пришли целиком"})
        assert st == 200
        assert any("вернули на доработку" in t for t in tg.texts_to(W1))
        st, me = await call(W1, "GET", "/api/me")
        cur = me["current"]
        assert cur["step_index"] == 0 and cur["revision"] == {"step": 0, "note": "Скрин обрезан, пришли целиком"}
        # переделал один этап — отчёт сразу снова на проверке, остальные этапы на месте
        st, r = await call(W1, "POST", "/api/current/step", data=photo_form(picture(11)))
        assert st == 200 and r["finished"]
        st, r = await call(MANAGER, "GET", "/api/staff/reviews?status=submitted")
        again = next(x for x in r["reviews"] if x["id"] == sid)
        assert [s["position"] for s in again["steps"]] == [0, 1, 2] and again["revisions"] == 1
        assert again["steps"][0]["dups"] == []  # новый скриншот уже ни с кем не совпадает
        # не больше трёх возвратов
        for _ in range(2):
            await call(MANAGER, "POST", f"/api/staff/reviews/{sid}/revise", json={"step": 0, "note": "Ещё раз, пожалуйста"})
            await call(W1, "POST", "/api/current/step", data=photo_form(picture(random.randrange(1000, 9999))))
        st, r = await call(MANAGER, "POST", f"/api/staff/reviews/{sid}/revise", json={"step": 0, "note": "И ещё раз"})
        assert st == 400 and r["error"] == "too_many_revisions"
        st, _ = await call(MANAGER, "POST", f"/api/staff/reviews/{sid}/approve")
        assert st == 200
    finally:
        await client.close()
        await engine.dispose()


async def test_levels_radius_and_locked_reasons():
    engine, sm, tg, bot, client, call = await make_env()
    try:
        await call(ADMIN, "POST", "/api/staff/settings", json={"level_pro": "1", "level_master": "3"})
        base = {"category": "Опросы", "price": "50", "min_seconds": 0, "status": "active", "per_user_limit": 1,
                "steps": [{"title": "Ответ", "instruction": "", "proof": "text"}]}
        _, r = await call(MANAGER, "POST", "/api/staff/tasks", json={**base, "title": "Простое"})
        easy = r["task"]["id"]
        _, r = await call(MANAGER, "POST", "/api/staff/tasks", json={**base, "title": "Для проверенных", "min_level": 1})
        pro = r["task"]["id"]
        _, r = await call(MANAGER, "POST", "/api/staff/tasks", json={**base, "title": "Казань", "city": "казань", "city_radius": 200})
        kazan = r["task"]["id"]
        st, _ = await call(MANAGER, "POST", "/api/staff/tasks", json={**base, "title": "x", "city_radius": 50})
        assert st == 400

        st, me = await call(W1, "GET", "/api/me")
        assert me["level"]["name"] == "Новичок" and me["level"]["next_at"] == 1
        st, r = await call(W1, "GET", "/api/tasks")
        opened = [t["id"] for c in r["categories"] for t in c["tasks"]]
        locked = {t["id"]: t for t in r["locked"]}
        assert opened == [easy]
        assert locked[pro]["reason"] == "level" and "Профи" in locked[pro]["reason_text"]
        assert locked[kazan]["reason"] == "city" and "200 км" in locked[kazan]["reason_text"]
        st, r = await call(W1, "POST", f"/api/tasks/{pro}/start")
        assert st == 409

        # соседний город в радиусе видит задание, дальний — нет; без радиуса — только сам город
        await call(W1, "POST", "/api/profile", json={"city": "Чебоксары"})  # ~120 км от Казани
        await call(W2, "POST", "/api/profile", json={"city": "Самара"})  # ~300 км
        st, r = await call(W1, "GET", "/api/tasks")
        assert kazan in [t["id"] for c in r["categories"] for t in c["tasks"]]
        st, r = await call(W2, "GET", "/api/tasks")
        assert kazan in {t["id"] for t in r["locked"]}
        await call(MANAGER, "POST", f"/api/staff/tasks/{kazan}", json={"city_radius": 0})
        st, r = await call(W1, "GET", "/api/tasks")
        assert kazan in {t["id"] for t in r["locked"]}

        # первое принятое задание — и «Профи» открывает задание для проверенных
        await call(W1, "POST", f"/api/tasks/{easy}/start")
        await call(W1, "POST", "/api/current/step", data=FormData({"text": "Мой ответ"}))
        _, r = await call(MANAGER, "GET", "/api/staff/reviews?status=submitted")
        await call(MANAGER, "POST", f"/api/staff/reviews/{r['reviews'][0]['id']}/approve")
        st, me = await call(W1, "GET", "/api/me")
        assert me["level"]["name"] == "Профи"
        st, r = await call(W1, "GET", "/api/tasks")
        assert pro in [t["id"] for c in r["categories"] for t in c["tasks"]]
        assert easy not in {t["id"] for t in r["locked"]}  # выполненное больше не висит в ленте

        # дорогие задания только с «Профи», если админ включил порог
        await call(ADMIN, "POST", "/api/staff/settings", json={"level_price": "40"})
        st, r = await call(W3, "GET", "/api/tasks")
        assert easy in {t["id"] for t in r["locked"]}
    finally:
        await client.close()
        await engine.dispose()


async def test_stale_reviews_auto_approve_and_digest():
    engine, sm, tg, bot, client, call = await make_env()
    try:
        _, r = await call(MANAGER, "POST", "/api/staff/tasks", json={
            "title": "Опрос", "category": "Опросы", "price": "100", "min_seconds": 0, "status": "active",
            "steps": [{"title": "Ответ", "instruction": "", "proof": "text"}]})
        tid = r["task"]["id"]
        await call(W1, "POST", f"/api/tasks/{tid}/start")
        await call(W1, "POST", "/api/current/step", data=FormData({"text": "Готово"}))

        async def age(hours):
            async with sm() as s:
                sub = (await s.execute(S.select(Submission).where(Submission.user_id == W1))).scalars().one()
                sub.submitted_at = utcnow() - timedelta(hours=hours)
                await s.commit()

        async with sm() as s:
            text = await D.manager_digest(s, await s.get(User, MANAGER))
            assert "Ждут проверки: <b>1</b>" in text
        await age(25)
        await SCH.check_reviews(bot, sm)
        assert any("ждёт проверки больше 25 ч" in t for t in tg.texts_to(MANAGER))
        await age(61)
        await SCH.check_reviews(bot, sm)
        assert not tg.texts_to(ADMIN)  # до срока админа не дёргаем
        # срок вышел: по умолчанию не принимаем сами — спрашиваем админа с кнопками
        await age(73)
        await SCH.check_reviews(bot, sm)
        await SCH.check_reviews(bot, sm)
        asks = [m for m in tg.calls if getattr(m, "chat_id", None) == ADMIN and "дольше срока" in (getattr(m, "text", "") or "")]
        assert len(asks) == 1
        data = [b.callback_data for row in asks[0].reply_markup.inline_keyboard for b in row]
        assert {d.split(":")[1] for d in data if d} == {"ok", "no", "nudge", "wait"}
        async with sm() as s:
            sub = (await s.execute(S.select(Submission).where(Submission.user_id == W1))).scalars().one()
            assert sub.status == "submitted"
            S.snooze_review(sub, 24)  # «подождать ещё сутки»
            await s.commit()
        await SCH.check_reviews(bot, sm)
        assert len([m for m in tg.calls if getattr(m, "chat_id", None) == ADMIN and "дольше срока" in (getattr(m, "text", "") or "")]) == 1
        async with sm() as s:
            sub = (await s.execute(S.select(Submission).where(Submission.user_id == W1))).scalars().one()
            sub.review_snooze_until = utcnow() - timedelta(minutes=1)  # сутки прошли
            await s.commit()
        await SCH.check_reviews(bot, sm)
        assert len([m for m in tg.calls if getattr(m, "chat_id", None) == ADMIN and "дольше срока" in (getattr(m, "text", "") or "")]) == 2

        # если админ сам включил автопринятие — как раньше
        async with sm() as s:
            await S.set_setting(s, "auto_approve", "1")
            await s.commit()
        await SCH.check_reviews(bot, sm)
        async with sm() as s:
            sub = (await s.execute(S.select(Submission).where(Submission.user_id == W1))).scalars().one()
            assert sub.status == "approved"
            assert (await s.get(User, W1)).balance == Decimal("100")
        assert any("принят автоматически" in t for t in tg.texts_to(MANAGER))
        assert any("принят" in t for t in tg.texts_to(W1))
        async with sm() as s:
            assert await D.admin_digest(s) is None  # вчера ничего не происходило — сводку не шлём
    finally:
        await client.close()
        await engine.dispose()


async def test_suspicious_referrals_flag_withdrawal():
    engine, sm, tg, bot, client, call = await make_env()
    try:
        async with sm() as s:
            base = utcnow() - timedelta(days=1)
            for i in range(6):  # шесть приглашённых за 30 минут
                s.add(User(id=700 + i, full_name=f"Bot {i}", role="user", balance=Decimal(0), referrer_id=W1,
                           created_at=base + timedelta(minutes=5 * i)))
            s.add(User(id=800, full_name="Обычный", role="user", balance=Decimal(0), referrer_id=W2, created_at=base))
            w1 = await s.get(User, W1)
            w1.balance = Decimal(500)
            w1.payout_details = "СБП +7 900 000-00-00"
            await s.commit()
            sus = await AF.suspicious_referrers(s)
            assert set(sus) == {W1} and "6 приглашённых за час" in sus[W1]["reasons"][0]
        st, r = await call(W1, "POST", "/api/withdraw", json={"amount": "200"})
        assert st == 200, r
        assert any("Стоит присмотреться" in t for t in tg.texts_to(ADMIN))
        st, r = await call(ADMIN, "GET", "/api/staff/withdrawals?status=pending")
        assert r["withdrawals"][0]["flags"]
        st, r = await call(ADMIN, "GET", "/api/staff/analytics")
        assert [x["id"] for x in r["suspicious"]] == [W1]
        st, r = await call(ADMIN, "GET", "/api/staff/analytics/workers/700")
        assert r["worker"]["flag"]["kind"] == "invited"
    finally:
        await client.close()
        await engine.dispose()


def test_image_hash_tolerates_recompression():
    a = picture(3)
    im = Image.open(io.BytesIO(a)).convert("RGB").resize((300, 225))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=70)
    ha, hb, hc = AF.image_hash(a), AF.image_hash(buf.getvalue()), AF.image_hash(picture(4))
    assert AF.distance(ha, hb) <= AF.HASH_DISTANCE < AF.distance(ha, hc)
    assert AF.image_hash(b"not an image") is None
