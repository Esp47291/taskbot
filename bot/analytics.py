"""Аналитика по исполнителям: откуда пришли, как часто заходят, сколько делают и сколько приносят.

Прибыль платформы с исполнителя:
    доход   = комиссия с каждого принятого задания (fee_percent от выплаты, не меньше fee_min; платит менеджер)
    расходы = приветственный бонус + бонусы за попытку + реферальные выплаты, начисленные за его задания
    прибыль = доход − расходы
Комиссия считается по текущим настройкам, как и во вкладке «Комиссия».
"""
from __future__ import annotations

import re
import secrets
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from . import services as S
from .db import Event, Submission, Task, TrafficSource, Transaction, User, UserDay, Withdrawal, utcnow

PERIODS = {"7": 7, "30": 30, "90": 90, "all": None}
COST_KINDS = ("welcome", "bonus")
REF_KINDS = ("ref_l1", "ref_l2")
SORTS = ("profit", "tasks", "recent", "new", "days")
SOURCE_NAMES = {"ref": "Приглашения друзей", None: "Сами нашли бота"}
CODE_RE = re.compile(r"^[a-z0-9_-]{2,24}$")


def _f(v) -> float:
    return float(Decimal(v or 0).quantize(S.CENT))


def today_local() -> date:
    return S.to_local(utcnow()).date()


def period_start(days: int | None) -> tuple[datetime | None, date | None]:
    """Начало периода «последние N дней, включая сегодня» по местному времени: (naive UTC, местная дата)."""
    if days is None:
        return None, None
    start = S.local_day_start_utc() - timedelta(days=days - 1)
    return start, today_local() - timedelta(days=days - 1)


async def _fee_params(session: AsyncSession) -> tuple[Decimal, Decimal]:
    return await S.get_num(session, "fee_percent"), await S.get_num(session, "fee_min")


def _fee_expr(pct: Decimal, fmin: Decimal):
    raw = Submission.reward * pct / 100
    return func.coalesce(func.sum(case((raw > fmin, raw), else_=fmin)), 0)


async def _money_by_user(session: AsyncSession, since: datetime | None = None, users=None) -> dict[int, dict]:
    """Доход (комиссия), расходы и выплаты по исполнителям. since — только операции начиная с этого момента."""
    pct, fmin = await _fee_params(session)
    out: dict[int, dict] = defaultdict(lambda: {"fee": Decimal(0), "cost": Decimal(0), "paid": Decimal(0)})
    q = select(Submission.user_id, _fee_expr(pct, fmin), func.coalesce(func.sum(Submission.reward), 0)).where(
        Submission.status == "approved")
    if since is not None:
        q = q.where(Submission.reviewed_at >= since)
    if users is not None:
        q = q.where(Submission.user_id.in_(users))
    for uid, fee, paid in (await session.execute(q.group_by(Submission.user_id))).all():
        out[uid]["fee"] += Decimal(fee)
        out[uid]["paid"] += Decimal(paid)
    # бонусы самому исполнителю
    q = select(Transaction.user_id, func.sum(Transaction.amount)).where(Transaction.kind.in_(COST_KINDS))
    if since is not None:
        q = q.where(Transaction.created_at >= since)
    if users is not None:
        q = q.where(Transaction.user_id.in_(users))
    for uid, amount in (await session.execute(q.group_by(Transaction.user_id))).all():
        out[uid]["cost"] += Decimal(amount or 0)
    # реферальные выплаты другим за его задания
    q = (select(Submission.user_id, func.sum(Transaction.amount))
         .join(Submission, Submission.id == Transaction.submission_id)
         .where(Transaction.kind.in_(REF_KINDS)))
    if since is not None:
        q = q.where(Transaction.created_at >= since)
    if users is not None:
        q = q.where(Submission.user_id.in_(users))
    for uid, amount in (await session.execute(q.group_by(Submission.user_id))).all():
        out[uid]["cost"] += Decimal(amount or 0)
    return out


def _workers():
    return select(User.id).where(User.role == "user")


# ---------------------------------------------------------------- обзор


