from __future__ import annotations

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    BOT_TOKEN: str
    # Telegram ID администраторов через запятую: 111,222
    ADMIN_IDS: str = ""
    DATABASE_URL: str = "postgresql+asyncpg://taskbot:taskbot@db:5432/taskbot"
    # Чат/группа для уведомлений персонала (отчёты, заявки, обращения). Пусто = в личку админам.
    STAFF_CHAT_ID: int | None = None
    TZ: str = "Europe/Moscow"
    # Mini App: публичный HTTPS-адрес (пусто = Mini App выключен, работает только бот)
    WEBAPP_URL: str = ""
    WEBAPP_PORT: int = 8088
    # Пробный доступ к парсеру: адрес портала и общий ключ подписи ссылок.
    # Дописываются в .env командой на сервере; ключ никогда не уходит в Mini App.
    PARSER_PORTAL_URL: str = ""
    PARSER_PORTAL_SECRET: str = ""
    # Выплаты через CryptoBot (Crypto Pay API). Пусто — способ «скоро» не показывается рабочим.
    CRYPTO_PAY_TOKEN: str = ""
    CRYPTO_PAY_TESTNET: bool = False
    # Ночные копии базы (их делает контейнер backup): бот отправляет свежую копию в Telegram — копия не только на сервере.
    BACKUP_DIR: str = "/app/backups"
    BACKUP_CHAT_ID: int | None = None  # пусто — первому админу
    # Фото из чатов и обращений — файлами (не в базе), старше ATTACH_KEEP_DAYS удаляются
    ATTACH_DIR: str = "/app/data/attachments"
    ATTACH_KEEP_DAYS: int = 90
    # Последняя удачная копия telegram-web-app.js (том botdata): отдаём её, если telegram.org серверу не открывается
    TG_JS_FILE: str = "/app/data/tg-web-app.js"

    @field_validator("STAFF_CHAT_ID", "BACKUP_CHAT_ID", mode="before")
    @classmethod
    def _empty_to_none(cls, v):
        return None if v in ("", None) else v

    @property
    def admin_ids(self) -> set[int]:
        return {int(x) for x in self.ADMIN_IDS.replace(" ", "").split(",") if x}


settings = Settings()  # type: ignore[call-arg]
