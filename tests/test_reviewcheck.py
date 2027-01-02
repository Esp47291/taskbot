"""Автопроверка Яндекс Карт: поля в задании → проверка через 72 ч после сдачи → итог менеджеру. Сам бот не принимает."""
from __future__ import annotations

import os
from datetime import date, timedelta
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
    assert RC.valid_org_link("https://2gis.ru/moscow/firm/1") and not RC.valid_org_link("https://yandex.ru/search/?text=x")
    assert not RC.valid_org_link("https://2gis.ru/moscow") and not RC.valid_org_link("https://example.com/maps/place/x")
    assert RC.norm_text("Ёлки, ПАЛКИ!!") == "елки палки"


async def test_2gis_and_google_checks_carry_platform():
    from bot import services as S
    from bot.db import Task, User
    engine = await fresh_engine()
    sm = make_sessionmaker(engine)
    async with sm() as s:
        await S.set_setting(s, "review_autocheck", "1")
        s.add(User(id=WORKER, full_name="Исп"))
        await s.flush()
        for url, plat, page in (("https://2gis.ru/kazan/firm/70000001012345678/49.1,55.7", "2gis",
                                 "https://2gis.ru/kazan/firm/70000001012345678/tab/reviews"),
                                ("https://maps.app.goo.gl/AbCdEf123", "google", "https://maps.app.goo.gl/AbCdEf123")):
            t = Task(title="Отзыв", category="Отзывы", price=Decimal(10), status="active", instruction="", proof_type="any",
                     ac_url=url, ac_text=TEXT)
            s.add(t)
            await s.flush()
            sub = Submission(task_id=t.id, user_id=WORKER, reward=Decimal(10), status="submitted", submitted_at=S.utcnow())
            s.add(sub)
            await s.flush()
            assert await RC.schedule_submit(s, sub)
            chk = (await s.execute(select(ReviewCheck).where(ReviewCheck.submission_id == sub.id))).scalar_one()
            assert chk.platform == plat and chk.url == page
            chk.due_at = S.utcnow() - timedelta(minutes=1)
        await s.flush()
        got = await RC.claim(s, "home")
        assert sorted(c["platform"] for c in got) == ["2gis", "google"]
        # капча у 2ГИС — повтор через час той же площадкой
        c2 = next(c for c in got if c["platform"] == "2gis")
        await RC.submit(s, c2["id"], "home", {"result": "captcha"}, None)
        again = (await s.execute(select(ReviewCheck).where(ReviewCheck.result.is_(None), ReviewCheck.platform == "2gis"))).scalars().all()
        assert len(again) == 1
        assert RC.where("2gis") == "в 2ГИС" and RC.where("google") == "на Google Картах"
    await engine.dispose()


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
        # ссылка задания — любая; не ссылка — ошибка; короткий текст — ошибка
        st, r = await call(MAN, "POST", "/api/staff/tasks", json={**base, "ac_url": "просто текст", "ac_text": TEXT})
        assert st == 400 and r["field"] == "ac_url"
        st, r = await call(MAN, "POST", "/api/staff/tasks", json={**base, "title": "Сайт", "ac_url": "https://example.com/app"})
        assert st == 200 and r["task"]["ac_url"] == "https://example.com/app"
        site_task = r["task"]["id"]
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
        for t in (tid, tid, plain, site_task):
            await call(WORKER, "POST", f"/api/tasks/{t}/start", json={})
            if t == site_task:  # ссылка задания видна исполнителю кнопкой в этапе
                _, me = await call(WORKER, "GET", "/api/me")
                assert me["current"]["task"]["steps"][0]["link"] == "https://example.com/app"
            await call(WORKER, "POST", "/api/current/step", data=FormData({"text": "Готово, отзыв опубликовал"}))
            async with sm() as s:
                sids.append((await s.execute(select(Submission.id).order_by(Submission.id.desc()))).scalars().first())
        async with sm() as s:
            rows = (await s.execute(select(ReviewCheck))).scalars().all()
            assert sorted(r.submission_id for r in rows) == sids[:2]  # третье — без полей, четвёртое — ссылка не на карты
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
        assert len(got) == 2 and all(c["text"] in (TEXT, TEXT2) and c["limit"] == 100 and c["similarity"] == 70 and c["date_days"] == 0 for c in got.values())
        first, second = sorted(got)
        # агент знает, когда исполнитель сдал отчёт, — сверит с датой отзыва на картах
        async with sm() as s:
            for cid, c in got.items():
                sub = await s.get(Submission, (await s.get(ReviewCheck, cid)).submission_id)
                assert c["done_at"] == sub.submitted_at.isoformat() + "Z"
        # 1-й: нашёл, но дата отзыва раньше сдачи → «Рекомендую отклонить» со скрином; сам бот не отклоняет
        fd = FormData({"result": "found", "note": "совпадение 93%; ⚠ отзыв от 01.12 — раньше, чем сдан отчёт", "score": "93",
                       "http": "200", "ms": "9000", "review_date": "2026-12-01", "date_flag": "before"})
        fd.add_field("shot", _jpeg(), filename="s.jpg", content_type="image/jpeg")
        st, _ = await agent("POST", f"/agent/checks/{first}", data=fd)
        assert st == 200
        sent = [m for m in tg.calls if getattr(m, "chat_id", None) == MAN
                and "Автопроверка: рекомендую отклонить" in (getattr(m, "caption", None) or getattr(m, "text", None) or "")]
        assert sent and type(sent[-1]).__name__ == "SendPhoto"
        kb_ = str(sent[-1].reply_markup)
        assert "m:ar:" in kb_ and "Всё равно принять" in kb_ and "m:ok:" in kb_
        assert "Дата отзыва на Яндекс Картах (01.12) не совпадает с днём сдачи отчёта" in sent[-1].caption
        async with sm() as s:
            chk = await s.get(ReviewCheck, first)
            sub = await s.get(Submission, chk.submission_id)
            assert sub.status == "submitted" and sub.autocheck == "found" and chk.photo_id and chk.score == 93
            assert chk.review_date == date(2026, 12, 1) and chk.date_flag == "before"
        assert "Отзыв от 01.12, отчёт сдан" in sent[-1].caption and "отзыв раньше задания" in sent[-1].caption  # и в сообщении
        _, rv = await call(MAN, "GET", f"/api/staff/reviews/{sub.id}")
        a = rv["review"]["autocheck"]
        assert (a["review_date"], a["date_flag"]) == ("2026-12-01", "before") and a["done_at"].endswith("Z")
        assert a["reject"].startswith("Дата отзыва на Яндекс Картах (01.12) не совпадает")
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
        # после повтора через сутки — «Рекомендую отклонить»: текст не найден (сходство ниже 70%)
        assert any("Автопроверка: рекомендую отклонить" in t and "похож на выданный меньше чем на 70%" in t for t in tg.texts_to(MAN))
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


