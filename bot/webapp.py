"""HTTP-сервер Mini App: отдаёт интерфейс и JSON API.

Каждый запрос к /api несёт заголовок X-Init-Data (Telegram.WebApp.initData). Подпись проверяется
токеном бота, поэтому личность пользователя подделать нельзя. Бизнес-логика та же, что у бота: services.py.
Роли: исполнитель — все; /api/staff/* — менеджер (свои задания) и админ (всё).
"""
from __future__ import annotations

import asyncio
import gzip
import hashlib
import io
import hmac
import json
import re
import logging
import time
from urllib.parse import urlencode
from decimal import Decimal
from pathlib import Path

from aiogram import Bot
from aiogram.types import BufferedInputFile
from aiogram.utils.web_app import safe_parse_webapp_init_data
import aiohttp
from aiohttp import web
from sqlalchemy import case, func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker

from . import analytics as A
from . import antifraud as F
from . import cryptopay as CP
from . import geo as G
from . import images as IMG
from . import notify
from . import services as S
from . import reviewcheck as RC
from . import export as EX
from . import texts as T
from .config import settings
from .db import Attachment, CooldownRule, Icon, ReviewCheck, Submission, SubmissionStep, Task, Ticket, TrafficSource, Transaction, User, Withdrawal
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
        # отметку «был в сети» сохраняем сразу: иначе строка пользователя заперта до конца запроса,
        # и пока один запрос долгий, остальные его нажатия ждут в очереди
        await session.commit()
        if user.is_banned and not S.is_staff(user, settings.admin_ids):
            await session.commit()
            return web.json_response({"error": "banned"}, status=403)
        request["session"] = session
        request["user"] = user
        request["tg_first_name"] = tg.first_name or ""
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


async def steps_json(session, task: Task, worker: bool = False) -> list[dict]:
    """worker — для исполнителя: у этапа без своей ссылки показываем ссылку задания."""
    link = (task.ac_url or "").strip() if worker else ""
    return [
        {"title": s.title, "instruction": s.instruction, "proof": s.proof_type, "link": s.link or link, "copy_text": s.copy_text,
         "gate": s.gate}
        for s in await S.get_steps(session, task)
    ]


async def task_json(session, t: Task, full: bool = False, owner_cache: dict | None = None, reveal: bool = False) -> dict:
    """full — полное описание; reveal — этапы с инструкциями (только тому, кто уже взял задание).
    До взятия исполнитель видит описание, сферу и какие отчёты понадобятся, но не текст этапов:
    там может быть то, что менеджер не хочет показывать всем подряд."""
    owner_cache = owner_cache if owner_cache is not None else {}
    key = t.created_by or 0
    if key not in owner_cache:
        owner_cache[key] = await S.owner_public(session, t, settings.admin_ids)
    steps = await steps_json(session, t, worker=True)
    out = {
        "id": t.id,
        "title": t.title,
        "category": t.category,
        "price": money(t.price),
        "duration": t.duration_min,
        "steps_count": len(steps),
        "owner": owner_cache[key],
        "description": t.description if full else t.description[:160],
        "gender": t.gender,
        "city": t.city,
        "city_radius": t.city_radius or 0,
        "min_level": t.min_level or 0,
        "per_user_limit": t.per_user_limit,
        "icon_url": icon_url(t.icon_id),
    }
    out["review_days"] = await S.review_days_for(session, t)
    if full:
        out["rules"] = await S.category_rules(session, t.category)
        out["rules_auto"] = S.task_auto_rules(t)
        cd_hours, cd_scope, _ = await S.task_cooldown(session, t)
        out["cooldown"] = {"hours": cd_hours, "scope": cd_scope, "category": t.category} if cd_hours else None
    if reveal:
        out["steps"] = steps
    elif full:
        out["proofs"] = [s["proof"] for s in steps]
    return out


async def current_json(session, user_id: int) -> dict | None:
    sub = await S.current_submission(session, user_id)
    if not sub:
        return None
    task = await session.get(Task, sub.task_id)
    timeout = await S.timeout_for(session, task)
    elapsed = (S.utcnow() - sub.started_at).total_seconds()
    since = (S.utcnow() - S.started_clock(sub)).total_seconds()
    tj = await task_json(session, task, full=True, reveal=True)
    steps_v = await S.get_steps(session, task)
    opened, gate0 = S.materials_open(sub, steps_v), S.first_gate(steps_v)
    pool, shown = S.text_pool(task), False
    mine = sub.review_text if opened else None
    if not opened:  # до первого «ок» менеджера: ни ссылки, ни текста задания; этапы после проверки — только названия
        for i, st in enumerate(tj.get("steps") or []):
            if gate0 is not None and i > gate0:
                st.update(instruction="", link="", copy_text="", locked=True)
            else:
                st["link"] = steps_v[i].link if i < len(steps_v) else ""
                if st.get("copy_text") and S.in_pool(st["copy_text"], pool):
                    st["copy_text"] = ""
    elif pool and mine:  # в этапах вместо общего текста — тот, что выдан этому исполнителю
        for st in tj.get("steps") or []:
            if st.get("copy_text") and S.in_pool(st["copy_text"], pool):
                st["copy_text"], shown = mine, True
    return {
        "id": sub.id,
        "task": tj,
        "my_text": mine if mine and not shown else None,
        # ссылка и текст есть, но откроются после проверки этапа менеджером — исполнителю так и пишем
        "later": not opened and bool((task.ac_url or "").strip() or pool),
        "step_index": sub.step_index,
        "reward": money(sub.reward),
        "seconds_left": max(0, int(timeout * 60 - since)),
        "min_seconds_left": 0 if sub.revision_step is not None else max(0, int(task.min_seconds - elapsed)),
        "revision": {"step": sub.revision_step, "note": sub.revision_note} if sub.revision_step is not None else None,
        # этап на проверке: следующий закрыт, таймер стоит; gate_note — почему вернули переделать
        "gate": {"step": sub.gate_step, "since": iso(sub.gate_at)} if sub.gate_step is not None else None,
        "gate_note": sub.gate_note if sub.gate_step is None and sub.gate_note else None,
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
    live = await S.live_methods(session)
    ri = await S.refuse_info(session, user.id)
    refuse = {**ri, "blocked_until": iso(ri["blocked_until"]) if ri["blocked_until"] else None}
    crypto_rate = await _crypto_rate() if "crypto" in live else None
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
        "min_withdraw": money(await S.min_withdraw_lowest(session)),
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
        "gender": user.gender,
        "city": user.city,
        "city_asked": user.city_asked,
        "notify_new": user.notify_new,
        "refuse": refuse,
        "parser": bool(settings.PARSER_PORTAL_URL and settings.PARSER_PORTAL_SECRET)
                  and await S.get_num(session, "parser_enabled") > 0,
        "nearest_step_hours": float(await S.get_num(session, "nearest_step_hours")),
        "nearest_steps": list(G.NEAREST_STEPS),
        "timeout_general": int(await S.get_num(session, "task_timeout_min")) or 60,
        "level": {**await S.user_level(session, user.id), "price_gate": float(await S.get_num(session, "level_price"))},
        "city_hidden": await S.city_hidden_count(session, user),
        "cities": S.POPULAR_CITIES,
        "gender_hidden": await S.gender_hidden_count(session, user),
        "locked_bonus": money(await S.locked_bonus(session, user.id)),
        "held": money(await S.held_amount(session, user.id)),
        "quality": (await S.user_quality(session, user.id))["pct"],
        "holds_confirm": len([s for s in await S.holds_of(session, user.id) if s.hold_status == "confirm"]),
        "payout_methods": [{"id": k, "name": v, "live": k in live, "min": money(await S.min_withdraw_for(session, k))}
                           for k, v in S.PAYOUT_METHODS.items()],
        "stars_rate": float(await S.get_num(session, "stars_rub_rate")),
        "crypto_rate": crypto_rate,
        "open_tickets": (await session.execute(select(func.count(Ticket.id)).where(
            Ticket.user_id == user.id, Ticket.status == "answered"))).scalar_one(),
    })


async def set_profile(request: web.Request) -> web.Response:
    """Меняет только присланные поля: пол и/или город (пустая строка или null — не указан)."""
    data = await body(request)
    user = request["user"]
    if "gender" in data:
        if data["gender"] not in ("male", "female", None, ""):
            raise ApiError("bad_field", 400, field="gender")
        user.gender = data["gender"] or None
    if "city" in data:
        city = S.normalize_city(data["city"])
        if city and len(city) < 2:
            raise ApiError("bad_field", 400, field="city")
        user.city = city or None
        user.city_asked = True
    if data.get("city_skip"):
        user.city_asked = True
    if "notify_new" in data:
        on = bool(data["notify_new"])
        if on and not user.notify_new:
            user.notified_at = S.utcnow()  # не присылать то, что вышло, пока оповещения были выключены
        user.notify_new = on
    return web.json_response({"ok": True, "gender": user.gender, "city": user.city})


def parser_trial_link(tg_user_id: int, first_name: str = "", now: float | None = None) -> str:
    """Одноразовая ссылка на портал парсера: HMAC-SHA256 от «uid|ts|name», живёт 10 минут (проверяет портал)."""
    base, secret = settings.PARSER_PORTAL_URL.rstrip("/"), settings.PARSER_PORTAL_SECRET
    if not base or not secret:
        raise ApiError("parser_off", 404)
    uid = str(int(tg_user_id))
    ts = str(int(now if now is not None else time.time()))
    name = first_name.strip()[:60]
    sig = hmac.new(secret.encode(), f"{uid}|{ts}|{name}".encode(), hashlib.sha256).hexdigest()
    return f"{base}/tg?" + urlencode({"uid": uid, "ts": ts, "name": name, "sig": sig})


async def parser_link(request: web.Request) -> web.Response:
    """Новая ссылка на каждое нажатие и только для владельца проверенного initData. Выключено настройкой parser_enabled."""
    if await S.get_num(request["session"], "parser_enabled") <= 0:
        raise ApiError("parser_off", 404)
    user = request["user"]
    await S.log_event(request["session"], user.id, "parser_link")
    return web.json_response({"url": parser_trial_link(user.id, request["tg_first_name"])})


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
    level = (await S.user_level(session, user.id))["index"]
    open_by_cat: dict[str, list] = {}
    locked = []
    rows = (await session.execute(
        select(Task).where(Task.status == "active").order_by(Task.price.desc(), Task.id))).scalars().all()
    open_tasks, locked_raw = [], []
    for t in rows:
        code, why = await S.task_status(session, t, user.id, level)
        if code is None:
            open_tasks.append(t)
        elif code not in S.HIDDEN_LOCK:  # закончившиеся просто не показываем
            if code == "gender" and user.gender in ("male", "female"):
                continue  # задание для другого пола — не для этого человека, не показываем вовсе
            locked_raw.append((t, code, why))
    # одинаковые по названию выдаём по одному: ближайшее по городу, а среди равных — по очереди «1 через 1»:
    # чьё задание давно не брали, то и первое (а не у кого раньше выложено)
    open_titles = {S.title_key(t.title) for t in open_tasks}
    rot = await S.rotation(session, open_tasks)
    nearby = []
    for t in S.one_per_title(open_tasks, user.city, rot):
        tj = await task_json(session, t, owner_cache=cache)
        tj["_rot"] = rot[t.id]
        km = S.near_km(user.city, t)
        if km is not None:
            tj["near_km"] = km
            nearby.append(tj)
        open_by_cat.setdefault(t.category, []).append(tj)
    # из одинаковых закрытых показываем одно — с самой полезной причиной: «снова можно через…», а не «только для девушек»
    locked_raw.sort(key=lambda x: LOCK_ORDER.get(x[1], 5))
    seen = set()
    for t, code, why in locked_raw:
        k = S.title_key(t.title)
        if k in open_titles or k in seen or len(locked) >= 40:
            continue
        seen.add(k)
        locked.append({**await task_json(session, t, owner_cache=cache), "reason": code, "reason_text": why})
    # в каждой категории: сначала свой город, дальше очередь «1 через 1», потом цена
    for lst in open_by_cat.values():
        lst.sort(key=lambda x: (x.get("near_km") is None, x["_rot"], -float(x["price"])))
    nearby.sort(key=lambda x: (x["near_km"], x["_rot"], -float(x["price"])))
    for lst in open_by_cat.values():
        for x in lst:
            x.pop("_rot", None)
    cats = [{"name": c, "tasks": open_by_cat[c]} for c in sorted(open_by_cat, key=lambda c: (c != S.TRAINING_CATEGORY, c))]
    if not request["is_staff"]:
        await S.log_feed_view(session, user.id, sum(len(c["tasks"]) for c in cats), len(locked))
    return web.json_response({"categories": cats, "locked": locked, "nearby": nearby, "city": user.city})


LOCK_ORDER = {"doing": 0, "cooldown": 1, "similar": 1, "level": 2, "quality": 2, "city": 3, "gender": 4}


async def task_detail(request: web.Request) -> web.Response:
    await require_subscription(request)
    session, user = request["session"], request["user"]
    task = await session.get(Task, int(request.match_info["task_id"]))
    if not task or not await S.task_available(session, task, user.id):
        raise ApiError("unavailable", 404)
    await S.log_event(session, user.id, "view_task", task.id)
    timeout = await S.timeout_for(session, task)
    hit = await S.cooldown_hit(session, user.id, task)
    return web.json_response({"task": await task_json(session, task, full=True), "timeout_min": timeout,
                              "similar": {"text": hit["text"]} if hit else None})


async def task_start(request: web.Request) -> web.Response:
    await require_subscription(request)
    session, user = request["session"], request["user"]
    task_id = int(request.match_info["task_id"])
    ack = False
    if request.can_read_body:
        try:
            ack = bool((await request.json()).get("ack_similar"))
        except Exception:  # noqa: BLE001
            ack = False
    task = await session.get(Task, task_id)
    if task and not ack:
        # похожее задание делали недавно — сначала показываем предупреждение
        hit = await S.cooldown_hit(session, user.id, task)
        if hit and hit["mode"] == "warn":
            raise ApiError("similar_warn", 409, text=hit["text"])
    sub, err = await S.start_task(session, user.id, task_id)
    if err == "take_blocked":
        raise ApiError(err, 409, until=iso(await S.take_blocked_until(session, user.id)))
    if err:
        raise ApiError(err, 409)
    await notify.rules_first_time(request.app[BOT], session, user.id, task or await session.get(Task, task_id))
    return web.json_response({"current": await current_json(session, user.id)})


async def staff_autocheck(request: web.Request) -> web.Response:
    """Статистика автоперепроверки отзывов — чтобы понять, насколько стабильно бот видит отзывы."""
    require_admin(request)
    try:
        days = min(365, max(1, int(request.query.get("days", 30))))
    except ValueError:
        days = 30
    return web.json_response(await RC.stats(request["session"], days))


async def staff_autocheck_now(request: web.Request) -> web.Response:
    """«Проверить все отзывы сейчас»: менеджер — свои отчёты, админ — все. GET — как идёт, POST — начать."""
    session = request["session"]
    out = {}
    if request.method == "POST":
        if await RC.mode(session) <= 0:
            raise ApiError("autocheck_off", 409)
        out = await RC.check_all_now(session, request["user"].id, scope(request))
    return web.json_response({**out, **await RC.now_state(session, scope(request))})


async def staff_autocheck_agent(request: web.Request) -> web.Response:
    """Админу: настройки автопроверки и токен агента (программа на компьютере админа)."""
    require_admin(request)
    session = request["session"]
    if request.method == "POST":
        data = await body(request)
        for key, field, lo, hi in (("review_scan_limit", "limit", 20, 200), ("review_similarity", "similarity", 50, 95),
                                   ("review_wait_hours", "wait", 1, 240), ("review_date_days", "date_days", 0, 7),
                                   ("review_autocheck", "mode", 0, 1)):
            if str(data.get(field, "")).isdigit():
                await S.set_setting(session, key, str(min(hi, max(lo, int(data[field])))))
        if data.get("renew"):
            await RC.agent_token(session, renew=True)
    return web.json_response({"token": await RC.agent_token(session),
                              "server": (settings.WEBAPP_URL or "").rstrip("/")})


