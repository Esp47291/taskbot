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



# 2ГИС: незнакомые (перемешанные) классы, длинный текст обрезан и раскрывается «Читать целиком», сортировка «Сначала новые»
GIS = """<!doctype html><html><body style="margin:0">
<div class="_x1"><span class="_q9">По умолчанию</span><div class="_m2" style="display:none"><span class="_o3">Сначала новые</span></div></div>
<div class="_p7" style="height:420px;overflow-y:auto"><div class="_l5"></div></div>
<script>
const all = __REVIEWS__; let order = 'default', shown = 0; const list = document.querySelector('._l5');
function data() { return order === 'new' ? [...all].sort((a, b) => b.t - a.t) : all; }
function more() { for (const r of data().slice(shown, shown + 8)) {
  const el = document.createElement('div'); el.className = '_c' + Math.random().toString(36).slice(2, 7); el.style.height = '130px';
  const cut = r.x.length > 60 ? r.x.slice(0, 60) : r.x;
  el.innerHTML = '<div class="_a8">' + r.a + '</div><div class="_t4"><a class="_w1">' + cut + '</a>' + (cut !== r.x ? ' <span class="_e6">Читать целиком</span>' : '') + '</div>';
  const e = el.querySelector('._e6'); if (e) e.onclick = () => { el.querySelector('._w1').textContent = r.x; e.remove(); };
  list.appendChild(el); } shown += 8; }
setTimeout(more, 300);
document.querySelector('._p7').addEventListener('scroll', (e) => { const p = e.target; if (p.scrollTop + p.clientHeight >= p.scrollHeight - 5) setTimeout(more, 200); });
document.querySelector('._q9').onclick = () => { document.querySelector('._m2').style.display = 'block'; };
document.querySelector('._o3').onclick = () => { order = 'new'; shown = 0; list.innerHTML = ''; document.querySelector('._m2').style.display = 'none'; more(); };
</script></body></html>"""

# Google Карты: отзывы во вкладке «Отзывы», сортировка — кнопка без подписи и меню, «Ещё» раскрывает текст
GOOGLE = """<!doctype html><html><body style="margin:0">
<div role="tablist"><button role="tab" aria-label="Обзор">Обзор</button><button role="tab" aria-label="Отзывы о «Кофе»">Отзывы</button></div>
<div id="rv" style="display:none"><button aria-label="Сортировать отзывы">⇅</button>
<div id="menu" role="menu" style="display:none"><div role="menuitemradio">Самые релевантные</div><div role="menuitemradio" id="nw">Сначала новые</div></div>
<div class="m6QErb" style="height:420px;overflow-y:auto"><div id="list"></div></div></div>
<script>
const all = __REVIEWS__; let order = 'default', shown = 0; const list = document.getElementById('list');
function data() { return order === 'new' ? [...all].sort((a, b) => b.t - a.t) : all; }
function more() { for (const r of data().slice(shown, shown + 10)) {
  const el = document.createElement('div'); el.className = 'jftiEf'; el.dataset.reviewId = 'r' + r.t; el.setAttribute('aria-label', r.a); el.style.height = '120px';
  const cut = r.x.length > 70 ? r.x.slice(0, 70) + '…' : r.x;
  el.innerHTML = '<div>' + r.a + '</div><span class="wiI7pd">' + cut + '</span>' + (cut !== r.x ? '<button class="w8nwRe">Ещё</button>' : '');
  const b = el.querySelector('button'); if (b) b.onclick = () => { el.querySelector('.wiI7pd').textContent = r.x; b.remove(); };
  list.appendChild(el); } shown += 10; }
document.querySelector('[aria-label^="Отзывы"]').onclick = () => { document.getElementById('rv').style.display = 'block'; if (!shown) setTimeout(more, 300); };
document.querySelector('.m6QErb').addEventListener('scroll', (e) => { const p = e.target; if (p.scrollTop + p.clientHeight >= p.scrollHeight - 5) setTimeout(more, 200); });
document.querySelector('[aria-label="Сортировать отзывы"]').onclick = () => { document.getElementById('menu').style.display = 'block'; };
document.getElementById('nw').onclick = () => { order = 'new'; shown = 0; list.innerHTML = ''; document.getElementById('menu').style.display = 'none'; more(); };
</script></body></html>"""