async def overview(session: AsyncSession, days: int | None) -> dict:
    since, since_day = period_start(days)
    today = today_local()
    workers = _workers()

    async def count(q) -> int:
        return (await session.execute(q)).scalar_one()

    total = await count(select(func.count(User.id)).where(User.role == "user"))
    new_q = select(User.id, User.created_at).where(User.role == "user")
    if since is not None:
        new_q = new_q.where(User.created_at >= since)
    cohort = {uid: created for uid, created in (await session.execute(new_q)).all()}
    active_q = select(func.count(func.distinct(UserDay.user_id))).where(UserDay.user_id.in_(workers))
    active = await count(active_q.where(UserDay.day >= since_day) if since_day else active_q)
    active_today = await count(active_q.where(UserDay.day == today))
    active_7 = await count(active_q.where(UserDay.day >= today - timedelta(days=6)))

    # воронка новичков периода: какой шаг сделали хотя бы раз
    ids = list(cohort)

    async def reached(q) -> int:
        return len(set((await session.execute(q)).scalars())) if ids else 0

    funnel = [
        ("Пришли", len(ids)),
        ("Открыли задания", await reached(select(Event.user_id).where(
            Event.user_id.in_(ids), Event.step.in_(("open_categories", "view_task", "start_task"))))),
        ("Взяли задание", await reached(select(Submission.user_id).where(Submission.user_id.in_(ids)))),
        ("Сдали отчёт", await reached(select(Submission.user_id).where(
            Submission.user_id.in_(ids), Submission.submitted_at.is_not(None)))),
        ("Получили оплату", await reached(select(Submission.user_id).where(
            Submission.user_id.in_(ids), Submission.status == "approved"))),
        ("Вывели деньги", await reached(select(Withdrawal.user_id).where(
            Withdrawal.user_id.in_(ids), Withdrawal.status == "paid"))),
    ]
    # Открыть задания можно было и до того, как появились события в Mini App: шаг не меньше следующего
    for i in range(len(funnel) - 2, 0, -1):
        funnel[i] = (funnel[i][0], max(funnel[i][1], funnel[i + 1][1]))

    # возвраты: из тех, кто пришёл не меньше N дней назад, сколько заходили на N-й день и позже
    days_by_user: dict[int, list[date]] = defaultdict(list)
    if ids:
        for uid, d in (await session.execute(select(UserDay.user_id, UserDay.day).where(UserDay.user_id.in_(ids)))).all():
            days_by_user[uid].append(d)
    retention = []
    for n in (1, 7, 30):
        base = [uid for uid, created in cohort.items() if (today - S.to_local(created).date()).days >= n]
        back = sum(1 for uid in base if any((d - S.to_local(cohort[uid]).date()).days >= n for d in days_by_user[uid]))
        retention.append({"day": n, "base": len(base), "back": back, "pct": round(back / len(base) * 100) if base else None})

    # деньги за период (по всем исполнителям)
    money = await _money_by_user(session, since, users=workers)
    fee = sum((m["fee"] for m in money.values()), Decimal(0))
    cost = sum((m["cost"] for m in money.values()), Decimal(0))
    paid = sum((m["paid"] for m in money.values()), Decimal(0))
    q = select(func.count(Submission.id)).where(Submission.status == "approved", Submission.user_id.in_(workers))
    approved = await count(q.where(Submission.reviewed_at >= since) if since else q)
    q = select(func.count(Submission.id)).where(Submission.user_id.in_(workers))
    taken = await count(q.where(Submission.started_at >= since) if since else q)

    # по дням: новые и активные (для «всё время» — последние 30 дней)
    span = min(days or 30, 90)
    first = today - timedelta(days=span - 1)
    new_by_day: dict[date, int] = defaultdict(int)
    for (created,) in (await session.execute(select(User.created_at).where(
            User.role == "user", User.created_at >= S.local_day_start_utc() - timedelta(days=span - 1)))).all():
        new_by_day[S.to_local(created).date()] += 1
    act_by_day = dict((await session.execute(
        select(UserDay.day, func.count(UserDay.user_id)).where(UserDay.user_id.in_(workers), UserDay.day >= first)
        .group_by(UserDay.day))).all())
    series = [{"day": (first + timedelta(days=i)).isoformat(), "new": new_by_day.get(first + timedelta(days=i), 0),
               "active": int(act_by_day.get(first + timedelta(days=i), 0))} for i in range(span)]

    # выплаты за период по способам: рубли со счёта и что ушло фактически (₽, ⭐, USDT)
    wq = select(Withdrawal.method, Withdrawal.payout_asset, func.count(Withdrawal.id), func.coalesce(func.sum(Withdrawal.amount), 0),
                func.coalesce(func.sum(Withdrawal.payout_amount), 0)).where(Withdrawal.status == "paid")
    if since is not None:
        wq = wq.where(Withdrawal.processed_at >= since)
    payouts = {}
    for method, asset, n, rub, native in (await session.execute(wq.group_by(Withdrawal.method, Withdrawal.payout_asset))).all():
        p = payouts.setdefault(method, {"method": method, "name": S.PAYOUT_METHODS.get(method, method), "count": 0, "rub": Decimal(0),
                                        "native": Decimal(0), "asset": None})
        p["count"] += n
        p["rub"] += Decimal(rub)
        if asset and asset != "RUB":
            p["native"] += Decimal(native)
            p["asset"] = asset
    payout_rows = [{**p, "rub": _f(p["rub"]), "native": float(p["native"])} for p in
                   sorted(payouts.values(), key=lambda x: ("card", "stars", "crypto").index(x["method"]) if x["method"] in ("card", "stars", "crypto") else 9)]

    activated = funnel[4][1]
    return {
        "payouts": payout_rows,
        "payouts_total": _f(sum((p["rub"] for p in payouts.values()), Decimal(0))),
        "period": days,
        "workers_total": total,
        "new": len(ids),
        "active": active,
        "active_today": active_today,
        "active_7": active_7,
        "activated": activated,
        "activation_pct": round(activated / len(ids) * 100) if ids else None,
        "taken": taken,
        "approved": approved,
        "paid": _f(paid),
        "fee": _f(fee),
        "cost": _f(cost),
        "profit": _f(fee - cost),
        "per_active": _f((fee - cost) / active) if active else None,
        "funnel": [{"name": n, "count": c} for n, c in funnel],
        "retention": retention,
        "series": series,
    }


