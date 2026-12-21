"""Выгрузка отчётов со статусом отзыва: Excel-файлом (в чат с ботом или по ссылке) и живой CSV-ссылкой
для Google Таблиц (=IMPORTDATA), которая обновляется сама.

Цвет статуса:
  🟢 зелёный — отзыв на месте (автопроверка нашла его после отлёжки) или отчёт принят: можно платить;
  🟡 жёлтый — ждём: идёт отлёжка (первые 72 ч), проверка ещё не прошла, или ждёт менеджера;
  🔴 красный — не пройдено: отзыв не нашли после отлёжки, он пропал после принятия или отчёт отклонён.
"""

from __future__ import annotations

import csv
import io
import secrets
from datetime import timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from . import reviewcheck as RC
from . import services as S
from .config import settings
from .db import ReviewCheck, Submission, SubmissionStep, Task, User

MSK = ZoneInfo(settings.TZ)
GREEN, YELLOW, RED = "green", "yellow", "red"
EMOJI = {GREEN: "🟢", YELLOW: "🟡", RED: "🔴"}
REPORT = {"submitted": "На проверке", "approved": "Принят", "rejected": "Отклонён", "in_progress": "На доработке"}
COLUMNS = ["Сдан", "Статус отзыва", "Отчёт", "Задание", "Заведение", "Текст отзыва", "Исполнитель", "ID исполнителя",
           "Сумма, ₽", "Менеджер", "Автопроверка", "Ссылка от исполнителя", "№ отчёта"]
MAX_ROWS = 5000


def local(dt) -> str:
    return dt.replace(tzinfo=ZoneInfo("UTC")).astimezone(MSK).strftime("%d.%m.%Y %H:%M") if dt else ""


def status_of(sub: Submission, task: Task, checks: list[ReviewCheck], now, wait_h: float) -> tuple[str, str]:
    """(цвет, текст) для одного отчёта."""
    if sub.status == "rejected":
        return RED, "Отклонён менеджером"
    if sub.autocheck_gone_at or sub.hold_status == "failed":
        return RED, "Отзыв пропал после принятия"
    if not RC.target_of(task, sub):  # задание без автопроверки — по решению менеджера
        if sub.status == "approved":
            return GREEN, "Принят"
        return YELLOW, "На доработке" if sub.status == "in_progress" else "Ждёт проверки менеджера"
    decisive = [c for c in checks if c.result in ("found", "missing")]
    last = decisive[-1] if decisive else None
    age = (now - sub.submitted_at).total_seconds() / 3600 if sub.submitted_at else 0
    days = f"{wait_h / 24:g} дн." if wait_h % 24 == 0 else f"{wait_h:g} ч"
    if last and last.result == "found":
        score = f" ({last.score}%)" if last.score else ""
        return GREEN, ("Отзыв на месте" + score + (" — принят" if sub.status == "approved" else " — можно принимать"))
    if age < wait_h:
        return YELLOW, f"Отлёжка: проверим через {max(1, round(wait_h - age))} ч"
    if last and last.result == "missing":
        retry = any(c.result is None for c in checks)
        return RED, f"Не найден за {days}" + (" (ещё раз проверим через сутки)" if retry else "")
    return YELLOW, "Ждём проверку агентом"


