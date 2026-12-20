from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from app import messages as msg
from app.utils import clip, escape_html, escape_limited, is_game_code, normalize_username
from app.worker import (
    WELCOME_IMAGE,
    _due_reminder_threshold,
    _format_local_datetime,
    _format_remaining,
    _parse_local_deadline,
    _progress_bar,
    _share_url,
    main_menu_keyboard,
    render_game_card,
    render_games_list,
    render_participants,
    render_target_message,
    render_wishlist_choices,
)

CODE = "ABC12345"


def make_info(status="waiting", participants=None, **overrides):
    if participants is None:
        participants = [
            {
                "user_id": 1001,
                "username": "alice_admin",
                "full_name": "Alice <Admin>",
                "has_wishlist": True,
            },
            {
                "user_id": 1002,
                "username": None,
                "full_name": '<a href="https://evil">Bob</a>',
                "has_wishlist": False,
            },
        ]
    info = {
        "id": CODE,
        "name": "Новый год в офисе",
        "creator_id": 1001,
        "creator_name": "Alice <Admin>",
        "status": status,
        "budget": "до 1000 ₽",
        "created_at": "2026-12-20T12:00:00",
        "started_at": None,
        "participants": participants,
    }
    info.update(overrides)
    return info


def callbacks(markup):
    if markup is None:
        return []
    return [button.callback_data for row in markup.inline_keyboard for button in row]


def texts(markup):
    if markup is None:
        return []
    return [button.text for row in markup.inline_keyboard for button in row]


def test_card_escapes_user_content_and_admin_buttons():
    info = make_info(
        name='<b>X</b> & "Y"',
        budget="<script>alert(1)</script>",
        creator_name="<i>Admin</i>",
    )
    text, markup = render_game_card(info, 1001)

    assert "<b>X</b>" not in text
    assert "&lt;b&gt;X&lt;/b&gt; &amp; \"Y\"" in text
    assert "<script>" not in text and "&lt;script&gt;alert(1)&lt;/script&gt;" in text
    assert "<i>Admin</i>" not in text and "&lt;i&gt;Admin&lt;/i&gt;" in text
    assert "<a href=\"https://evil\">" not in text
    assert "&lt;a href=" in text
    assert "&lt;Admin&gt;" in text  # имя участника тоже экранировано

    callbacks_list = callbacks(markup)
    assert f"g:start:{CODE}" in callbacks_list
    assert f"g:delete:{CODE}" in callbacks_list
    assert f"g:wish:{CODE}" in callbacks_list
    assert f"g:leave:{CODE}" not in callbacks_list
    assert f"g:join:{CODE}" not in callbacks_list


def test_card_buttons_by_role_and_status():
    waiting_admin = render_game_card(make_info("waiting"), 1001)
    assert set(callbacks(waiting_admin[1])) == {
        f"g:start:{CODE}",
        f"g:delete:{CODE}",
        f"g:wish:{CODE}",
        f"g:invite:{CODE}",
        f"g:remind:{CODE}",
        f"g:settings:{CODE}",
    }

    waiting_member = render_game_card(make_info("waiting"), 1002)
    assert set(callbacks(waiting_member[1])) == {
        f"g:wish:{CODE}",
        f"g:leave:{CODE}",
        f"g:invite:{CODE}",
    }

    waiting_stranger = render_game_card(make_info("waiting"), 1003)
    assert callbacks(waiting_stranger[1]) == [f"g:join:{CODE}"]

    active = make_info("active")
    active_admin = render_game_card(active, 1001)
    assert set(callbacks(active_admin[1])) == {
        f"g:target:{CODE}",
        f"g:wish:{CODE}",
        f"g:finish:{CODE}",
        f"g:gift_sent:{CODE}",
        f"g:remind:{CODE}",
        f"g:settings:{CODE}",
    }
    active_member = render_game_card(active, 1002)
    assert set(callbacks(active_member[1])) == {
        f"g:target:{CODE}",
        f"g:wish:{CODE}",
        f"g:gift_sent:{CODE}",
    }
    assert callbacks(render_game_card(active, 1003)[1]) == []

    finished = render_game_card(make_info("finished"), 1001)
    assert finished[1] is None
    assert "Игра завершена" in finished[0]

    # В группе кнопок нет, и текст не предлагает нажимать несуществующие кнопки.
    for info in (make_info("waiting"), make_info("active"), make_info("finished")):
        text_group, markup_group = render_game_card(info, 1001, actions=False)
        assert markup_group is None
        assert "Нажмите «" not in text_group
        assert "по кнопке" not in text_group


def test_card_links_and_escaped_participant_marks():
    text, _ = render_game_card(make_info(), 1001)
    assert '<a href="https://t.me/alice_admin">' in text
    assert "👑" in text
    assert "📝" in text and "❔" in text
    assert "👥 Участников: 2" in text
    assert "▰▰▰▰▰▱▱▱▱▱  1/2" in text
    assert "20.12.2026" in text


