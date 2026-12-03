from __future__ import annotations

from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)

from . import texts as T
from .icons import emoji_for_category


def ib(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def ikb(*rows: list[InlineKeyboardButton]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[r for r in rows if r])


def main_menu(staff: bool) -> ReplyKeyboardMarkup:
    rows = [
        [KeyboardButton(text=T.BTN_TASKS)],
        [KeyboardButton(text=T.BTN_PROFILE), KeyboardButton(text=T.BTN_WITHDRAW)],
        [KeyboardButton(text=T.BTN_REFS), KeyboardButton(text=T.BTN_HELP)],
    ]
    if staff:
        rows.append([KeyboardButton(text=T.BTN_PANEL)])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def back_menu() -> InlineKeyboardMarkup:
    return ikb([ib("⬅️ Назад в меню", "menu")])


def subscribe(link: str) -> InlineKeyboardMarkup:
    rows = []
    if link:
        rows.append([InlineKeyboardButton(text="📢 Перейти в канал", url=link)])
    rows.append([ib("✅ Я подписался", "check_sub")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def cancel(data: str = "cancel") -> InlineKeyboardMarkup:
    return ikb([ib("✖️ Отмена", data)])


# ---------- пользователь: задания


def categories(items: list[tuple[str, str, int]], nearby: str | None = None) -> InlineKeyboardMarkup:
    """items: (key, name, available); nearby — подпись кнопки «Рядом с тобой», если есть задания для города"""
    rows = [[ib(nearby, "cat:~near")]] if nearby else []
    for key, name, n in items:
        icon = emoji_for_category(name)
        rows.append([ib(f"{icon} {name} ({n})" if n else f"❗️ {name}", f"cat:{key}" if n else "cat_na")])
    rows.append([ib("⬅️ Назад в меню", "menu")])
    return ikb(*rows)


def similar_confirm(task_id: int, cat: str) -> InlineKeyboardMarkup:
    return ikb([ib("Всё равно начать", f"start!:{task_id}")], [ib("⬅️ Выбрать другое", f"cat:{cat}")])


def task_list(items: list[tuple[int, str]]) -> InlineKeyboardMarkup:
    rows = [[ib(text, f"task:{tid}")] for tid, text in items]
    rows.append([ib("⬅️ Категории", "tasks")])
    return ikb(*rows)


def task_card(task_id: int, cat: str) -> InlineKeyboardMarkup:
    return ikb(
        [ib("✅ Начать это задание", f"start:{task_id}")],
        [ib("🙈 Больше не показывать", f"hide:{task_id}")],
        [ib("⬅️ Назад", f"cat:{cat}")],
    )


def in_progress(sub_id: int, task_id: int, user_id: int, confirm_only: bool = False) -> InlineKeyboardMarkup:
    first = ib("✅ Готово, следующий этап", f"stepdone:{sub_id}") if confirm_only else ib("📤 Подтвердить этап", f"proof:{sub_id}")
    return ikb(
        [first],
        [ib("✉️ Написать менеджеру", f"msg:r:{task_id}:{user_id}")],
        [ib("❌ Отказаться", f"giveup:{sub_id}")],
    )


def refuse_confirm(sub_id: int) -> InlineKeyboardMarkup:
    return ikb([ib("Да, отказаться", f"giveupok:{sub_id}")], [ib("⬅️ Продолжить задание", f"resume:{sub_id}")])


# ---------- пользователь: кабинет


def profile() -> InlineKeyboardMarkup:
    return ikb(
        [ib("✏️ Редактировать реквизиты", "details")],
        [ib("📜 История операций", "hist_tx"), ib("🗂 История заданий", "hist_tasks")],
        [ib("⬅️ Назад в меню", "menu")],
    )


def need_details() -> InlineKeyboardMarkup:
    return ikb([ib("✏️ Указать реквизиты", "details")], [ib("⬅️ Назад в меню", "menu")])


def help_kb() -> InlineKeyboardMarkup:
    return ikb([ib("✍️ Создать обращение", "ticket")], [ib("⬅️ Назад в меню", "menu")])


# ---------- админка


def panel(admin: bool, review_count: int, pending_wd: int) -> InlineKeyboardMarkup:
    rows = [
        [ib("📋 Задания", "a:tasks:0")],
        [ib(f"✅ Модерация ({review_count})", "a:mod:0")],
        [ib("📜 Последние отчёты", "a:recent")],
    ]
    if admin:
        rows += [
            [ib(f"💸 Заявки на вывод ({pending_wd})", "a:wd")],
            [ib("👤 Пользователи", "a:users"), ib("📣 Рассылка", "a:bc")],
            [ib("⏰ Напоминалки", "a:rem"), ib("📊 Аналитика", "a:stats")],
            [ib("⚙️ Настройки", "a:set")],
        ]
    return ikb(*rows)


def to_panel() -> InlineKeyboardMarkup:
    return ikb([ib("⬅️ В панель", "a:panel")])