async def collect(session: AsyncSession, view, days: int) -> list[dict]:
    now = S.utcnow()
    since = now - timedelta(days=days)
    wait_h = float(await S.get_num(session, "review_wait_hours") or 72)
    q = (select(Submission, Task).join(Task, Task.id == Submission.task_id)
         .where(Submission.submitted_at.is_not(None), Submission.submitted_at >= since,
                Submission.status.in_(("submitted", "approved", "rejected", "in_progress")))
         .order_by(Submission.submitted_at.desc()).limit(MAX_ROWS))
    cond = S.view_cond(view)
    if cond is not None:
        q = q.where(cond)
    pairs = (await session.execute(q)).all()
    if not pairs:
        return []
    ids = [s.id for s, _ in pairs]
    checks: dict[int, list[ReviewCheck]] = {}
    for c in (await session.execute(select(ReviewCheck).where(ReviewCheck.submission_id.in_(ids))
                                    .order_by(ReviewCheck.checked_at.is_(None), ReviewCheck.checked_at, ReviewCheck.id))).scalars():
        checks.setdefault(c.submission_id, []).append(c)
    links: dict[int, str] = {}
    for sid, text in (await session.execute(select(SubmissionStep.submission_id, SubmissionStep.proof_text)
                                            .where(SubmissionStep.submission_id.in_(ids)))).all():
        if sid not in links:
            found = S.links_in(text)
            if found:
                links[sid] = found[0].rstrip(").,;")
    users = {u.id: u for u in (await session.execute(select(User).where(
        User.id.in_({s.user_id for s, _ in pairs} | {t.created_by for _, t in pairs if t.created_by})))).scalars()}
    rows = []
    for sub, task in pairs:
        if sub.status == "in_progress" and sub.revision_step is None:
            continue  # в работе после сдачи бывает только доработка
        color, text = status_of(sub, task, checks.get(sub.id, []), now, wait_h)
        done = [c for c in checks.get(sub.id, []) if c.result]
        last = done[-1] if done else None
        w = users.get(sub.user_id)
        m = users.get(task.created_by) if task.created_by else None
        rows.append({
            "color": color,
            "values": [
                local(sub.submitted_at), f"{EMOJI[color]} {text}", REPORT.get(sub.status, sub.status), task.title,
                task.ac_url or "", sub.review_text or task.ac_text or "",
                (w.full_name or "") + (f" @{w.username}" if w and w.username else "") if w else "", sub.user_id,
                float(sub.reward), (m.full_name if m else "Админ") if task.created_by else "Админ",
                (f"{RC_NAMES.get(last.result, last.result)}{f' {last.score}%' if last.score else ''}, {local(last.checked_at)}"
                 if last else ""),
                links.get(sub.id, ""), sub.id,
            ],
        })
    return rows


RC_NAMES = {"found": "найден", "missing": "не найден", "captcha": "капча", "unclear": "не загрузилось", "error": "ошибка"}


def to_csv(rows: list[dict]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(COLUMNS)
    for r in rows:
        w.writerow(r["values"])
    return buf.getvalue()


FILL = {GREEN: ("C6EFCE", "006100", "EEF8F0"), YELLOW: ("FFEB9C", "7A4A00", "FFF9E6"), RED: ("FFC7CE", "9C0006", "FFF0F2")}
WIDTHS = [16, 40, 13, 30, 36, 50, 26, 14, 10, 18, 28, 36, 10]


def to_xlsx(rows: list[dict], title: str = "Отчёты") -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    wb = Workbook()
    ws = wb.active
    ws.title = title[:31]
    ws.append(COLUMNS)
    for c in ws[1]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor="C44A6E")
        c.alignment = Alignment(vertical="center", wrap_text=True)
    for r in rows:
        ws.append(r["values"])
        strong, ink, soft = FILL[r["color"]]
        row = ws.max_row
        for col in range(1, len(COLUMNS) + 1):
            cell = ws.cell(row=row, column=col)
            cell.fill = PatternFill("solid", fgColor=soft)
            cell.alignment = Alignment(vertical="top", wrap_text=col in (2, 4, 6, 11))
        st = ws.cell(row=row, column=2)
        st.fill = PatternFill("solid", fgColor=strong)
        st.font = Font(bold=True, color=ink)
        ws.cell(row=row, column=9).number_format = "#,##0.00"
        for col in (5, 12):
            cell = ws.cell(row=row, column=col)
            if str(cell.value or "").startswith("http"):
                cell.hyperlink = cell.value
                cell.font = Font(color="0563C1", underline="single")
    for i, wdt in enumerate(WIDTHS, 1):
        ws.column_dimensions[get_column_letter(i)].width = wdt
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(COLUMNS))}{max(1, ws.max_row)}"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ---------------------------------------------------------------- ключ живой ссылки (для Google Таблиц)
async def export_key(session: AsyncSession, user_id: int, renew: bool = False) -> str:
    key = await S.get_setting(session, f"export_key_{user_id}")
    if key and not renew:
        return key
    if key:
        await S.set_setting(session, f"export_by_{key}", "")
    key = secrets.token_urlsafe(18)
    await S.set_setting(session, f"export_key_{user_id}", key)
    await S.set_setting(session, f"export_by_{key}", str(user_id))
    return key


async def user_by_key(session: AsyncSession, key: str) -> int | None:
    if not key or len(key) > 64:
        return None
    uid = await S.get_setting(session, f"export_by_{key}")
    return int(uid) if uid and uid.isdigit() else None
