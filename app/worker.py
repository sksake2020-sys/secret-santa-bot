# app/worker.py
# Telegram-бот на aiogram 3: карточки игр, подтверждения действий,
# пожелания по играм, безопасная рассылка получателей.
# Работает в отдельном потоке; Flask кладёт updates в потокобезопасную очередь.

import asyncio
import logging
import queue
import threading
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from aiogram.filters import Command, CommandObject, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    ErrorEvent,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Message,
    Update,
)

from app import messages as msg
from app.config import Settings
from app.manager import (
    MAX_BUDGET_LENGTH,
    MAX_GAME_NAME,
    MAX_WISHLIST_LENGTH,
    GameManager,
)
from app.utils import (
    clip,
    escape_html,
    escape_limited,
    is_game_code,
    normalize_username,
    utcnow_naive,
    username_is_valid_for_link,
)

logger = logging.getLogger(__name__)

ALLOWED_UPDATES = ["message", "callback_query"]
MAX_CARD_PARTICIPANTS = 30
MAX_GAME_BUTTONS = 30
MAX_DM_FAILURES_SHOWN = 15
WELCOME_IMAGE = Path(__file__).resolve().parent.parent / "assets" / "welcome.png"
DEADLINE_CHECK_INTERVAL = 30.0

STATUS_META = {
    "waiting": ("⏳", "Ждём участников"),
    "active": ("🎁", "Жеребьёвка проведена"),
    "finished": ("🏁", "Завершена"),
}


class NewGameStates(StatesGroup):
    waiting_name = State()
    waiting_budget = State()


class WishlistStates(StatesGroup):
    waiting_text = State()


class EditGameStates(StatesGroup):
    waiting_value = State()


# ---------------------------------------------------------------------------
# Рендеринг сообщений и клавиатур (проверяется тестами)
# ---------------------------------------------------------------------------


def _kb(rows) -> InlineKeyboardMarkup | None:
    if not rows:
        return None
    keyboard = []
    for row in rows:
        buttons = []
        for item in row:
            if isinstance(item, InlineKeyboardButton):
                buttons.append(item)
            else:
                text, data = item
                buttons.append(InlineKeyboardButton(text=text, callback_data=data))
        keyboard.append(buttons)
    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def main_menu_keyboard() -> InlineKeyboardMarkup:
    return _kb(
        [
            [("🆕 Создать игру", "m:new"), ("📋 Мои игры", "m:games")],
            [("🎁 Мой получатель", "m:targets"), ("✍️ Пожелания", "m:wish")],
            [("❓ Помощь", "m:help")],
        ]
    )


def _invite_url(bot_username: str, code: str) -> str:
    return f"https://t.me/{bot_username}?start=join_{code}"


def _share_url(bot_username: str, code: str, name: str) -> str:
    invite = _invite_url(bot_username, code)
    text = f"🎅 Присоединяйся к игре «{clip(name, 80)}» в Тайном Санте! Вот ссылка:"
    return (
        "https://t.me/share/url?url="
        + quote(invite, safe="")
        + "&text="
        + quote(text, safe="")
    )


def _progress_bar(done: int, total: int, width: int = 10) -> str:
    if total <= 0:
        return "▱" * width
    filled = max(0, min(width, round(done * width / total)))
    return "▰" * filled + "▱" * (width - filled)


def _person_html(username, full_name, user_id, *, limit: int = 48) -> str:
    """Имя участника для HTML-сообщения: ссылка на @username, если он валиден."""
    uname = normalize_username(str(username)) if username else None
    full = " ".join(str(full_name or "").split())
    if username_is_valid_for_link(uname):
        if full:
            mention = f"@{uname}"
            label = full if mention.lower() in full.lower() else f"{full} ({mention})"
        else:
            label = f"@{uname}"
        return f'<a href="https://t.me/{uname}">{escape_limited(label, limit)}</a>'
    if full:
        return escape_limited(full, limit)
    if uname:
        return escape_limited("@" + uname, limit)
    return escape_limited(str(user_id), limit)


def _date_display(iso: str | None) -> str:
    if not iso:
        return "—"
    try:
        return datetime.fromisoformat(str(iso)).strftime("%d.%m.%Y")
    except (TypeError, ValueError):
        return escape_limited(str(iso), 20)


def _format_local_datetime(value, timezone_name: str) -> str:
    """UTC naive/aware datetime (или ISO-строка) -> строка в часовом поясе бота."""
    if value is None:
        return ""
    try:
        parsed = datetime.fromisoformat(value) if isinstance(value, str) else value
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(ZoneInfo(timezone_name)).strftime("%d.%m.%Y %H:%M")
    except (TypeError, ValueError):
        return escape_limited(str(value), 24)


def _parse_local_deadline(text: str, tz: ZoneInfo) -> tuple[str, datetime | None]:
    """Разбирает 'ДД.ММ.ГГГГ ЧЧ:ММ' (или только дату) в UTC naive.

    Возвращает ("ok", utc_naive) | ("clear", None) | ("invalid", None).
    """
    raw = (text or "").strip()
    if raw.lower() in {"-", "—", "нет", "убрать", "сбросить"}:
        return "clear", None
    for fmt in ("%d.%m.%Y %H:%M", "%d.%m.%Y"):
        try:
            parsed = datetime.strptime(raw, fmt)
        except ValueError:
            continue
        if fmt == "%d.%m.%Y":
            parsed = parsed.replace(hour=23, minute=59)
        local = parsed.replace(tzinfo=tz)
        return "ok", local.astimezone(timezone.utc).replace(tzinfo=None)
    return "invalid", None


def _due_reminder_threshold(remaining: timedelta) -> str | None:
    """Какой порог автонапоминания применить при оставшемся времени."""
    seconds = remaining.total_seconds()
    if seconds <= 0:
        return None
    if remaining <= timedelta(hours=1):
        return "1h"
    if remaining <= timedelta(hours=24):
        return "24h"
    return None


def _format_remaining(remaining: timedelta) -> str:
    total = max(0, int(remaining.total_seconds()))
    if total <= 0:
        return "время вышло"
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days:
        return f"{days} дн. {hours} ч."
    if hours:
        return f"{hours} ч. {minutes} мин."
    return f"{max(1, minutes)} мин."


def _participant_line(index: int, info: dict, participant: dict, name_limit: int = 32) -> str:
    line = f"{index}. " + _person_html(
        participant.get("username"),
        participant.get("full_name"),
        participant.get("user_id"),
        limit=name_limit,
    )
    if participant.get("user_id") == info.get("creator_id"):
        line += " 👑"
    line += " 📝" if participant.get("has_wishlist") else " ❔"
    if participant.get("gift_sent"):
        line += " 🎁"
    return line


def _is_member(info: dict, user_id: int) -> bool:
    return any(p.get("user_id") == user_id for p in info.get("participants") or [])


