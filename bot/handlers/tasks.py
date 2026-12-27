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
from .. import antifraud as AF
from .. import notify
from ..config import settings
from ..utils import h

router = Router(name="tasks")
router.message.filter(F.chat.type == "private")


async def send_categories(message: Message, session, user) -> None:
    await S.log_event(session, user.id, "open_categories")
    cats = await S.categories_for_user(session, user.id)
    if user.role == "user":
        await S.log_feed_view(session, user.id, sum(n for _, n in cats))
    if not cats:
        await message.answer(T.NO_CATEGORIES, reply_markup=kb.back_menu())
        return
    near = await S.nearby_tasks_for_user(session, user.id)
    nearby = T.NEARBY_BTN.format(city=user.city, n=len(near)) if near else None
    await message.answer(T.CATEGORIES, reply_markup=kb.categories([(S.cat_key(c), c, n) for c, n in cats], nearby))


@router.message(F.text == T.BTN_TASKS)
async def tasks_entry(message: Message, session, user, state: FSMContext):
    await state.clear()
    sub = await S.current_submission(session, user.id)
    if sub:
        task = await session.get(Task, sub.task_id)
        await message.answer(T.TASK_BUSY)
        await show_step(message, session, sub, task)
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
    if call.data == "cat:~near":
        tasks = await S.nearby_tasks_for_user(session, user.id)
        await call.answer()
        if not tasks:
            await call.message.edit_text(T.TASK_LIST_EMPTY, reply_markup=kb.ikb([kb.ib("⬅️ Категории", "tasks")]))
            return
        await call.message.edit_text(
            T.NEARBY_LIST.format(city=h(user.city or "")),
            reply_markup=kb.task_list([(t.id, f"{t.title} · {S.fmt_money(t.price)}") for t in tasks]))
        return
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


def stars(rating, count) -> str:
    return f"★ {rating:.1f} ({count})" if rating else "новый, без оценок"


