"""Иконки заданий: одна и та же иконка в Mini App (SVG по ключу) и в чате (эмодзи).

Менеджер выбирает иконку в мастере; если не выбрал — подбираем по сфере, затем по названию."""
from __future__ import annotations

import re

# ключ → (эмодзи для чата, подпись)
ICONS: dict[str, tuple[str, str]] = {
    "design": ("🎨", "Дизайн"),
    "survey": ("📋", "Опрос"),
    "ux": ("🖱", "Тест"),
    "fashion": ("👗", "Мода"),
    "video": ("🎬", "Видео"),
    "social": ("📱", "Соцсети"),
    "photo": ("📸", "Фото"),
    "place": ("📍", "На месте"),
    "food": ("🍔", "Еда"),
    "shop": ("🛍", "Покупки"),
    "text": ("✍️", "Текст"),
    "data": ("🏷", "Разметка"),
    "music": ("🎵", "Музыка"),
    "game": ("🎮", "Игры"),
    "star": ("⭐", "Оценка"),
    "chat": ("💬", "Общение"),
    "task": ("✨", "Задание"),
}

# порядок важен: «видео в TikTok» — соцсети, а не просто видео
AUTO: list[tuple[re.Pattern, str]] = [(re.compile(p, re.I), k) for p, k in [
    (r"tik ?tok|тик ?ток|соцсет|инст|reels|рилс|youtube|ютуб|продвиж|vk|вконтакт", "social"),
    (r"видео|ролик|клип", "video"),
    (r"диз|лого|баннер|иллюстр", "design"),
    (r"опрос|анкет", "survey"),
    (r"ux|тест|сайт|прилож|сценари", "ux"),
    (r"мод|одеж|стил|обув", "fashion"),
    (r"размет|данн|классиф", "data"),
    (r"фото|снимок|сфотограф", "photo"),
    (r"кафе|ресторан|офлайн|магазин на|точк|на месте|сходи|посети|карт", "place"),
    (r"ед[аыу]|достав|кухн|меню|рецепт", "food"),
    (r"покуп|товар|маркетплейс|корзин", "shop"),
    (r"текст|напис|стать|перевод", "text"),
    (r"музык|трек|песн|звук", "music"),
    (r"игр", "game"),
    (r"оцен|отзыв|рейтинг", "star"),
    (r"чат|звон|общен|поддержк", "chat"),
]]


def auto_key(*texts: str | None) -> str:
    for text in texts:
        for rx, key in AUTO:
            if text and rx.search(text):
                return key
    return "task"


def key_for(task) -> str:
    """Иконка задания: выбранная менеджером или подобранная по сфере и названию."""
    if getattr(task, "icon", None) in ICONS:
        return task.icon
    return auto_key(task.category, task.title)


def emoji_for(task) -> str:
    return ICONS[key_for(task)][0]


def emoji_for_category(category: str) -> str:
    return ICONS[auto_key(category)][0]
