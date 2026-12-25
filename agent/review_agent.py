"""Агент автопроверки отзывов на Яндекс Картах, в 2ГИС и Google Картах (для бота заданий).

Раз в час забирает у бота проверки, открывает отзывы заведения в обычном браузере, ставит «сначала новые»,
листает последние 50–200 и ищет текст отзыва по сходству (опечатки и мелкие правки не мешают).
Скрин найденного отзыва уходит боту — на компьютере ничего не сохраняется, кроме настроек и профиля
браузера (cookies, чтобы карты реже показывали капчу).

Команды:
    py review_agent.py setup АДРЕС ТОКЕН [ИМЯ]   подключить к боту
    py review_agent.py once                      проверить очередь сейчас (дальше почти час дежурит в фоне без окна:
                                                 раз в минуту смотрит, не нажали ли в боте «Проверить все сейчас»)
    py review_agent.py login                     открыть браузер агента: пройти капчу, принять/отклонить cookies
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
import socket
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

VERSION = "2.2"
HERE = Path(__file__).resolve().parent
DATA = Path(os.environ.get("AGENT_HOME") or HERE)
CONFIG = DATA / "review_agent.json"
LOG = DATA / "agent.log"
PROFILE = DATA / "agent_profile"
PER_RUN = 10
PAUSE = (20, 45)  # секунд между заведениями: медленно и вразнобой, как человек

CAPTCHA_HINTS = ("showcaptcha", "smartcaptcha", "checkcaptcha", "captcha-page", "я не робот", "вы не робот",
                 "подтвердите, что запросы отправляли вы", "unusual traffic", "необычный трафик", "g-recaptcha")
PLATFORM_NAMES = {"yandex": "Яндекс", "2gis": "2ГИС", "google": "Google"}

# Как устроены отзывы на каждой площадке. Тексты ищем по всей странице (любой блок текста от 30 символов),
# поэтому смена классов на сайте не ломает поиск — классы нужны только чтобы точнее считать карточки.
ADAPTERS = {
    "yandex": {"cards": '.business-review-view, [class*="business-reviews-card-view__review"], [itemprop="review"]',
               "expand_in": ".business-review-view", "expand": ["Ещё", "Еще", "Читать целиком"],
               "sort_open": ["По умолчанию", "По релевантности", "Сначала полезные"],
               "sort_pick": ["По новизне", "Сначала новые", "По дате"]},
    "2gis": {"cards": '[itemprop="review"]', "expand_in": "",
             "expand": ["Читать целиком", "Читать полностью", "Показать полностью"],
             "sort_open": ["По умолчанию", "Сначала полезные", "По полезности", "Популярные", "По релевантности"],
             "sort_pick": ["Сначала новые", "По новизне", "По дате", "Новые"]},
    "google": {"cards": "div.jftiEf, div[data-review-id][aria-label]", "expand_in": "[data-review-id]",
               "expand": ["Ещё", "Еще", "More", "See more"],
               "sort_open": [], "sort_pick": ["Сначала новые", "Новые", "Newest"]},
}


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


def platform_of(url: str) -> str | None:
    u = urlparse(url or "")
    host, path = (u.hostname or "").lower(), u.path.lower()
    if ("yandex." in host and "/maps" in path) or host.startswith("maps.yandex"):
        return "yandex"
    if host == "go.2gis.com" or re.match(r"^(www\.)?2gis\.[a-z]{2,3}$", host):
        return "2gis"
    if host == "maps.app.goo.gl" or (host == "goo.gl" and path.startswith("/maps")) or (
            re.match(r"^(www\.|maps\.)?google\.[a-z.]{2,6}$", host) and (path.startswith("/maps") or host.startswith("maps."))):
        return "google"
    return None


def reviews_page(url: str, platform: str | None = None) -> str:
    u = urlparse(url)
    platform = platform or platform_of(url) or "yandex"
    if platform == "2gis":
        m = re.search(r"^(/[^/]+)?/firm/(\d+)", u.path)
        if m and "/tab/reviews" not in u.path:
            return f"{u.scheme or 'https'}://{u.netloc}{m.group(1) or ''}/firm/{m.group(2)}/tab/reviews"
        return url
    if platform == "google":
        return url
    m = re.search(r"(/maps/org/(?:[^/]+/)?\d+)", u.path)
    if m and "/reviews" not in u.path:
        return f"{u.scheme or 'https'}://{u.netloc or 'yandex.ru'}{m.group(1)}/reviews/"
    return url


# Сходство: триграммы символов (коэффициент Дайса) по лучшему «окну» текста отзыва. Опечатка, пропущенная
# запятая или лишнее слово снижают сходство на пару процентов; чужой отзыв даёт 20–50%.
JS_SCAN = r"""([T, minScore, A]) => {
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
  const cards = A.cards ? [...document.querySelectorAll(A.cards)] : [];
  // 1) элементы с «review» в классе (Яндекс), 2) любой блок, где сам лежит текст от 30 символов (2ГИС, Google, новые вёрстки)
  const cands = [...document.querySelectorAll('[class*="review" i], [itemprop="review"]')].filter((el) => (el.innerText || '').trim().length > 30);
  const leaves = cands.filter((el) => !cands.some((o) => o !== el && el.contains(o)));
  const blocks = new Set();
  const walk = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  const own = new Map();
  for (let n = walk.nextNode(); n; n = walk.nextNode()) {
    const p = n.parentElement; if (!p || /^(SCRIPT|STYLE|NOSCRIPT|TEXTAREA|INPUT)$/.test(p.tagName)) continue;
    const box = p.closest('p, span, div, a, q, blockquote, li') || p;
    own.set(box, (own.get(box) || '') + ' ' + n.nodeValue);
  }
  for (const [el, txt] of own) if (txt.trim().length >= 30) blocks.add(el);
  let top = 0, hit = null;
  for (const el of [...leaves, ...blocks]) { const s = best(norm(el.innerText || el.textContent)); if (s > top) { top = s; hit = el; } }
  const found = top >= minScore;
  if (found && hit) {
    const card = (A.cards && hit.closest(A.cards)) || hit;
    card.scrollIntoView({ block: 'center' }); card.style.outline = '3px solid #e5484d'; card.style.outlineOffset = '4px';
  }
  // сколько отзывов просмотрено: по карточкам площадки, а если вёрстка незнакомая — по блокам текста
  const count = cards.length || leaves.length || [...blocks].filter((el) => ![...blocks].some((o) => o !== el && o.contains(el))).length;
  return { count, found, score: Math.round(top * 100) };
}"""

# «Ещё» / «Читать целиком» внутри отзывов — чтобы длинный текст был виден целиком. Ссылки на другие страницы не трогаем.
JS_EXPAND = r"""(A) => {
  const words = new Set(A.expand.map((w) => w.toLowerCase()));
  let n = 0;
  const scope = A.expand_in ? [...document.querySelectorAll(A.expand_in)] : [document.body];
  for (const root of scope) for (const el of root.querySelectorAll('button, span, a, div[role="button"]')) {
    if (el.dataset.agentOpened || el.children.length > 1) continue;
    const t = (el.innerText || '').trim().toLowerCase().replace(/[…\.]+$/, '');
    if (!words.has(t)) continue;
    if (el.tagName === 'A') { const h = el.getAttribute('href') || ''; if (h && !h.startsWith('#') && !h.startsWith('javascript')) continue; }
    el.dataset.agentOpened = '1'; try { el.click(); n++; } catch (e) {}
  }
  return n;
}"""

JS_SCROLL = r"""(A) => {
  let rv = A.cards ? document.querySelectorAll(A.cards) : [];
  if (!rv.length) rv = document.querySelectorAll('[itemprop="review"], [class*="review" i], [data-review-id]');
  if (rv.length) rv[rv.length - 1].scrollIntoView({ block: 'end' });
  const all = [...document.querySelectorAll('*')].filter((el) => {
    const cs = getComputedStyle(el); return /(auto|scroll)/.test(cs.overflowY) && el.scrollHeight > el.clientHeight + 50; });
  for (const el of all) el.scrollTop = el.scrollHeight;
  window.scrollTo(0, document.body.scrollHeight);
  const last = rv.length ? rv[rv.length - 1].getBoundingClientRect() : null;
  return last ? { x: Math.max(5, last.left + 20), y: Math.min(innerHeight - 5, Math.max(5, last.top + 10)) } : null;
}"""


async def _pick(page, options) -> bool:
    for opt in options:
        try:
            o = page.get_by_role("menuitemradio", name=opt).first
            if not await o.is_visible(timeout=400):
                o = page.get_by_text(opt, exact=True).first
            if await o.is_visible(timeout=1000):
                await o.click()
                await page.wait_for_timeout(2000)
                return True
        except Exception:  # noqa: BLE001
            continue
    return False


async def sort_newest(page, A: dict | None = None) -> bool:
    """Сортировка «сначала новые» — свежий отзыв окажется наверху."""
    A = A or ADAPTERS["yandex"]
    for label in A["sort_open"]:
        try:
            loc = page.get_by_text(label, exact=True).first
            if await loc.is_visible(timeout=1500):
                await loc.click()
                await page.wait_for_timeout(700)
                if await _pick(page, A["sort_pick"]):
                    return True
        except Exception:  # noqa: BLE001
            continue
    if not A["sort_open"]:  # Google: кнопка «Сортировка» без подписи, только aria-label
        try:
            btn = page.locator('button[aria-label*="ортир" i], button[aria-label*="порядоч" i], button[aria-label*="Sort" i]').first
            if await btn.is_visible(timeout=2000):
                await btn.click()
                await page.wait_for_timeout(800)
                return await _pick(page, A["sort_pick"])
        except Exception:  # noqa: BLE001
            pass
    return False


async def google_prepare(page) -> None:
    """Google: окно согласия на cookies (отказываемся от необязательных) и вкладка «Отзывы» в карточке."""
    if "consent." in page.url:
        for label in ("Отклонить все", "Reject all", "Отклонить всё"):
            try:
                b = page.get_by_role("button", name=label).first
                if await b.is_visible(timeout=1500):
                    await b.click()
                    await page.wait_for_load_state("domcontentloaded")
                    await page.wait_for_timeout(2500)
                    break
            except Exception:  # noqa: BLE001
                continue
    for sel in ('button[role="tab"][aria-label^="Отзывы"]', 'button[role="tab"][aria-label^="Reviews"]'):
        try:
            t = page.locator(sel).first
            if await t.is_visible(timeout=3000):
                await t.click()
                await page.wait_for_timeout(2500)
                return
        except Exception:  # noqa: BLE001
            continue
    try:
        t = page.get_by_role("tab", name=re.compile(r"^(Отзывы|Reviews)")).first
        if await t.is_visible(timeout=1500):
            await t.click()
            await page.wait_for_timeout(2500)
    except Exception:  # noqa: BLE001
        pass


async def check_text(ctx, url: str, text: str, limit: int = 100, min_sim: int = 80, platform: str | None = None) -> dict:
    """Открыть отзывы заведения и листать, пока не найдём текст или не просмотрим limit отзывов."""
    platform = platform if platform in ADAPTERS else (platform_of(url) or "yandex")
    A = ADAPTERS[platform]
    name = PLATFORM_NAMES[platform]
    t0 = time.monotonic()
    T = norm_text(text)[:600]
    out = {"result": "error", "note": "", "http": None, "ms": 0, "shot": None, "score": None}
    if len(T) < 25:
        out.update(result="unclear", note="текст отзыва слишком короткий для поиска")
        return out
    page = await ctx.new_page()
    try:
        resp = await page.goto(reviews_page(url, platform), wait_until="domcontentloaded", timeout=45_000)
        out["http"] = resp.status if resp else None
        await page.wait_for_timeout(2500)
        # короткая ссылка раскрылась в карточку — открываем именно отзывы
        if platform == "yandex" and "/reviews" not in page.url and "/maps/org/" in page.url:
            await page.goto(reviews_page(page.url, platform), wait_until="domcontentloaded", timeout=45_000)
            await page.wait_for_timeout(2500)
        if platform == "2gis" and "/tab/reviews" not in page.url and "/firm/" in page.url:
            await page.goto(reviews_page(page.url, platform), wait_until="domcontentloaded", timeout=45_000)
            await page.wait_for_timeout(3000)
        if platform == "google":
            await google_prepare(page)
        low = (await page.content()).lower()
        if out["http"] in (403, 429) or "captcha" in page.url.lower() or "/sorry/" in page.url or any(h in low for h in CAPTCHA_HINTS):
            out.update(result="captcha", note=f"{name} показал капчу (HTTP {out['http']}) — запусти login и пройди её")
        else:
            sorted_new = await sort_newest(page, A)
            seen, stale, res = -1, 0, {"count": 0, "found": False, "score": 0}
            for _ in range(80):
                try:
                    await page.evaluate(JS_EXPAND, A)
                except Exception:  # noqa: BLE001
                    pass
                res = await page.evaluate(JS_SCAN, [T, min_sim / 100, A])
                if res["found"] or res["count"] >= limit:
                    break
                stale = stale + 1 if res["count"] <= seen else 0
                seen = max(seen, res["count"])
                if stale >= 4:
                    break
                pos = await page.evaluate(JS_SCROLL, A)
                if pos:
                    try:
                        await page.mouse.move(pos["x"], pos["y"])
                        await page.mouse.wheel(0, 1500)
                    except Exception:  # noqa: BLE001
                        pass
                await page.wait_for_timeout(1300)
            n, out["score"] = res["count"], res["score"]
            order = "сначала новые" if sorted_new else f"порядок {name}"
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


# Два «замка» на локальных портах (освобождаются сами, даже если программу закрыли):
# WORK — браузер агента открыт только у одного; WATCH — фоновый дежурный только один.
WORK_PORT, WATCH_PORT = 47311, 47312
WORK_MAX = 40 * 60  # секунд подряд с открытым браузером, остальное — в следующий раз
WATCH_FOR = 54 * 60  # дежурим почти час: дальше Планировщик запустит свежую версию
WATCH_EVERY = 60  # раз в минуту спрашиваем бота, не нажали ли «Проверить все сейчас»


def lock(port: int):
    """Занять замок. None — уже занят другим запуском."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if os.name == "nt":  # на Windows без этого порт можно занять дважды
            s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        s.bind(("127.0.0.1", port))
        s.listen(1)
        return s
    except OSError:
        s.close()
        return None


