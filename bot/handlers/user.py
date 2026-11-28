"""Личный кабинет, вывод средств, реферальная программа."""
from __future__ import annotations

from decimal import Decimal

from aiogram import Bot, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message
from sqlalchemy import select

from .. import keyboards as kb
from .. import services as S
from .. import texts as T
from ..db import Submission, Task, Transaction
from ..filters import free_text
from ..states import UserForm
from ..utils import h, notify_staff, user_label

router = Router(name="user")
router.message.filter(F.chat.type == "private")


# ------------------------------------------------------------------ кабинет


async def profile_text(session, user) -> str:
    st = await S.user_stats(session, user.id)
    return T.PROFILE.format(
        id=user.id,
        balance=S.fmt_money(user.balance),
        earned=S.fmt_money(st["earned_tasks"]),
        refs=S.fmt_money(st["earned_refs"]),
        withdrawn=S.fmt_money(st["withdrawn"]),
        approved=st["approved"],
        pending=st["pending"],
        details=h(user.payout_details) if user.payout_details else T.NO_DETAILS,
    )


@router.message(F.text == T.BTN_PROFILE)
async def profile(message: Message, session, user, state: FSMContext):
    await state.clear()
    await message.answer(await profile_text(session, user), reply_markup=kb.profile())


@router.callback_query(F.data == "details")
async def cb_details(call: CallbackQuery, state: FSMContext):
    await state.set_state(UserForm.details)
    await call.answer()
    await call.message.answer(T.ASK_DETAILS, reply_markup=kb.cancel())


@router.message(UserForm.details, free_text)
async def details_set(message: Message, session, user, state: FSMContext):
    await state.clear()
    user.payout_details = message.text.strip()[:256]
    await message.answer(T.DETAILS_SAVED)
    await message.answer(await profile_text(session, user), reply_markup=kb.profile())


@router.callback_query(F.data == "hist_tx")
async def cb_hist_tx(call: CallbackQuery, session, user):
    rows = (
        await session.execute(
            select(Transaction).where(Transaction.user_id == user.id).order_by(Transaction.id.desc()).limit(15)
        )
    ).scalars().all()
    lines = [
        f"{S.to_local(t.created_at):%d.%m %H:%M} · {'+' if t.amount > 0 else ''}{S.fmt_money(t.amount)} · "
        f"{T.TX_KINDS.get(t.kind, t.kind)}"
        for t in rows
    ]
    await call.answer()
    await call.message.answer("📜 <b>Последние операции</b>\n\n" + ("\n".join(lines) or T.HISTORY_EMPTY), reply_markup=kb.back_menu())


@router.callback_query(F.data == "hist_tasks")
async def cb_hist_tasks(call: CallbackQuery, session, user):
    rows = (
        await session.execute(
            select(Submission, Task.title)
            .join(Task, Task.id == Submission.task_id)
            .where(Submission.user_id == user.id)
            .order_by(Submission.id.desc())
            .limit(15)
        )
    ).all()
    lines = [
        f"{S.to_local(s.started_at):%d.%m} · {h(title)} · {T.SUB_STATUSES.get(s.status, s.status)}"
        for s, title in rows
    ]
    await call.answer()
    await call.message.answer("🗂 <b>Последние задания</b>\n\n" + ("\n".join(lines) or T.HISTORY_EMPTY), reply_markup=kb.back_menu())


# ------------------------------------------------------------------ вывод


@router.message(F.text == T.BTN_WITHDRAW)
async def withdraw(message: Message, session, user, state: FSMContext):
    await state.clear()
    if not user.payout_details:
        await message.answer(T.WITHDRAW_NO_DETAILS, reply_markup=kb.need_details())
        return
    if await S.pending_withdrawal(session, user.id):
        await message.answer(T.WITHDRAW_ERRORS["has_pending"])
        return
    min_w = await S.get_num(session, "min_withdraw")
    await state.set_state(UserForm.withdraw_amount)
    await message.answer(
        T.WITHDRAW_ASK.format(balance=S.fmt_money(user.balance), min=S.fmt_money(min_w)),
        reply_markup=kb.cancel(),
    )


@router.message(UserForm.withdraw_amount, free_text)
async def withdraw_amount(message: Message, bot: Bot, session, user, state: FSMContext):
    amount = S.parse_money(message.text)
    if amount is None or amount <= 0:
        await message.answer(T.WITHDRAW_BAD_NUMBER, reply_markup=kb.cancel())
        return
    w, err = await S.create_withdrawal(session, user.id, amount)
    if err:
        min_w = await S.get_num(session, "min_withdraw")
        await message.answer(
            T.WITHDRAW_ERRORS[err].format(min=S.fmt_money(min_w), balance=S.fmt_money(user.balance)),
            reply_markup=kb.cancel(),
        )
        if err in ("has_pending", "no_details"):
            await state.clear()
        return
    await state.clear()
    await session.commit()
    await message.answer(T.WITHDRAW_CREATED.format(amount=S.fmt_money(w.amount)))
    await notify_staff(
        bot,
        session,
        f"💸 <b>Заявка на вывод #{w.id}</b>\n{user_label(user)}\n"
        f"Сумма: <b>{S.fmt_money(w.amount)}</b>\nРеквизиты: <code>{h(w.details)}</code>",
        kb.ikb([kb.ib("✅ Выплачено", f"a:wdpay:{w.id}"), kb.ib("❌ Отклонить", f"a:wdrej:{w.id}")]),
        admins_only=True,
    )


# ------------------------------------------------------------------ рефералы


@router.message(F.text == T.BTN_REFS)
async def refs(message: Message, bot: Bot, session, user, state: FSMContext):
    await state.clear()
    me = await bot.me()
    st = await S.user_stats(session, user.id)
    await message.answer(
        T.REFS.format(
            l1=(await S.get_num(session, "ref_l1_percent")).normalize(),
            l2=(await S.get_num(session, "ref_l2_percent")).normalize(),
            link=f"https://t.me/{me.username}?start={user.id}",
            c1=st["ref_l1"],
            c2=st["ref_l2"],
            income=S.fmt_money(st["earned_refs"] or Decimal(0)),
        ),
        disable_web_page_preview=True,
    )