LONG = MINE + ", а ещё там уютные кресла у окна и тихая музыка, можно спокойно поработать с ноутбуком пару часов"


async def site(tpl: str, path: str, mine_at: int | None):
    import json
    revs = [{"a": f"Гость {i}", "x": f"Обычный отзыв номер {i}, всё было неплохо, но ничего особенного, обслуживание среднее.", "t": i}
            for i in range(50)]
    if mine_at is not None:
        revs.insert(mine_at, {"a": "Исполнитель", "x": LONG, "t": 999})
    page = tpl.replace("__REVIEWS__", json.dumps(revs, ensure_ascii=False))

    async def h(request):
        return web.Response(text=page, content_type="text/html")
    app = web.Application()
    app.router.add_get(path, h)
    srv = TestServer(app)
    await srv.start_server()
    return srv


def test_platform_links():
    A = load_agent()
    assert A.platform_of("https://2gis.ru/moscow/firm/70000001012345678") == "2gis"
    assert A.reviews_page("https://2gis.ru/moscow/firm/70000001012345678/37.6,55.7?m=1") == "https://2gis.ru/moscow/firm/70000001012345678/tab/reviews"
    assert A.platform_of("https://maps.app.goo.gl/AbC123") == "google" and A.platform_of("https://www.google.com/maps/place/X") == "google"
    assert A.platform_of("https://yandex.ru/maps/org/x/1/") == "yandex" and A.platform_of("https://example.com/") is None
    for u, p in (("https://2gis.ru/moscow/firm/70000001012345678", "2gis"), ("https://go.2gis.com/abc12", "2gis"),
                 ("https://maps.app.goo.gl/AbCdEf123", "google"), ("https://www.google.ru/maps/place/Coffee/@55,37,17z", "google"),
                 ("https://yandex.ru/maps/org/kofe/555/", "yandex")):
        assert RC.valid_org_link(u) and RC.platform_of(u) == p, u
    for u in ("https://2gis.ru/moscow", "https://google.com/maps/@55,37,12z", "https://yandex.ru/maps/213/moscow/", "https://evil.com/2gis.ru/firm/1"):
        assert not RC.valid_org_link(u), u
    assert RC.org_url("https://2gis.kz/almaty/firm/9429940000799999") == "https://2gis.kz/almaty/firm/9429940000799999/tab/reviews"


# Google сейчас (декабрь 2026): на кнопке сортировки написан текущий порядок, а не «Сортировка»
GOOGLE_NOW = (GOOGLE.replace('<button aria-label="Сортировать отзывы">⇅</button>',
                             '<button class="FNe70d" id="sb" aria-label="Самые релевантные">Самые релевантные</button>')
              .replace("""document.querySelector('[aria-label="Сортировать отзывы"]').onclick""", "document.getElementById('sb').onclick")
              .replace("order = 'new'; shown = 0;", "order = 'new'; shown = 0; const sb = document.getElementById('sb'); "
                       "sb.setAttribute('aria-label', 'Сначала новые'); sb.textContent = 'Сначала новые';"))


