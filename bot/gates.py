"""Проверка этапа до следующего: решение менеджера из бота или из приложения — одна логика.

ok — пустить дальше (следующий этап открывается, таймер заново), redo — переделать этот же этап с комментарием,
reject — отклонить задание целиком (как обычный отклонённый отчёт)."""

from __future__ import annotations

from . import notify
from . import services as S
from .config import settings
from .db import Submission, Task, User


async def decide(bot, session, sessionmaker, user: User, sub_id: int, action: str, note: str = "") -> str | None:
    """None — получилось; иначе код ошибки: forbidden / already_reviewed / bad_field."""
    sub = await session.get(Submission, sub_id)
    task = await session.get(Task, sub.task_id) if sub else None
    if not S.can_manage_task(user, task, settings.admin_ids):
        return "forbidden"
    if action == "ok":
        sub, err = await S.gate_approve(session, sub_id, user.id)
    elif action == "redo":
        sub, err = await S.gate_redo(session, sub_id, user.id, note)
    elif action == "reject":
        result = await S.gate_reject(session, sub_id, user.id, note)
        if not result.ok:
            return "already_reviewed"
        await session.commit()
        await notify.review_result(bot, session, sessionmaker, result, approved=False)
        return None
    else:
        return "bad_field"
    if err:
        return err
    await session.commit()
    await notify.gate_result(bot, session, sessionmaker, sub, ok=action == "ok")
    return None
