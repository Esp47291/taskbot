"""Автопроверка отзывов на картах: Яндекс Карты, 2ГИС, Google Карты.

Менеджер при публикации задания заполняет два поля: ссылку на заведение и тексты отзывов.
Через 72 часа после того, как исполнитель сдал отчёт (отзыв на картах к этому времени уже «отлежался»),
агент — программа с обычным браузером на компьютере админа — открывает отзывы заведения, ставит
«По новизне», листает последние 50–200 и ищет текст по сходству (опечатки и мелкие правки не мешают).
Бот ничего не принимает и не отклоняет сам: присылает менеджеру (или админу) скрин и кнопку «Принять».
Не нашёл — проверяет ещё раз через сутки (модерация бывает долгой) и только потом пишет, что отзыва нет.
Текст не найден (сходство ниже порога, 70%) или дата отзыва не совпала с днём сдачи отчёта —
менеджеру «Рекомендую отклонить» с причиной и кнопкой «Отклонить» (см. reject_why).
"""

from __future__ import annotations

import re
import secrets
from datetime import date, timedelta
from urllib.parse import urlparse

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from . import services as S
from .db import AutocheckBatch, ReviewCheck, Submission, Task, User

RESULTS = ("found", "missing", "captcha", "unclear", "error")
TEXT_MIN = 25  # короче — не отличить от чужих отзывов
RETRY_AFTER = timedelta(hours=24)  # не нашёл — ещё раз через сутки
SOON = timedelta(hours=1)  # капча / ошибка — повторить через час
MAX_SOON = 3


PLATFORMS = {"yandex": "Яндекс Картах", "2gis": "2ГИС", "google": "Google Картах"}


def is_yandex(url: str) -> bool:
    u = urlparse(url or "")
    host, path = (u.hostname or "").lower(), u.path.lower()
    return ("yandex." in host and "/maps" in path) or host.startswith("maps.yandex") or (host in ("ya.ru", "www.ya.ru") and "/maps" in path)


def is_2gis(url: str) -> bool:
    host = (urlparse(url or "").hostname or "").lower()
    return host == "go.2gis.com" or bool(re.match(r"^(www\.)?2gis\.[a-z]{2,3}$", host))


def is_google(url: str) -> bool:
    u = urlparse(url or "")
    host, path = (u.hostname or "").lower(), u.path.lower()
    if host == "maps.app.goo.gl" or (host == "goo.gl" and path.startswith("/maps")):
        return True
    return bool(re.match(r"^(www\.|maps\.)?google\.[a-z.]{2,6}$", host)) and (path.startswith("/maps") or host.startswith("maps."))


def platform_of(url: str) -> str | None:
    if is_yandex(url):
        return "yandex"
    if is_2gis(url):
        return "2gis"
    if is_google(url):
        return "google"
    return None


def where(platform: str | None) -> str:
    """«на Яндекс Картах» / «в 2ГИС» / «на Google Картах» — для текстов менеджеру."""
    return {"2gis": "в 2ГИС"}.get(platform or "", "на " + PLATFORMS.get(platform or "", "картах"))


def org_url(url: str) -> str:
    """Страница отзывов заведения из любой ссылки на него. Короткие ссылки агент раскроет сам."""
    u = urlparse(url)
    p = platform_of(url)
    if p == "yandex":
        m = re.search(r"(/maps/org/(?:[^/]+/)?\d+)", u.path)
        return f"https://yandex.ru{m.group(1)}/reviews/" if m else url
    if p == "2gis":
        m = re.search(r"^(/[^/]+)?/firm/(\d+)", u.path)
        if m:
            return f"https://{u.hostname}{m.group(1) or ''}/firm/{m.group(2)}/tab/reviews"
        return url
    return url  # Google: открываем карточку как есть, агент сам нажмёт «Отзывы»


