"""HTTP-сервер Mini App: отдаёт интерфейс и JSON API.

Каждый запрос к /api несёт заголовок X-Init-Data (Telegram.WebApp.initData). Подпись проверяется
токеном бота, поэтому личность пользователя подделать нельзя. Бизнес-логика та же, что у бота: services.py.
Роли: исполнитель — все; /api/staff/* — менеджер (свои задания) и админ (всё).
"""
from __future__ import annotations

import logging
import time
from decimal import Decimal
from pathlib import Path

from aiogram import Bot
from aiogram.types import BufferedInputFile
from aiogram.utils.web_app import safe_parse_webapp_init_data
from aiohttp import web
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from . import notify
from . import services as S
from . import texts as T
from .config import settings
from .db import Submission, SubmissionStep, Task, Transaction, User, Withdrawal
from .middlewares import is_subscribed, subscribe_link
from .utils import h

log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent.parent / "webapp"
INIT_DATA_TTL = 24 * 3600
MAX_UPLOAD = 10 * 1024 * 1024
PROOF_TYPES = ("photo", "text", "any", "none")

BOT = web.AppKey("bot", Bot)
SM = web.AppKey("sessionmaker", async_sessionmaker)
TOKEN = web.AppKey("token", str)


def money(v) -> float:
    return float(Decimal(v or 0).quantize(S.CENT))


def iso(dt) -> str | None:
    return dt.isoformat() + "Z" if dt else None


class ApiError(Exception):
    def __init__(self, code: str, status: int = 400, **extra):
        self.code, self.status, self.extra = code, status, extra


# ------------------------------------------------------------------ middleware


@web.middleware
async def api_middleware(request: web.Request, handler):
    if not request.path.startswith("/api/"):
        return await handler(request)
    init_data = request.headers.get("X-Init-Data", "")
    try:
        data = safe_parse_webapp_init_data(request.app[TOKEN], init_data)
    except ValueError:
        return web.json_response({"error": "unauthorized"}, status=401)
    if data.user is None or time.time() - data.auth_date.timestamp() > INIT_DATA_TTL:
        return web.json_response({"error": "unauthorized"}, status=401)

    async with request.app[SM]() as session:
        tg = data.user
        full_name = " ".join(x for x in (tg.first_name, tg.last_name) if x)
        user, created = await S.get_or_create_user(
            session, tg.id, tg.username, full_name, data.start_param, settings.admin_ids
        )
        if created:
            await S.log_event(session, user.id, "start")
        if user.is_banned and not S.is_staff(user, settings.admin_ids):
            await session.commit()
            return web.json_response({"error": "banned"}, status=403)
        request["session"] = session
        request["user"] = user
        request["is_admin"] = S.is_admin(user, settings.admin_ids)
        request["is_staff"] = S.is_staff(user, settings.admin_ids)
        if request.path.startswith("/api/staff/") and not request["is_staff"]:
            return web.json_response({"error": "forbidden"}, status=403)
        try:
            resp = await handler(request)
            await session.commit()
            return resp
        except ApiError as e:
            await session.rollback()
            return web.json_response({"error": e.code, **e.extra}, status=e.status)
        except Exception:
            await session.rollback()
            log.exception("api error")
            return web.json_response({"error": "server"}, status=500)


async def require_subscription(request: web.Request) -> None:
    if request["is_staff"]:
        return
    session, user = request["session"], request["user"]
    if not await is_subscribed(request.app[BOT], session, user.id):
        raise ApiError("subscribe", 403, link=await subscribe_link(session))


async def body(request: web.Request) -> dict:
    try:
        data = await request.json()
    except Exception:  # noqa: BLE001
        raise ApiError("bad_json", 400)
    if not isinstance(data, dict):
        raise ApiError("bad_json", 400)
    return data


# ------------------------------------------------------------------ сериализация


async def steps_json(session, task: Task) -> list[dict]:
    return [
        {"title": s.title, "instruction": s.instruction, "proof": s.proof_type}
        for s in await S.get_steps(session, task)
    ]


