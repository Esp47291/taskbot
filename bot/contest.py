"""Конкурс приглашений: каждую неделю (пн 00:00 — вс 24:00 по Москве) приз тому, кто привёл больше всех
друзей. Друг засчитывается, когда пришёл на этой неделе и у него принято хотя бы одно задание —
так пачки пустых аккаунтов ничего не дают. Подозрительные пригласившие (антифрод) приз не получают."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from . import antifraud as AF
from . import services as S
from .config import settings
from .db import Submission, Task, User

MSK = ZoneInfo(settings.TZ)


def week_bounds(now: datetime | None = None, offset: int = 0) -> tuple[datetime, datetime]:
    """Начало и конец недели (наивный UTC, как в базе). offset=-1 — прошлая неделя."""
    now = (now or S.utcnow()).replace(tzinfo=timezone.utc).astimezone(MSK)
    start = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    start += timedelta(weeks=offset)
    end = start + timedelta(weeks=1)
    to_utc = lambda d: d.astimezone(timezone.utc).replace(tzinfo=None)  # noqa: E731
    return to_utc(start), to_utc(end)


async def standings(session: AsyncSession, start: datetime, end: datetime) -> list[dict]:
    """[{user_id, count, at}] — по убыванию; at — когда засчитан последний друг (при равенстве раньше — выше)."""
    first = (select(Submission.user_id.label("uid"), func.min(Submission.reviewed_at).label("first"))
             .join(Task, Task.id == Submission.task_id)  # обучение не в счёт: его сделает любой новый аккаунт
             .where(Submission.status == "approved", Submission.reviewed_at.is_not(None), Task.newbie_only.is_(False))
             .group_by(Submission.user_id).subquery())
    rows = (await session.execute(
        select(User.referrer_id, func.count(User.id), func.max(first.c.first))
        .join(first, first.c.uid == User.id)
        .where(User.referrer_id.is_not(None), User.created_at >= start, User.created_at < end,
               first.c.first < end, User.is_banned.is_(False))
        .group_by(User.referrer_id))).all()
    staff = set(settings.admin_ids)
    if rows:
        staff |= set((await session.execute(select(User.id).where(
            User.id.in_([r[0] for r in rows]), User.role.in_(("admin", "manager"))))).scalars())
    out = [{"user_id": r, "count": c, "at": at} for r, c, at in rows if r not in staff]
    out.sort(key=lambda x: (-x["count"], x["at"]))
    return out


def short_name(u: User | None) -> str:
    if not u:
        return "Участник"
    parts = (u.full_name or "").split()
    if not parts:
        return f"Участник {str(u.id)[-3:]}"
    return parts[0] + (f" {parts[1][0]}." if len(parts) > 1 and parts[1] else "")


async def board(session: AsyncSession, user_id: int) -> dict:
    prize = await S.get_num(session, "contest_prize")
    start, end = week_bounds()
    rows = await standings(session, start, end)
    top = []
    for i, r in enumerate(rows[:10]):
        u = await session.get(User, r["user_id"])
        top.append({"place": i + 1, "name": short_name(u), "count": r["count"], "me": r["user_id"] == user_id})
    mine = next(((i + 1, r["count"]) for i, r in enumerate(rows) if r["user_id"] == user_id), (None, 0))
    last = await S.get_setting(session, "contest_last_winner")
    return {"prize": float(prize), "on": prize > 0, "ends_at": end.isoformat() + "Z", "top": top,
            "me": {"place": mine[0], "count": mine[1]}, "last_winner": last or None}


async def award(session: AsyncSession) -> dict | None:
    """Раз в неделю: приз победителю прошлой недели. Возвращает {user_id, count, prize} или None."""
    prize = await S.get_num(session, "contest_prize")
    start, end = week_bounds(offset=-1)
    key = "contest_paid_" + start.strftime("%Y%m%d")
    if prize <= 0 or await S.get_setting(session, key):
        return None
    winner = None
    for r in await standings(session, start, end):
        if not await AF.referral_flag(session, r["user_id"]):
            winner = r
            break
    await S.set_setting(session, key, str(winner["user_id"]) if winner else "-")
    if not winner:
        return None
    await S.change_balance(session, winner["user_id"], Decimal(prize), "contest",
                           f"Конкурс приглашений: {winner['count']} друзей за неделю")
    u = await session.get(User, winner["user_id"])
    await S.set_setting(session, "contest_last_winner", f"{short_name(u)} · {winner['count']} друзей")
    return {"user_id": winner["user_id"], "count": winner["count"], "prize": prize}
