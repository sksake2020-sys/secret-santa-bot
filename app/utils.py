# app/utils.py
# Вспомогательные функции для бота.

from __future__ import annotations

import html
import re
import secrets
import string
from datetime import datetime, timezone

_CODE_ALPHABET = string.ascii_uppercase + string.digits
_GAME_CODE_RE = re.compile(r"^[A-Z0-9]{8}$")
_USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{5,32}$")


def utcnow_naive() -> datetime:
    """Текущее время UTC без tzinfo — так же, как уже хранится в PostgreSQL."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def generate_game_id(length: int = 8) -> str:
    """Генерирует код игры: 8 символов A-Z + 0-9."""
    return "".join(secrets.choice(_CODE_ALPHABET) for _ in range(length))


def is_game_code(value: str | None) -> bool:
    return bool(value and _GAME_CODE_RE.match(value.strip().upper()))


def escape_html(value) -> str:
    """Экранирует пользовательский текст для parse_mode=HTML."""
    if value is None:
        return ""
    return html.escape(str(value), quote=False)


def escape_limited(value, limit: int) -> str:
    """Экранирует текст и гарантирует, что результат не длиннее limit символов.

    Режет исходную строку до экранирования, чтобы не разорвать HTML-сущность
    вроде &lt; или &amp;.
    """
    raw = "" if value is None else str(value)
    escaped = escape_html(raw)
    if len(escaped) <= limit:
        return escaped
    if limit <= 1:
        return "…"[:limit]
    lo, hi = 0, len(raw)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if len(escape_html(raw[:mid])) <= limit - 1:
            lo = mid
        else:
            hi = mid - 1
    return escape_html(raw[:lo].rstrip()) + "…"


def clip(value, limit: int) -> str:
    """Обрезает обычный (не HTML) текст до limit символов."""
    text = "" if value is None else str(value)
    if len(text) <= limit:
        return text
    if limit <= 1:
        return "…"[:limit]
    return text[: limit - 1].rstrip() + "…"


def normalize_username(value: str | None) -> str | None:
    if not value:
        return None
    cleaned = str(value).strip().lstrip("@")
    return cleaned or None


def username_is_valid_for_link(username: str | None) -> bool:
    """Проверяет, можно ли сделать кликабельную ссылку https://t.me/<username>."""
    if not username:
        return False
    return bool(_USERNAME_RE.match(username))


def format_display_name(username: str | None, full_name: str | None, user_id: int) -> str:
    """Возвращает отображаемое имя (без HTML)."""
    if full_name:
        return str(full_name)
    if username:
        return "@" + str(username).lstrip("@")
    return str(user_id)
