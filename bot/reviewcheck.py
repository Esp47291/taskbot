"""Автоперепроверка отзывов: бот сам заходит по ссылке исполнителя через сутки и через неделю после приёмки.

Площадки не любят роботов (капча, страницы собираются в браузере), поэтому результат честно делим на:
  found    — отзыв на странице есть;
  missing  — страница открылась, а отзыва в ней нет (удалён — или площадка не отдала его без браузера);
  gone     — страницы нет (404/410) или площадка пишет, что отзыв удалён;
  captcha  — площадка показала капчу / не пустила;
  unclear  — страница открылась, но по ссылке не понять, какой именно отзыв проверять;
  error    — сеть, таймаут, сбой площадки.

Режим (настройка review_autocheck): 0 — выкл; 1 — тихо, только статистика для админа (по умолчанию);
2 — помечать: «удалён» ставим, только если страницы нет или отзыв раньше находился, а теперь пропал.

Разовая проверка на сервере:
  docker compose exec bot python -m bot.reviewcheck 20          — 20 последних принятых отчётов со ссылками
  docker compose exec bot python -m bot.reviewcheck https://...  — одна ссылка
"""

from __future__ import annotations

import asyncio
import random
import re
import time
from datetime import timedelta
from urllib.parse import parse_qs, unquote, urlparse

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from . import services as S
from .db import ReviewCheck, Submission, Task

UA = ("Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0.0.0 Mobile Safari/537.36")
CHECK_AT = (("1d", timedelta(days=1)), ("7d", timedelta(days=7)))
DELAY = (15, 40)  # пауза между запросами, сек: медленно и вразнобой — меньше капчи
PER_RUN = 6
GONE_WORDS = ("отзыв удалён", "отзыв удален", "отзыв скрыт", "отзыв не найден", "review has been removed",
              "review not found", "отзыв был удалён")
CAPTCHA_WORDS = ("showcaptcha", "smartcaptcha", "checkcaptcha", "captcha-page", "/captcha/", "are you a robot",
                 "вы не робот", "подтвердите, что запросы отправляли вы", "unusual traffic")
MIN_PAGE = 30_000  # меньше — это заглушка, а не страница с отзывами
RESULTS = ("found", "missing", "gone", "captcha", "unclear", "error")