async def task_json(session, t: Task, full: bool = False, owner_cache: dict | None = None) -> dict:
    owner_cache = owner_cache if owner_cache is not None else {}
    key = t.created_by or 0
    if key not in owner_cache:
        owner_cache[key] = await S.owner_public(session, t, settings.admin_ids)
    steps = await steps_json(session, t)
    out = {
        "id": t.id,
        "title": t.title,
        "category": t.category,
        "price": money(t.price),
        "duration": t.duration_min,
        "steps_count": len(steps),
        "owner": owner_cache[key],
        "description": t.description if full else t.description[:160],
    }
    if full:
        out["steps"] = steps
    return out


async def current_json(session, user_id: int) -> dict | None:
    sub = await S.current_submission(session, user_id)
    if not sub:
        return None
    task = await session.get(Task, sub.task_id)
    timeout = int(await S.get_num(session, "task_timeout_min")) or 60
    elapsed = (S.utcnow() - sub.started_at).total_seconds()
    return {
        "id": sub.id,
        "task": await task_json(session, task, full=True),
        "step_index": sub.step_index,
        "reward": money(sub.reward),
        "seconds_left": max(0, int(timeout * 60 - elapsed)),
        "min_seconds_left": max(0, int(task.min_seconds - elapsed)),
    }


# ------------------------------------------------------------------ исполнитель


async def me(request: web.Request) -> web.Response:
    session, user = request["session"], request["user"]
    bot = request.app[BOT]
    st = await S.user_stats(session, user.id)
    me_bot = await bot.me()
    pending_w = await S.pending_withdrawal(session, user.id)
    pending_sum = (
        await session.execute(
            select(func.coalesce(func.sum(Submission.reward), 0)).where(
                Submission.user_id == user.id, Submission.status == "submitted"
            )
        )
    ).scalar_one()
    return web.json_response({
        "user": {"id": user.id, "name": user.full_name, "username": user.username, "role": user.role},
        "is_staff": request["is_staff"],
        "is_admin": request["is_admin"],
        "balance": money(user.balance),
        "stats": {
            "approved": st["approved"], "rejected": st["rejected"], "pending": st["pending"],
            "pending_sum": money(pending_sum), "earned": money(st["earned_tasks"]),
            "earned_refs": money(st["earned_refs"]), "withdrawn": money(st["withdrawn"]),
            "ref_l1": st["ref_l1"], "ref_l2": st["ref_l2"],
        },
        "details": user.payout_details or "",
        "min_withdraw": money(await S.get_num(session, "min_withdraw")),
        "review_days": int(await S.get_num(session, "review_days")),
        "pending_withdrawal": money(pending_w.amount) if pending_w else None,
        "ref": {
            "l1": float(await S.get_num(session, "ref_l1_percent")),
            "l2": float(await S.get_num(session, "ref_l2_percent")),
            "link": f"https://t.me/{me_bot.username}?start={user.id}",
        },
        "subscribed": request["is_staff"] or await is_subscribed(bot, session, user.id),
        "channel_link": await subscribe_link(session),
        "support": await S.get_setting(session, "support_contact"),
        "unread": await S.unread_count(session, user, settings.admin_ids),
        "current": await current_json(session, user.id),
    })


async def check_sub(request: web.Request) -> web.Response:
    session, user = request["session"], request["user"]
    ok = await is_subscribed(request.app[BOT], session, user.id)
    if ok:
        await S.log_event(session, user.id, "subscribed")
    return web.json_response({"subscribed": ok})


async def tasks_list(request: web.Request) -> web.Response:
    await require_subscription(request)
    session, user = request["session"], request["user"]
    await S.log_event(session, user.id, "open_categories")
    cache: dict = {}
    cats = []
    for cat in await S.active_categories(session):
        tasks = await S.tasks_for_user(session, user.id, cat)
        if tasks:
            cats.append({"name": cat, "tasks": [await task_json(session, t, owner_cache=cache) for t in tasks]})
    return web.json_response({"categories": cats})


