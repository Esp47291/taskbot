"""Уведомления: общие для бота и Mini App."""
from __future__ import annotations

import asyncio
import logging
from decimal import Decimal

from aiogram import Bot
from aiogram.types import BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from . import antifraud as AF
from . import keyboards as kb
from . import services as S
from . import texts as T
from .config import settings
from .db import Attachment, Message, Submission, Task, User, Withdrawal
from .utils import h, notify_staff, send_safe, user_label

log = logging.getLogger(__name__)


def webapp_button(text: str, fragment: str = "") -> InlineKeyboardButton | None:
    if not settings.WEBAPP_URL:
        return None
    url = settings.WEBAPP_URL.rstrip("/") + "/" + (f"#{fragment}" if fragment else "")
    return InlineKeyboardButton(text=text, web_app=WebAppInfo(url=url))


def _kb(*rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[b for b in r if b] for r in rows if any(r)])


async def report_recipients(session, task: Task) -> list[int]:
    """Новый отчёт: служебный чат (если задан) + менеджер-владелец задания; без них — админы."""
    out: list[int] = []
    owner = await session.get(User, task.created_by) if task.created_by else None
    if owner and owner.role == "manager" and not owner.is_banned:
        # отчёты по заданиям менеджера — только ему; админ смотрит их в приложении, отдельно от своих
        return [owner.id]
    if settings.STAFF_CHAT_ID:
        out.append(settings.STAFF_CHAT_ID)
    if not out:
        out = await S.thread_staff_ids(session, task, settings.admin_ids)
    return list(dict.fromkeys(out))


async def new_report(bot: Bot, session, sub: Submission, task: Task, user: User) -> None:
    if task.auto_accept:  # обучение и подобное: принимаем сразу, менеджеру не пишем
        result = await S.approve_submission(session, sub.id, None)
        if result.ok:
            await session.commit()
            await review_result(bot, session, None, result, approved=True)
            return
    steps = await S.submission_steps(session, sub.id)
    photos = [s for s in steps if s.proof_file_id]
    caption = (
        f"📥 <b>Новый отчёт #{sub.id}</b>\nЗадание: {h(S.staff_name(task))} · {S.fmt_money(sub.reward)}\n"
        f"Исполнитель: {user_label(user)}\nЭтапов: {len(steps)} · скриншотов: {len(photos)}"
    )
    if sub.proof_text:
        caption += f"\n\n{h(sub.proof_text[:600])}"
    markup = _kb(
        [kb.ib("✅ Принять", f"m:ok:{sub.id}"), kb.ib("❌ Отклонить", f"m:no:{sub.id}")],
        [kb.ib("↩️ На доработку", f"m:rv:{sub.id}")],
        [kb.ib(f"📷 Все скриншоты ({len(photos)})", f"m:ph:{sub.id}") if len(photos) > 1 else None,
         kb.ib("✉️ Исполнителю", f"msg:r:{task.id}:{user.id}")],
        [webapp_button("📋 Открыть отчёт", f"staff/report/{sub.id}")],
    )
    for chat_id in await report_recipients(session, task):
        try:
            if sub.proof_file_id:
                await bot.send_photo(chat_id, sub.proof_file_id, caption=caption[:1024], reply_markup=markup)
            else:
                await bot.send_message(chat_id, caption[:4000], reply_markup=markup)
        except Exception as e:  # noqa: BLE001
            log.warning("report notify to %s failed: %s", chat_id, e)


async def parts_text(session, parts) -> str:
    """Кто сколько платит по заявке — для админа."""
    lines = []
    for p in parts:
        if p.payer_id:
            m = await session.get(User, p.payer_id)
            lines.append(f"• {h(m.full_name if m else 'Менеджер')}: {S.fmt_money(p.amount)}")
        else:
            lines.append(f"• ты: {S.fmt_money(p.amount)}")
    return "\n".join(lines)