def platform_of(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    path = urlparse(url).path.lower()
    if ("yandex." in host or host.startswith("ya.ru")) and "/maps" in path or host.startswith("maps.yandex"):
        return "yandex"
    if "2gis." in host or host == "go.2gis.com":
        return "2gis"
    if ("google." in host and "/maps" in path) or host in ("maps.app.goo.gl", "goo.gl", "maps.google.com"):
        return "google"
    return "other"


def review_marker(url: str) -> str | None:
    """Метка конкретного отзыва из ссылки: по ней ищем отзыв в странице."""
    u = urlparse(url)
    q = parse_qs(u.query)
    for k, v in q.items():
        lk = unquote(k).lower()
        if lk in ("reviews[publicid]", "review_id", "reviewid", "review") and v and len(v[0]) >= 6:
            return v[0]
    m = re.search(r"/reviews?/([A-Za-z0-9_-]{8,})", u.path)
    return m.group(1) if m else None


async def review_link(session: AsyncSession, sub: Submission) -> str | None:
    """Ссылка на отзыв из ответов исполнителя: сначала ссылки известных площадок."""
    links = []
    for st in await S.submission_steps(session, sub.id):
        links += [x.rstrip(").,;") for x in S.links_in(st.proof_text)]
    known = [x for x in links if platform_of(x) != "other"]
    return (known or links or [None])[0]


async def fetch_check(url: str, timeout: float = 15) -> dict:
    import aiohttp
    t0 = time.monotonic()
    out = {"result": "error", "http": None, "note": "", "platform": platform_of(url)}
    marker = review_marker(url)
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout), headers={
                "User-Agent": UA, "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.5",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"}) as http:
            async with http.get(url, allow_redirects=True, max_redirects=8) as r:
                out["http"] = r.status
                final = str(r.url)
                marker = marker or review_marker(final)  # короткие ссылки раскрываются в полные
                body = (await r.content.read(1_500_000)).decode("utf-8", "ignore")
        low = body.lower()
        if out["http"] in (404, 410):
            out.update(result="gone", note=f"HTTP {out['http']}")
        elif out["http"] in (403, 429) or any(w in final.lower() or w in low for w in CAPTCHA_WORDS):
            out.update(result="captcha", note=f"HTTP {out['http']}, {urlparse(final).path[:60]}")
        elif out["http"] >= 500:
            out.update(result="error", note=f"HTTP {out['http']}")
        elif any(w in low for w in GONE_WORDS):
            out.update(result="gone", note="площадка пишет, что отзыв удалён")
        elif not marker:
            out.update(result="unclear", note="в ссылке нет номера отзыва")
        elif marker.lower() not in low and len(body) < MIN_PAGE:
            # заглушка вместо страницы (её собирает браузер) — по ней нельзя сказать, что отзыва нет
            out.update(result="unclear", note=f"страница пустая ({len(body) // 1024} КБ) — без браузера отзывы не видны")
        elif marker.lower() in low:
            out.update(result="found", note=f"{len(body) // 1024} КБ")
        else:
            out.update(result="missing", note=f"страница {len(body) // 1024} КБ, отзыва в ней нет")
    except asyncio.TimeoutError:
        out.update(result="error", note="таймаут")
    except Exception as e:  # noqa: BLE001
        out.update(result="error", note=type(e).__name__)
    out["ms"] = int((time.monotonic() - t0) * 1000)
    return out


async def mode(session: AsyncSession) -> int:
    return int(await S.get_num(session, "review_autocheck"))


async def schedule(session: AsyncSession, sub: Submission) -> int:
    """При приёмке: если в отчёте ссылка с карт — две плановые проверки."""
    if await mode(session) <= 0:
        return 0
    url = await review_link(session, sub)
    if not url or platform_of(url) == "other":
        return 0
    now = S.utcnow()
    for label, delta in CHECK_AT:
        session.add(ReviewCheck(submission_id=sub.id, url=url[:600], platform=platform_of(url),
                                due_at=now + delta, label=label))
    await session.flush()
    return len(CHECK_AT)


def verdict(results: list[str]) -> str | None:
    """Удалён ли отзыв по истории проверок (старые → новые). Осторожно: ложное «удалён» хуже пропуска."""
    if not results:
        return None
    last = results[-1]
    if last == "gone":
        return "gone"
    if last == "missing" and "found" in results[:-1]:
        return "gone"  # раньше бот его видел, теперь нет — значит, правда пропал
    return None


async def apply_result(session: AsyncSession, chk: ReviewCheck) -> bool:
    """Записывает итог в отчёт. True — бот только что решил, что отзыв удалён (в режиме «помечать»)."""
    sub = await session.get(Submission, chk.submission_id)
    if not sub:
        return False
    sub.autocheck = chk.result
    if await mode(session) < 2 or sub.autocheck_gone_at:
        return False
    hist = (await session.execute(select(ReviewCheck.result).where(
        ReviewCheck.submission_id == sub.id, ReviewCheck.result.is_not(None))
        .order_by(ReviewCheck.checked_at, ReviewCheck.id))).scalars().all()
    if verdict(list(hist)) == "gone":
        sub.autocheck_gone_at = S.utcnow()
        return True
    return False


async def run_due(session: AsyncSession, limit: int = PER_RUN, sleep=asyncio.sleep) -> list[tuple[ReviewCheck, bool]]:
    """Проверяет подошедшие по сроку. Возвращает [(проверка, отзыв только что помечен удалённым)]."""
    if await mode(session) <= 0:
        return []
    due = (await session.execute(select(ReviewCheck).where(
        ReviewCheck.result.is_(None), ReviewCheck.due_at <= S.utcnow())
        .order_by(ReviewCheck.due_at).limit(limit))).scalars().all()
    out = []
    for i, chk in enumerate(due):
        if i:
            await sleep(random.uniform(*DELAY))
        r = await fetch_check(chk.url)
        chk.result, chk.http_status, chk.note, chk.ms = r["result"], r["http"], r["note"][:300], r["ms"]
        chk.checked_at = S.utcnow()
        out.append((chk, await apply_result(session, chk)))
        await session.commit()
    return out


async def stats(session: AsyncSession, days: int = 30, owner=None) -> dict:
    since = S.utcnow() - timedelta(days=days)
    q = (select(ReviewCheck.platform, ReviewCheck.result, func.count(ReviewCheck.id))
         .join(Submission, Submission.id == ReviewCheck.submission_id).join(Task, Task.id == Submission.task_id)
         .where(ReviewCheck.checked_at >= since).group_by(ReviewCheck.platform, ReviewCheck.result))
    if owner is not None:
        q = q.where(Task.created_by == owner)
    by: dict[str, dict] = {}
    for plat, res, n in (await session.execute(q)).all():
        d = by.setdefault(plat, {k: 0 for k in RESULTS} | {"total": 0})
        d[res] = n
        d["total"] += n
    for d in by.values():
        # «доля ответов»: сколько проверок дали понятный ответ (не капча / не ошибка / не «непонятно»)
        d["answered_pct"] = round((d["found"] + d["missing"] + d["gone"]) / d["total"] * 100) if d["total"] else None
    pending = (await session.execute(select(func.count(ReviewCheck.id)).where(ReviewCheck.result.is_(None)))).scalar_one()
    rows = (await session.execute(select(ReviewCheck, Task.title).join(Submission, Submission.id == ReviewCheck.submission_id)
                                  .join(Task, Task.id == Submission.task_id).where(ReviewCheck.checked_at.is_not(None))
                                  .order_by(ReviewCheck.checked_at.desc()).limit(30))).all()
    last = [{"id": c.id, "sub": c.submission_id, "task": title, "url": c.url, "platform": c.platform, "label": c.label,
             "result": c.result, "http": c.http_status, "note": c.note or "", "ms": c.ms,
             "at": c.checked_at.isoformat() + "Z"} for c, title in rows]
    return {"mode": await mode(session), "days": days, "platforms": by, "pending": pending, "last": last}


# ---------------------------------------------------------------- разовая проверка с сервера
async def _cli(arg: str) -> None:
    import sys
    if arg.startswith("http"):
        r = await fetch_check(arg)
        print(f"{r['platform']:7} {r['result']:8} http={r['http']} {r['ms']} мс  {r['note']}")
        print("номер отзыва в ссылке:", review_marker(arg) or "нет")
        if "-v" in sys.argv:
            import aiohttp
            async with aiohttp.ClientSession(headers={"User-Agent": UA, "Accept-Language": "ru-RU,ru;q=0.9"}) as http:
                async with http.get(arg) as r:
                    print("итоговый адрес:", r.url)
                    print((await r.text(errors="ignore"))[:1500])
        return
    from .config import settings
    from .db import make_engine, make_sessionmaker
    n = int(arg or 20)
    engine = make_engine(settings.DATABASE_URL)
    sm = make_sessionmaker(engine)
    async with sm() as session:
        subs = (await session.execute(select(Submission).where(Submission.status == "approved")
                                      .order_by(Submission.reviewed_at.desc()).limit(n * 5))).scalars().all()
        links = []
        for s in subs:
            u = await review_link(session, s)
            if u and platform_of(u) != "other":
                links.append((s.id, u))
            if len(links) >= n:
                break
    await engine.dispose()
    if not links:
        print("В принятых отчётах нет ссылок на Яндекс Карты / 2ГИС / Google Карты.")
        return
    print(f"Проверяю {len(links)} ссылок с паузой 5–10 с…")
    tally: dict[str, int] = {}
    for i, (sid, u) in enumerate(links):
        if i:
            await asyncio.sleep(random.uniform(5, 10))
        r = await fetch_check(u)
        tally[r["result"]] = tally.get(r["result"], 0) + 1
        print(f"#{sid:<6} {r['platform']:7} {r['result']:8} http={r['http']} {r['ms']:>5} мс  {r['note'][:50]}  {u[:70]}")
    print("Итого:", ", ".join(f"{k} {v}" for k, v in sorted(tally.items(), key=lambda x: -x[1])))


if __name__ == "__main__":
    import sys
    asyncio.run(_cli(sys.argv[1] if len(sys.argv) > 1 else "20"))