async def task_detail(request: web.Request) -> web.Response:
    await require_subscription(request)
    session, user = request["session"], request["user"]
    task = await session.get(Task, int(request.match_info["task_id"]))
    if not task or not await S.task_available(session, task, user.id):
        raise ApiError("unavailable", 404)
    await S.log_event(session, user.id, "view_task", task.id)
    timeout = int(await S.get_num(session, "task_timeout_min")) or 60
    return web.json_response({"task": await task_json(session, task, full=True), "timeout_min": timeout})


async def task_start(request: web.Request) -> web.Response:
    await require_subscription(request)
    session, user = request["session"], request["user"]
    _, err = await S.start_task(session, user.id, int(request.match_info["task_id"]))
    if err:
        raise ApiError(err, 409)
    return web.json_response({"current": await current_json(session, user.id)})


async def task_hide(request: web.Request) -> web.Response:
    await S.hide_task(request["session"], request["user"].id, int(request.match_info["task_id"]))
    return web.json_response({"ok": True})


async def current_cancel(request: web.Request) -> web.Response:
    session, user = request["session"], request["user"]
    sub = await S.current_submission(session, user.id)
    if sub:
        await S.cancel_submission(session, sub)
    return web.json_response({"ok": True})


async def current_step(request: web.Request) -> web.Response:
    """Подтверждение текущего этапа: multipart с file и/или text (для этапа «без отчёта» — пусто)."""
    session, user, bot = request["session"], request["user"], request.app[BOT]
    sub = await S.current_submission(session, user.id)
    if not sub:
        raise ApiError("not_active", 409)
    task = await session.get(Task, sub.task_id)

    file_bytes, text = None, ""
    if request.content_type in ("multipart/form-data", "application/x-www-form-urlencoded"):
        form = await request.post()  # размер ограничен client_max_size приложения
        f = form.get("file")
        if isinstance(f, web.FileField):
            file_bytes = f.file.read(MAX_UPLOAD + 1) or None
            if file_bytes and len(file_bytes) > MAX_UPLOAD:
                raise ApiError("too_big", 413)
        text = str(form.get("text") or "").strip()[:3500]

    err = await S.precheck_step(session, sub, task, bool(file_bytes), bool(text))
    if err and err.startswith("too_fast"):
        raise ApiError("too_fast", 400, sec=int(err.split(":")[1]))
    if err:
        raise ApiError(err, 400)

    steps = await S.get_steps(session, task)
    idx = min(sub.step_index, len(steps) - 1)
    file_id = None
    if file_bytes:
        # Фото уходит исполнителю в чат: у него остаётся копия, у нас file_id для модерации
        try:
            msg = await bot.send_photo(
                user.id,
                BufferedInputFile(file_bytes, filename="report.jpg"),
                caption=f"📎 «{h(task.title)}» · этап {idx + 1} из {len(steps)}: {h(steps[idx].title)}",
            )
        except Exception:  # noqa: BLE001
            log.exception("send_photo failed")
            raise ApiError("bad_image", 400)
        file_id = msg.photo[-1].file_id
    err, finished = await S.submit_step(session, sub, task, file_id, text or None)
    if err:
        raise ApiError(err.split(":")[0], 400)
    await session.commit()
    if finished:
        await notify.new_report(bot, session, sub, task, user)
    return web.json_response({
        "ok": True,
        "finished": finished,
        "reward": money(sub.reward),
        "review_days": int(await S.get_num(session, "review_days")),
        "current": None if finished else await current_json(session, user.id),
    })


async def history(request: web.Request) -> web.Response:
    session, user = request["session"], request["user"]
    if request.query.get("kind") == "tasks":
        rows = (
            await session.execute(
                select(Submission, Task.title)
                .join(Task, Task.id == Submission.task_id)
                .where(Submission.user_id == user.id)
                .order_by(Submission.id.desc())
                .limit(40)
            )
        ).all()
        items = [
            {"id": s.id, "task_id": s.task_id, "title": title, "status": s.status, "reward": money(s.reward),
             "date": iso(s.started_at), "reason": s.reject_reason or "", "rating": s.worker_rating,
             "can_rate": s.status in ("approved", "rejected") and not s.worker_rating}
            for s, title in rows
        ]
    else:
        rows = (
            await session.execute(
                select(Transaction).where(Transaction.user_id == user.id).order_by(Transaction.id.desc()).limit(40)
            )
        ).scalars().all()
        items = [
            {"title": t.comment or T.TX_KINDS.get(t.kind, t.kind), "kind": t.kind, "amount": money(t.amount), "date": iso(t.created_at)}
            for t in rows
        ]
    return web.json_response({"items": items})


