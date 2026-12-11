"""Агент с настоящим браузером: забирает проверку, открывает страницу (отзывы догружаются скриптом), шлёт итог и скрин."""
from __future__ import annotations

import asyncio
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


@pytest.mark.skipif(not HAVE_PW or os.environ.get("SKIP_BROWSER") == "1", reason="нет playwright/браузера")
async def test_agent_end_to_end(tmp_path):
    settings.ADMIN_IDS = "1"
    engine = await fresh_engine()
    sm = make_sessionmaker(engine)
    bot = Bot(TOKEN, session=FakeSession())
    client = TestClient(TestServer(W.create_app(bot, sm, TOKEN)))
    await client.start_server()
    maps = await fake_maps()
    base = f"http://127.0.0.1:{maps.port}/maps/org/x/1/reviews/?reviews%5BpublicId%5D="
    try:
        async with sm() as s:
            s.add_all([User(id=1, full_name="Админ", role="admin"), User(id=50, full_name="Исп")])
            t = Task(title="Отзыв", category="Отзывы", price=Decimal(10), status="active", instruction="", proof_type="any")
            s.add(t)
            await s.flush()
            sub = Submission(task_id=t.id, user_id=50, reward=Decimal(10), status="approved",
                             started_at=S.utcnow(), submitted_at=S.utcnow(), reviewed_at=S.utcnow())
            s.add(sub)
            await s.flush()
            for pid in ("ok123456789", "deleted98765"):
                s.add(ReviewCheck(submission_id=sub.id, url=base + pid, platform="yandex", due_at=S.utcnow(), label="1d"))
            await S.set_setting(s, "review_checker", "agent")
            token = await RC.agent_token(s)
            await s.commit()
        # чужой токен — отказ
        r = await client.get("/agent/checks", headers={"X-Agent-Token": "wrong"})
        assert r.status == 401
        env = dict(os.environ, AGENT_SERVER=str(client.make_url("")), AGENT_TOKEN=token, AGENT_NAME="test-pc")
        work = tmp_path / "agent"
        work.mkdir()
        (work / "review_agent.py").write_text(AGENT.read_text(encoding="utf-8"), encoding="utf-8")
        src = (work / "review_agent.py").read_text(encoding="utf-8").replace("PAUSE = (20, 45)", "PAUSE = (0, 0)")
        (work / "review_agent.py").write_text(src, encoding="utf-8")
        proc = await asyncio.create_subprocess_exec(sys.executable, str(work / "review_agent.py"), "once", env=env,
                                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        out, _ = await asyncio.wait_for(proc.communicate(), 120)
        text = out.decode("utf-8", "ignore")
        assert proc.returncode == 0, text
        async with sm() as s:
            rows = (await s.execute(select(ReviewCheck).order_by(ReviewCheck.id))).scalars().all()
            assert [r.result for r in rows] == ["found", "missing"], text
            assert all(r.photo_id and r.agent == "test-pc" for r in rows)
            st = await RC.stats(s)
            assert st["checker"] == "agent" and st["agent_name"] == "test-pc"
    finally:
        await client.close()
        await maps.close()
        await engine.dispose()