async def new_withdrawal(bot: Bot, session, user: User, w: Withdrawal, sessionmaker=None) -> None:
    """Заявка на вывод. На карту: каждый менеджер переводит свою часть сам, админу — только его часть.
    Звёзды и CryptoBot платит админ целиком, а менеджеры потом скидывают ему свои части."""
    flags = (await AF.withdrawal_flags(session, [w])).get(w.id, [])
    warn = ("\n\n⚠️ <b>Стоит присмотреться:</b>\n" + "\n".join(f"• {h(x)}" for x in flags)) if flags else ""
    parts = await S.withdrawal_parts(session, w.id)
    mine = next((p for p in parts if not p.payer_id), None)
    mgr = [p for p in parts if p.payer_id]
    head = f"💸 <b>Заявка на вывод #{w.id}</b> · {h(S.PAYOUT_METHODS.get(w.method, w.method))}\n{user_label(user)}\n"
    if w.method == "card" and mgr:
        for p in mgr:
            await send_safe(bot, p.payer_id, T.MGR_PAYOUT.format(
                id=w.id, worker=user_label(user), amount=S.fmt_money(p.amount), details=h(w.details),
                due=f"{S.to_local(p.due_at):%d.%m %H:%M}"),
                reply_markup=_kb([kb.ib("✅ Выплатил", f"mp:pay:{p.id}")], [webapp_button("📱 Мои выплаты", "staff/payouts")]),
                sessionmaker=sessionmaker)
        if not mine:
            return  # всё платят менеджеры; если не успеют — админу придёт напоминание
        text = (head + f"Твоя часть: <b>{S.fmt_money(mine.amount)}</b> из {S.fmt_money(w.amount)}\n"
                f"Реквизиты: <code>{h(w.details)}</code>\n\nОстальное переводят менеджеры сами:\n"
                + await parts_text(session, mgr) + warn)
        markup = kb.ikb([kb.ib("✅ Моя часть выплачена", f"mp:pay:{mine.id}"), kb.ib("❌ Отклонить", f"a:wdrej:{w.id}")])
    else:
        text = head + f"Сумма: <b>{S.fmt_money(w.amount)}</b>\nРеквизиты: <code>{h(w.details)}</code>"
        if mgr:
            text += "\n\nИз них за задания менеджеров (скинут тебе после выплаты):\n" + await parts_text(session, mgr)
        text += warn
        markup = kb.ikb([kb.ib("✅ Выплачено", f"a:wdpay:{w.id}"), kb.ib("❌ Отклонить", f"a:wdrej:{w.id}")])
    await notify_staff(bot, session, text, markup, admins_only=True)


async def parts_owed(bot: Bot, session, sessionmaker, w: Withdrawal, only_part: int | None = None) -> None:
    """Админ выплатил за менеджеров — каждому сказать, сколько скинуть админу."""
    worker = await session.get(User, w.user_id)
    contact = await S.admin_contact(session, settings.admin_ids)
    how = {"card": "на карту", "stars": "звёздами", "crypto": "через CryptoBot"}.get(w.method, w.method)
    for p in await S.withdrawal_parts(session, w.id):
        if p.status != "owed" or (only_part and p.id != only_part) or (not only_part and p.paid_at != w.processed_at):
            continue
        await send_safe(bot, p.payer_id, T.MGR_OWED.format(
            worker=user_label(worker) if worker else "—", amount=S.fmt_money(p.amount), how=how, id=w.id,
            contact=h(contact)), reply_markup=_kb([webapp_button("📱 Мои выплаты", "staff/payouts")]), sessionmaker=sessionmaker)


async def part_paid(bot: Bot, session, sessionmaker, part, w: Withdrawal, done: bool) -> None:
    """Исполнителю: пришла часть вывода или весь вывод; менеджеру — если админ заплатил за него."""
    if done:
        await send_safe(bot, w.user_id, T.WITHDRAW_PAID.format(amount=S.fmt_money(w.amount)), reply_markup=wallet_kb(),
                        sessionmaker=sessionmaker)
    else:
        await send_safe(bot, w.user_id, T.WITHDRAW_PART_PAID.format(part=S.fmt_money(part.amount), amount=S.fmt_money(w.amount)),
                        reply_markup=wallet_kb(), sessionmaker=sessionmaker)
    if part.status == "owed":
        await parts_owed(bot, session, sessionmaker, w, only_part=part.id)


async def hold_ask(bot: Bot, session, sessionmaker, sub: Submission) -> None:
    """Срок удержания вышел — просим исполнителя свежий скрин, что отзыв на месте."""
    task = await session.get(Task, sub.task_id)
    text = T.HOLD_ASK.format(days=task.hold_days if task else "", title=h(task.title if task else ""), reward=S.fmt_money(sub.reward))
    if sub.hold_auto == "gone":
        text += T.HOLD_ASK_GONE
    btn = webapp_button("📸 Прислать скрин", "holds")
    await send_safe(bot, sub.user_id, text, reply_markup=_kb([btn]) if btn else None, sessionmaker=sessionmaker)