def render_game_card(
    info: dict,
    user_id: int,
    bot_username: str | None = None,
    *,
    actions: bool = True,
    timezone_name: str = "Europe/Moscow",
) -> tuple[str, InlineKeyboardMarkup | None]:
    """Карточка игры: текст + кнопки в зависимости от роли и статуса."""
    code = str(info.get("id") or "")
    status = info.get("status") or "finished"
    icon, status_title = STATUS_META.get(status, STATUS_META["finished"])
    parts = info.get("participants") or []
    count = len(parts)
    wish_count = sum(1 for p in parts if p.get("has_wishlist"))
    sent_count = sum(1 for p in parts if p.get("gift_sent"))

    header_lines = [
        f"{icon} {status_title}",
        f"🔑 Код: <code>{escape_html(code)}</code>",
        f"👥 Участников: {count}",
        f"💰 Бюджет: {escape_limited(info.get('budget') or 'Без ограничений', MAX_BUDGET_LENGTH)}",
        f"👑 Создатель: {escape_limited(info.get('creator_name') or info.get('creator_id') or '—', 48)}",
        f"📅 Создана: {_date_display(info.get('created_at'))}",
    ]
    if info.get("wishlist_deadline_at"):
        header_lines.append(
            "⏰ Пожелания до: "
            + escape_limited(
                _format_local_datetime(info["wishlist_deadline_at"], timezone_name), 24
            )
        )
    if info.get("gift_deadline_at"):
        header_lines.append(
            "🎁 Подарки до: "
            + escape_limited(
                _format_local_datetime(info["gift_deadline_at"], timezone_name), 24
            )
        )

    lines = [
        f"<b>🎄 {escape_limited(info.get('name'), MAX_GAME_NAME)}</b>",
        "",
        "<blockquote>" + "\n".join(header_lines) + "</blockquote>",
        "",
        "📝 <b>Пожелания</b>",
        f"{_progress_bar(wish_count, count)}  {wish_count}/{count}",
    ]
    if status in ("active", "finished"):
        lines += [
            "",
            "🎁 <b>Подарки отправлены</b>",
            f"{_progress_bar(sent_count, count)}  {sent_count}/{count}",
        ]

    lines += ["", f"👥 <b>Участники</b>  <i>{count}</i>"]
    if parts:
        for index, participant in enumerate(parts[:MAX_CARD_PARTICIPANTS], 1):
            lines.append(_participant_line(index, info, participant))
        remaining = count - MAX_CARD_PARTICIPANTS
        if remaining > 0:
            lines.append(f"… и ещё {remaining} участников — команда /players {escape_html(code)}")
        lines.append("")
        legend = "👑 организатор · 📝 пожелания есть · ❔ нет пожеланий"
        if status != "waiting":
            legend += " · 🎁 подарок отправлен"
        lines.append(f"<i>{legend}</i>")
    else:
        lines.append(msg.NO_PARTICIPANTS)

    is_admin = info.get("creator_id") == user_id
    is_member = _is_member(info, user_id)
    me = next((p for p in parts if p.get("user_id") == user_id), None)
    note = ""
    rows = []

    if status == "waiting":
        if is_admin:
            note = (
                "Вы организатор. Проверьте состав и запустите жеребьёвку, когда все будут готовы."
                if actions
                else "Ждём участников."
            )
        elif is_member:
            note = (
                "Ждём остальных. Поделитесь приглашением с друзьями!"
                if actions
                else "Ждём участников."
            )
        elif actions:
            note = "Нажмите «🎁 Участвовать», чтобы присоединиться."
        else:
            note = f"Чтобы присоединиться, отправьте боту /join {escape_html(code)} в личном чате."

        if actions:
            if is_admin:
                rows = [
                    [("🎲 Провести жеребьёвку", f"g:start:{code}")],
                    [
                        ("📨 Пригласить", f"g:invite:{code}"),
                        ("🔔 Напоминания", f"g:remind:{code}"),
                    ],
                    [
                        ("✏️ Мои пожелания", f"g:wish:{code}"),
                        ("⚙️ Настройки", f"g:settings:{code}"),
                    ],
                    [("🗑 Удалить игру", f"g:delete:{code}")],
                ]
            elif is_member:
                rows = [
                    [("✏️ Мои пожелания", f"g:wish:{code}")],
                    [
                        ("📨 Пригласить друзей", f"g:invite:{code}"),
                        ("🚪 Выйти", f"g:leave:{code}"),
                    ],
                ]
            else:
                rows = [[("🎁 Участвовать", f"g:join:{code}")]]
    elif status == "active":
        if is_member:
            note = (
                "Жеребьёвка прошла. Получатель — в разделе «🎁 Мой получатель»."
                if actions
                else "Жеребьёвка проведена: игра идёт."
            )
        else:
            note = "Жеребьёвка уже проведена — присоединиться нельзя."
        if actions and is_member:
            gift_sent = bool(me and me.get("gift_sent"))
            rows = [
                [
                    ("🎁 Мой получатель", f"g:target:{code}"),
                    ("✏️ Пожелания", f"g:wish:{code}"),
                ],
                [
                    (
                        "↩️ Отменить отметку" if gift_sent else "✅ Подарок отправлен",
                        f"g:{'gift_unsent' if gift_sent else 'gift_sent'}:{code}",
                    )
                ],
            ]
            if is_admin:
                rows.append([("🔔 Напоминания", f"g:remind:{code}")])
                rows.append(
                    [
                        ("⚙️ Настройки", f"g:settings:{code}"),
                        ("🏁 Завершить игру", f"g:finish:{code}"),
                    ]
                )
    else:
        note = "Игра завершена. Спасибо всем за участие! 🎄"

    if note:
        lines.append("")
        lines.append(f"<i>{note}</i>")
    return "\n".join(lines), _kb(rows)


def render_games_list(games: list[dict]) -> tuple[str, InlineKeyboardMarkup | None]:
    text = msg.MY_GAMES_HEADER
    if len(games) > MAX_GAME_BUTTONS:
        text += f"\n\nПоказаны первые {MAX_GAME_BUTTONS} из {len(games)} игр."
    rows = []
    for game in games[:MAX_GAME_BUTTONS]:
        icon = STATUS_META.get(game.get("status"), STATUS_META["finished"])[0]
        label = f"{icon} {clip(game.get('name') or 'Без названия', 40)}"
        rows.append([(label, f"g:card:{game['id']}")])
    return text, _kb(rows)


def render_wishlist_choices(games: list[dict]) -> tuple[str, InlineKeyboardMarkup | None]:
    rows = []
    for game in games[:MAX_GAME_BUTTONS]:
        icon = STATUS_META.get(game.get("status"), STATUS_META["finished"])[0]
        label = f"{icon} {clip(game.get('name') or 'Без названия', 40)}"
        rows.append([(label, f"g:wish:{game['id']}")])
    return msg.WISHLIST_CHOOSE, _kb(rows)


def render_target_message(game_name: str, target: dict | None) -> str:
    if not target:
        return msg.TARGET_MISSING
    who = _person_html(
        target.get("username"),
        target.get("full_name"),
        target.get("user_id"),
        limit=80,
    )
    raw_wishlist = target.get("wishlist")
    if raw_wishlist and str(raw_wishlist).strip():
        wishlist_html = escape_limited(str(raw_wishlist).strip(), 2800)
    else:
        wishlist_html = (
            "Пожелания пока не указаны — загляните сюда позже, "
            "возможно, получатель их уже заполнил."
        )
    return (
        "<b>🎁 Ваш получатель</b>\n"
        f"<blockquote>🎄 Игра: <b>{escape_limited(game_name, MAX_GAME_NAME)}</b></blockquote>\n\n"
        f"👤 <b>Кому дарить</b>\n{who}\n\n"
        f"📝 <b>Пожелания</b>\n<blockquote>{wishlist_html}</blockquote>\n\n"
        "<i>Пожелания можно менять до конца игры. Откройте «🎁 Мой получатель» ещё раз, "
        "чтобы увидеть свежий текст.</i>"
    )


def render_participants(info: dict, limit: int = MAX_CARD_PARTICIPANTS) -> str:
    parts = info.get("participants") or []
    icon, status_title = STATUS_META.get(info.get("status"), STATUS_META["finished"])
    header = (
        "<b>👥 Участники</b>\n"
        f"<blockquote>🎄 <b>{escape_limited(info.get('name'), MAX_GAME_NAME)}</b>\n"
        f"{icon} {status_title} · всего: {len(parts)}</blockquote>\n\n"
    )
    if not parts:
        return header + msg.NO_PARTICIPANTS
    lines = [_participant_line(i, info, p) for i, p in enumerate(parts[:limit], 1)]
    text = header + "\n".join(lines)
    remaining = len(parts) - limit
    if remaining > 0:
        text += f"\n\n… и ещё {remaining} участников."
    legend = "👑 организатор · 📝 пожелания есть · ❔ нет пожеланий"
    if info.get("status") != "waiting":
        legend += " · 🎁 подарок отправлен"
    text += f"\n\n<i>{legend}</i>"
    return text


def _full_name(user) -> str:
    full = " ".join(filter(None, [getattr(user, "first_name", None), getattr(user, "last_name", None)])).strip()
    return full or getattr(user, "username", None) or str(user.id)


def _dm_failure_reason(exc: Exception) -> str:
    if isinstance(exc, TelegramForbiddenError):
        return "бот не может написать первым — нужно нажать /start в личном чате"
    if isinstance(exc, TelegramRetryAfter):
        return "Telegram просит повторить позже"
    if isinstance(exc, TelegramBadRequest):
        return "Telegram отклонил отправку сообщения"
    return "временная ошибка отправки"


async def _deliver_dm(bot: Bot, chat_id: int, text: str, markup=None) -> str | None:
    """Личное сообщение с одним повтором при TelegramRetryAfter.

    Возвращает None при успехе или короткую причину ошибки (без деталей
    исключений, чтобы не показывать их пользователю).
    """
    for attempt in range(2):
        try:
            await bot.send_message(chat_id=chat_id, text=text, reply_markup=markup)
            return None
        except TelegramRetryAfter as exc:
            if attempt == 0:
                await asyncio.sleep(min(exc.retry_after, 30))
                continue
            logger.warning("DM rate limited: chat=%s", chat_id)
            return _dm_failure_reason(exc)
        except Exception as exc:
            logger.warning("DM failed: chat=%s error=%s", chat_id, type(exc).__name__)
            return _dm_failure_reason(exc)
    return "временная ошибка отправки"


def _bot_commands() -> list[BotCommand]:
    return [
        BotCommand(command="start", description="Открыть меню"),
        BotCommand(command="newgame", description="Создать новую игру"),
        BotCommand(command="mygames", description="Мои игры"),
        BotCommand(command="join", description="Присоединиться по коду"),
        BotCommand(command="gameinfo", description="Информация об игре"),
        BotCommand(command="players", description="Участники игры"),
        BotCommand(command="wish", description="Пожелания к подарку"),
        BotCommand(command="mytargets", description="Мой получатель"),
        BotCommand(command="startgame", description="Провести жеребьёвку"),
        BotCommand(command="finishgame", description="Завершить игру"),
        BotCommand(command="leave", description="Выйти из игры"),
        BotCommand(command="help", description="Помощь"),
    ]