# ---------------------------------------------------------------- агент перепроверки (свой токен, не Telegram)
def agent_handler(fn):
    async def wrapper(request: web.Request) -> web.Response:
        async with request.app[SM]() as session:
            tok = await S.get_setting(session, "agent_token")
            got = request.headers.get("X-Agent-Token", "")
            import hmac
            if not tok or not hmac.compare_digest(tok, got):
                return web.json_response({"error": "unauthorized"}, status=401)
            request["session"] = session
            request["agent"] = (request.headers.get("X-Agent-Name") or "agent")[:40]
            try:
                resp = await fn(request)
                await session.commit()
                return resp
            except ApiError as e:
                await session.rollback()
                return web.json_response({"error": e.code, **e.extra}, status=e.status)
            except Exception:
                await session.rollback()
                log.exception("agent api error")
                return web.json_response({"error": "server"}, status=500)
    return wrapper


@agent_handler
async def agent_ping(request: web.Request) -> web.Response:
    session = request["session"]
    await S.set_setting(session, "agent_seen", f"{S.utcnow().isoformat()}Z|{request['agent']}")
    return web.json_response({"ok": True, "mode": await RC.mode(session), "checker": "agent"})


@agent_handler
async def agent_checks(request: web.Request) -> web.Response:
    try:
        limit = min(20, max(1, int(request.query.get("limit", 5))))
    except ValueError:
        limit = 5
    session = request["session"]
    checks = await RC.claim(session, request["agent"], limit)
    await send_batches(request)
    return web.json_response({"checks": checks, "checker": "agent"})


async def send_batches(request: web.Request) -> None:
    """Закончилась «проверка всех» — одна сводка тому, кто её запустил."""
    session = request["session"]
    done = await RC.finish_batches(session)
    if done:
        await session.commit()
        for batch, rows in done:
            await notify.autocheck_summary(request.app[BOT], session, request.app[SM], batch, rows)


@agent_handler
async def agent_result(request: web.Request) -> web.Response:
    session = request["session"]
    data, photo = {}, None
    if request.content_type.startswith("multipart/"):
        async for part in await request.multipart():
            if part.name == "shot":
                photo = await part.read(decode=False)
                if len(photo) > MAX_UPLOAD:
                    raise ApiError("too_big", 413)
            elif part.name:
                data[part.name] = (await part.text())[:400]
    elif request.content_type == "application/x-www-form-urlencoded":
        data = {k: str(v)[:400] for k, v in (await request.post()).items()}
    else:
        data = await body(request)
    chk, kind = await RC.submit(session, int(request.match_info["chk_id"]), request["agent"], data, photo)
    if not chk:
        raise ApiError("not_found", 404)
    await session.commit()
    if kind:
        await notify.autocheck_report(request.app[BOT], session, request.app[SM], chk, kind)
    await send_batches(request)
    return web.json_response({"ok": True, "result": chk.result})


# ---------------------------------------------------------------- выгрузка отчётов (Excel / Google Таблицы)
def _export_view(is_admin: bool, user_id: int, view) -> object:
    """Менеджер выгружает только свои задания; админ — все (или mine / managers / id менеджера)."""
    if not is_admin:
        return user_id
    view = str(view or "all")
    return int(view) if view.isdigit() else view if view in S.VIEWS + ("all",) else "all"


def _days(v, default: int = 30) -> int:
    try:
        return min(365, max(1, int(v)))
    except (TypeError, ValueError):
        return default


async def staff_export_send(request: web.Request) -> web.Response:
    """Excel-файл с отчётами — в чат с ботом (из мини-приложения так надёжнее, чем скачивание)."""
    from aiogram.types import BufferedInputFile
    session, user = request["session"], request["user"]
    data = await body(request)
    days = _days(data.get("days"))
    rows = await EX.collect(session, _export_view(request["is_admin"], user.id, data.get("view")), days)
    if not rows:
        raise ApiError("empty", 404)
    count = {c: sum(1 for r in rows if r["color"] == c) for c in (EX.GREEN, EX.YELLOW, EX.RED)}
    stamp = EX.local(S.utcnow()).replace(":", "-").replace(" ", "_")
    try:
        await request.app[BOT].send_document(
            user.id, BufferedInputFile(EX.to_xlsx(rows), filename=f"otchety_{stamp}.xlsx"),
            caption=T.EXPORT_CAPTION.format(n=len(rows), days=days, g=count[EX.GREEN], y=count[EX.YELLOW], r=count[EX.RED]))
    except Exception:  # noqa: BLE001 — бот заблокирован или Telegram недоступен
        log.exception("export send failed")
        raise ApiError("send_failed", 502)
    return web.json_response({"ok": True, "rows": len(rows), **count})


async def staff_export_link(request: web.Request) -> web.Response:
    """Живая ссылка для Google Таблиц (=IMPORTDATA) и для скачивания Excel в браузере."""
    session, user = request["session"], request["user"]
    if request.method == "POST" and (await body(request)).get("renew"):
        await EX.export_key(session, user.id, renew=True)
    key = await EX.export_key(session, user.id)
    base = (settings.WEBAPP_URL or f"{request.scheme}://{request.host}").rstrip("/")
    csv_url = f"{base}/export/reports.csv?key={key}&days=30"
    return web.json_response({"csv": csv_url, "xlsx": f"{base}/export/reports.xlsx?key={key}&days=30",
                              "formula": f'=IMPORTDATA("{csv_url}")'})