async def rate(request: web.Request) -> web.Response:
    data = await body(request)
    ok = await S.rate_manager(request["session"], int(data.get("sub_id", 0)), request["user"].id, int(data.get("stars", 0)))
    if not ok:
        raise ApiError("cannot_rate", 400)
    return web.json_response({"ok": True})


async def set_details(request: web.Request) -> web.Response:
    details = str((await body(request)).get("details", "")).strip()[:256]
    if len(details) < 5:
        raise ApiError("bad_details", 400)
    request["user"].payout_details = details
    return web.json_response({"ok": True, "details": details})


async def withdraw(request: web.Request) -> web.Response:
    session, user, bot = request["session"], request["user"], request.app[BOT]
    amount = S.parse_money(str((await body(request)).get("amount", "")))
    if amount is None or amount <= 0:
        raise ApiError("bad_amount", 400)
    w, err = await S.create_withdrawal(session, user.id, amount)
    if err:
        raise ApiError(err, 400, min=money(await S.get_num(session, "min_withdraw")))
    await session.commit()
    await notify.new_withdrawal(bot, session, user, w)
    return web.json_response({"ok": True, "amount": money(w.amount), "balance": money(user.balance)})


async def friends(request: web.Request) -> web.Response:
    return web.json_response({"friends": await S.friends_list(request["session"], request["user"].id)})


# ------------------------------------------------------------------ переписка


async def _thread_access(request: web.Request) -> tuple[Task, int, str]:
    session, user = request["session"], request["user"]
    task = await session.get(Task, int(request.match_info["task_id"]))
    worker_id = int(request.match_info["worker_id"])
    if task is None:
        raise ApiError("not_found", 404)
    if user.id == worker_id:
        return task, worker_id, "worker"
    if S.can_manage_task(user, task, settings.admin_ids):
        return task, worker_id, "staff"
    raise ApiError("forbidden", 403)


async def thread_get(request: web.Request) -> web.Response:
    session = request["session"]
    task, worker_id, side = await _thread_access(request)
    msgs = await S.thread_messages(session, task.id, worker_id, side)
    worker = await session.get(User, worker_id)
    owner = await S.owner_public(session, task, settings.admin_ids)
    return web.json_response({
        "task": {"id": task.id, "title": task.title},
        "side": side,
        "peer": owner["name"] if side == "worker" else ((worker.full_name if worker else "") or "Исполнитель"),
        "messages": [
            {"id": m.id, "text": m.text, "mine": m.sender_id == request["user"].id, "from_worker": m.sender_id == worker_id,
             "date": iso(m.created_at)}
            for m in msgs
        ],
    })


async def thread_post(request: web.Request) -> web.Response:
    session, user = request["session"], request["user"]
    task, worker_id, _ = await _thread_access(request)
    text = str((await body(request)).get("text", "")).strip()
    if not text:
        raise ApiError("empty", 400)
    msg = await S.add_message(session, task.id, worker_id, user.id, text)
    await session.commit()
    await notify.relay_message(request.app[BOT], session, request.app[SM], msg, task, user)
    return web.json_response({"ok": True, "id": msg.id})


async def threads_list(request: web.Request) -> web.Response:
    session, user = request["session"], request["user"]
    if request.query.get("as") == "staff" and request["is_staff"]:
        items = await S.threads(session, owner_id=user.id, all_threads=request["is_admin"])
    else:
        items = await S.threads(session, worker_id=user.id)
    for it in items:
        it["last_at"] = iso(it["last_at"])
    return web.json_response({"threads": items})


# ------------------------------------------------------------------ панель менеджера / админа

TASK_INT_FIELDS = {"duration_min": (1, 600), "daily_limit": (0, 100000), "total_limit": (0, 1000000),
                   "repeat_hours": (0, 24 * 365), "min_seconds": (0, 86400)}


