"""Агент автопроверки отзывов на Яндекс Картах (для бота заданий).

Раз в час забирает у бота проверки, открывает отзывы заведения в обычном браузере, ставит «По новизне»,
листает последние 50–200 и ищет текст отзыва по сходству (опечатки и мелкие правки не мешают).
Скрин найденного отзыва уходит боту — на компьютере ничего не сохраняется, кроме настроек и профиля
браузера (cookies, чтобы Яндекс реже показывал капчу).

Команды:
    py review_agent.py setup АДРЕС ТОКЕН [ИМЯ]   подключить к боту
    py review_agent.py once                      проверить очередь сейчас
    py review_agent.py login                     открыть браузер агента: пройти капчу / войти в Яндекс
    py review_agent.py test "ССЫЛКА" "ТЕКСТ"     найти отзыв по тексту на странице заведения (ничего не отправляет)
    py review_agent.py install 60                Windows: запускать сам раз в 60 минут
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
from urllib.parse import urlparse

VERSION = "2.0"
HERE = Path(__file__).resolve().parent
DATA = Path(os.environ.get("AGENT_HOME") or HERE)
CONFIG = DATA / "review_agent.json"
LOG = DATA / "agent.log"
PROFILE = DATA / "agent_profile"
PER_RUN = 10
PAUSE = (20, 45)  # секунд между заведениями: медленно и вразнобой, как человек

CAPTCHA_HINTS = ("showcaptcha", "smartcaptcha", "checkcaptcha", "captcha-page", "я не робот", "вы не робот",
                 "подтвердите, что запросы отправляли вы")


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
        if LOG.stat().st_size > 1_000_000:
            LOG.write_text(LOG.read_text(encoding="utf-8")[-300_000:], encoding="utf-8")
    except OSError:
        pass


def norm_text(t: str) -> str:
    t = (t or "").lower().replace("ё", "е")
    return re.sub(r"\s+", " ", re.sub(r"[^\w]+", " ", t)).strip()


def reviews_page(url: str) -> str:
    u = urlparse(url)
    m = re.search(r"(/maps/org/(?:[^/]+/)?\d+)", u.path)
    if m and "/reviews" not in u.path:
        return f"{u.scheme or 'https'}://{u.netloc or 'yandex.ru'}{m.group(1)}/reviews/"
    return url


# Сходство: триграммы символов (коэффициент Дайса) по лучшему «окну» текста отзыва. Опечатка, пропущенная
# запятая или лишнее слово снижают сходство на пару процентов; чужой отзыв даёт 20–50%.
JS_SCAN = r"""([T, minScore]) => {
  const norm = (s) => (s || '').toLowerCase().replace(/ё/g, 'е').replace(/[^\p{L}\p{N}_]+/gu, ' ').replace(/\s+/g, ' ').trim();
  const grams = (s) => { const m = new Map(), t = ' ' + s + ' '; for (let i = 0; i < t.length - 2; i++) { const g = t.slice(i, i + 3); m.set(g, (m.get(g) || 0) + 1); } return m; };
  const cache = new Map();
  const dice = (a, b) => {
    if (!a || !b) return 0;
    let A = cache.get(a); if (!A) { A = grams(a); cache.set(a, A); }
    const B = grams(b);
    let inter = 0, na = 0, nb = 0;
    for (const v of A.values()) na += v; for (const v of B.values()) nb += v;
    for (const [g, v] of A) inter += Math.min(v, B.get(g) || 0);
    return 2 * inter / (na + nb);
  };
  const best = (R) => {
    if (R.length < 30) return 0;
    if (R.length <= T.length) return Math.max(dice(T, R), R.length >= 40 ? dice(T.slice(0, R.length), R) : 0);
    let b = 0; const step = Math.max(10, Math.floor(T.length / 4));
    for (let i = 0; i <= R.length - T.length + step; i += step) b = Math.max(b, dice(T, R.slice(i, i + T.length)));
    return b;
  };
  const cards = [...document.querySelectorAll('.business-review-view, [class*="business-reviews-card-view__review"], [itemprop="review"]')];
  const cands = [...document.querySelectorAll('[class*="review" i], [itemprop="review"]')].filter((el) => (el.innerText || '').trim().length > 30);
  const leaves = cands.filter((el) => !cands.some((o) => o !== el && el.contains(o)));
  let top = 0, hit = null;
  for (const el of leaves) { const s = best(norm(el.innerText)); if (s > top) { top = s; hit = el; } }
  const found = top >= minScore;
  if (found && hit) {
    const card = hit.closest('.business-review-view, [class*="business-reviews-card-view__review"], [itemprop="review"]') || hit;
    card.scrollIntoView({ block: 'center' }); card.style.outline = '3px solid #e5484d'; card.style.outlineOffset = '4px';
  }
  return { count: Math.max(cards.length, leaves.length), found, score: Math.round(top * 100) };
}"""

JS_SCROLL = r"""() => {
  const rv = document.querySelectorAll('.business-review-view, [itemprop="review"], [class*="review" i]');
  if (rv.length) rv[rv.length - 1].scrollIntoView({ block: 'end' });
  const all = [...document.querySelectorAll('*')].filter((el) => {
    const cs = getComputedStyle(el); return /(auto|scroll)/.test(cs.overflowY) && el.scrollHeight > el.clientHeight + 50; });
  for (const el of all) el.scrollTop = el.scrollHeight;
  window.scrollTo(0, document.body.scrollHeight);
  const last = rv.length ? rv[rv.length - 1].getBoundingClientRect() : null;
  return last ? { x: Math.max(5, last.left + 20), y: Math.min(innerHeight - 5, Math.max(5, last.top + 10)) } : null;
}"""


async def sort_newest(page) -> bool:
    """Сортировка «По новизне» — свежий отзыв окажется наверху."""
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
        except Exception:  # noqa: BLE001
            continue
    return False


async def check_text(ctx, url: str, text: str, limit: int = 100, min_sim: int = 80) -> dict:
    """Открыть отзывы заведения и листать, пока не найдём текст или не просмотрим limit отзывов."""
    t0 = time.monotonic()
    T = norm_text(text)[:600]
    out = {"result": "error", "note": "", "http": None, "ms": 0, "shot": None, "score": None}
    if len(T) < 25:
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
            out.update(result="captcha", note=f"Яндекс показал капчу (HTTP {out['http']}) — запусти login и пройди её")
        else:
            sorted_new = await sort_newest(page)
            seen, stale, res = -1, 0, {"count": 0, "found": False, "score": 0}
            for _ in range(80):
                res = await page.evaluate(JS_SCAN, [T, min_sim / 100])
                if res["found"] or res["count"] >= limit:
                    break
                stale = stale + 1 if res["count"] <= seen else 0
                seen = max(seen, res["count"])
                if stale >= 4:
                    break
                pos = await page.evaluate(JS_SCROLL)
                if pos:
                    try:
                        await page.mouse.move(pos["x"], pos["y"])
                        await page.mouse.wheel(0, 1500)
                    except Exception:  # noqa: BLE001
                        pass
                await page.wait_for_timeout(1300)
            n, out["score"] = res["count"], res["score"]
            order = "сначала новые" if sorted_new else "порядок Яндекса"
            if res["found"]:
                out.update(result="found", note=f"совпадение {res['score']}%, среди {n} отзывов ({order})")
                await page.wait_for_timeout(600)
            elif n >= 5:
                out.update(result="missing", note=f"просмотрел {n} отзывов ({order}), самое похожее — {res['score']}%")
            else:
                out.update(result="unclear", note=f"отзывы не загрузились ({n} на странице)")
        try:
            out["shot"] = await page.screenshot(type="jpeg", quality=70)
        except Exception:  # noqa: BLE001
            pass
    except Exception as e:  # noqa: BLE001
        out.update(result="error", note=f"{type(e).__name__}: {str(e)[:120]}")
    finally:
        out["ms"] = int((time.monotonic() - t0) * 1000)
        await page.close()
    return out


async def open_browser(pw, headless: bool, minimized: bool = False):
    """Обычный браузер со своим профилем: Яндекс режет невидимые браузеры, а видимый с cookies — нет."""
    PROFILE.mkdir(parents=True, exist_ok=True)
    args = ["--disable-blink-features=AutomationControlled", "--no-first-run", "--no-default-browser-check"]
    if minimized and not headless:
        args.append("--start-minimized")
    opts = dict(headless=headless, locale="ru-RU", timezone_id="Europe/Moscow",
                viewport=None if not headless else {"width": 1280, "height": 900},
                ignore_default_args=["--enable-automation"], args=args)
    for channel in ("chrome", "msedge", None):
        try:
            kw = dict(opts, channel=channel) if channel else opts
            return await pw.chromium.launch_persistent_context(str(PROFILE), **kw)
        except Exception:  # noqa: BLE001
            continue
    raise RuntimeError("Не нашёл браузер. Выполни: py -m playwright install chromium")


# ---------------------------------------------------------------- связь с ботом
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
    if os.environ.get("AGENT_HEADLESS") in ("0", "1"):
        cfg["headless"] = os.environ["AGENT_HEADLESS"] == "1"
    cfg.setdefault("name", platform.node()[:30] or "agent")
    cfg.setdefault("headless", os.name != "nt")
    cfg.setdefault("minimized", True)
    return cfg


def api(cfg: dict, method: str, path: str, fields: dict | None = None, shot: bytes | None = None):
    url = cfg["server"].rstrip("/") + path
    headers = {"X-Agent-Token": cfg["token"], "X-Agent-Name": cfg["name"], "User-Agent": f"review-agent/{VERSION}"}
    data = None
    if method == "POST":
        boundary = uuid.uuid4().hex
        parts = [f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{"" if v is None else v}\r\n'.encode()
                 for k, v in (fields or {}).items()]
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
        got = api(cfg, "GET", f"/agent/checks?limit={PER_RUN}")
    except urllib.error.HTTPError as e:
        log(f"Бот ответил {e.code}" + (" — неверный токен, возьми новый в админке" if e.code == 401 else ""))
        return 1
    except Exception as e:  # noqa: BLE001
        log(f"Нет связи с ботом: {e}")
        return 1
    checks = [c for c in got.get("checks", []) if c.get("text")]
    if not checks:
        log("Проверок пока нет")
        return 0
    from playwright.async_api import async_playwright
    async with async_playwright() as pw:
        ctx = await open_browser(pw, cfg.get("headless", True), cfg.get("minimized", True))
        captchas = 0
        try:
            for i, c in enumerate(checks):
                if captchas >= 2:
                    log("Две капчи подряд — остальное в следующий раз. Запусти login и пройди капчу.")
                    break
                if i:
                    await asyncio.sleep(random.uniform(*PAUSE))
                r = await check_text(ctx, c["url"], c["text"], int(c.get("limit") or 100), int(c.get("similarity") or 80))
                captchas = captchas + 1 if r["result"] == "captcha" else 0
                log(f"#{c['id']} {r['result']} — {r['note']} ({r['ms'] // 1000} с)")
                try:
                    api(cfg, "POST", f"/agent/checks/{c['id']}", {"result": r["result"], "note": r["note"],
                        "http": r["http"], "ms": r["ms"], "score": r["score"]}, r["shot"])
                except Exception as e:  # noqa: BLE001 — бот вернёт проверку в очередь через 20 минут
                    log(f"Не отправил результат #{c['id']}: {e}")
        finally:
            await ctx.close()
    return 0


async def run_login() -> None:
    from playwright.async_api import async_playwright
    async with async_playwright() as pw:
        ctx = await open_browser(pw, False)
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        await page.goto("https://yandex.ru/maps/", wait_until="domcontentloaded", timeout=60_000)
        print("Браузер открыт. Если видишь капчу — пройди её. Можно войти в свой Яндекс-аккаунт.")
        print("Когда карта нормально откроется — закрой окно браузера.")
        closed = asyncio.Event()
        ctx.on("close", lambda *_: closed.set())
        page.on("close", lambda *_: closed.set())
        await closed.wait()
        try:
            await ctx.close()
        except Exception:  # noqa: BLE001
            pass
    print("Готово, cookies сохранены.")


async def run_test(url: str, text: str, limit: int = 100, min_sim: int = 80) -> None:
    from playwright.async_api import async_playwright
    cfg = load_config()
    async with async_playwright() as pw:
        ctx = await open_browser(pw, cfg.get("headless", True), False)
        try:
            r = await check_text(ctx, url, text, limit, min_sim)
        finally:
            await ctx.close()
    print(f"\nИТОГ:  {r['result']} — {r['note']}")
    print(f"HTTP {r['http']}, {r['ms'] // 1000} с. Скрин не сохраняется — в работе он уходит в бота.\n")


def install_windows(minutes: int) -> None:
    if os.name != "nt":
        print(f"Только для Windows. На Linux/macOS — cron: */{minutes} * * * * cd {HERE} && python3 review_agent.py once")
        return
    import shutil
    import subprocess
    pyw = shutil.which("pyw") or shutil.which("pythonw") or sys.executable.replace("python.exe", "pythonw.exe")
    cmd = f'"{pyw}" "{HERE / "review_agent.py"}" once'
    r = subprocess.run(["schtasks", "/Create", "/TN", "ReviewAgent", "/SC", "MINUTE", "/MO", str(minutes),
                        "/TR", cmd, "/IT", "/F"], capture_output=True, text=True)
    print(r.stdout or r.stderr)


def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        pass
    for old in ("test_shot.jpg",):  # старые версии сохраняли скрин на компьютер — убираем
        try:
            (DATA / old).unlink()
        except OSError:
            pass
    args = sys.argv[1:]
    if not args:
        print(__doc__)
        return
    cmd = args[0]
    if cmd == "login":
        asyncio.run(run_login())
    elif cmd == "test" and len(args) >= 3:
        asyncio.run(run_test(args[1], args[2]))
    elif cmd == "test":
        print('Нужны ссылка на заведение и текст: py review_agent.py test "ССЫЛКА" "ТЕКСТ ОТЗЫВА"')
    elif cmd == "setup" and len(args) >= 3:
        cfg = {"server": args[1].rstrip("/"), "token": args[2], "name": (args[3] if len(args) > 3 else platform.node())[:30]}
        CONFIG.write_text(json.dumps(cfg, ensure_ascii=False, indent=1), encoding="utf-8")
        try:
            api(load_config(), "GET", "/agent/ping")
            print("Связь с ботом есть.")
        except Exception as e:  # noqa: BLE001
            print(f"Настройки сохранены, но связи с ботом нет: {e}")
    elif cmd == "once":
        sys.exit(asyncio.run(run_once(load_config())))
    elif cmd == "install":
        install_windows(int(args[1]) if len(args) > 1 else 60)
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