async def wait_lock(port: int, seconds: float):
    end = time.monotonic() + seconds
    while True:
        got = lock(port)
        if got or time.monotonic() >= end:
            return got
        await asyncio.sleep(3)


def fetch_checks(cfg: dict, quiet: bool = False) -> list | None:
    """Проверки из очереди бота. None — бот недоступен или не пустил."""
    try:
        got = api(cfg, "GET", f"/agent/checks?limit={PER_RUN}")
    except urllib.error.HTTPError as e:
        if not quiet or e.code == 401:
            log(f"Бот ответил {e.code}" + (" — неверный токен, возьми новый в админке" if e.code == 401 else ""))
        return None
    except Exception as e:  # noqa: BLE001
        if not quiet:
            log(f"Нет связи с ботом: {e}")
        return None
    return [c for c in got.get("checks", []) if c.get("text")]


async def work(cfg: dict, checks: list) -> bool:
    """Проверить всё, что накопилось: пачками, в одном окне браузера. False — упёрлись в капчу."""
    from playwright.async_api import async_playwright
    started, captchas, n = time.monotonic(), 0, 0
    async with async_playwright() as pw:
        ctx = await open_browser(pw, cfg.get("headless", True), cfg.get("minimized", True))
        try:
            while checks:
                for c in checks:
                    if captchas >= 2:
                        log("Две капчи подряд — остальное в следующий раз. Запусти login и пройди капчу.")
                        return False
                    if n:
                        await asyncio.sleep(random.uniform(*(cfg.get("pause") or PAUSE)))
                    n += 1
                    r = await check_text(ctx, c["url"], c["text"], int(c.get("limit") or 100), int(c.get("similarity") or 80),
                                         c.get("platform"))
                    captchas = captchas + 1 if r["result"] == "captcha" else 0
                    log(f"#{c['id']} {r['result']} — {r['note']} ({r['ms'] // 1000} с)")
                    try:
                        api(cfg, "POST", f"/agent/checks/{c['id']}", {"result": r["result"], "note": r["note"],
                            "http": r["http"], "ms": r["ms"], "score": r["score"]}, r["shot"])
                    except Exception as e:  # noqa: BLE001 — бот вернёт проверку в очередь через 20 минут
                        log(f"Не отправил результат #{c['id']}: {e}")
                if captchas >= 2 or time.monotonic() - started > WORK_MAX:
                    break
                checks = fetch_checks(cfg) or []
        finally:
            await ctx.close()
    return captchas < 2


