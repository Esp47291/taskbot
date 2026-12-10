"""Админ-панель: выводы, пользователи, рассылки, напоминалки, настройки, аналитика, обращения."""
from __future__ import annotations

import asyncio

from aiogram import Bot, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message
from sqlalchemy import select

from .. import keyboards as kb
from .. import notify
from .. import services as S
from .. import texts as T
from ..db import Reminder, Submission, Task, Ticket, User, Withdrawal
from ..filters import StaffFilter, free_text, not_menu
from ..states import AdminForm
from ..utils import broadcast_copy, h, send_safe, user_label

router = Router(name="admin")
router.message.filter(StaffFilter(admin_only=True))
router.callback_query.filter(StaffFilter(admin_only=True))

WEEKDAYS = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]


# ------------------------------------------------------------------ заявки на вывод


@router.callback_query(F.data == "a:wd")
async def cb_withdrawals(call: CallbackQuery, session):
    rows = (
        await session.execute(select(Withdrawal).where(Withdrawal.status == "pending").order_by(Withdrawal.id).limit(20))
    ).scalars().all()
    await call.answer()
    if not rows:
        await call.message.answer("Ожидающих заявок нет.", reply_markup=kb.to_panel())
        return
    for w in rows:
        u = await session.get(User, w.user_id)
        text = (f"💸 <b>Заявка #{w.id}</b> от {S.to_local(w.created_at):%d.%m %H:%M}\n{user_label(u)}\n"
                f"Сумма: <b>{S.fmt_money(w.amount)}</b>\nРеквизиты: <code>{h(w.details)}</code>")
        parts = await S.withdrawal_parts(session, w.id)
        mine = next((p for p in parts if not p.payer_id and p.status == "pending"), None)
        if w.method == "card" and any(p.payer_id for p in parts):
            # на карту менеджеры платят сами — админ отмечает только свою часть
            text += "\n\nКто платит:\n" + await notify.parts_text(session, parts)
            row = [kb.ib("✅ Моя часть выплачена", f"mp:pay:{mine.id}")] if mine else []
            markup = kb.ikb(row + [kb.ib("❌ Отклонить", f"a:wdrej:{w.id}")])
        else:
            markup = kb.ikb([kb.ib("✅ Выплачено", f"a:wdpay:{w.id}"), kb.ib("❌ Отклонить", f"a:wdrej:{w.id}")])
        await call.message.answer(text, reply_markup=markup)


@router.callback_query(F.data.startswith("a:wdpay:") | F.data.startswith("a:wdrej:"))
async def cb_withdraw_process(call: CallbackQuery, bot: Bot, session, sessionmaker, user):
    paid = call.data.startswith("a:wdpay:")
    w_id = int(call.data.split(":")[2])
    if not paid and any(p.status in S.PART_DONE for p in await S.withdrawal_parts(session, w_id)):
        await call.answer("Менеджер уже перевёл свою часть — целиком отклонить нельзя. Напиши исполнителю.", show_alert=True)
        return
    w = await S.process_withdrawal(session, w_id, user.id, paid)
    if not w:
        await call.answer("Заявка уже обработана", show_alert=True)
        await call.message.edit_reply_markup(reply_markup=None)
        return
    await session.commit()
    mark = "✅ Выплачено" if paid else "❌ Отклонено, деньги возвращены"
    await call.answer(mark)
    await call.message.edit_text(f"{call.message.html_text}\n\n{mark} · {h(user.full_name)}", reply_markup=None)
    text = (T.WITHDRAW_PAID if paid else T.WITHDRAW_REJECTED).format(amount=S.fmt_money(w.amount))
    await send_safe(bot, w.user_id, text, reply_markup=notify.wallet_kb(), sessionmaker=sessionmaker)
    if paid:
        await notify.parts_owed(bot, session, sessionmaker, w)


# ------------------------------------------------------------------ пользователи


@router.callback_query(F.data == "a:users")
async def cb_users(call: CallbackQuery, state: FSMContext):
    await state.set_state(AdminForm.user_search)
    await call.answer()
    await call.message.answer("Пришли ID или @username пользователя:", reply_markup=kb.cancel("a:panel"))


