"""Выгрузка отчётов: цвет статуса отзыва, Excel в чат с ботом, живая CSV-ссылка для Google Таблиц."""
from __future__ import annotations

import csv
import io
import os
from datetime import timedelta
from decimal import Decimal

os.environ.setdefault("BOT_TOKEN", "123456:TEST")

from aiohttp.test_utils import TestClient, TestServer  # noqa: E402
from aiogram import Bot  # noqa: E402
from openpyxl import load_workbook  # noqa: E402

from bot import export as EX  # noqa: E402
from bot import services as S  # noqa: E402
from bot import webapp as W  # noqa: E402
from bot.config import settings  # noqa: E402
from bot.db import ReviewCheck, Submission, Task, User, make_sessionmaker  # noqa: E402
from conftest import fresh_engine  # noqa: E402
from test_flow import FakeSession  # noqa: E402
from test_webapp import TOKEN, init_data  # noqa: E402

ADMIN, MAN, MAN2, WK = 1, 300, 301, 900
ORG = "https://yandex.ru/maps/org/kofe/555/"
TXT = "Отличная кофейня у дома, капучино вкусный, бариста приветливый, приду ещё"


async def test_export_colors_xlsx_and_csv_link():
    settings.ADMIN_IDS = str(ADMIN)
    old_url, settings.WEBAPP_URL = settings.WEBAPP_URL, "https://bot.example"
    engine = await fresh_engine()
    sm = make_sessionmaker(engine)
    tg = FakeSession()
    bot = Bot(TOKEN, session=tg)
    client = TestClient(TestServer(W.create_app(bot, sm, TOKEN)))
    await client.start_server()

    async def call(uid, method, path, **kw):
        resp = await client.request(method, path, headers={"X-Init-Data": init_data(uid)}, **kw)
        return resp.status, await resp.json()
    try:
        now = S.utcnow()
        async with sm() as s:
            s.add_all([User(id=ADMIN, full_name="Админ", role="admin"), User(id=MAN, full_name="Маша", role="manager"),
                       User(id=MAN2, full_name="Петя", role="manager"), User(id=WK, full_name="Иван", username="ivan")])
            ac = Task(title="Отзыв о кофейне", category="Отзывы", price=Decimal(100), status="active", instruction="",
                      proof_type="any", created_by=MAN, ac_url=ORG, ac_text=TXT)
            plain = Task(title="Опрос", category="Опросы", price=Decimal(20), status="active", instruction="",
                         proof_type="any", created_by=MAN2)
            s.add_all([ac, plain])
            await s.flush()

            def sub(task, status, hours_ago, **kw):
                x = Submission(task_id=task.id, user_id=WK, reward=task.price, status=status,
                               started_at=now - timedelta(hours=hours_ago + 1), submitted_at=now - timedelta(hours=hours_ago), **kw)
                s.add(x)
                return x
            fresh = sub(ac, "submitted", 10)                     # 🟡 отлёжка
            found = sub(ac, "submitted", 80)                     # 🟢 нашли
            lost = sub(ac, "submitted", 100)                     # 🔴 не нашли за 3 дня
            waiting = sub(ac, "submitted", 75)                   # 🟡 агент ещё не проверил
            gone = sub(ac, "approved", 200, autocheck_gone_at=now)  # 🔴 пропал после принятия
            rej = sub(plain, "rejected", 5)                      # 🔴 отклонён
            ok = sub(plain, "approved", 5)                       # 🟢 принят (без автопроверки)
            await s.flush()
            for x, res, sc in ((found, "found", 91), (lost, "missing", None)):
                s.add(ReviewCheck(submission_id=x.id, url=ORG, platform="yandex", mode="text", text=TXT, label="72h",
                                  due_at=now, result=res, score=sc, checked_at=now - timedelta(hours=1)))
            await s.commit()
            ids = {"fresh": fresh.id, "found": found.id, "lost": lost.id, "waiting": waiting.id, "gone": gone.id,
                   "rej": rej.id, "ok": ok.id}

        async with sm() as s:
            rows = await EX.collect(s, "all", 30)
        by = {r["values"][-1]: r for r in rows}
        want = {"fresh": "yellow", "found": "green", "lost": "red", "waiting": "yellow", "gone": "red", "rej": "red", "ok": "green"}
        assert {k: by[v]["color"] for k, v in ids.items()} == want
        assert by[ids["fresh"]]["values"][1].startswith("🟡 Отлёжка")
        assert "91%" in by[ids["found"]]["values"][1] and "можно принимать" in by[ids["found"]]["values"][1]
        assert by[ids["lost"]]["values"][1].startswith("🔴 Не найден за 3 дн.")

        # менеджер выгружает только свои задания; Excel приходит в чат с ботом
        st, r = await call(MAN, "POST", "/api/staff/export/send", json={"days": 30, "view": "all"})
        assert st == 200 and r["rows"] == 5 and r["green"] == 1 and r["red"] == 2
        docs = [m for m in tg.calls if type(m).__name__ == "SendDocument" and m.chat_id == MAN]
        assert docs and "🟢 можно платить: 1" in docs[-1].caption
        wb = load_workbook(io.BytesIO(docs[-1].document.data))
        ws = wb.active
        assert ws.max_row == 6 and ws["B1"].value == "Статус отзыва"
        fills = {ws.cell(row=i, column=13).value: ws.cell(row=i, column=2).fill.fgColor.rgb for i in range(2, 7)}
        assert fills[ids["found"]].endswith("C6EFCE") and fills[ids["lost"]].endswith("FFC7CE") and fills[ids["fresh"]].endswith("FFEB9C")

        # живая ссылка для Google Таблиц: CSV по ключу; менеджеру — только его, админу — все
        st, lk = await call(MAN, "GET", "/api/staff/export/link")
        assert lk["formula"].startswith('=IMPORTDATA("https://bot.example/export/reports.csv?key=')
        key = lk["csv"].split("key=")[1].split("&")[0]
        resp = await client.get(f"/export/reports.csv?key={key}&days=30&view=all")
        assert resp.status == 200
        got = list(csv.reader(io.StringIO(await resp.text())))
        assert got[0][1] == "Статус отзыва" and len(got) == 6
        _, alk = await call(ADMIN, "GET", "/api/staff/export/link")
        akey = alk["csv"].split("key=")[1].split("&")[0]
        resp = await client.get(f"/export/reports.csv?key={akey}")
        assert len(list(csv.reader(io.StringIO(await resp.text())))) == 8
        resp = await client.get(f"/export/reports.xlsx?key={akey}&view=managers")
        assert resp.status == 200 and resp.headers["Content-Type"].startswith("application/vnd.openxmlformats")
        # чужой / старый ключ не работает; исполнитель ключа не получит
        assert (await client.get("/export/reports.csv?key=nope")).status == 403
        await call(MAN, "POST", "/api/staff/export/link", json={"renew": True})
        assert (await client.get(f"/export/reports.csv?key={key}")).status == 403
        assert (await call(WK, "GET", "/api/staff/export/link"))[0] == 403
    finally:
        await client.close()
        await engine.dispose()
        settings.WEBAPP_URL = old_url