async def export_public(request: web.Request) -> web.Response:
    """По ключу из ссылки: таблица отчётов CSV (для Google Таблиц) или Excel."""
    async with request.app[SM]() as session:
        uid = await EX.user_by_key(session, request.query.get("key", ""))
        user = await session.get(User, uid) if uid else None
        if not user or not S.is_staff(user, settings.admin_ids):
            return web.Response(status=403, text="forbidden")
        view = _export_view(S.is_admin(user, settings.admin_ids), user.id, request.query.get("view"))
        rows = await EX.collect(session, view, _days(request.query.get("days")))
    if request.match_info["fmt"] == "xlsx":
        return web.Response(body=EX.to_xlsx(rows), headers={
            "Content-Type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "Content-Disposition": 'attachment; filename="otchety.xlsx"', "Cache-Control": "no-store"})
    return web.Response(text=EX.to_csv(rows), content_type="text/csv", charset="utf-8",
                        headers={"Cache-Control": "no-store"})


async def rules_public(request: web.Request) -> web.Response:
    return web.json_response({"rules": await S.all_rules(request["session"])})


async def staff_rules(request: web.Request) -> web.Response:
    require_admin(request)
    session = request["session"]
    if request.method == "POST":
        data = await body(request)
        cat = str(data.get("category") or "").strip()
        if not cat:
            raise ApiError("bad_field", 400, field="category")
        await S.set_category_rules(session, cat, str(data.get("text") or ""))
    cats = sorted(set((await session.execute(
        select(Task.category).where(Task.status != "deleted").distinct())).scalars()))
    return web.json_response({"rules": await S.all_rules(session), "categories": cats, "example": S.RULES_EXAMPLE})


async def task_hide(request: web.Request) -> web.Response:
    await S.hide_task(request["session"], request["user"].id, int(request.match_info["task_id"]))
    return web.json_response({"ok": True})


async def current_cancel(request: web.Request) -> web.Response:
    session, user = request["session"], request["user"]
    sub = await S.current_submission(session, user.id)
    until = await S.refuse_submission(session, sub) if sub else None
    return web.json_response({"ok": True, "blocked_until": iso(until) if until else None})


# ------------------------------------------------------------------ фото в чатах и обращениях
async def read_post(request: web.Request) -> tuple[dict, bytes | None]:
    """Тело сообщения: JSON или multipart (text + photo). Возвращает поля и байты фото."""
    if request.content_type not in ("multipart/form-data", "application/x-www-form-urlencoded"):
        return await body(request), None
    form = await request.post()
    raw = None
    f = form.get("photo")
    if isinstance(f, web.FileField):
        raw = f.file.read(MAX_UPLOAD + 1) or None
        if raw and len(raw) > MAX_UPLOAD:
            raise ApiError("too_big", 413)
    data = {k: str(v) for k, v in form.items() if not isinstance(v, web.FileField)}
    for k in ("intervene", "close"):
        if k in data:
            data[k] = data[k] not in ("", "0", "false")
    return data, raw


async def save_photo(session, raw: bytes | None, owner_id: int) -> int | None:
    if not raw:
        return None
    try:
        return await IMG.store_photo(session, raw, owner_id)
    except ValueError:
        raise ApiError("bad_image", 400)


def photo_url(photo_id: int | None) -> str | None:
    return f"/api/attach/{photo_id}" if photo_id else None


async def attach_get(request: web.Request) -> web.Response:
    """Фото из чата или обращения — только тем, кто видит этот чат или обращение."""
    session, user = request["session"], request["user"]
    aid = int(request.match_info["att_id"])
    a = await session.get(Attachment, aid)
    if not a:
        raise ApiError("not_found", 404)
    ok = a.owner_id == user.id
    if not ok:
        for m in (await session.execute(select(S.Message).where(S.Message.photo_id == aid))).scalars():
            task = await session.get(Task, m.task_id)
            if m.worker_id == user.id or S.can_manage_task(user, task, settings.admin_ids):
                ok = True
                break
    if not ok:
        for s in (await session.execute(select(Submission).where(Submission.hold_photo_id == aid))).scalars():
            if s.user_id == user.id or S.can_manage_task(user, await session.get(Task, s.task_id), settings.admin_ids):
                ok = True
                break
    if not ok:  # скрин отзыва, сделанный агентом перепроверки
        for c in (await session.execute(select(ReviewCheck).where(ReviewCheck.photo_id == aid))).scalars():
            sub = await session.get(Submission, c.submission_id)
            if sub and S.can_manage_task(user, await session.get(Task, sub.task_id), settings.admin_ids):
                ok = True
                break
    if not ok:
        for m in (await session.execute(select(S.TicketMessage).where(S.TicketMessage.photo_id == aid))).scalars():
            t = await session.get(Ticket, m.ticket_id)
            if t and (t.user_id == user.id or request["is_admin"]):
                ok = True
                break
    if not ok:
        raise ApiError("forbidden", 403)
    data = await IMG.read_photo(a)
    if not data:
        raise ApiError("not_found", 404)
    return web.Response(body=data, content_type="image/jpeg", headers={"Cache-Control": "private, max-age=604800"})


async def current_step(request: web.Request) -> web.Response:
    """Подтверждение текущего этапа: multipart с file и/или text (для этапа «без отчёта» — пусто)."""
    session, user, bot = request["session"], request["user"], request.app[BOT]
    file_bytes, text, form = None, "", {}
    if request.content_type in ("multipart/form-data", "application/x-www-form-urlencoded"):
        form = await request.post()  # размер ограничен client_max_size приложения
        f = form.get("file")
        if isinstance(f, web.FileField):
            file_bytes = f.file.read(MAX_UPLOAD + 1) or None
            if file_bytes and len(file_bytes) > MAX_UPLOAD:
                raise ApiError("too_big", 413)
        text = str(form.get("text") or "").strip()[:3500]

    # Повтор после обрыва связи: приложение присылает, какой этап отправляет (idx) и по какому заданию.
    # Если этот этап уже засчитан — отвечаем «готово», а не засчитываем следующий этап тем же файлом.
    sub = await S.current_submission(session, user.id)
    want, want_task = str(form.get("idx", "")), str(form.get("task", ""))
    if want.isdigit() and want_task.isdigit():
        dup = await _already_sent(session, user.id, sub, int(want_task), int(want))
        if dup is not None:
            return web.json_response(dup)
    if not sub:
        raise ApiError("not_active", 409)
    task = await session.get(Task, sub.task_id)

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
    phash = F.image_hash(file_bytes) if file_bytes else None
    err, finished = await S.submit_step(session, sub, task, file_id, text or None, phash)
    if err:
        raise ApiError(err.split(":")[0], 400)
    await session.commit()
    if finished:
        await notify.new_report(bot, session, sub, task, user)
    elif sub.gate_step is not None:
        await notify.step_check(bot, session, sub, task, user, request.app[SM])
    return web.json_response({
        "ok": True,
        "finished": finished,
        "reward": money(sub.reward),
        "review_days": await S.review_days_for(session, task),
        "accepted": bool(finished and sub.status == "approved"),
        "current": None if finished else await current_json(session, user.id),
    })


async def _already_sent(session, user_id: int, sub, task_id: int, idx: int) -> dict | None:
    """Ответ для повторной отправки уже засчитанного этапа или None, если этап ещё ждёт отчёта."""
    if sub is not None and sub.task_id == task_id:
        if sub.step_index > idx and sub.revision_step is None:
            return {"ok": True, "duplicate": True, "finished": False, "reward": money(sub.reward),
                    "review_days": await S.review_days_for(session, await session.get(Task, task_id)),
                    "current": await current_json(session, user_id)}
        return None
    last = (await session.execute(
        select(Submission).where(Submission.user_id == user_id, Submission.task_id == task_id)
        .order_by(Submission.id.desc()).limit(1))).scalar_one_or_none()
    if last and last.status in ("submitted", "approved") and last.submitted_at \
            and (S.utcnow() - last.submitted_at).total_seconds() < 3600:
        return {"ok": True, "duplicate": True, "finished": True, "reward": money(last.reward),
                "review_days": await S.review_days_for(session, await session.get(Task, task_id)), "current": None}
    return None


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
    data = await body(request)
    amount = S.parse_money(str(data.get("amount", "")))
    if amount is None or amount <= 0:
        raise ApiError("bad_amount", 400)
    target = str(data.get("target") or "").strip() or None
    w, err = await S.create_withdrawal(session, user.id, amount, str(data.get("method") or "card"), target)
    if err:
        raise ApiError(err, 400, min=money(await S.min_withdraw_for(session, str(data.get("method") or "card"))))
    await session.commit()
    await notify.new_withdrawal(bot, session, user, w, request.app[SM])
    return web.json_response({"ok": True, "amount": money(w.amount), "balance": money(user.balance)})


async def friends(request: web.Request) -> web.Response:
    from . import contest as C
    return web.json_response({"friends": await S.friends_list(request["session"], request["user"].id),
                              "contest": await C.board(request["session"], request["user"].id)})


# ------------------------------------------------------------------ переписка


async def _thread_access(request: web.Request) -> tuple[Task, int, str]:
    session, user = request["session"], request["user"]
    task = await session.get(Task, int(request.match_info["task_id"]))
    worker_id = int(request.match_info["worker_id"])
    if task is None:
        raise ApiError("not_found", 404)
    can_staff = S.can_manage_task(user, task, settings.admin_ids)
    # Если человек и исполнитель, и менеджер этого задания (например, админ тестирует сам), сторону выбирает ?as=staff
    if can_staff and (user.id != worker_id or request.query.get("as") == "staff"):
        return task, worker_id, "staff"
    if user.id == worker_id:
        return task, worker_id, "worker"
    raise ApiError("forbidden", 403)


def person(u: User | None, fallback: str, public: bool = False, work: str | None = None) -> dict:
    """public — показываем исполнителю: у админа вместо настоящего ника рабочий (work — из настроек)."""
    if not u:
        return {"name": fallback, "username": None}
    nick = S.public_nick(u, work, S.is_admin(u, settings.admin_ids)) if public else u.username
    return {"name": u.full_name or fallback, "username": nick}


async def worker_brief(session, u: User) -> dict:
    st = await S.user_stats(session, u.id)
    return {"id": u.id, "name": u.full_name or "Исполнитель", "username": u.username, "city": u.city,
            "approved": st.get("approved", 0), "rejected": st.get("rejected", 0),
            "quality": (await S.user_quality(session, u.id))["pct"], "banned": bool(u.is_banned),
            "joined": iso(u.created_at)}


def staff_face(p: dict, u: User | None, public: bool) -> dict:
    """Исполнитель видит админа как «Команда сервиса», а не по личному имени."""
    if public and u and S.is_admin(u, settings.admin_ids):
        return {**p, "name": "Команда сервиса"}
    return p


async def thread_get(request: web.Request) -> web.Response:
    session = request["session"]
    task, worker_id, side = await _thread_access(request)
    watch = side == "staff" and await observing(request, task)
    msgs = await S.thread_messages(session, task.id, worker_id, "observer" if watch else side)
    worker = await session.get(User, worker_id)
    owner_pub = await S.owner_public(session, task, settings.admin_ids)
    owner = await session.get(User, task.created_by) if task.created_by else None
    senders: dict[int, User | None] = {}
    for m in msgs:
        if m.sender_id not in senders:
            senders[m.sender_id] = await session.get(User, m.sender_id)
    work = await S.work_nick(session)
    w = person(worker, "Исполнитель")
    mgr = person(owner, owner_pub["name"], public=side == "worker", work=work)
    if owner is None or S.is_admin(owner, settings.admin_ids):
        mgr["name"] = owner_pub["name"]
    # по какому заданию переписка и что исполнитель с ним сделал — видно сразу в шапке чата
    sub = (await session.execute(select(Submission).where(Submission.task_id == task.id, Submission.user_id == worker_id)
                                 .order_by(Submission.id.desc()).limit(1))).scalars().first()
    return web.json_response({
        "task": {"id": task.id, "title": task.title, "category": task.category, "price": money(task.price), "city": task.city,
                 "active": task.status == "active",
                 "sub": {"id": sub.id, "status": sub.status, "started": iso(sub.started_at),
                         "submitted": iso(sub.submitted_at) if sub.submitted_at else None,
                         "reviewed": iso(sub.reviewed_at) if sub.reviewed_at else None, "reason": sub.reject_reason or ""} if sub else None},
        "side": side,
        "observing": watch,
        "manager": person(owner, "Менеджер") if watch else None,
        "peer": {**(mgr if side == "worker" else w), "role": "менеджер" if side == "worker" else "исполнитель",
                 "rating": owner_pub["rating"] if side == "worker" else None},
        # сотруднику — кто это: ID (у многих нет юзернейма), город, сколько принято/отклонено, качество
        "worker": await worker_brief(session, worker) if side == "staff" and worker else None,
        "messages": [
            {"id": m.id, "text": m.text, "photo": photo_url(m.photo_id), "mine": m.from_staff == (side == "staff"), "from_staff": m.from_staff,
             "sender": staff_face(person(senders.get(m.sender_id), "Менеджер" if m.from_staff else "Исполнитель",
                                         public=side == "worker" and m.from_staff, work=work),
                                  senders.get(m.sender_id), side == "worker" and m.from_staff),
             "date": iso(m.created_at)}
            for m in msgs
        ],
    })


async def thread_post(request: web.Request) -> web.Response:
    session, user = request["session"], request["user"]
    task, worker_id, side = await _thread_access(request)
    data, raw = await read_post(request)
    # админ в чате менеджера только смотрит; вмешаться можно явно — кнопкой «Написать от себя»
    if side == "staff" and await observing(request, task) and not data.get("intervene"):
        raise ApiError("observing", 403)
    text = str(data.get("text", "")).strip()
    if not text and not raw:
        raise ApiError("empty", 400)
    photo_id = await save_photo(session, raw, user.id)
    msg = await S.add_message(session, task.id, worker_id, user.id, text, from_staff=side == "staff", photo_id=photo_id)
    await session.commit()
    await notify.relay_message(request.app[BOT], session, request.app[SM], msg, task, user)
    return web.json_response({"ok": True, "id": msg.id})


async def threads_list(request: web.Request) -> web.Response:
    session, user = request["session"], request["user"]
    if request.query.get("as") == "staff" and request["is_staff"]:
        items = await S.threads(session, owner_id=view_of(request))
    else:
        items = await S.threads(session, worker_id=user.id)
    for it in items:
        it["last_at"] = iso(it["last_at"])
    return web.json_response({"threads": items})


# ------------------------------------------------------------------ панель менеджера / админа

TASK_INT_FIELDS = {"duration_min": (1, 600), "daily_limit": (0, 100000), "total_limit": (0, 1000000),
                   "repeat_hours": (0, 24 * 365), "min_seconds": (0, 86400), "per_user_limit": (0, 1000),
                   "hold_days": (0, 14), "min_quality": (0, 100)}


def scope(request) -> int | None:
    return None if request["is_admin"] else request["user"].id


def view_of(request):
    """Чьи отчёты и чаты смотреть. Менеджер — только свои; админ — ?view=mine (по умолчанию), managers, all или id менеджера."""
    if not request["is_admin"]:
        return request["user"].id
    v = request.query.get("view", "mine")
    if v.isdigit():
        return int(v)
    return v if v in S.VIEWS else "mine"


async def observing(request, task: Task) -> bool:
    """Админ смотрит чат по заданию менеджера — только читает, чтобы контролировать качество."""
    if not request["is_admin"] or task.created_by == request["user"].id:
        return False
    return not await S.is_admin_task(request["session"], task)


def left_slots(t: Task, st: dict) -> int | None:
    """Сколько выполнений ещё можно взять (None — без общего лимита)."""
    if not t.total_limit:
        return None
    return max(0, t.total_limit - st["slots"])


def view_status(t: Task, st: dict, texts: dict | None = None) -> str:
    """Для панели: опубликованное, но разобранное задание — «на проверке», пока есть непроверенные отчёты,
    и «выполнено», когда проверены все. Кончились тексты отзыва — задание скрыто из ленты: «texts_out»;
    а если каждый текст уже принят и ничего не ждёт проверки — заказ отработан, «выполнено»."""
    if t.status != "active":
        return t.status
    if left_slots(t, st) == 0:
        return "review" if st["pending"] else "done"
    if texts and texts["total"] and texts["free"] == 0:
        if st["approved"] >= texts["total"] and not st["pending"] and not st["in_work"]:
            return "done"
        return "texts_out"
    return "active"


async def texts_out_count(session, owner: int | None) -> int:
    """Сколько опубликованных заданий спрятано из ленты, потому что кончились тексты отзыва (для «Главной»)."""
    q = select(Task).where(Task.status == "active", Task.ac_texts != "")
    if owner is not None:
        q = q.where(Task.created_by == owner)
    n = 0
    for t in (await session.execute(q)).scalars():
        if S.text_pool(t) and view_status(t, await S.task_stats(session, t.id), await S.texts_state(session, t)) == "texts_out":
            n += 1
    return n


async def staff_task_json(session, t: Task) -> dict:
    st = await S.task_stats(session, t.id)
    texts = await S.texts_state(session, t) if S.text_pool(t) else None
    owner = await session.get(User, t.created_by) if t.created_by else None
    near = None
    if t.city and t.city_radius == G.NEAREST and t.status == "active":
        km = await S.effective_radius(session, t)  # None — круг уже открыт всем
        nxt = None
        if km is not None:
            step, start = await S._nearest_step(session), t.published_at or t.created_at
            nxt = start + step * (int((S.utcnow() - start) / step) + 1)
        near = {"km": km, "next": iso(nxt)}
    return {
        "id": t.id, "title": t.title, "staff_title": t.staff_title or "", "near": near, "category": t.category, "description": t.description,
        "price": money(t.price), "duration_min": t.duration_min, "timeout_min": t.timeout_min, "daily_limit": t.daily_limit,
        "total_limit": t.total_limit, "repeat_hours": t.repeat_hours, "min_seconds": t.min_seconds,
        "per_user_limit": t.per_user_limit, "gender": t.gender, "city": t.city, "city_radius": t.city_radius or 0, "min_level": t.min_level or 0, "icon_id": t.icon_id, "icon_url": icon_url(t.icon_id),
        "funnel": await S.step_funnel(session, t),
        "status": t.status, "view_status": view_status(t, st, texts), "left": left_slots(t, st),
        "review_days": t.review_days, "review_days_eff": await S.review_days_for(session, t), "hold_days": t.hold_days or 0, "min_quality": t.min_quality or 0, "ac_url": t.ac_url or "", "ac_text": t.ac_text or "",
        "ac_texts": S.text_pool(t) or ([t.ac_text] if t.ac_text else []), "texts": texts,
        "cd_hours": t.cd_hours, "cd_scope": t.cd_scope or "title",
        "owner": {"id": owner.id, "name": owner.full_name or "Менеджер", "is_manager": owner.role == "manager"} if owner else None,
        "steps": await steps_json(session, t), "stats": st,
    }


async def _own_task(request, task_id: int) -> Task:
    task = await request["session"].get(Task, task_id)
    if task is not None and task.status == "deleted":
        raise ApiError("not_found", 404)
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
        "pending_reviews": await S.count_for_review(session, owner_id=view_of(request)),
        "holds_check": (await session.execute(S._owned(select(func.count(Submission.id)).select_from(Submission).where(
            Submission.status == "approved", Submission.hold_status == "check"), view_of(request)))).scalar_one(),
        "active_tasks": (await session.execute(q)).scalar_one(),
        "unread": await S.unread_count(session, user, settings.admin_ids),
        "gates": len(await S.gates_waiting(session, owner)),
        "me": await S.manager_stats(session, user.id),
        "texts_out": await texts_out_count(session, owner),
    }
    _money_stats(out["me"])
    if request["is_admin"]:
        out["pending_reviews_managers"] = await S.count_for_review(session, owner_id="managers")
        out["pending_ratings"] = (await session.execute(
            select(func.count(Submission.id)).where(Submission.rating_status == "pending"))).scalar_one()
        out["pending_withdrawals"] = (await session.execute(
            select(func.count(Withdrawal.id)).where(Withdrawal.status == "pending"))).scalar_one()
        out["open_tickets"] = (await session.execute(
            select(func.count(Ticket.id)).where(Ticket.status == "open"))).scalar_one()
    return web.json_response(out)


async def staff_tasks(request: web.Request) -> web.Response:
    session = request["session"]
    order = case({"active": 0, "draft": 1}, value=Task.status, else_=2)
    q = select(Task).where(Task.status != "deleted").order_by(order, Task.id.desc()).limit(200)
    owner = scope(request)
    if owner is not None:
        q = q.where(Task.created_by == owner)
    elif request.query.get("owner", "").isdigit():
        q = q.where(Task.created_by == int(request.query["owner"]))
    tasks = (await session.execute(q)).scalars().all()
    return web.json_response({"tasks": [await staff_task_json(session, t) for t in tasks],
                              "categories": await S.active_categories(session),
                              "fee": {"percent": float(await S.get_num(session, "fee_percent")),
                                      "min": float(await S.get_num(session, "fee_min"))},
                              "cd_general": await cd_general_json(session)})


async def cd_general_json(session) -> dict:
    hours, scope = await S.cd_general(session)
    return {"hours": hours, "scope": scope}


def _validate_task(data: dict, partial: bool) -> dict:
    out = {}
    if "ac_url" in data or "ac_text" in data or "ac_texts" in data:
        # отзыв на картах (Яндекс / 2ГИС / Google): ссылка на заведение (для автопроверки) и пул текстов — каждому исполнителю свой
        url = str(data.get("ac_url") or "").strip()[:500]
        raw = data.get("ac_texts")
        if raw is None:
            raw = [data.get("ac_text")] if str(data.get("ac_text") or "").strip() else []
        if not isinstance(raw, list) or len(raw) > 100:
            raise ApiError("bad_field", 400, field="ac_texts", max=100)
        texts, seen = [], set()
        for i, t in enumerate(raw):
            t = str(t or "").strip()[:2000]
            if not t:
                continue
            if len(RC.norm_text(t)) < RC.TEXT_MIN:  # «Супер кафе всем советую» — короче 25 знаков
                raise ApiError("bad_field", 400, field="ac_texts", index=i, min=RC.TEXT_MIN, text=t[:40])
            if RC.norm_text(t) not in seen:
                seen.add(RC.norm_text(t))
                texts.append(t)
        # ссылка задания — любая (сайт, приложение, карточка); автопроверка включится сама, если это заведение в картах
        if url and not re.match(r"^(https?://|t\.me/|tg://)\S+$", url, re.I):
            raise ApiError("bad_field", 400, field="ac_url")
        out["ac_url"], out["ac_text"] = url, (texts[0] if texts else "")
        out["ac_texts"] = json.dumps(texts, ensure_ascii=False) if texts else ""
    if "timeout_min" in data:  # свой таймер на выполнение; пусто или 0 — общий из настроек
        raw = data.get("timeout_min")
        if raw in (None, "", 0, "0"):
            out["timeout_min"] = None
        else:
            try:
                v = int(raw)
            except (TypeError, ValueError):
                raise ApiError("bad_field", 400, field="timeout_min", min=S.TIMEOUT_MIN, max=S.TIMEOUT_MAX)
            if not S.TIMEOUT_MIN <= v <= S.TIMEOUT_MAX:
                raise ApiError("bad_field", 400, field="timeout_min", min=S.TIMEOUT_MIN, max=S.TIMEOUT_MAX)
            out["timeout_min"] = v
    if "staff_title" in data:  # название для себя — можно пусто
        out["staff_title"] = str(data.get("staff_title") or "").strip()[:128]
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
    if "gender" in data:
        if data["gender"] not in ("any", "male", "female"):
            raise ApiError("bad_field", 400, field="gender")
        out["gender"] = data["gender"]
    if "city" in data:
        out["city"] = S.normalize_city(data["city"]) or None
    if "city_radius" in data:
        try:
            radius = int(data["city_radius"])
        except (TypeError, ValueError):
            raise ApiError("bad_field", 400, field="city_radius")
        if radius not in G.RADII:
            raise ApiError("bad_field", 400, field="city_radius")
        out["city_radius"] = radius
    if "icon_id" in data:
        icon_id = data["icon_id"] or None
        if icon_id is not None:
            try:
                icon_id = int(icon_id)
            except (TypeError, ValueError):
                raise ApiError("bad_field", 400, field="icon_id")
        out["icon_id"] = icon_id
    if "min_level" in data:
        try:
            lvl = int(data["min_level"])
        except (TypeError, ValueError):
            raise ApiError("bad_field", 400, field="min_level")
        if lvl not in (0, 1, 2):
            raise ApiError("bad_field", 400, field="min_level")
        out["min_level"] = lvl
    if "review_days" in data:
        v = data["review_days"]
        if v in (None, "", 0, "0"):
            out["review_days"] = None
        else:
            try:
                v = int(v)
            except (TypeError, ValueError):
                raise ApiError("bad_field", 400, field="review_days")
            if not 1 <= v <= S.REVIEW_DAYS_MAX:
                raise ApiError("bad_field", 400, field="review_days")
            out["review_days"] = v
    if "cd_hours" in data:  # пусто — общая отлёжка, 0 — без отлёжки, иначе своя (в часах)
        v = data["cd_hours"]
        if v is None or v == "":
            out["cd_hours"] = None
        else:
            try:
                v = int(v)
            except (TypeError, ValueError):
                raise ApiError("bad_field", 400, field="cd_hours")
            if not 0 <= v <= S.CD_HOURS_MAX:
                raise ApiError("bad_field", 400, field="cd_hours")
            out["cd_hours"] = v
    if "cd_scope" in data:
        if data["cd_scope"] not in S.CD_SCOPES:
            raise ApiError("bad_field", 400, field="cd_scope")
        out["cd_scope"] = data["cd_scope"]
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
            link = str(st.get("link") or "").strip()
            if link and not re.match(r"^(https?://|t\.me/|tg://)\S+$", link, re.I):
                raise ApiError("bad_field", 400, field="step_link")
            clean.append({
                "title": str(st["title"]).strip()[:128],
                "instruction": str(st.get("instruction", "")).strip()[:3000],
                "proof_type": st.get("proof") if st.get("proof") in PROOF_TYPES else "photo",
                "link": link[:500],
                "copy_text": str(st.get("copy_text") or "").strip()[:2000],
                "gate": bool(st.get("gate")),
            })
        out["steps"] = clean
    return out


async def staff_task_create(request: web.Request) -> web.Response:
    session, user = request["session"], request["user"]
    raw = await body(request)
    links = _bulk_links(raw.get("bulk_links"))
    data = _validate_task(raw, partial=False)
    steps = data.pop("steps")
    status = data.pop("status", "draft")
    # массово: одна ссылка — одно задание, ссылка становится «Ссылкой» задания (и для автопроверки)
    if not links:
        links = [None]
    first = None
    for link in links:
        task = Task(created_by=user.id, status=status, instruction="", proof_type="any", **data)
        session.add(task)
        await session.flush()
        if link:
            task.ac_url = link
        await S.set_steps(session, task, [dict(st) for st in steps])
        first = first or task
    return web.json_response({"task": await staff_task_json(session, first), "created": len(links)})


BULK_MAX = 100


def _bulk_links(raw) -> list[str]:
    if not raw:
        return []
    items = raw.split() if isinstance(raw, str) else raw
    if not isinstance(items, list):
        raise ApiError("bad_field", 400, field="bulk_links")
    out = []
    for x in items:
        x = str(x).strip().rstrip(",;")
        if not x:
            continue
        if not re.match(r"^(https?://|t\.me/|tg://)\S+$", x, re.I) or len(x) > 500:
            raise ApiError("bad_field", 400, field="bulk_links", bad=x[:80])
        if x not in out:
            out.append(x)
    if len(out) > BULK_MAX:
        raise ApiError("bad_field", 400, field="bulk_links", max=BULK_MAX)
    return out


async def staff_task_get(request: web.Request) -> web.Response:
    task = await _own_task(request, int(request.match_info["task_id"]))
    return web.json_response({"task": await staff_task_json(request["session"], task)})


async def staff_task_delete(request: web.Request) -> web.Response:
    if await request["session"].get(Task, int(request.match_info["task_id"])) is None:
        raise ApiError("not_found", 404)  # уже удалили прошлым нажатием
    task = await _own_task(request, int(request.match_info["task_id"]))
    session = request["session"]
    if session.bind.dialect.name == "postgresql":  # задание занято другим запросом — не висим, а честно говорим
        await session.execute(text("SET LOCAL lock_timeout = '6s'"))
    try:
        err, info = await S.delete_task(session, task.id)
    except DBAPIError as e:
        if getattr(e.orig, "sqlstate", None) not in ("55P03", "40P01"):
            raise
        raise ApiError("busy", 409) from e
    if err:
        raise ApiError(err, 409 if err == "task_has_pending" else 404, **info)
    return web.json_response({"ok": True, **info})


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


async def owner_json(session, task: Task) -> dict | None:
    owner = await session.get(User, task.created_by) if task.created_by else None
    if not owner or owner.role != "manager":
        return None
    return {"id": owner.id, "name": owner.full_name or "Менеджер", "username": owner.username}


async def reviewer_name(session, sub: Submission) -> str | None:
    if not sub.reviewed_at:
        return None
    if not sub.reviewer_id:
        return "автоматически"
    u = await session.get(User, sub.reviewer_id)
    return (u.full_name if u else None) or "сотрудник"


async def autocheck_json(session, sub: Submission, task: Task) -> dict | None:
    """Что бот знает об отзыве: последний итог, когда, сходство, скрин; queued — ждёт внеочередной проверки.
    None — задание без автопроверки (нет ссылки на карты или текста) и проверок не было."""
    chk, queued = await RC.last_check(session, sub.id)
    if not chk and not sub.autocheck and not RC.target_of(task, sub):
        return None
    return {"result": chk.result if chk else sub.autocheck, "gone": bool(sub.autocheck_gone_at), "queued": queued,
            "can": bool(RC.target_of(task, sub)) and sub.status in ("submitted", "approved"),
            "at": iso(chk.checked_at) if chk else None, "score": chk.score if chk else None,
            "note": (chk.note or "") if chk else "", "url": chk.url if chk else None,
            "photo": photo_url(chk.photo_id) if chk else None,
            # дата отзыва на картах рядом со временем сдачи отчёта: before — отзыв старше задания, after — сильно позже
            "review_date": chk.review_date.isoformat() if chk and chk.review_date else None,
            "date_flag": chk.date_flag if chk else None, "done_at": iso(sub.submitted_at),
            # «Рекомендую отклонить»: причина, которую получит исполнитель, если менеджер нажмёт «Отклонить»
            "reject": RC.reject_why(chk, sub, await RC.similarity(session),
                                    float(await S.get_num(session, "review_wait_hours") or 72))}


async def review_json(session, sub: Submission) -> dict:
    task = await session.get(Task, sub.task_id)
    worker = await session.get(User, sub.user_id)
    steps = await S.submission_steps(session, sub.id)
    # этапы задания — чтобы на проверке было видно, что исполнитель должен был сделать
    tsteps = await S.get_steps(session, task)
    by_pos = {i: st for i, st in enumerate(tsteps)}
    wst = await S.user_stats(session, worker.id)
    dups = await F.duplicates_for(session, steps, worker.id) if sub.status == "submitted" else {}
    flag = await F.referral_flag(session, worker.id) if sub.status == "submitted" else None
    similar = None
    if sub.status == "submitted":
        hit = await S.cooldown_hit(session, worker.id, task, at=sub.started_at, exclude_sub=sub.id)
        if hit:
            similar = (f"Похожее задание {S.ago_text(hit['last'], sub.started_at)} до этого. "
                       f"Правило «{hit['rule'].title or ', '.join(S.rule_names(hit['rule']))}»: "
                       f"не чаще раза в {S.period_text(hit['rule'].hours)}")
    return {
        "id": sub.id, "status": sub.status, "reward": money(sub.reward),
        "task": {"id": task.id, "title": task.title, "staff_title": task.staff_title or "", "category": task.category, "description": task.description or "",
                 "city": task.city, "price": money(task.price),
                 "steps": [{"title": st.title, "instruction": st.instruction or "", "proof": st.proof_type} for st in tsteps]},
        "worker": {"id": worker.id, "name": worker.full_name, "username": worker.username,
                   "approved": wst["approved"], "rejected": wst["rejected"],
                   "level": S.LEVELS[(await S.user_level(session, worker.id))["index"]], "flag": flag,
                   "quality": await S.user_quality(session, worker.id)},
        "quality": sub.quality,
        "review_text": sub.review_text,
        "autocheck": await autocheck_json(session, sub, task),
        "similar": similar,
        "hold": sub.hold_status, "gate": sub.gate_step,
        # что будет с местом после отказа и закрыто ли оно
        "refill": await S.refill_kind(session, task, sub), "limit": task.total_limit or 0, "no_refill": bool(sub.no_refill),
        "owner": await owner_json(session, task),
        "revisions": sub.revisions, "revision_limit": S.REVISION_LIMIT,
        "started_at": iso(sub.started_at), "submitted_at": iso(sub.submitted_at), "reviewed_at": iso(sub.reviewed_at),
        "reason": sub.reject_reason or "", "rating": sub.worker_rating,
        "reviewer": await reviewer_name(session, sub),
        "steps": [{"id": s.id, "position": s.position, "title": s.title, "text": s.proof_text or "",
                   "instruction": by_pos[s.position].instruction or "" if s.position in by_pos else "",
                   "link": by_pos[s.position].link if s.position in by_pos else "",
                   "copy_text": by_pos[s.position].copy_text if s.position in by_pos else "",
                   "proof": by_pos[s.position].proof_type if s.position in by_pos else None,
                   "has_photo": bool(s.proof_file_id), "dups": dups.get(s.id, [])} for s in steps],
    }


async def staff_reviews(request: web.Request) -> web.Response:
    session = request["session"]
    statuses = ("submitted",) if request.query.get("status", "submitted") == "submitted" else ("approved", "rejected")
    base = S._owned(select(Submission).where(Submission.status.in_(statuses)), view_of(request))
    q = base
    if request.query.get("worker", "").isdigit():
        q = q.where(Submission.user_id == int(request.query["worker"]))
    # страницы: ?page=2&per=100 (по умолчанию первые 100, как раньше); total — сколько всего, для «Загрузить ещё»
    n_all = (await session.execute(q.with_only_columns(func.count(Submission.id)).order_by(None))).scalar() or 0
    per = min(100, max(1, int(request.query["per"]))) if request.query.get("per", "").isdigit() else 100
    page = max(1, int(request.query["page"])) if request.query.get("page", "").isdigit() else 1
    q = q.order_by(Submission.id if statuses == ("submitted",) else Submission.reviewed_at.desc(), Submission.id.desc()) \
        .offset((page - 1) * per).limit(per)
    subs = (await session.execute(q)).scalars().all()
    # исполнители в этом списке целиком (не только в первых 100): чипы «по исполнителю»
    agg = base.with_only_columns(Submission.user_id, func.count(Submission.id), func.sum(Submission.reward)) \
        .group_by(Submission.user_id).order_by(func.count(Submission.id).desc()).limit(40)
    workers = []
    for uid, cnt, total in (await session.execute(agg)).all():
        u = await session.get(User, uid)
        workers.append({"id": uid, "name": (u.full_name if u else "") or "Исполнитель", "username": u.username if u else None,
                        "count": cnt, "sum": money(total)})
    return web.json_response({"reviews": [await review_json(session, s) for s in subs], "workers": workers,
                              "total": n_all, "page": page, "per": per})


async def staff_review_get(request: web.Request) -> web.Response:
    """Один отчёт целиком, в любом статусе: сюда ведут ссылки из карточек, чатов, выводов и сообщений бота."""
    sub = await _own_submission(request)
    return web.json_response({"review": await review_json(request["session"], sub)})


async def staff_review_recheck(request: web.Request) -> web.Response:
    """«Перепроверить отзыв» у одного отчёта — в очередь агенту, итог придёт нажавшему."""
    session = request["session"]
    sub = await _own_submission(request)
    err = await RC.check_one(session, sub, request["user"].id)
    if err:
        raise ApiError(err, 409)
    return web.json_response({"ok": True, **await RC.now_state(session, scope(request))})


def report_row(sub: Submission, task: Task, worker: User | None) -> dict:
    """Отчёт строкой списка: в карточке исполнителя, у задания, в поиске."""
    return {"id": sub.id, "status": sub.status, "gate": sub.gate_step is not None and sub.status == "in_progress",
            "hold": sub.hold_status, "ac": sub.autocheck, "reward": money(sub.reward),
            "date": iso(sub.reviewed_at or sub.submitted_at or sub.started_at),
            "task": {"id": task.id, "title": S.staff_name(task)},  # для панели — название для себя, если есть
            "worker": {"id": worker.id, "name": worker.full_name or "Исполнитель", "username": worker.username} if worker else None}


async def report_rows(session, owner_id, *where, limit: int = 100) -> list[dict]:
    q = select(Submission, Task, User).join(Task, Task.id == Submission.task_id).join(User, User.id == Submission.user_id)
    cond = S.view_cond(owner_id)
    if cond is not None:
        q = q.where(cond)
    # сначала то, что ждёт решения, потом свежие
    first = case((Submission.status == "submitted", 0), else_=1)
    rows = (await session.execute(q.where(*where).order_by(first, Submission.id.desc()).limit(limit))).all()
    return [report_row(*r) for r in rows]


async def staff_task_reports(request: web.Request) -> web.Response:
    """Все, кто брал задание, и их отчёты."""
    session = request["session"]
    task = await _own_task(request, int(request.match_info["task_id"]))
    return web.json_response({"task": {"id": task.id, "title": S.staff_name(task)},
                              "reports": await report_rows(session, None, Submission.task_id == task.id, limit=200)})


async def staff_person(request: web.Request) -> web.Response:
    """Карточка исполнителя: кто это, его отчёты и (админу) деньги, роль, выводы, аналитика.
    Менеджер видит только тех, кто брал его задания, и только отчёты по ним."""
    session, admin = request["session"], request["is_admin"]
    u = await session.get(User, int(request.match_info["user_id"]))
    if not u:
        raise ApiError("user_not_found", 404)
    reports = await report_rows(session, scope(request), Submission.user_id == u.id)
    if not admin and not reports:
        raise ApiError("forbidden", 403)
    out = {"person": {**await worker_brief(session, u), "role": u.role}, "reports": reports, "admin": None}
    if admin:
        wds = (await session.execute(select(Withdrawal).where(Withdrawal.user_id == u.id)
                                     .order_by(Withdrawal.id.desc()).limit(10))).scalars().all()
        out["admin"] = {"user": await admin_user_json(session, u), "detail": await A.worker_detail(session, u.id),
                        "withdrawals": [{"id": w.id, "amount": money(w.amount), "status": w.status, "date": iso(w.created_at)}
                                        for w in wds]}
    return web.json_response(out)


async def staff_search(request: web.Request) -> web.Response:
    """Одна строка поиска на всю панель: человек (имя, @ник, ID), задание (№, название), отчёт (№)."""
    session, own = request["session"], scope(request)
    q = request.query.get("q", "").strip()[:80]
    bare = q.lstrip("@#№ ").strip()
    if len(bare) < 1:
        return web.json_response({"people": [], "tasks": [], "reports": []})
    num = int(bare) if bare.isdigit() and len(bare) < 19 else None
    small = num is not None and num < 2 ** 31  # № задания и отчёта — обычные числа, ID в Telegram — длинные
    like = f"%{bare}%"
    # свои — те, кто брал задания этого менеджера
    pq = select(User)
    if own is not None:
        pq = pq.where(User.id.in_(select(Submission.user_id).join(Task, Task.id == Submission.task_id).where(Task.created_by == own)))
    pq = pq.where(User.id == num) if num is not None else pq.where(User.full_name.ilike(like) | User.username.ilike(like))
    people = (await session.execute(pq.order_by(User.last_active_at.desc()).limit(10))).scalars().all()
    tq = select(Task).where(Task.status != "deleted")
    if own is not None:
        tq = tq.where(Task.created_by == own)
    if num is not None:
        tq = tq.where(Task.id == (num if small else -1))
    else:
        tq = tq.where(Task.title.ilike(like) | Task.staff_title.ilike(like) | Task.category.ilike(like) | Task.ac_url.ilike(like))
    tasks = (await session.execute(tq.order_by(Task.id.desc()).limit(10))).scalars().all()
    reports = await report_rows(session, own, Submission.id == num) if small else []
    return web.json_response({
        "people": [{"id": u.id, "name": u.full_name or "Без имени", "username": u.username, "role": u.role, "banned": u.is_banned}
                   for u in people],
        "tasks": [{"id": t.id, "title": t.title, "staff_title": t.staff_title or "", "status": t.status, "price": money(t.price)} for t in tasks],
        "reports": reports})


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
        q = (await body(request)).get("quality") if request.can_read_body else None
        result = await S.approve_submission(session, sub.id, user.id, int(q) if str(q) in ("0", "1", "2") else None)
    else:
        data = await body(request)
        reason = str(data.get("reason", "")).strip()
        task = await session.get(Task, sub.task_id)
        kind = await S.refill_kind(session, task, sub)
        result = await S.reject_submission(session, sub.id, user.id, reason)
        if result.ok and data.get("close"):  # «не публиковать заново»
            if task.total_limit:
                await S.close_slot(session, result.submission, True)
            elif kind == "open":  # без лимита закрывать нечего — снимаем само задание
                task.status = "draft"
    if not result.ok:
        raise ApiError("already_reviewed", 409)
    await session.commit()
    await notify.review_result(bot, session, request.app[SM], result, approved=action == "approve")
    return web.json_response({"ok": True})


async def staff_review_slot(request: web.Request) -> web.Response:
    """У уже отклонённого отчёта: не публиковать место заново или вернуть его в ленту."""
    sub = await _own_submission(request)
    if not await S.close_slot(request["session"], sub, bool((await body(request)).get("closed"))):
        raise ApiError("bad_field", 400, field="status")
    return web.json_response({"ok": True, "no_refill": sub.no_refill})


async def staff_review_revise(request: web.Request) -> web.Response:
    """Вернуть один этап на доработку с комментарием."""
    session, user, bot = request["session"], request["user"], request.app[BOT]
    sub = await _own_submission(request)
    data = await body(request)
    try:
        step = int(data.get("step"))
    except (TypeError, ValueError):
        raise ApiError("bad_field", 400, field="step")
    sub, err = await S.return_for_revision(session, sub.id, user.id, step, str(data.get("note", "")))
    if err:
        raise ApiError(err, 409 if err == "already_reviewed" else 400)
    await session.commit()
    await notify.revision(bot, session, request.app[SM], sub)
    return web.json_response({"ok": True})


async def staff_gates(request: web.Request) -> web.Response:
    """Этапы, которые ждут проверки, — исполнитель стоит, пока не решат. Менеджер видит свои, админ — все."""
    session = request["session"]
    out = []
    for sub in await S.gates_waiting(session, scope(request)):
        task = await session.get(Task, sub.task_id)
        worker = await session.get(User, sub.user_id)
        tsteps = await S.get_steps(session, task)
        done = [x for x in await S.submission_steps(session, sub.id) if x.position <= sub.gate_step]
        cur = tsteps[sub.gate_step] if sub.gate_step < len(tsteps) else None
        out.append({
            "id": sub.id, "since": iso(sub.gate_at), "reward": money(sub.reward), "step": sub.gate_step,
            "total": len(tsteps), "step_title": cur.title if cur else "", "instruction": cur.instruction if cur else "",
            "task": {"id": task.id, "title": task.title}, "owner": await owner_json(session, task),
            "worker": await worker_brief(session, worker) if worker else None,
            "steps": [{"id": x.id, "position": x.position, "title": x.title, "text": x.proof_text or "",
                       "has_photo": bool(x.proof_file_id)} for x in done],
        })
    return web.json_response({"gates": out})


async def staff_gate_decide(request: web.Request) -> web.Response:
    from . import gates as G
    session, user = request["session"], request["user"]
    data = await body(request)
    action = str(data.get("action") or "")
    note = str(data.get("note") or "").strip()[:1000]
    if action not in ("ok", "redo", "reject"):
        raise ApiError("bad_field", 400, field="action")
    err = await G.decide(request.app[BOT], session, request.app[SM], user, int(request.match_info["sub_id"]), action, note)
    if err:
        raise ApiError(err, 403 if err == "forbidden" else 409)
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


def _money_stats(st: dict) -> dict:
    for k in ("paid", "fee", "owed", "card_pending", "card_overdue"):
        st[k] = money(st[k])
    return st


async def staff_managers(request: web.Request) -> web.Response:
    if not request["is_admin"]:
        raise ApiError("forbidden", 403)
    session = request["session"]
    days = int(request.query.get("days")) if request.query.get("days", "").isdigit() else None
    owner_ids = set((await session.execute(select(Task.created_by).where(Task.created_by.is_not(None)).distinct())).scalars())
    owner_ids.update(u.id for u in await S.managers(session))
    owner_ids.add(request["user"].id)  # себя — чтобы задать свой рабочий ник
    out = []
    for oid in owner_ids:
        u = await session.get(User, oid)
        if not u:
            continue
        st = _money_stats(await S.manager_stats(session, oid, days))
        st["complaints"] = await S.complaints_count(session, oid)
        out.append({"id": u.id, "name": u.full_name, "username": u.username, "public_username": u.public_username,
                    "role": u.role, "pending": await S.count_for_review(session, owner_id=u.id), **st})
    out.sort(key=lambda x: (x["role"] != "manager", -x["approved"]))
    return web.json_response({"managers": out})


async def staff_public_username(request: web.Request) -> web.Response:
    """Рабочий ник, который видят исполнители (свой или менеджера). Меняет только админ."""
    if not request["is_admin"]:
        raise ApiError("forbidden", 403)
    session, data = request["session"], await body(request)
    target = await session.get(User, int(data.get("user") or 0)) if str(data.get("user", "")).isdigit() else None
    if not target:
        raise ApiError("user_not_found", 404)
    v = str(data.get("value") or "").strip().lstrip("@")
    if v and v != "-" and not re.fullmatch(r"[A-Za-z0-9_]{4,32}", v):
        raise ApiError("bad_username", 400)
    target.public_username = v or None
    return web.json_response({"ok": True, "public_username": target.public_username})


RATING_STATUSES = ("pending", "approved", "rejected")


async def staff_ratings(request: web.Request) -> web.Response:
    """Оценки, которые исполнители поставили менеджерам: админ принимает (идут в рейтинг) или отклоняет."""
    require_admin(request)
    session = request["session"]
    status = request.query.get("status", "pending")
    if status not in RATING_STATUSES:
        status = "pending"
    q = select(Submission).where(Submission.worker_rating.is_not(None), Submission.rating_status == status)
    if request.query.get("stars", "").isdigit():
        q = q.where(Submission.worker_rating == int(request.query["stars"]))
    subs = (await session.execute(q.order_by(Submission.rating_at.desc().nulls_last(), Submission.id.desc()).limit(100))).scalars().all()
    counts = dict((await session.execute(select(Submission.rating_status, func.count(Submission.id))
                                         .where(Submission.worker_rating.is_not(None)).group_by(Submission.rating_status))).all())
    out = []
    for s in subs:
        task = await session.get(Task, s.task_id)
        worker = await session.get(User, s.user_id)
        owner = await session.get(User, task.created_by) if task and task.created_by else None
        out.append({
            "id": s.id, "stars": s.worker_rating, "status": s.rating_status, "date": iso(s.rating_at or s.reviewed_at or s.started_at),
            "task": {"id": task.id, "title": task.title, "price": money(task.price)} if task else None,
            "result": s.status, "reason": s.reject_reason or "", "reviewed_at": iso(s.reviewed_at) if s.reviewed_at else None,
            "reviewer": await reviewer_name(session, s),
            "worker": {"id": worker.id, "name": worker.full_name or "Исполнитель", "username": worker.username} if worker else None,
            "manager": {"id": owner.id, "name": owner.full_name or "Менеджер", "username": owner.username,
                        "is_me": owner.id == request["user"].id} if owner else None,
        })
    return web.json_response({"ratings": out, "counts": {k: counts.get(k, 0) for k in RATING_STATUSES}})


async def staff_rating_action(request: web.Request) -> web.Response:
    require_admin(request)
    sub = await S.moderate_rating(request["session"], int(request.match_info["sub_id"]), request.match_info["action"] == "approve")
    if not sub:
        raise ApiError("not_found", 404)
    return web.json_response({"ok": True, "status": sub.rating_status})


async def staff_ratings_approve_all(request: web.Request) -> web.Response:
    """Принять разом все ждущие оценки не ниже min_stars (по умолчанию 4) — хорошие обычно не нужно разбирать."""
    require_admin(request)
    session, data = request["session"], await body(request)
    min_stars = int(data.get("min_stars") or 4)
    subs = (await session.execute(select(Submission).where(
        Submission.rating_status == "pending", Submission.worker_rating >= min_stars))).scalars().all()
    for s in subs:
        s.rating_status = "approved"
    return web.json_response({"ok": True, "approved": len(subs)})


async def staff_find_worker(request: web.Request) -> web.Response:
    """Найти исполнителя по @username или ID, чтобы написать ему: его задания у этого сотрудника и свои активные."""
    session, user = request["session"], request["user"]
    target = await S.find_user(session, str(request.query.get("q", "")))
    if not target:
        raise ApiError("user_not_found", 404)
    if target.id == user.id:
        raise ApiError("self", 400)
    own = None if request["is_admin"] else user.id
    touched = set((await session.execute(select(Submission.task_id).where(Submission.user_id == target.id))).scalars())
    touched |= set((await session.execute(select(S.Message.task_id).where(S.Message.worker_id == target.id))).scalars())
    tasks = []
    for t in (await session.execute(select(Task).where(Task.id.in_(touched or {0})))).scalars():
        if own is not None and t.created_by != own:
            continue
        sub = (await session.execute(select(Submission).where(Submission.user_id == target.id, Submission.task_id == t.id)
                                     .order_by(Submission.id.desc()).limit(1))).scalars().first()
        tasks.append({"id": t.id, "title": t.title, "status": sub.status if sub else None,
                      "date": iso((sub.submitted_at or sub.started_at) if sub else None) if sub else None})
    tasks.sort(key=lambda x: x["date"] or "", reverse=True)
    q = select(Task).where(Task.status == "active").order_by(Task.id.desc()).limit(30)
    q = q.where(view_cond_for(request))
    active = [{"id": t.id, "title": t.title} for t in (await session.execute(q)).scalars() if t.id not in touched]
    return web.json_response({"user": {"id": target.id, "name": target.full_name or "Без имени", "username": target.username,
                                       "role": target.role, "banned": target.is_banned, "city": target.city},
                              "tasks": tasks[:20], "active": active, "can_direct": request["is_admin"]})


def view_cond_for(request):
    """Задания, от имени которых сотрудник пишет: менеджер — свои, админ — свои (не менеджерские)."""
    return S.view_cond(S.review_scope(request["user"], settings.admin_ids))


HOLD_NAMES = {"holding": "ждём срок", "confirm": "ждём свежий скрин", "check": "проверь", "ok": "на месте", "failed": "удалён"}


async def hold_json(session, s: Submission, staff: bool) -> dict:
    task = await session.get(Task, s.task_id)
    out = {"id": s.id, "task": {"id": task.id, "title": task.title, "category": task.category} if task else None,
           "reward": money(s.reward), "status": s.hold_status, "status_name": HOLD_NAMES.get(s.hold_status, s.hold_status),
           "until": iso(s.hold_until) if s.hold_until else None, "photo": photo_url(s.hold_photo_id), "note": s.hold_note or ""}
    if staff:
        worker = await session.get(User, s.user_id)
        steps = await S.submission_steps(session, s.id)
        out.update({
            "worker": {"id": worker.id, "name": worker.full_name or "Исполнитель", "username": worker.username} if worker else None,
            "auto": s.hold_auto, "link": await RC.review_link(session, s), "reviewed_at": iso(s.reviewed_at),
            "proof_photos": [st.id for st in steps if st.proof_file_id], "owner": await owner_json(session, task) if task else None})
    return out


async def my_holds(request: web.Request) -> web.Response:
    """Исполнитель: деньги, которые ждут проверки, что отзыв на месте."""
    session, user = request["session"], request["user"]
    return web.json_response({"holds": [await hold_json(session, s, False) for s in await S.holds_of(session, user.id)],
                              "held": money(await S.held_amount(session, user.id))})


async def hold_confirm(request: web.Request) -> web.Response:
    """Исполнитель прислал свежий скрин, что отзыв на месте."""
    session, user = request["session"], request["user"]
    sub = await session.get(Submission, int(request.match_info["sub_id"]))
    if not sub or sub.user_id != user.id or sub.hold_status not in ("confirm", "holding"):
        raise ApiError("not_found", 404)
    data, raw = await read_post(request)
    if not raw:
        raise ApiError("photo_required", 400)
    photo_id = await save_photo(session, raw, user.id)
    await S.hold_confirm(session, sub, photo_id, str(data.get("text", "")))
    await session.commit()
    await notify.hold_check(request.app[BOT], session, sub)
    return web.json_response({"ok": True})


async def staff_holds(request: web.Request) -> web.Response:
    """Удержания: «проверь» — исполнитель прислал скрин или промолчал; all — все открытые."""
    session = request["session"]
    st = ("check",) if request.query.get("status", "check") == "check" else S.HOLD_OPEN
    q = S._owned(select(Submission).where(Submission.status == "approved", Submission.hold_status.in_(st)), view_of(request))
    subs = (await session.execute(q.order_by(Submission.hold_until).limit(100))).scalars().all()
    return web.json_response({"holds": [await hold_json(session, s, True) for s in subs]})


async def staff_hold_action(request: web.Request) -> web.Response:
    session, user = request["session"], request["user"]
    sub = await session.get(Submission, int(request.match_info["sub_id"]))
    if not sub or not S.can_manage_task(user, await session.get(Task, sub.task_id), settings.admin_ids):
        raise ApiError("forbidden", 403)
    ok = request.match_info["action"] == "ok"
    sub = await S.hold_resolve(session, sub.id, ok, user.id)
    if not sub:
        raise ApiError("already_processed", 409)
    await session.commit()
    await notify.hold_result(request.app[BOT], session, request.app[SM], sub)
    return web.json_response({"ok": True, "status": sub.hold_status})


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


# ------------------------------------------------------------------ поддержка


async def ticket_json(session, t: Ticket, with_messages: bool = False) -> dict:
    author = await session.get(User, t.user_id)
    target = await session.get(User, t.target_user_id) if t.target_user_id else None
    task = await session.get(Task, t.task_id) if t.task_id else None
    out = {
        "id": t.id, "category": t.category, "category_name": S.TICKET_CATEGORIES.get(t.category, t.category),
        "status": t.status, "text": t.text, "date": iso(t.created_at),
        "author": {"id": author.id, **person(author, "Пользователь")} if author else None,
        "target": {"id": target.id, **person(target, "")} if target else None,
        "task": {"id": task.id, "title": task.title} if task else None,
    }
    if with_messages:
        out["messages"] = [{"text": m.text, "photo": photo_url(m.photo_id), "from_admin": m.from_admin, "date": iso(m.created_at)}
                           for m in await S.ticket_messages(session, t.id)]
    return out


async def support_list(request: web.Request) -> web.Response:
    session, user = request["session"], request["user"]
    rows = (await session.execute(select(Ticket).where(Ticket.user_id == user.id).order_by(Ticket.id.desc()).limit(30))).scalars().all()
    # задания, по которым можно пожаловаться: где человек был исполнителем
    tasks = (await session.execute(
        select(Task.id, Task.title).join(Submission, Submission.task_id == Task.id)
        .where(Submission.user_id == user.id).group_by(Task.id, Task.title).order_by(func.max(Submission.id).desc()).limit(20)
    )).all()
    return web.json_response({
        "tickets": [await ticket_json(session, t, with_messages=True) for t in rows],
        "categories": S.TICKET_CATEGORIES,
        "tasks": [{"id": i, "title": t} for i, t in tasks],
    })


async def support_create(request: web.Request) -> web.Response:
    session, user = request["session"], request["user"]
    data, raw = await read_post(request)
    text = str(data.get("text", "")).strip()
    if len(text) < 5:
        raise ApiError("short_text", 400)
    task_id = int(data["task_id"]) if str(data.get("task_id", "")).isdigit() else None
    target = int(data["target_user_id"]) if str(data.get("target_user_id", "")).isdigit() else None
    photo_id = await save_photo(session, raw, user.id)
    t = await S.open_ticket(session, user.id, text, str(data.get("category", "question")), task_id, target, photo_id=photo_id)
    await session.commit()
    await notify.new_ticket(request.app[BOT], session, t, user, photo_id=photo_id)
    return web.json_response({"ticket": await ticket_json(session, t, with_messages=True)})


async def support_reply_user(request: web.Request) -> web.Response:
    session, user = request["session"], request["user"]
    t = await session.get(Ticket, int(request.match_info["ticket_id"]))
    if not t or t.user_id != user.id:
        raise ApiError("not_found", 404)
    data, raw = await read_post(request)
    text = str(data.get("text", "")).strip()
    if not text and not raw:
        raise ApiError("empty", 400)
    photo_id = await save_photo(session, raw, user.id)
    await S.ticket_add(session, t, user.id, text, from_admin=False, photo_id=photo_id)
    await session.commit()
    await notify.new_ticket(request.app[BOT], session, t, user, followup=text or "📷 Фото", photo_id=photo_id)
    return web.json_response({"ok": True})


# ---------------------------------------------------------------- свои иконки заданий
ICON_SIZE = 160
ICON_MAX_UPLOAD = 5 * 1024 * 1024


def icon_url(icon_id: int | None) -> str | None:
    return f"/icons/{icon_id}.webp" if icon_id else None


def make_icon(raw: bytes) -> bytes:
    """Пересобираем картинку сами: квадрат по центру, 160×160, WebP. Наружу уходит только то, что нарисовал Pillow."""
    from PIL import Image, ImageOps
    try:
        with Image.open(io.BytesIO(raw)) as im:
            if im.format not in ("PNG", "JPEG", "WEBP", "GIF"):
                raise ApiError("bad_image", 400)
            im.seek(0)
            im = ImageOps.exif_transpose(im).convert("RGBA")
            im = ImageOps.fit(im, (ICON_SIZE, ICON_SIZE), Image.LANCZOS)
            out = io.BytesIO()
            im.save(out, "WEBP", quality=88, method=6)
            return out.getvalue()
    except ApiError:
        raise
    except Exception:  # noqa: BLE001 — битый или не картинка
        raise ApiError("bad_image", 400)


async def staff_icon_upload(request: web.Request) -> web.Response:
    if not request["is_staff"]:
        raise ApiError("forbidden", 403)
    form = await request.post()
    f = form.get("file")
    if not isinstance(f, web.FileField):
        raise ApiError("bad_image", 400)
    raw = f.file.read(ICON_MAX_UPLOAD + 1)
    if len(raw) > ICON_MAX_UPLOAD:
        raise ApiError("too_big", 413)
    data = await asyncio.to_thread(make_icon, raw)
    sha = hashlib.sha256(data).hexdigest()
    session = request["session"]
    icon = (await session.execute(select(Icon).where(Icon.sha == sha))).scalars().first()
    if icon is None:  # та же картинка второй раз — не дублируем
        icon = Icon(data=data, sha=sha, owner_id=request["user"].id)
        session.add(icon)
        await session.flush()
    return web.json_response({"id": icon.id, "url": icon_url(icon.id)})


async def staff_icons(request: web.Request) -> web.Response:
    """Недавно загруженные иконки — выбрать повторно. Менеджер видит свои, админ — все."""
    if not request["is_staff"]:
        raise ApiError("forbidden", 403)
    q = select(Icon.id).order_by(Icon.id.desc()).limit(40)
    if not request["is_admin"]:
        q = q.where(Icon.owner_id == request["user"].id)
    ids = (await request["session"].execute(q)).scalars().all()
    return web.json_response({"icons": [{"id": i, "url": icon_url(i)} for i in ids]})


async def icon_file(request: web.Request) -> web.Response:
    """Картинка иконки — без авторизации (её грузит <img>), кэш навсегда: содержимое по id не меняется."""
    try:
        icon_id = int(request.match_info["icon_id"])
    except ValueError:
        raise web.HTTPNotFound()
    async with request.app[SM]() as session:
        icon = await session.get(Icon, icon_id)
    if icon is None:
        raise web.HTTPNotFound()
    return web.Response(body=icon.data, content_type="image/webp", headers={
        "Cache-Control": "public, max-age=31536000, immutable", "X-Content-Type-Options": "nosniff"})


def require_admin(request):
    if not request["is_admin"]:
        raise ApiError("forbidden", 403)


ANNOUNCING = web.AppKey("announcing", dict)


def _scope(data: dict) -> tuple[str, list[str]]:
    scope = data.get("scope") or "new"
    if scope not in S.ANNOUNCE_SCOPES:
        raise ApiError("bad_field", 400, field="scope")
    titles = [str(t)[:128] for t in (data.get("titles") or [])][:200] if scope == "pick" else []
    return scope, titles


async def announce_info(request: web.Request, scope: str = "new", titles: list[str] | None = None) -> dict:
    session = request["session"]
    batch = await S.new_tasks_for_users(session, respect_gap=False, scope=scope, titles=titles)
    tasks = {t.id: t for _, ts in batch for t in ts}
    titles = list(dict.fromkeys(t.title for t in sorted(tasks.values(), key=lambda t: t.published_at, reverse=True)))
    last = (await S.get_setting(session, "new_tasks_last")).split("|")
    return {
        "mode": await S.new_tasks_mode(session), "scope": scope,
        "users": len(batch), "tasks": len(titles), "titles": titles[:5],
        "gap_hours": float(await S.get_num(session, "new_tasks_gap_hours")),
        "hours": [int(await S.get_num(session, "new_tasks_from")), int(await S.get_num(session, "new_tasks_to"))],
        "last": {"at": last[0] + "Z" if last[0] and not last[0].endswith("Z") else last[0] or None,
                 "sent": int(last[1]) if len(last) > 1 else 0, "how": last[2] if len(last) > 2 else ""} if last[0] else None,
        "running": request.app[ANNOUNCING].get("running", False),
    }


async def staff_announce(request: web.Request) -> web.Response:
    """Оповещения о новых заданиях: режим и что уйдёт, если разослать сейчас (только админ)."""
    require_admin(request)
    return web.json_response(await announce_info(request))


async def staff_announce_preview(request: web.Request) -> web.Response:
    """Что уйдёт при выбранном охвате: только новые / все доступные / выбранные задания."""
    require_admin(request)
    scope, titles = _scope(await body(request))
    return web.json_response(await announce_info(request, scope, titles))


async def staff_announce_mode(request: web.Request) -> web.Response:
    require_admin(request)
    mode = (await body(request)).get("mode")
    if mode not in (0, 1, 2):
        raise ApiError("bad_field", 400, field="mode")
    await S.set_setting(request["session"], "new_tasks_notify", str(mode))
    return web.json_response(await announce_info(request))


async def staff_announce_send(request: web.Request) -> web.Response:
    """Разослать сейчас — вручную, без паузы между оповещениями и в любое время. Отправка идёт в фоне."""
    require_admin(request)
    state = request.app[ANNOUNCING]
    if state.get("running"):
        raise ApiError("announce_running", 409)
    scope, titles = _scope(await body(request))
    info = await announce_info(request, scope, titles)
    if not info["users"]:
        raise ApiError("announce_empty", 409)
    bot, sm = request.app[BOT], request.app[SM]

    async def run() -> None:
        try:
            await notify.announce_new_tasks(bot, sm, manual=True, scope=scope, titles=titles)
        except Exception:  # noqa: BLE001
            log.exception("manual announce failed")
        finally:
            state["running"] = False

    state["running"] = True
    state["task"] = asyncio.create_task(run())  # держим ссылку, чтобы задачу не собрал сборщик мусора
    return web.json_response({"ok": True, "users": info["users"]})


def cooldown_json(r: CooldownRule) -> dict:
    return {"id": r.id, "title": r.title, "categories": S.rule_categories(r), "titles": S.rule_titles(r),
            "hours": r.hours, "mode": r.mode,
            "text": r.text, "active": r.active}


async def staff_cooldowns(request: web.Request) -> web.Response:
    """Правила кулдауна и все известные категории (из заданий и шаблонов), чтобы выбирать, а не вписывать."""
    require_admin(request)
    session = request["session"]
    # сфера → названия заданий в ней (одинаковые названия — одной строкой), чтобы выбрать точечно
    catalog: dict[str, dict[str, str]] = {}
    for cat, title in (await session.execute(select(Task.category, Task.title))).all():
        if cat:
            catalog.setdefault(cat, {}).setdefault(S.title_key(title), " ".join(title.split()))
    for t in await S.list_templates(session, request["user"], settings.admin_ids):
        d = t.get("data") or {}
        if d.get("category"):
            bucket = catalog.setdefault(d["category"], {})
            if d.get("title"):
                bucket.setdefault(S.title_key(d["title"]), " ".join(str(d["title"]).split()))
    rules = await S.cooldown_rules(session, active_only=False)
    return web.json_response({
        "rules": [cooldown_json(r) for r in rules], "categories": sorted(catalog),
        "catalog": {c: sorted(v.values(), key=str.lower) for c, v in sorted(catalog.items())},
        "default_text": S.COOLDOWN_TEXT, "general": await cd_general_json(session),
        "link_once": sorted(await S.link_once_categories(session))})


async def staff_link_once(request: web.Request) -> web.Response:
    """Сферы, где одну ссылку человек делает один раз: снова та же ссылка — бот отдаёт задание другого менеджера."""
    require_admin(request)
    session, data = request["session"], await body(request)
    cats = data.get("categories") or []
    if not isinstance(cats, list):
        raise ApiError("bad_field", 400, field="categories")
    clean = sorted({str(c).strip()[:64] for c in cats if str(c).strip()})
    await S.set_setting(session, "link_once_categories", json.dumps(clean, ensure_ascii=False))
    session.info.pop("link_once", None)
    return web.json_response({"link_once": clean})


async def staff_cooldown_general(request: web.Request) -> web.Response:
    """Общая отлёжка — для всех заданий, где менеджер не задал свою."""
    require_admin(request)
    session, data = request["session"], await body(request)
    try:
        hours = int(data.get("hours") or 0)
    except (TypeError, ValueError):
        raise ApiError("bad_hours")
    if not 0 <= hours <= S.CD_HOURS_MAX:
        raise ApiError("bad_hours")
    scope = data.get("scope") if data.get("scope") in S.CD_SCOPES else "title"
    await S.set_setting(session, "cd_default_hours", str(hours))
    await S.set_setting(session, "cd_default_scope", scope)
    return web.json_response({"general": await cd_general_json(session)})


async def staff_cooldown_save(request: web.Request) -> web.Response:
    require_admin(request)
    session, data = request["session"], await body(request)
    cats = []
    for c in data.get("categories") or []:
        c = " ".join(str(c).split())[:64]
        if c and c not in cats:
            cats.append(c)
    titles = []
    for t in data.get("titles") or []:
        t = " ".join(str(t).split())[:128]
        if t and S.title_key(t) not in {S.title_key(x) for x in titles}:
            titles.append(t)
    if not cats and not titles:
        raise ApiError("no_categories")
    try:
        hours = int(data.get("hours") or 0)
    except (TypeError, ValueError):
        hours = 0
    if not 1 <= hours <= 24 * 60:
        raise ApiError("bad_hours")
    rid = data.get("id")
    rule = await session.get(CooldownRule, int(rid)) if rid else CooldownRule()
    if rule is None:
        raise ApiError("not_found", 404)
    rule.title = str(data.get("title") or "").strip()[:64]
    rule.categories = json.dumps(cats, ensure_ascii=False)
    rule.titles = json.dumps(titles, ensure_ascii=False)
    rule.hours = hours
    rule.mode = "block" if data.get("mode") == "block" else "warn"
    rule.text = str(data.get("text") or "").strip()[:500]
    rule.active = bool(data.get("active", True))
    session.add(rule)
    await session.flush()
    return web.json_response({"rule": cooldown_json(rule)})


async def staff_cooldown_delete(request: web.Request) -> web.Response:
    require_admin(request)
    session = request["session"]
    rule = await session.get(CooldownRule, int(request.match_info["rule_id"]))
    if rule:
        await session.delete(rule)
    return web.json_response({"ok": True})


async def staff_support(request: web.Request) -> web.Response:
    require_admin(request)
    session = request["session"]
    status = request.query.get("status", "open")
    q = select(Ticket)
    if status in ("open", "answered", "closed"):
        q = q.where(Ticket.status == status)
    rows = (await session.execute(q.order_by(Ticket.id.desc()).limit(50))).scalars().all()
    return web.json_response({"tickets": [await ticket_json(session, t, with_messages=True) for t in rows]})


async def staff_support_reply(request: web.Request) -> web.Response:
    require_admin(request)
    session, user = request["session"], request["user"]
    t = await session.get(Ticket, int(request.match_info["ticket_id"]))
    if not t:
        raise ApiError("not_found", 404)
    data, raw = await read_post(request)
    if data.get("close"):
        t.status = "closed"
        return web.json_response({"ok": True})
    text = str(data.get("text", "")).strip()
    if not text and not raw:
        raise ApiError("empty", 400)
    photo_id = await save_photo(session, raw, user.id)
    await S.ticket_add(session, t, user.id, text, from_admin=True, photo_id=photo_id)
    await session.commit()
    await notify.ticket_answer(request.app[BOT], request.app[SM], t, text or "📷 Фото")
    return web.json_response({"ok": True})


# ------------------------------------------------------------------ шаблоны


async def staff_templates(request: web.Request) -> web.Response:
    return web.json_response({"templates": await S.list_templates(request["session"], request["user"], settings.admin_ids)})


async def staff_template_save(request: web.Request) -> web.Response:
    data = await body(request)
    name = str(data.get("name", "")).strip()
    if not name:
        raise ApiError("bad_field", 400, field="name")
    tpl = data.get("data") or {}
    if not isinstance(tpl, dict):
        raise ApiError("bad_field", 400, field="data")
    if str(data.get("id", "")).isdigit():  # правка своего шаблона (общий — только админ)
        t = await S.update_template(request["session"], int(data["id"]), request["user"].id, request["is_admin"], name, tpl)
        if not t:
            raise ApiError("forbidden", 403)
        return web.json_response({"ok": True, "id": t.id})
    owner = None if (request["is_admin"] and data.get("shared")) else request["user"].id
    t = await S.save_template(request["session"], owner, name, tpl)
    return web.json_response({"ok": True, "id": t.id})


async def staff_template_share(request: web.Request) -> web.Response:
    require_admin(request)
    data = await body(request)
    t = await S.share_template(request["session"], int(request.match_info["tpl_id"]), request["user"].id, bool(data.get("shared")))
    if not t:
        raise ApiError("forbidden", 403)
    return web.json_response({"ok": True, "shared": t.owner_id is None})


async def staff_template_delete(request: web.Request) -> web.Response:
    from .db import TaskTemplate

    session = request["session"]
    t = await session.get(TaskTemplate, int(request.match_info["tpl_id"]))
    if not t or not (t.owner_id == request["user"].id or (t.owner_id is None and request["is_admin"])):
        raise ApiError("forbidden", 403)
    await session.delete(t)
    return web.json_response({"ok": True})


# ------------------------------------------------------------------ админка: пользователи, выводы, настройки


async def admin_user_json(session, u: User) -> dict:
    st = await S.user_stats(session, u.id)
    return {
        "id": u.id, "name": u.full_name, "username": u.username, "role": u.role, "gender": u.gender,
        "balance": money(u.balance), "is_banned": u.is_banned, "bot_blocked": u.bot_blocked,
        "created_at": iso(u.created_at), "last_active_at": iso(u.last_active_at), "details": u.payout_details or "",
        "approved": st["approved"], "rejected": st["rejected"], "pending": st["pending"],
        "earned": money(st["earned_tasks"]), "withdrawn": money(st["withdrawn"]),
        "ref_l1": st["ref_l1"], "complaints": await S.complaints_count(session, u.id),
        "is_root_admin": u.id in settings.admin_ids,
        "take_block_until": iso(u.take_block_until) if u.take_block_until and u.take_block_until > S.utcnow() else None,
    }


async def staff_users(request: web.Request) -> web.Response:
    require_admin(request)
    session = request["session"]
    q = request.query.get("q", "").strip()
    if q:
        u = await S.find_user(session, q)
        users = [u] if u else []
        if not users and not q.lstrip("@-").isdigit():
            like = f"%{q.lstrip('@')}%"
            users = list((await session.execute(
                select(User).where(User.full_name.ilike(like) | User.username.ilike(like)).limit(20))).scalars())
    else:
        users = list((await session.execute(select(User).order_by(User.created_at.desc()).limit(20))).scalars())
    return web.json_response({"users": [await admin_user_json(session, u) for u in users]})


async def staff_user_action(request: web.Request) -> web.Response:
    require_admin(request)
    session = request["session"]
    target = await session.get(User, int(request.match_info["user_id"]))
    if not target:
        raise ApiError("user_not_found", 404)
    action = request.match_info["action"]
    data = await body(request)
    if action == "balance":
        amount = S.parse_money(str(data.get("amount", "")))
        if amount is None or amount == 0:
            raise ApiError("bad_amount", 400)
        comment = str(data.get("comment") or "Корректировка администратором")[:200]
        await S.change_balance(session, target.id, amount, "admin_adjust", comment)
        await session.commit()
        verb = "Начислено" if amount > 0 else "Списано"
        await send_safe_bot(request, target.id, f"💰 {verb} {S.fmt_money(abs(amount))}: {h(comment)}")
    elif action == "ban":
        if target.id in settings.admin_ids:
            raise ApiError("bad_role", 400)
        target.is_banned = bool(data.get("banned"))
    elif action == "unblock":
        # «сейчас», а не None: прошлые отказы больше не считаются, счёт начинается заново
        target.take_block_until = S.utcnow()
    elif action == "role":
        role = data.get("role")
        if role not in ("manager", "user") or target.role == "admin" or target.id in settings.admin_ids:
            raise ApiError("bad_role", 400)
        target.role = role
        await session.commit()
        if role == "manager":
            await send_safe_bot(request, target.id, "🛠 Вам выдали роль менеджера. В приложении появилась вкладка «Панель».")
    elif action == "message":
        text = str(data.get("text", "")).strip()
        if not text:
            raise ApiError("empty", 400)
        await send_safe_bot(request, target.id, f"✉️ <b>Сообщение от администрации</b>\n\n{h(text)}")
    else:
        raise ApiError("bad_action", 400)
    await session.flush()
    return web.json_response({"user": await admin_user_json(session, target)})


async def send_safe_bot(request, chat_id: int, text: str, reply_markup=None) -> None:
    from .utils import send_safe

    await send_safe(request.app[BOT], chat_id, text, reply_markup=reply_markup, sessionmaker=request.app[SM])


async def staff_withdrawals(request: web.Request) -> web.Response:
    require_admin(request)
    session = request["session"]
    status = request.query.get("status", "pending")
    rows = (await session.execute(
        select(Withdrawal).where(Withdrawal.status == status).order_by(Withdrawal.id.desc()).limit(50))).scalars().all()
    out = []
    flags = await F.withdrawal_flags(session, list(rows)) if status == "pending" else {}
    crypto_rate = await _crypto_rate() if status == "pending" and any(w.method == "crypto" for w in rows) else None
    for w in rows:
        u = await session.get(User, w.user_id)
        est = None
        if w.method == "crypto" and w.status == "pending" and crypto_rate:
            est = float(CP.to_coins(Decimal(w.amount), Decimal(str(crypto_rate))))
        out.append({"id": w.id, "amount": money(w.amount), "details": w.details, "method": w.method,
                    "method_name": S.PAYOUT_METHODS.get(w.method, w.method), "status": w.status, "date": iso(w.created_at),
                    "payout_asset": w.payout_asset, "payout_amount": float(w.payout_amount) if w.payout_amount is not None else est,
                    "payout_ref": w.payout_ref, "crypto_ready": w.method == "crypto" and CP.enabled(),
                    "user": {"id": u.id, **person(u, "")} if u else None, "flags": flags.get(w.id, []),
                    "parts": [await part_json(session, p) for p in await S.withdrawal_parts(session, w.id)]})
    out_balance = None
    if status == "pending" and CP.enabled() and any(w.method == "crypto" for w in rows):
        try:
            out_balance = float(await CP.balance(S.CRYPTO_ASSET))
        except Exception:  # noqa: BLE001 — баланс не критичен для списка
            out_balance = None
    return web.json_response({"withdrawals": out, "crypto_balance": out_balance, "crypto_asset": S.CRYPTO_ASSET})


PART_STATUS = {"pending": "ждёт выплаты", "paid": "выплачено", "owed": "выплатил админ — долг менеджера",
               "settled": "менеджер вернул", "canceled": "отменено"}


async def part_json(session, p) -> dict:
    payer = await session.get(User, p.payer_id) if p.payer_id else None
    return {"id": p.id, "payer": {"id": payer.id, "name": payer.full_name or "Менеджер", "username": payer.username} if payer else None,
            "amount": money(p.amount), "status": p.status, "status_name": PART_STATUS.get(p.status, p.status),
            "due": iso(p.due_at) if p.due_at else None, "late": bool(p.due_at and p.status == "pending" and p.due_at < S.utcnow()),
            "paid_at": iso(p.paid_at) if p.paid_at else None}


async def staff_payouts(request: web.Request) -> web.Response:
    """Менеджер: кому перевести за свои задания и сколько вернуть админу. Админ: долги менеджеров и просрочки."""
    session, user = request["session"], request["user"]

    async def row(p, w):
        u = await session.get(User, w.user_id)
        return {**await part_json(session, p), "withdrawal": {"id": w.id, "amount": money(w.amount), "method": w.method,
                "method_name": S.PAYOUT_METHODS.get(w.method, w.method), "details": w.details, "date": iso(w.created_at)},
                "worker": {"id": u.id, "name": u.full_name or "Исполнитель", "username": u.username} if u else None}

    if not request["is_admin"]:
        d = await S.manager_payouts(session, user.id)
        return web.json_response({
            "to_pay": [await row(p, w) for p, w in d["to_pay"]], "owed": [await row(p, w) for p, w in d["owed"]],
            "done": [await row(p, w) for p, w in d["done"]],
            "days": float(await S.get_num(session, "manager_payout_days")),
            "admin_contact": await S.admin_contact(session, settings.admin_ids)})
    rows = (await session.execute(
        select(S.PayoutPart, Withdrawal).join(Withdrawal, Withdrawal.id == S.PayoutPart.withdrawal_id)
        .where(S.PayoutPart.payer_id.is_not(None), S.PayoutPart.status.in_(("owed", "pending")), Withdrawal.status.in_(("pending", "paid")))
        .order_by(S.PayoutPart.id))).all()
    debts: dict[int, dict] = {}
    waiting = []
    for p, w in rows:
        if p.status == "owed":
            m = await session.get(User, p.payer_id)
            d = debts.setdefault(p.payer_id, {"manager": {"id": p.payer_id, "name": (m.full_name if m else "") or "Менеджер",
                                                          "username": m.username if m else None}, "total": 0.0, "parts": []})
            d["total"] = round(d["total"] + money(p.amount), 2)
            d["parts"].append(await row(p, w))
        elif w.status == "pending":
            waiting.append(await row(p, w))
    return web.json_response({"debts": sorted(debts.values(), key=lambda x: -x["total"]), "waiting": waiting})


async def staff_payout_paid(request: web.Request) -> web.Response:
    session, user = request["session"], request["user"]
    part, w, done, err = await S.pay_part(session, int(request.match_info["part_id"]), user, request["is_admin"])
    if err:
        raise ApiError(err, {"forbidden": 403, "not_found": 404}.get(err, 409))
    await session.commit()
    await notify.part_paid(request.app[BOT], session, request.app[SM], part, w, done)
    return web.json_response({"ok": True, "status": part.status, "done": done})


async def staff_payout_settle(request: web.Request) -> web.Response:
    """Админ получил от менеджера деньги, которые выплатил за него."""
    require_admin(request)
    session, data = request["session"], await body(request)
    ids = [int(x) for x in data.get("ids", []) if str(x).isdigit()]
    if data.get("manager") and str(data["manager"]).isdigit():
        ids += list((await session.execute(select(S.PayoutPart.id).where(
            S.PayoutPart.payer_id == int(data["manager"]), S.PayoutPart.status == "owed"))).scalars())
    parts = await S.settle_parts(session, ids)
    return web.json_response({"ok": True, "settled": len(parts), "amount": money(sum((Decimal(p.amount) for p in parts), Decimal(0)))})


TX_NAMES = {"task_reward": "Задание", "ref_l1": "Реферальные, 1 уровень", "ref_l2": "Реферальные, 2 уровень",
            "bonus": "Бонус за попытку", "welcome": "Приветственный бонус", "admin_adjust": "Корректировка админом",
            "withdraw": "Вывод", "withdraw_refund": "Возврат вывода", "hold_fail": "Отзыв удалён — оплата списана",
            "contest": "Приз конкурса рефералов"}


async def staff_withdrawal_dossier(request: web.Request) -> web.Response:
    """Досье по заявке на вывод: откуда у исполнителя деньги — за какие задания, когда, у кого, бонусы, рефералка.
    Менеджер, который платит часть, видит только свои задания."""
    session, user = request["session"], request["user"]
    w = await session.get(Withdrawal, int(request.match_info["w_id"]))
    if not w:
        raise ApiError("not_found", 404)
    parts = await S.withdrawal_parts(session, w.id)
    only = None
    if not request["is_admin"]:
        if not any(p.payer_id == user.id for p in parts):
            raise ApiError("forbidden", 403)
        only = user.id
    worker = await session.get(User, w.user_id)
    txs = (await session.execute(select(Transaction).where(Transaction.user_id == w.user_id)
                                 .order_by(Transaction.id.desc()).limit(400))).scalars().all()
    users: dict[int, User | None] = {}

    async def u_of(uid):
        if uid not in users:
            users[uid] = await session.get(User, uid) if uid else None
        return users[uid]

    items, by_source = [], {}
    for t in txs:
        sub = await session.get(Submission, t.submission_id) if t.submission_id else None
        task = await session.get(Task, sub.task_id) if sub else None
        owner = await u_of(task.created_by) if task else None
        is_mgr = bool(owner and owner.role == "manager")
        if only is not None and not (t.kind == "task_reward" and task and task.created_by == only):
            continue
        it = {"id": t.id, "kind": t.kind, "kind_name": TX_NAMES.get(t.kind, t.kind), "amount": money(t.amount),
              "comment": t.comment, "date": iso(t.created_at)}
        if task and t.kind in ("task_reward", "bonus"):
            reviewer = await u_of(sub.reviewer_id) if sub.reviewer_id else None
            it["task"] = {"id": task.id, "title": task.title, "category": task.category, "city": task.city,
                          "manager": (owner.full_name or "Менеджер") if is_mgr else None}
            it["submission"] = {"id": sub.id, "started": iso(sub.started_at), "submitted": iso(sub.submitted_at) if sub.submitted_at else None,
                                "reviewed": iso(sub.reviewed_at) if sub.reviewed_at else None,
                                "reviewer": (reviewer.full_name if reviewer else "авто") if sub.reviewed_at else None,
                                "revisions": sub.revisions, "rating": sub.worker_rating}
        if t.kind in ("ref_l1", "ref_l2") and sub:
            friend = await u_of(sub.user_id)
            it["friend"] = {"id": friend.id, "name": friend.full_name or "—"} if friend else None
        items.append(it)
        if t.amount > 0 and t.kind not in ("withdraw_refund",):
            key = (f"m{owner.id}", f"Задания менеджера {owner.full_name or ''}".strip()) if t.kind == "task_reward" and is_mgr else \
                ("admin", "Твои задания") if t.kind == "task_reward" else \
                ("refs", "Реферальные") if t.kind in ("ref_l1", "ref_l2") else ("bonus", "Бонусы и корректировки")
            b = by_source.setdefault(key[0], {"name": key[1], "amount": 0.0, "count": 0})
            b["amount"] = round(b["amount"] + money(t.amount), 2)
            b["count"] += 1
    prev = (await session.execute(select(func.count(Withdrawal.id), func.coalesce(func.sum(Withdrawal.amount), 0)).where(
        Withdrawal.user_id == w.user_id, Withdrawal.status == "paid", Withdrawal.id != w.id))).one()
    flags = (await F.withdrawal_flags(session, [w])).get(w.id, []) if only is None else []
    return web.json_response({
        "withdrawal": {"id": w.id, "amount": money(w.amount), "method": w.method, "method_name": S.PAYOUT_METHODS.get(w.method, w.method),
                       "details": w.details, "status": w.status, "date": iso(w.created_at),
                       "parts": [await part_json(session, p) for p in parts]},
        "worker": {"id": worker.id, "name": worker.full_name or "Исполнитель", "username": worker.username, "city": worker.city,
                   "created_at": iso(worker.created_at), "balance": money(worker.balance), "banned": worker.is_banned,
                   "referrer": {"id": r.id, "name": r.full_name or "—"} if (r := await u_of(worker.referrer_id)) else None},
        "sources": sorted(by_source.values(), key=lambda x: -x["amount"]),
        "paid_before": {"count": prev[0], "amount": money(prev[1])},
        "flags": flags, "only_mine": only is not None, "items": items})


async def _crypto_rate() -> float | None:
    """Курс USDT в рублях от CryptoBot (кэш 10 минут); None — CryptoBot не подключён или недоступен."""
    if not CP.enabled():
        return None
    try:
        return float(await CP.rate(S.CRYPTO_ASSET, "RUB"))
    except CP.CryptoPayError as e:
        if e.code != "RATE_UNAVAILABLE":  # повторную неудачу из кэша не пишем, чтобы не засорять лог
            log.warning("CryptoBot rate unavailable: %s", e.code)
        return None
    except Exception as e:  # noqa: BLE001
        log.warning("CryptoBot rate unavailable: %s", type(e).__name__)
        return None


CRYPTO_ERRORS = {
    "USER": "Исполнитель ещё не открывал @CryptoBot. Мы попросили его открыть бота, после этого повтори выплату",
    "NOT_ENOUGH": "На балансе приложения в CryptoBot не хватает монет. Пополни баланс и повтори",
    "INSUFFICIENT": "На балансе приложения в CryptoBot не хватает монет. Пополни баланс и повтори",
    "TRANSFER": "В приложении CryptoBot выключены переводы: Crypto Pay → My Apps → Security → Transfers → Enable",
    "AMOUNT": "Сумма меньше минимальной для перевода в CryptoBot (около 1 $)",
    "TOKEN": "Неверный CRYPTO_PAY_TOKEN в .env",
    "RATE": "CryptoBot сейчас не отдаёт курс, попробуй через пару минут",
}


async def staff_withdrawal_cryptopay(request: web.Request) -> web.Response:
    """Выплатить заявку через CryptoBot: перевод USDT на Telegram ID по текущему курсу. Повтор безопасен (spend_id)."""
    require_admin(request)
    session, admin = request["session"], request["user"]
    if not CP.enabled():
        raise ApiError("crypto_off", 400)
    w = (await session.execute(
        select(Withdrawal).where(Withdrawal.id == int(request.match_info["w_id"])).with_for_update())).scalar_one_or_none()
    if not w or w.status != "pending" or w.method != "crypto":
        raise ApiError("already_processed", 409)
    try:
        coins = CP.to_coins(Decimal(w.amount), await CP.rate(S.CRYPTO_ASSET, "RUB"))
        res = await CP.transfer(w.user_id, S.CRYPTO_ASSET, coins, f"taskbot-wd-{w.id}",
                                f"Вывод с баланса: {S.fmt_money(w.amount)}")
    except CP.CryptoPayError as e:
        hint = next((v for k, v in CRYPTO_ERRORS.items() if k in e.code.upper()), "")
        if "USER" in e.code.upper():
            await send_safe_bot(request, w.user_id, T.CRYPTO_START_BOT)
        raise ApiError("crypto_failed", 502, reason=e.code, hint=hint)
    except Exception as e:  # noqa: BLE001 — сеть, таймаут: заявка остаётся в ожидании
        log.exception("CryptoBot transfer failed")
        raise ApiError("crypto_failed", 502, reason=type(e).__name__, hint="CryptoBot не ответил, попробуй ещё раз")
    await S.process_withdrawal(session, w.id, admin.id, True, payout_amount=coins,
                               payout_ref=str(res.get("transfer_id", "")) if isinstance(res, dict) else None)
    await session.commit()
    await notify.parts_owed(request.app[BOT], session, request.app[SM], w)
    await send_safe_bot(request, w.user_id, T.WITHDRAW_PAID_CRYPTO.format(
        amount=S.fmt_money(w.amount), coins=format(coins, "f"), asset=S.CRYPTO_ASSET), notify.wallet_kb())
    return web.json_response({"ok": True, "coins": float(coins), "asset": S.CRYPTO_ASSET})


async def staff_withdrawal_action(request: web.Request) -> web.Response:
    require_admin(request)
    session, admin = request["session"], request["user"]
    paid = request.match_info["action"] == "paid"
    w_id = int(request.match_info["w_id"])
    if not paid and any(p.status in S.PART_DONE for p in await S.withdrawal_parts(session, w_id)):
        raise ApiError("part_paid", 409)  # менеджер уже перевёл свою часть — отклонять целиком нельзя
    w = await S.process_withdrawal(session, w_id, admin.id, paid)
    if not w:
        raise ApiError("already_processed", 409)
    await session.commit()
    if paid:
        await notify.parts_owed(request.app[BOT], session, request.app[SM], w)
    if paid and w.method == "stars" and w.payout_amount:
        text = T.WITHDRAW_PAID_STARS.format(amount=S.fmt_money(w.amount), stars=int(w.payout_amount), to=w.details)
    else:
        text = (T.WITHDRAW_PAID if paid else T.WITHDRAW_REJECTED).format(amount=S.fmt_money(w.amount))
    await send_safe_bot(request, w.user_id, text, notify.wallet_kb())
    return web.json_response({"ok": True})


async def staff_settings(request: web.Request) -> web.Response:
    require_admin(request)
    session = request["session"]
    if request.method == "POST":
        data = await body(request)
        for key, value in data.items():
            if key not in S.SETTING_LABELS:
                continue
            value = str(value).strip()
            if key in S.NUMERIC_SETTINGS:
                num = S.parse_money(value)
                if num is None and key == "digest_hour" and value.strip() == "-1":
                    num = S.Decimal(-1)
                if num is None or (num < 0 and key != "digest_hour") or (key.endswith("percent") and num > 100) \
                        or (key == "digest_hour" and not -1 <= num <= 23) \
                        or (key in ("new_tasks_notify", "review_autocheck") and num not in (0, 1, 2)) \
                        or (key in ("new_tasks_from", "new_tasks_to") and not 0 <= num <= 24) \
                        or (key == "review_days" and not 1 <= num <= S.REVIEW_DAYS_MAX):
                    raise ApiError("bad_field", 400, field=key)
                value = format(num.normalize(), "f")
            await S.set_setting(session, key, value)
    return web.json_response({"settings": [
        {"key": k, "label": label, "value": await S.get_setting(session, k), "numeric": k in S.NUMERIC_SETTINGS,
         "long": k in ("welcome_text", "help_text")}
        for k, label in S.SETTING_LABELS.items()
    ]})


async def staff_finance(request: web.Request) -> web.Response:
    require_admin(request)
    session = request["session"]
    managers = (await staff_managers(request)).text
    data = json.loads(managers)["managers"]
    return web.json_response({
        "fee_percent": float(await S.get_num(session, "fee_percent")),
        "fee_min": float(await S.get_num(session, "fee_min")),
        "total_fee": round(sum(m["fee"] for m in data), 2),
        "total_paid": round(sum(m["paid"] for m in data), 2),
        "managers": data,
    })


# ------------------------------------------------------------------ аналитика исполнителей (админ)


async def staff_growth(request: web.Request) -> web.Response:
    """Аналитика роста: зарабатывающие, путь новичка, пустая лента, ушедшие и оставшиеся, скорость денег."""
    require_admin(request)
    from . import growth as G
    return web.json_response(await G.report(request["session"]))


async def staff_analytics(request: web.Request) -> web.Response:
    require_admin(request)
    session = request["session"]
    days = A.PERIODS.get(request.query.get("period", "30"), 30)
    me_bot = await request.app[BOT].me()
    return web.json_response({
        "overview": await A.overview(session, days),
        "sources": await A.sources_report(session, me_bot.username),
        "cities": await A.cities_report(session),
        "suspicious": await A.suspicious_list(session),
        "fee": {"percent": float(await S.get_num(session, "fee_percent")), "min": float(await S.get_num(session, "fee_min"))},
    })


async def staff_analytics_workers(request: web.Request) -> web.Response:
    require_admin(request)
    q = request.query
    try:
        offset = max(0, int(q.get("offset", 0)))
    except ValueError:
        offset = 0
    # source отсутствует — все; пустая строка — «сами нашли бота»; иначе код ссылки или "ref"
    try:
        limit = min(300, max(1, int(q.get("limit", 30))))
    except ValueError:
        limit = 30
    data = await A.workers_list(request["session"], q.get("sort", "profit"), q.get("source"), q.get("q", ""), offset, limit)
    return web.json_response(data)


async def staff_analytics_worker(request: web.Request) -> web.Response:
    require_admin(request)
    w = await A.worker_detail(request["session"], int(request.match_info["user_id"]))
    if w is None:
        raise ApiError("not_found", 404)
    return web.json_response({"worker": w})


async def staff_source_create(request: web.Request) -> web.Response:
    require_admin(request)
    data = await request.json()
    cost = S.parse_money(str(data.get("cost") or "0"))
    if cost is None or cost < 0:
        raise ApiError("bad_field", 400, field="cost")
    try:
        src = await A.create_source(request["session"], str(data.get("name", "")), cost, data.get("code"))
    except ValueError as e:
        raise ApiError(str(e) if str(e) == "code_taken" else "bad_field", 400, field=str(e))
    return web.json_response({"ok": True, "id": src.id, "code": src.code})


async def staff_source_update(request: web.Request) -> web.Response:
    require_admin(request)
    session = request["session"]
    src = await session.get(TrafficSource, int(request.match_info["src_id"]))
    if src is None:
        raise ApiError("not_found", 404)
    data = await request.json()
    if "name" in data:
        name = str(data["name"]).strip()[:64]
        if not name:
            raise ApiError("bad_field", 400, field="name")
        src.name = name
    if "cost" in data:
        cost = S.parse_money(str(data["cost"] or "0"))
        if cost is None or cost < 0:
            raise ApiError("bad_field", 400, field="cost")
        src.cost = cost
    if "archived" in data:
        src.archived = bool(data["archived"])
    return web.json_response({"ok": True})


# ------------------------------------------------------------------ статика и сборка


async def index(request: web.Request) -> web.StreamResponse:
    # no-cache = браузер переспрашивает, но при неизменной странице получает короткий ответ 304;
    # рядом лежит index.html.gz — его aiohttp отдаёт сжатым, если браузер умеет gzip
    return web.FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})