def valid_org_link(url: str) -> bool:
    """Ссылка именно на заведение, а не на карту вообще."""
    u = urlparse(url or "")
    p = platform_of(url)
    if p == "yandex":
        return bool(re.search(r"/maps/org/(?:[^/]+/)?\d+", u.path)) or "/maps/-/" in url
    if p == "2gis":
        return u.hostname == "go.2gis.com" and len(u.path) > 2 or bool(re.search(r"/firm/\d+", u.path))
    if p == "google":
        host = (u.hostname or "").lower()
        return host in ("maps.app.goo.gl", "goo.gl") and len(u.path) > 6 or "/maps/place/" in u.path or "cid=" in (u.query or "")
    return False


def norm_text(t: str) -> str:
    t = (t or "").lower().replace("ё", "е")
    return re.sub(r"\s+", " ", re.sub(r"[^\w]+", " ", t)).strip()


async def mode(session: AsyncSession) -> int:
    return int(await S.get_num(session, "review_autocheck"))


async def agent_token(session: AsyncSession, renew: bool = False) -> str:
    tok = await S.get_setting(session, "agent_token")
    if not tok or renew:
        tok = secrets.token_urlsafe(24)
        await S.set_setting(session, "agent_token", tok)
    return tok


def target_of(task: Task | None, sub: Submission | None = None) -> dict | None:
    """Что проверять: только задания с заполненными полями автопроверки (Яндекс Карты + текст).
    Если у задания пул текстов — ищем тот текст, который выдали этому исполнителю."""
    text = (sub.review_text if sub is not None and sub.review_text else None) or (task.ac_text if task else "")
    if not task or not (task.ac_url or "").strip() or len(norm_text(text or "")) < TEXT_MIN:
        return None
    platform = platform_of(task.ac_url.strip())
    if not platform or not valid_org_link(task.ac_url.strip()):  # просто ссылка (сайт, приложение) — проверять нечего
        return None
    return {"url": org_url(task.ac_url.strip()), "text": text.strip()[:2000], "platform": platform}


async def review_link(session: AsyncSession, sub: Submission) -> str | None:
    """Первая ссылка из ответов исполнителя (для карточки удержания)."""
    for st in await S.submission_steps(session, sub.id):
        for url in S.links_in(st.proof_text):
            return url.rstrip(").,;")
    return None


async def schedule_submit(session: AsyncSession, sub: Submission) -> bool:
    """Исполнитель сдал отчёт — проверка через N часов (отлёжка). Пересдал после доработки — срок заново."""
    if await mode(session) <= 0:
        return False
    t = target_of(await session.get(Task, sub.task_id), sub)
    if not t:
        return False
    wait = timedelta(hours=float(await S.get_num(session, "review_wait_hours") or 72))
    old = (await session.execute(select(ReviewCheck).where(
        ReviewCheck.submission_id == sub.id, ReviewCheck.result.is_(None)))).scalars().all()
    for o in old:
        await session.delete(o)
    session.add(ReviewCheck(submission_id=sub.id, url=t["url"][:600], platform=t["platform"], mode="text",
                            text=t["text"], due_at=S.utcnow() + wait, label="72h"))
    await session.flush()
    return True


async def hold_check_now(session: AsyncSession, sub: Submission) -> bool:
    """Конец удержания: проверка сразу в очередь агенту (исполнителя всё равно просим свежий скрин)."""
    if await mode(session) <= 0:
        return False
    t = target_of(await session.get(Task, sub.task_id), sub)
    if not t:
        return False
    session.add(ReviewCheck(submission_id=sub.id, url=t["url"][:600], platform=t["platform"], mode="text",
                            text=t["text"], due_at=S.utcnow(), label="hold"))
    return True


