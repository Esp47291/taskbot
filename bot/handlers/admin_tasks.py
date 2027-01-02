"""Панель менеджера: управление заданиями, модерация отчётов, последние отчёты."""
from __future__ import annotations

from aiogram import Bot, F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InputMediaPhoto, Message
from sqlalchemy import case, select

from .. import keyboards as kb
from .. import services as S
from .. import texts as T
from ..db import Submission, Task, User, Withdrawal
from ..filters import StaffFilter, free_text
from ..states import AdminForm, TaskForm
from .. import gates as G
from .. import notify
from ..config import settings
from ..utils import h, user_label

router = Router(name="admin_tasks")
router.message.filter(StaffFilter())
router.callback_query.filter(StaffFilter())

STATUS_ICONS = {"active": "🟢", "draft": "📝", "archived": "🗄"}
STATUS_NAMES = {"active": "опубликовано", "draft": "черновик", "archived": "архив"}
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
REVISE_REASONS = ["Пришли другой скриншот", "Скриншот целиком, не обрезая", "Ответь подробнее", "Не та страница, проверь ссылку"]


# ------------------------------------------------------------------ панель


@router.message(Command("admin"))
@router.message(F.text == T.BTN_PANEL)
async def cmd_panel(message: Message, session, user, is_admin: bool, state: FSMContext):
    await state.clear()
    await message.answer(panel_title(is_admin), reply_markup=await panel_kb(session, user, is_admin))


def panel_title(is_admin: bool) -> str:
    extra = ""
    if settings.WEBAPP_URL:
        extra = "\n\nУдобнее в приложении: кнопка «Открыть» внизу чата → раздел «Панель»."
    return ("🛠 <b>Панель администратора</b>" if is_admin else "🛠 <b>Панель менеджера</b>\nВы видите только свои задания и отчёты по ним.") + extra


async def panel_kb(session, user, is_admin: bool):
    pending_wd = len((await session.execute(select(Withdrawal.id).where(Withdrawal.status == "pending"))).all())
    owner = S.review_scope(user, settings.admin_ids)
    return kb.panel(is_admin, await S.count_for_review(session, owner_id=owner), pending_wd)


async def own_task(call: CallbackQuery, session, user, task_id: int) -> Task | None:
    task = await session.get(Task, task_id)
    if not S.can_manage_task(user, task, settings.admin_ids):
        await call.answer("Это задание другого менеджера", show_alert=True)
        return None
    return task


@router.callback_query(F.data == "a:panel")
async def cb_panel(call: CallbackQuery, session, user, is_admin: bool, state: FSMContext):
    await state.clear()
    await call.answer()
    await call.message.answer(panel_title(is_admin), reply_markup=await panel_kb(session, user, is_admin))


# ------------------------------------------------------------------ список и карточка задания


