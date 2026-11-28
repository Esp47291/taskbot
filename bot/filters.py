from aiogram.filters import Filter
from aiogram.types import TelegramObject


class StaffFilter(Filter):
    """Пропускает менеджеров и админов (admin_only=True: только админов).
    is_staff / is_admin кладёт UserMiddleware, он висит как outer-middleware и срабатывает до фильтров."""

    def __init__(self, admin_only: bool = False):
        self.admin_only = admin_only

    async def __call__(self, event: TelegramObject, is_staff: bool = False, is_admin: bool = False) -> bool:
        return is_admin if self.admin_only else is_staff


from aiogram import F  # noqa: E402

from . import texts as T  # noqa: E402

# Свободный текст для пошаговых форм: не кнопка меню и не команда.
# Без этого нажатие кнопки меню посреди формы записалось бы как ответ.
MENU_BUTTONS = {T.BTN_TASKS, T.BTN_PROFILE, T.BTN_WITHDRAW, T.BTN_REFS, T.BTN_HELP, T.BTN_PANEL}
free_text = F.text & ~F.text.in_(MENU_BUTTONS) & ~F.text.startswith("/")
not_menu = ~F.text.in_(MENU_BUTTONS) & ~F.text.startswith("/")  # для форм, где можно прислать фото/видео