# ---------------------------------------------------------------- «Проверить все отзывы сейчас»
async def check_all_now(session: AsyncSession, user_id: int, owner_id=None) -> dict:
    """Все отчёты на проверке — в очередь агенту без ожидания 72 ч. Плановая проверка через 72 ч остаётся.
    owner_id: менеджер — только его задания, None — все. Возвращает, сколько поставили и сколько проверить нельзя."""
    subs = (await session.execute(S._owned(select(Submission).where(Submission.status == "submitted"), owner_id)
                                  .order_by(Submission.id))).scalars().all()
    waiting = set((await session.execute(select(ReviewCheck.submission_id).where(
        ReviewCheck.result.is_(None), ReviewCheck.label == "now"))).scalars())
    batch, added, already, skipped = None, 0, 0, 0
    for sub in subs:
        t = target_of(await session.get(Task, sub.task_id), sub)
        if not t:  # нет ссылки на карты или текста — искать нечего
            skipped += 1
        elif sub.id in waiting:
            already += 1
        else:
            if batch is None:
                batch = AutocheckBatch(user_id=user_id, owner_id=owner_id)
                session.add(batch)
                await session.flush()
            session.add(ReviewCheck(submission_id=sub.id, url=t["url"][:600], platform=t["platform"], mode="text",
                                    text=t["text"], due_at=S.utcnow(), label="now", batch_id=batch.id))
            added += 1
    await session.flush()
    return {"added": added, "already": already, "skipped": skipped}


MANUAL = ("now", "one")  # проверки по кнопке: «проверить все» и «перепроверить» у одного отчёта


async def check_one(session: AsyncSession, sub: Submission, user_id: int) -> str | None:
    """«Перепроверить» у одного отчёта (на проверке или уже принятого). None — поставили, иначе код ошибки."""
    if await mode(session) <= 0:
        return "autocheck_off"
    t = target_of(await session.get(Task, sub.task_id), sub)
    if not t or sub.status not in ("submitted", "approved"):
        return "nothing_to_check"
    if (await session.execute(select(ReviewCheck.id).where(
            ReviewCheck.submission_id == sub.id, ReviewCheck.result.is_(None), ReviewCheck.label.in_(MANUAL)))).first():
        return None  # уже в очереди
    batch = AutocheckBatch(user_id=user_id)
    session.add(batch)
    await session.flush()
    session.add(ReviewCheck(submission_id=sub.id, url=t["url"][:600], platform=t["platform"], mode="text",
                            text=t["text"], due_at=S.utcnow(), label="one", batch_id=batch.id))
    await session.flush()
    return None


async def now_state(session: AsyncSession, owner_id=None) -> dict:
    """Идёт ли сейчас проверка всех: сколько осталось и на связи ли компьютер с агентом."""
    left_q = select(func.count(ReviewCheck.id)).join(Submission, Submission.id == ReviewCheck.submission_id).where(
        ReviewCheck.result.is_(None), ReviewCheck.label == "now")
    left = (await session.execute(S._owned(left_q, owner_id))).scalar_one()
    total = 0
    if left:
        open_ids = select(ReviewCheck.batch_id).where(ReviewCheck.result.is_(None), ReviewCheck.label == "now")
        total = (await session.execute(S._owned(
            select(func.count(ReviewCheck.id)).join(Submission, Submission.id == ReviewCheck.submission_id)
            .where(ReviewCheck.batch_id.in_(open_ids)), owner_id))).scalar_one()
    seen = (await S.get_setting(session, "agent_seen")).split("|", 1)[0]
    return {"on": await mode(session) > 0, "left": left, "total": total, "agent_seen": seen or None}


async def last_check(session: AsyncSession, sub_id: int) -> tuple[ReviewCheck | None, bool]:
    """Последняя законченная автопроверка отчёта и ждёт ли он внеочередной."""
    # капча/ошибка не заслоняет настоящий ответ, если он был
    rows = (await session.execute(select(ReviewCheck).where(ReviewCheck.submission_id == sub_id)
                                  .order_by(ReviewCheck.checked_at.desc(), ReviewCheck.id.desc()))).scalars().all()
    done = [r for r in rows if r.checked_at]
    best = next((r for r in done if r.result in ("found", "missing")), done[0] if done else None)
    return best, any(r.result is None and r.label in MANUAL for r in rows)


