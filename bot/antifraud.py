"""Защита от накруток: одинаковые скриншоты у разных людей и подозрительные пачки приглашений.

Ничего не блокирует само: только подсвечивает менеджеру и админу, решение за человеком.
"""
from __future__ import annotations

import io
import logging
from collections import defaultdict
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .db import Submission, SubmissionStep, Task, User, Withdrawal

log = logging.getLogger(__name__)

HASH_DISTANCE = 6  # из 64 бит: до 6 отличий — та же картинка (пересжатая, чуть обрезанная)
RECENT_HASHES = 20000  # с чем сравниваем: последние отчёты
BURST_WINDOW = timedelta(hours=1)
BURST_SIZE = 5  # столько приглашённых за час — подозрительно
DEAD_REFS_MIN = 10  # если приглашённых много,
DEAD_REFS_SHARE = 0.9  # а почти никто не выполнил ни одного задания


def image_hash(data: bytes) -> str | None:
    """dHash 8×8: устойчив к пересжатию и смене размера. 16 hex-символов или None, если это не картинка."""
    try:
        from PIL import Image

        with Image.open(io.BytesIO(data)) as im:
            g = im.convert("L").resize((9, 8), Image.Resampling.LANCZOS)
            px = list(g.getdata())
    except Exception:  # noqa: BLE001 — битый файл, не картинка: просто без отпечатка
        return None
    bits = 0
    for row in range(8):
        for col in range(8):
            bits = (bits << 1) | (px[row * 9 + col] > px[row * 9 + col + 1])
    return f"{bits:016x}"


def distance(a: str, b: str) -> int:
    return bin(int(a, 16) ^ int(b, 16)).count("1")


async def duplicates_for(session: AsyncSession, steps: list[SubmissionStep], user_id: int) -> dict[int, list[dict]]:
    """Для этапов отчёта: где ещё встречался такой же скриншот у ДРУГИХ людей. {step_id: [{user, task, date}]}"""
    mine = [s for s in steps if s.phash]
    if not mine:
        return {}
    rows = (await session.execute(
        select(SubmissionStep.phash, Submission.user_id, Submission.task_id, SubmissionStep.done_at)
        .join(Submission, Submission.id == SubmissionStep.submission_id)
        .where(SubmissionStep.phash.is_not(None), Submission.user_id != user_id)
        .order_by(SubmissionStep.id.desc()).limit(RECENT_HASHES)
    )).all()
    found: dict[int, list[tuple]] = defaultdict(list)
    for st in mine:
        for ph, uid, tid, at in rows:
            if distance(st.phash, ph) <= HASH_DISTANCE:
                found[st.id].append((uid, tid, at))
    if not found:
        return {}
    uids = {u for v in found.values() for u, _, _ in v}
    tids = {t for v in found.values() for _, t, _ in v}
    users = {u.id: u for u in (await session.execute(select(User).where(User.id.in_(uids)))).scalars()}
    tasks = {t.id: t.title for t in (await session.execute(select(Task).where(Task.id.in_(tids)))).scalars()}
    out = {}
    for sid, hits in found.items():
        seen, items = set(), []
        for uid, tid, at in hits:
            if (uid, tid) in seen:
                continue
            seen.add((uid, tid))
            u = users.get(uid)
            items.append({"user_id": uid, "user": (u.full_name if u else str(uid)), "username": u.username if u else None,
                          "task": tasks.get(tid, ""), "date": at.isoformat() + "Z"})
        out[sid] = items[:5]
    return out


async def suspicious_referrers(session: AsyncSession) -> dict[int, dict]:
    """Кто приводит «пачки»: много приглашённых за час или много мёртвых приглашённых. {referrer_id: {...}}"""
    refs = (await session.execute(
        select(User.referrer_id, User.id, User.created_at).where(User.referrer_id.is_not(None)).order_by(User.created_at)
    )).all()
    by_ref: dict[int, list[tuple[int, datetime]]] = defaultdict(list)
    for rid, uid, created in refs:
        by_ref[rid].append((uid, created))
    if not by_ref:
        return {}
    active = set((await session.execute(
        select(Submission.user_id).where(Submission.status == "approved").distinct()
    )).scalars())
    out: dict[int, dict] = {}
    for rid, items in by_ref.items():
        reasons = []
        # окно в час: сколько регистраций подряд укладываются в него
        best, start, best_at = 0, 0, None
        for end in range(len(items)):
            while items[end][1] - items[start][1] > BURST_WINDOW:
                start += 1
            if end - start + 1 > best:
                best, best_at = end - start + 1, items[start][1]
        if best >= BURST_SIZE:
            reasons.append(f"{best} приглашённых за час ({best_at.strftime('%d.%m %H:%M')} UTC)")
        dead = sum(1 for uid, _ in items if uid not in active)
        if len(items) >= DEAD_REFS_MIN and dead / len(items) >= DEAD_REFS_SHARE:
            reasons.append(f"{dead} из {len(items)} приглашённых не выполнили ни одного задания")
        if reasons:
            out[rid] = {"reasons": reasons, "invited": len(items), "burst": best, "dead": dead}
    return out


async def referral_flag(session: AsyncSession, user_id: int) -> dict | None:
    """Флаг для одного человека: он сам приводит пачки или пришёл в составе такой пачки."""
    sus = await suspicious_referrers(session)
    if user_id in sus:
        return {"kind": "referrer", "reasons": sus[user_id]["reasons"]}
    u = await session.get(User, user_id)
    if u and u.referrer_id in sus:
        return {"kind": "invited", "reasons": [f"Пришёл по ссылке человека с подозрительными приглашениями (ID {u.referrer_id})"]}
    return None


async def withdrawal_flags(session: AsyncSession, withdrawals: list[Withdrawal]) -> dict[int, list[str]]:
    """Причины присмотреться к заявкам на вывод: {withdrawal_id: [причины]}"""
    if not withdrawals:
        return {}
    sus = await suspicious_referrers(session)
    users = {u.id: u for u in (await session.execute(
        select(User).where(User.id.in_({w.user_id for w in withdrawals})))).scalars()}
    out = {}
    for w in withdrawals:
        u = users.get(w.user_id)
        reasons = []
        if w.user_id in sus:
            reasons += sus[w.user_id]["reasons"]
        if u and u.referrer_id in sus:
            reasons.append("Пришёл в составе подозрительной пачки приглашений")
        if u:
            mine = (await session.execute(
                select(SubmissionStep).join(Submission, Submission.id == SubmissionStep.submission_id)
                .where(Submission.user_id == u.id, SubmissionStep.phash.is_not(None))
                .order_by(SubmissionStep.id.desc()).limit(50)
            )).scalars().all()
            if mine and await duplicates_for(session, list(mine), u.id):
                reasons.append("Присылал скриншоты, которые уже были у других людей")
        if reasons:
            out[w.id] = reasons
    return out
