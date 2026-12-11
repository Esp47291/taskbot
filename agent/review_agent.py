"""Агент перепроверки отзывов для бота заданий.

Открывает ссылку на отзыв в настоящем браузере (Chromium через Playwright), ищет на странице этот отзыв,
делает скрин и отправляет результат на сервер бота. Работает на домашнем компьютере (Windows/macOS/Linux)
или в контейнере на сервере.

Установка (один раз):
    py -m pip install playwright
    py -m playwright install chromium

Команды:
    py review_agent.py login                    открыть браузер: пройти капчу / войти в Яндекс (cookies сохранятся)
    py review_agent.py test "ССЫЛКА"            проверить одну ссылку, сервер не нужен (скрин → test_shot.jpg)
    py review_agent.py test "ССЫЛКА" --visible  то же, но с видимым окном браузера
    py review_agent.py test "ССЫЛКА-НА-ЗАВЕДЕНИЕ" "ТЕКСТ ОТЗЫВА"   найти отзыв по тексту среди последних 100
    py review_agent.py setup АДРЕС ТОКЕН [ИМЯ]  запомнить адрес бота и токен (из админки бота)
    py review_agent.py once                     забрать проверки с сервера, проверить, отправить
    py review_agent.py loop 15                  повторять каждые 15 минут (окно не закрывать)
    py review_agent.py install 15               Windows: запускать сам каждые 15 минут, без окна

Настройки можно задать и переменными окружения: AGENT_SERVER, AGENT_TOKEN, AGENT_NAME, AGENT_HEADLESS=0.
"""

from __future__ import annotations

import asyncio
import json
import os
import platform
import random
import re
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

VERSION = "1.2"
HERE = Path(__file__).resolve().parent
DATA = Path(os.environ.get("AGENT_HOME") or HERE)  # где хранить настройки, журнал, профиль браузера и тестовый скрин
CONFIG = DATA / "review_agent.json"
LOG = DATA / "agent.log"
PROFILE = DATA / "agent_profile"  # cookies сохраняются между запусками — площадки реже показывают капчу
PER_RUN = 10
PAUSE = (20, 45)  # секунд между ссылками: медленно и вразнобой, как человек
WAIT_REVIEW = 15  # секунд ждём, пока страница догрузит отзывы

CAPTCHA_HINTS = ("showcaptcha", "smartcaptcha", "checkcaptcha", "captcha-page", "я не робот", "вы не робот",
                 "unusual traffic", "are you a robot", "подтвердите, что запросы отправляли вы")
GONE_HINTS = ("отзыв удалён", "отзыв удален", "отзыв скрыт", "отзыв не найден", "review not found",
              "review has been removed")
# признаки, что список отзывов на странице загрузился (тогда «отзыва нет» — правдоподобно)
REVIEW_LIST_SELECTORS = ("[class*='business-review-view']", "[class*='business-reviews-card-view__review']",
                         "[data-review-id]", "[itemprop='review']")


def log(msg: str) -> None:
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
    try:
        if sys.stdout:
            print(line, flush=True)
    except Exception:  # noqa: BLE001 — pythonw без консоли
        pass
    try:
        with LOG.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
        if LOG.stat().st_size > 2_000_000:  # лог не растёт бесконечно
            LOG.write_text(LOG.read_text(encoding="utf-8")[-500_000:], encoding="utf-8")
    except OSError:
        pass


def platform_of(url: str) -> str:
    u = urlparse(url)
    host, path = (u.hostname or "").lower(), u.path.lower()
    if ("yandex." in host or host.startswith("ya.ru")) and "/maps" in path or host.startswith("maps.yandex"):
        return "yandex"
    if "2gis." in host:
        return "2gis"
    if ("google." in host and "/maps" in path) or host in ("maps.app.goo.gl", "goo.gl", "maps.google.com"):
        return "google"
    return "other"


def review_marker(url: str) -> str | None:
    u = urlparse(url)
    for k, v in parse_qs(u.query).items():
        if unquote(k).lower() in ("reviews[publicid]", "review_id", "reviewid", "review") and v and len(v[0]) >= 6:
            return v[0]
    m = re.search(r"/reviews?/([A-Za-z0-9_-]{8,})", u.path)
    return m.group(1) if m else None