def scope(request) -> int | None:
    return None if request["is_admin"] else request["user"].id


async def staff_task_json(session, t: Task) -> dict:
    st = await S.task_stats(session, t.id)
    owner = await session.get(User, t.created_by) if t.created_by else None
    return {
        "id": t.id, "title": t.title, "category": t.category, "description": t.description,
        "price": money(t.price), "duration_min": t.duration_min, "daily_limit": t.daily_limit,
        "total_limit": t.total_limit, "repeat_hours": t.repeat_hours, "min_seconds": t.min_seconds,
        "status": t.status, "owner": {"id": owner.id, "name": owner.full_name} if owner else None,
        "steps": await steps_json(session, t), "stats": st,
    }


async def _own_task(request, task_id: int) -> Task:
    task = await request["session"].get(Task, task_id)
    if not S.can_manage_task(request["user"], task, settings.admin_ids):
        raise ApiError("forbidden", 403)
    return task


async def staff_summary(request: web.Request) -> web.Response:
    session, user = request["session"], request["user"]
    owner = scope(request)
    q = select(func.count(Task.id)).where(Task.status == "active")
    if owner is not None:
        q = q.where(Task.created_by == owner)
    out = {
        "pending_reviews": await S.count_for_review(session, owner_id=owner),
        "active_tasks": (await session.execute(q)).scalar_one(),
        "unread": await S.unread_count(session, user, settings.admin_ids),
        "me": await S.manager_stats(session, user.id),
    }
    out["me"]["paid"] = money(out["me"]["paid"])
    if request["is_admin"]:
        out["pending_withdrawals"] = (await session.execute(
            select(func.count(Withdrawal.id)).where(Withdrawal.status == "pending"))).scalar_one()
    return web.json_response(out)


async def staff_tasks(request: web.Request) -> web.Response:
    session = request["session"]
    order = case({"active": 0, "draft": 1, "archived": 2}, value=Task.status)
    q = select(Task).order_by(order, Task.id.desc()).limit(200)
    owner = scope(request)
    if owner is not None:
        q = q.where(Task.created_by == owner)
    elif request.query.get("owner", "").isdigit():
        q = q.where(Task.created_by == int(request.query["owner"]))
    tasks = (await session.execute(q)).scalars().all()
    return web.json_response({"tasks": [await staff_task_json(session, t) for t in tasks],
                              "categories": await S.active_categories(session)})


def _validate_task(data: dict, partial: bool) -> dict:
    out = {}
    for key, limit in (("title", 128), ("category", 64), ("description", 1500)):
        if key in data or not partial:
            val = str(data.get(key, "")).strip()[:limit]
            if not val and key != "description":
                raise ApiError("bad_field", 400, field=key)
            out[key] = val
    if "price" in data or not partial:
        price = S.parse_money(str(data.get("price", "")))
        if price is None or price <= 0:
            raise ApiError("bad_field", 400, field="price")
        out["price"] = price
    for key, (lo, hi) in TASK_INT_FIELDS.items():
        if key in data:
            try:
                val = int(data[key])
            except (TypeError, ValueError):
                raise ApiError("bad_field", 400, field=key)
            if not lo <= val <= hi:
                raise ApiError("bad_field", 400, field=key)
            out[key] = val
    if "status" in data:
        if data["status"] not in ("draft", "active", "archived"):
            raise ApiError("bad_field", 400, field="status")
        out["status"] = data["status"]
    if "steps" in data or not partial:
        steps = data.get("steps") or []
        if not isinstance(steps, list) or not 1 <= len(steps) <= 30:
            raise ApiError("bad_field", 400, field="steps")
        clean = []
        for st in steps:
            if not isinstance(st, dict) or not str(st.get("title", "")).strip():
                raise ApiError("bad_field", 400, field="steps")
            clean.append({
                "title": str(st["title"]).strip()[:128],
                "instruction": str(st.get("instruction", "")).strip()[:3000],
                "proof_type": st.get("proof") if st.get("proof") in PROOF_TYPES else "photo",
            })
        out["steps"] = clean
    return out


