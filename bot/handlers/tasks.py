"""Выбор и выполнение заданий пользователем."""
from __future__ import annotations

from aiogram import Bot, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from .. import keyboards as kb
from .. import services as S
from .. import texts as T
from ..db import Submission, Task
from ..filters import free_text
from ..states import UserForm
from ..utils import h, notify_staff, user_label

router = Router(name="tasks")
router.message.filter(F.chat.type == "private")


async def send_categories(message: Message, session, user) -> None:
    await S.log_event(session, user.id, "open_categories")
    cats = await S.categories_for_user(session, user.id)
    if not cats:
        await message.answer(T.NO_CATEGORIES, reply_markup=kb.back_menu())
        return
    await message.answer(T.CATEGORIES, reply_markup=kb.categories([(S.cat_key(c), c, n) for c, n in cats]))


@router.message(F.text == T.BTN_TASKS)
async def tasks_entry(message: Message, session, user, state: FSMContext):
    await state.clear()
    sub = await S.current_submission(session, user.id)
    if sub:
        task = await session.get(Task, sub.task_id)
        await message.answer(
            f"{T.TASK_BUSY}\n\nСейчас в работе: <b>{h(task.title)}</b>", reply_markup=kb.in_progress(sub.id)
        )
        return
    await send_categories(message, session, user)


@router.callback_query(F.data == "tasks")
async def cb_tasks(call: CallbackQuery, session, user):
    await call.answer()
    await call.message.delete()
    await send_categories(call.message, session, user)


@router.callback_query(F.data == "cat_na")
async def cb_cat_na(call: CallbackQuery):
    await call.answer("Сейчас здесь нет доступных заданий", show_alert=True)


@router.callback_query(F.data.startswith("cat:"))
async def cb_category(call: CallbackQuery, session, user):
    cat = await S.category_by_key(session, call.data.split(":", 1)[1])
    if not cat:
        await call.answer(T.TASK_LIST_EMPTY, show_alert=True)
        return
    tasks = await S.tasks_for_user(session, user.id, cat)
    await call.answer()
    if not tasks:
        await call.message.edit_text(T.TASK_LIST_EMPTY, reply_markup=kb.ikb([kb.ib("⬅️ Категории", "tasks")]))
        return
    await call.message.edit_text(
        T.TASK_LIST.format(cat=h(cat)),
        reply_markup=kb.task_list([(t.id, f"{t.title} · {S.fmt_money(t.price)}") for t in tasks]),
    )


@router.callback_query(F.data.startswith("task:"))
async def cb_task(call: CallbackQuery, session, user):
    task = await session.get(Task, int(call.data.split(":")[1]))
    if not task or not await S.task_available(session, task, user.id):
        await call.answer(T.TASK_UNAVAILABLE, show_alert=True)
        return
    await S.log_event(session, user.id, "view_task", task.id)
    await call.answer()
    await call.message.edit_text(
        T.TASK_CARD.format(
            title=h(task.title),
            description=h(task.description),
            price=S.fmt_money(task.price),
            duration=task.duration_min,
            proof=T.PROOF_NAMES[task.proof_type],
        ),
        reply_markup=kb.task_card(task.id, S.cat_key(task.category)),
    )


@router.callback_query(F.data.startswith("hide:"))
async def cb_hide(call: CallbackQuery, session, user):
    task_id = int(call.data.split(":")[1])
    await S.hide_task(session, user.id, task_id)
    await call.answer(T.TASK_HIDDEN)
    await call.message.delete()
    await send_categories(call.message, session, user)