async def hold_check(bot: Bot, session, sub: Submission) -> None:
    """Менеджеру (или админу/служебному чату): реши, на месте ли отзыв."""
    task = await session.get(Task, sub.task_id)
    worker = await session.get(User, sub.user_id)
    state = ("Исполнитель прислал свежий скрин." if sub.hold_photo_id else "Исполнитель не прислал скрин за 2 дня.")
    if sub.hold_auto == "gone":
        state += " ⚠️ Бот не нашёл отзыв по ссылке."
    text = T.HOLD_CHECK.format(title=h(S.staff_name(task)), reward=S.fmt_money(sub.reward), worker=user_label(worker), state=state)
    btn = webapp_button("🔎 Проверить", "staff/holds")
    markup = _kb([btn]) if btn else None
    for chat in await report_recipients(session, task):
        await send_safe(bot, chat, text, reply_markup=markup)


async def hold_result(bot: Bot, session, sessionmaker, sub: Submission) -> None:
    task = await session.get(Task, sub.task_id)
    tpl = T.HOLD_OK if sub.hold_status == "ok" else T.HOLD_FAILED
    await send_safe(bot, sub.user_id, tpl.format(title=h(task.title if task else ""), reward=S.fmt_money(sub.reward)),
                    reply_markup=wallet_kb(), sessionmaker=sessionmaker)