async def finish_batches(session: AsyncSession) -> list[tuple[AutocheckBatch, list[ReviewCheck]]]:
    """Законченные «проверить все»: отметить и вернуть для сводки. Отчёты, которые тем временем уже решили, не ждём."""
    out = []
    for b in (await session.execute(select(AutocheckBatch).where(AutocheckBatch.done_at.is_(None)))).scalars().all():
        rows = (await session.execute(select(ReviewCheck).where(ReviewCheck.batch_id == b.id)
                                      .order_by(ReviewCheck.submission_id))).scalars().all()
        if any(r.result is None for r in rows):
            continue
        b.done_at = S.utcnow()
        out.append((b, rows))
    await session.flush()
    return out


CLAIM_TTL = timedelta(minutes=20)


async def claim(session: AsyncSession, agent: str, limit: int = 5) -> list[dict]:
    """Агент забирает подошедшие проверки. Взятая, но без ответа 20 минут — снова в очереди."""
    now = S.utcnow()
    await S.set_setting(session, "agent_seen", f"{now.isoformat()}Z|{agent[:40]}")
    if await mode(session) <= 0:
        return []
    # внеочередная проверка отчёта, который уже приняли, отклонили или вернули, — не нужна
    decided = select(Submission.id).where(Submission.status != "submitted")
    dropped = select(Submission.id).where(Submission.status.not_in(("submitted", "approved")))
    for label, ids in (("now", decided), ("one", dropped)):
        await session.execute(delete(ReviewCheck).where(ReviewCheck.result.is_(None), ReviewCheck.label == label,
                                                        ReviewCheck.submission_id.in_(ids))
                              .execution_options(synchronize_session="fetch"))
    rows = (await session.execute(select(ReviewCheck).where(
        ReviewCheck.result.is_(None), ReviewCheck.due_at <= now,
        (ReviewCheck.claimed_at.is_(None)) | (ReviewCheck.claimed_at < now - CLAIM_TTL))
        .order_by(ReviewCheck.due_at).limit(limit))).scalars().all()
    for r in rows:
        r.claimed_at = now
    scan = min(200, max(20, int(await S.get_num(session, "review_scan_limit") or 100)))
    sim = await similarity(session)
    days = await date_days(session)
    out = []
    for r in rows:
        sub = await session.get(Submission, r.submission_id)
        # когда исполнитель сдал отчёт: агент сверит с датой отзыва и не будет листать отзывы старше задания
        done = sub.submitted_at if sub else None
        out.append({"id": r.id, "url": r.url, "platform": r.platform or platform_of(r.url) or "yandex", "label": r.label,
                    "mode": "text", "text": r.text, "limit": scan, "similarity": sim, "date_days": days,
                    "done_at": done.isoformat() + "Z" if done else None})
    return out


async def similarity(session: AsyncSession) -> int:
    """С какого сходства текста отзыв считается найденным, %. Меньше — текст не тот."""
    return min(95, max(50, int(await S.get_num(session, "review_similarity") or 70)))


async def date_days(session: AsyncSession) -> int:
    """На сколько дней дата отзыва может отличаться от дня сдачи отчёта (0 — день в день)."""
    return min(7, max(0, int(await S.get_num(session, "review_date_days"))))


def done_day(sub: Submission) -> date | None:
    """День сдачи отчёта по местному времени — с ним агент сверяет дату отзыва."""
    if not sub or not sub.submitted_at:
        return None
    from zoneinfo import ZoneInfo

    from .config import settings
    return sub.submitted_at.replace(tzinfo=ZoneInfo("UTC")).astimezone(ZoneInfo(settings.TZ)).date()


