"""Конкурс приглашений: засчитываются только друзья с принятым заданием, приз — раз за неделю."""
from __future__ import annotations

import os
from datetime import datetime, timedelta
from decimal import Decimal

os.environ.setdefault("BOT_TOKEN", "123456:TEST")

from bot import contest as C  # noqa: E402
from bot import scheduler as SCH  # noqa: E402
from bot.config import settings  # noqa: E402
from bot.db import Submission, Task, Transaction, User, make_sessionmaker  # noqa: E402
from conftest import fresh_engine  # noqa: E402
from sqlalchemy import select  # noqa: E402
from test_flow import FakeSession  # noqa: E402

from aiogram import Bot  # noqa: E402


def test_week_bounds_msk():
    # четверг 10 декабря 2026, 12:00 UTC → неделя с пн 7 дек 00:00 МСК (= 6 дек 21:00 UTC)
    s, e = C.week_bounds(datetime(2026, 12, 10, 12, 0))
    assert s == datetime(2026, 12, 6, 21, 0) and e == datetime(2026, 12, 13, 21, 0)
    # воскресенье 22:00 UTC — это уже понедельник по Москве
    s, _ = C.week_bounds(datetime(2026, 12, 13, 22, 0))
    assert s == datetime(2026, 12, 13, 21, 0)
    ps, pe = C.week_bounds(datetime(2026, 12, 10, 12, 0), offset=-1)
    assert pe == datetime(2026, 12, 6, 21, 0) and ps == datetime(2026, 11, 29, 21, 0)


async def test_contest_award_once():
    settings.ADMIN_IDS = "1"
    engine = await fresh_engine()
    sm = make_sessionmaker(engine)
    last_start, _ = C.week_bounds(offset=-1)
    t0 = last_start + timedelta(days=1)
    async with sm() as s:
        s.add_all([User(id=1, full_name="Админ", role="admin"), User(id=10, full_name="Анна Белова"),
                   User(id=11, full_name="Борис Кравцов"), User(id=12, full_name="Вика"), User(id=13, full_name="Глеб")])
        await s.flush()
        task = Task(title="T", category="C", price=Decimal(10), status="active", instruction="", proof_type="any")
        s.add(task)
        await s.flush()
        uid = 100
        # Анна: 2 друга с принятым заданием + 1 пустой; Борис: 1; Вика: 3, но пришли до начала недели;
        # Глеб: 5 за один час — пачка, антифрод его пропускает; админ в конкурсе не участвует
        for ref, n_active, n_empty, when, gap in ((10, 2, 1, t0, 3), (11, 1, 0, t0, 3), (12, 3, 0, last_start - timedelta(days=2), 3),
                                                   (13, 5, 0, t0, 0.1), (1, 5, 0, t0, 3)):
            for k in range(n_active + n_empty):
                uid += 1
                when_k = when + timedelta(hours=gap * k)
                s.add(User(id=uid, full_name=f"Друг {uid}", referrer_id=ref, created_at=when_k))
                await s.flush()
                if k < n_active:
                    s.add(Submission(task_id=task.id, user_id=uid, reward=Decimal(10), status="approved",
                                     started_at=when_k, submitted_at=when_k, reviewed_at=when_k + timedelta(hours=1)))
        await s.commit()
    async with sm() as s:
        rows = await C.standings(s, *C.week_bounds(offset=-1))
        assert [(r["user_id"], r["count"]) for r in rows] == [(13, 5), (10, 2), (11, 1)]
    tg = FakeSession()
    bot = Bot("123456:TEST", session=tg)
    await SCH.award_contest(bot, sm)
    await SCH.award_contest(bot, sm)  # второй раз — ничего
    async with sm() as s:
        tx = (await s.execute(select(Transaction).where(Transaction.kind == "contest"))).scalars().all()
        assert [(t.user_id, t.amount) for t in tx] == [(10, Decimal(300))]
        assert (await s.get(User, 10)).balance == Decimal(300)
        b = await C.board(s, 10)
        assert b["last_winner"] == "Анна Б. · 2 друзей" and b["prize"] == 300
    assert any("победил в конкурсе" in t for t in tg.texts_to(10))
