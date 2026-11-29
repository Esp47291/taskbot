"""Мониторинг: раз в 10 минут проверяет бота и Mini App и пишет админам в Telegram, если что-то упало.

Запускается отдельным контейнером (docker-compose, сервис watchdog), поэтому работает, даже когда бот лежит.
Не шумит: тревога после двух неудачных проверок подряд (~20 минут), повтор не чаще раза в 3 часа,
и одно сообщение, когда всё снова работает.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time

import aiohttp

log = logging.getLogger("watchdog")

INTERVAL = int(os.getenv("WATCHDOG_INTERVAL", "600"))
FAILS_TO_ALERT = 2
REPEAT_EVERY = 3 * 3600


def targets() -> list[tuple[str, str]]:
    out = [("бот и API", os.getenv("HEALTH_URL", "http://bot:8088/health"))]
    public = os.getenv("WEBAPP_URL", "").rstrip("/")
    if public:
        out.append(("Mini App по HTTPS", public + "/health"))
    return out


async def check(http: aiohttp.ClientSession, url: str) -> str | None:
    """None — всё хорошо, иначе короткое описание проблемы."""
    try:
        async with http.get(url, timeout=aiohttp.ClientTimeout(total=15)) as r:
            if r.status != 200:
                return f"ответ {r.status}"
            data = await r.json(content_type=None)
            return None if data.get("ok") else "health без ok"
    except asyncio.TimeoutError:
        return "не отвечает 15 секунд"
    except Exception as e:  # noqa: BLE001
        return type(e).__name__


async def tell_admins(http: aiohttp.ClientSession, text: str) -> None:
    token = os.environ["BOT_TOKEN"]
    for uid in [x for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x]:
        try:
            await http.post(f"https://api.telegram.org/bot{token}/sendMessage",
                            json={"chat_id": int(uid), "text": text, "parse_mode": "HTML"},
                            timeout=aiohttp.ClientTimeout(total=20))
        except Exception:  # noqa: BLE001
            log.exception("cannot notify %s", uid)


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    fails: dict[str, int] = {}
    alerted_at: dict[str, float] = {}
    await asyncio.sleep(90)  # даём боту подняться после деплоя
    async with aiohttp.ClientSession() as http:
        while True:
            for name, url in targets():
                problem = await check(http, url)
                if problem is None:
                    if name in alerted_at:
                        await tell_admins(http, f"✅ <b>{name}</b> снова работает.")
                        alerted_at.pop(name)
                    fails[name] = 0
                    continue
                fails[name] = fails.get(name, 0) + 1
                log.warning("%s: %s (%s подряд)", name, problem, fails[name])
                last = alerted_at.get(name)
                if fails[name] >= FAILS_TO_ALERT and (last is None or time.time() - last >= REPEAT_EVERY):
                    await tell_admins(http, f"🚨 <b>{name}</b> не работает: {problem}.\n"
                                            f"Проверь на сервере: <code>cd /opt/taskbot && docker compose ps</code>")
                    alerted_at[name] = time.time()
            await asyncio.sleep(INTERVAL)


if __name__ == "__main__":
    asyncio.run(main())