# ---------------------------------------------------------------- источники


async def sources_report(session: AsyncSession, bot_username: str) -> list[dict]:
    """Все источники за всё время: сколько пришло, сколько дошли до оплаты, сколько принесли и окупились ли."""
    defined = (await session.execute(select(TrafficSource).order_by(TrafficSource.id.desc()))).scalars().all()
    users = (await session.execute(select(User.id, User.source).where(User.role == "user"))).all()
    by_src: dict[str | None, list[int]] = defaultdict(list)
    for uid, src in users:
        by_src[src].append(uid)
    money = await _money_by_user(session)
    approved = dict((await session.execute(
        select(Submission.user_id, func.count(Submission.id)).where(Submission.status == "approved")
        .group_by(Submission.user_id))).all())
    week_ago = today_local() - timedelta(days=6)
    active7 = set((await session.execute(select(UserDay.user_id).where(UserDay.day >= week_ago))).scalars())

    def row(key, name, cost: Decimal, extra: dict) -> dict:
        ids = by_src.get(key, [])
        fee = sum((money[u]["fee"] for u in ids if u in money), Decimal(0))
        spent = sum((money[u]["cost"] for u in ids if u in money), Decimal(0))
        act = sum(1 for u in ids if approved.get(u))
        profit = fee - spent
        return {
            "key": key, "name": name, "users": len(ids), "active_7": sum(1 for u in ids if u in active7),
            "activated": act, "activation_pct": round(act / len(ids) * 100) if ids else None,
            "tasks": sum(approved.get(u, 0) for u in ids), "fee": _f(fee), "cost": _f(spent), "profit": _f(profit),
            "ad_cost": _f(cost), "per_user": _f(cost / len(ids)) if ids and cost else None,
            "per_activated": _f(cost / act) if act and cost else None,
            "result": _f(profit - cost), **extra,
        }

    out = [row(s.code, s.name, Decimal(s.cost or 0), {
        "id": s.id, "code": s.code, "archived": s.archived,
        "link": f"https://t.me/{bot_username}?start={S.SOURCE_PREFIX}{s.code}",
    }) for s in defined]
    known = {s.code for s in defined}
    out += [row(k, SOURCE_NAMES.get(k, f"Ссылка {k}"), Decimal(0), {"id": None, "builtin": True})
            for k in ["ref", None] + sorted(k for k in by_src if k not in known and k not in ("ref", None))]
    return out


_TR = dict(zip("абвгдеёжзийклмнопрстуфхцчшщъыьэюя",
               ["a", "b", "v", "g", "d", "e", "e", "zh", "z", "i", "y", "k", "l", "m", "n", "o", "p", "r", "s", "t", "u",
                "f", "h", "c", "ch", "sh", "sch", "", "y", "", "e", "yu", "ya"]))