async def overdue_review(session, sub: Submission, days: float) -> tuple[str, InlineKeyboardMarkup]:
    """Админу: отчёт ждёт дольше срока — решить вручную."""
    task = await session.get(Task, sub.task_id)
    worker = await session.get(User, sub.user_id)
    owner = await session.get(User, task.created_by) if task.created_by else None
    is_mgr = bool(owner and owner.role == "manager")
    hours = int((S.utcnow() - (sub.submitted_at or sub.started_at)).total_seconds() // 3600)
    text = T.REVIEW_OVERDUE.format(
        title=h(S.staff_name(task)), reward=S.fmt_money(sub.reward), worker=user_label(worker),
        manager=user_label(owner) if is_mgr else "твоё задание", sent=f"{S.to_local(sub.submitted_at or sub.started_at):%d.%m %H:%M}",
        hours=hours, days=f"{days:g}")
    rows = [[kb.ib("✅ Принять", f"sr:ok:{sub.id}"), kb.ib("❌ Отклонить", f"sr:no:{sub.id}")]]
    if is_mgr:
        rows.append([kb.ib("🔔 Напомнить менеджеру", f"sr:nudge:{sub.id}")])
    rows.append([kb.ib("⏳ Подождать ещё сутки", f"sr:wait:{sub.id}")])
    open_btn = webapp_button("📋 Открыть отчёт", f"staff/report/{sub.id}")
    if open_btn:
        rows.append([open_btn])
    return text, _kb(*rows)


def rating_kb(sub_id: int) -> InlineKeyboardMarkup:
    return kb.ikb([kb.ib("★" * n, f"rate:{sub_id}:{n}") for n in range(1, 6)])


def new_tasks_text(tasks: list[Task], city: str | None, scope: str = "new") -> str:
    def rub(x) -> str:
        x = Decimal(x)
        return f"{int(x):,} ₽".replace(",", " ") if x == int(x) else f"{x:.2f} ₽".replace(".", ",")
    one, many = (T.NEW_TASKS_ONE, T.NEW_TASKS_MANY) if scope == "new" else (T.ALL_TASKS_ONE, T.ALL_TASKS_MANY)
    head = one if len(tasks) == 1 else many.format(n=len(tasks))
    lines = [T.NEW_TASKS_LINE.format(title=h(t.title), price=rub(t.price), category=h(t.category),
                                     city=f" · 📍 {h(t.city)}" if t.city else "") for t in tasks[:6]]
    if len(tasks) > 6:
        lines.append(T.NEW_TASKS_MORE.format(n=len(tasks) - 6))
    return f"{head}\n\n" + "\n".join(lines) + f"\n\n{T.NEW_TASKS_TAIL}"


async def announce_new_tasks(bot: Bot, sessionmaker: async_sessionmaker, manual: bool = False,
                             scope: str = "new", titles: list[str] | None = None) -> int:
    """Разослать оповещения. manual — по кнопке админа: без паузы между оповещениями.
    scope: new / all / pick (см. S.new_tasks_for_users)."""
    sent = 0
    async with sessionmaker() as session:
        batch = await S.new_tasks_for_users(session, respect_gap=not manual, scope=scope, titles=titles)
        for user, tasks in batch:
            ok = await send_safe(bot, user.id, new_tasks_text(tasks, user.city, scope), reply_markup=new_tasks_kb(),
                                 sessionmaker=sessionmaker)
            if scope != "pick":
                # человек увидел всё новое на сейчас; при выборочной рассылке новые могли не попасть — курсор не двигаем
                user.notified_at = S.utcnow()
            sent += bool(ok)
            await asyncio.sleep(0.05)  # ~20 сообщений в секунду — с запасом до лимита Telegram
        if batch:
            how = ("manual" if scope == "new" else f"manual-{scope}") if manual else "auto"
            await S.set_setting(session, "new_tasks_last", f"{S.utcnow().isoformat()}|{sent}|{how}")
        await session.commit()
    if batch:
        log.info("new tasks announced to %s users (%s)", sent, "manual" if manual else "auto")
    return sent


def new_tasks_kb() -> InlineKeyboardMarkup:
    return _kb([webapp_button("📋 Открыть задания")], [kb.ib("Выбрать в чате", "tasks")],
               [kb.ib("🔕 Не присылать новые", "nn:off")])


async def approved_text(session, sub: Submission, task: Task, auto: bool = False) -> str:
    """Поздравление исполнителю: что за задание, сколько начислено, баланс, сколько до вывода и уровень."""
    user = await session.get(User, sub.user_id)
    fmt = lambda dt: S.to_local(dt).strftime("%d.%m %H:%M") if dt else "—"  # noqa: E731

    def rub(x) -> str:  # «90 ₽», «1 250 ₽», «40,50 ₽»
        x = Decimal(x).quantize(Decimal("0.01"))
        whole = f"{int(x):,}".replace(",", " ")
        return f"{whole} ₽" if x == int(x) else f"{whole},{abs(x) % 1 * 100:02.0f} ₽"
    balance = Decimal(user.balance)
    available = balance - await S.locked_bonus(session, user.id)
    min_w = await S.min_withdraw_lowest(session)
    withdraw = (T.APPROVED_CAN_WITHDRAW.format(available=rub(available)) if available >= min_w
                else T.APPROVED_TO_WITHDRAW.format(left=rub(min_w - available), min=rub(min_w)))
    lvl = await S.user_level(session, user.id)
    if lvl["index"] > 0 and lvl["approved"] == (lvl["pro"] if lvl["index"] == 1 else lvl["master"]):
        level = T.APPROVED_LEVEL_UP.format(level=lvl["name"], n=lvl["approved"])
    else:
        nxt = T.APPROVED_LEVEL_NEXT.format(name=lvl["next_name"], left=lvl["next_at"] - lvl["approved"]) if lvl["next_at"] else ""
        level = T.APPROVED_LEVEL.format(n=lvl["approved"], level=lvl["name"], next=nxt)
    return T.APPROVED_FULL.format(
        title=h(task.title), category=h(task.category), city=f" · {h(task.city)}" if task.city else "",
        sent=fmt(sub.submitted_at), checked=fmt(sub.reviewed_at), auto=" (автоматически)" if auto else "",
        amount=rub(sub.reward), balance=rub(balance), withdraw=withdraw, level=level)


async def review_result(bot: Bot, session, sessionmaker: async_sessionmaker, result: S.ReviewResult, approved: bool) -> None:
    sub = result.submission
    task = await session.get(Task, sub.task_id)
    if approved:
        text = await approved_text(session, sub, task, auto=not sub.reviewer_id)  # 0 — принято по сроку
    else:
        text = T.REJECTED.format(
            title=h(task.title),
            reason=T.REJECT_REASON.format(reason=h(sub.reject_reason)) if sub.reject_reason else "",
        )
        for p in result.payouts:
            text += T.REJECT_BONUS.format(amount=S.fmt_money(p.amount))
    text += "\n\nОцените работу менеджера по этому заданию:"
    markup = rating_kb(sub.id)
    more = webapp_button("📋 Ещё задания") if approved else None
    if more:
        markup = InlineKeyboardMarkup(inline_keyboard=[*markup.inline_keyboard, [more]])
    await send_safe(bot, sub.user_id, text, reply_markup=markup, sessionmaker=sessionmaker)
    if approved:
        for p in result.payouts:
            if p.kind in ("ref_l1", "ref_l2"):
                level = 1 if p.kind == "ref_l1" else 2
                await send_safe(bot, p.user_id, T.REF_PAYOUT.format(amount=S.fmt_money(p.amount), level=level), sessionmaker=sessionmaker)


async def revision(bot: Bot, session, sessionmaker: async_sessionmaker, sub: Submission) -> None:
    """Исполнителю: этап вернули на доработку."""
    task = await session.get(Task, sub.task_id)
    steps = await S.get_steps(session, task)
    step = steps[sub.revision_step] if sub.revision_step is not None and sub.revision_step < len(steps) else None
    minutes = await S.timeout_for(session, task)
    text = T.REVISION.format(title=h(task.title), n=(sub.revision_step or 0) + 1, step=h(step.title if step else ""),
                             note=h(sub.revision_note or ""), minutes=minutes)
    btn = webapp_button("✏️ Переделать этап", "work")
    await send_safe(bot, sub.user_id, text, reply_markup=_kb([btn]) if btn else None, sessionmaker=sessionmaker)


def gate_kb(sub: Submission, task: Task) -> InlineKeyboardMarkup:
    return _kb([kb.ib("✅ Принять этап", f"g:ok:{sub.id}"), kb.ib("↩️ Переделать", f"g:re:{sub.id}")],
               [kb.ib("❌ Отклонить задание", f"g:no:{sub.id}"), kb.ib("✉️ Исполнителю", f"msg:r:{task.id}:{sub.user_id}")],
               [webapp_button("📱 Все этапы на проверке", "staff/gates")])


async def step_check(bot: Bot, session, sub: Submission, task: Task, user: User, sessionmaker=None, remind: bool = False) -> None:
    """Менеджеру: исполнитель сдал этап с проверкой — скрин и кнопки «Принять этап / Переделать / Отклонить»."""
    if sub.gate_step is None:
        return
    steps = await S.get_steps(session, task)
    st = steps[sub.gate_step] if sub.gate_step < len(steps) else None
    done = next((x for x in await S.submission_steps(session, sub.id) if x.position == sub.gate_step), None)
    if remind:
        minutes = int((S.utcnow() - sub.gate_at).total_seconds() // 60) if sub.gate_at else 0
        text = T.GATE_REMIND.format(minutes=minutes, title=h(S.staff_name(task)), n=sub.gate_step + 1,
                                    step=h(st.title if st else ""), worker=user_label(user))
    else:
        answer = f"\n{h(done.proof_text[:700])}\n" if done and done.proof_text else ""
        text = T.GATE_CHECK.format(n=sub.gate_step + 1, total=len(steps), step=h(st.title if st else ""), title=h(S.staff_name(task)),
                                   reward=S.fmt_money(sub.reward), worker=user_label(user), text=answer)
    markup = gate_kb(sub, task)
    for chat_id in await report_recipients(session, task):
        try:
            if done and done.proof_file_id and not remind:
                await bot.send_photo(chat_id, done.proof_file_id, caption=text[:1024], reply_markup=markup)
            else:
                await send_safe(bot, chat_id, text[:4000], reply_markup=markup, sessionmaker=sessionmaker)
        except Exception as e:  # noqa: BLE001
            log.warning("gate notify to %s failed: %s", chat_id, e)


async def gate_result(bot: Bot, session, sessionmaker, sub: Submission, ok: bool) -> None:
    """Исполнителю: этап проверен (следующий открыт) или вернули переделать. Сразу показываем, что делать дальше."""
    from .handlers.tasks import step_message
    task = await session.get(Task, sub.task_id)
    steps = await S.get_steps(session, task)
    pos = sub.step_index - 1 if ok else sub.step_index
    st = steps[pos] if 0 <= pos < len(steps) else None
    minutes = await S.timeout_for(session, task)
    head = (T.GATE_OK.format(n=pos + 1, step=h(st.title if st else ""), minutes=minutes) if ok else
            T.GATE_REDO.format(n=pos + 1, step=h(st.title if st else ""), note=h(sub.gate_note or ""), minutes=minutes))
    text, markup = await step_message(session, sub, task)
    if not ok:  # комментарий уже в шапке — в карточке этапа не повторяем
        text = text.replace(T.GATE_NOTE.format(note=h(sub.gate_note or "")) + "\n\n", "")
    await send_safe(bot, sub.user_id, head + "\n\n" + text, reply_markup=markup, sessionmaker=sessionmaker)


async def relay_message(bot: Bot, session, sessionmaker: async_sessionmaker, msg: Message, task: Task, sender: User) -> None:
    """Дублирует сообщение из переписки в Telegram получателю, с кнопкой «Ответить»."""
    from_worker = not msg.from_staff
    reply = kb.ib("✍️ Ответить", f"msg:r:{task.id}:{msg.worker_id}")
    open_chat = webapp_button("📱 Открыть чат", f"chat/{task.id}/{msg.worker_id}")
    markup = _kb([reply, open_chat])
    if from_worker:
        text = f"💬 <b>Вопрос по заданию «{h(S.staff_name(task))}»</b>\nот {user_label(sender)}:\n\n{h(msg.text or '📷 Фото')}"
        photo = await photo_file(session, msg.photo_id)
        for uid in await S.thread_staff_ids(session, task, settings.admin_ids):
            if uid == sender.id:
                continue
            if photo:
                try:
                    await bot.send_photo(uid, photo, caption=text[:1024], reply_markup=markup)
                except Exception as e:  # noqa: BLE001
                    log.warning("photo relay to %s failed: %s", uid, e)
            else:
                await send_safe(bot, uid, text, reply_markup=markup, sessionmaker=sessionmaker)
    else:
        if not open_chat:  # приложение не настроено — сообщение целиком, ответить можно в боте
            pub = S.public_nick(sender, await S.work_nick(session), S.is_admin(sender, settings.admin_ids))
            nick = f" @{h(pub)}" if pub else ""
            text = f"💬 <b>Менеджер{nick} по заданию «{h(task.title)}»</b>:\n\n{h(msg.text or '📷 Фото')}"
            photo = await photo_file(session, msg.photo_id)
            if photo:
                try:
                    await bot.send_photo(msg.worker_id, photo, caption=text[:1024], reply_markup=markup)
                except Exception as e:  # noqa: BLE001
                    log.warning("photo relay to %s failed: %s", msg.worker_id, e)
                return
            await send_safe(bot, msg.worker_id, text, reply_markup=markup, sessionmaker=sessionmaker)
            return
        # короткое напоминание, текст — в приложении; пока он не открыл чат, повторно не дёргаем
        earlier = (await session.execute(select(func.count(Message.id)).where(
            Message.task_id == task.id, Message.worker_id == msg.worker_id, Message.from_staff.is_(True),
            Message.read_by_worker.is_(False), Message.id != msg.id))).scalar_one()
        if earlier:
            return
        await send_safe(bot, msg.worker_id, T.CHAT_NOTE.format(title=h(task.title)), reply_markup=_kb([open_chat]),
                        sessionmaker=sessionmaker)


async def photo_file(session, photo_id: int | None) -> BufferedInputFile | None:
    from . import images as IMG
    a = await session.get(Attachment, photo_id) if photo_id else None
    data = await IMG.read_photo(a) if a else None
    return BufferedInputFile(data, filename="photo.jpg") if data else None


async def new_ticket(bot: Bot, session, ticket, author: User, followup: str | None = None, photo_id: int | None = None) -> None:
    """Обращение в поддержку: всем админам (или в служебный чат)."""
    cat = S.TICKET_CATEGORIES.get(ticket.category, ticket.category)
    lines = [f"🆘 <b>{'Новое сообщение в обращении' if followup else 'Обращение'} #{ticket.id}</b> · {h(cat)}",
             f"От: {user_label(author)}"]
    if ticket.target_user_id:
        target = await session.get(User, ticket.target_user_id)
        if target:
            lines.append(f"На кого: {user_label(target)}")
    if ticket.task_id:
        task = await session.get(Task, ticket.task_id)
        if task:
            lines.append(f"Задание: {h(S.staff_name(task))}")
    lines.append("")
    lines.append(h(followup or ticket.text))
    markup = _kb([kb.ib("💬 Ответить", f"a:tans:{ticket.id}"), webapp_button("📱 В приложении", "staff/support")],
                 [kb.ib("👤 Профиль", f"a:u:{author.id}")])
    await notify_staff(bot, session, "\n".join(lines), markup, photo=await photo_file(session, photo_id), admins_only=True)


async def ticket_answer(bot: Bot, sessionmaker, ticket, text: str) -> bool:
    """Пользователю — короткое напоминание «есть ответ», сам ответ — в приложении."""
    btn = webapp_button("📱 Открыть обращение", "support")
    if not btn:  # без приложения прочитать негде — присылаем ответ целиком
        return await send_safe(bot, ticket.user_id, T.TICKET_ANSWER.format(id=ticket.id, text=h(text)), sessionmaker=sessionmaker)
    return await send_safe(bot, ticket.user_id, T.TICKET_ANSWER_NOTE.format(id=ticket.id), reply_markup=_kb([btn]),
                           sessionmaker=sessionmaker)


def wallet_kb() -> InlineKeyboardMarkup | None:
    btn = webapp_button("💳 Открыть кошелёк", "wallet")
    return _kb([btn]) if btn else None


async def rules_first_time(bot: Bot, session, user_id: int, task: Task | None) -> None:
    """Первое задание сферы — присылаем её правила в бот, чтобы остались под рукой."""
    if not task:
        return
    text = await S.category_rules(session, task.category)
    if not text or not await S.first_in_category(session, user_id, task):
        return
    await send_safe(bot, user_id, T.RULES_FIRST.format(category=h(task.category), text=h(text)))


def reject_rows(sub_id: int) -> list[list]:
    """Кнопки под «Рекомендую отклонить»: отклонить с причиной автопроверки, принять всё равно, своя причина."""
    return [[kb.ib("❌ Отклонить", f"m:ar:{sub_id}")],
            [kb.ib("✅ Всё равно принять", f"m:ok:{sub_id}"), kb.ib("✍️ Другая причина", f"m:no:{sub_id}")]]


async def autocheck_report(bot: Bot, session, sessionmaker, chk, kind: str) -> None:
    """Итог автопроверки отзыва — менеджеру задания (или админам). Бот ничего не принимает и не отклоняет сам:
    если дата отзыва не сошлась или текст не найден — пишет «Рекомендую отклонить» с кнопкой."""
    from . import reviewcheck as RC
    sub = await session.get(Submission, chk.submission_id)
    task = await session.get(Task, sub.task_id) if sub else None
    if not sub or not task:
        return
    worker = await session.get(User, sub.user_id)
    hours = int((chk.checked_at - sub.submitted_at).total_seconds() // 3600) if sub.submitted_at and chk.checked_at else 72
    score = f"совпадение {chk.score}%" if chk.score else ""
    why = RC.reject_why(chk, sub, await RC.similarity(session), float(await S.get_num(session, "review_wait_hours") or 72)) \
        if kind in ("found", "missing") else None
    head = T.AC_REJECT if why else {
        "found": T.AC_FOUND, "missing": T.AC_MISSING if sub.status != "approved" else T.AC_GONE,
        "hold_found": T.AC_HOLD_FOUND, "hold_missing": T.AC_HOLD_MISSING,
    }[kind]
    text = head.format(title=h(S.staff_name(task)), reward=S.fmt_money(sub.reward), worker=user_label(worker),
                       hours=hours, score=score, note=h(chk.note or ""), why=h(why or ""),
                       detail=(f"Сходство {chk.score}%." if chk.score else "") + RC.date_line(chk, sub) if chk.result == "found" else h(chk.note or ""),
                       where=RC.where(chk.platform), date=RC.date_line(chk, sub))
    rows = []
    if why:
        rows += reject_rows(sub.id)
    elif sub.status == "submitted":
        rows.append([kb.ib("✅ Принять", f"m:ok:{sub.id}"), kb.ib("❌ Отклонить", f"m:no:{sub.id}")])
    btn = webapp_button("📋 Открыть отчёт", f"staff/report/{sub.id}")
    if btn:
        rows.append([btn])
    markup = _kb(*rows) if rows else None
    for chat in await report_recipients(session, task):
        photo = await photo_file(session, chk.photo_id)
        if photo:
            try:
                await bot.send_photo(chat, photo, caption=text[:1024], reply_markup=markup)
                continue
            except Exception as e:  # noqa: BLE001 — без фото отправим текстом
                log.warning("autocheck photo to %s failed: %s", chat, e)
        await send_safe(bot, chat, text, reply_markup=markup, sessionmaker=sessionmaker)


async def autocheck_one(bot: Bot, session, sessionmaker, chat: int, chk) -> None:
    """Итог «Перепроверить» у одного отчёта — тому, кто нажал: скрин и кнопка в отчёт."""
    from . import reviewcheck as RC
    sub = await session.get(Submission, chk.submission_id)
    task = await session.get(Task, sub.task_id) if sub else None
    worker = await session.get(User, sub.user_id) if sub else None
    if not task or not worker:
        return
    what = {"found": f"отзыв на месте {RC.where(chk.platform)}" + (f", совпадение {chk.score}%" if chk.score else ""),
            "missing": f"отзыв не найден {RC.where(chk.platform)}",
            "captcha": "не получилось, карты показали капчу"}.get(chk.result, "не получилось, страница не загрузилась")
    text = T.AC_ONE.format(what=what, id=sub.id, title=h(S.staff_name(task)), reward=S.fmt_money(sub.reward), worker=user_label(worker),
                           note=h(chk.note or ""))
    why = RC.reject_why(chk, sub, await RC.similarity(session), float(await S.get_num(session, "review_wait_hours") or 72))
    if why:
        text += T.AC_REJECT_LINE.format(why=h(why))
        rows = reject_rows(sub.id)
    else:
        rows = [[kb.ib("✅ Принять", f"m:ok:{sub.id}"), kb.ib("❌ Отклонить", f"m:no:{sub.id}")]] if sub.status == "submitted" else []
    rows.append([webapp_button("📋 Открыть отчёт", f"staff/report/{sub.id}")])
    photo = await photo_file(session, chk.photo_id)
    if photo:
        try:
            await bot.send_photo(chat, photo, caption=text[:1024], reply_markup=_kb(*rows))
            return
        except Exception as e:  # noqa: BLE001 — без фото отправим текстом
            log.warning("recheck photo to %s failed: %s", chat, e)
    await send_safe(bot, chat, text, reply_markup=_kb(*rows), sessionmaker=sessionmaker)


async def autocheck_summary(bot: Bot, session, sessionmaker, batch, rows) -> None:
    """Итог «Проверить все сейчас» — одним сообщением тому, кто нажал (а не по сообщению на каждый отчёт)."""
    if not rows:  # пока ждали агента, все отчёты уже решили руками
        return
    if rows[0].label == "one":
        return await autocheck_one(bot, session, sessionmaker, batch.user_id, rows[0])
    by = {}
    for r in rows:
        by.setdefault(r.result, []).append(r)
    bad = [r for r in rows if r.result not in ("found", "missing")]
    why = ", ".join(t for k, t in (("captcha", "капча"), ("unclear", "страница не загрузилась"), ("error", "ошибка сети")) if k in by)
    text = T.AC_SUMMARY.format(found=len(by.get("found", [])), missing=len(by.get("missing", [])),
                               failed=T.AC_SUMMARY_FAILED.format(n=len(bad), why=why) if bad else "")
    lines = []
    for r in by.get("missing", [])[:15]:
        sub = await session.get(Submission, r.submission_id)
        task = await session.get(Task, sub.task_id) if sub else None
        worker = await session.get(User, sub.user_id) if sub else None
        if not task or not worker:
            continue
        hours = int((S.utcnow() - sub.submitted_at).total_seconds() // 3600) if sub.submitted_at else 0
        ago = f"{hours // 24} дн. назад" if hours >= 48 else f"{hours} ч назад" if hours else "только что"
        lines.append(f"• №{task.id} «{h(S.staff_name(task)[:40])}» — {user_label(worker)}, сдал {ago}")
    if lines:
        more = len(by["missing"]) - 15
        text += "\n\n<b>Не найдены:</b>\n" + "\n".join(lines) + (f"\n…и ещё {more}" if more > 0 else "")
    text += T.AC_SUMMARY_TAIL.format(wait=int(await S.get_num(session, "review_wait_hours") or 72))
    btn = webapp_button("Открыть проверку", "staff/gates")
    await send_safe(bot, batch.user_id, text, reply_markup=_kb([btn]) if btn else None, sessionmaker=sessionmaker)


async def texts_out(bot: Bot, session, task: Task) -> None:
    """Менеджеру: в задании кончились тексты отзыва — его больше никто не возьмёт."""
    btn = webapp_button("Добавить тексты", f"staff/task/{task.id}")
    for chat in await report_recipients(session, task):
        await send_safe(bot, chat, T.TEXTS_OUT.format(title=h(S.staff_name(task))), reply_markup=_kb([btn]) if btn else None)