async def test_check_all_now_scope_and_summary():
    """Менеджер ставит в очередь только свои отчёты, админ — все; решённые вручную не проверяются; капча видна в сводке."""
    from bot import services as S
    from bot.db import Task
    settings.ADMIN_IDS = str(ADMIN)
    engine = await fresh_engine()
    sm = make_sessionmaker(engine)
    tg = FakeSession()
    client = TestClient(TestServer(W.create_app(Bot(TOKEN, session=tg), sm, TOKEN)))
    await client.start_server()

    async def call(uid, method, path, **kw):
        resp = await client.request(method, path, headers={"X-Init-Data": init_data(uid)}, **kw)
        return resp.status, await resp.json()

    async def agent(method, path, **kw):
        resp = await client.request(method, path, headers={"X-Agent-Token": token, "X-Agent-Name": "home"}, **kw)
        return await resp.json()
    try:
        for u in (ADMIN, MAN, WORKER):
            await call(u, "GET", "/api/me")
        await call(ADMIN, "POST", "/api/staff/role", json={"user": str(MAN), "role": "manager"})
        async with sm() as s:
            token = await RC.agent_token(s)
            ids = []
            for owner, url in ((MAN, ORG), (MAN, ORG), (ADMIN, ORG), (MAN, "https://example.com/")):
                t = Task(title="Отзыв", category="Отзывы", price=Decimal(10), status="active", instruction="", proof_type="any",
                         ac_url=url, ac_text=TEXT, created_by=owner)
                s.add(t)
                await s.flush()
                sub = Submission(task_id=t.id, user_id=WORKER, reward=Decimal(10), status="submitted", submitted_at=S_now())
                s.add(sub)
                await s.flush()
                ids.append(sub.id)
            await RC.schedule_submit(s, await s.get(Submission, ids[0]))  # плановая через 72 ч
            await s.commit()
        assert (await call(WORKER, "POST", "/api/staff/autocheck/now"))[0] == 403
        st, r = await call(MAN, "POST", "/api/staff/autocheck/now")
        assert st == 200 and (r["added"], r["skipped"], r["left"], r["total"]) == (2, 1, 2, 2)
        _, r = await call(MAN, "POST", "/api/staff/autocheck/now")  # второе нажатие не плодит проверки
        assert (r["added"], r["already"]) == (0, 2)
        _, r = await call(ADMIN, "POST", "/api/staff/autocheck/now")
        assert (r["added"], r["already"], r["left"]) == (1, 2, 3)
        _, rv = await call(MAN, "GET", "/api/staff/reviews?status=submitted")
        by = {x["id"]: x["autocheck"] for x in rv["reviews"]}
        assert by[ids[0]]["queued"] and by[ids[0]]["result"] is None and by[ids[3]] is None
        # второй отчёт менеджер успел отклонить сам — агенту его не отдаём
        await call(MAN, "POST", f"/api/staff/reviews/{ids[1]}/reject", json={"reason": "Не по инструкции"})
        got = (await agent("GET", "/agent/checks"))["checks"]
        async with sm() as s:
            subs = {c["id"]: (await s.get(ReviewCheck, c["id"])).submission_id for c in got}
        assert sorted(subs.values()) == [ids[0], ids[2]]
        n_admin, n_man = len(tg.texts_to(ADMIN)), len(tg.texts_to(MAN))
        for cid, sid in subs.items():
            await agent("POST", f"/agent/checks/{cid}", json={"result": "found" if sid == ids[0] else "captcha", "score": "97"})
        man, adm = tg.texts_to(MAN)[n_man:], tg.texts_to(ADMIN)[n_admin:]
        assert len(man) == 1 and "На месте: <b>1</b>" in man[0] and "Не удалось" not in man[0]
        assert len(adm) == 1 and "Не удалось проверить: <b>1</b> (капча)" in adm[0]
        _, rv = await call(MAN, "GET", "/api/staff/reviews?status=submitted")
        a = {x["id"]: x["autocheck"] for x in rv["reviews"]}[ids[0]]
        assert a["result"] == "found" and a["score"] == 97 and a["at"] and not a["queued"]
        async with sm() as s:
            assert (await s.get(Submission, ids[0])).status == "submitted"
            left = (await s.execute(select(ReviewCheck).where(ReviewCheck.result.is_(None)))).scalars().all()
            assert [(c.submission_id, c.label) for c in left] == [(ids[0], "72h")]  # плановая осталась
            await S.set_setting(s, "review_autocheck", "0")
            await s.commit()
        st, r = await call(MAN, "POST", "/api/staff/autocheck/now")
        assert st == 409 and r["error"] == "autocheck_off"
    finally:
        await client.close()
        await engine.dispose()
