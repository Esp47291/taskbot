"""Автоперепроверка отзывов: разбор ответа площадки, план проверок, пометка «удалён» только при уверенности."""
from __future__ import annotations

import os
from datetime import timedelta
from decimal import Decimal

os.environ.setdefault("BOT_TOKEN", "123456:TEST")

from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestServer  # noqa: E402
from sqlalchemy import select  # noqa: E402

from bot import reviewcheck as RC  # noqa: E402
from bot import services as S  # noqa: E402
from bot.config import settings  # noqa: E402
from bot.db import ReviewCheck, Submission, SubmissionStep, Task, User, make_sessionmaker  # noqa: E402
from conftest import fresh_engine  # noqa: E402

PID = "aBcD1234efGH"
YA = f"https://yandex.ru/maps/org/kofeynya/1234567/reviews/?reviews%5BpublicId%5D={PID}&utm_source=review"


def test_platform_and_marker():
    assert RC.platform_of(YA) == "yandex" and RC.review_marker(YA) == PID
    assert RC.platform_of("https://yandex.ru/maps/-/CDqZaB1x") == "yandex"
    assert RC.platform_of("https://2gis.ru/moscow/firm/70000001/tab/reviews") == "2gis"
    assert RC.platform_of("https://maps.app.goo.gl/abc") == "google"
    assert RC.platform_of("https://example.com/x") == "other"
    assert RC.review_marker("https://2gis.ru/moscow/firm/1/tab/reviews/review/123456789abc") == "123456789abc"
    assert RC.review_marker("https://yandex.ru/maps/org/x/1/") is None


def test_verdict_is_careful():
    assert RC.verdict(["missing"]) is None  # не видно — может, просто не отдали без браузера
    assert RC.verdict(["captcha", "missing"]) is None
    assert RC.verdict(["found", "missing"]) == "gone"  # раньше видел, теперь нет
    assert RC.verdict(["found", "captcha"]) is None
    assert RC.verdict(["gone"]) == "gone"


async def _site():
    state = {"has": True, "full": True}

    async def review(request):
        pad = "<p>отзыв</p>" * 4000 if state["full"] else ""
        body = f"<html>{pad}<div data-review-id='{PID}'>Отличный кофе</div></html>" if state["has"] else f"<html>{pad}reviews</html>"
        return web.Response(text=body, content_type="text/html")

    async def captcha(request):
        raise web.HTTPFound("/showcaptcha?retpath=x")

    async def showcaptcha(request):
        return web.Response(text="<form>SmartCaptcha</form>", content_type="text/html")

    async def nope(request):
        return web.Response(status=404)

    app = web.Application()
    app.router.add_get("/maps/org/x/1/reviews/", review)
    app.router.add_get("/maps/cap/", captcha)
    app.router.add_get("/showcaptcha", showcaptcha)
    app.router.add_get("/maps/gone/", nope)
    srv = TestServer(app)
    await srv.start_server()
    return srv, state


async def test_fetch_check_classifies():
    srv, state = await _site()
    base = f"http://127.0.0.1:{srv.port}"
    try:
        u = f"{base}/maps/org/x/1/reviews/?reviews%5BpublicId%5D={PID}"
        assert (await RC.fetch_check(u))["result"] == "found"
        state["has"] = False
        assert (await RC.fetch_check(u))["result"] == "missing"
        state["full"] = False  # пустая заглушка (как отдаёт Яндекс без браузера) — не «отзыва нет», а «непонятно»
        assert (await RC.fetch_check(u))["result"] == "unclear"
        state["full"] = True
        assert (await RC.fetch_check(f"{base}/maps/org/x/1/reviews/"))["result"] == "unclear"
        assert (await RC.fetch_check(f"{base}/maps/cap/?reviews%5BpublicId%5D={PID}"))["result"] == "captcha"
        assert (await RC.fetch_check(f"{base}/maps/gone/"))["result"] == "gone"
        assert (await RC.fetch_check("http://127.0.0.1:1/maps/"))["result"] == "error"
    finally:
        await srv.close()


async def test_schedule_run_and_mark(monkeypatch):
    settings.ADMIN_IDS = "1"
    engine = await fresh_engine()
    sm = make_sessionmaker(engine)
    async with sm() as s:
        s.add_all([User(id=1, full_name="Админ", role="admin"), User(id=50, full_name="Исп")])
        await s.flush()
        t = Task(title="Отзыв", category="Отзывы", price=Decimal(100), status="active", instruction="", proof_type="any")
        s.add(t)
        await s.flush()
        ids = []
        for k in range(2):
            sub = Submission(task_id=t.id, user_id=50, reward=Decimal(100), status="submitted",
                             started_at=S.utcnow(), submitted_at=S.utcnow())
            s.add(sub)
            await s.flush()
            s.add(SubmissionStep(submission_id=sub.id, position=0, title="Ссылка",
                                 proof_text=f"Готово, вот отзыв: {YA}{k}"))
            ids.append(sub.id)
        await s.commit()
    async with sm() as s:
        await S.set_setting(s, "review_autocheck", "2")
        for sid in ids:
            await S.approve_submission(s, sid, 1)
        await s.commit()
        rows = (await s.execute(select(ReviewCheck).order_by(ReviewCheck.id))).scalars().all()
        assert [(r.submission_id, r.label, r.platform) for r in rows] == [
            (ids[0], "1d", "yandex"), (ids[0], "7d", "yandex"), (ids[1], "1d", "yandex"), (ids[1], "7d", "yandex")]
    answers = {f"{YA}0": ["found", "missing"], f"{YA}1": ["missing", "missing"]}

    async def fake(url, timeout=15):
        return {"result": answers[url].pop(0), "http": 200, "note": "", "ms": 5, "platform": "yandex"}

    async def no_sleep(_):
        return None
    monkeypatch.setattr(RC, "fetch_check", fake)
    async with sm() as s:
        assert await RC.run_due(s, sleep=no_sleep) == []  # рано: ещё не прошли сутки
        for r in (await s.execute(select(ReviewCheck))).scalars():
            r.due_at -= timedelta(days=8)
        await s.commit()
        done = await RC.run_due(s, sleep=no_sleep)
        marked = {chk.submission_id for chk, info in done if info["gone"]}
        assert marked == {ids[0]}  # первый: был виден → пропал. Второй ни разу не был виден — не помечаем
        st = await RC.stats(s)
        assert st["platforms"]["yandex"]["total"] == 4 and st["platforms"]["yandex"]["answered_pct"] == 100
        assert (await s.get(Submission, ids[0])).autocheck_gone_at is not None
        assert (await s.get(Submission, ids[1])).autocheck_gone_at is None
    await engine.dispose()