# ---------------------------------------------------------------- поиск отзыва по тексту на странице заведения
def norm_text(t: str) -> str:
    t = (t or "").lower().replace("ё", "е")
    return re.sub(r"\s+", " ", re.sub(r"[^\w]+", " ", t)).strip()


def fragments(text: str) -> list[str]:
    """Куски текста для поиска: начало (его видно даже в свёрнутом отзыве) и середина (если начало поменяли)."""
    words = norm_text(text).split()
    out = []

    def take(ws):
        frag = ""
        for w in ws:
            frag = (frag + " " + w).strip()
            if len(frag) >= 45:
                break
        return frag
    if words:
        out.append(take(words))
        if len(" ".join(words)) > 150:
            out.append(take(words[len(words) // 2:]))
    return [f for f in out if len(f) >= 20]


def reviews_page(url: str) -> str:
    u = urlparse(url)
    path = u.path
    if platform_of(url) == "yandex" and "/maps/org/" in path and "/reviews" not in path:
        return f"{u.scheme}://{u.netloc}{path.rstrip('/')}/reviews/"
    if platform_of(url) == "2gis" and "/firm/" in path and "/tab/reviews" not in path:
        return f"{u.scheme}://{u.netloc}{path.rstrip('/')}/tab/reviews"
    return url


JS_SCAN = """(frags) => {
  const norm = (s) => (s || '').toLowerCase().replace(/ё/g, 'е').replace(/[^\\p{L}\\p{N}_]+/gu, ' ').replace(/\\s+/g, ' ').trim();
  const cands = [...document.querySelectorAll('[class*="review" i], [itemprop="review"], [data-review-id]')]
    .filter((el) => (el.innerText || '').trim().length > 30);
  const leaves = cands.filter((el) => !cands.some((o) => o !== el && el.contains(o)));
  const cards = document.querySelectorAll('.business-review-view, [class*="business-reviews-card-view__review"], [itemprop="review"]');
  let hit = null;
  for (const el of leaves) { const t = norm(el.innerText); if (frags.some((f) => t.includes(f))) { hit = el; break; } }
  if (!hit && frags.some((f) => norm(document.body.innerText).includes(f))) hit = document.body;
  if (hit && hit !== document.body) {
    const card = hit.closest('.business-review-view, [class*="business-reviews-card-view__review"], [itemprop="review"]') || hit;
    card.scrollIntoView({ block: 'center' }); card.style.outline = '3px solid #e5484d'; card.style.outlineOffset = '4px';
  }
  return { count: Math.max(cards.length, leaves.length), found: !!hit };
}"""

JS_SCROLL = """() => {
  const rv = document.querySelectorAll('.business-review-view, [itemprop="review"], [class*="review" i]');
  if (rv.length) rv[rv.length - 1].scrollIntoView({ block: 'end' });
  const all = [...document.querySelectorAll('*')].filter((el) => {
    const cs = getComputedStyle(el); return /(auto|scroll)/.test(cs.overflowY) && el.scrollHeight > el.clientHeight + 50; });
  for (const el of all) el.scrollTop = el.scrollHeight;  // до самого низа — лента догружает следующие отзывы
  window.scrollTo(0, document.body.scrollHeight);
  const last = rv.length ? rv[rv.length - 1].getBoundingClientRect() : null;
  return last ? { x: Math.max(5, last.left + 20), y: Math.min(innerHeight - 5, Math.max(5, last.top + 10)) } : null;
}"""


async def sort_newest(page) -> bool:
    """Сортировка «По новизне» (Яндекс) — свежий отзыв окажется сверху."""
    for label in ("По умолчанию", "По релевантности", "Сначала полезные"):
        try:
            loc = page.get_by_text(label, exact=True).first
            if await loc.is_visible(timeout=1500):
                await loc.click()
                await page.wait_for_timeout(700)
                for opt in ("По новизне", "Сначала новые", "По дате"):
                    o = page.get_by_text(opt, exact=True).first
                    if await o.is_visible(timeout=1000):
                        await o.click()
                        await page.wait_for_timeout(2000)
                        return True
        except Exception:  # noqa: BLE001 — нет такого переключателя, ищем дальше
            continue
    return False


async def check_text(ctx, url: str, text: str, limit: int = 100, shot_path: Path | None = None) -> dict:
    """Открыть отзывы заведения и листать, пока не найдём наш текст или не просмотрим limit отзывов."""
    t0 = time.monotonic()
    frags = fragments(text)
    out = {"result": "error", "note": "", "http": None, "ms": 0, "shot": None, "where": ""}
    if not frags:
        out.update(result="unclear", note="текст отзыва слишком короткий для поиска")
        return out
    page = await ctx.new_page()
    try:
        resp = await page.goto(reviews_page(url), wait_until="domcontentloaded", timeout=45_000)
        out["http"] = resp.status if resp else None
        await page.wait_for_timeout(2500)
        if "/reviews" not in page.url and "/maps/org/" in page.url:  # короткая ссылка раскрылась в карточку
            await page.goto(reviews_page(page.url), wait_until="domcontentloaded", timeout=45_000)
            await page.wait_for_timeout(2500)
        low = (await page.content()).lower()
        if out["http"] in (403, 429) or "captcha" in page.url.lower() or any(h in low for h in CAPTCHA_HINTS):
            out.update(result="captcha", note=f"площадка не пустила / капча (HTTP {out['http']})")
        else:
            sorted_new = await sort_newest(page)
            seen, stale, res = -1, 0, {"count": 0, "found": False}
            for _ in range(80):
                res = await page.evaluate(JS_SCAN, frags)
                if res["found"] or res["count"] >= limit:
                    break
                stale = stale + 1 if res["count"] <= seen else 0
                seen = max(seen, res["count"])
                if stale >= 4:  # лента больше не грузится
                    break
                pos = await page.evaluate(JS_SCROLL)
                if pos:  # и колесом мыши над лентой — некоторые площадки грузят дальше только так
                    try:
                        await page.mouse.move(pos["x"], pos["y"])
                        await page.mouse.wheel(0, 1500)
                    except Exception:  # noqa: BLE001
                        pass
                await page.wait_for_timeout(1300)
            n = res["count"]
            order = "сначала новые" if sorted_new else "порядок площадки"
            if res["found"]:
                out.update(result="found", note=f"текст найден среди {n} отзывов ({order})")
                await page.wait_for_timeout(600)
            elif n >= 5:
                out.update(result="missing", note=f"просмотрел {n} отзывов ({order}) — такого текста нет")
            else:
                out.update(result="unclear", note=f"отзывы не загрузились ({n} на странице)")
            out["where"] = f"отзывов просмотрено: {n}, искали: «{frags[0]}»"
        try:
            out["shot"] = await page.screenshot(type="jpeg", quality=70)
            if shot_path:
                shot_path.write_bytes(out["shot"])
        except Exception:  # noqa: BLE001
            pass
    except Exception as e:  # noqa: BLE001
        out.update(result="error", note=f"{type(e).__name__}: {str(e)[:120]}")
    finally:
        out["ms"] = int((time.monotonic() - t0) * 1000)
        await page.close()
    return out


# ---------------------------------------------------------------- проверка по ссылке на отзыв
async def check(ctx, url: str, marker: str | None = None, shot_path: Path | None = None) -> dict:
    """{result, note, http, ms, shot(bytes|None), where}"""
    t0 = time.monotonic()
    marker = marker or review_marker(url)
    out = {"result": "error", "note": "", "http": None, "ms": 0, "shot": None, "where": ""}
    net_hits: list[str] = []
    net_reviews = [0]
    page = await ctx.new_page()

    async def on_response(resp):
        try:
            if resp.request.resource_type not in ("xhr", "fetch", "document"):
                return
            ct = (resp.headers or {}).get("content-type", "")
            if not any(x in ct for x in ("json", "text", "javascript")):
                return
            body = await resp.text()
            if marker and marker in body:
                net_hits.append(urlparse(resp.url).path[:60])
            if resp.request.resource_type in ("xhr", "fetch") and (
                    "review" in urlparse(resp.url).path.lower() or '"reviews"' in body[:200_000]):
                net_reviews[0] += 1
        except Exception:  # noqa: BLE001 — ответ мог уже закрыться
            pass
    page.on("response", lambda r: asyncio.ensure_future(on_response(r)))
    try:
        resp = await page.goto(url, wait_until="domcontentloaded", timeout=45_000)
        out["http"] = resp.status if resp else None
        found_dom = False
        for _ in range(WAIT_REVIEW):
            await page.wait_for_timeout(1000)
            if "captcha" in page.url.lower():
                break
            html = await page.content()
            if marker and marker in html:
                found_dom = True
                break
            if net_hits:
                break
        await page.wait_for_timeout(1500)
        html = await page.content()
        text = (await page.inner_text("body"))[:300_000].lower() if await page.query_selector("body") else ""
        low = html.lower()
        found_dom = found_dom or bool(marker and marker in html)
        list_loaded = 0
        for sel in REVIEW_LIST_SELECTORS:
            try:
                list_loaded = max(list_loaded, len(await page.query_selector_all(sel)))
            except Exception:  # noqa: BLE001
                pass
        title = (await page.title())[:60]
        if out["http"] in (404, 410):
            out.update(result="gone", note=f"HTTP {out['http']}")
        elif out["http"] in (403, 429):
            out.update(result="captcha", note=f"площадка не пустила (HTTP {out['http']}) — с этого адреса проверять не выйдет")
        elif "captcha" in page.url.lower() or any(h in low or h in text for h in CAPTCHA_HINTS):
            out.update(result="captcha", note="площадка показала капчу")
        elif found_dom or net_hits:
            where = "страница" if found_dom else "данные страницы"
            out.update(result="found", note=f"отзыв найден ({where})", where="dom" if found_dom else "net:" + net_hits[0])
        elif any(h in text for h in GONE_HINTS):
            out.update(result="gone", note="площадка пишет, что отзыв удалён")
        elif not marker:
            out.update(result="unclear", note="в ссылке нет номера отзыва")
        elif list_loaded >= 3 or net_reviews[0]:
            out.update(result="missing", note=f"отзывы загрузились ({list_loaded} на странице), этого среди них нет")
        else:
            out.update(result="unclear", note=f"страница не догрузила отзывы ({title})")
        out["where"] = out["where"] or f"список отзывов: {list_loaded}, ответов с отзывами: {net_reviews[0]}"
        try:
            out["shot"] = await page.screenshot(type="jpeg", quality=70)
            if shot_path:
                shot_path.write_bytes(out["shot"])
        except Exception:  # noqa: BLE001
            pass
    except Exception as e:  # noqa: BLE001
        out.update(result="error", note=f"{type(e).__name__}: {str(e)[:120]}")
    finally:
        out["ms"] = int((time.monotonic() - t0) * 1000)
        await page.close()
    return out


async def open_browser(pw, headless: bool, minimized: bool = False):
    """Обычный браузер со своим профилем: площадки режут невидимые (headless) браузеры, а видимый с cookies
    выглядит как человек. Капчу, если она всё же появится, проходишь сам командой login — профиль её запомнит."""
    PROFILE.mkdir(parents=True, exist_ok=True)
    args = ["--disable-blink-features=AutomationControlled", "--no-first-run", "--no-default-browser-check"]
    if minimized and not headless:
        args.append("--start-minimized")
    opts = dict(headless=headless, locale="ru-RU", timezone_id="Europe/Moscow",
                viewport=None if not headless else {"width": 1280, "height": 900},
                ignore_default_args=["--enable-automation"], args=args)
    for channel in ("chrome", "msedge", None):  # свой Chrome на ПК выглядит естественнее встроенного
        try:
            kw = dict(opts, channel=channel) if channel else opts
            return await pw.chromium.launch_persistent_context(str(PROFILE), **kw)
        except Exception:  # noqa: BLE001 — такого браузера нет, пробуем следующий
            continue
    raise RuntimeError("Не нашёл браузер. Выполни: py -m playwright install chromium")


# ---------------------------------------------------------------- связь с сервером бота
def load_config() -> dict:
    cfg = {}
    if CONFIG.exists():
        try:
            cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
        except ValueError:
            pass
    for key, env in (("server", "AGENT_SERVER"), ("token", "AGENT_TOKEN"), ("name", "AGENT_NAME")):
        if os.environ.get(env):
            cfg[key] = os.environ[env]
    if os.environ.get("AGENT_HEADLESS") == "0":
        cfg["headless"] = False
    cfg.setdefault("name", platform.node()[:30] or "agent")
    cfg.setdefault("headless", os.name != "nt")  # на компьютере с Windows — видимое окно
    cfg.setdefault("minimized", True)
    cfg.setdefault("per_run", PER_RUN)
    return cfg


def api(cfg: dict, method: str, path: str, fields: dict | None = None, shot: bytes | None = None):
    url = cfg["server"].rstrip("/") + path
    headers = {"X-Agent-Token": cfg["token"], "X-Agent-Name": cfg["name"], "User-Agent": f"review-agent/{VERSION}"}
    data = None
    if method == "POST":
        boundary = uuid.uuid4().hex
        parts = []
        for k, v in (fields or {}).items():
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{"" if v is None else v}\r\n'
                         .encode("utf-8"))
        if shot:
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="shot"; filename="shot.jpg"\r\n'
                         f"Content-Type: image/jpeg\r\n\r\n".encode() + shot + b"\r\n")
        parts.append(f"--{boundary}--\r\n".encode())
        data = b"".join(parts)
        headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode("utf-8") or "{}")