TG_JS_URL = "https://telegram.org/js/telegram-web-app.js"
TG_JS_TTL = 12 * 3600    # свежую копию берём раз в 12 часов
TG_JS_RETRY = 30 * 60    # не достали — следующая попытка через полчаса, а пока отдаём то, что есть
_tg_js: dict = {"body": None, "at": 0.0, "retry": 0.0}
_tg_js_tasks: set = set()


def _tg_js_good(body: bytes) -> bool:
    return b"Telegram" in body and len(body) > 10000


def load_tg_js_copy() -> None:
    """Последняя удачная копия лежит в томе с фото. Серверу, которому не открывается telegram.org
    (например, в России), хватает её, а при переезде она едет вместе с файлами."""
    path = Path(settings.TG_JS_FILE)
    try:
        body, at = path.read_bytes(), path.stat().st_mtime
    except OSError:
        return
    if _tg_js["body"] is None and _tg_js_good(body):
        _tg_js.update(body=body, at=at)


def _save_tg_js(body: bytes) -> None:
    path = Path(settings.TG_JS_FILE)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_bytes(body)
        tmp.replace(path)
    except OSError:
        log.warning("telegram-web-app.js: не удалось сохранить копию в %s", path)


async def refresh_tg_js() -> bool:
    """Скачать свежий telegram-web-app.js. С нашего сервера он грузится там, где telegram.org тормозит (VPN, слабая сеть)."""
    _tg_js["retry"] = time.time() + TG_JS_RETRY  # пока идёт попытка и полчаса после неудачи — не дёргаем telegram.org
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as http:
            async with http.get(TG_JS_URL) as r:
                body = await r.read()
                if r.status == 200 and _tg_js_good(body):
                    _tg_js.update(body=body, at=time.time())
                    _save_tg_js(body)
                    return True
    except Exception:  # noqa: BLE001
        log.warning("telegram-web-app.js: не удалось обновить копию")
    return False