def test_card_length_is_bounded_for_large_games():
    participants = [
        {
            "user_id": 5000 + i,
            "username": f"very_long_username_{i:02d}_abcdefghij",
            "full_name": "<" * 200 + f" {i}",
            "has_wishlist": i % 2 == 0,
            "gift_sent": i % 3 == 0,
        }
        for i in range(100)
    ]
    for status in ("waiting", "active", "finished"):
        info = make_info(
            status,
            participants=participants,
            name="<" * 300,
            creator_id=5000,
        )
        text, markup = render_game_card(info, 5000)
        assert len(text) <= 4096, (status, len(text))
        assert "… и ещё 70 участников" in text
        if status == "waiting":
            assert markup is not None

        participants_text = render_participants(info)
        assert len(participants_text) <= 4096, (status, len(participants_text))
        assert "… и ещё 70 участников" in participants_text


def test_target_message_escapes_and_links():
    target = {
        "user_id": 1002,
        "username": "bob_santa",
        "full_name": "<b>Боб</b> & Co",
        "wishlist": "<script>alert(1)</script> & чай",
    }
    text = render_target_message("Игра <b>№1</b> & друзья", target)
    assert "&lt;b&gt;Боб&lt;/b&gt; &amp; Co" in text
    assert "(@bob_santa)" in text
    assert '<a href="https://t.me/bob_santa">' in text
    assert "&lt;script&gt;alert(1)&lt;/script&gt; &amp; чай" in text
    assert "<script>" not in text
    assert "Игра &lt;b&gt;№1&lt;/b&gt; &amp; друзья" in text

    no_wishlist = render_target_message("Игра", {**target, "wishlist": None})
    assert "Пожелания пока не указаны" in no_wishlist
    assert render_target_message("Игра", None) == msg.TARGET_MISSING

    # Даже очень длинные пожелания не превышают лимит сообщения Telegram.
    huge = render_target_message("Игра", {**target, "wishlist": "<" * 1000})
    assert len(huge) <= 4096
    assert huge.rstrip().endswith("</i>") or "…" in huge


def test_entity_safe_limit_and_utils():
    value = escape_limited("<" * 100, 20)
    assert len(value) <= 20
    assert value.endswith("…")
    assert "&lt;" in value
    # после удаления корректных сущностей не остаётся «голых» амперсандов
    import re

    leftover = re.sub(r"&(lt|gt|amp|quot|#x27);", "", value)
    assert "&" not in leftover
    assert escape_limited("abc", 10) == "abc"
    assert escape_html("a < b & c") == "a &lt; b &amp; c"
    assert clip("abcdef", 4) == "abc…"
    assert is_game_code("abc12345") is True
    assert is_game_code("ABC1234") is False
    assert normalize_username(" @user_name ") == "user_name"


def test_games_list_and_wishlist_choices():
    games = [
        {"id": "WAIT1234", "name": "Ждём <друзей>", "status": "waiting"},
        {"id": "ACTV1234", "name": "Идёт", "status": "active"},
        {"id": "DONE1234", "name": "Завершена", "status": "finished"},
    ]
    text, markup = render_games_list(games)
    assert "Мои игры" in text
    assert [row[0].callback_data for row in markup.inline_keyboard] == [
        "g:card:WAIT1234",
        "g:card:ACTV1234",
        "g:card:DONE1234",
    ]
    labels = texts(markup)
    assert labels[0].startswith("⏳")
    assert labels[1].startswith("🎁")
    assert labels[2].startswith("🏁")

    text, markup = render_wishlist_choices(games[:2])
    assert "Куда добавить пожелания" in text
    assert callbacks(markup) == ["g:wish:WAIT1234", "g:wish:ACTV1234"]


def test_main_menu_callbacks_are_unique_and_expected():
    callbacks_list = callbacks(main_menu_keyboard())
    assert len(callbacks_list) == len(set(callbacks_list)) == 5
    assert {"m:new", "m:games", "m:targets", "m:wish", "m:help"} == set(callbacks_list)


def test_progress_bar_and_share_url():
    assert _progress_bar(0, 0) == "▱" * 10
    assert _progress_bar(0, 5) == "▱" * 10
    assert _progress_bar(5, 5) == "▰" * 10
    assert _progress_bar(1, 3) == "▰▰▰▱▱▱▱▱▱▱"
    assert _progress_bar(99, 100) == "▰" * 10

    url = _share_url("test_bot", CODE, "Игра «Ёлка» & друзья")
    assert url.startswith("https://t.me/share/url?url=")
    assert "https%3A%2F%2Ft.me%2Ftest_bot%3Fstart%3Djoin_" + CODE in url
    assert "&text=" in url
    assert " " not in url