async def run_once(cfg: dict) -> int:
    if not cfg.get("server") or not cfg.get("token"):
        log("Нет адреса или токена. Сначала: py review_agent.py setup АДРЕС ТОКЕН")
        return 2
    try:
        got = api(cfg, "GET", f"/agent/checks?limit={int(cfg.get('per_run') or PER_RUN)}")
    except urllib.error.HTTPError as e:
        log(f"Сервер ответил {e.code}" + (" — неверный токен, скопируй заново из админки" if e.code == 401 else ""))
        return 1
    except Exception as e:  # noqa: BLE001
        log(f"Нет связи с сервером: {e}")
        return 1
    checks = got.get("checks", [])
    if got.get("checker") == "server":
        log("В админке выбран режим «проверяет сервер» — агенту работы нет. Переключи на «агент».")
        return 0
    if not checks:
        log("Проверок пока нет")
        return 0
    from playwright.async_api import async_playwright
    async with async_playwright() as pw:
        ctx = await open_browser(pw, cfg.get("headless", True), cfg.get("minimized", True))
        captchas = 0
        try:
            for i, c in enumerate(checks):
                if captchas >= 2:  # площадка упёрлась — не долбим дальше, остальное вернётся в очередь
                    log("Две капчи подряд — остальные проверки в следующий раз. Запусти login.bat и пройди капчу.")
                    break
                if i:
                    await asyncio.sleep(random.uniform(*PAUSE))
                if c.get("mode") == "text" and c.get("text"):
                    r = await check_text(ctx, c["url"], c["text"], int(c.get("limit") or 100))
                else:
                    r = await check(ctx, c["url"], c.get("marker"))
                captchas = captchas + 1 if r["result"] == "captcha" else 0
                log(f"#{c['id']} {c['platform']} {r['result']} — {r['note']} ({r['ms']} мс)")
                try:
                    api(cfg, "POST", f"/agent/checks/{c['id']}",
                        {"result": r["result"], "note": r["note"], "http": r["http"], "ms": r["ms"]}, r["shot"])
                except Exception as e:  # noqa: BLE001 — сервер вернёт проверку в очередь через 20 минут
                    log(f"Не отправил результат #{c['id']}: {e}")
        finally:
            await ctx.close()
    return 0


