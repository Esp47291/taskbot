"""Пробный доступ к парсеру: подписанная одноразовая ссылка только для проверенного пользователя Mini App."""
from __future__ import annotations

import hashlib
import hmac
import os
import time
from urllib.parse import parse_qs, urlsplit

from aiohttp.test_utils import TestClient, TestServer

os.environ.setdefault("BOT_TOKEN", "123456:TEST")
from aiogram import Bot  # noqa: E402

from bot import services as S  # noqa: E402
from bot.config import settings  # noqa: E402
from bot.db import make_sessionmaker  # noqa: E402
from bot.webapp import create_app  # noqa: E402
from conftest import fresh_engine  # noqa: E402
from test_flow import FakeSession  # noqa: E402
from test_webapp import TOKEN, init_data  # noqa: E402


async def test_parser_link():
    engine = await fresh_engine()
    sm = make_sessionmaker(engine)
    client = TestClient(TestServer(create_app(Bot(TOKEN, session=FakeSession()), sm, TOKEN)))
    await client.start_server()
    old = settings.PARSER_PORTAL_URL, settings.PARSER_PORTAL_SECRET

    async def call(uid, path, method="GET"):
        r = await client.request(method, path, headers={"X-Init-Data": init_data(uid)})
        return r.status, await r.json()

    try:
        settings.PARSER_PORTAL_URL, settings.PARSER_PORTAL_SECRET = "", ""
        st, me = await call(501, "/api/me")
        assert me["parser"] is False
        st, r = await call(501, "/api/parser-link", "POST")
        assert st == 404 and r["error"] == "parser_off"

        settings.PARSER_PORTAL_URL, settings.PARSER_PORTAL_SECRET = "https://leads.example.test/", "s3cr3t"
        # по умолчанию парсер выключен настройкой, даже если портал прописан
        st, me = await call(501, "/api/me")
        assert me["parser"] is False
        st, r = await call(501, "/api/parser-link", "POST")
        assert st == 404 and r["error"] == "parser_off"
        async with sm() as s:
            await S.set_setting(s, "parser_enabled", "1")
            await s.commit()
        st, me = await call(501, "/api/me")
        assert me["parser"] is True and "s3cr3t" not in str(me)  # ключ не уходит в Mini App
        r = await client.post("/api/parser-link")
        assert r.status == 401  # без initData ссылки нет
        st, r = await call(501, "/api/parser-link", "POST")
        assert st == 200
        u = urlsplit(r["url"])
        assert f"{u.scheme}://{u.netloc}{u.path}" == "https://leads.example.test/tg"
        q = {k: v[0] for k, v in parse_qs(u.query, keep_blank_values=True).items()}
        assert q["uid"] == "501" and q["name"] == "User501" and abs(int(q["ts"]) - time.time()) < 5
        want = hmac.new(b"s3cr3t", f"{q['uid']}|{q['ts']}|{q['name']}".encode(), hashlib.sha256).hexdigest()
        assert q["sig"] == want
        st, r2 = await call(502, "/api/parser-link", "POST")
        assert parse_qs(urlsplit(r2["url"]).query)["uid"] == ["502"]  # ссылка всегда на того, чей initData
    finally:
        settings.PARSER_PORTAL_URL, settings.PARSER_PORTAL_SECRET = old
        await client.close()
        await engine.dispose()