async def cities_report(session: AsyncSession, limit: int = 8) -> dict:
    """Исполнители по городам: сколько всего, заходили за неделю, дошли до оплаты. Остальные города — одной строкой."""
    users = (await session.execute(select(User.id, User.city).where(User.role == "user"))).all()
    week_ago = today_local() - timedelta(days=6)
    active7 = set((await session.execute(select(UserDay.user_id).where(UserDay.day >= week_ago))).scalars())
    paid = set((await session.execute(select(Submission.user_id).where(Submission.status == "approved"))).scalars())
    agg: dict[str | None, dict] = defaultdict(lambda: {"users": 0, "active_7": 0, "activated": 0})
    for uid, city in users:
        a = agg[city]
        a["users"] += 1
        a["active_7"] += uid in active7
        a["activated"] += uid in paid
    named = sorted(((c, v) for c, v in agg.items() if c), key=lambda x: -x[1]["users"])
    rows = [{"name": c, **v} for c, v in named[:limit]]
    rest = named[limit:]
    if rest:
        rows.append({"name": f"Ещё {len(rest)} {'город' if len(rest) == 1 else 'города' if len(rest) < 5 else 'городов'}",
                     "users": sum(v["users"] for _, v in rest), "active_7": sum(v["active_7"] for _, v in rest),
                     "activated": sum(v["activated"] for _, v in rest), "other": True})
    return {"rows": rows, "unknown": agg[None]["users"] if None in agg else 0, "total": len(users)}


def make_code(name: str) -> str:
    """Код ссылки из названия: «Канал Мода» → kanal-moda-3f2a."""
    latin = "".join(_TR.get(ch, ch) for ch in name.lower())
    base = re.sub(r"[^a-z0-9]+", "-", latin).strip("-")[:16].strip("-")
    return (base or "src") + "-" + secrets.token_hex(2)


async def create_source(session: AsyncSession, name: str, cost: Decimal, code: str | None = None) -> TrafficSource:
    name = name.strip()[:64]
    if not name:
        raise ValueError("name")
    code = (code or "").strip().lower() or make_code(name)
    if not CODE_RE.match(code):
        raise ValueError("code")
    if await session.scalar(select(TrafficSource.id).where(TrafficSource.code == code)):
        raise ValueError("code_taken")
    src = TrafficSource(name=name, code=code, cost=cost)
    session.add(src)
    await session.flush()
    return src


# ---------------------------------------------------------------- исполнители


async def _worker_rows(session: AsyncSession, ids: list[int] | None = None) -> list[dict]:
    q = select(User).where(User.role == "user")
    if ids is not None:
        q = q.where(User.id.in_(ids))
    users = (await session.execute(q)).scalars().all()
    if not users:
        return []
    uids = [u.id for u in users] if ids is not None else None

    def scoped(q, col):
        return q.where(col.in_(uids)) if uids is not None else q

    subs: dict[int, dict[str, int]] = defaultdict(dict)
    for uid, status, n in (await session.execute(scoped(
            select(Submission.user_id, Submission.status, func.count(Submission.id)), Submission.user_id)
            .group_by(Submission.user_id, Submission.status))).all():
        subs[uid][status] = n
    days = {uid: (n, first, last) for uid, n, first, last in (await session.execute(scoped(
        select(UserDay.user_id, func.count(UserDay.day), func.min(UserDay.day), func.max(UserDay.day)), UserDay.user_id)
        .group_by(UserDay.user_id))).all()}
    month_ago = today_local() - timedelta(days=29)
    days30 = dict((await session.execute(scoped(
        select(UserDay.user_id, func.count(UserDay.day)).where(UserDay.day >= month_ago), UserDay.user_id)
        .group_by(UserDay.user_id))).all())
    withdrawn = dict((await session.execute(scoped(
        select(Withdrawal.user_id, func.sum(Withdrawal.amount)).where(Withdrawal.status == "paid"), Withdrawal.user_id)
        .group_by(Withdrawal.user_id))).all())
    invited = dict((await session.execute(
        select(User.referrer_id, func.count(User.id)).where(User.referrer_id.is_not(None))
        .group_by(User.referrer_id))).all())
    money = await _money_by_user(session, users=uids)
    names = dict((await session.execute(select(TrafficSource.code, TrafficSource.name))).all())

    rows = []
    for u in users:
        st = subs.get(u.id, {})
        n_days, first, last = days.get(u.id, (0, None, None))
        m = money.get(u.id, {"fee": Decimal(0), "cost": Decimal(0), "paid": Decimal(0)})
        approved, rejected = st.get("approved", 0), st.get("rejected", 0)
        dropped = st.get("cancelled", 0) + st.get("expired", 0)
        taken = sum(st.values())
        rows.append({
            "id": u.id, "name": u.full_name or "Без имени", "username": u.username, "banned": u.is_banned,
            "source": u.source, "source_name": names.get(u.source) or SOURCE_NAMES.get(u.source) or u.source,
            "referrer_id": u.referrer_id, "gender": u.gender, "city": u.city,
            "created_at": u.created_at.isoformat() + "Z", "last_active_at": (u.last_active_at or u.created_at).isoformat() + "Z",
            "days_active": n_days, "days_30": int(days30.get(u.id, 0)),
            "avg_gap": round((last - first).days / (n_days - 1), 1) if n_days > 1 else None,
            "taken": taken, "approved": approved, "rejected": rejected, "dropped": dropped,
            "pending": st.get("submitted", 0), "in_progress": st.get("in_progress", 0),
            "approve_rate": round(approved / (approved + rejected) * 100) if approved + rejected else None,
            "earned": _f(m["paid"]), "withdrawn": _f(withdrawn.get(u.id)), "balance": _f(u.balance),
            "fee": _f(m["fee"]), "cost": _f(m["cost"]), "profit": _f(m["fee"] - m["cost"]),
            "invited": int(invited.get(u.id, 0)),
        })
    return rows