def test_welcome_banner_asset_exists():
    assert WELCOME_IMAGE.is_file()
    raw = WELCOME_IMAGE.read_bytes()
    assert raw[:8] == b"\x89PNG\r\n\x1a\n"
    assert 20_000 < len(raw) < 5 * 1024 * 1024
    # 1280x720 закодированы в IHDR (большой endian)
    assert int.from_bytes(raw[16:20], "big") == 1280
    assert int.from_bytes(raw[20:24], "big") == 720


def test_active_card_shows_gift_progress_and_marks():
    participants = [
        {
            "user_id": 1001,
            "username": "alice_admin",
            "full_name": "Alice",
            "has_wishlist": True,
            "gift_sent": True,
        },
        {
            "user_id": 1002,
            "username": "bob_user",
            "full_name": "Bob",
            "has_wishlist": True,
            "gift_sent": False,
        },
    ]
    info = make_info("active", participants=participants)

    admin_text, admin_markup = render_game_card(info, 1001)
    assert "🎁 <b>Подарки отправлены</b>" in admin_text
    assert _progress_bar(1, 2) + "  1/2" in admin_text
    assert "🎁 подарок отправлен" in admin_text
    # У Alice отметка стоит -> кнопка предлагает её отменить.
    assert f"g:gift_unsent:{CODE}" in callbacks(admin_markup)
    assert f"g:gift_sent:{CODE}" not in callbacks(admin_markup)
    labels = dict(
        (button.callback_data, button.text)
        for row in admin_markup.inline_keyboard
        for button in row
        if button.callback_data
    )
    assert labels[f"g:gift_unsent:{CODE}"] == "↩️ Отменить отметку"

    # У Bob отметки нет -> кнопка предлагает отметить отправку.
    member_text, member_markup = render_game_card(info, 1002)
    assert "1/2" in member_text
    assert f"g:gift_sent:{CODE}" in callbacks(member_markup)
    assert f"g:gift_unsent:{CODE}" not in callbacks(member_markup)
    assert "✅ Подарок отправлен" in texts(member_markup)

    # В ожидании прогресс подарков не показывается.
    waiting_text, _ = render_game_card(make_info("waiting"), 1001)
    assert "Подарки отправлены" not in waiting_text
    assert "подарок отправлен" not in waiting_text


def test_deadline_parsing_formatting_and_thresholds():
    msk = ZoneInfo("Europe/Moscow")
    status, parsed = _parse_local_deadline("25.12.2026 20:00", msk)
    assert status == "ok"
    assert parsed == datetime(2026, 12, 25, 17, 0)  # Москва UTC+3 -> UTC naive

    status, parsed = _parse_local_deadline("25.12.2026", msk)
    assert status == "ok"
    assert parsed == datetime(2026, 12, 25, 20, 59)  # 23:59 по Москве

    assert _parse_local_deadline("-", msk) == ("clear", None)
    assert _parse_local_deadline("убрать", msk) == ("clear", None)
    assert _parse_local_deadline("32.13.2026 99:99", msk) == ("invalid", None)
    assert _parse_local_deadline("завтра", msk) == ("invalid", None)

    assert _format_local_datetime(datetime(2026, 12, 25, 17, 0), "Europe/Moscow") == "25.12.2026 20:00"
    assert _format_local_datetime("2026-12-31T18:00:00", "Europe/Moscow") == "31.12.2026 21:00"

    assert _due_reminder_threshold(timedelta(hours=25)) is None
    assert _due_reminder_threshold(timedelta(hours=24)) == "24h"
    assert _due_reminder_threshold(timedelta(hours=2)) == "24h"
    assert _due_reminder_threshold(timedelta(hours=1)) == "1h"
    assert _due_reminder_threshold(timedelta(minutes=30)) == "1h"
    assert _due_reminder_threshold(timedelta(0)) is None
    assert _due_reminder_threshold(timedelta(seconds=-5)) is None

    assert _format_remaining(timedelta(days=1, hours=2, minutes=5)) == "1 дн. 2 ч."
    assert _format_remaining(timedelta(hours=2, minutes=30)) == "2 ч. 30 мин."
    assert _format_remaining(timedelta(minutes=30)) == "30 мин."
    assert _format_remaining(timedelta(seconds=-1)) == "время вышло"


def test_card_shows_deadlines_in_configured_timezone():
    info = make_info(
        "waiting",
        wishlist_deadline_at="2026-12-25T17:00:00",
        gift_deadline_at="2026-12-31T18:00:00",
    )
    text, _ = render_game_card(info, 1001, timezone_name="Europe/Moscow")
    assert "⏰ Пожелания до: 25.12.2026 20:00" in text
    assert "🎁 Подарки до: 31.12.2026 21:00" in text

    text_yekb, _ = render_game_card(info, 1001, timezone_name="Asia/Yekaterinburg")
    assert "⏰ Пожелания до: 25.12.2026 22:00" in text_yekb
