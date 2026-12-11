"""Агент с настоящим браузером: забирает проверку, открывает страницу (отзывы догружаются скриптом), шлёт итог и скрин."""
from __future__ import annotations

import asyncio
import re
import os
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pytest

os.environ.setdefault("BOT_TOKEN", "123456:TEST")

from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402
from aiogram import Bot  # noqa: E402
from sqlalchemy import select  # noqa: E402

from bot import reviewcheck as RC  # noqa: E402
from bot import services as S  # noqa: E402
from bot import webapp as W  # noqa: E402
from bot.config import settings  # noqa: E402
from bot.db import ReviewCheck, Submission, Task, User, make_sessionmaker  # noqa: E402
from conftest import fresh_engine  # noqa: E402
from test_flow import FakeSession  # noqa: E402
from test_webapp import TOKEN  # noqa: E402

AGENT = Path(__file__).resolve().parent.parent / "agent" / "review_agent.py"
try:
    import playwright  # noqa: F401
    HAVE_PW = True
except ImportError:
    HAVE_PW = False

PAGE = """<!doctype html><html><body><div id=app>Загрузка…</div><script>
setTimeout(async () => {{
  const r = await fetch('/maps/api/fetchReviews?org=1'); const d = await r.json();
  document.getElementById('app').innerHTML = d.reviews.map(x =>
    `<div class="business-review-view" data-id="${{x.id}}">${{x.text}}</div>`).join('');
}}, 600);
</script></body></html>"""


async def fake_maps():
    alive = {"ok123456789"}

    async def page(request):
        return web.Response(text=PAGE.format(), content_type="text/html")

    async def reviews(request):
        items = [{"id": f"other{i}xxxx", "text": f"Отзыв {i}"} for i in range(5)]
        items += [{"id": i, "text": "Мой отзыв"} for i in alive]
        return web.json_response({"reviews": items})
    app = web.Application()
    app.router.add_get("/maps/org/x/1/reviews/", page)
    app.router.add_get("/maps/api/fetchReviews", reviews)
    srv = TestServer(app)
    await srv.start_server()
    return srv


FEED = """<!doctype html><html><body style="margin:0">
<div id=sort><span id=cur>По умолчанию</span><div id=menu style="display:none"><span id=opt>По новизне</span></div></div>
<div id=panel style="height:400px;overflow-y:auto"><div id=list></div></div>
<script>
const all = __REVIEWS__;
let order = 'default', shown = 0;
const list = document.getElementById('list');
function data() { return order === 'new' ? [...all].sort((a, b) => b.t - a.t) : all; }
function more() { const d = data(); for (const r of d.slice(shown, shown + 10)) {
  const el = document.createElement('div'); el.className = 'business-review-view';
  el.innerHTML = '<div class="business-review-view__author">' + r.a + '</div><div class="business-review-view__body-text">' + r.x + '</div>';
  el.style.height = '120px'; list.appendChild(el); } shown += 10; }
setTimeout(more, 300);
document.getElementById('panel').addEventListener('scroll', (e) => { const p = e.target;
  if (p.scrollTop + p.clientHeight >= p.scrollHeight - 5) setTimeout(more, 200); });
document.getElementById('cur').onclick = () => { document.getElementById('menu').style.display = 'block'; };
document.getElementById('opt').onclick = () => { order = 'new'; shown = 0; list.innerHTML = ''; document.getElementById('menu').style.display = 'none'; more(); };
</script></body></html>"""

MINE = "Заходили с подругой в субботу, капучино отличный, круассаны свежие и тёплые, персонал очень вежливый"


async def feed_site(mine_at: int | None):
    import json
    revs = [{"a": f"Гость {i}", "x": f"Обычный отзыв номер {i}, всё было неплохо, но ничего особенного.", "t": i}
            for i in range(60)]
    if mine_at is not None:
        revs.insert(mine_at, {"a": "Исполнитель", "x": MINE + " Ещё вернёмся!", "t": 999})
    page = FEED.replace("__REVIEWS__", json.dumps(revs, ensure_ascii=False))

    async def h(request):
        return web.Response(text=page, content_type="text/html")
    app = web.Application()
    app.router.add_get("/maps/org/kofe/555/reviews/", h)
    srv = TestServer(app)
    await srv.start_server()
    return srv