@pytest.mark.skipif(not HAVE_PW or os.environ.get("SKIP_BROWSER") == "1", reason="нет playwright/браузера")
async def test_check_text_2gis_and_google():
    from playwright.async_api import async_playwright
    A = load_agent()
    gis = await site(GIS, "/moscow/firm/7000/tab/reviews", mine_at=40)
    gis_none = await site(GIS, "/moscow/firm/7000/tab/reviews", mine_at=None)
    goo = await site(GOOGLE, "/maps/place/Kofe", mine_at=44)
    goo_now = await site(GOOGLE_NOW, "/maps/place/Kofe", mine_at=44)
    try:
        async with async_playwright() as pw:
            b = await pw.chromium.launch()
            ctx = await b.new_context()
            r = await A.check_text(ctx, f"http://127.0.0.1:{gis.port}/moscow/firm/7000/tab/reviews", LONG, 100, 80, "2gis")
            assert r["result"] == "found" and "сначала новые" in r["note"] and r["score"] >= 90, r
            r = await A.check_text(ctx, f"http://127.0.0.1:{gis_none.port}/moscow/firm/7000/tab/reviews", LONG, 30, 80, "2gis")
            assert r["result"] == "missing" and r["score"] < 60, r
            r = await A.check_text(ctx, f"http://127.0.0.1:{goo.port}/maps/place/Kofe", LONG, 100, 80, "google")
            assert r["result"] == "found" and "сначала новые" in r["note"] and r["score"] >= 90, r
            r = await A.check_text(ctx, f"http://127.0.0.1:{goo_now.port}/maps/place/Kofe", LONG, 100, 80, "google")
            assert r["result"] == "found" and "сначала новые" in r["note"] and r["score"] >= 90, r
            await b.close()
    finally:
        for x in (gis, gis_none, goo, goo_now):
            await x.close()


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