def reject_why(chk: ReviewCheck | None, sub: Submission | None, sim: int = 70, wait_h: float = 72) -> str | None:
    """Повод отклонить отчёт по итогу автопроверки — или None. Бот сам не отклоняет: менеджер видит
    «Рекомендую отклонить» и решает одной кнопкой, причина уходит исполнителю.
    Дата отзыва не совпала со сдачей отчёта (запас — настройка review_date_days) — сразу.
    Текст не найден (сходство ниже порога) — только после второй проверки через сутки: свежий отзыв бывает на модерации."""
    if not chk or not sub or sub.status != "submitted" or not chk.checked_at or chk.label == "hold":
        return None
    if chk.result == "found" and chk.date_flag in ("before", "after"):
        done = done_day(sub)
        rd = f" ({chk.review_date:%d.%m})" if chk.review_date else ""
        when = "раньше" if chk.date_flag == "before" else "позже"
        return (f"Дата отзыва {where(chk.platform)}{rd} не совпадает с днём сдачи отчёта"
                f"{f' ({done:%d.%m})' if done else ''}: отзыв {when}")
    if chk.result == "missing":
        late = chk.label == "retry" or (chk.label in MANUAL and sub.submitted_at is not None
                                        and chk.checked_at - sub.submitted_at >= timedelta(hours=wait_h) + RETRY_AFTER)
        if late:
            return f"Отзыв не найден {where(chk.platform)}: текст похож на выданный меньше чем на {sim}%"
    return None


DATE_FLAGS = ("ok", "before", "after")


def parse_review_date(raw) -> date | None:
    try:
        return date.fromisoformat(str(raw or "").strip()[:10])
    except ValueError:
        return None


def date_line(chk: ReviewCheck, sub: Submission | None) -> str:
    """Строка для сообщения менеджеру: дата отзыва на картах против дня сдачи отчёта. Пусто — сверять не с чем."""
    if chk.result != "found" or chk.date_flag not in DATE_FLAGS or not sub or not sub.submitted_at:
        return ""
    from zoneinfo import ZoneInfo

    from .config import settings
    done = sub.submitted_at.replace(tzinfo=ZoneInfo("UTC")).astimezone(ZoneInfo(settings.TZ)).date()
    rd = f"Отзыв от {chk.review_date:%d.%m}, отчёт" if chk.review_date else "Отчёт"
    if chk.date_flag == "before":
        return f"\n⚠️ {rd} сдан {done:%d.%m}: отзыв раньше задания — похоже, чужой или старый. Сравни автора и дату."
    if chk.date_flag == "after":
        return f"\n⚠️ {rd} сдан {done:%d.%m}: отзыв позже, чем сдан отчёт."
    return f"\n📅 {rd} сдан {done:%d.%m}." if chk.review_date else ""


async def submit(session: AsyncSession, chk_id: int, agent: str, data: dict, photo: bytes | None) -> tuple[ReviewCheck | None, str | None]:
    """Итог от агента. Возвращает (проверка, о чём написать менеджеру: found / missing / hold_found / hold_missing / None)."""
    chk = await session.get(ReviewCheck, chk_id)
    if not chk or chk.result is not None:
        return None, None
    res = str(data.get("result") or "error")
    chk.result = res if res in RESULTS else "error"
    try:
        chk.http_status = int(data["http"]) if data.get("http") not in (None, "") else None
        chk.ms = int(data["ms"]) if data.get("ms") not in (None, "") else None
        chk.score = int(float(data["score"])) if data.get("score") not in (None, "") else None
    except (TypeError, ValueError):
        pass
    chk.note = str(data.get("note") or "")[:300]
    chk.checked_at, chk.agent = S.utcnow(), agent[:40]
    if chk.result == "found":  # старый агент (до 2.3) дату не присылает — тогда пусто
        chk.review_date = parse_review_date(data.get("review_date"))
        flag = str(data.get("date_flag") or "")
        chk.date_flag = flag if flag in DATE_FLAGS else None
    if photo:
        from . import images as IMG
        try:
            chk.photo_id = await IMG.store_photo(session, photo, None)
        except Exception:  # noqa: BLE001 — битый скрин не должен терять результат
            pass
    sub = await session.get(Submission, chk.submission_id)
    if not sub:
        return chk, None
    if chk.label in MANUAL:  # «проверить все сейчас»: только статус в отчёте, итог — одной сводкой
        if chk.result in ("found", "missing") or not sub.autocheck:
            sub.autocheck = chk.result
        return chk, None
    sub.autocheck = chk.result
    if chk.result in ("captcha", "error"):  # площадка не ответила — попробуем ещё раз через час
        tries = (await session.execute(select(func.count(ReviewCheck.id)).where(
            ReviewCheck.submission_id == sub.id, ReviewCheck.label == chk.label))).scalar_one()
        if tries <= MAX_SOON:
            session.add(ReviewCheck(submission_id=sub.id, url=chk.url, platform=chk.platform, mode="text", text=chk.text,
                                    due_at=S.utcnow() + SOON, label=chk.label))
        return chk, None
    if chk.label == "hold":
        return chk, "hold_found" if chk.result == "found" else "hold_missing"
    if chk.result == "found":
        return chk, "found" if sub.status == "submitted" else None  # уже принят и на месте — писать незачем
    if chk.label == "72h":  # не нашёл — модерация бывает долгой: ещё раз через сутки
        session.add(ReviewCheck(submission_id=sub.id, url=chk.url, platform=chk.platform, mode="text", text=chk.text,
                                due_at=S.utcnow() + RETRY_AFTER, label="retry"))
        return chk, None
    if sub.status not in ("submitted", "approved"):  # вернули, отклонили или бросил — сообщать не о чем
        return chk, None
    if sub.status == "approved" and not sub.autocheck_gone_at:
        sub.autocheck_gone_at = S.utcnow()
    return chk, "missing"