async def user_card(session, u: User) -> tuple[str, object]:
    st = await S.user_stats(session, u.id)
    ref = await session.get(User, u.referrer_id) if u.referrer_id else None
    flags = []
    if u.is_banned:
        flags.append("⛔️ заблокирован")
    if u.bot_blocked:
        flags.append("🔕 заблокировал бота")
    text = (
        f"👤 {user_label(u)}\nРоль: {u.role}" + (f" · {' · '.join(flags)}" if flags else "") + "\n"
        f"Регистрация: {S.to_local(u.created_at):%d.%m.%Y} · активность: {S.to_local(u.last_active_at):%d.%m %H:%M}\n"
        f"Пригласил: {user_label(ref) if ref else '—'}\n\n"
        f"💰 Баланс: <b>{S.fmt_money(u.balance)}</b>\n"
        f"Заработано: {S.fmt_money(st['earned_tasks'])} · с рефералов: {S.fmt_money(st['earned_refs'])} · "
        f"выведено: {S.fmt_money(st['withdrawn'])}\n"
        f"Отчёты: ✅ {st['approved']} · ❌ {st['rejected']} · ⏳ {st['pending']}\n"
        f"Рефералы: 1 ур. {st['ref_l1']} · 2 ур. {st['ref_l2']}\n"
        f"Реквизиты: {h(u.payout_details) if u.payout_details else '—'}"
    )
    markup = kb.ikb(
        [kb.ib("➕ Баланс", f"a:ub:{u.id}:+"), kb.ib("➖ Баланс", f"a:ub:{u.id}:-")],
        [kb.ib("✉️ Написать", f"a:um:{u.id}")],
        [
            kb.ib("✅ Разблокировать" if u.is_banned else "⛔️ Заблокировать", f"a:uban:{u.id}"),
            kb.ib("Снять менеджера" if u.role == "manager" else "Сделать менеджером", f"a:umgr:{u.id}"),
        ],
        [kb.ib("⬅️ В панель", "a:panel")],
    )
    return text, markup


@router.message(AdminForm.user_search, free_text)
async def user_search(message: Message, session, state: FSMContext):
    u = await S.find_user(session, message.text)
    if not u:
        await message.answer("Не нашёл. Пришли ID или @username ещё раз.", reply_markup=kb.cancel("a:panel"))
        return
    await state.clear()
    text, markup = await user_card(session, u)
    await message.answer(text, reply_markup=markup)


@router.callback_query(F.data.startswith("a:u:"))
async def cb_user(call: CallbackQuery, session):
    u = await session.get(User, int(call.data.split(":")[2]))
    await call.answer()
    text, markup = await user_card(session, u)
    await call.message.answer(text, reply_markup=markup)


@router.callback_query(F.data.startswith("a:uban:") | F.data.startswith("a:umgr:"))
async def cb_user_toggle(call: CallbackQuery, session):
    u = await session.get(User, int(call.data.split(":")[2]))
    if call.data.startswith("a:uban:"):
        u.is_banned = not u.is_banned
    elif u.role != "admin":
        u.role = "user" if u.role == "manager" else "manager"
    await session.flush()
    await call.answer("Готово")
    text, markup = await user_card(session, u)
    await call.message.edit_text(text, reply_markup=markup)


@router.callback_query(F.data.startswith("a:ub:"))
async def cb_user_balance(call: CallbackQuery, state: FSMContext):
    _, _, uid, sign = call.data.split(":")
    await state.set_state(AdminForm.balance_amount)
    await state.update_data(uid=int(uid), sign=sign)
    await call.answer()
    await call.message.answer(
        f"Сумма, которую {'начислить' if sign == '+' else 'списать'}, и через пробел комментарий:\n"
        "например <code>50 бонус за активность</code>",
        reply_markup=kb.cancel("a:panel"),
    )


