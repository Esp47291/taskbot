"""/start, меню, подписка, помощь и обращения. Работает без проверки подписки."""
from __future__ import annotations

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message

from .. import keyboards as kb
from .. import services as S
from .. import notify
from .. import texts as T
from ..middlewares import is_subscribed, subscribe_link
from ..filters import free_text
from ..states import UserForm
from ..utils import h, notify_staff, user_label

router = Router(name="common")
router.message.filter(F.chat.type == "private")


async def show_menu(message: Message, is_staff: bool, text: str = T.MENU) -> None:
    await message.answer(text, reply_markup=kb.main_menu(is_staff))


@router.message(CommandStart())
async def cmd_start(message: Message, bot: Bot, session, user, is_new_user: bool, is_staff: bool, state: FSMContext):
    await state.clear()
    if is_new_user:
        await S.log_event(session, user.id, "start")
    welcome = await S.get_setting(session, "welcome_text")
    bonus = await S.get_num(session, "welcome_bonus")
    if is_new_user and bonus > 0:
        locked = await S.get_num(session, "welcome_bonus_lock") > 0
        welcome += "\n\n" + (T.WELCOME_BONUS if locked else T.WELCOME_BONUS_FREE).format(amount=S.fmt_money(bonus))
    if not await is_subscribed(bot, session, user.id):
        await message.answer(welcome, reply_markup=kb.main_menu(is_staff))
        await message.answer(T.SUBSCRIBE, reply_markup=kb.subscribe(await subscribe_link(session)))
        return
    if is_new_user:
        await S.log_event(session, user.id, "subscribed")
    await show_menu(message, is_staff, welcome)
    await offer_app(message, first=is_new_user)


async def offer_app(message: Message, first: bool = False) -> None:
    """Новичку — предложение попробовать первое задание в приложении; остальным — просто кнопка."""
    if first:
        btn = notify.webapp_button("🚀 Попробовать первое задание", "welcome")
        text = ("🎯 <b>Попробуй первое задание прямо сейчас</b>\n\n"
                "В приложении всё по шагам и с подсказками: подберём самое простое задание, "
                "оно займёт пару минут. Кнопки внизу чата тоже работают, если интернет слабый.")
    else:
        btn = notify.webapp_button("🚀 Открыть приложение")
        text = ("В приложении удобнее: задания по этапам, кошелёк и чат с менеджером. "
                "Кнопки внизу тоже работают, если интернет слабый.")
    if btn:
        await message.answer(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=[[btn]]))


@router.message(Command("menu"))
async def cmd_menu(message: Message, is_staff: bool, state: FSMContext):
    await state.clear()
    await show_menu(message, is_staff)


@router.callback_query(F.data == "menu")
async def cb_menu(call: CallbackQuery, is_staff: bool, state: FSMContext):
    await state.clear()
    await call.answer()
    await show_menu(call.message, is_staff)


@router.callback_query(F.data == "cancel")
async def cb_cancel(call: CallbackQuery, is_staff: bool, state: FSMContext):
    await state.clear()
    await call.answer(T.CANCELLED)
    await call.message.edit_reply_markup(reply_markup=None)
    await show_menu(call.message, is_staff)


@router.callback_query(F.data == "check_sub")
async def cb_check_sub(call: CallbackQuery, bot: Bot, session, user, is_staff: bool):
    if await is_subscribed(bot, session, user.id):
        await S.log_event(session, user.id, "subscribed")
        await call.answer("✅ Готово!")
        await call.message.delete()
        await show_menu(call.message, is_staff)
    else:
        await call.answer(T.NOT_SUBSCRIBED, show_alert=True)


# ------------------------------------------------------------------ помощь


async def help_text(session) -> str:
    text = await S.get_setting(session, "help_text")
    contact = (await S.get_setting(session, "support_contact")).strip()
    if contact:
        text += T.SUPPORT_CONTACT.format(contact=h(contact))
    return text


@router.message(Command("help"))
@router.message(F.text == T.BTN_HELP)
async def cmd_help(message: Message, session, state: FSMContext):
    await state.clear()
    await message.answer(await help_text(session), reply_markup=kb.help_kb(), disable_web_page_preview=True)


@router.callback_query(F.data == "ticket")
async def cb_ticket(call: CallbackQuery, state: FSMContext):
    await state.set_state(UserForm.ticket)
    await call.answer()
    await call.message.answer(T.TICKET_ASK, reply_markup=kb.cancel())


@router.message(UserForm.ticket, free_text)
async def ticket_text(message: Message, bot: Bot, session, user, is_staff: bool, state: FSMContext):
    await state.clear()
    ticket = await S.open_ticket(session, user.id, message.text)
    await session.commit()
    await notify_staff(
        bot,
        session,
        f"🆘 <b>Обращение #{ticket.id}</b> от {user_label(user)}\n\n{h(ticket.text)}",
        kb.ikb([kb.ib("💬 Ответить", f"a:tans:{ticket.id}")], [kb.ib("👤 Профиль", f"a:u:{user.id}")]),
        admins_only=True,
    )
    await show_menu(message, is_staff, T.TICKET_SENT.format(id=ticket.id))


# ---------------------------------------------------------------- оповещения о новых заданиях


@router.callback_query(F.data == "nn:off")
async def cb_new_tasks_off(call: CallbackQuery, session, user):
    user.notify_new = False
    await call.answer()
    await call.message.edit_reply_markup(reply_markup=notify._kb([notify.webapp_button("📋 Открыть задания")],
                                                                 [kb.ib("Выбрать в чате", "tasks")]))
    await call.message.answer(T.NEW_TASKS_OFF)


@router.message(Command("notify"))
async def cmd_notify(message: Message, session, user):
    """/notify — включить или выключить оповещения о новых заданиях."""
    user.notify_new = not user.notify_new
    if user.notify_new:
        user.notified_at = S.utcnow()  # не присылать то, что вышло, пока оповещения были выключены
    await message.answer(T.NEW_TASKS_ON if user.notify_new else T.NEW_TASKS_OFF)