async def staff_task_create(request: web.Request) -> web.Response:
    session, user = request["session"], request["user"]
    data = _validate_task(await body(request), partial=False)
    steps = data.pop("steps")
    task = Task(created_by=user.id, status=data.pop("status", "draft"), instruction="", proof_type="any", **data)
    session.add(task)
    await session.flush()
    await S.set_steps(session, task, steps)
    return web.json_response({"task": await staff_task_json(session, task)})


async def staff_task_get(request: web.Request) -> web.Response:
    task = await _own_task(request, int(request.match_info["task_id"]))
    return web.json_response({"task": await staff_task_json(request["session"], task)})


async def staff_task_update(request: web.Request) -> web.Response:
    session = request["session"]
    task = await _own_task(request, int(request.match_info["task_id"]))
    data = _validate_task(await body(request), partial=True)
    steps = data.pop("steps", None)
    for k, v in data.items():
        setattr(task, k, v)
    if steps is not None:
        await S.set_steps(session, task, steps)
    await session.flush()
    return web.json_response({"task": await staff_task_json(session, task)})


async def review_json(session, sub: Submission) -> dict:
    task = await session.get(Task, sub.task_id)
    worker = await session.get(User, sub.user_id)
    steps = await S.submission_steps(session, sub.id)
    wst = await S.user_stats(session, worker.id)
    return {
        "id": sub.id, "status": sub.status, "reward": money(sub.reward),
        "task": {"id": task.id, "title": task.title},
        "worker": {"id": worker.id, "name": worker.full_name, "username": worker.username,
                   "approved": wst["approved"], "rejected": wst["rejected"]},
        "started_at": iso(sub.started_at), "submitted_at": iso(sub.submitted_at), "reviewed_at": iso(sub.reviewed_at),
        "reason": sub.reject_reason or "", "rating": sub.worker_rating,
        "steps": [{"id": s.id, "position": s.position, "title": s.title, "text": s.proof_text or "",
                   "has_photo": bool(s.proof_file_id)} for s in steps],
    }


async def staff_reviews(request: web.Request) -> web.Response:
    session = request["session"]
    owner = scope(request)
    statuses = ("submitted",) if request.query.get("status", "submitted") == "submitted" else ("approved", "rejected")
    q = select(Submission).where(Submission.status.in_(statuses))
    if owner is not None:
        q = q.join(Task, Task.id == Submission.task_id).where(Task.created_by == owner)
    q = q.order_by(Submission.id if statuses == ("submitted",) else Submission.reviewed_at.desc()).limit(50)
    subs = (await session.execute(q)).scalars().all()
    return web.json_response({"reviews": [await review_json(session, s) for s in subs]})


async def _own_submission(request) -> Submission:
    session = request["session"]
    sub = await session.get(Submission, int(request.match_info["sub_id"]))
    task = await session.get(Task, sub.task_id) if sub else None
    if not S.can_manage_task(request["user"], task, settings.admin_ids):
        raise ApiError("forbidden", 403)
    return sub


async def staff_review_action(request: web.Request) -> web.Response:
    session, user, bot = request["session"], request["user"], request.app[BOT]
    sub = await _own_submission(request)
    action = request.match_info["action"]
    if action == "approve":
        result = await S.approve_submission(session, sub.id, user.id)
    else:
        reason = str((await body(request)).get("reason", "")).strip()
        result = await S.reject_submission(session, sub.id, user.id, reason)
    if not result.ok:
        raise ApiError("already_reviewed", 409)
    await session.commit()
    await notify.review_result(bot, session, request.app[SM], result, approved=action == "approve")
    return web.json_response({"ok": True})


async def staff_step_photo(request: web.Request) -> web.StreamResponse:
    session = request["session"]
    step = await session.get(SubmissionStep, int(request.match_info["step_id"]))
    if not step or not step.proof_file_id:
        raise ApiError("not_found", 404)
    sub = await session.get(Submission, step.submission_id)
    task = await session.get(Task, sub.task_id)
    if not S.can_manage_task(request["user"], task, settings.admin_ids):
        raise ApiError("forbidden", 403)
    buf = await request.app[BOT].download(step.proof_file_id)
    return web.Response(body=buf.getvalue(), content_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})