async def tg_js(request: web.Request) -> web.StreamResponse:
    now = time.time()
    if _tg_js["body"] is None:
        if now >= _tg_js["retry"]:
            await refresh_tg_js()
    elif now - _tg_js["at"] > TG_JS_TTL and now >= _tg_js["retry"]:
        # копия устарела: отдаём её сразу, а свежую качаем в фоне — человек не ждёт telegram.org
        task = asyncio.get_running_loop().create_task(refresh_tg_js())
        _tg_js_tasks.add(task)
        task.add_done_callback(_tg_js_tasks.discard)
    if _tg_js["body"] is None:
        raise web.HTTPFound(TG_JS_URL)  # копии нет — пусть браузер возьмёт оригинал
    return web.Response(body=_tg_js["body"], content_type="application/javascript",
                        headers={"Cache-Control": "public, max-age=3600"})


def precompress_static() -> None:
    """index.html.gz рядом с index.html: ~50 КБ вместо ~190 КБ на слабой сети."""
    src, dst = STATIC_DIR / "index.html", STATIC_DIR / "index.html.gz"
    try:
        if not dst.exists() or dst.stat().st_mtime < src.stat().st_mtime:
            dst.write_bytes(gzip.compress(src.read_bytes(), 9))
    except OSError:
        log.warning("не удалось подготовить index.html.gz")