@pytest.mark.skipif(not HAVE_PW or os.environ.get("SKIP_BROWSER") == "1", reason="нет playwright/браузера")
async def test_check_all_now_with_watcher(tmp_path):
    """Кнопка «Проверить все сейчас»: дежурный агент подхватывает проверки сам, итог — одна сводка, никто не принят."""
    import json
    settings.ADMIN_IDS = "1"
    engine = await fresh_engine()
    sm = make_sessionmaker(engine)
    tg = FakeSession()
    client = TestClient(TestServer(W.create_app(Bot(TOKEN, session=tg), sm, TOKEN)))
    await client.start_server()
    feed = await feed_site(mine_at=12)
    other = "Совсем другой текст, которого среди отзывов заведения нет: парковка, детская комната и терраса"
    try:
        async with sm() as s:
            s.add_all([User(id=1, full_name="Админ", role="admin"), User(id=50, full_name="Исп"), User(id=51, full_name="Исп 2")])
            t = Task(title="Отзыв о кофейне", category="Отзывы", price=Decimal(10), status="active", instruction="",
                     proof_type="any", ac_url="https://yandex.ru/maps/org/kofe/555/", ac_text=MINE)
            s.add(t)
            await s.flush()
            for uid, text in ((50, MINE), (51, other)):
                s.add(Submission(task_id=t.id, user_id=uid, reward=Decimal(10), status="submitted", review_text=text,
                                 started_at=S.utcnow(), submitted_at=S.utcnow()))
            token = await RC.agent_token(s)
            await s.commit()
        work = tmp_path / "agent"
        work.mkdir()
        (work / "review_agent.py").write_text(AGENT.read_text(encoding="utf-8"), encoding="utf-8")
        (work / "review_agent.json").write_text(json.dumps({"server": str(client.make_url("")), "token": token, "name": "home",
            "headless": True, "pause": [0, 0], "watch_every": 0.5, "watch_for": 60}), encoding="utf-8")
        proc = await asyncio.create_subprocess_exec(sys.executable, str(work / "review_agent.py"), "watch",
                                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        try:
            await asyncio.sleep(2)  # дежурит, проверок ещё нет
            async with sm() as s:  # нажали кнопку (адрес подменяем на учебную страницу)
                assert (await RC.check_all_now(s, 1))["added"] == 2
                for c in (await s.execute(select(ReviewCheck))).scalars():
                    c.url = f"http://127.0.0.1:{feed.port}/maps/org/kofe/555/reviews/"
                await s.commit()
            for _ in range(100):
                await asyncio.sleep(0.5)
                if any("Проверил все отзывы" in x for x in tg.texts_to(1)):
                    break
        finally:
            proc.kill()
            out, _ = await proc.communicate()
        msgs = tg.texts_to(1)
        assert len(msgs) == 1 and "На месте: <b>1</b>" in msgs[0] and "Не найдено: <b>1</b>" in msgs[0], (msgs, out.decode("utf-8", "ignore"))
        assert "Исп 2" in msgs[0]
        async with sm() as s:
            subs = (await s.execute(select(Submission).order_by(Submission.user_id))).scalars().all()
            assert [x.autocheck for x in subs] == ["found", "missing"] and all(x.status == "submitted" for x in subs)
    finally:
        await client.close()
        await feed.close()
        await engine.dispose()


# ---------------------------------------------------------------- даты отзывов: сверка со временем сдачи отчёта
def test_review_dates_parsing_and_pick():
    from datetime import date
    A = load_agent()
    today = date(2026, 12, 25)
    one = lambda d: (d, d)  # noqa: E731
    # Яндекс («18 мая», точное время в разметке), 2ГИС («15 ноября 2025»), Google («3 дня назад»)
    assert A.date_range("18 мая", today) == one(date(2026, 5, 18))
    assert A.date_range("28 декабря", today) == one(date(2025, 12, 28))  # ещё не наступило — прошлый год
    assert A.date_range("15 ноября 2025, отредактирован", today) == one(date(2025, 11, 15))
    assert A.date_range("2026-12-20T21:30:00.123Z", today) == one(date(2026, 12, 21))  # 00:30 по Москве
    assert A.date_range("12.12.2026", today) == one(date(2026, 12, 12))
    assert A.date_range("вчера", today) == one(date(2026, 12, 24))
    assert A.date_range("3 дня назад", today) == (date(2026, 12, 21), date(2026, 12, 22))
    assert A.date_range("Изменено: неделю назад", today) == (date(2026, 12, 12), date(2026, 12, 19))
    assert A.date_range("2 weeks ago", today) == (date(2026, 12, 5), date(2026, 12, 12))
    assert A.date_range("15 минут назад", today) == (date(2026, 12, 24), today)
    assert A.date_range("Отличная кофейня", today) is None and A.date_range("31 февраля", today) is None
    assert A.msk_date("2026-12-20T20:59:00Z") == date(2026, 12, 20) and A.msk_date(None) is None

    done = date(2026, 12, 22)
    assert A.date_flag(one(date(2026, 12, 21)), done) == "ok"  # день разницы — нормально
    assert A.date_flag(one(date(2026, 12, 19)), done) == "before"  # отзыв старше задания — похоже, чужой
    assert A.date_flag(one(date(2026, 12, 27)), done) == "after"
    assert A.date_flag(A.date_range("неделю назад", today), done) == "before"
    assert A.date_flag(A.date_range("2 дня назад", today), done) == "ok"
    assert A.date_flag(None, done) is None and A.date_flag(one(done), None) is None

    # одинаковый текст из пула у двоих: старый отзыв похож сильнее, но выбираем тот, что по дате сходится
    cands = [{"i": 0, "score": 97, "date": "10 декабря"}, {"i": 1, "score": 88, "date": "22 декабря"}, {"i": 2, "score": 95, "date": ""}]
    p = A.pick_match(cands, done, today)
    assert p["i"] == 1 and p["flag"] == "ok"
    assert A.pick_match(cands, None, today)["i"] == 0  # не знаем, когда сдан отчёт — самый похожий
    assert A.pick_match(cands[:1] + cands[2:], done, today)["i"] == 2  # без даты лучше, чем явно чужая дата
    assert "отзыв от 22.12, отчёт сдан 22.12" in A.date_note(p, done, today)
    p = A.pick_match(cands[:1], done, today)
    assert p["flag"] == "before" and "⚠ отзыв от 10.12 — раньше" in A.date_note(p, done, today)
    p = A.pick_match([{"i": 0, "score": 100, "date": "5 лет назад"}], date(2021, 6, 25), today)  # Google: только примерно
    assert p["flag"] == "ok" and "; отзыв 5 лет назад, отчёт сдан 25.06.2021" == A.date_note(p, date(2021, 6, 25), today)

    # лента «сначала новые» ушла в прошлое: последние отзывы старше задания на 3+ дня — дальше не листаем
    assert A.past_task(["18 декабря", "15 декабря", "14 декабря", "10 декабря"], done, today) == date(2026, 12, 18)
    assert A.past_task(["20 декабря", "15 декабря", "14 декабря"], done, today) is None  # 20-е ещё близко
    assert A.past_task(["15 декабря", "14 декабря"], done, today) is None  # мало дат — не уверены
    assert A.past_task(["15 декабря", "14 декабря", "10 декабря"], None, today) is None


def _ru(d) -> str:
    months = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря"]
    return f"{d.day} {months[d.month - 1]} {d.year}"


# лента как у Яндекса, но у каждого отзыва есть дата; t — порядок «по новизне»
DATED = FEED.replace("""'</div><div class="business-review-view__body-text">'""",
                     """'</div><span class="business-review-view__date">' + r.d + '</span><div class="business-review-view__body-text">'""")


async def dated_site(extra: list):
    import json
    from datetime import timedelta
    A = load_agent()
    today = A.today_msk()
    revs = [{"a": f"Гость {i}", "x": f"Обычный отзыв номер {i}, всё было неплохо, но ничего особенного.", "t": i,
             "d": _ru(today - timedelta(days=59 - i))} for i in range(60)]
    revs += [{"a": "Исполнитель", "x": x, "t": t, "d": _ru(today - timedelta(days=ago))} for x, t, ago in extra]
    page = DATED.replace("__REVIEWS__", json.dumps(revs, ensure_ascii=False))

    async def h(request):
        return web.Response(text=page, content_type="text/html")
    app = web.Application()
    app.router.add_get("/maps/org/kofe/555/reviews/", h)
    srv = TestServer(app)
    await srv.start_server()
    return srv, today


@pytest.mark.skipif(not HAVE_PW or os.environ.get("SKIP_BROWSER") == "1", reason="нет playwright/браузера")
async def test_check_text_compares_dates():
    from datetime import timedelta
    from playwright.async_api import async_playwright
    A = load_agent()
    url = "http://127.0.0.1:{}/maps/org/kofe/555/reviews/"
    async with async_playwright() as pw:
        b = await pw.chromium.launch()
        ctx = await b.new_context()
        try:
            # отзыв написан в день сдачи отчёта (3 дня назад) — «отзыв от …, отчёт сдан …»
            srv, today = await dated_site([(MINE, 56.5, 3)])
            done = f"{(today - timedelta(days=3)).isoformat()}T09:00:00Z"
            try:
                r = await A.check_text(ctx, url.format(srv.port), MINE, 100, 80, done_at=done)
                assert r["result"] == "found" and r["date_flag"] == "ok", r
                assert r["review_date"] == (today - timedelta(days=3)).isoformat() and "отчёт сдан" in r["note"], r
                # без времени сдачи — как раньше, только совпадение
                r = await A.check_text(ctx, url.format(srv.port), MINE, 100, 80)
                assert r["result"] == "found" and r["date_flag"] is None and "отчёт сдан" not in r["note"], r
            finally:
                await srv.close()
            # такой же текст, но отзыв на 5 дней старше задания — находим, но предупреждаем
            srv, today = await dated_site([(MINE, 56.5, 8)])
            try:
                r = await A.check_text(ctx, url.format(srv.port), MINE, 100, 80, done_at=done)
                assert r["result"] == "found" and r["date_flag"] == "before" and "⚠" in r["note"], r
            finally:
                await srv.close()
            # нужного отзыва нет, а похожий — только месячной давности: дальше даты задания не листаем
            srv, today = await dated_site([(MINE, 30.5, 29)])
            try:
                r = await A.check_text(ctx, url.format(srv.port), MINE, 100, 80, done_at=done)
                n = int(re.search(r"просмотрел (\d+)", r["note"]).group(1))
                assert r["result"] == "missing" and "старше задания" in r["note"] and n <= 30, r
            finally:
                await srv.close()
        finally:
            await b.close()