async def staff_managers(request: web.Request) -> web.Response:
    if not request["is_admin"]:
        raise ApiError("forbidden", 403)
    session = request["session"]
    owner_ids = set((await session.execute(select(Task.created_by).where(Task.created_by.is_not(None)).distinct())).scalars())
    owner_ids.update(u.id for u in await S.managers(session))
    out = []
    for oid in owner_ids:
        u = await session.get(User, oid)
        if not u:
            continue
        st = await S.manager_stats(session, oid)
        st["paid"] = money(st["paid"])
        out.append({"id": u.id, "name": u.full_name, "username": u.username, "role": u.role, **st})
    out.sort(key=lambda x: (x["role"] != "manager", -x["approved"]))
    return web.json_response({"managers": out})


async def staff_set_role(request: web.Request) -> web.Response:
    if not request["is_admin"]:
        raise ApiError("forbidden", 403)
    data = await body(request)
    target = await S.find_user(request["session"], str(data.get("user", "")))
    if not target:
        raise ApiError("user_not_found", 404)
    role = data.get("role")
    if role not in ("manager", "user") or target.role == "admin" or target.id in settings.admin_ids:
        raise ApiError("bad_role", 400)
    target.role = role
    return web.json_response({"ok": True, "user": {"id": target.id, "name": target.full_name, "role": role}})


# ------------------------------------------------------------------ статика и сборка


async def index(request: web.Request) -> web.StreamResponse:
    return web.FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})


async def health(request: web.Request) -> web.Response:
    return web.json_response({"ok": True})


def create_app(bot: Bot, sessionmaker: async_sessionmaker, token: str) -> web.Application:
    app = web.Application(middlewares=[api_middleware], client_max_size=MAX_UPLOAD + 1024 * 1024)
    app[BOT] = bot
    app[SM] = sessionmaker
    app[TOKEN] = token
    r = app.router
    r.add_get("/", index)
    r.add_get("/health", health)
    r.add_get("/api/me", me)
    r.add_post("/api/check-sub", check_sub)
    r.add_get("/api/tasks", tasks_list)
    r.add_get(r"/api/tasks/{task_id:\d+}", task_detail)
    r.add_post(r"/api/tasks/{task_id:\d+}/start", task_start)
    r.add_post(r"/api/tasks/{task_id:\d+}/hide", task_hide)
    r.add_post("/api/current/cancel", current_cancel)
    r.add_post("/api/current/step", current_step)
    r.add_get("/api/history", history)
    r.add_post("/api/rate", rate)
    r.add_post("/api/details", set_details)
    r.add_post("/api/withdraw", withdraw)
    r.add_get("/api/friends", friends)
    r.add_get("/api/threads", threads_list)
    r.add_get(r"/api/thread/{task_id:\d+}/{worker_id:\d+}", thread_get)
    r.add_post(r"/api/thread/{task_id:\d+}/{worker_id:\d+}", thread_post)
    r.add_get("/api/staff/summary", staff_summary)
    r.add_get("/api/staff/tasks", staff_tasks)
    r.add_post("/api/staff/tasks", staff_task_create)
    r.add_get(r"/api/staff/tasks/{task_id:\d+}", staff_task_get)
    r.add_post(r"/api/staff/tasks/{task_id:\d+}", staff_task_update)
    r.add_get("/api/staff/reviews", staff_reviews)
    r.add_post(r"/api/staff/reviews/{sub_id:\d+}/{action:approve|reject}", staff_review_action)
    r.add_get(r"/api/staff/photo/{step_id:\d+}", staff_step_photo)
    r.add_get("/api/staff/managers", staff_managers)
    r.add_post("/api/staff/role", staff_set_role)
    return app


async def start_webapp(bot: Bot, sessionmaker: async_sessionmaker) -> web.AppRunner:
    runner = web.AppRunner(create_app(bot, sessionmaker, settings.BOT_TOKEN), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", settings.WEBAPP_PORT).start()
    log.info("Mini App server on :%s (%s)", settings.WEBAPP_PORT, settings.WEBAPP_URL or "WEBAPP_URL не задан")
    return runner
