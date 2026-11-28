"""Панель менеджера: управление заданиями, модерация отчётов, последние отчёты."""
from __future__ import annotations

from aiogram import Bot, F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message
from sqlalchemy import case, select

from .. import keyboards as kb
from .. import services as S
from .. import texts as T
from ..db import Submission, Task, User, Withdrawal
from ..filters import StaffFilter, free_text
from ..states import AdminForm, TaskForm
from ..utils import h, send_safe, user_label

router = Router(name="admin_tasks")
router.message.filter(StaffFilter())
router.callback_query.filter(StaffFilter())

STATUS_ICONS = {"active": "🟢", "draft": "📝", "archived": "🗄"}
STATUS_NAMES = {"active": "опубликовано", "draft": "черновик", "archived": "в архиве"}
PAGE = 10

FIELDS = {
    # field: (название, тип)
    "title": ("Название", "text"),
    "category": ("Категория", "text"),
    "description": ("Описание", "text"),
    "instruction": ("Инструкция", "text"),
    "price": ("Цена, ₽", "money"),
    "duration_min": ("Время выполнения, мин", "int"),
    "daily_limit": ("Лимит в день (0 = без лимита)", "int"),
    "total_limit": ("Общий лимит (0 = без лимита)", "int"),
    "repeat_hours": ("Интервал повтора, ч (0 = один раз)", "int"),
    "min_seconds": ("Мин. время между шагами, сек", "int"),
}
TEXT_LIMITS = {"title": 128, "category": 64, "description": 1500, "instruction": 3000}
QUICK_REASONS = ["Не по инструкции", "Скриншот не подходит", "Дубликат отчёта", "Неполный ответ"]


# ------------------------------------------------------------------ панель


@router.message(Command("admin"))
@router.message(F.text == T.BTN_PANEL)
async def cmd_panel(message: Message, session, is_admin: bool, state: FSMContext):
    await state.clear()
    await message.answer("🛠 <b>Панель управления</b>", reply_markup=await panel_kb(session, is_admin))


async def panel_kb(session, is_admin: bool):
    pending_wd = len((await session.execute(select(Withdrawal.id).where(Withdrawal.status == "pending"))).all())
    return kb.panel(is_admin, await S.count_for_review(session), pending_wd)


@router.callback_query(F.data == "a:panel")
async def cb_panel(call: CallbackQuery, session, is_admin: bool, state: FSMContext):
    await state.clear()
    await call.answer()
    await call.message.answer("🛠 <b>Панель управления</b>", reply_markup=await panel_kb(session, is_admin))


# ------------------------------------------------------------------ список и карточка задания


@router.callback_query(F.data.startswith("a:tasks:"))
async def cb_tasks(call: CallbackQuery, session):
    page = int(call.data.split(":")[2])
    order = case({"active": 0, "draft": 1, "archived": 2}, value=Task.status)
    tasks = (
        await session.execute(select(Task).order_by(order, Task.id.desc()).offset(page * PAGE).limit(PAGE + 1))
    ).scalars().all()
    rows = [
        [kb.ib(f"{STATUS_ICONS[t.status]} {t.title} · {S.fmt_money(t.price)}", f"a:t:{t.id}")] for t in tasks[:PAGE]
    ]
    nav = []
    if page > 0:
        nav.append(kb.ib("◀️", f"a:tasks:{page - 1}"))
    if len(tasks) > PAGE:
        nav.append(kb.ib("▶️", f"a:tasks:{page + 1}"))
    rows += [nav, [kb.ib("➕ Добавить задание", "a:tnew")], [kb.ib("⬅️ В панель", "a:panel")]]
    await call.answer()
    await call.message.answer(
        "📋 <b>Задания</b>\n🟢 опубликовано · 📝 черновик · 🗄 архив", reply_markup=kb.ikb(*rows)
    )