@web.middleware
async def compress_middleware(request: web.Request, handler):
    """Сжимаем JSON и скрипты больше 1 КБ, если браузер умеет: работает и за nginx без gzip для JSON."""
    resp = await handler(request)
    if isinstance(resp, web.Response) and not isinstance(resp, web.FileResponse) and resp.body is not None \
            and len(resp.body) > 1024 and "gzip" in request.headers.get("Accept-Encoding", "") \
            and (resp.content_type or "").startswith(("application/json", "application/javascript", "text/")):
        resp.enable_compression()
    return resp


async def health(request: web.Request) -> web.Response:
    return web.json_response({"ok": True})


def create_app(bot: Bot, sessionmaker: async_sessionmaker, token: str) -> web.Application:
    precompress_static()
    app = web.Application(middlewares=[compress_middleware, api_middleware], client_max_size=MAX_UPLOAD + 1024 * 1024)
    app[BOT] = bot
    app[SM] = sessionmaker
    app[ANNOUNCING] = {}
    app[TOKEN] = token
    r = app.router
    r.add_get("/", index)
    r.add_get("/health", health)
    r.add_get("/tg.js", tg_js)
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
    r.add_get("/api/rules", rules_public)
    r.add_post("/api/staff/export/send", staff_export_send)
    r.add_get("/api/staff/export/link", staff_export_link)
    r.add_post("/api/staff/export/link", staff_export_link)
    r.add_get(r"/export/reports.{fmt:csv|xlsx}", export_public)
    r.add_get("/api/staff/autocheck", staff_autocheck)
    r.add_get("/api/staff/autocheck/now", staff_autocheck_now)
    r.add_post("/api/staff/autocheck/now", staff_autocheck_now)
    r.add_get("/api/staff/autocheck/agent", staff_autocheck_agent)
    r.add_post("/api/staff/autocheck/agent", staff_autocheck_agent)
    r.add_get("/agent/ping", agent_ping)
    r.add_get("/agent/checks", agent_checks)
    r.add_post("/agent/checks/{chk_id:\\d+}", agent_result)
    r.add_get("/api/staff/rules", staff_rules)
    r.add_post("/api/staff/rules", staff_rules)
    r.add_get("/api/threads", threads_list)
    r.add_get("/api/holds", my_holds)
    r.add_post(r"/api/holds/{sub_id:\d+}/confirm", hold_confirm)
    r.add_get("/api/staff/holds", staff_holds)
    r.add_post(r"/api/staff/holds/{sub_id:\d+}/{action:ok|fail}", staff_hold_action)
    r.add_get(r"/api/attach/{att_id:\d+}", attach_get)
    r.add_get(r"/api/thread/{task_id:\d+}/{worker_id:\d+}", thread_get)
    r.add_post(r"/api/thread/{task_id:\d+}/{worker_id:\d+}", thread_post)
    r.add_get("/api/staff/summary", staff_summary)
    r.add_get("/api/staff/tasks", staff_tasks)
    r.add_post("/api/staff/tasks", staff_task_create)
    r.add_get(r"/api/staff/tasks/{task_id:\d+}", staff_task_get)
    r.add_post(r"/api/staff/tasks/{task_id:\d+}", staff_task_update)
    r.add_post(r"/api/staff/tasks/{task_id:\d+}/delete", staff_task_delete)
    r.add_get("/api/staff/reviews", staff_reviews)
    r.add_get("/api/staff/gates", staff_gates)
    r.add_post(r"/api/staff/gates/{sub_id:\d+}", staff_gate_decide)
    r.add_post(r"/api/staff/reviews/{sub_id:\d+}/{action:approve|reject}", staff_review_action)
    r.add_post(r"/api/staff/reviews/{sub_id:\d+}/revise", staff_review_revise)
    r.add_get(r"/api/staff/reviews/{sub_id:\d+}", staff_review_get)
    r.add_post(r"/api/staff/reviews/{sub_id:\d+}/recheck", staff_review_recheck)
    r.add_post(r"/api/staff/reviews/{sub_id:\d+}/slot", staff_review_slot)
    r.add_get(r"/api/staff/people/{user_id:\d+}", staff_person)
    r.add_get("/api/staff/search", staff_search)
    r.add_get(r"/api/staff/tasks/{task_id:\d+}/reports", staff_task_reports)
    r.add_get(r"/api/staff/photo/{step_id:\d+}", staff_step_photo)
    r.add_get("/api/staff/managers", staff_managers)
    r.add_get("/api/staff/ratings", staff_ratings)
    r.add_post(r"/api/staff/ratings/{sub_id:\d+}/{action:approve|reject}", staff_rating_action)
    r.add_post("/api/staff/ratings/approve_all", staff_ratings_approve_all)
    r.add_get("/api/staff/find", staff_find_worker)
    r.add_post("/api/staff/public_username", staff_public_username)
    r.add_post("/api/staff/role", staff_set_role)
    r.add_post("/api/profile", set_profile)
    r.add_post("/api/parser-link", parser_link)
    r.add_get("/api/support", support_list)
    r.add_post("/api/support", support_create)
    r.add_post(r"/api/support/{ticket_id:\d+}", support_reply_user)
    r.add_get("/api/staff/support", staff_support)
    r.add_post(r"/api/staff/support/{ticket_id:\d+}", staff_support_reply)
    r.add_get("/api/staff/templates", staff_templates)
    r.add_post("/api/staff/templates", staff_template_save)
    r.add_post(r"/api/staff/templates/{tpl_id:\d+}/delete", staff_template_delete)
    r.add_post(r"/api/staff/templates/{tpl_id:\d+}/share", staff_template_share)
    r.add_get("/api/staff/users", staff_users)
    r.add_post(r"/api/staff/users/{user_id:\d+}/{action:balance|ban|unblock|role|message}", staff_user_action)
    r.add_get("/api/staff/withdrawals", staff_withdrawals)
    r.add_get(r"/api/staff/withdrawals/{w_id:\d+}/dossier", staff_withdrawal_dossier)
    r.add_get("/api/staff/payouts", staff_payouts)
    r.add_post(r"/api/staff/payouts/{part_id:\d+}/paid", staff_payout_paid)
    r.add_post("/api/staff/payouts/settle", staff_payout_settle)
    r.add_post(r"/api/staff/withdrawals/{w_id:\d+}/{action:paid|reject}", staff_withdrawal_action)
    r.add_post(r"/api/staff/withdrawals/{w_id:\d+}/cryptopay", staff_withdrawal_cryptopay)
    r.add_get("/icons/{icon_id}.webp", icon_file)
    r.add_get("/api/staff/icons", staff_icons)
    r.add_post("/api/staff/icons", staff_icon_upload)
    r.add_get("/api/staff/announce", staff_announce)
    r.add_post("/api/staff/announce", staff_announce_mode)
    r.add_post("/api/staff/announce/send", staff_announce_send)
    r.add_post("/api/staff/announce/preview", staff_announce_preview)
    r.add_get("/api/staff/cooldowns", staff_cooldowns)
    r.add_post("/api/staff/cooldowns", staff_cooldown_save)
    r.add_post("/api/staff/cooldowns/general", staff_cooldown_general)
    r.add_post("/api/staff/cooldowns/links", staff_link_once)
    r.add_post("/api/staff/cooldowns/{rule_id}/delete", staff_cooldown_delete)
    r.add_get("/api/staff/settings", staff_settings)
    r.add_post("/api/staff/settings", staff_settings)
    r.add_get("/api/staff/finance", staff_finance)
    r.add_get("/api/staff/analytics", staff_analytics)
    r.add_get("/api/staff/analytics/growth", staff_growth)
    r.add_get("/api/staff/analytics/workers", staff_analytics_workers)
    r.add_get(r"/api/staff/analytics/workers/{user_id:\d+}", staff_analytics_worker)
    r.add_post("/api/staff/sources", staff_source_create)
    r.add_post(r"/api/staff/sources/{src_id:\d+}", staff_source_update)
    return app


async def start_webapp(bot: Bot, sessionmaker: async_sessionmaker) -> web.AppRunner:
    load_tg_js_copy()  # сохранённая копия — сразу; свежая подтянется в фоне
    asyncio.create_task(refresh_tg_js())  # заранее, чтобы первый пользователь не ждал telegram.org
    runner = web.AppRunner(create_app(bot, sessionmaker, settings.BOT_TOKEN), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", settings.WEBAPP_PORT).start()
    log.info("Mini App server on :%s (%s)", settings.WEBAPP_PORT, settings.WEBAPP_URL or "WEBAPP_URL не задан")
    return runner