def load_agent():
    import importlib.util
    spec = importlib.util.spec_from_file_location("review_agent_mod", AGENT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.skipif(not HAVE_PW or os.environ.get("SKIP_BROWSER") == "1", reason="нет playwright/браузера")
async def test_check_text_scrolls_and_sorts():
    from playwright.async_api import async_playwright
    A = load_agent()
    srv = await feed_site(mine_at=45)  # по умолчанию — 46-й, по новизне — первый
    srv2 = await feed_site(mine_at=None)
    try:
        async with async_playwright() as pw:
            b = await pw.chromium.launch()
            ctx = await b.new_context()
            url = f"http://127.0.0.1:{srv.port}/maps/org/kofe/555/reviews/"
            r = await A.check_text(ctx, url, MINE, 100, 80)
            assert r["result"] == "found" and "сначала новые" in r["note"] and r["shot"] and r["score"] >= 90, r
            # исполнитель ошибся: опечатки, другая пунктуация, слово пропущено — сходство всё равно высокое
            typo = "заходили с подргой в субботу капучино отличный круасаны свежие тёплые, персонал очень вежливый"
            r = await A.check_text(ctx, url, typo, 100, 80)
            assert r["result"] == "found" and 80 <= r["score"] < 100, r
            # совсем другой текст — не путаем с чужими отзывами
            r = await A.check_text(ctx, url, "Ужасное место, кофе холодный, официант грубил, больше не придём сюда никогда", 30, 80)
            assert r["result"] == "missing" and r["score"] < 60, r
            r = await A.check_text(ctx, f"http://127.0.0.1:{srv2.port}/maps/org/kofe/555/reviews/", MINE, 30, 80)
            assert r["result"] == "missing" and int(re.search(r"просмотрел (\d+)", r["note"]).group(1)) >= 30, r
            await b.close()
    finally:
        await srv.close()
        await srv2.close()




@pytest.mark.skipif(not HAVE_PW or os.environ.get("SKIP_BROWSER") == "1", reason="нет playwright/браузера")
async def test_agent_once_end_to_end(tmp_path):
    """Агент как на компьютере админа: забирает проверку, находит текст, шлёт итог и скрин — менеджеру приходит сообщение."""
    settings.ADMIN_IDS = "1"
    engine = await fresh_engine()
    sm = make_sessionmaker(engine)
    tg = FakeSession()
    bot = Bot(TOKEN, session=tg)
    client = TestClient(TestServer(W.create_app(bot, sm, TOKEN)))
    await client.start_server()
    feed = await feed_site(mine_at=12)
    try:
        async with sm() as s:
            s.add_all([User(id=1, full_name="Админ", role="admin"), User(id=50, full_name="Исп")])
            t = Task(title="Отзыв о кофейне", category="Отзывы", price=Decimal(10), status="active", instruction="",
                     proof_type="any", ac_url="https://yandex.ru/maps/org/kofe/555/", ac_text=MINE)
            s.add(t)
            await s.flush()
            sub = Submission(task_id=t.id, user_id=50, reward=Decimal(10), status="submitted",
                             started_at=S.utcnow(), submitted_at=S.utcnow())
            s.add(sub)
            await s.flush()
            s.add(ReviewCheck(submission_id=sub.id, url=f"http://127.0.0.1:{feed.port}/maps/org/kofe/555/reviews/",
                              platform="yandex", mode="text", text=MINE, due_at=S.utcnow(), label="72h"))
            token = await RC.agent_token(s)
            await s.commit()
        work = tmp_path / "agent"
        work.mkdir()
        (work / "review_agent.py").write_text(AGENT.read_text(encoding="utf-8"), encoding="utf-8")
        env = dict(os.environ, AGENT_SERVER=str(client.make_url("")), AGENT_TOKEN=token, AGENT_NAME="home", AGENT_HEADLESS="1")
        proc = await asyncio.create_subprocess_exec(sys.executable, str(work / "review_agent.py"), "once", env=env,
                                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        out, _ = await asyncio.wait_for(proc.communicate(), 120)
        text = out.decode("utf-8", "ignore")
        assert proc.returncode == 0, text
        async with sm() as s:
            chk = (await s.execute(select(ReviewCheck))).scalar_one()
            assert chk.result == "found" and chk.photo_id and chk.agent == "home" and chk.score >= 90, text
            assert (await s.get(Submission, chk.submission_id)).status == "submitted"  # сам бот не принимает
        assert any("Автопроверка: отзыв на месте" in t for t in tg.texts_to(1))
        assert not list(work.glob("*.jpg"))  # на компьютере скрины не сохраняются
    finally:
        await client.close()
        await feed.close()
        await engine.dispose()