@router.message(AdminForm.balance_amount, free_text)
async def user_balance_amount(message: Message, bot: Bot, session, sessionmaker, state: FSMContext):
    data = await state.get_data()
    parts = message.text.strip().split(maxsplit=1)
    amount = S.parse_money(parts[0])
    if amount is None or amount <= 0:
        await message.answer("Нужна положительная сумма, например 50.", reply_markup=kb.cancel("a:panel"))
        return
    comment = parts[1] if len(parts) > 1 else "Корректировка администратором"
    if data["sign"] == "-":
        amount = -amount
    await state.clear()
    u = await S.change_balance(session, data["uid"], amount, "admin_adjust", comment)
    await session.commit()
    verb = "Начислено" if amount > 0 else "Списано"
    await send_safe(bot, u.id, f"💰 {verb} {S.fmt_money(abs(amount))}: {h(comment)}", sessionmaker=sessionmaker)
    text, markup = await user_card(session, u)
    await message.answer(f"✅ {verb} {S.fmt_money(abs(amount))}")
    await message.answer(text, reply_markup=markup)


@router.callback_query(F.data.startswith("a:um:"))
async def cb_user_message(call: CallbackQuery, state: FSMContext):
    await state.set_state(AdminForm.message_user)
    await state.update_data(uid=int(call.data.split(":")[2]))
    await call.answer()
    await call.message.answer("Пришли сообщение для пользователя (текст, фото, видео):", reply_markup=kb.cancel("a:panel"))


@router.message(AdminForm.message_user, not_menu)
async def user_message(message: Message, bot: Bot, state: FSMContext):
    data = await state.get_data()
    await state.clear()
    try:
        await bot.copy_message(data["uid"], message.chat.id, message.message_id)
        await message.answer("✅ Отправлено", reply_markup=kb.to_panel())
    except Exception as e:  # noqa: BLE001
        await message.answer(f"Не доставлено: {h(str(e))}", reply_markup=kb.to_panel())


# ------------------------------------------------------------------ обращения


@router.callback_query(F.data.startswith("a:tans:"))
async def cb_ticket_answer(call: CallbackQuery, state: FSMContext):
    await state.set_state(AdminForm.ticket_answer)
    await state.update_data(tid=int(call.data.split(":")[2]))
    await call.answer()
    await call.message.answer("Напиши ответ на обращение (в группе: ответом на это сообщение):", reply_markup=kb.cancel("a:panel"))


@router.message(AdminForm.ticket_answer, free_text)
async def ticket_answer(message: Message, bot: Bot, session, sessionmaker, state: FSMContext):
    data = await state.get_data()
    await state.clear()
    t = await session.get(Ticket, data["tid"])
    await S.ticket_add(session, t, message.from_user.id, message.text, from_admin=True)
    await session.commit()
    ok = await notify.ticket_answer(bot, sessionmaker, t, message.text)
    await message.answer("✅ Ответ отправлен" if ok else "Пользователь заблокировал бота, ответ не доставлен")


@router.message(AdminForm.ticket_answer, F.photo)
async def ticket_answer_photo(message: Message, bot: Bot, session, sessionmaker, state: FSMContext):
    """Ответ на обращение с фото (подпись — текст ответа)."""
    from .. import images as IMG
    data = await state.get_data()
    await state.clear()
    t = await session.get(Ticket, data["tid"])
    buf = await bot.download(message.photo[-1].file_id)
    try:
        photo_id = await IMG.store_photo(session, buf.getvalue(), message.from_user.id)
    except ValueError:
        await message.answer("Не получилось прочитать фото, пришли другое")
        return
    await S.ticket_add(session, t, message.from_user.id, message.caption or "", from_admin=True, photo_id=photo_id)
    await session.commit()
    ok = await notify.ticket_answer(bot, sessionmaker, t, message.caption or "📷 Фото")
    await message.answer("✅ Ответ отправлен" if ok else "Пользователь заблокировал бота, ответ не доставлен")


# ------------------------------------------------------------------ просроченные проверки: решает админ


OVERDUE_REASONS = ["Не по инструкции", "Скриншот не подходит", "Неполный ответ", "Задание не выполнено"]


