"""Выплаты через CryptoBot (Crypto Pay API): перевод монет с баланса приложения на Telegram ID исполнителя.

Нужно в .env: CRYPTO_PAY_TOKEN (из @CryptoBot → Crypto Pay → Create App), по желанию CRYPTO_PAY_TESTNET=1.
В приложении должны быть включены переводы: Crypto Pay → My Apps → приложение → Security → Transfers → Enable.
Получатель должен хотя бы раз открыть @CryptoBot. Ключ хранится только на сервере.
"""
from __future__ import annotations

import time
from decimal import ROUND_DOWN, Decimal

import aiohttp

from .config import settings

MAINNET = "https://pay.crypt.bot/api/"
TESTNET = "https://testnet-pay.crypt.bot/api/"
_rates: dict[str, tuple[float, Decimal | None]] = {}  # (asset, fiat) -> (время, курс); None — CryptoBot не ответил
RATE_TTL, FAIL_TTL = 600, 120  # курс помним 10 минут, неудачу — 2, чтобы кошелёк не ждал недоступный CryptoBot


class CryptoPayError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def enabled() -> bool:
    return bool(settings.CRYPTO_PAY_TOKEN)


async def call(method: str, timeout: float = 20, **params) -> object:
    base = TESTNET if settings.CRYPTO_PAY_TESTNET else MAINNET
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as http:
        async with http.post(base + method, json=params or {},
                             headers={"Crypto-Pay-API-Token": settings.CRYPTO_PAY_TOKEN}) as r:
            data = await r.json(content_type=None)
    if not data.get("ok"):
        err = data.get("error") or {}
        raise CryptoPayError(str(err.get("name") or err.get("code") or err) if isinstance(err, dict) else str(err))
    return data["result"]


async def rate(asset: str = "USDT", fiat: str = "RUB") -> Decimal:
    """Сколько рублей стоит 1 монета (курс CryptoBot), с кэшем на 10 минут."""
    key = f"{asset}:{fiat}"
    hit = _rates.get(key)
    if hit and time.time() - hit[0] < (RATE_TTL if hit[1] is not None else FAIL_TTL):
        if hit[1] is None:
            raise CryptoPayError("RATE_UNAVAILABLE")
        return hit[1]
    try:
        rows = await call("getExchangeRates", timeout=5)
    except Exception:
        _rates[key] = (time.time(), None)
        raise
    for r in rows:
        if r.get("source") == asset and r.get("target") == fiat and r.get("is_valid", True):
            val = Decimal(str(r["rate"]))
            _rates[key] = (time.time(), val)
            return val
    _rates[key] = (time.time(), None)
    raise CryptoPayError("RATE_NOT_FOUND")


def to_coins(rub: Decimal, coin_rate: Decimal) -> Decimal:
    """Рубли → монеты, вниз до сотых (переплаты не бывает)."""
    return (Decimal(rub) / coin_rate).quantize(Decimal("0.01"), rounding=ROUND_DOWN)


async def balance(asset: str = "USDT") -> Decimal | None:
    for b in await call("getBalance", timeout=5):
        if b.get("currency_code") == asset:
            return Decimal(str(b.get("available", "0")))
    return Decimal(0)


async def transfer(user_id: int, asset: str, amount: Decimal, spend_id: str, comment: str) -> dict:
    """spend_id уникален на заявку: повторный запрос не заплатит второй раз."""
    return await call("transfer", user_id=int(user_id), asset=asset, amount=format(amount, "f"),
                      spend_id=spend_id[:64], comment=comment[:1024])