async def stats(session: AsyncSession, days: int = 30) -> dict:
    since = S.utcnow() - timedelta(days=days)
    counts = {k: 0 for k in RESULTS}
    for res, n in (await session.execute(select(ReviewCheck.result, func.count(ReviewCheck.id))
                                         .where(ReviewCheck.checked_at >= since).group_by(ReviewCheck.result))).all():
        counts[res] = n
    total = sum(counts.values())
    pending = (await session.execute(select(func.count(ReviewCheck.id)).where(ReviewCheck.result.is_(None)))).scalar_one()
    soon = (await session.execute(select(func.count(ReviewCheck.id)).where(
        ReviewCheck.result.is_(None), ReviewCheck.due_at <= S.utcnow()))).scalar_one()
    rows = (await session.execute(select(ReviewCheck, Task.title, User.id, User.full_name)
                                  .join(Submission, Submission.id == ReviewCheck.submission_id)
                                  .join(Task, Task.id == Submission.task_id).join(User, User.id == Submission.user_id).where(ReviewCheck.checked_at.is_not(None))
                                  .order_by(ReviewCheck.checked_at.desc()).limit(20))).all()
    last = [{"id": c.id, "sub": c.submission_id, "task": title, "url": c.url, "label": c.label, "result": c.result,
             "score": c.score, "note": c.note or "", "at": c.checked_at.isoformat() + "Z",
             "photo": f"/api/attach/{c.photo_id}" if c.photo_id else None,
             "worker": {"id": uid, "name": name or "Исполнитель"}} for c, title, uid, name in rows]
    seen = (await S.get_setting(session, "agent_seen")).split("|", 1)
    return {"mode": await mode(session), "days": days, "counts": counts, "total": total, "pending": pending,
            "due_now": soon, "last": last, "agent_seen": seen[0] or None,
            "agent_name": seen[1] if len(seen) > 1 else None,
            "scan_limit": int(await S.get_num(session, "review_scan_limit") or 100),
            "similarity": await similarity(session), "date_days": await date_days(session),
            "wait_hours": int(await S.get_num(session, "review_wait_hours") or 72)}


if __name__ == "__main__":  # токен агента с сервера: docker compose exec bot python -m bot.reviewcheck
    import asyncio

    async def _token() -> None:
        from .config import settings
        from .db import make_engine, make_sessionmaker
        engine = make_engine(settings.DATABASE_URL)
        async with make_sessionmaker(engine)() as session:
            print(await agent_token(session))
            await session.commit()
        await engine.dispose()
    asyncio.run(_token())