async def _overdue_sub(call: CallbackQuery, session) -> Submission | None:
    sub = await session.get(Submission, int(call.data.split(":")[2]))
    if not sub or sub.status != "submitted":
        await call.answer("Этот отчёт уже проверили", show_alert=True)
        try:
            await call.message.edit_reply_markup(reply_markup=None)
        except Exception:  # noqa: BLE001
            pass
        return None
    return sub


async def _overdue_done(call: CallbackQuery, note: str) -> None:
    try:
        await call.message.edit_text(f"{call.message.html_text}\n\n{note}", reply_markup=None)
    except Exception:  # noqa: BLE001
        pass


@router.callback_query(F.data.startswith("sr:ok:"))
async def cb_overdue_ok(call: CallbackQuery, bot: Bot, session, sessionmaker, user):
    sub = await _overdue_sub(call, session)
    if not sub:
        return
    result = await S.approve_submission(session, sub.id, user.id)
    if not result.ok:
        await call.answer("Этот отчёт уже проверили", show_alert=True)
        return
    await session.commit()
    await call.answer("✅ Принято")
    await _overdue_done(call, f"✅ Принят: {h(user.full_name)}")
    await notify.review_result(bot, session, sessionmaker, result, approved=True)


@router.callback_query(F.data.startswith("sr:no:"))
async def cb_overdue_no(call: CallbackQuery, session):
    sub = await _overdue_sub(call, session)
    if not sub:
        return
    rows = [[kb.ib(r, f"sr:rr:{sub.id}:{i}")] for i, r in enumerate(OVERDUE_REASONS)]
    rows.append([kb.ib("Без причины", f"sr:rr:{sub.id}:-1"), kb.ib("⬅️ Назад", f"sr:back:{sub.id}")])
    await call.answer("Почему отклоняешь?")
    await call.message.edit_reply_markup(reply_markup=kb.ikb(*rows))


@router.callback_query(F.data.startswith("sr:back:"))
async def cb_overdue_back(call: CallbackQuery, session):
    sub = await _overdue_sub(call, session)
    if not sub:
        return
    _, markup = await notify.overdue_review(session, sub, 0)
    await call.answer()
    await call.message.edit_reply_markup(reply_markup=markup)


@router.callback_query(F.data.startswith("sr:rr:"))
async def cb_overdue_reject(call: CallbackQuery, bot: Bot, session, sessionmaker, user):
    sub = await _overdue_sub(call, session)
    if not sub:
        return
    idx = int(call.data.split(":")[3])
    reason = OVERDUE_REASONS[idx] if 0 <= idx < len(OVERDUE_REASONS) else ""
    result = await S.reject_submission(session, sub.id, user.id, reason)
    if not result.ok:
        await call.answer("Этот отчёт уже проверили", show_alert=True)
        return
    await session.commit()
    await call.answer("❌ Отклонено")
    await _overdue_done(call, f"❌ Отклонён: {h(user.full_name)}" + (f" · {h(reason)}" if reason else ""))
    await notify.review_result(bot, session, sessionmaker, result, approved=False)