@router.callback_query(F.data.startswith("a:tasks:"))
async def cb_tasks(call: CallbackQuery, session, user):
    page = int(call.data.split(":")[2])
    order = case({"active": 0, "draft": 1}, value=Task.status, else_=2)
    q = select(Task).where(Task.status != "deleted")
    owner = S.owner_scope(user, settings.admin_ids)
    if owner is not None:
        q = q.where(Task.created_by == owner)
    tasks = (
        await session.execute(q.order_by(order, Task.id.desc()).offset(page * PAGE).limit(PAGE + 1))
    ).scalars().all()
    rows = [
        [kb.ib(f"{STATUS_ICONS.get(t.status, '📝')} {t.title} · {S.fmt_money(t.price)}", f"a:t:{t.id}")] for t in tasks[:PAGE]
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
    steps = await S.get_steps(session, task)
    owner = await session.get(User, task.created_by) if task.created_by else None
    text = (
        f"{STATUS_ICONS.get(task.status, '📝')} <b>{h(task.title)}</b> (#{task.id}, {STATUS_NAMES.get(task.status, 'черновик')})\n"
        f"Категория: {h(task.category)} · автор: {h(owner.full_name) if owner else '—'}\n"
        f"Этапов: {len(steps)}" + (" (этапы редактируются в приложении)" if len(steps) > 1 else "") + "\n"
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
async def cb_task(call: CallbackQuery, session, user):
    if not await own_task(call, session, user, int(call.data.split(":")[2])):
        return
    await call.answer()
    await send_task_view(call.message, session, int(call.data.split(":")[2]))


@router.callback_query(F.data.startswith("a:ts:"))
async def cb_task_status(call: CallbackQuery, session, user):
    _, _, tid, status = call.data.split(":")
    if status not in STATUS_NAMES:
        await call.answer()
        return
    task = await own_task(call, session, user, int(tid))
    if not task:
        return
    task.status = status
    await session.flush()
    await call.answer(f"Статус: {STATUS_NAMES[status]}")
    text, markup = await task_view(session, task)
    await call.message.edit_text(text[:4000], reply_markup=markup)


@router.callback_query(F.data.startswith("a:tp:"))
async def cb_task_proof(call: CallbackQuery, session, user):
    task = await own_task(call, session, user, int(call.data.split(":")[2]))
    if not task:
        return
    order = ["photo", "text", "any"]
    task.proof_type = order[(order.index(task.proof_type) + 1) % 3]
    await session.flush()
    await call.answer()
    text, markup = await task_view(session, task)
    await call.message.edit_text(text[:4000], reply_markup=markup)


@router.callback_query(F.data.startswith("a:te:"))
async def cb_task_edit(call: CallbackQuery, session, user, state: FSMContext):
    _, _, tid, field = call.data.split(":")
    if not await own_task(call, session, user, int(tid)):
        return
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


def review_kb(sub: Submission, in_queue: bool, photos: int = 0):
    sub_id = sub.id
    rows = [[kb.ib("✅ Принять", f"m:ok:{sub_id}"), kb.ib("❌ Отклонить", f"m:no:{sub_id}")],
            [kb.ib("↩️ На доработку", f"m:rv:{sub_id}")]]
    extra = [kb.ib("✉️ Исполнителю", f"msg:r:{sub.task_id}:{sub.user_id}")]
    if photos > 1:
        extra.insert(0, kb.ib(f"📷 Все скриншоты ({photos})", f"m:ph:{sub_id}"))
    rows.append(extra)
    if in_queue:
        rows.append([kb.ib("⏭ Пропустить", f"a:mod:{sub_id}"), kb.ib("⬅️ В панель", "a:panel")])
    return kb.ikb(*rows)


async def send_next_review(message: Message, session, user, after_id: int) -> None:
    owner = S.review_scope(user, settings.admin_ids)  # админу — только свои; отчёты менеджеров в приложении
    sub = await S.next_for_review(session, after_id, owner_id=owner)
    if not sub:
        await message.answer("🎉 Очередь модерации пуста.", reply_markup=kb.to_panel())
        return
    caption = await review_caption(session, sub)
    left = await S.count_for_review(session, owner_id=owner)
    steps = await S.submission_steps(session, sub.id)
    photos = sum(1 for s in steps if s.proof_file_id)
    caption += f"\n\nЭтапов: {len(steps)} · скриншотов: {photos} · в очереди: {left}"
    if sub.proof_file_id:
        await message.answer_photo(sub.proof_file_id, caption=caption[:1024], reply_markup=review_kb(sub, True, photos))
    else:
        await message.answer(caption[:4000], reply_markup=review_kb(sub, True, photos))


@router.callback_query(F.data.startswith("a:mod:"))
async def cb_mod(call: CallbackQuery, session, user):
    await call.answer()
    await send_next_review(call.message, session, user, int(call.data.split(":")[2]))


async def can_review(session, user, sub_id: int) -> bool:
    sub = await session.get(Submission, sub_id)
    task = await session.get(Task, sub.task_id) if sub else None
    return S.can_manage_task(user, task, settings.admin_ids)


@router.callback_query(F.data.startswith("m:ph:"))
async def cb_photos(call: CallbackQuery, bot: Bot, session, user):
    sub_id = int(call.data.split(":")[2])
    if not await can_review(session, user, sub_id):
        await call.answer("Нет доступа", show_alert=True)
        return
    steps = [s for s in await S.submission_steps(session, sub_id) if s.proof_file_id]
    await call.answer()
    for i in range(0, len(steps), 10):
        chunk = steps[i : i + 10]
        await bot.send_media_group(
            call.message.chat.id,
            [InputMediaPhoto(media=s.proof_file_id, caption=f"Этап {s.position + 1}: {s.title}"[:1024]) for s in chunk],
        )


async def slot_kb(session, sub_id: int):
    """После отказа: место вернулось в ленту — кнопкой можно его закрыть (и вернуть обратно)."""
    sub = await session.get(Submission, sub_id)
    task = await session.get(Task, sub.task_id) if sub else None
    if not task or not task.total_limit or not (sub.no_refill or await S.refill_kind(session, task, sub) == "slot"):
        return None
    return kb.ikb([kb.ib("↩️ Вернуть место в ленту", f"m:nf:{sub_id}:0") if sub.no_refill
                   else kb.ib("🚫 Не публиковать место заново", f"m:nf:{sub_id}:1")])


@router.callback_query(F.data.startswith("m:nf:"))
async def cb_close_slot(call: CallbackQuery, session, user):
    _, _, sid, on = call.data.split(":")
    if not await can_review(session, user, int(sid)):
        await call.answer("Это отчёт по заданию другого менеджера", show_alert=True)
        return
    if not await S.close_slot(session, await session.get(Submission, int(sid)), on == "1"):
        await call.answer("Отчёт уже не отклонён", show_alert=True)
        return
    await call.answer("Место закрыто: никто его больше не возьмёт" if on == "1" else "Место снова в ленте")
    await call.message.edit_reply_markup(reply_markup=await slot_kb(session, int(sid)))


async def mark_message(call: CallbackQuery, suffix: str, markup=None) -> None:
    try:
        if call.message.photo:
            await call.message.edit_caption(caption=((call.message.html_text or "") + suffix)[:1024], reply_markup=markup)
        else:
            await call.message.edit_text(((call.message.html_text or "") + suffix)[:4000], reply_markup=markup)
    except Exception:  # noqa: BLE001  сообщение могло быть уже изменено
        pass


@router.callback_query(F.data.startswith("m:ok:"))
async def cb_approve(call: CallbackQuery, bot: Bot, session, sessionmaker, user):
    sub_id = int(call.data.split(":")[2])
    if not await can_review(session, user, sub_id):
        await call.answer("Это отчёт по заданию другого менеджера", show_alert=True)
        return
    result = await S.approve_submission(session, sub_id, user.id)
    if not result.ok:
        await call.answer("Этот отчёт уже обработан", show_alert=True)
        await mark_message(call, "\n\n(уже обработан)")
        return
    await session.commit()
    await call.answer("✅ Принято")
    await mark_message(call, f"\n\n✅ Принят: {h(user.full_name)}")
    await notify.review_result(bot, session, sessionmaker, result, approved=True)
    if call.message.chat.type == "private":
        await send_next_review(call.message, session, user, sub_id)


@router.callback_query(F.data.startswith("m:no:"))
async def cb_reject(call: CallbackQuery):
    sub_id = int(call.data.split(":")[2])
    rows = [[kb.ib(r, f"m:rr:{sub_id}:{i}")] for i, r in enumerate(QUICK_REASONS)]
    rows.append([kb.ib("✍️ Своя причина", f"m:rc:{sub_id}"), kb.ib("Без причины", f"m:rr:{sub_id}:-1")])
    await call.answer()
    await call.message.edit_reply_markup(reply_markup=kb.ikb(*rows))


async def do_reject(call_or_msg, bot: Bot, session, sessionmaker, user, sub_id: int, reason: str) -> bool:
    if not await can_review(session, user, sub_id):
        return False
    result = await S.reject_submission(session, sub_id, user.id, reason)
    if not result.ok:
        return False
    await session.commit()
    await notify.review_result(bot, session, sessionmaker, result, approved=False)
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
    await mark_message(call, f"\n\n❌ Отклонён: {h(user.full_name)}" + (f" · {h(reason)}" if reason else ""),
                       await slot_kb(session, int(sid)))
    if call.message.chat.type == "private":
        await send_next_review(call.message, session, user, int(sid))


@router.callback_query(F.data.startswith("m:ar:"))
async def cb_reject_auto(call: CallbackQuery, bot: Bot, session, sessionmaker, user):
    """«Рекомендую отклонить» → одной кнопкой, с причиной из автопроверки (её и увидит исполнитель)."""
    from .. import reviewcheck as RC
    sid = int(call.data.split(":")[2])
    if not await can_review(session, user, sid):
        await call.answer("Это отчёт по заданию другого менеджера", show_alert=True)
        return
    sub = await session.get(Submission, sid)
    chk, _ = await RC.last_check(session, sid)
    reason = RC.reject_why(chk, sub, await RC.similarity(session), float(await S.get_num(session, "review_wait_hours") or 72))
    if not reason:
        await call.answer("Повода отклонять уже нет: отчёт решён или автопроверка передумала. Открой отчёт", show_alert=True)
        return
    if not await do_reject(call, bot, session, sessionmaker, user, sid, reason):
        await call.answer("Этот отчёт уже обработан", show_alert=True)
        await mark_message(call, "\n\n(уже обработан)")
        return
    await call.answer("❌ Отклонено")
    await mark_message(call, f"\n\n❌ Отклонён: {h(user.full_name)}", await slot_kb(session, sid))
    if call.message.chat.type == "private":
        await send_next_review(call.message, session, user, sid)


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
    await message.answer("❌ Отклонено, исполнитель уведомлён." if ok else "Этот отчёт уже обработан.",
                         reply_markup=await slot_kb(session, data["sub_id"]) if ok else None)
    if message.chat.type == "private":
        await send_next_review(message, session, user, data["sub_id"])


# ------------------------------------------------------------------ на доработку: вернуть один этап


def revise_reasons_kb(sub_id: int, step: int):
    rows = [[kb.ib(r, f"m:rq:{sub_id}:{step}:{i}")] for i, r in enumerate(REVISE_REASONS)]
    rows.append([kb.ib("✍️ Свой комментарий", f"m:rw:{sub_id}:{step}"), kb.ib("Без комментария", f"m:rq:{sub_id}:{step}:-1")])
    rows.append([kb.ib("⬅️ Назад", f"m:rx:{sub_id}")])
    return kb.ikb(*rows)


@router.callback_query(F.data.startswith("m:rv:"))
async def cb_revise(call: CallbackQuery, session, user):
    """Какой этап вернуть. Один этап — сразу к комментарию."""
    sub_id = int(call.data.split(":")[2])
    sub = await session.get(Submission, sub_id)
    if not sub or not await can_review(session, user, sub_id):
        await call.answer("Нет доступа", show_alert=True)
        return
    if sub.status != "submitted":
        await call.answer("Этот отчёт уже обработан", show_alert=True)
        return
    if sub.revisions >= S.REVISION_LIMIT:
        await call.answer(f"Уже возвращали {sub.revisions} раза — прими или отклони отчёт", show_alert=True)
        return
    steps = await S.get_steps(session, await session.get(Task, sub.task_id))
    await call.answer()
    if len(steps) <= 1:
        await call.message.edit_reply_markup(reply_markup=revise_reasons_kb(sub_id, 0))
        return
    rows = [[kb.ib(f"Этап {i + 1}: {st.title}"[:60], f"m:rs:{sub_id}:{i}")] for i, st in enumerate(steps)]
    rows.append([kb.ib("⬅️ Назад", f"m:rx:{sub_id}")])
    await call.message.edit_reply_markup(reply_markup=kb.ikb(*rows))


@router.callback_query(F.data.startswith("m:rs:"))
async def cb_revise_step(call: CallbackQuery):
    _, _, sid, step = call.data.split(":")
    await call.answer(f"Этап {int(step) + 1}: что поправить?")
    await call.message.edit_reply_markup(reply_markup=revise_reasons_kb(int(sid), int(step)))


@router.callback_query(F.data.startswith("m:rx:"))
async def cb_revise_back(call: CallbackQuery, session):
    sub = await session.get(Submission, int(call.data.split(":")[2]))
    await call.answer()
    if sub:
        photos = sum(1 for s in await S.submission_steps(session, sub.id) if s.proof_file_id)
        await call.message.edit_reply_markup(reply_markup=review_kb(sub, False, photos))


async def do_revise(bot: Bot, session, sessionmaker, user, sub_id: int, step: int, note: str) -> str | None:
    """Вернуть этап; None — получилось, иначе текст, почему нет."""
    if not await can_review(session, user, sub_id):
        return "Это отчёт по заданию другого менеджера"
    sub, err = await S.return_for_revision(session, sub_id, user.id, step, note)
    if err == "too_many_revisions":
        return f"Уже возвращали {S.REVISION_LIMIT} раза — прими или отклони отчёт"
    if err == "short_text":
        return "Комментарий слишком короткий"
    if err:
        return "Этот отчёт уже обработан"
    await session.commit()
    await notify.revision(bot, session, sessionmaker, sub)
    return None


@router.callback_query(F.data.startswith("m:rq:"))
async def cb_revise_quick(call: CallbackQuery, bot: Bot, session, sessionmaker, user):
    _, _, sid, step, idx = call.data.split(":")
    note = REVISE_REASONS[int(idx)] if int(idx) >= 0 else ""
    err = await do_revise(bot, session, sessionmaker, user, int(sid), int(step), note)
    if err:
        await call.answer(err, show_alert=True)
        return
    await call.answer("↩️ Вернули на доработку")
    await mark_message(call, f"\n\n↩️ На доработку, этап {int(step) + 1}: {h(user.full_name)}" + (f" · {h(note)}" if note else ""))
    if call.message.chat.type == "private":
        await send_next_review(call.message, session, user, int(sid))


@router.callback_query(F.data.startswith("m:rw:"))
async def cb_revise_custom(call: CallbackQuery, state: FSMContext):
    _, _, sid, step = call.data.split(":")
    await state.set_state(AdminForm.revise_note)
    await state.update_data(sub_id=int(sid), step=int(step))
    await call.answer()
    await call.message.edit_reply_markup(reply_markup=None)
    await call.message.answer(f"Что поправить на этапе {int(step) + 1}? Напиши комментарий (в группе: ответом на это сообщение):")


@router.message(AdminForm.revise_note, free_text)
async def revise_note(message: Message, bot: Bot, session, sessionmaker, user, state: FSMContext):
    data = await state.get_data()
    await state.clear()
    err = await do_revise(bot, session, sessionmaker, user, data["sub_id"], data["step"], message.text.strip())
    await message.answer(err or f"↩️ Этап {data['step'] + 1} вернули на доработку, исполнитель уведомлён.")
    if message.chat.type == "private" and not err:
        await send_next_review(message, session, user, data["sub_id"])


# ------------------------------------------------------------------ выплаты менеджеров


@router.callback_query(F.data.startswith("mp:pay:"))
async def cb_part_paid(call: CallbackQuery, bot: Bot, session, sessionmaker, user, is_admin: bool):
    """Менеджер перевёл исполнителю свою часть (или админ — свою / за менеджера)."""
    part, w, done, err = await S.pay_part(session, int(call.data.split(":")[2]), user, is_admin)
    if err:
        await call.answer({"forbidden": "Это не твоя выплата", "not_found": "Выплата не найдена"}.get(err, "Уже отмечено"),
                          show_alert=True)
        return
    await session.commit()
    await call.answer("✅ Отмечено")
    mark = "\n\n✅ Выплачено" + (" за менеджера — он должен тебе" if part.status == "owed" else "")
    try:
        await call.message.edit_text(f"{call.message.html_text}{mark}", reply_markup=None)
    except Exception:  # noqa: BLE001
        pass
    await notify.part_paid(bot, session, sessionmaker, part, w, done)


# ------------------------------------------------------------------ последние отчёты


@router.callback_query(F.data == "a:recent")
async def cb_recent(call: CallbackQuery, session, user):
    subs = await S.recent_reviewed(session, 10, owner_id=S.review_scope(user, settings.admin_ids))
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


# ------------------------------------------------------------------ проверка этапа до следующего

GATE_ERR = {"forbidden": "Это задание другого менеджера", "already_reviewed": "Этот этап уже проверен или задание закрыто"}
GATE_DONE = {"ok": "✅ Этап принят", "redo": "↩️ Вернул переделать", "reject": "❌ Задание отклонено"}


async def gate_do(call: CallbackQuery, bot: Bot, session, sessionmaker, user, sub_id: int, action: str, note: str) -> None:
    err = await G.decide(bot, session, sessionmaker, user, sub_id, action, note)
    if err:
        await call.answer(GATE_ERR.get(err, "Не получилось"), show_alert=True)
        await mark_message(call, "\n\n(уже проверен)")
        return
    await call.answer(GATE_DONE[action])
    await mark_message(call, f"\n\n{GATE_DONE[action]}: {h(user.full_name)}" + (f" · {h(note)}" if note else ""))


def gate_reasons_kb(sub_id: int, kind: str):
    """kind: re — переделать (подсказки как у доработки), no — отклонить задание."""
    reasons = REVISE_REASONS if kind == "re" else QUICK_REASONS
    rows = [[kb.ib(r, f"g:{kind}q:{sub_id}:{i}")] for i, r in enumerate(reasons)]
    rows.append([kb.ib("✍️ Свой комментарий", f"g:{kind}w:{sub_id}"), kb.ib("Без комментария", f"g:{kind}q:{sub_id}:-1")])
    rows.append([kb.ib("⬅️ Назад", f"g:back:{sub_id}")])
    return kb.ikb(*rows)


@router.callback_query(F.data.startswith("g:"))
async def cb_gate(call: CallbackQuery, bot: Bot, session, sessionmaker, user, state: FSMContext):
    parts = call.data.split(":")
    kind, sub_id = parts[1], int(parts[2])
    if kind == "ok":
        await gate_do(call, bot, session, sessionmaker, user, sub_id, "ok", "")
    elif kind in ("re", "no"):
        await call.answer("Что не так с этапом?" if kind == "re" else "Почему отклоняешь задание?")
        await call.message.edit_reply_markup(reply_markup=gate_reasons_kb(sub_id, kind))
    elif kind == "back":
        sub = await session.get(Submission, sub_id)
        await call.answer()
        if sub:
            await call.message.edit_reply_markup(reply_markup=notify.gate_kb(sub, await session.get(Task, sub.task_id)))
    elif kind in ("req", "noq"):
        i = int(parts[3])
        reasons = REVISE_REASONS if kind == "req" else QUICK_REASONS
        note = reasons[i] if 0 <= i < len(reasons) else ""
        await gate_do(call, bot, session, sessionmaker, user, sub_id, "redo" if kind == "req" else "reject", note)
    elif kind in ("rew", "now"):
        await state.set_state(AdminForm.gate_note)
        await state.update_data(sub_id=sub_id, action="redo" if kind == "rew" else "reject")
        await call.answer()
        await call.message.edit_reply_markup(reply_markup=None)
        await call.message.answer("Напиши комментарий исполнителю (в группе: ответом на это сообщение):")
    else:
        await call.answer()


@router.message(AdminForm.gate_note, free_text)
async def gate_note(message: Message, bot: Bot, session, sessionmaker, user, state: FSMContext):
    data = await state.get_data()
    await state.clear()
    err = await G.decide(bot, session, sessionmaker, user, data["sub_id"], data["action"], message.text.strip())
    await message.answer(GATE_ERR.get(err, "Не получилось") if err else GATE_DONE[data["action"]] + ", исполнитель уведомлён.")