# ---------------------------------------------------------------------------
# Обработчики Telegram
# ---------------------------------------------------------------------------


def _register_handlers(router: Router, bot: Bot, settings: Settings) -> None:
    bot_username = settings.bot_username
    private_link = f"https://t.me/{bot_username}"
    local_tz = ZoneInfo(settings.timezone_name)

    def private_only_text() -> str:
        return msg.PRIVATE_ONLY.format(
            link=f'<a href="{private_link}">@{escape_html(bot_username)}</a>'
        )

    async def _edit_or_send(target: Message, text: str, markup) -> None:
        try:
            await target.edit_text(text, reply_markup=markup)
            return
        except TelegramBadRequest as exc:
            if "message is not modified" in str(exc):
                return
            logger.info("edit_text failed (%s), sending a new message", type(exc).__name__)
        except Exception as exc:
            logger.warning("edit_text failed (%s), sending a new message", type(exc).__name__)
        try:
            await target.answer(text, reply_markup=markup)
        except Exception:
            logger.exception("Could not send replacement message")

    async def _send_dm(chat_id: int, text: str, markup=None) -> str | None:
        return await _deliver_dm(bot, chat_id, text, markup)

    def _format_failure_lines(failures) -> str:
        lines = []
        for person, reason in failures[:MAX_DM_FAILURES_SHOWN]:
            who = _person_html(
                person.get("giver_username", person.get("username")),
                person.get("giver_full_name", person.get("full_name")),
                person.get("giver_id", person.get("user_id")),
                limit=40,
            )
            lines.append(f"• {who} — {reason}")
        hidden = len(failures) - MAX_DM_FAILURES_SHOWN
        if hidden > 0:
            lines.append(f"… и ещё {hidden} участников.")
        return "\n".join(lines)

    # ---------------- вспомогательные сценарии ----------------

    async def _send_games_list(target: Message, uid: int) -> None:
        games = GameManager.get_my_games(uid)
        if not games:
            await target.answer(msg.GAMES_EMPTY)
            return
        text, markup = render_games_list(games)
        await target.answer(text, reply_markup=markup)

    async def _send_targets(target: Message, uid: int, game_id: str | None = None) -> None:
        results = GameManager.get_my_targets(uid)
        if game_id is not None:
            code = game_id.strip().upper()
            results = [r for r in results if r["game_id"] == code]
        if not results:
            await target.answer(msg.TARGET_FOR_GAME_EMPTY if game_id else msg.TARGETS_EMPTY)
            return
        for row in results:
            if not row.get("target_id"):
                await target.answer(msg.TARGET_MISSING)
                continue
            target_data = {
                "user_id": row["target_id"],
                "username": row.get("target_username"),
                "full_name": row.get("target_full_name"),
                "wishlist": row.get("target_wishlist"),
            }
            await target.answer(render_target_message(row["game_name"], target_data))

    async def _prompt_wishlist(target: Message, state: FSMContext, info: dict) -> None:
        await state.clear()
        await state.set_state(WishlistStates.waiting_text)
        await state.update_data(game_id=info["id"])
        await target.answer(
            msg.WISHLIST_PROMPT.format(name=escape_limited(info.get("name"), MAX_GAME_NAME)),
            reply_markup=_kb([[("❌ Отмена", "cancel")]]),
        )

    async def _show_wishlist_choices(target: Message, state: FSMContext, uid: int) -> None:
        games = [
            g
            for g in GameManager.get_my_games(uid)
            if g["status"] in ("waiting", "active")
        ]
        if not games:
            await target.answer(msg.WISHLIST_NO_GAMES)
            return
        if len(games) == 1:
            info = GameManager.get_game_info(games[0]["id"])
            if not info:
                await target.answer(msg.GAME_NOT_FOUND)
                return
            await _prompt_wishlist(target, state, info)
            return
        text, markup = render_wishlist_choices(games)
        await target.answer(text, reply_markup=markup)

    async def _save_wishlist(target: Message, uid: int, code: str, name: str, wish: str) -> None:
        ok, result = GameManager.set_wishlist(code, uid, wish)
        if ok:
            await target.answer(
                msg.WISHLIST_SAVED.format(name=escape_limited(name, MAX_GAME_NAME))
            )
        else:
            await target.answer(result)

    async def _finish_newgame(target: Message, user, state: FSMContext, budget: str | None) -> None:
        data = await state.get_data()
        name = (data.get("name") or "").strip()
        await state.clear()
        # user передаётся отдельно: у callback.message.from_user — это сам бот.
        try:
            game = GameManager.create_game(
                user.id,
                _full_name(user),
                name,
                normalize_username(user.username),
                budget,
            )
        except Exception:
            logger.exception("Failed to create game")
            await target.answer(msg.CREATE_GAME_ERROR)
            return
        url = _invite_url(bot_username, game["id"])
        invite_html = f'<a href="{url}">{escape_html(url)}</a>'
        text = msg.GAME_CREATED.format(
            name=escape_limited(game["name"], MAX_GAME_NAME),
            code=escape_html(game["id"]),
            budget=escape_limited(game["budget"], MAX_BUDGET_LENGTH),
            invite_link=invite_html,
        )
        share_url = _share_url(bot_username, game["id"], game["name"])
        await target.answer(
            text,
            reply_markup=_kb(
                [
                    [("📋 Открыть карточку", f"g:card:{game['id']}")],
                    [InlineKeyboardButton(text="📤 Поделиться игрой", url=share_url)],
                ]
            ),
        )

    async def _handle_wish_command(target: Message, state: FSMContext, uid: int) -> None:
        raw = target.text or ""
        parts = raw.split(maxsplit=2)
        arg = parts[1] if len(parts) > 1 else None
        rest = raw[len(parts[0]):].strip() if parts else ""

        if arg and is_game_code(arg):
            code = arg.upper()
            info = GameManager.get_game_info(code)
            if info is not None or len(parts) > 2:
                if not info:
                    await target.answer(msg.GAME_NOT_FOUND)
                    return
                if info["status"] == "finished":
                    await target.answer(msg.WISHLIST_GAME_FINISHED)
                    return
                if not _is_member(info, uid):
                    await target.answer(msg.NOT_IN_GAME)
                    return
                wish = parts[2].strip() if len(parts) > 2 else ""
                if wish:
                    await _save_wishlist(target, uid, code, info["name"], wish)
                    return
                await _prompt_wishlist(target, state, info)
                return

        games = [
            g
            for g in GameManager.get_my_games(uid)
            if g["status"] in ("waiting", "active")
        ]
        if not games:
            await target.answer(msg.WISHLIST_NO_GAMES)
            return
        if len(games) == 1:
            if rest:
                info = GameManager.get_game_info(games[0]["id"])
                name = info["name"] if info else games[0]["name"]
                await _save_wishlist(target, uid, games[0]["id"], name, rest)
                return
            info = GameManager.get_game_info(games[0]["id"])
            if not info:
                await target.answer(msg.GAME_NOT_FOUND)
                return
            await _prompt_wishlist(target, state, info)
            return

        text, markup = render_wishlist_choices(games)
        if rest:
            text = (
                "✍️ У вас несколько активных игр. Выберите игру кнопкой ниже, "
                "а затем отправьте пожелания ещё раз.\n\n" + text
            )
        await target.answer(text, reply_markup=markup)

    def _start_confirmation(info: dict, uid: int) -> tuple[str, InlineKeyboardMarkup | None]:
        code = info["id"]
        back = _kb([[("⬅️ К игре", f"g:card:{code}")]])
        if info["creator_id"] != uid:
            return msg.START_NOT_ADMIN, back
        if info["status"] == "active":
            return msg.START_ALREADY, back
        if info["status"] == "finished":
            return msg.ALREADY_FINISHED, back
        count = len(info.get("participants") or [])
        if count < 2:
            return (
                msg.START_NEED_MORE.format(
                    name=escape_limited(info["name"], MAX_GAME_NAME), count=count
                ),
                back,
            )
        return (
            msg.START_CONFIRM.format(
                name=escape_limited(info["name"], MAX_GAME_NAME), count=count
            ),
            _kb(
                [
                    [("🎲 Да, распределить", f"g:start_yes:{code}")],
                    [("⬅️ К игре", f"g:card:{code}")],
                ]
            ),
        )

    def _finish_confirmation(info: dict, uid: int) -> tuple[str, InlineKeyboardMarkup | None]:
        code = info["id"]
        back = _kb([[("⬅️ К игре", f"g:card:{code}")]])
        if info["creator_id"] != uid:
            return msg.FINISH_NOT_ADMIN, back
        if info["status"] == "finished":
            return msg.ALREADY_FINISHED, back
        if info["status"] == "waiting":
            return msg.FINISH_NOT_STARTED, back
        return (
            msg.FINISH_CONFIRM.format(name=escape_limited(info["name"], MAX_GAME_NAME)),
            _kb(
                [
                    [("🏁 Да, завершить", f"g:finish_yes:{code}")],
                    [("⬅️ К игре", f"g:card:{code}")],
                ]
            ),
        )

    def _delete_confirmation(info: dict, uid: int) -> tuple[str, InlineKeyboardMarkup | None]:
        code = info["id"]
        back = _kb([[("⬅️ К игре", f"g:card:{code}")]])
        if info["creator_id"] != uid:
            return "👑 Только создатель может удалить игру.", back
        if info["status"] == "finished":
            return "🏁 Завершённую игру удалить нельзя.", back
        if info["status"] == "active":
            return "⏳ Нельзя удалить игру после начала жеребьёвки. Сначала завершите её.", back
        count = len(info.get("participants") or [])
        return (
            msg.DELETE_CONFIRM.format(
                name=escape_limited(info["name"], MAX_GAME_NAME), count=count
            ),
            _kb(
                [
                    [("🗑 Да, удалить", f"g:delete_yes:{code}")],
                    [("⬅️ К игре", f"g:card:{code}")],
                ]
            ),
        )

    async def _send_start_confirmation(target: Message, uid: int, code: str) -> None:
        info = GameManager.get_game_info(code)
        if not info:
            await target.answer(msg.GAME_NOT_FOUND)
            return
        text, markup = _start_confirmation(info, uid)
        await target.answer(text, reply_markup=markup)

    async def _send_finish_confirmation(target: Message, uid: int, code: str) -> None:
        info = GameManager.get_game_info(code)
        if not info:
            await target.answer(msg.GAME_NOT_FOUND)
            return
        text, markup = _finish_confirmation(info, uid)
        await target.answer(text, reply_markup=markup)

    async def _do_start_game(target: Message, uid: int, code: str) -> None:
        ok, result = GameManager.start_game(code, uid)
        if not ok:
            await _edit_or_send(
                target, result, _kb([[("⬅️ К игре", f"g:card:{code}")]])
            )
            return

        info = GameManager.get_game_info(code)
        if not info:
            await _edit_or_send(target, msg.ERROR_GENERIC, None)
            return

        name = info["name"]
        count = len(info.get("participants") or [])
        assignments = GameManager.get_game_assignments(code)
        failures: list[tuple[dict, str]] = []
        sent = 0

        for assignment in assignments:
            notification = render_target_message(name, assignment["target"])
            reason = await _send_dm(assignment["giver_id"], notification)
            if reason is None:
                sent += 1
            else:
                failures.append((assignment, reason))

        summary = msg.START_DONE.format(
            name=escape_limited(name, MAX_GAME_NAME), count=count, sent=sent
        )
        await _edit_or_send(
            target, summary, _kb([[("📋 Карточка игры", f"g:card:{code}")]])
        )
        if failures:
            await target.answer(
                msg.START_DM_FAILED.format(failures=_format_failure_lines(failures))
            )

    async def _do_finish_game(target: Message, uid: int, info: dict, code: str) -> None:
        ok, result = GameManager.finish_game(code, uid)
        if not ok:
            await _edit_or_send(
                target, result, _kb([[("⬅️ К игре", f"g:card:{code}")]])
            )
            return
        name = info["name"]
        await _edit_or_send(
            target, msg.FINISH_DONE.format(name=escape_limited(name, MAX_GAME_NAME)), None
        )
        notify_text = msg.FINISH_NOTIFY.format(name=escape_limited(name, MAX_GAME_NAME))
        for participant in info.get("participants") or []:
            if participant["user_id"] == uid:
                continue
            await _send_dm(participant["user_id"], notify_text)

    # ---------------- приглашения, напоминания, статус подарков ----------------

    async def _show_invite_screen(target: Message, uid: int, info: dict) -> None:
        code = info["id"]
        if info["status"] != "waiting":
            await _edit_or_send(
                target, msg.INVITE_UNAVAILABLE, _kb([[("⬅️ К игре", f"g:card:{code}")]])
            )
            return
        if not _is_member(info, uid):
            await target.answer(msg.NOT_IN_GAME)
            return
        url = _invite_url(bot_username, code)
        text = msg.INVITE_SCREEN.format(
            name=escape_limited(info["name"], MAX_GAME_NAME),
            code=escape_html(code),
            invite_url=escape_html(url),
        )
        markup = _kb(
            [
                [
                    InlineKeyboardButton(
                        text="📤 Поделиться",
                        url=_share_url(bot_username, code, info["name"]),
                    )
                ],
                [("⬅️ К игре", f"g:card:{code}")],
            ]
        )
        await _edit_or_send(target, text, markup)

    def _reminder_menu(info: dict) -> tuple[str, InlineKeyboardMarkup | None]:
        code = info["id"]
        parts = info.get("participants") or []
        count = len(parts)
        no_wishlist = sum(1 for p in parts if not p.get("has_wishlist"))
        not_sent = sum(1 for p in parts if not p.get("gift_sent"))
        name = escape_limited(info["name"], MAX_GAME_NAME)
        rows = [[("✍️ Напомнить о пожеланиях", f"g:remind_wish:{code}")]]
        if info["status"] == "active":
            rows.append([("🎁 Напомнить о подарках", f"g:remind_gift:{code}")])
            text = msg.REMIND_MENU.format(
                name=name, no_wishlist=no_wishlist, count=count, not_sent=not_sent
            )
        else:
            text = msg.REMIND_MENU_WAITING.format(
                name=name, no_wishlist=no_wishlist, count=count
            )
        rows.append([("⬅️ К игре", f"g:card:{code}")])
        return text, _kb(rows)

    async def _do_remind_wish(target: Message, uid: int, info: dict) -> None:
        if info["creator_id"] != uid:
            await target.answer(msg.REMIND_ADMIN_ONLY)
            return
        if info["status"] == "finished":
            await target.answer(msg.ALREADY_FINISHED)
            return
        missing = [
            p for p in info.get("participants") or [] if not p.get("has_wishlist")
        ]
        if not missing:
            await target.answer(msg.REMIND_WISH_NONE)
            return
        text = msg.REMIND_WISH_DM.format(name=escape_limited(info["name"], MAX_GAME_NAME))
        markup = _kb([[("✍️ Указать пожелания", f"g:wish:{info['id']}")]])
        failures = []
        sent = 0
        for participant in missing:
            reason = await _send_dm(participant["user_id"], text, markup)
            if reason is None:
                sent += 1
            else:
                failures.append((participant, reason))
        result = msg.REMIND_WISH_RESULT.format(sent=sent, total=len(missing))
        if failures:
            result += "\n\n" + msg.DM_FAILED_NOTE.format(
                failures=_format_failure_lines(failures)
            )
        await target.answer(result)

    async def _do_remind_gift(target: Message, uid: int, info: dict) -> None:
        if info["creator_id"] != uid:
            await target.answer(msg.REMIND_ADMIN_ONLY)
            return
        if info["status"] != "active":
            await target.answer(msg.REMIND_GIFT_UNAVAILABLE)
            return
        participants = info.get("participants") or []
        if not participants:
            await target.answer(msg.NO_PARTICIPANTS)
            return
        text = msg.REMIND_GIFT_DM.format(name=escape_limited(info["name"], MAX_GAME_NAME))
        markup = _kb([[("🎁 Мой получатель", f"g:target:{info['id']}")]])
        failures = []
        sent = 0
        for participant in participants:
            reason = await _send_dm(participant["user_id"], text, markup)
            if reason is None:
                sent += 1
            else:
                failures.append((participant, reason))
        result = msg.REMIND_GIFT_RESULT.format(sent=sent, total=len(participants))
        if failures:
            result += "\n\n" + msg.DM_FAILED_NOTE.format(
                failures=_format_failure_lines(failures)
            )
        await target.answer(result)

    async def _handle_gift_status(target: Message, user, code: str, sent: bool) -> None:
        uid = user.id
        info = GameManager.get_game_info(code)
        if not info:
            await target.answer(msg.GAME_NOT_FOUND)
            return
        if info["status"] == "finished":
            await target.answer(msg.ALREADY_FINISHED)
            return
        if info["status"] != "active":
            await target.answer("⏳ Сначала должна пройти жеребьёвка.")
            return
        if not _is_member(info, uid):
            await target.answer(msg.NOT_IN_GAME)
            return
        ok, result = GameManager.set_gift_sent(code, uid, sent)
        if not ok:
            await target.answer(result)
            return
        fresh = GameManager.get_game_info(code) or info
        card_text, markup = render_game_card(
            fresh, uid, bot_username, actions=True,
            timezone_name=settings.timezone_name,
        )
        await _edit_or_send(target, card_text, markup)

        # Организатор не видит чужое сообщение-карточку, поэтому присылаем ему уведомление.
        if fresh["creator_id"] != uid:
            sent_count = sum(
                1 for p in fresh.get("participants") or [] if p.get("gift_sent")
            )
            count = len(fresh.get("participants") or [])
            who = _person_html(
                user.username, _full_name(user), uid, limit=48
            )
            template = (
                msg.GIFT_SENT_ADMIN_NOTIFY if sent else msg.GIFT_UNSENT_ADMIN_NOTIFY
            )
            notice = template.format(
                who=who,
                name=escape_limited(fresh["name"], MAX_GAME_NAME),
                sent=sent_count,
                count=count,
            )
            await _send_dm(
                fresh["creator_id"],
                notice,
                _kb([[("📋 Открыть карточку", f"g:card:{code}")]]),
            )

    # ---------------- настройки игры и дедлайны ----------------

    def _deadline_display(value, now_utc: datetime | None = None) -> str:
        if value is None:
            return msg.DEADLINE_EMPTY
        text = _format_local_datetime(value, settings.timezone_name)
        if now_utc is not None:
            try:
                parsed = datetime.fromisoformat(value) if isinstance(value, str) else value
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                if parsed <= now_utc:
                    text += msg.DEADLINE_PASSED_SUFFIX
            except (TypeError, ValueError):
                pass
        return text

    def _settings_view(info: dict) -> tuple[str, InlineKeyboardMarkup | None]:
        code = info["id"]
        now_utc = datetime.now(timezone.utc)
        text = msg.SETTINGS_SCREEN.format(
            name=escape_limited(info["name"], MAX_GAME_NAME),
            budget=escape_limited(
                info.get("budget") or "Без ограничений", MAX_BUDGET_LENGTH
            ),
            wish_deadline=_deadline_display(info.get("wishlist_deadline_at"), now_utc),
            gift_deadline=_deadline_display(info.get("gift_deadline_at"), now_utc),
        )
        markup = _kb(
            [
                [
                    ("✏️ Название", f"g:set_name:{code}"),
                    ("💰 Бюджет", f"g:set_budget:{code}"),
                ],
                [("⏰ Дедлайн пожеланий", f"g:set_wish_deadline:{code}")],
                [("🎁 Дедлайн подарков", f"g:set_gift_deadline:{code}")],
                [
                    ("🧹 Убрать дедлайны", f"g:clear_deadlines:{code}"),
                    ("⬅️ К игре", f"g:card:{code}"),
                ],
            ]
        )
        return text, markup

    async def _show_settings_prompt(
        target: Message, state: FSMContext, info: dict, field: str
    ) -> None:
        code = info["id"]
        await state.clear()
        await state.set_state(EditGameStates.waiting_value)
        await state.update_data(game_id=code, field=field)
        if field == "name":
            text = msg.SETTINGS_NAME_PROMPT.format(
                name=escape_limited(info["name"], MAX_GAME_NAME)
            )
        elif field == "budget":
            text = msg.SETTINGS_BUDGET_PROMPT.format(
                budget=escape_limited(
                    info.get("budget") or "Без ограничений", MAX_BUDGET_LENGTH
                )
            )
        else:
            title = (
                msg.DEADLINE_TITLE_WISHLIST
                if field == "wishlist_deadline"
                else msg.DEADLINE_TITLE_GIFT
            )
            now_local = datetime.now(local_tz)
            example = (now_local + timedelta(days=1)).strftime("%d.%m.%Y %H:%M")
            text = msg.DEADLINE_PROMPT.format(
                title=title,
                name=escape_limited(info["name"], MAX_GAME_NAME),
                now=now_local.strftime("%d.%m.%Y %H:%M"),
                tz=escape_html(settings.timezone_name),
                example=example,
            )
        await target.answer(text, reply_markup=_kb([[("❌ Отмена", "cancel")]]))

    # ---------------- команды ----------------

    @router.message(CommandStart())
    async def cmd_start(message: Message, command: CommandObject, state: FSMContext) -> None:
        if message.chat.type != "private":
            await message.answer(private_only_text())
            return
        await state.clear()
        user = message.from_user
        uid = user.id
        payload = (command.args or "").strip()

        if payload.lower().startswith("join_"):
            code = payload[5:].strip().upper()
            info = GameManager.get_game_info(code)
            if not info:
                await message.answer(msg.GAME_NOT_FOUND)
                return
            ok, result = GameManager.join_game(
                code,
                uid,
                normalize_username(user.username),
                _full_name(user),
            )
            if ok:
                fresh = GameManager.get_game_info(code) or info
                await message.answer(
                    msg.JOIN_SUCCESS.format(name=escape_limited(fresh["name"], MAX_GAME_NAME))
                )
                text, markup = render_game_card(
                    fresh, uid, bot_username, actions=True,
                    timezone_name=settings.timezone_name,
                )
                await message.answer(text, reply_markup=markup)
            else:
                await message.answer(result)
                text, markup = render_game_card(
                    info, uid, bot_username, actions=True,
                    timezone_name=settings.timezone_name,
                )
                await message.answer(text, reply_markup=markup)
            return

        if WELCOME_IMAGE.is_file():
            try:
                await bot.send_photo(
                    chat_id=message.chat.id,
                    photo=FSInputFile(str(WELCOME_IMAGE)),
                    caption=msg.WELCOME_TEXT,
                    reply_markup=main_menu_keyboard(),
                )
                return
            except Exception as exc:
                logger.warning(
                    "Welcome photo failed (%s), falling back to text",
                    type(exc).__name__,
                )
        await message.answer(msg.WELCOME_TEXT, reply_markup=main_menu_keyboard())

    @router.message(Command("help"))
    async def cmd_help(message: Message, state: FSMContext) -> None:
        await state.clear()
        await message.answer(msg.HELP_TEXT)

    @router.message(Command("cancel"))
    async def cmd_cancel(message: Message, state: FSMContext) -> None:
        had_state = await state.get_state() is not None
        await state.clear()
        await message.answer(msg.CANCEL_DONE if had_state else msg.NOTHING_TO_CANCEL)

    @router.message(Command("newgame"))
    async def cmd_newgame(message: Message, state: FSMContext) -> None:
        if message.chat.type != "private":
            await message.answer(private_only_text())
            return
        await state.clear()
        await state.set_state(NewGameStates.waiting_name)
        await message.answer(
            msg.NEWGAME_PROMPT, reply_markup=_kb([[("❌ Отмена", "cancel")]])
        )

    @router.message(Command("join"))
    async def cmd_join(message: Message, state: FSMContext) -> None:
        await state.clear()
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            await message.answer(msg.JOIN_USAGE)
            return
        code = parts[1].strip().upper()
        user = message.from_user
        uid = user.id
        info = GameManager.get_game_info(code)
        if not info:
            await message.answer(msg.GAME_NOT_FOUND)
            return
        ok, result = GameManager.join_game(
            code, uid, normalize_username(user.username), _full_name(user)
        )
        if ok:
            await message.answer(
                msg.JOIN_SUCCESS.format(name=escape_limited(info["name"], MAX_GAME_NAME))
            )
        else:
            await message.answer(result)
        if message.chat.type == "private":
            fresh = GameManager.get_game_info(code) or info
            text, markup = render_game_card(
                fresh, uid, bot_username, actions=True,
                timezone_name=settings.timezone_name,
            )
            await message.answer(text, reply_markup=markup)

    @router.message(Command("leave"))
    async def cmd_leave(message: Message, state: FSMContext) -> None:
        if message.chat.type != "private":
            await message.answer(private_only_text())
            return
        await state.clear()
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            await message.answer(msg.LEAVE_USAGE)
            return
        code = parts[1].strip().upper()
        info = GameManager.get_game_info(code)
        ok, result = GameManager.leave_game(code, message.from_user.id)
        if ok:
            name = info["name"] if info else code
            await message.answer(
                msg.LEAVE_DONE.format(name=escape_limited(name, MAX_GAME_NAME))
            )
        else:
            await message.answer(result)

    @router.message(Command("mygames"))
    async def cmd_mygames(message: Message, state: FSMContext) -> None:
        if message.chat.type != "private":
            await message.answer(private_only_text())
            return
        await state.clear()
        await _send_games_list(message, message.from_user.id)

    @router.message(Command("mytargets", "mytarget"))
    async def cmd_mytargets(message: Message, state: FSMContext) -> None:
        if message.chat.type != "private":
            await message.answer(private_only_text())
            return
        await state.clear()
        await _send_targets(message, message.from_user.id)

    @router.message(Command("wish"))
    async def cmd_wish(message: Message, state: FSMContext) -> None:
        if message.chat.type != "private":
            await message.answer(private_only_text())
            return
        await state.clear()
        await _handle_wish_command(message, state, message.from_user.id)

    @router.message(Command("gameinfo"))
    async def cmd_gameinfo(
        message: Message, command: CommandObject, state: FSMContext
    ) -> None:
        await state.clear()
        args = (command.args or "").strip().split()
        if not args:
            await message.answer(msg.GAMEINFO_USAGE)
            return
        code = args[0].upper()
        info = GameManager.get_game_info(code)
        if not info:
            await message.answer(msg.GAME_NOT_FOUND)
            return
        actions = message.chat.type == "private"
        text, markup = render_game_card(
            info, message.from_user.id, bot_username, actions=actions,
            timezone_name=settings.timezone_name,
        )
        await message.answer(text, reply_markup=markup)

    @router.message(Command("players"))
    async def cmd_players(
        message: Message, command: CommandObject, state: FSMContext
    ) -> None:
        await state.clear()
        uid = message.from_user.id
        args = (command.args or "").strip().split()
        if args:
            code = args[0].upper()
        else:
            games = [
                g
                for g in GameManager.get_my_games(uid)
                if g["status"] in ("waiting", "active")
            ]
            if not games:
                await message.answer(msg.PLAYERS_NO_ACTIVE_GAME)
                return
            code = games[0]["id"]
        info = GameManager.get_game_info(code)
        if not info:
            await message.answer(msg.GAME_NOT_FOUND)
            return
        await message.answer(render_participants(info))

    @router.message(Command("startgame"))
    async def cmd_startgame(
        message: Message, command: CommandObject, state: FSMContext
    ) -> None:
        if message.chat.type != "private":
            await message.answer(private_only_text())
            return
        await state.clear()
        uid = message.from_user.id
        args = (command.args or "").strip().split()
        if args:
            await _send_start_confirmation(message, uid, args[0].upper())
            return
        candidates = [
            g
            for g in GameManager.get_my_games(uid)
            if g["is_admin"] and g["status"] == "waiting"
        ]
        if not candidates:
            await message.answer(msg.NO_WAITING_GAMES)
            return
        if len(candidates) == 1:
            await _send_start_confirmation(message, uid, candidates[0]["id"])
            return
        markup = _kb(
            [
                [(f"🎲 {clip(g['name'], 40)}", f"g:start:{g['id']}")]
                for g in candidates[:MAX_GAME_BUTTONS]
            ]
        )
        await message.answer(msg.CHOOSE_GAME_START, reply_markup=markup)

    @router.message(Command("finishgame"))
    async def cmd_finishgame(
        message: Message, command: CommandObject, state: FSMContext
    ) -> None:
        if message.chat.type != "private":
            await message.answer(private_only_text())
            return
        await state.clear()
        uid = message.from_user.id
        args = (command.args or "").strip().split()
        if args:
            await _send_finish_confirmation(message, uid, args[0].upper())
            return
        candidates = [
            g
            for g in GameManager.get_my_games(uid)
            if g["is_admin"] and g["status"] == "active"
        ]
        if not candidates:
            await message.answer(msg.NO_ACTIVE_ADMIN_GAMES)
            return
        if len(candidates) == 1:
            await _send_finish_confirmation(message, uid, candidates[0]["id"])
            return
        markup = _kb(
            [
                [(f"🏁 {clip(g['name'], 40)}", f"g:finish:{g['id']}")]
                for g in candidates[:MAX_GAME_BUTTONS]
            ]
        )
        await message.answer(msg.CHOOSE_GAME_FINISH, reply_markup=markup)

    @router.message(Command("status"))
    async def cmd_status(message: Message, state: FSMContext) -> None:
        if message.chat.type != "private":
            await message.answer(private_only_text())
            return
        await state.clear()
        stats = GameManager.get_stats()
        await message.answer(msg.BOT_STATUS.format(**stats))

    # ---------------- пошаговый ввод (FSM) ----------------
    # Зарегистрированы после команд: команда во время ввода не станет названием игры.

    @router.message(StateFilter(NewGameStates.waiting_name), F.text)
    async def on_newgame_name(message: Message, state: FSMContext) -> None:
        if message.chat.type != "private":
            return
        name = (message.text or "").strip()
        if not name or len(name) > MAX_GAME_NAME:
            await message.answer(msg.NEWGAME_NAME_INVALID)
            return
        await state.update_data(name=name)
        await state.set_state(NewGameStates.waiting_budget)
        await message.answer(
            msg.BUDGET_PROMPT.format(name=escape_limited(name, MAX_GAME_NAME)),
            reply_markup=_kb(
                [
                    [("⏭ Пропустить", "skip_budget")],
                    [("❌ Отмена", "cancel")],
                ]
            ),
        )

    @router.message(StateFilter(NewGameStates.waiting_budget), F.text)
    async def on_newgame_budget(message: Message, state: FSMContext) -> None:
        if message.chat.type != "private":
            return
        text = (message.text or "").strip()
        if text.lower() in {"-", "—", "без ограничений", "пропустить", "нет"}:
            budget = None
        else:
            if len(text) > MAX_BUDGET_LENGTH:
                await message.answer(msg.BUDGET_INVALID)
                return
            budget = text
        await _finish_newgame(message, message.from_user, state, budget)

    @router.message(StateFilter(WishlistStates.waiting_text), F.text)
    async def on_wishlist_text(message: Message, state: FSMContext) -> None:
        if message.chat.type != "private":
            return
        text = (message.text or "").strip()
        if not text:
            await message.answer(msg.WISHLIST_EMPTY)
            return
        if len(text) > MAX_WISHLIST_LENGTH:
            await message.answer(
                msg.WISHLIST_TOO_LONG.format(length=len(text), max=MAX_WISHLIST_LENGTH)
            )
            return
        data = await state.get_data()
        code = data.get("game_id")
        if not code:
            await state.clear()
            await message.answer(msg.ERROR_GENERIC)
            return
        info = GameManager.get_game_info(code)
        if not info or info["status"] == "finished":
            await state.clear()
            await message.answer(msg.WISHLIST_GAME_UNAVAILABLE)
            return
        ok, result = GameManager.set_wishlist(code, message.from_user.id, text)
        if ok:
            await state.clear()
            await message.answer(
                msg.WISHLIST_SAVED.format(name=escape_limited(info["name"], MAX_GAME_NAME))
            )
        else:
            await message.answer(result)

    @router.message(StateFilter(EditGameStates.waiting_value), F.text)
    async def on_settings_value(message: Message, state: FSMContext) -> None:
        if message.chat.type != "private":
            return
        data = await state.get_data()
        code = data.get("game_id")
        field = data.get("field")
        if not code or field not in {
            "name", "budget", "wishlist_deadline", "gift_deadline"
        }:
            await state.clear()
            await message.answer(msg.ERROR_GENERIC)
            return

        info = GameManager.get_game_info(code)
        if not info:
            await state.clear()
            await message.answer(msg.GAME_NOT_FOUND)
            return
        if info["creator_id"] != message.from_user.id:
            await state.clear()
            await message.answer(msg.SETTINGS_ADMIN_ONLY)
            return
        if info["status"] == "finished":
            await state.clear()
            await message.answer(msg.ALREADY_FINISHED)
            return

        text = (message.text or "").strip()
        uid = message.from_user.id
        now_local = datetime.now(local_tz)
        example = (now_local + timedelta(days=1)).strftime("%d.%m.%Y %H:%M")
        prefix = ""

        if field == "name":
            ok, result = GameManager.set_game_name(code, uid, text)
            if not ok:
                await message.answer(result)
                return
            prefix = result
        elif field == "budget":
            ok, result = GameManager.set_game_budget(code, uid, text)
            if not ok:
                await message.answer(result)
                return
            prefix = result
        else:
            kind = "wishlist" if field == "wishlist_deadline" else "gift"
            title = (
                msg.DEADLINE_TITLE_WISHLIST
                if kind == "wishlist"
                else msg.DEADLINE_TITLE_GIFT
            )
            action, deadline = _parse_local_deadline(text, local_tz)
            if action == "invalid":
                await message.answer(msg.DEADLINE_INVALID.format(example=example))
                return
            if action == "clear":
                ok, result = GameManager.set_deadline(code, uid, kind, None)
                if not ok:
                    await message.answer(result)
                    return
                prefix = msg.DEADLINE_CLEARED.format(title=title)
            else:
                if deadline <= utcnow_naive():
                    await message.answer(
                        msg.DEADLINE_PAST.format(
                            now=now_local.strftime("%d.%m.%Y %H:%M"),
                            tz=escape_html(settings.timezone_name),
                        )
                    )
                    return
                ok, result = GameManager.set_deadline(code, uid, kind, deadline)
                if not ok:
                    await message.answer(result)
                    return
                prefix = msg.DEADLINE_SAVED.format(
                    title=title,
                    when=_format_local_datetime(deadline, settings.timezone_name),
                    tz=escape_html(settings.timezone_name),
                )

        await state.clear()
        fresh = GameManager.get_game_info(code)
        if not fresh:
            await message.answer(prefix)
            return
        view_text, view_markup = _settings_view(fresh)
        await message.answer(prefix + "\n\n" + view_text, reply_markup=view_markup)

    # ---------------- inline-кнопки ----------------

    @router.callback_query(F.data)
    async def on_callback(callback: CallbackQuery, state: FSMContext) -> None:
        target = callback.message
        if not isinstance(target, Message) or target.chat.type != "private":
            await callback.answer(
                "🔒 Действия доступны только в личном чате с ботом.", show_alert=True
            )
            return

        data = callback.data or ""

        if data == "skip_budget":
            if await state.get_state() != NewGameStates.waiting_budget.state:
                await callback.answer(msg.SESSION_EXPIRED, show_alert=True)
                return
            await callback.answer()
            await _finish_newgame(target, callback.from_user, state, None)
            return

        await callback.answer()
        user = callback.from_user
        uid = user.id

        if data == "cancel":
            had_state = await state.get_state() is not None
            await state.clear()
            await _edit_or_send(
                target, msg.CANCEL_DONE if had_state else msg.NOTHING_TO_CANCEL, None
            )
            return

        await state.clear()

        if data.startswith("m:"):
            action = data[2:]
            if action == "new":
                await state.set_state(NewGameStates.waiting_name)
                await target.answer(
                    msg.NEWGAME_PROMPT,
                    reply_markup=_kb([[("❌ Отмена", "cancel")]]),
                )
            elif action == "help":
                await target.answer(msg.HELP_TEXT)
            elif action == "games":
                await _send_games_list(target, uid)
            elif action == "targets":
                await _send_targets(target, uid)
            elif action == "wish":
                await _show_wishlist_choices(target, state, uid)
            else:
                await target.answer(msg.STALE_BUTTON)
            return

        if data.startswith("g:"):
            parts = data.split(":")
            if len(parts) != 3:
                await target.answer(msg.STALE_BUTTON)
                return
            _, action, raw_code = parts
            code = raw_code.upper()
            info = GameManager.get_game_info(code)

            if action == "card":
                if not info:
                    await _edit_or_send(target, msg.GAME_NOT_FOUND, None)
                    return
                text, markup = render_game_card(
                    info, uid, bot_username, actions=True,
                    timezone_name=settings.timezone_name,
                )
                await _edit_or_send(target, text, markup)
                return

            if action == "join":
                if not info:
                    await target.answer(msg.GAME_NOT_FOUND)
                    return
                ok, result = GameManager.join_game(
                    code,
                    uid,
                    normalize_username(user.username),
                    _full_name(user),
                )
                if not ok:
                    await target.answer(result)
                fresh = GameManager.get_game_info(code)
                if fresh:
                    text, markup = render_game_card(
                        fresh, uid, bot_username, actions=True,
                        timezone_name=settings.timezone_name,
                    )
                    await _edit_or_send(target, text, markup)
                elif ok:
                    await target.answer(result)
                return

            if action == "target":
                await _send_targets(target, uid, game_id=code)
                return

            if action == "wish":
                if not info:
                    await target.answer(msg.GAME_NOT_FOUND)
                    return
                if info["status"] == "finished":
                    await target.answer(msg.WISHLIST_GAME_FINISHED)
                    return
                if not _is_member(info, uid):
                    await target.answer(msg.NOT_IN_GAME)
                    return
                await _prompt_wishlist(target, state, info)
                return

            if action == "invite":
                if not info:
                    await target.answer(msg.GAME_NOT_FOUND)
                    return
                await _show_invite_screen(target, uid, info)
                return

            if action == "settings":
                if not info:
                    await target.answer(msg.GAME_NOT_FOUND)
                    return
                if info["creator_id"] != uid:
                    await target.answer(msg.SETTINGS_ADMIN_ONLY)
                    return
                if info["status"] == "finished":
                    await target.answer(msg.ALREADY_FINISHED)
                    return
                text, markup = _settings_view(info)
                await _edit_or_send(target, text, markup)
                return

            if action in {
                "set_name", "set_budget", "set_wish_deadline", "set_gift_deadline"
            }:
                if not info:
                    await target.answer(msg.GAME_NOT_FOUND)
                    return
                if info["creator_id"] != uid:
                    await target.answer(msg.SETTINGS_ADMIN_ONLY)
                    return
                if info["status"] == "finished":
                    await target.answer(msg.ALREADY_FINISHED)
                    return
                field = {
                    "set_name": "name",
                    "set_budget": "budget",
                    "set_wish_deadline": "wishlist_deadline",
                    "set_gift_deadline": "gift_deadline",
                }[action]
                await _show_settings_prompt(target, state, info, field)
                return

            if action == "clear_deadlines":
                if not info:
                    await target.answer(msg.GAME_NOT_FOUND)
                    return
                if info["creator_id"] != uid:
                    await target.answer(msg.SETTINGS_ADMIN_ONLY)
                    return
                if info["status"] == "finished":
                    await target.answer(msg.ALREADY_FINISHED)
                    return
                if not info.get("wishlist_deadline_at") and not info.get("gift_deadline_at"):
                    await _edit_or_send(
                        target,
                        msg.DEADLINE_NO_DATES_TO_CLEAR,
                        _kb([[("⬅️ Настройки", f"g:settings:{code}")]]),
                    )
                    return
                ok, result = GameManager.clear_deadlines(code, uid)
                if not ok:
                    await target.answer(result)
                    return
                fresh = GameManager.get_game_info(code) or info
                view_text, view_markup = _settings_view(fresh)
                await _edit_or_send(target, result + "\n\n" + view_text, view_markup)
                return

            if action in ("gift_sent", "gift_unsent"):
                await _handle_gift_status(
                    target, user, code, sent=action == "gift_sent"
                )
                return

            if action == "remind":
                if not info:
                    await target.answer(msg.GAME_NOT_FOUND)
                    return
                if info["creator_id"] != uid:
                    await target.answer(msg.REMIND_ADMIN_ONLY)
                    return
                if info["status"] == "finished":
                    await target.answer(msg.ALREADY_FINISHED)
                    return
                text, markup = _reminder_menu(info)
                await _edit_or_send(target, text, markup)
                return

            if action == "remind_wish":
                if not info:
                    await target.answer(msg.GAME_NOT_FOUND)
                    return
                await _do_remind_wish(target, uid, info)
                return

            if action == "remind_gift":
                if not info:
                    await target.answer(msg.GAME_NOT_FOUND)
                    return
                await _do_remind_gift(target, uid, info)
                return

            if action == "leave":
                if not info:
                    await target.answer(msg.GAME_NOT_FOUND)
                    return
                if info["creator_id"] == uid:
                    await target.answer(msg.LEAVE_ADMIN_HINT)
                    return
                if info["status"] == "finished":
                    await target.answer(msg.ALREADY_FINISHED)
                    return
                if info["status"] == "active":
                    await target.answer(msg.LEAVE_STARTED)
                    return
                if not _is_member(info, uid):
                    await target.answer(msg.NOT_IN_GAME)
                    return
                text = msg.LEAVE_CONFIRM.format(
                    name=escape_limited(info["name"], MAX_GAME_NAME)
                )
                markup = _kb(
                    [
                        [("🚪 Да, выйти", f"g:leave_yes:{code}")],
                        [("⬅️ К игре", f"g:card:{code}")],
                    ]
                )
                await _edit_or_send(target, text, markup)
                return

            if action == "leave_yes":
                ok, result = GameManager.leave_game(code, uid)
                if ok:
                    name = info["name"] if info else code
                    await _edit_or_send(
                        target,
                        msg.LEAVE_DONE.format(name=escape_limited(name, MAX_GAME_NAME)),
                        None,
                    )
                elif info:
                    text, markup = render_game_card(
                        info, uid, bot_username, actions=True,
                        timezone_name=settings.timezone_name,
                    )
                    await _edit_or_send(target, result + "\n\n" + text, markup)
                else:
                    await _edit_or_send(target, result, None)
                return

            if action == "start":
                if not info:
                    await _edit_or_send(target, msg.GAME_NOT_FOUND, None)
                    return
                text, markup = _start_confirmation(info, uid)
                await _edit_or_send(target, text, markup)
                return

            if action == "start_yes":
                if not info:
                    await _edit_or_send(target, msg.GAME_NOT_FOUND, None)
                    return
                await _do_start_game(target, uid, code)
                return

            if action == "finish":
                if not info:
                    await _edit_or_send(target, msg.GAME_NOT_FOUND, None)
                    return
                text, markup = _finish_confirmation(info, uid)
                await _edit_or_send(target, text, markup)
                return

            if action == "finish_yes":
                if not info:
                    await _edit_or_send(target, msg.GAME_NOT_FOUND, None)
                    return
                await _do_finish_game(target, uid, info, code)
                return

            if action == "delete":
                if not info:
                    await _edit_or_send(target, msg.GAME_NOT_FOUND, None)
                    return
                text, markup = _delete_confirmation(info, uid)
                await _edit_or_send(target, text, markup)
                return

            if action == "delete_yes":
                ok, result = GameManager.delete_game(code, uid)
                if ok:
                    name = info["name"] if info else code
                    await _edit_or_send(
                        target,
                        msg.DELETE_DONE.format(name=escape_limited(name, MAX_GAME_NAME)),
                        None,
                    )
                elif info:
                    text, markup = render_game_card(
                        info, uid, bot_username, actions=True,
                        timezone_name=settings.timezone_name,
                    )
                    await _edit_or_send(target, result + "\n\n" + text, markup)
                else:
                    await _edit_or_send(target, result, None)
                return

            await target.answer(msg.STALE_BUTTON)
            return

        await target.answer(msg.STALE_BUTTON)

    # ---------------- всё остальное ----------------

    @router.message(F.text)
    async def on_other_text(message: Message) -> None:
        if message.chat.type != "private":
            return
        await message.answer(msg.UNKNOWN_COMMAND)

    @router.message()
    async def on_other_message(message: Message) -> None:
        if message.chat.type == "private":
            await message.answer(msg.TEXT_ONLY)


