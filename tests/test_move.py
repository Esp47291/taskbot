"""Переезд на другой сервер: копия скрипта Telegram переживает перезапуск и недоступный telegram.org,
настройки для сервера в России подключаются одной строкой, move.sh без синтаксических ошибок."""
from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

os.environ.setdefault("BOT_TOKEN", "123456:TEST")
from bot import webapp as W  # noqa: E402
from bot.config import settings  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
GOOD = b"window.Telegram={WebApp:{}};" + b"/*" + b" " * 20000 + b"*/"


async def test_tg_js_copy_survives_restart_and_no_telegram(tmp_path, monkeypatch):
    copy = tmp_path / "tg-web-app.js"
    monkeypatch.setattr(settings, "TG_JS_FILE", str(copy))
    calls = []

    # «telegram.org»: сначала отдаёт скрипт, потом недоступен
    async def serve(request):
        calls.append(1)
        if request.app["down"]:
            raise web.HTTPServiceUnavailable()
        return web.Response(body=GOOD, content_type="application/javascript")

    tg = web.Application()
    tg["down"] = False
    tg.router.add_get("/js/telegram-web-app.js", serve)
    tg_client = TestClient(TestServer(tg))
    await tg_client.start_server()
    monkeypatch.setattr(W, "TG_JS_URL", str(tg_client.make_url("/js/telegram-web-app.js")))

    app = web.Application()
    app.router.add_get("/tg.js", W.tg_js)
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        # первая загрузка: скачали и сохранили копию рядом с фото
        W._tg_js.update(body=None, at=0.0, retry=0.0)
        resp = await client.get("/tg.js")
        assert resp.status == 200 and await resp.read() == GOOD
        assert copy.read_bytes() == GOOD

        # «перезапуск» на сервере, где telegram.org не открывается: копия с диска, без ожидания и без перенаправления
        tg["down"] = True
        W._tg_js.update(body=None, at=0.0, retry=0.0)
        W.load_tg_js_copy()
        assert W._tg_js["body"] == GOOD
        resp = await client.get("/tg.js", allow_redirects=False)
        assert resp.status == 200 and await resp.read() == GOOD

        # копия устарела: отдаём её сразу, свежую пробуем в фоне, и не чаще раза в полчаса
        W._tg_js.update(at=time.time() - W.TG_JS_TTL - 10, retry=0.0)
        n = len(calls)
        started = time.monotonic()
        resp = await client.get("/tg.js", allow_redirects=False)
        assert resp.status == 200 and await resp.read() == GOOD
        assert time.monotonic() - started < 2
        await asyncio.sleep(0.2)
        assert len(calls) == n + 1  # одна фоновая попытка
        for _ in range(3):
            assert (await client.get("/tg.js")).status == 200
        assert len(calls) == n + 1  # остальные ждут полчаса
        assert W._tg_js["retry"] > time.time() + W.TG_JS_RETRY - 60
    finally:
        W._tg_js.update(body=None, at=0.0, retry=0.0)
        await client.close()
        await tg_client.close()


def test_ru_override_adds_telegram_address(tmp_path):
    text = (ROOT / "docker-compose.ru.yml").read_text(encoding="utf-8")
    assert text.count('"api.telegram.org:${TG_API_IP:?') == 2  # бот и watchdog
    if not shutil.which("docker"):
        pytest.skip("нет docker")
    for name in ("docker-compose.yml", "docker-compose.ru.yml"):
        shutil.copy(ROOT / name, tmp_path / name)

    def config(env: str) -> str:
        (tmp_path / ".env").write_text("POSTGRES_PASSWORD=x\nCOMPOSE_PROFILES=\n" + env, encoding="utf-8")
        r = subprocess.run(["docker", "compose", "config"], cwd=tmp_path, capture_output=True, text=True, timeout=60,
                           env={k: v for k, v in os.environ.items() if not k.startswith("COMPOSE_")})
        assert r.returncode == 0, r.stderr
        return r.stdout

    # так .env выглядит на сервере в России после move.sh
    out = config("COMPOSE_FILE=docker-compose.yml:docker-compose.ru.yml\nTG_API_IP=149.154.167.220\n")
    assert out.count("api.telegram.org") == 2 and "149.154.167.220" in out
    assert "api.telegram.org" not in config("")  # на остальных серверах ничего не меняется


@pytest.mark.parametrize("runner", ["here", "remote"])
def test_move_inner_script_is_not_eaten_by_stdin(runner):
    """docker compose exec -T читает stdin: раньше он забирал остаток скрипта, и new-start обрывался с кодом 0."""
    lines = (ROOT / "move.sh").read_text(encoding="utf-8").splitlines()
    funcs = "\n".join(x for x in lines if x.startswith(("WHOLE=", "remote()", "here()")))
    # on_new вместо ssh: команда одной строкой уходит в оболочку «нового сервера»
    head = "set -Eeuo pipefail\nDIR=/opt/x PORT=1 DOMAIN=d.example PROJ=p\non_new() { bash -c \"$*\"; }\n" + funcs + "\n"

    def run(inner: str):
        return subprocess.run(["bash", "-c", head + f"{runner} <<'EOS'\n{inner}\nEOS\n"],
                              capture_output=True, text=True, timeout=30)

    r = run('set -e\ncat >/dev/null\necho "дошли $DIR $PORT $DOMAIN $PROJ"')
    assert r.returncode == 0 and r.stdout.strip() == "дошли /opt/x 1 d.example p", r.stderr
    assert run("set -e\ncat >/dev/null\nexit 7").returncode == 7  # ошибка внутри не теряется


def test_move_script_is_valid():
    script = ROOT / "move.sh"
    assert subprocess.run(["bash", "-n", str(script)]).returncode == 0
    r = subprocess.run(["bash", str(script)], capture_output=True, text=True)
    assert r.returncode == 1 and "move.sh new-check" in r.stdout  # без параметров — подсказка
    if shutil.which("shellcheck"):
        sc = subprocess.run(["shellcheck", "-S", "warning", str(script), str(ROOT / "deploy.sh")],
                            capture_output=True, text=True)
        assert sc.returncode == 0, sc.stdout