@router.callback_query(F.data.startswith("task:"))
async def cb_task(call: CallbackQuery, session, user):
    task = await session.get(Task, int(call.data.split(":")[1]))
    if not task or not await S.task_available(session, task, user.id):
        await call.answer(T.TASK_UNAVAILABLE, show_alert=True)
        return
    await S.log_event(session, user.id, "view_task", task.id)
    steps = await S.get_steps(session, task)
    owner = await S.owner_public(session, task, settings.admin_ids)
    # до взятия показываем только какие отчёты понадобятся — текст этапов может быть конфиденциальным
    steps_text = ", ".join(dict.fromkeys(T.PROOF_NAMES[st.proof_type] for st in steps))
    rate = f" · принимает {owner['approve_rate']}%" if owner["approve_rate"] is not None else ""
    hit = await S.cooldown_hit(session, user.id, task)
    await call.answer()
    await call.message.edit_text(
        (f"⚠️ {h(hit['text'])}\n\n" if hit else "") + T.TASK_CARD.format(
            title=h(task.title),
            description=h(task.description),
            price=S.fmt_money(task.price),
            duration=task.duration_min,
            steps_count=len(steps),
            steps=steps_text,
            manager=h(owner["name"]),
            rating=stars(owner["rating"], owner["rating_count"]) + rate,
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


async def step_message(session, sub: Submission, task: Task) -> tuple[str, object]:
    steps = await S.get_steps(session, task)
    if sub.gate_step is not None:  # этап на проверке — следующий пока закрыт
        return (T.GATE_WAIT.format(n=sub.gate_step + 1, title=h(task.title)),
                kb.ikb([kb.ib("✉️ Написать менеджеру", f"msg:r:{task.id}:{sub.user_id}")],
                       [kb.ib("❌ Отказаться без штрафа", f"giveup:{sub.id}")]))
    idx = min(sub.step_index, len(steps) - 1)
    st = steps[idx]
    timeout = int(await S.get_num(session, "task_timeout_min")) or 60
    since = S.started_clock(sub)
    left = max(1, timeout - int((S.utcnow() - since).total_seconds() // 60))
    extra = ""
    # до первого «ок» менеджера ссылку и текст отзыва задания не выдаём: этап с approve обычно проверяет аккаунт
    opened = S.materials_open(sub, steps)
    pool, mine = S.text_pool(task), (sub.review_text if opened else None)
    copy_text = st.copy_text
    if pool and copy_text and S.in_pool(copy_text, pool):  # общий текст → тот, что выдан этому исполнителю
        copy_text = (mine or copy_text) if opened else ""
    link = st.link or ((task.ac_url or "").strip() if opened else "")  # ссылка задания — в каждом этапе без своей
    if link:
        extra += f"\n\n🔗 <a href=\"{h(link)}\">Открыть ссылку</a>\n<code>{h(link)}</code>"
    if copy_text:
        extra += f"\n\n📋 Скопируй (нажми на текст):\n<code>{h(copy_text)}</code>"
    elif pool and mine and not any(x.copy_text and S.in_pool(x.copy_text, pool) for x in steps):
        extra += f"\n\n✍️ Твой текст отзыва (нажми, чтобы скопировать):\n<code>{h(mine)}</code>"
    if not opened and ((task.ac_url or "").strip() or pool):
        extra += "\n\n" + T.MATERIALS_LATER
    text = T.STEP.format(
        title=h(task.title), n=idx + 1, total=len(steps), step=h(st.title),
        instruction=(T.rich(st.instruction) or ("—" if not extra else "")) + extra, proof=T.PROOF_ASK[st.proof_type], left=left,
    )
    if st.gate and sub.revision_step is None:
        text += "\n\n🧩 Этот этап менеджер проверит сразу — следующий откроется после его «ок». Таймер на время проверки стоит."
    if sub.revision_step is not None:
        text = T.REVISION_NOTE.format(note=h(sub.revision_note or "")) + "\n\n" + text
    elif sub.gate_note and idx == sub.step_index:
        text = T.GATE_NOTE.format(note=h(sub.gate_note)) + "\n\n" + text
    return text, kb.in_progress(sub.id, task.id, user_id=sub.user_id, confirm_only=st.proof_type == "none")


async def show_step(message: Message, session, sub: Submission, task: Task, edit: bool = False) -> None:
    text, markup = await step_message(session, sub, task)
    if edit:
        await message.edit_text(text, reply_markup=markup)
    else:
        await message.answer(text, reply_markup=markup)


@router.callback_query(F.data.startswith("start:") | F.data.startswith("start!:"))
async def cb_start(call: CallbackQuery, session, user):
    task_id = int(call.data.split(":")[1])
    if call.data.startswith("start:"):
        # похожее задание делали недавно — сначала предупреждаем
        task = await session.get(Task, task_id)
        hit = await S.cooldown_hit(session, user.id, task) if task else None
        if hit and hit["mode"] == "warn":
            await call.answer()
            await call.message.edit_text(T.SIMILAR_WARN.format(text=h(hit["text"])),
                                         reply_markup=kb.similar_confirm(task_id, S.cat_key(task.category)))
            return
    sub, err = await S.start_task(session, user.id, task_id)
    if err == "busy":
        await call.answer(T.TASK_BUSY, show_alert=True)
        return
    if err == "take_blocked":
        until = await S.take_blocked_until(session, user.id)
        await call.answer(T.TAKE_BLOCKED.format(until=S.to_local(until).strftime("%d.%m %H:%M")), show_alert=True)
        return
    if err:
        await call.answer(T.TASK_UNAVAILABLE, show_alert=True)
        return
    task = await session.get(Task, sub.task_id)
    await call.answer()
    await show_step(call.message, session, sub, task, edit=True)
    await notify.rules_first_time(call.bot, session, user.id, task)


@router.callback_query(F.data.startswith("giveup:"))
async def cb_giveup(call: CallbackQuery, session, user):
    """Сначала предупреждаем, чем грозит отказ, и только потом отменяем."""
    sub = await session.get(Submission, int(call.data.split(":")[1]))
    if not sub or sub.user_id != user.id or sub.status != "in_progress":
        await call.answer(T.NO_ACTIVE_TASK, show_alert=True)
        return
    info = await S.refuse_info(session, user.id)
    if sub.gate_step is not None:
        text = "Отказаться от задания, пока этап на проверке? Это без штрафа — не считается отказом."
    elif info["free_left"] is None:
        text = T.REFUSE_PLAIN
    elif info["free_left"] > 0:
        text = T.REFUSE_FREE.format(hours=info["block_hours"])
    else:
        text = T.REFUSE_LAST.format(hours=info["block_hours"])
    await call.answer()
    await call.message.answer(text, reply_markup=kb.refuse_confirm(sub.id))


@router.callback_query(F.data.startswith("resume:"))
async def cb_resume(call: CallbackQuery, session, user):
    await call.answer()
    await call.message.delete()


@router.callback_query(F.data.startswith("giveupok:"))
async def cb_giveup_ok(call: CallbackQuery, session, user, state: FSMContext):
    sub = await session.get(Submission, int(call.data.split(":")[1]))
    until = None
    if sub and sub.user_id == user.id:
        until = await S.refuse_submission(session, sub)
    await state.clear()
    if until:
        await call.answer(T.REFUSE_BLOCKED.format(until=S.to_local(until).strftime("%d.%m %H:%M")), show_alert=True)
    else:
        await call.answer(T.TASK_CANCELLED)
    await call.message.edit_reply_markup(reply_markup=None)
    await send_categories(call.message, session, user)


@router.callback_query(F.data.startswith("proof:") | F.data.startswith("stepdone:"))
async def cb_proof(call: CallbackQuery, bot: Bot, session, user, state: FSMContext):
    sub = await session.get(Submission, int(call.data.split(":")[1]))
    if not sub or sub.user_id != user.id or sub.status != "in_progress":
        await call.answer(T.NO_ACTIVE_TASK, show_alert=True)
        return
    task = await session.get(Task, sub.task_id)
    await call.answer()
    if call.data.startswith("stepdone:"):
        # этап без отчёта: просто подтверждение
        await call.message.edit_reply_markup(reply_markup=None)
        await handle_proof(call.message, bot, session, user, state, sub, empty=True)
        return
    steps = await S.get_steps(session, task)
    st = steps[min(sub.step_index, len(steps) - 1)]
    await state.set_state(UserForm.proof)
    await state.update_data(sub_id=sub.id)
    await call.message.answer(T.SEND_PROOF.format(proof=T.PROOF_NAMES[st.proof_type]), reply_markup=kb.cancel())


async def handle_proof(message: Message, bot: Bot, session, user, state: FSMContext, sub: Submission, empty: bool = False) -> None:
    task = await session.get(Task, sub.task_id)
    file_id = None if empty or not message.photo else message.photo[-1].file_id
    text = None if empty else (message.text or message.caption)
    phash = None
    if file_id:  # отпечаток для поиска повторов: берём самый маленький вариант фото, это быстро
        try:
            buf = await bot.download(message.photo[0].file_id)
            phash = AF.image_hash(buf.getvalue()) if buf else None
        except Exception:  # noqa: BLE001 — без отпечатка отчёт всё равно принимаем
            phash = None
    err, finished = await S.submit_step(session, sub, task, file_id, text, phash)
    if err == "wrong_type":
        steps = await S.get_steps(session, task)
        st = steps[min(sub.step_index, len(steps) - 1)]
        await message.answer(T.PROOF_WRONG.format(proof=T.PROOF_NAMES[st.proof_type]))
        return
    if err and err.startswith("too_fast"):
        await message.answer(T.PROOF_TOO_FAST.format(sec=err.split(":")[1]))
        return
    if err == "step_check":
        await state.clear()
        await show_step(message, session, sub, task)
        return
    if err:
        await state.clear()
        await message.answer(T.NO_ACTIVE_TASK)
        return
    await state.clear()
    await session.commit()
    if not finished:
        if sub.gate_step is not None:  # этап с проверкой: ждём менеджера
            await show_step(message, session, sub, task)
            await notify.step_check(bot, session, sub, task, user)
            return
        await message.answer(T.STEP_DONE)
        await show_step(message, session, sub, task)
        return
    days = await S.review_days_for(session, task)
    if not task.auto_accept:  # обучение принимается сразу — придёт сообщение о зачислении
        await message.answer(T.PROOF_OK.format(days=days, price=S.fmt_money(sub.reward)), reply_markup=kb.back_menu())
    await notify.new_report(bot, session, sub, task, user)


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
    """Скриншот прислали без кнопки «Отправить отчёт»: если есть задание в работе, считаем отчётом этапа."""
    sub = await S.current_submission(session, user.id)
    if not sub:
        await message.answer(T.NO_ACTIVE_TASK)
        return
    await handle_proof(message, bot, session, user, state, sub)