# ---------------------------------------------------------------------------
# Dispatcher, вебхук и фоновый поток
# ---------------------------------------------------------------------------


def create_dispatcher(bot: Bot, settings: Settings) -> Dispatcher:
    dp = Dispatcher(storage=MemoryStorage())
    router = Router(name="secret_santa")
    _register_handlers(router, bot, settings)
    dp.include_router(router)

    @dp.errors()
    async def _on_error(event: ErrorEvent) -> bool:
        logger.error(
            "Unhandled error while processing update",
            exc_info=event.exception,
        )
        update = event.update
        try:
            if isinstance(update.message, Message):
                await update.message.answer(msg.ERROR_GENERIC)
            elif update.callback_query is not None:
                await update.callback_query.answer(msg.ERROR_GENERIC, show_alert=True)
        except Exception:
            logger.debug("Could not tell the user about the error", exc_info=True)
        return True

    return dp


async def _run_deadline_tick(bot: Bot, now: datetime | None = None) -> int:
    """Один проход планировщика: отправляет назревшие автонапоминания.

    now — UTC naive (для тестов можно передать фиксированное время).
    Возвращает число успешно доставленных личных сообщений.
    """
    now = now or utcnow_naive()
    delivered_total = 0
    for game in GameManager.get_games_for_reminders():
        code = game["id"]
        name = game["name"]
        parts = game["participants"]
        checks = [
            ("wishlist", game.get("wishlist_deadline_at")),
            ("gift", game.get("gift_deadline_at")),
        ]
        for kind, deadline in checks:
            if deadline is None:
                continue
            # О подарках напоминаем только после жеребьёвки.
            if kind == "gift" and not game.get("is_started"):
                continue
            remaining = deadline - now
            threshold = _due_reminder_threshold(remaining)
            if threshold is None:
                continue

            if kind == "wishlist":
                recipients = [p for p in parts if not p.get("has_wishlist")]
            else:
                recipients = [p for p in parts if not p.get("gift_sent")]

            # Атомарно занимаем напоминание до отправки: после перезапуска или
            # при повторном тике оно уже не отправится дважды.
            if not GameManager.claim_deadline_reminder(code, kind, threshold, deadline):
                continue
            if not recipients:
                continue

            if kind == "wishlist":
                text = msg.AUTO_WISH_REMINDER.format(
                    name=escape_limited(name, MAX_GAME_NAME),
                    remaining=_format_remaining(remaining),
                )
                markup = _kb([[("✍️ Указать пожелания", f"g:wish:{code}")]])
            else:
                text = msg.AUTO_GIFT_REMINDER.format(
                    name=escape_limited(name, MAX_GAME_NAME),
                    remaining=_format_remaining(remaining),
                )
                markup = _kb(
                    [
                        [
                            ("🎁 Мой получатель", f"g:target:{code}"),
                            ("✅ Подарок отправлен", f"g:gift_sent:{code}"),
                        ]
                    ]
                )

            delivered = 0
            for participant in recipients:
                reason = await _deliver_dm(bot, participant["user_id"], text, markup)
                if reason is None:
                    delivered += 1
            delivered_total += delivered
            logger.info(
                "deadline_reminders: game=%s kind=%s threshold=%s delivered=%s total=%s",
                code,
                kind,
                threshold,
                delivered,
                len(recipients),
            )
    return delivered_total