@router.callback_query(F.data.startswith("sr:nudge:"))
async def cb_overdue_nudge(call: CallbackQuery, bot: Bot, session, sessionmaker):
    sub = await _overdue_sub(call, session)
    if not sub:
        return
    task = await session.get(Task, sub.task_id)
    owner = await session.get(User, task.created_by) if task.created_by else None
    if not owner or owner.role != "manager":
        await call.answer("Это твоё задание — менеджера нет", show_alert=True)
        return
    worker = await session.get(User, sub.user_id)
    S.snooze_review(sub, 24)  # если менеджер так и не проверит — спросим тебя снова через сутки
    await session.commit()
    hours = int((S.utcnow() - (sub.submitted_at or sub.started_at)).total_seconds() // 3600)
    btn = notify.webapp_button("📋 Открыть проверку", "staff/reviews")
    ok = await send_safe(bot, owner.id, T.REVIEW_NUDGE.format(title=h(task.title), worker=user_label(worker), hours=hours),
                         reply_markup=notify._kb([btn]) if btn else None, sessionmaker=sessionmaker)
    await call.answer("🔔 Напомнили менеджеру" if ok else "Менеджер заблокировал бота", show_alert=not ok)
    await _overdue_done(call, "🔔 Напомнили менеджеру. Если не проверит — спрошу тебя снова через сутки.")


@router.callback_query(F.data.startswith("sr:wait:"))
async def cb_overdue_wait(call: CallbackQuery, session):
    sub = await _overdue_sub(call, session)
    if not sub:
        return
    S.snooze_review(sub, 24)
    await session.commit()
    await call.answer("⏳ Подождём сутки")
    await _overdue_done(call, "⏳ Ждём ещё сутки. Если отчёт так и не проверят — спрошу снова.")


# ------------------------------------------------------------------ рассылка


@router.callback_query(F.data == "a:bc")
async def cb_broadcast(call: CallbackQuery, state: FSMContext):
    await state.set_state(AdminForm.broadcast)
    await call.answer()
    await call.message.answer(
        "📣 Пришли сообщение для рассылки всем пользователям (текст, фото или видео с подписью).",
        reply_markup=kb.cancel("a:panel"),
    )


@router.message(AdminForm.broadcast, not_menu)
async def broadcast_preview(message: Message, bot: Bot, session, state: FSMContext):
    n = len(await S.broadcast_targets(session))
    await state.update_data(chat_id=message.chat.id, msg_id=message.message_id)
    await state.set_state(AdminForm.broadcast_confirm)
    await message.answer("Предпросмотр 👇")
    await bot.copy_message(message.chat.id, message.chat.id, message.message_id)
    await message.answer(
        f"Отправить {n} пользователям?",
        reply_markup=kb.ikb([kb.ib("🚀 Отправить", "a:bcgo"), kb.ib("✖️ Отмена", "a:panel")]),
    )


@router.callback_query(AdminForm.broadcast_confirm, F.data == "a:bcgo")
async def broadcast_go(call: CallbackQuery, bot: Bot, session, sessionmaker, state: FSMContext):
    data = await state.get_data()
    await state.clear()
    ids = await S.broadcast_targets(session)
    await call.answer("Рассылка запущена")
    await call.message.edit_text(f"🚀 Рассылка на {len(ids)} пользователей запущена. Пришлю итог.")

    async def run():
        ok, fail = await broadcast_copy(bot, sessionmaker, ids, data["chat_id"], data["msg_id"])
        await bot.send_message(call.from_user.id, f"📣 Рассылка завершена: доставлено {ok}, не доставлено {fail}.")

    asyncio.create_task(run())


# ------------------------------------------------------------------ напоминалки


def reminder_line(r: Reminder) -> str:
    when = f"каждый день в {r.time}" if r.kind == "daily" else f"по {WEEKDAYS[r.weekday]} в {r.time}"
    return f"{'🟢' if r.is_active else '⚪️'} #{r.id} {when}\n{h(r.text[:120])}"


@router.callback_query(F.data == "a:rem")
async def cb_reminders(call: CallbackQuery, session):
    rows = (await session.execute(select(Reminder).order_by(Reminder.id))).scalars().all()
    await call.answer()
    for r in rows:
        await call.message.answer(
            reminder_line(r),
            reply_markup=kb.ikb(
                [kb.ib("Выключить" if r.is_active else "Включить", f"a:remt:{r.id}"), kb.ib("🗑 Удалить", f"a:remd:{r.id}")]
            ),
        )
    await call.message.answer(
        f"⏰ <b>Напоминалки</b> (время по {S.TZ.key}). Всего: {len(rows)}",
        reply_markup=kb.ikb([kb.ib("➕ Ежедневная", "a:remk:daily")], [kb.ib("➕ Еженедельная", "a:remk:weekly")], [kb.ib("⬅️ В панель", "a:panel")]),
    )


@router.callback_query(F.data.startswith("a:remt:") | F.data.startswith("a:remd:"))
async def cb_reminder_toggle(call: CallbackQuery, session):
    r = await session.get(Reminder, int(call.data.split(":")[2]))
    if not r:
        await call.answer()
        return
    if call.data.startswith("a:remd:"):
        await session.delete(r)
        await call.answer("Удалено")
        await call.message.delete()
        return
    r.is_active = not r.is_active
    await session.flush()
    await call.answer()
    await call.message.edit_text(
        reminder_line(r),
        reply_markup=kb.ikb(
            [kb.ib("Выключить" if r.is_active else "Включить", f"a:remt:{r.id}"), kb.ib("🗑 Удалить", f"a:remd:{r.id}")]
        ),
    )


@router.callback_query(F.data.startswith("a:remk:"))
async def cb_reminder_kind(call: CallbackQuery, state: FSMContext):
    kind = call.data.split(":")[2]
    await call.answer()
    if kind == "weekly":
        await call.message.answer(
            "День недели:", reply_markup=kb.ikb([kb.ib(d, f"a:remw:{i}") for i, d in enumerate(WEEKDAYS)])
        )
        return
    await state.set_state(AdminForm.reminder_time)
    await state.update_data(kind="daily", weekday=None)
    await call.message.answer("Время отправки ЧЧ:ММ, например 12:00:", reply_markup=kb.cancel("a:panel"))


@router.callback_query(F.data.startswith("a:remw:"))
async def cb_reminder_weekday(call: CallbackQuery, state: FSMContext):
    await state.set_state(AdminForm.reminder_time)
    await state.update_data(kind="weekly", weekday=int(call.data.split(":")[2]))
    await call.answer()
    await call.message.answer("Время отправки ЧЧ:ММ, например 12:00:", reply_markup=kb.cancel("a:panel"))


def parse_time(text: str) -> str | None:
    try:
        hh, mm = text.strip().replace(".", ":").split(":")
        if 0 <= int(hh) < 24 and 0 <= int(mm) < 60:
            return f"{int(hh):02d}:{int(mm):02d}"
    except ValueError:
        pass
    return None


@router.message(AdminForm.reminder_time, free_text)
async def reminder_time(message: Message, state: FSMContext):
    t = parse_time(message.text)
    if not t:
        await message.answer("Формат ЧЧ:ММ, например 09:30.")
        return
    await state.update_data(time=t)
    await state.set_state(AdminForm.reminder_text)
    await message.answer("Текст напоминалки:", reply_markup=kb.cancel("a:panel"))


@router.message(AdminForm.reminder_text, free_text)
async def reminder_text(message: Message, session, state: FSMContext):
    data = await state.get_data()
    await state.clear()
    r = Reminder(text=message.html_text[:3500], kind=data["kind"], weekday=data["weekday"], time=data["time"])
    session.add(r)
    await session.flush()
    await message.answer("✅ Напоминалка добавлена\n\n" + reminder_line(r), reply_markup=kb.to_panel())


# ------------------------------------------------------------------ настройки


@router.callback_query(F.data == "a:set")
async def cb_settings(call: CallbackQuery, session):
    lines = []
    for key, label in S.SETTING_LABELS.items():
        val = await S.get_setting(session, key)
        short = val if len(val) <= 40 else val[:40] + "…"
        lines.append(f"<b>{label}</b>: {h(short) or '—'}")
    rows = [[kb.ib(label, f"a:sk:{key}")] for key, label in S.SETTING_LABELS.items()]
    rows.append([kb.ib("⬅️ В панель", "a:panel")])
    await call.answer()
    await call.message.answer("⚙️ <b>Настройки</b>\n\n" + "\n".join(lines), reply_markup=kb.ikb(*rows))


SETTING_HINTS = {
    "channel": "@username канала или его ID (-100…). Бот должен быть админом канала. «-» = выключить подписку.",
    "channel_link": "Ссылка-приглашение (для закрытого канала). «-» = очистить.",
    "support_contact": "Например @my_manager. «-» = очистить.",
    "work_username": "Ник второго аккаунта, например @team_work. Исполнители увидят его вместо твоего. «-» = очистить.",
    "welcome_text": "Можно HTML-разметку: <b>жирный</b>, <i>курсив</i>.",
    "help_text": "Можно HTML-разметку.",
}


@router.callback_query(F.data.startswith("a:sk:"))
async def cb_setting_key(call: CallbackQuery, session, state: FSMContext):
    key = call.data.split(":")[2]
    await state.set_state(AdminForm.setting_value)
    await state.update_data(key=key)
    current = await S.get_setting(session, key)
    await call.answer()
    await call.message.answer(
        f"<b>{S.SETTING_LABELS[key]}</b>\nСейчас: {h(current) or '—'}\n\n{h(SETTING_HINTS.get(key, 'Пришли новое значение.'))}",
        reply_markup=kb.cancel("a:panel"),
    )


@router.message(AdminForm.setting_value, free_text)
async def setting_value(message: Message, session, state: FSMContext):
    key = (await state.get_data())["key"]
    value = message.html_text if key in ("welcome_text", "help_text") else message.text.strip()
    if value == "-":
        value = ""
    if key in S.NUMERIC_SETTINGS:
        num = S.parse_money(value)
        if num is None or num < 0 or (key.endswith("percent") and num > 100):
            await message.answer("Нужно неотрицательное число (проценты до 100).")
            return
        value = format(num.normalize(), "f")
    await S.set_setting(session, key, value)
    await state.clear()
    await message.answer(f"✅ «{S.SETTING_LABELS[key]}» сохранено", reply_markup=kb.ikb([kb.ib("⚙️ К настройкам", "a:set")]))


# ------------------------------------------------------------------ аналитика


@router.callback_query(F.data == "a:stats")
async def cb_stats(call: CallbackQuery, session):
    a = await S.analytics_summary(session)
    subs = a["subs"]
    last = await S.last_users(session, 5)
    text = (
        "📊 <b>Аналитика</b>\n\n"
        f"👥 Пользователей: <b>{a['users_total']}</b> · сегодня +{a['users_today']} · за 7 дней +{a['users_7d']}\n"
        f"Активны за 24 ч: {a['active_24h']} · за 7 дней: {a['active_7d']}\n"
        f"Пришли по рефералке: {a['by_ref']} · заблокировали бота: {a['blocked_bot']}\n\n"
        f"📝 Отчёты: в работе {subs.get('in_progress', 0)} · на проверке {subs.get('submitted', 0)} · "
        f"принято {subs.get('approved', 0)} · отклонено {subs.get('rejected', 0)} · "
        f"просрочено {subs.get('expired', 0)} · отменено {subs.get('cancelled', 0)}\n\n"
        f"💰 Начислено за задания: {S.fmt_money(a['paid_tasks'])} · рефералам: {S.fmt_money(a['paid_refs'])}\n"
        f"Выплачено: {S.fmt_money(a['withdrawn'])} · в заявках: {S.fmt_money(a['pending_withdraw'])}\n"
        f"На балансах: {S.fmt_money(a['on_balances'])}\n\n"
        "🆕 Последние пользователи:\n" + "\n".join(f"• {user_label(u)} {S.to_local(u.created_at):%d.%m %H:%M}" for u in last)
    )
    await call.answer()
    await call.message.answer(
        text,
        reply_markup=kb.ikb(
            [kb.ib("Воронка 7 дн", "a:fun:7"), kb.ib("30 дн", "a:fun:30"), kb.ib("Всё время", "a:fun:0")],
            [kb.ib("⬅️ В панель", "a:panel")],
        ),
    )


@router.callback_query(F.data.startswith("a:fun:"))
async def cb_funnel(call: CallbackQuery, session):
    days = int(call.data.split(":")[2]) or None
    steps = await S.funnel(session, days)
    first = steps[0][1] or 1
    lines, prev = [], None
    for label, n in steps:
        conv = f" · {round(n / prev * 100)}% от пред." if prev else ""
        lines.append(f"<b>{n}</b> {label} ({round(n / first * 100)}%{conv})")
        prev = n or None
    period = f"за {days} дн." if days else "за всё время"
    await call.answer()
    await call.message.answer(
        f"🔻 <b>Воронка {period}</b>\nПользователи, пришедшие {period}, и сколько из них дошло до шага:\n\n"
        + "\n".join(lines),
        reply_markup=kb.to_panel(),
    )
