from aiogram.fsm.state import State, StatesGroup


class UserForm(StatesGroup):
    details = State()
    withdraw_amount = State()
    ticket = State()
    proof = State()
    message = State()


class TaskForm(StatesGroup):
    title = State()
    category = State()
    description = State()
    instruction = State()
    price = State()
    proof_type = State()
    daily_limit = State()
    repeat_hours = State()
    edit_value = State()


class AdminForm(StatesGroup):
    reject_reason = State()
    gate_note = State()
    revise_note = State()
    user_search = State()
    balance_amount = State()
    message_user = State()
    broadcast = State()
    broadcast_confirm = State()
    reminder_time = State()
    reminder_text = State()
    setting_value = State()
    ticket_answer = State()