async def _deadline_scheduler(bot: Bot, interval: float = DEADLINE_CHECK_INTERVAL) -> None:
    logger.info("Deadline scheduler started (interval=%ss)", interval)
    while True:
        try:
            delivered = await _run_deadline_tick(bot)
            if delivered:
                logger.info("Deadline reminders delivered: %s", delivered)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Deadline scheduler tick failed")
        await asyncio.sleep(interval)


async def _configure_webhook(bot: Bot, settings: Settings) -> None:
    if not settings.auto_set_webhook:
        logger.info(
            "Webhook setup skipped for this environment "
            "(auto_set_webhook=False; set AUTO_SET_WEBHOOK=1 to force it)"
        )
        return
    delay = 2
    while True:
        try:
            ok = await bot.set_webhook(
                url=settings.webhook_url,
                secret_token=settings.webhook_secret,
                allowed_updates=ALLOWED_UPDATES,
                drop_pending_updates=False,
            )
            if ok:
                logger.info("Webhook configured: %s", settings.webhook_url)
                break
            logger.warning("Telegram did not confirm the webhook setup")
        except Exception as exc:
            logger.warning(
                "Webhook setup failed (retry in %s s): %s", delay, type(exc).__name__
            )
        await asyncio.sleep(delay)
        delay = min(delay * 2, 300)

    try:
        await bot.set_my_commands(_bot_commands())
    except Exception as exc:
        logger.warning("Could not update bot commands: %s", type(exc).__name__)