async def task_view(session, task: Task) -> tuple[str, object]:
    st = await S.task_stats(session, task.id)
    text = (
        f"{STATUS_ICONS[task.status]} <b>{h(task.title)}</b> (#{task.id}, {STATUS_NAMES[task.status]})\n"
        f"Категория: {h(task.category)}\n"
        f"Цена: <b>{S.fmt_money(task.price)}</b> · ~{task.duration_min} мин · отчёт: {T.PROOF_NAMES[task.proof_type]}\n"
        f"Лимит в день: {task.daily_limit or '∞'} · общий: {task.total_limit or '∞'}\n"
        f"Повтор: {f'раз в {task.repeat_hours} ч' if task.repeat_hours else 'один раз'} · "
        f"мин. между шагами: {task.min_seconds} сек\n\n"
        f"<b>Описание:</b>\n{h(task.description)}\n\n<b>Инструкция:</b>\n{h(task.instruction)}\n\n"
        f"📊 Взяли: {st['taken']} (сегодня {st['today']}) · прислали: {st['sent']} · "
        f"принято: {st['approved']} · отклонено: {st['rejected']} · ждут: {st['pending']}\n"
        f"Процент выполнения: <b>{st['completion']}%</b>"
    )
    status_btns = []
    if task.status != "active":
        status_btns.append(kb.ib("🟢 Опубликовать", f"a:ts:{task.id}:active"))
    if task.status != "draft":
        status_btns.append(kb.ib("📝 В черновик", f"a:ts:{task.id}:draft"))
    if task.status != "archived":
        status_btns.append(kb.ib("🗄 В архив", f"a:ts:{task.id}:archived"))
    field_btns = [kb.ib(f"✏️ {name.split(',')[0].split(' (')[0]}", f"a:te:{task.id}:{key}") for key, (name, _) in FIELDS.items()]
    rows = [field_btns[i : i + 2] for i in range(0, len(field_btns), 2)]
    rows.append([kb.ib(f"📎 Отчёт: {T.PROOF_NAMES[task.proof_type]}", f"a:tp:{task.id}")])
    rows.append(status_btns)
    rows.append([kb.ib("⬅️ К заданиям", "a:tasks:0")])
    return text, kb.ikb(*rows)


async def send_task_view(message: Message, session, task_id: int) -> None:
    task = await session.get(Task, task_id)
    text, markup = await task_view(session, task)
    await message.answer(text[:4000], reply_markup=markup)


@router.callback_query(F.data.startswith("a:t:"))
async def cb_task(call: CallbackQuery, session):
    await call.answer()
    await send_task_view(call.message, session, int(call.data.split(":")[2]))


@router.callback_query(F.data.startswith("a:ts:"))
async def cb_task_status(call: CallbackQuery, session):
    _, _, tid, status = call.data.split(":")
    task = await session.get(Task, int(tid))
    task.status = status
    await session.flush()
    await call.answer(f"Статус: {STATUS_NAMES[status]}")
    text, markup = await task_view(session, task)
    await call.message.edit_text(text[:4000], reply_markup=markup)


@router.callback_query(F.data.startswith("a:tp:"))
async def cb_task_proof(call: CallbackQuery, session):
    task = await session.get(Task, int(call.data.split(":")[2]))
    order = ["photo", "text", "any"]
    task.proof_type = order[(order.index(task.proof_type) + 1) % 3]
    await session.flush()
    await call.answer()
    text, markup = await task_view(session, task)
    await call.message.edit_text(text[:4000], reply_markup=markup)


@router.callback_query(F.data.startswith("a:te:"))
async def cb_task_edit(call: CallbackQuery, state: FSMContext):
    _, _, tid, field = call.data.split(":")
    await state.set_state(TaskForm.edit_value)
    await state.update_data(task_id=int(tid), field=field)
    await call.answer()
    await call.message.answer(f"Новое значение для «{FIELDS[field][0]}»:", reply_markup=kb.cancel("a:panel"))


def parse_field(field: str, text: str):
    kind = FIELDS[field][1]
    text = text.strip()
    if kind == "int":
        return int(text) if text.isdigit() else None
    if kind == "money":
        value = S.parse_money(text)
        return value if value is not None and value > 0 else None
    return text[: TEXT_LIMITS[field]] if text else None


@router.message(TaskForm.edit_value, free_text)
async def task_edit_value(message: Message, session, state: FSMContext):
    data = await state.get_data()
    value = parse_field(data["field"], message.text)
    if value is None:
        await message.answer("Некорректное значение, попробуй ещё раз.", reply_markup=kb.cancel("a:panel"))
        return
    task = await session.get(Task, data["task_id"])
    setattr(task, data["field"], value)
    await session.flush()
    await state.clear()
    await message.answer("✅ Сохранено")
    await send_task_view(message, session, task.id)