async def workers_list(session: AsyncSession, sort: str = "profit", source: str | None = None,
                       query: str = "", offset: int = 0, limit: int = 30) -> dict:
    rows = await _worker_rows(session)
    if source is not None:
        rows = [r for r in rows if (r["source"] or "") == source]
    q = query.strip().lstrip("@").lower()
    if q:
        rows = [r for r in rows if q in r["name"].lower() or q in (r["username"] or "").lower() or q == str(r["id"])
                or q == (r["city"] or "").lower()]
    key = {
        "profit": lambda r: (r["profit"], r["approved"]),
        "tasks": lambda r: (r["approved"], r["taken"]),
        "recent": lambda r: r["last_active_at"],
        "new": lambda r: r["created_at"],
        "days": lambda r: (r["days_30"], r["days_active"]),
    }[sort if sort in SORTS else "profit"]
    rows.sort(key=key, reverse=True)
    return {"total": len(rows), "workers": rows[offset:offset + limit], "offset": offset, "limit": limit}


async def worker_detail(session: AsyncSession, user_id: int) -> dict | None:
    rows = await _worker_rows(session, [user_id])
    if not rows:
        return None
    w = rows[0]
    if w["referrer_id"]:
        ref = await session.get(User, w["referrer_id"])
        w["referrer"] = {"id": ref.id, "name": ref.full_name, "username": ref.username} if ref else None
    first = today_local() - timedelta(days=29)
    seen = set((await session.execute(select(UserDay.day).where(UserDay.user_id == user_id, UserDay.day >= first))).scalars())
    w["calendar"] = [(first + timedelta(days=i)) in seen for i in range(30)]
    subs = (await session.execute(
        select(Submission, Task.title).join(Task, Task.id == Submission.task_id)
        .where(Submission.user_id == user_id).order_by(Submission.started_at.desc()).limit(20))).all()
    w["history"] = [{"task": title, "status": s.status, "reward": _f(s.reward),
                     "date": (s.reviewed_at or s.submitted_at or s.started_at).isoformat() + "Z"} for s, title in subs]
    cats = (await session.execute(
        select(Task.category, func.count(Submission.id)).join(Task, Task.id == Submission.task_id)
        .where(Submission.user_id == user_id, Submission.status == "approved")
        .group_by(Task.category).order_by(func.count(Submission.id).desc()).limit(5))).all()
    w["categories"] = [{"name": c, "count": n} for c, n in cats]
    from . import antifraud as AF
    w["flag"] = await AF.referral_flag(session, user_id)
    from . import services as SV
    w["quality"] = await SV.user_quality(session, user_id)
    return w


async def suspicious_list(session: AsyncSession, limit: int = 10) -> list[dict]:
    """Кто приводит подозрительные пачки приглашений — для карточки в «Аналитике»."""
    from . import antifraud as AF
    sus = await AF.suspicious_referrers(session)
    if not sus:
        return []
    users = {u.id: u for u in (await session.execute(select(User).where(User.id.in_(sus)))).scalars()}
    rows = sorted(sus.items(), key=lambda kv: -kv[1]["invited"])[:limit]
    return [{"id": rid, "name": users[rid].full_name if rid in users else str(rid),
             "username": users[rid].username if rid in users else None, **info} for rid, info in rows]