async def _process_updates(bot: Bot, dp: Dispatcher, update_queue: queue.Queue) -> None:
    logger.info("Aiogram worker started")
    seen: OrderedDict[int, None] = OrderedDict()
    while True:
        try:
            update_data = update_queue.get_nowait()
        except queue.Empty:
            await asyncio.sleep(0.05)
            continue
        try:
            update_id = (
                update_data.get("update_id") if isinstance(update_data, dict) else None
            )
            if isinstance(update_id, int):
                if update_id in seen:
                    logger.info("Duplicate update skipped: %s", update_id)
                    continue
                seen[update_id] = None
                if len(seen) > 2048:
                    seen.popitem(last=False)
            try:
                update = Update.model_validate(update_data)
            except Exception as exc:
                logger.warning("Malformed update skipped: %s", type(exc).__name__)
                continue
            await dp.feed_update(bot, update)
        except Exception as exc:
            logger.error(
                "Error processing update %s",
                update_data.get("update_id") if isinstance(update_data, dict) else "?",
                exc_info=exc,
            )
        finally:
            update_queue.task_done()


def _worker_thread(settings: Settings, update_queue: queue.Queue) -> None:
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    bot = Bot(
        token=settings.bot_token,
        default=DefaultBotProperties(
            parse_mode=ParseMode.HTML,
            link_preview=LinkPreviewOptions(is_disabled=True),
        ),
    )
    dp = create_dispatcher(bot, settings)
    webhook_task = loop.create_task(_configure_webhook(bot, settings))
    # В test/staging (auto_set_webhook=False) воркер пассивный: он не ставит
    # вебхук и не запускает планировщик, чтобы не слать дубли в общий чат/базу.
    scheduler_task = (
        loop.create_task(_deadline_scheduler(bot))
        if settings.auto_set_webhook
        else None
    )
    try:
        loop.run_until_complete(_process_updates(bot, dp, update_queue))
    except Exception:
        logger.exception("Worker thread stopped unexpectedly")
    finally:
        webhook_task.cancel()
        if scheduler_task is not None:
            scheduler_task.cancel()
        try:
            loop.run_until_complete(dp.storage.close())
        except Exception:
            pass
        try:
            loop.run_until_complete(bot.session.close())
        except Exception:
            pass
        try:
            loop.run_until_complete(loop.shutdown_asyncgens())
        except Exception:
            pass
        loop.close()


def start_worker(settings: Settings):
    """Запускает aiogram worker в отдельном потоке и возвращает функцию enqueue."""
    update_queue: queue.Queue = queue.Queue()
    thread = threading.Thread(
        target=_worker_thread,
        args=(settings, update_queue),
        name="secret-santa-worker",
        daemon=True,
    )
    thread.start()
    logger.info("Background worker thread started")

    def enqueue_update(update_data: dict) -> None:
        update_queue.put(update_data)

    return enqueue_update
