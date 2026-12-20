# app/config.py
# Настройки приложения из переменных окружения Railway.

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{5,32}$")
_SECRET_RE = re.compile(r"^[A-Za-z0-9_-]{1,256}$")


class ConfigError(RuntimeError):
    """Не хватает обязательной настройки или она некорректна."""


@dataclass(frozen=True)
class Settings:
    bot_token: str
    bot_username: str
    webhook_url: str
    webhook_secret: str
    auto_set_webhook: bool = True
    timezone_name: str = "Europe/Moscow"


def _derive_webhook_secret(bot_token: str) -> str:
    """Детерминированный секрет для заголовка Telegram, не содержит сам токен."""
    return hashlib.sha256(("secret-santa-webhook:" + bot_token).encode("utf-8")).hexdigest()


def _normalize_host(value: str) -> str:
    host = value.strip().rstrip("/")
    if not host:
        return ""
    if not host.startswith(("http://", "https://")):
        host = "https://" + host
    return host


def load_settings(environ: dict[str, str] | None = None) -> Settings:
    env = os.environ if environ is None else environ

    bot_token = (env.get("BOT_TOKEN") or "").strip()
    if not bot_token:
        raise ConfigError("BOT_TOKEN is not set")

    bot_username = (env.get("BOT_USERNAME") or "").strip().lstrip("@")
    if not _USERNAME_RE.match(bot_username):
        raise ConfigError(
            "BOT_USERNAME must be a Telegram username: 5-32 letters, digits or underscores"
        )

    raw_host = (
        env.get("WEBHOOK_HOST")
        or env.get("RAILWAY_PUBLIC_DOMAIN")
        or env.get("RAILWAY_STATIC_URL")
        or ""
    )
    host = _normalize_host(raw_host)
    if not host:
        raise ConfigError(
            "Set WEBHOOK_HOST (for example https://your-service.up.railway.app)"
        )

    webhook_secret = (env.get("WEBHOOK_SECRET") or "").strip() or _derive_webhook_secret(bot_token)
    if not _SECRET_RE.match(webhook_secret):
        raise ConfigError(
            "WEBHOOK_SECRET may contain only A-Z, a-z, 0-9, _ and - (1-256 characters)"
        )

    # В Railway у проекта могут быть окружения production и test с одним и тем же
    # BOT_TOKEN. Автоматически переустанавливать вебхук должно только production,
    # иначе тестовый деплой может перехватить обновления Telegram у боевого бота.
    # Явная переменная AUTO_SET_WEBHOOK=1/0 переопределяет это правило.
    auto_set_webhook = True
    environment_name = (env.get("RAILWAY_ENVIRONMENT_NAME") or "").strip().lower()
    if environment_name and environment_name not in {"production", "prod"}:
        auto_set_webhook = False
    override = (env.get("AUTO_SET_WEBHOOK") or "").strip().lower()
    if override in {"0", "false", "no", "off"}:
        auto_set_webhook = False
    elif override in {"1", "true", "yes", "on"}:
        auto_set_webhook = True

    timezone_name = (env.get("BOT_TIMEZONE") or "Europe/Moscow").strip()
    try:
        ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ConfigError(
            "BOT_TIMEZONE must be a valid IANA time zone, for example Europe/Moscow"
        ) from exc

    return Settings(
        bot_token=bot_token,
        bot_username=bot_username,
        webhook_url=f"{host}/webhook",
        webhook_secret=webhook_secret,
        auto_set_webhook=auto_set_webhook,
        timezone_name=timezone_name,
    )
