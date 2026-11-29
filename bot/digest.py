"""Ежедневная сводка: менеджеру — по его заданиям, админу — по всей площадке. Шлётся, только если есть о чём."""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from . import antifraud as AF
from . import services as S
from .db import Submission, Task, User, Withdrawal, utcnow
from .utils import h


async def _owner_stats(session: AsyncSession, owner_id: int | None) -> dict:
    """owner_id=None — вся площадка."""
    def own(q):
        q = q.join(Task, Task.id == Submission.task_id)
        return q if owner_id is None else q.where(Task.created_by == owner_id)

    today = S.local_day_start_utc()
    yesterday = today - timedelta(days=1)
    remind_h = float(await S.get_num(session, "review_remind_hours")) or 24
    pending = (await session.execute(own(select(func.count(Submission.id)).where(Submission.status == "submitted")))).scalar_one()
    stale = (await session.execute(own(select(func.count(Submission.id)).where(
        Submission.status == "submitted", Submission.submitted_at < utcnow() - timedelta(hours=remind_h))))).scalar_one()
    rewards = (await session.execute(own(select(Submission.reward).where(
        Submission.status == "approved", Submission.reviewed_at >= yesterday, Submission.reviewed_at < today)))).scalars().all()
    pct, fmin = await S.get_num(session, "fee_percent"), await S.get_num(session, "fee_min")
    paid = sum((Decimal(r) for r in rewards), Decimal(0))
    fee = sum((S.fee_for(Decimal(r), pct, fmin) for r in rewards), Decimal(0))
    tq = select(Task).where(Task.status == "active", Task.total_limit > 0)
    if owner_id is not None:
        tq = tq.where(Task.created_by == owner_id)
    sold_out = []
    for t in (await session.execute(tq)).scalars():
        used = (await session.execute(select(func.count(Submission.id)).where(
            Submission.task_id == t.id, Submission.status.in_(S.ACTIVE_SUB)))).scalar_one()
        if used >= t.total_limit:
            sold_out.append(t.title)
    return {"pending": pending, "stale": stale, "approved": len(rewards), "paid": paid, "fee": fee, "sold_out": sold_out}


def _lines(st: dict, platform: bool) -> list[str]:
    out = [f"📥 Ждут проверки: <b>{st['pending']}</b>" + (f", из них дольше суток: <b>{st['stale']}</b>" if st["stale"] else "")]
    if st["approved"]:
        spent = "выплачено исполнителям" if platform else "потрачено"
        out.append(f"✅ Вчера принято: <b>{st['approved']}</b> · {spent} {S.fmt_money(st['paid'])}"
                   + (f" · комиссия {S.fmt_money(st['fee'])}" if st["fee"] else ""))
    if st["sold_out"]:
        names = ", ".join(f"«{h(x)}»" for x in st["sold_out"][:5]) + (" и др." if len(st["sold_out"]) > 5 else "")
        out.append(f"🏁 Закончились по лимиту: {names}")
    return out


async def manager_digest(session: AsyncSession, manager: User) -> str | None:
    st = await _owner_stats(session, manager.id)
    if not (st["pending"] or st["approved"] or st["sold_out"]):
        return None
    return "☀️ <b>Сводка по твоим заданиям</b>\n\n" + "\n".join(_lines(st, platform=False))


async def admin_digest(session: AsyncSession) -> str | None:
    st = await _owner_stats(session, None)
    today = S.local_day_start_utc()
    new = (await session.execute(select(func.count(User.id)).where(
        User.role == "user", User.created_at >= today - timedelta(days=1), User.created_at < today))).scalar_one()
    wd = (await session.execute(select(func.count(Withdrawal.id), func.coalesce(func.sum(Withdrawal.amount), 0)).where(
        Withdrawal.status == "pending"))).one()
    sus = await AF.suspicious_referrers(session)
    if not (st["pending"] or st["approved"] or st["sold_out"] or new or wd[0] or sus):
        return None
    lines = _lines(st, platform=True)
    lines.append(f"👋 Новых исполнителей вчера: <b>{new}</b>")
    if wd[0]:
        lines.append(f"💸 Заявок на вывод: <b>{wd[0]}</b> на {S.fmt_money(wd[1])}")
    if sus:
        lines.append(f"⚠️ Подозрительные приглашения у {len(sus)} чел. (подробнее во вкладке «Аналитика»)")
    return "☀️ <b>Сводка по площадке</b>\n\n" + "\n".join(lines)