async def run_login() -> None:
    """Открыть карты в профиле агента: если есть капча — пройти; можно войти в Яндекс. Закрой окно — готово."""
    from playwright.async_api import async_playwright
    async with async_playwright() as pw:
        ctx = await open_browser(pw, False)
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        await page.goto("https://yandex.ru/maps/", wait_until="domcontentloaded", timeout=60_000)
        print("Браузер открыт. Если видишь капчу — пройди её. Можно войти в свой Яндекс-аккаунт.")
        print("Когда карта нормально откроется — просто закрой окно браузера.")
        closed = asyncio.Event()
        ctx.on("close", lambda *_: closed.set())
        page.on("close", lambda *_: closed.set())
        await closed.wait()
        try:
            await ctx.close()
        except Exception:  # noqa: BLE001
            pass
    print("Готово, cookies сохранены.")


async def run_test(url: str, visible: bool, text: str | None = None, limit: int = 100) -> None:
    from playwright.async_api import async_playwright
    shot = DATA / "test_shot.jpg"
    cfg = load_config()
    async with async_playwright() as pw:
        ctx = await open_browser(pw, cfg.get("headless", True) and not visible, False)
        try:
            r = await (check_text(ctx, url, text, limit, shot_path=shot) if text else check(ctx, url, shot_path=shot))
        finally:
            await ctx.close()
    print(f"\nПлощадка:  {platform_of(url)}")
    print(f"Ищу по тексту: {fragments(text)}" if text else f"Номер отзыва в ссылке: {review_marker(url) or 'нет'}")
    print(f"ИТОГ:      {r['result']} — {r['note']}")
    print(f"HTTP {r['http']}, {r['ms']} мс; {r['where']}")
    print(f"Скрин:     {shot if shot.exists() else 'не получился'}\n")


