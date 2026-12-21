"""Аналитика роста: то, что отвечает на «почему уходят» и «хватает ли заданий».

1. Зарабатывающие за неделю — главная цифра: у скольких исполнителей за неделю приняли хотя бы одно задание.
   Рядом — удержание по неделям прихода.
2. Путь новичка до первых денег: доля дошедших и медиана времени на каждом шаге.
3. Пустая лента: в скольких заходах не было ни одного доступного задания, по дням и часам; как быстро
   разбирают новые задания; сколько активных исполнителей на одно свободное задание.
4. Ушедшие и оставшиеся: что было по-разному (отклонённый первый отчёт, ожидание проверки и выплаты,
   пустая лента, отказы).
5. Скорость денег: проверка отчётов (по менеджерам) и выплаты.
Внизу — короткие выводы простыми словами.

Данных немного (тысячи людей), поэтому считаем в Python: так одинаково работает на SQLite и PostgreSQL.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal
from statistics import median
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from . import services as S
from .config import settings
from .db import Event, FeedView, Submission, Task, User, Withdrawal

TZ = ZoneInfo(settings.TZ)
UTC = ZoneInfo("UTC")
WEEKS = 12
OPEN_STEPS = ("open_categories", "view_task")


def _loc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC).astimezone(TZ)


def week_of(dt: datetime) -> date:
    d = _loc(dt).date()
    return d - timedelta(days=d.weekday())


def _hours(a: datetime | None, b: datetime | None) -> float | None:
    return (b - a).total_seconds() / 3600 if a and b and b >= a else None


def _med(xs: list[float]) -> float | None:
    xs = [x for x in xs if x is not None]
    return round(median(xs), 1) if xs else None


def _p90(xs: list[float]) -> float | None:
    xs = sorted(x for x in xs if x is not None)
    return round(xs[min(len(xs) - 1, int(len(xs) * 0.9))], 1) if xs else None


def _pct(a: int, b: int) -> int | None:
    return round(a / b * 100) if b else None


def fmt_h(h: float | None) -> str:
    if h is None:
        return "—"
    if h < 1:
        return f"{max(1, round(h * 60))} мин"
    if h < 48:
        return f"{h:.0f} ч" if h >= 10 else f"{h:.1f} ч".replace(".", ",")
    return f"{h / 24:.1f} дн.".replace(".", ",")


async def _workers(session: AsyncSession) -> dict[int, User]:
    staff = settings.admin_ids
    return {u.id: u for u in (await session.execute(select(User).where(
        User.role == "user", User.is_banned.is_(False)))).scalars() if u.id not in staff}


async def report(session: AsyncSession) -> dict:
    now = S.utcnow()
    workers = await _workers(session)
    wids = set(workers)
    training = set((await session.execute(select(Task.id).where(Task.newbie_only.is_(True)))).scalars())
    tasks = {t.id: t for t in (await session.execute(select(Task))).scalars()}
    subs = [s for s in (await session.execute(select(Submission).order_by(Submission.started_at))).scalars()
            if s.user_id in wids]
    real = [s for s in subs if s.task_id not in training]
    since = now - timedelta(weeks=WEEKS + 5)
    events = [(u, at, st) for u, at, st in (await session.execute(
        select(Event.user_id, Event.created_at, Event.step).where(Event.created_at >= since))).all() if u in wids]
    feed = [f for f in (await session.execute(select(FeedView).where(FeedView.created_at >= since))).scalars()
            if f.user_id in wids]
    wds = [w for w in (await session.execute(select(Withdrawal))).scalars() if w.user_id in wids]

    out = {"generated": now.isoformat() + "Z", "workers": len(workers)}
    out["earners"], out["cohorts"] = _earners_and_cohorts(now, workers, subs, events)
    out["path"] = _path(now, workers, real, events, feed, wds)
    out["feed"] = await _feed(session, now, feed, tasks, subs, events, training)
    out["churn"] = _churn(now, workers, real, feed, events, wds)
    out["speed"] = await _speed(session, now, subs, tasks, wds)
    out["insights"] = _insights(out)
    return out


# ---------------------------------------------------------------- 1. зарабатывающие + удержание по неделям
def _earners_and_cohorts(now, workers, subs, events):
    this_week = week_of(now)
    weeks = [this_week - timedelta(weeks=i) for i in range(WEEKS - 1, -1, -1)]
    earners: dict[date, set] = defaultdict(set)
    paid: dict[date, Decimal] = defaultdict(Decimal)
    for s in subs:
        if s.status == "approved" and s.reviewed_at:
            w = week_of(s.reviewed_at)
            earners[w].add(s.user_id)
            paid[w] += s.reward
    new_by_week: dict[date, int] = defaultdict(int)
    for u in workers.values():
        new_by_week[week_of(u.created_at)] += 1
    rows = [{"week": w.isoformat(), "earners": len(earners[w]), "paid": float(paid[w]), "new": new_by_week[w],
             "partial": w == this_week} for w in weeks]
    # удержание: пришёл на неделе X — был ли хоть какой-то заход/действие через 1, 2 и 4 недели
    active: dict[int, set] = defaultdict(set)
    for u, at, _ in events:
        active[u].add(week_of(at))
    for s in subs:
        active[s.user_id].add(week_of(s.started_at))
    cohorts = []
    for w in weeks[-9:-1]:
        ids = [u.id for u in workers.values() if week_of(u.created_at) == w]
        if not ids:
            continue
        row = {"week": w.isoformat(), "size": len(ids)}
        for k in (1, 2, 4):
            target = w + timedelta(weeks=k)
            row[f"w{k}"] = _pct(sum(1 for i in ids if target in active[i]), len(ids)) if target < this_week else None
        cohorts.append(row)
    return rows, cohorts


# ---------------------------------------------------------------- 2. путь новичка до первых денег
PATH_DAYS = 30


def _path(now, workers, real, events, feed, wds):
    since = now - timedelta(days=PATH_DAYS)
    joined = {u.id: u.created_at for u in workers.values() if u.created_at >= since}
    first: dict[str, dict[int, datetime]] = {k: {} for k in ("open", "take", "submit", "money", "payout")}

    def mark(key, uid, at):
        if uid in joined and at and at >= joined[uid] and (uid not in first[key] or at < first[key][uid]):
            first[key][uid] = at
    for u, at, st in events:
        if st in OPEN_STEPS:
            mark("open", u, at)
    for f in feed:
        mark("open", f.user_id, f.created_at)
    for s in real:
        mark("take", s.user_id, s.started_at)
        mark("submit", s.user_id, s.submitted_at)
        if s.status == "approved":
            mark("money", s.user_id, s.reviewed_at)
    for w in wds:
        if w.status == "paid":
            mark("payout", w.user_id, w.processed_at)
    names = [("Пришли в бота", None), ("Открыли задания", "open"), ("Взяли первое задание", "take"),
             ("Сдали первый отчёт", "submit"), ("Получили первые деньги", "money"), ("Вывели деньги", "payout")]
    steps, prev = [], len(joined)
    for name, key in names:
        if key is None:
            steps.append({"name": name, "count": len(joined), "pct": 100 if joined else None, "median_h": None, "drop": None})
            continue
        got = first[key]
        n = len(got)
        steps.append({"name": name, "count": n, "pct": _pct(n, len(joined)),
                      "median_h": _med([_hours(joined[u], at) for u, at in got.items()]),
                      "drop": _pct(prev - n, prev) if prev else None})
        prev = n
    return {"days": PATH_DAYS, "joined": len(joined), "steps": steps}


# ---------------------------------------------------------------- 3. пустая лента / хватает ли заданий
FEED_DAYS = 14


async def _feed(session, now, feed, tasks, subs, events, training):
    since = now - timedelta(days=FEED_DAYS)
    rows = [f for f in feed if f.created_at >= since]
    by_day: dict[date, list] = defaultdict(lambda: [0, 0])
    by_hour: dict[int, list] = defaultdict(lambda: [0, 0])
    for f in rows:
        loc = _loc(f.created_at)
        empty = f.available == 0
        by_day[loc.date()][0] += 1
        by_day[loc.date()][1] += empty
        by_hour[loc.hour][0] += 1
        by_hour[loc.hour][1] += empty
    today = _loc(now).date()
    days = [today - timedelta(days=i) for i in range(FEED_DAYS - 1, -1, -1)]
    first_take: dict[int, datetime] = {}
    for s in subs:
        if s.task_id not in first_take or s.started_at < first_take[s.task_id]:
            first_take[s.task_id] = s.started_at
    fresh = [t for t in tasks.values() if t.created_at and t.created_at >= since and t.id not in training]
    take_h = [_hours(t.created_at, first_take.get(t.id)) for t in fresh]
    open_now = 0
    for t in tasks.values():
        if t.status != "active" or t.id in training:
            continue
        if t.total_limit and await S.taken_count(session, t) >= t.total_limit:
            continue
        if S.text_pool(t) and await S.free_text(session, t) is None:
            continue
        open_now += 1
    week_ago = now - timedelta(days=7)
    active7 = {u for u, at, _ in events if at >= week_ago} | {s.user_id for s in subs if s.started_at >= week_ago}
    total = len(rows)
    empty = sum(1 for f in rows if f.available == 0)
    return {
        "days": FEED_DAYS, "views": total, "empty": empty, "empty_pct": _pct(empty, total),
        "since": min((f.created_at for f in feed), default=None) and min(f.created_at for f in feed).isoformat() + "Z",
        "by_day": [{"day": d.isoformat(), "views": by_day[d][0], "empty_pct": _pct(by_day[d][1], by_day[d][0])} for d in days],
        "by_hour": [{"hour": h, "views": by_hour[h][0], "empty_pct": _pct(by_hour[h][1], by_hour[h][0])} for h in range(24)],
        "new_tasks": len(fresh), "taken_new": sum(1 for x in take_h if x is not None), "take_median_h": _med(take_h),
        "open_now": open_now, "active_7": len(active7),
        "per_task": round(len(active7) / open_now, 1) if open_now else None,
    }


# ---------------------------------------------------------------- 4. ушедшие и оставшиеся
CHURN_DAYS = 14
MIN_AGE_DAYS = 21
MIN_GROUP = 5


def _churn(now, workers, real, feed, events, wds):
    old = {u.id: u for u in workers.values() if u.created_at <= now - timedelta(days=MIN_AGE_DAYS)}
    by_user: dict[int, list] = defaultdict(list)
    for s in real:
        if s.user_id in old:
            by_user[s.user_id].append(s)
    groups = {"left": [], "stayed": []}
    for uid, ss in by_user.items():
        last = max([old[uid].last_active_at or old[uid].created_at] + [s.started_at for s in ss])
        groups["left" if last < now - timedelta(days=CHURN_DAYS) else "stayed"].append(uid)
    empties: dict[int, int] = defaultdict(int)
    for f in feed:
        if f.available == 0:
            empties[f.user_id] += 1
    refusals: dict[int, int] = defaultdict(int)
    for u, _, st in events:
        if st == "refuse":
            refusals[u] += 1
    first_wd: dict[int, Withdrawal] = {}
    for w in sorted(wds, key=lambda w: w.created_at):
        if w.status == "paid" and w.user_id not in first_wd:
            first_wd[w.user_id] = w

    def metrics(ids):
        firsts = [min((s for s in by_user[i] if s.submitted_at), key=lambda s: s.submitted_at, default=None) for i in ids]
        firsts = [s for s in firsts if s]
        earned = [float(sum(s.reward for s in by_user[i] if s.status == "approved")) for i in ids]
        return {
            "first_rejected": _pct(sum(1 for s in firsts if s.status == "rejected"), len(firsts)),
            "first_review_h": _med([_hours(s.submitted_at, s.reviewed_at) for s in firsts]),
            "first_payout_h": _med([_hours(first_wd[i].created_at, first_wd[i].processed_at) for i in ids if i in first_wd]),
            "empty_views": round(sum(empties[i] for i in ids) / len(ids), 1) if ids else None,
            "refusals": round(sum(refusals[i] for i in ids) / len(ids), 1) if ids else None,
            "earned": round(median(earned)) if earned else None,
        }
    left, stayed = metrics(groups["left"]), metrics(groups["stayed"])
    rows = [
        {"key": "first_rejected", "name": "Первый отчёт отклонили", "unit": "%", "worse": "more"},
        {"key": "first_review_h", "name": "Ждали проверку первого отчёта", "unit": "h", "worse": "more"},
        {"key": "first_payout_h", "name": "Ждали первую выплату", "unit": "h", "worse": "more"},
        {"key": "empty_views", "name": "Видели пустую ленту, раз на человека", "unit": "x", "worse": "more"},
        {"key": "refusals", "name": "Отказывались от заданий, раз на человека", "unit": "x", "worse": "more"},
        {"key": "earned", "name": "Заработали (медиана), ₽", "unit": "rub", "worse": "less"},
    ]
    for r in rows:
        r["left"], r["stayed"] = left[r["key"]], stayed[r["key"]]
    enough = len(groups["left"]) >= MIN_GROUP and len(groups["stayed"]) >= MIN_GROUP
    return {"left": len(groups["left"]), "stayed": len(groups["stayed"]), "enough": enough, "rows": rows,
            "churn_days": CHURN_DAYS, "min_age": MIN_AGE_DAYS}


# ---------------------------------------------------------------- 5. скорость денег
SPEED_DAYS = 30


async def _speed(session, now, subs, tasks, wds):
    since = now - timedelta(days=SPEED_DAYS)
    rev = [s for s in subs if s.reviewed_at and s.reviewed_at >= since and s.submitted_at
           and not (tasks.get(s.task_id) and tasks[s.task_id].auto_accept)]
    per: dict[int | None, list] = defaultdict(list)
    for s in rev:
        t = tasks.get(s.task_id)
        per[t.created_by if t else None].append(_hours(s.submitted_at, s.reviewed_at))
    names = {u.id: u.full_name for u in (await session.execute(
        select(User).where(User.id.in_([k for k in per if k])))).scalars()} if per else {}
    managers = sorted(({"name": names.get(k, "Админ") if k else "Админ", "count": len(v), "median_h": _med(v),
                        "p90_h": _p90(v)} for k, v in per.items()), key=lambda x: -(x["median_h"] or 0))
    paid = [w for w in wds if w.status == "paid" and w.processed_at and w.processed_at >= since]
    pend = [w for w in wds if w.status == "pending"]
    return {
        "days": SPEED_DAYS,
        "review_median_h": _med([_hours(s.submitted_at, s.reviewed_at) for s in rev]),
        "review_p90_h": _p90([_hours(s.submitted_at, s.reviewed_at) for s in rev]), "reviewed": len(rev),
        "managers": managers,
        "payout_median_h": _med([_hours(w.created_at, w.processed_at) for w in paid]),
        "payout_p90_h": _p90([_hours(w.created_at, w.processed_at) for w in paid]), "paid": len(paid),
        "pending_payouts": len(pend),
        "oldest_pending_h": max((_hours(w.created_at, now) or 0 for w in pend), default=None),
    }


# ---------------------------------------------------------------- выводы простыми словами
def _insights(o: dict) -> list[dict]:
    out = []

    def add(level, text):
        out.append({"level": level, "text": text})
    full = [w for w in o["earners"] if not w["partial"]]
    if len(full) >= 2 and full[-2]["earners"]:
        a, b = full[-2]["earners"], full[-1]["earners"]
        ch = round((b - a) / a * 100)
        if abs(ch) >= 10:
            add("good" if ch > 0 else "bad", f"Зарабатывающих за прошлую неделю {b} — это {'+' if ch > 0 else ''}{ch}% к неделе до неё.")
    f = o["feed"]
    if f["views"] >= 30 and (f["empty_pct"] or 0) >= 25:
        worst = sorted((h for h in f["by_hour"] if h["views"] >= 5 and h["empty_pct"]), key=lambda h: -h["empty_pct"])[:3]
        hours = ", ".join(f"{h['hour']}:00" for h in sorted(worst, key=lambda h: h["hour"]))
        add("bad", f"В {f['empty_pct']}% заходов лента была пустой — заданий не хватает."
                   + (f" Хуже всего около {hours}: публикуй задания к этому времени." if hours else ""))
    if f["per_task"] and f["per_task"] >= 5:
        add("bad", f"На одно свободное задание сейчас {f['per_task']} активных исполнителей — их больше, чем работы.")
    if f["take_median_h"] is not None and f["take_median_h"] < 1 and f["taken_new"] >= 5:
        add("info", f"Новое задание разбирают за {fmt_h(f['take_median_h'])} — спрос есть, можно публиковать больше.")
    p = o["path"]
    drops = [s for s in p["steps"][1:-1] if s["drop"] is not None and p["joined"] >= 10]
    if drops:
        worst = max(drops, key=lambda s: s["drop"])
        if worst["drop"] >= 30:
            add("bad", f"Больше всего новичков теряем на шаге «{worst['name']}»: не дошли {worst['drop']}% из предыдущего шага.")
    money = next((s for s in p["steps"] if s["name"] == "Получили первые деньги"), None)
    if money and money["median_h"] and money["median_h"] > 48:
        add("bad", f"До первых денег новичок ждёт {fmt_h(money['median_h'])}. Проверяй первые отчёты новичков быстрее — "
                   "кто не получил деньги за 1–2 дня, обычно уходит.")
    c = o["churn"]
    if c["enough"]:
        rows = {r["key"]: r for r in c["rows"]}
        r = rows["first_rejected"]
        if r["left"] is not None and r["stayed"] is not None and r["left"] - r["stayed"] >= 15:
            add("bad", f"У ушедших первый отчёт отклоняли в {r['left']}% случаев, у оставшихся — в {r['stayed']}%. "
                       "Новичкам лучше возвращать отчёт «На доработку» с понятным комментарием, а не отклонять.")
        r = rows["empty_views"]
        if r["left"] and r["stayed"] is not None and r["left"] >= max(1, r["stayed"] * 2):
            add("bad", f"Ушедшие видели пустую ленту в {r['left'] / max(r['stayed'], 0.1):.0f} раз чаще оставшихся.")
        r = rows["first_review_h"]
        if r["left"] and r["stayed"] and r["left"] >= r["stayed"] * 1.5 and r["left"] >= 12:
            add("bad", f"Ушедшие ждали проверку первого отчёта {fmt_h(r['left'])} против {fmt_h(r['stayed'])} у оставшихся.")
    s = o["speed"]
    if s["review_median_h"] and s["review_median_h"] > 24:
        add("bad", f"Отчёты проверяют в среднем за {fmt_h(s['review_median_h'])}. Для исполнителя ожидание денег дольше суток — главный повод уйти.")
    if s["payout_median_h"] and s["payout_median_h"] > 24:
        add("bad", f"Выплаты в среднем идут {fmt_h(s['payout_median_h'])} от заявки. Быстрые выплаты — главное доверие к боту.")
    if s["oldest_pending_h"] and s["oldest_pending_h"] > 48:
        add("bad", f"Самая старая заявка на вывод ждёт уже {fmt_h(s['oldest_pending_h'])}.")
    if not out:
        add("good", "Явных проблем не видно. Следи за графиком зарабатывающих: если он падает — смотри блоки ниже.")
    return out
