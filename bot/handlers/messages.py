"""Переписка исполнителя и менеджера по заданию + оценка менеджера. Работает и без Mini App."""
from __future__ import annotations

from aiogram import Bot, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from .. import keyboards as kb
from .. import notify
from .. import services as S
from .. import texts as T
from ..config import settings
from ..db import Task
from ..filters import free_text
from ..states import UserForm

router = Router(name="messages")


def can_write(user, task: Task | None, worker_id: int) -> bool:
    if task is None:
        return False
    return user.id == worker_id or S.can_manage_task(user, task, settings.admin_ids)


@router.callback_query(F.data.startswith("msg:r:"))
async def cb_reply(call: CallbackQuery, session, user, state: FSMContext):
    _, _, task_id, worker_id = call.data.split(":")
    task = await session.get(Task, int(task_id))
    if not can_write(user, task, int(worker_id)):
        await call.answer("Нет доступа к этой переписке", show_alert=True)
        return
    await state.set_state(UserForm.message)
    await state.update_data(task_id=int(task_id), worker_id=int(worker_id))
    await call.answer()
    # отвечаем в личку: из служебной группы сообщение уйдёт в личный чат с ботом
    await call.bot.send_message(user.id, f"✉️ Задание «{task.title}»\n{T.MSG_ASK}", reply_markup=kb.cancel(), parse_mode=None)


@router.message(UserForm.message, free_text, F.chat.type == "private")
async def msg_text(message: Message, bot: Bot, session, sessionmaker, user, state: FSMContext):
    data = await state.get_data()
    await state.clear()
    task = await session.get(Task, data["task_id"])
    if not can_write(user, task, data["worker_id"]):
        await message.answer("Нет доступа к этой переписке")
        return
    msg = await S.add_message(session, task.id, data["worker_id"], user.id, message.text)
    await session.commit()
    await notify.relay_message(bot, session, sessionmaker, msg, task, user)
    await message.answer(T.MSG_SENT)


@router.message(UserForm.message, F.photo, F.chat.type == "private")
async def msg_photo(message: Message, bot: Bot, session, sessionmaker, user, state: FSMContext):
    """Фото в переписке прямо из чата с ботом (подпись — текст сообщения)."""
    from .. import images as IMG
    data = await state.get_data()
    await state.clear()
    task = await session.get(Task, data["task_id"])
    if not can_write(user, task, data["worker_id"]):
        await message.answer("Нет доступа к этой переписке")
        return
    buf = await bot.download(message.photo[-1].file_id)
    try:
        photo_id = await IMG.store_photo(session, buf.getvalue(), user.id)
    except ValueError:
        await message.answer("Не получилось прочитать фото, пришли другое")
        return
    msg = await S.add_message(session, task.id, data["worker_id"], user.id, message.caption or "", photo_id=photo_id)
    await session.commit()
    await notify.relay_message(bot, session, sessionmaker, msg, task, user)
    await message.answer(T.MSG_SENT)


@router.callback_query(F.data.startswith("rate:"))
async def cb_rate(call: CallbackQuery, session, user):
    _, sub_id, stars = call.data.split(":")
    ok = await S.rate_manager(session, int(sub_id), user.id, int(stars))
    await call.answer(T.RATED if ok else "Оценка уже стоит", show_alert=not ok)
    try:
        await call.message.edit_reply_markup(reply_markup=None)
    except Exception:  # noqa: BLE001
        pass