def install_windows(minutes: int) -> None:
    if os.name != "nt":
        print("Автозапуск этой командой — только для Windows. На Linux/macOS используй cron: */15 * * * * "
              f"cd {HERE} && python3 review_agent.py once")
        return
    import shutil
    import subprocess
    pyw = shutil.which("pyw") or shutil.which("pythonw") or sys.executable.replace("python.exe", "pythonw.exe")
    cmd = f'"{pyw}" "{HERE / "review_agent.py"}" once'
    r = subprocess.run(["schtasks", "/Create", "/TN", "ReviewAgent", "/SC", "MINUTE", "/MO", str(minutes),
                        "/TR", cmd, "/F"], capture_output=True, text=True)
    print(r.stdout or r.stderr)
    if r.returncode == 0:
        print(f"Готово: проверка будет запускаться каждые {minutes} мин, пока ты вошёл в Windows. Журнал: {LOG}")
        print("Убрать автозапуск: schtasks /Delete /TN ReviewAgent /F")


def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        pass
    args = sys.argv[1:]
    if not args:
        print(__doc__)
        return
    cmd = args[0]
    if cmd == "login":
        asyncio.run(run_login())
    elif cmd == "test" and len(args) >= 2:
        rest = [a for a in args[2:] if not a.startswith("--")]
        asyncio.run(run_test(args[1], "--visible" in args, rest[0] if rest else None))
    elif cmd == "setup" and len(args) >= 3:
        cfg = {"server": args[1].rstrip("/"), "token": args[2], "name": (args[3] if len(args) > 3 else platform.node())[:30]}
        CONFIG.write_text(json.dumps(cfg, ensure_ascii=False, indent=1), encoding="utf-8")
        try:
            r = api(load_config(), "GET", "/agent/ping")
            print(f"Связь с ботом есть. Сейчас проверяет: {'агент' if r.get('checker') == 'agent' else 'сервер'}.")
        except Exception as e:  # noqa: BLE001
            print(f"Настройки сохранены, но связи с ботом нет: {e}")
    elif cmd == "once":
        sys.exit(asyncio.run(run_once(load_config())))
    elif cmd == "loop":
        minutes = int(args[1]) if len(args) > 1 else 15
        log(f"Агент запущен, проверка каждые {minutes} мин")
        while True:
            try:
                asyncio.run(run_once(load_config()))
            except Exception as e:  # noqa: BLE001
                log(f"Сбой: {e}")
            time.sleep(minutes * 60 + random.uniform(-60, 60))
    elif cmd == "install":
        install_windows(int(args[1]) if len(args) > 1 else 15)
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