# ------------------------------------------------------------------ мастер создания


@router.callback_query(F.data == "a:tnew")
async def cb_new(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await state.set_state(TaskForm.title)
    await call.answer()
    await call.message.answer("➕ <b>Новое задание</b>\n\nШаг 1/8. Название задания:", reply_markup=kb.cancel("a:panel"))


@router.message(TaskForm.title, free_text)
async def new_title(message: Message, session, state: FSMContext):
    await state.update_data(title=message.text.strip()[:128])
    await state.set_state(TaskForm.category)
    cats = await S.active_categories(session)
    rows = [[kb.ib(c, f"a:tcat:{S.cat_key(c)}")] for c in cats[:10]]
    rows.append([kb.ib("✖️ Отмена", "a:panel")])
    await message.answer(
        "Шаг 2/8. Категория: выбери существующую или напиши новую (например «Оценка дизайна»).",
        reply_markup=kb.ikb(*rows),
    )


async def _after_category(message: Message, state: FSMContext, category: str):
    await state.update_data(category=category[:64])
    await state.set_state(TaskForm.description)
    await message.answer("Шаг 3/8. Короткое описание для карточки задания:", reply_markup=kb.cancel("a:panel"))


@router.callback_query(TaskForm.category, F.data.startswith("a:tcat:"))
async def new_category_btn(call: CallbackQuery, session, state: FSMContext):
    cat = await S.category_by_key(session, call.data.split(":")[2])
    await call.answer()
    await _after_category(call.message, state, cat or "Разное")


@router.message(TaskForm.category, free_text)
async def new_category_text(message: Message, state: FSMContext):
    await _after_category(message, state, message.text.strip())


@router.message(TaskForm.description, free_text)
async def new_description(message: Message, state: FSMContext):
    await state.update_data(description=message.text.strip()[:1500])
    await state.set_state(TaskForm.instruction)
    await message.answer(
        "Шаг 4/8. Инструкция, которую человек увидит после «Начать». Можно вставить ссылку на статью Telegraph.",
        reply_markup=kb.cancel("a:panel"),
    )


@router.message(TaskForm.instruction, free_text)
async def new_instruction(message: Message, state: FSMContext):
    await state.update_data(instruction=message.text.strip()[:3000])
    await state.set_state(TaskForm.price)
    await message.answer("Шаг 5/8. Цена за выполнение, ₽ (например 100):", reply_markup=kb.cancel("a:panel"))


@router.message(TaskForm.price, free_text)
async def new_price(message: Message, state: FSMContext):
    price = S.parse_money(message.text)
    if price is None or price <= 0:
        await message.answer("Нужна сумма больше нуля, например 100.")
        return
    await state.update_data(price=str(price))
    await state.set_state(TaskForm.proof_type)
    await message.answer(
        "Шаг 6/8. Что присылает исполнитель в отчёте?",
        reply_markup=kb.ikb(
            [kb.ib("🖼 Скриншот", "a:tpt:photo"), kb.ib("✍️ Текст", "a:tpt:text"), kb.ib("Любое", "a:tpt:any")]
        ),
    )


@router.callback_query(TaskForm.proof_type, F.data.startswith("a:tpt:"))
async def new_proof(call: CallbackQuery, state: FSMContext):
    await state.update_data(proof_type=call.data.split(":")[2])
    await state.set_state(TaskForm.daily_limit)
    await call.answer()
    await call.message.answer("Шаг 7/8. Сколько раз в день задание можно выдать всем вместе? (0 = без лимита)")


@router.message(TaskForm.daily_limit, free_text)
async def new_daily(message: Message, state: FSMContext):
    if not message.text.strip().isdigit():
        await message.answer("Нужно целое число, например 50 или 0.")
        return
    await state.update_data(daily_limit=int(message.text))
    await state.set_state(TaskForm.repeat_hours)
    await message.answer(
        "Шаг 8/8. Через сколько часов один и тот же человек может сделать задание снова? "
        "(0 = только один раз, 24 = раз в сутки)"
    )


@router.message(TaskForm.repeat_hours, free_text)
async def new_repeat(message: Message, session, user, state: FSMContext):
    if not message.text.strip().isdigit():
        await message.answer("Нужно целое число, например 24 или 0.")
        return
    data = await state.get_data()
    await state.clear()
    task = Task(
        title=data["title"],
        category=data["category"],
        description=data["description"],
        instruction=data["instruction"],
        price=S.parse_money(data["price"]),
        proof_type=data["proof_type"],
        daily_limit=data["daily_limit"],
        repeat_hours=int(message.text),
        status="draft",
        created_by=user.id,
    )
    session.add(task)
    await session.flush()
    await message.answer("✅ Задание создано как черновик. Проверь и нажми «Опубликовать».")
    await send_task_view(message, session, task.id)


# ------------------------------------------------------------------ модерация


async def review_caption(session, sub: Submission) -> str:
    task = await session.get(Task, sub.task_id)
    worker = await session.get(User, sub.user_id)
    text = (
        f"📥 <b>Отчёт #{sub.id}</b>\nЗадание: {h(task.title)} · {S.fmt_money(sub.reward)}\n"
        f"Исполнитель: {user_label(worker)}\n"
        f"Начал: {S.to_local(sub.started_at):%d.%m %H:%M} · прислал: {S.to_local(sub.submitted_at):%d.%m %H:%M}"
    )
    if sub.proof_text:
        text += f"\n\n{h(sub.proof_text[:700])}"
    return text


def review_kb(sub_id: int, in_queue: bool):
    rows = [[kb.ib("✅ Принять", f"m:ok:{sub_id}"), kb.ib("❌ Отклонить", f"m:no:{sub_id}")]]
    if in_queue:
        rows.append([kb.ib("⏭ Пропустить", f"a:mod:{sub_id}"), kb.ib("⬅️ В панель", "a:panel")])
    return kb.ikb(*rows)


async def send_next_review(message: Message, session, after_id: int) -> None:
    sub = await S.next_for_review(session, after_id)
    if not sub:
        await message.answer("🎉 Очередь модерации пуста.", reply_markup=kb.to_panel())
        return
    caption = await review_caption(session, sub)
    left = await S.count_for_review(session)
    caption += f"\n\nВ очереди: {left}"
    if sub.proof_file_id:
        await message.answer_photo(sub.proof_file_id, caption=caption[:1024], reply_markup=review_kb(sub.id, True))
    else:
        await message.answer(caption[:4000], reply_markup=review_kb(sub.id, True))


@router.callback_query(F.data.startswith("a:mod:"))
async def cb_mod(call: CallbackQuery, session):
    await call.answer()
    await send_next_review(call.message, session, int(call.data.split(":")[2]))


async def mark_message(call: CallbackQuery, suffix: str) -> None:
    try:
        if call.message.photo:
            await call.message.edit_caption(caption=((call.message.html_text or "") + suffix)[:1024], reply_markup=None)
        else:
            await call.message.edit_text(((call.message.html_text or "") + suffix)[:4000], reply_markup=None)
    except Exception:  # noqa: BLE001  сообщение могло быть уже изменено
        pass


async def notify_review(bot: Bot, session, sessionmaker, result: S.ReviewResult, approved: bool) -> None:
    sub = result.submission
    task = await session.get(Task, sub.task_id)
    if approved:
        await send_safe(bot, sub.user_id, T.APPROVED.format(title=h(task.title), amount=S.fmt_money(sub.reward)), sessionmaker=sessionmaker)
        for p in result.payouts:
            if p.kind in ("ref_l1", "ref_l2"):
                level = 1 if p.kind == "ref_l1" else 2
                await send_safe(bot, p.user_id, T.REF_PAYOUT.format(amount=S.fmt_money(p.amount), level=level), sessionmaker=sessionmaker)
    else:
        text = T.REJECTED.format(
            title=h(task.title),
            reason=T.REJECT_REASON.format(reason=h(sub.reject_reason)) if sub.reject_reason else "",
        )
        for p in result.payouts:
            text += T.REJECT_BONUS.format(amount=S.fmt_money(p.amount))
        await send_safe(bot, sub.user_id, text, sessionmaker=sessionmaker)


@router.callback_query(F.data.startswith("m:ok:"))
async def cb_approve(call: CallbackQuery, bot: Bot, session, sessionmaker, user):
    sub_id = int(call.data.split(":")[2])
    result = await S.approve_submission(session, sub_id, user.id)
    if not result.ok:
        await call.answer("Этот отчёт уже обработан", show_alert=True)
        await mark_message(call, "\n\n(уже обработан)")
        return
    await session.commit()
    await call.answer("✅ Принято")
    await mark_message(call, f"\n\n✅ Принят: {h(user.full_name)}")
    await notify_review(bot, session, sessionmaker, result, approved=True)
    if call.message.chat.type == "private":
        await send_next_review(call.message, session, sub_id)


@router.callback_query(F.data.startswith("m:no:"))
async def cb_reject(call: CallbackQuery):
    sub_id = int(call.data.split(":")[2])
    rows = [[kb.ib(r, f"m:rr:{sub_id}:{i}")] for i, r in enumerate(QUICK_REASONS)]
    rows.append([kb.ib("✍️ Своя причина", f"m:rc:{sub_id}"), kb.ib("Без причины", f"m:rr:{sub_id}:-1")])
    await call.answer()
    await call.message.edit_reply_markup(reply_markup=kb.ikb(*rows))


async def do_reject(call_or_msg, bot: Bot, session, sessionmaker, user, sub_id: int, reason: str) -> bool:
    result = await S.reject_submission(session, sub_id, user.id, reason)
    if not result.ok:
        return False
    await session.commit()
    await notify_review(bot, session, sessionmaker, result, approved=False)
    return True


@router.callback_query(F.data.startswith("m:rr:"))
async def cb_reject_quick(call: CallbackQuery, bot: Bot, session, sessionmaker, user):
    _, _, sid, idx = call.data.split(":")
    reason = QUICK_REASONS[int(idx)] if int(idx) >= 0 else ""
    if not await do_reject(call, bot, session, sessionmaker, user, int(sid), reason):
        await call.answer("Этот отчёт уже обработан", show_alert=True)
        await mark_message(call, "\n\n(уже обработан)")
        return
    await call.answer("❌ Отклонено")
    await mark_message(call, f"\n\n❌ Отклонён: {h(user.full_name)}" + (f" · {h(reason)}" if reason else ""))
    if call.message.chat.type == "private":
        await send_next_review(call.message, session, int(sid))


@router.callback_query(F.data.startswith("m:rc:"))
async def cb_reject_custom(call: CallbackQuery, state: FSMContext):
    await state.set_state(AdminForm.reject_reason)
    await state.update_data(sub_id=int(call.data.split(":")[2]))
    await call.answer()
    await call.message.edit_reply_markup(reply_markup=None)
    await call.message.answer("Напиши причину отказа (в группе: ответом на это сообщение):")


@router.message(AdminForm.reject_reason, free_text)
async def reject_reason(message: Message, bot: Bot, session, sessionmaker, user, state: FSMContext):
    data = await state.get_data()
    await state.clear()
    ok = await do_reject(message, bot, session, sessionmaker, user, data["sub_id"], message.text.strip())
    await message.answer("❌ Отклонено, исполнитель уведомлён." if ok else "Этот отчёт уже обработан.")
    if message.chat.type == "private":
        await send_next_review(message, session, data["sub_id"])


# ------------------------------------------------------------------ последние отчёты


@router.callback_query(F.data == "a:recent")
async def cb_recent(call: CallbackQuery, session):
    subs = await S.recent_reviewed(session, 10)
    lines = []
    for s in subs:
        task = await session.get(Task, s.task_id)
        worker = await session.get(User, s.user_id)
        reviewer = await session.get(User, s.reviewer_id) if s.reviewer_id else None
        lines.append(
            f"{T.SUB_STATUSES[s.status]} #{s.id} · {h(task.title)} · {S.fmt_money(s.reward)}\n"
            f"   {user_label(worker)} · {S.to_local(s.reviewed_at):%d.%m %H:%M}"
            f" · проверил {h(reviewer.full_name) if reviewer else '—'}"
            + (f"\n   причина: {h(s.reject_reason)}" if s.reject_reason else "")
        )
    await call.answer()
    await call.message.answer(
        "📜 <b>Последние проверенные отчёты</b>\n\n" + ("\n\n".join(lines) or "Пока пусто."),
        reply_markup=kb.to_panel(),
    )