@router.callback_query(F.data.startswith("start:"))
async def cb_start(call: CallbackQuery, session, user):
    sub, err = await S.start_task(session, user.id, int(call.data.split(":")[1]))
    if err == "busy":
        await call.answer(T.TASK_BUSY, show_alert=True)
        return
    if err:
        await call.answer(T.TASK_UNAVAILABLE, show_alert=True)
        return
    task = await session.get(Task, sub.task_id)
    timeout = int(await S.get_num(session, "task_timeout_min"))
    await call.answer()
    # Ссылки (например на Telegraph) в инструкции Telegram сделает кликабельными сам
    await call.message.edit_text(
        T.TASK_STARTED.format(instruction=h(task.instruction), timeout=timeout, proof=T.PROOF_NAMES[task.proof_type]),
        reply_markup=kb.in_progress(sub.id),
        disable_web_page_preview=False,
    )


@router.callback_query(F.data.startswith("giveup:"))
async def cb_giveup(call: CallbackQuery, session, user, state: FSMContext):
    sub = await session.get(Submission, int(call.data.split(":")[1]))
    if sub and sub.user_id == user.id:
        await S.cancel_submission(session, sub)
    await state.clear()
    await call.answer(T.TASK_CANCELLED)
    await call.message.edit_reply_markup(reply_markup=None)
    await send_categories(call.message, session, user)


@router.callback_query(F.data.startswith("proof:"))
async def cb_proof(call: CallbackQuery, session, user, state: FSMContext):
    sub = await session.get(Submission, int(call.data.split(":")[1]))
    if not sub or sub.user_id != user.id or sub.status != "in_progress":
        await call.answer(T.NO_ACTIVE_TASK, show_alert=True)
        return
    task = await session.get(Task, sub.task_id)
    await state.set_state(UserForm.proof)
    await state.update_data(sub_id=sub.id)
    await call.answer()
    await call.message.answer(T.SEND_PROOF.format(proof=T.PROOF_NAMES[task.proof_type]), reply_markup=kb.cancel())


async def handle_proof(message: Message, bot: Bot, session, user, state: FSMContext, sub: Submission) -> None:
    task = await session.get(Task, sub.task_id)
    file_id = message.photo[-1].file_id if message.photo else None
    text = message.text or message.caption
    err = await S.submit_proof(session, sub, task, file_id, text)
    if err == "wrong_type":
        await message.answer(T.PROOF_WRONG.format(proof=T.PROOF_NAMES[task.proof_type]))
        return
    if err and err.startswith("too_fast"):
        await message.answer(T.PROOF_TOO_FAST.format(sec=err.split(":")[1]))
        return
    if err:
        await state.clear()
        await message.answer(T.NO_ACTIVE_TASK)
        return
    await state.clear()
    await session.commit()
    days = int(await S.get_num(session, "review_days"))
    await message.answer(T.PROOF_OK.format(days=days, price=S.fmt_money(sub.reward)), reply_markup=kb.back_menu())
    caption = (
        f"📥 <b>Новый отчёт #{sub.id}</b>\nЗадание: {h(task.title)} · {S.fmt_money(sub.reward)}\n"
        f"Исполнитель: {user_label(user)}"
    )
    if sub.proof_text:
        caption += f"\n\n{h(sub.proof_text[:700])}"
    await notify_staff(
        bot,
        session,
        caption,
        kb.ikb([kb.ib("✅ Принять", f"m:ok:{sub.id}"), kb.ib("❌ Отклонить", f"m:no:{sub.id}")]),
        photo=sub.proof_file_id,
    )


@router.message(UserForm.proof, F.photo | free_text)
async def proof_in_state(message: Message, bot: Bot, session, user, state: FSMContext):
    data = await state.get_data()
    sub = await session.get(Submission, data.get("sub_id", 0))
    if not sub or sub.user_id != user.id:
        await state.clear()
        await message.answer(T.NO_ACTIVE_TASK)
        return
    await handle_proof(message, bot, session, user, state, sub)


@router.message(F.photo)
async def photo_without_button(message: Message, bot: Bot, session, user, state: FSMContext):
    """Скриншот прислали без кнопки «Отправить отчёт»: если есть задание в работе, считаем отчётом."""
    sub = await S.current_submission(session, user.id)
    if not sub:
        await message.answer(T.NO_ACTIVE_TASK)
        return
    await handle_proof(message, bot, session, user, state, sub)