async def run_once(cfg: dict) -> int:
    if not cfg.get("server") or not cfg.get("token"):
        log("Нет адреса или токена. Сначала: py review_agent.py setup АДРЕС ТОКЕН")
        return 2
    busy = await wait_lock(WORK_PORT, 1)
    if not busy:
        log("Проверка уже идёт в другом окне")
        if cfg.get("watch", os.name == "nt"):
            spawn_watch()  # подхватит дежурство, когда та закончит
        return 0
    try:
        checks = fetch_checks(cfg)
        if checks is None:
            return 1
        if not checks:
            log("Проверок пока нет")
        elif not await work(cfg, checks):
            return 0  # капча: до следующего часа не дежурим
    finally:
        busy.close()
    if cfg.get("watch", os.name == "nt"):
        spawn_watch()
    return 0


def spawn_watch() -> None:
    """Фоновый дежурный без окна — чтобы «Проверить все сейчас» срабатывало за минуту, а не раз в час."""
    import subprocess
    exe, kw = sys.executable, {}
    if os.name == "nt":
        w = Path(exe).with_name("pythonw.exe")
        exe = str(w) if w.exists() else exe
        kw["creationflags"] = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kw["start_new_session"] = True
    try:
        subprocess.Popen([exe, str(HERE / "review_agent.py"), "watch"], cwd=str(HERE), stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kw)
    except Exception as e:  # noqa: BLE001 — не вышло: останется обычная проверка раз в час
        log(f"Дежурный не запустился: {e}")


async def run_watch(cfg: dict) -> int:
    """Почти час раз в минуту смотрим очередь; браузер открываем, только когда есть что проверять."""
    started = time.monotonic()
    me = await wait_lock(WATCH_PORT, 15 * 60)  # прошлый дежурный как раз заканчивает
    if not me:
        return 0
    span, every = float(cfg.get("watch_for") or WATCH_FOR), float(cfg.get("watch_every") or WATCH_EVERY)
    try:
        while time.monotonic() - started < span:
            await asyncio.sleep(every)
            busy = lock(WORK_PORT)
            if not busy:  # проверяет другой запуск
                continue
            try:
                checks = fetch_checks(cfg, quiet=True)
                if checks:
                    log(f"Бот прислал проверки: {len(checks)}")
                    if not await work(cfg, checks):
                        return 0
            except Exception as e:  # noqa: BLE001
                log(f"Сбой проверки: {e}")
            finally:
                busy.close()
    finally:
        me.close()
    return 0


async def run_login() -> None:
    from playwright.async_api import async_playwright
    async with async_playwright() as pw:
        ctx = await open_browser(pw, False)
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        await page.goto("https://yandex.ru/maps/", wait_until="domcontentloaded", timeout=60_000)
        for site in ("https://2gis.ru/", "https://www.google.com/maps?hl=ru"):
            try:
                p2 = await ctx.new_page()
                await p2.goto(site, wait_until="domcontentloaded", timeout=60_000)
            except Exception:  # noqa: BLE001
                pass
        await page.bring_to_front()
        print("Браузер открыт: Яндекс Карты, 2ГИС и Google Карты — по вкладке на каждую.")
        print("Если где-то капча — пройди её. Google спросит про cookies — можно нажать «Отклонить все».")
        print("Когда все три карты нормально откроются — закрой окно браузера.")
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
    elif cmd == "watch":
        sys.exit(asyncio.run(run_watch(load_config())))
    elif cmd == "install":
        install_windows(int(args[1]) if len(args) > 1 else 60)
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
