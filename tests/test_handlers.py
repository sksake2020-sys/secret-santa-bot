import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from aiogram import Bot
from aiogram.exceptions import TelegramForbiddenError
from aiogram.types import Update

from app.config import Settings
from app.manager import GameManager
from app.utils import utcnow_naive
from app.worker import _configure_webhook, _run_deadline_tick, create_dispatcher

TOKEN = "123456789:" + "A" * 35
SETTINGS = Settings(
    bot_token=TOKEN,
    bot_username="test_bot",
    webhook_url="https://example.test/webhook",
    webhook_secret="test_webhook_secret",
)


class RecordingBot(Bot):
    """Bot без сети: перехватывает методы Telegram API до обращения к session.

    Важно: message.answer()/edit_text() в aiogram 3 создают TelegramMethod и
    вызывают bot(method) (bot.__call__), а не bot.send_message(). Поэтому
    перехватываем именно __call__.
    """

    def __init__(self):
        super().__init__(TOKEN)
        self.sent = []
        self.edits = []
        self.callback_answers = []
        self.fail_chat_ids = set()

    async def __call__(self, method, request_timeout=None):
        name = type(method).__name__
        if name == "SendPhoto":
            self.sent.append(
                {
                    "chat_id": int(method.chat_id),
                    "text": method.caption or "",
                    "reply_markup": method.reply_markup,
                    "photo": method.photo,
                }
            )
            return None
        if name == "SendMessage":
            if int(method.chat_id) in self.fail_chat_ids:
                raise TelegramForbiddenError(
                    method=method, message="Forbidden: bot was blocked by the user"
                )
            self.sent.append(
                {
                    "chat_id": int(method.chat_id),
                    "text": method.text,
                    "reply_markup": method.reply_markup,
                }
            )
            return None
        if name == "EditMessageText":
            self.edits.append(
                {
                    "chat_id": method.chat_id,
                    "message_id": method.message_id,
                    "text": method.text,
                    "reply_markup": method.reply_markup,
                }
            )
            return True
        if name == "AnswerCallbackQuery":
            self.callback_answers.append(
                {
                    "id": method.callback_query_id,
                    "text": method.text,
                    "show_alert": bool(method.show_alert),
                }
            )
            return True
        raise AssertionError(f"Unexpected Telegram API method in tests: {name}")


def callbacks(markup):
    if markup is None:
        return []
    return [b.callback_data for row in markup.inline_keyboard for b in row]


class Updater:
    """Собирает минимальные Telegram updates и кормит их диспетчеру."""

    def __init__(self, bot, dp):
        self.bot = bot
        self.dp = dp
        self.seq = 1000

    def _next(self):
        self.seq += 1
        return self.seq

    def _user(self, uid, first_name=None, username=None):
        user = {"id": uid, "is_bot": False, "first_name": first_name or f"User{uid}"}
        if username is None:
            username = f"user_{uid}"
        if username is not False:
            user["username"] = username
        return user

    def _chat(self, uid, chat_id=None, chat_type="private"):
        if chat_type == "private":
            return {"id": uid if chat_id is None else chat_id, "type": "private"}
        return {
            "id": chat_id if chat_id is not None else -1001234567890,
            "type": chat_type,
            "title": "Test Group",
        }

    async def _feed(self, payload):
        update = Update.model_validate(payload)
        await self.dp.feed_update(self.bot, update)

    async def message(
        self,
        uid,
        text,
        *,
        chat_id=None,
        chat_type="private",
        username=None,
        first_name=None,
    ):
        update_id = self._next()
        message = {
            "message_id": update_id,
            "date": int(time.time()),
            "chat": self._chat(uid, chat_id, chat_type),
            "from": self._user(uid, first_name, username),
            "text": text,
        }
        token = text.split(maxsplit=1)[0]
        if token.startswith("/"):
            message["entities"] = [
                {"type": "bot_command", "offset": 0, "length": len(token)}
            ]
        await self._feed({"update_id": update_id, "message": message})

    async def callback(
        self,
        uid,
        data,
        *,
        chat_id=None,
        chat_type="private",
        username=None,
        first_name=None,
        message_text="Карточка",
    ):
        update_id = self._next()
        message = {
            "message_id": update_id,
            "date": int(time.time()),
            "chat": self._chat(uid, chat_id, chat_type),
            "from": {"id": 999999999, "is_bot": True, "first_name": "Santa Bot"},
            "text": message_text,
        }
        await self._feed(
            {
                "update_id": update_id,
                "callback_query": {
                    "id": f"cb-{update_id}",
                    "from": self._user(uid, first_name, username),
                    "chat_instance": "test-chat-instance",
                    "data": data,
                    "message": message,
                },
            }
        )


@pytest.fixture
def bot():
    return RecordingBot()


@pytest.fixture
def dp(bot):
    return create_dispatcher(bot, SETTINGS)


@pytest.fixture
def upd(bot, dp):
    return Updater(bot, dp)


def sent_texts(bot, chat_id=None):
    return [
        item["text"]
        for item in bot.sent
        if chat_id is None or item["chat_id"] == chat_id
    ]


async def test_start_shows_welcome_and_menu(upd, bot):
    await upd.message(1001, "/start")
    assert len(bot.sent) == 1
    item = bot.sent[0]
    assert item["chat_id"] == 1001
    assert "Тайный Санта" in item["text"]
    assert "Обмен подарками, который объединяет" in item["text"]
    assert "photo" in item and item["photo"] is not None
    assert set(callbacks(item["reply_markup"])) == {
        "m:new",
        "m:games",
        "m:targets",
        "m:wish",
        "m:help",
    }


async def test_non_production_worker_does_not_touch_webhook(bot):
    staging = Settings(
        bot_token=TOKEN,
        bot_username="test_bot",
        webhook_url="https://test.example/webhook",
        webhook_secret="test_webhook_secret",
        auto_set_webhook=False,
    )
    # RecordingBot.__call__ упал бы на любом методе Telegram API.
    await _configure_webhook(bot, staging)
    assert bot.sent == [] and bot.edits == [] and bot.callback_answers == []


async def test_newgame_dialog_escapes_name_and_creates_game_via_callback(upd, bot):
    await upd.message(1001, "/newgame", username="alice_admin", first_name="Alice")
    assert "Придумайте название" in bot.sent[-1]["text"]

    await upd.message(
        1001,
        "<b>Новый год</b> & друзья",
        username="alice_admin",
        first_name="Alice",
    )
    assert "Укажите бюджет" in bot.sent[-1]["text"]
    assert "&lt;b&gt;Новый год&lt;/b&gt; &amp; друзья" in bot.sent[-1]["text"]
    assert "<b>Новый год</b>" not in bot.sent[-1]["text"]

    # Кнопка «Пропустить» приходит как callback от пользователя, а не от бота.
    await upd.callback(1001, "skip_budget", username="alice_admin", first_name="Alice")
    created = [m for m in bot.sent if "Игра создана" in m["text"]]
    assert len(created) == 1
    assert "&lt;b&gt;Новый год&lt;/b&gt; &amp; друзья" in created[0]["text"]
    assert "<b>Новый год</b>" not in created[0]["text"]

    games = GameManager.get_my_games(1001)
    assert len(games) == 1
    gid = games[0]["id"]
    info = GameManager.get_game_info(gid)
    assert info["name"] == "<b>Новый год</b> & друзья"
    assert info["status"] == "waiting"
    assert info["budget"] == "Без ограничений"
    assert info["creator_id"] == 1001
    assert info["participants"][0]["username"] == "alice_admin"
    assert f"start=join_{gid}" in created[0]["text"]
    assert f"g:card:{gid}" in callbacks(created[0]["reply_markup"])
    # создатель игры — пользователь, а не Telegram-аккаунт бота
    assert GameManager.get_my_games(bot.id) == []


async def test_newgame_with_budget_text(upd, bot):
    await upd.message(2001, "/newgame")
    await upd.message(2001, "Тайный Санта в школе")
    await upd.message(2001, "до 500 ₽")
    games = GameManager.get_my_games(2001)
    assert len(games) == 1
    info = GameManager.get_game_info(games[0]["id"])
    assert info["name"] == "Тайный Санта в школе"
    assert info["budget"] == "до 500 ₽"

    # слишком длинный бюджет не принимается, состояние ожидания сохраняется
    await upd.message(2001, "/newgame")
    await upd.message(2001, "Второй раз")
    await upd.message(2001, "x" * 300)
    assert "Слишком длинный текст для бюджета" in bot.sent[-1]["text"]
    assert len(GameManager.get_my_games(2001)) == 1
    await upd.message(2001, "до 300 ₽")
    assert len(GameManager.get_my_games(2001)) == 2


async def test_wishlist_flow_draw_and_notifications(upd, bot):
    gid = GameManager.create_game(1001, "Alice", "Офис & ёлка", "alice_admin", "до 500")["id"]
    assert GameManager.join_game(gid, 1002, "bob_user", "Bob <b>")[0]
    assert GameManager.join_game(gid, 1003, "carol_user", "Carol")[0]

    # /wish без аргументов: одна активная игра -> бот спрашивает текст
    await upd.message(1002, "/wish", username="bob_user", first_name="Bob")
    assert "Пожелания" in bot.sent[-1]["text"]
    assert "Офис &amp; ёлка" in bot.sent[-1]["text"]
    assert "g:start" not in str(callbacks(bot.sent[-1]["reply_markup"]))

    await upd.message(1002, "Хочу <b>книгу</b> & чай")
    assert "сохранены" in bot.sent[-1]["text"]
    assert GameManager.get_my_targets(1002) == []  # игра ещё не началась

    # слишком длинные пожелания не сохраняются, можно исправить и отправить снова
    await upd.message(1003, "/wish", username="carol_user")
    await upd.message(1003, "а" * 1001)
    assert "Слишком длинный текст" in bot.sent[-1]["text"]
    await upd.message(1003, "Что-нибудь тёплое")
    assert "сохранены" in bot.sent[-1]["text"]

    await upd.message(1001, "/startgame", username="alice_admin")
    assert "Провести жеребьёвку" in bot.sent[-1]["text"]
    assert f"g:start_yes:{gid}" in callbacks(bot.sent[-1]["reply_markup"])
    assert GameManager.get_game_info(gid)["status"] == "waiting"  # без подтверждения не стартует

    bot.sent.clear()
    bot.edits.clear()
    await upd.callback(1001, f"g:start_yes:{gid}", username="alice_admin")

    info = GameManager.get_game_info(gid)
    assert info["status"] == "active"
    assert any("Жеребьёвка завершена" in item["text"] for item in bot.edits)
    assert not any("не удалось" in item["text"].lower() for item in bot.sent)

    assignments = GameManager.get_game_assignments(gid)
    assert len(assignments) == 3
    assert {a["giver_id"] for a in assignments} == {1001, 1002, 1003}
    assert all(a["giver_id"] != a["target"]["user_id"] for a in assignments)

    for assignment in assignments:
        giver_id = assignment["giver_id"]
        to_giver = [
            m for m in bot.sent if m["chat_id"] == giver_id and "Ваш получатель" in m["text"]
        ]
        assert len(to_giver) == 1, giver_id
        text = to_giver[0]["text"]
        assert "<b>Офис &amp; ёлка</b>" in text
        target = assignment["target"]
        if target["user_id"] == 1002:
            assert "&lt;b&gt;книгу&lt;/b&gt; &amp; чай" in text
            assert "<b>книгу</b>" not in text
            assert "bob_user" in text and "Bob &lt;b&gt;" in text
        elif target["user_id"] == 1003:
            assert "Что-нибудь тёплое" in text
        else:
            assert "Пожелания пока не указаны" in text

    # /mytargets в личке показывает того же получателя
    await upd.message(1002, "/mytargets", username="bob_user")
    assert "Ваш получатель" in bot.sent[-1]["text"]
    assert bot.sent[-1]["chat_id"] == 1002

    # /mytargets в групповом чате не раскрывает данные
    before = len(bot.sent)
    await upd.message(
        1002,
        "/mytargets",
        chat_id=-100555,
        chat_type="group",
        username="bob_user",
    )
    leak_check = bot.sent[before:]
    assert len(leak_check) == 1
    assert leak_check[0]["chat_id"] == -100555
    assert "личном чате" in leak_check[0]["text"]
    assert "Хочу" not in leak_check[0]["text"]
    assert "Ваш получатель" not in leak_check[0]["text"]


async def test_draw_cannot_be_started_by_non_admin_or_from_group(upd, bot):
    gid = GameManager.create_game(1001, "Alice", "Игра", "alice_admin")["id"]
    assert GameManager.join_game(gid, 1002, "bob_user", "Bob")[0]

    await upd.callback(1002, f"g:start_yes:{gid}", username="bob_user")
    assert GameManager.get_game_info(gid)["status"] == "waiting"
    assert any("Только создатель" in item["text"] for item in bot.edits)

    before_edits = len(bot.edits)
    before_sent = len(bot.sent)
    await upd.callback(
        1001,
        f"g:start_yes:{gid}",
        chat_id=-100777,
        chat_type="group",
        username="alice_admin",
    )
    assert GameManager.get_game_info(gid)["status"] == "waiting"
    assert len(bot.edits) == before_edits
    assert len(bot.sent) == before_sent
    assert bot.callback_answers[-1]["show_alert"] is True
    assert "личном чате" in bot.callback_answers[-1]["text"]


async def test_draw_reports_undelivered_notifications(upd, bot):
    gid = GameManager.create_game(1001, "Alice", "Игра", "alice_admin")["id"]
    assert GameManager.join_game(gid, 1002, "bob_user", "Bob")[0]
    assert GameManager.join_game(gid, 1003, "carol_user", "Carol")[0]
    await upd.message(1001, "/startgame", username="alice_admin")

    bot.fail_chat_ids.add(1002)
    bot.sent.clear()
    bot.edits.clear()
    await upd.callback(1001, f"g:start_yes:{gid}", username="alice_admin")

    assert GameManager.get_game_info(gid)["status"] == "active"
    summary = [item["text"] for item in bot.edits if "Жеребьёвка завершена" in item["text"]]
    assert len(summary) == 1
    assert "доставлены: 2 из 3" in summary[0]
    notices = [m["text"] for m in bot.sent if "Не всем удалось" in m["text"]]
    assert len(notices) == 1
    assert "bob_user" in notices[0]
    assert "нужно нажать /start" in notices[0]
    assert "bot was blocked by the user" not in notices[0]
    # Пользователь, которому не удалось написать, не получил уведомление.
    assert not any(
        m["chat_id"] == 1002 and "Ваш получатель" in m["text"] for m in bot.sent
    )


async def test_invite_screen_share_button_and_closed_state(upd, bot):
    name = 'Ёлка & <друзья> "2027"'
    gid = GameManager.create_game(1001, "Alice", name, "alice_admin")["id"]
    assert GameManager.join_game(gid, 1002, "bob_user", "Bob")[0]

    await upd.callback(1002, f"g:invite:{gid}", username="bob_user")
    edit = bot.edits[-1]
    text = edit["text"]
    assert "Приглашение в игру" in text
    assert "Ёлка &amp; &lt;друзья&gt;" in text
    assert "<друзья>" not in text
    assert f"start=join_{gid}" in text

    buttons = [b for row in edit["reply_markup"].inline_keyboard for b in row]
    url_buttons = [b for b in buttons if b.url]
    assert len(url_buttons) == 1
    assert url_buttons[0].text == "📤 Поделиться"
    assert url_buttons[0].url.startswith("https://t.me/share/url?url=")
    assert f"start%3Djoin_{gid}" in url_buttons[0].url
    assert f"g:card:{gid}" in callbacks(edit["reply_markup"])

    assert GameManager.start_game(gid, 1001)[0]
    await upd.callback(1002, f"g:invite:{gid}", username="bob_user")
    assert "Приглашать можно только" in bot.edits[-1]["text"]


async def test_admin_reminders_and_gift_reminders(upd, bot):
    gid = GameManager.create_game(1001, "Alice", "Игра & ёлка", "alice_admin")["id"]
    assert GameManager.join_game(gid, 1002, "bob_user", "Bob")[0]
    assert GameManager.join_game(gid, 1003, "carol_user", "Carol")[0]
    assert GameManager.set_wishlist(gid, 1001, "Книга")[0]
    assert GameManager.set_wishlist(gid, 1003, "Чай")[0]

    await upd.callback(1001, f"g:remind:{gid}", username="alice_admin")
    assert "Напоминания" in bot.edits[-1]["text"]
    menu_callbacks = callbacks(bot.edits[-1]["reply_markup"])
    assert f"g:remind_wish:{gid}" in menu_callbacks
    assert f"g:remind_gift:{gid}" not in menu_callbacks  # игра ещё не началась

    # Не-организатор не может рассылать напоминания.
    before = len(bot.sent)
    await upd.callback(1002, f"g:remind_wish:{gid}", username="bob_user")
    assert len(bot.sent) == before + 1
    assert "только создателю" in bot.sent[-1]["text"]
    assert "Напоминание о пожеланиях" not in bot.sent[-1]["text"]

    # Организатор напоминает только тем, у кого нет пожеланий (здесь — только Bob).
    bot.sent.clear()
    await upd.callback(1001, f"g:remind_wish:{gid}", username="alice_admin")
    reminders = [
        m
        for m in bot.sent
        if m["chat_id"] == 1002 and "Напоминание о пожеланиях" in m["text"]
    ]
    assert len(reminders) == 1
    assert reminders[0]["chat_id"] == 1002
    assert f"g:wish:{gid}" in callbacks(reminders[0]["reply_markup"])
    assert "Игра &amp; ёлка" in reminders[0]["text"]
    result = bot.sent[-1]
    assert result["chat_id"] == 1001
    assert "Напоминание о пожеланиях" in result["text"]
    assert "1</b> из 1" in result["text"]

    assert GameManager.set_wishlist(gid, 1002, "Наушники")[0]
    bot.sent.clear()
    await upd.callback(1001, f"g:remind_wish:{gid}", username="alice_admin")
    assert "у всех участников уже есть пожелания" in bot.sent[-1]["text"]

    assert GameManager.start_game(gid, 1001)[0]
    bot.edits.clear()
    await upd.callback(1001, f"g:remind:{gid}", username="alice_admin")
    menu_callbacks = callbacks(bot.edits[-1]["reply_markup"])
    assert f"g:remind_wish:{gid}" in menu_callbacks
    assert f"g:remind_gift:{gid}" in menu_callbacks
    assert "Без пожеланий: 0 из 3" in bot.edits[-1]["text"]
    assert "Подарок не отмечен: 3 из 3" in bot.edits[-1]["text"]

    # О напоминании про подарки можно попросить только в идущей игре и только организатору.
    before = len(bot.sent)
    await upd.callback(1002, f"g:remind_gift:{gid}", username="bob_user")
    assert len(bot.sent) == before + 1
    assert "только создателю" in bot.sent[-1]["text"]

    bot.sent.clear()
    await upd.callback(1001, f"g:remind_gift:{gid}", username="alice_admin")
    gift_msgs = [m for m in bot.sent if "Напоминание о подарке</b>" in m["text"]]
    assert {m["chat_id"] for m in gift_msgs} == {1001, 1002, 1003}
    assert all(
        f"g:target:{gid}" in callbacks(m["reply_markup"]) for m in gift_msgs
    )
    result = bot.sent[-1]
    assert result["chat_id"] == 1001
    assert "Напоминание о подарках" in result["text"]
    assert "3</b> из 3" in result["text"]


async def test_gift_sent_toggle_updates_card_and_notifies_admin(upd, bot):
    gid = GameManager.create_game(1001, "Alice", "Игра", "alice_admin")["id"]
    assert GameManager.join_game(gid, 1002, "bob_user", "Bob")[0]
    assert GameManager.start_game(gid, 1001)[0]

    def gift_map():
        info = GameManager.get_game_info(gid)
        return {p["user_id"]: p["gift_sent"] for p in info["participants"]}

    await upd.callback(
        1002, f"g:gift_sent:{gid}", username="bob_user", first_name="Bob"
    )
    assert gift_map() == {1001: False, 1002: True}
    edit = bot.edits[-1]
    assert "Подарки отправлены" in edit["text"]
    assert "1/2" in edit["text"]
    assert f"g:gift_unsent:{gid}" in callbacks(edit["reply_markup"])
    assert "↩️ Отменить отметку" in [
        b.text for row in edit["reply_markup"].inline_keyboard for b in row
    ]

    notices = [
        m
        for m in bot.sent
        if m["chat_id"] == 1001 and "отметил(а), что подарок отправлен" in m["text"]
    ]
    assert len(notices) == 1
    assert "bob_user" in notices[0]["text"]
    assert "Отправлено подарков: 1 из 2" in notices[0]["text"]
    assert f"g:card:{gid}" in callbacks(notices[0]["reply_markup"])

    bot.edits.clear()
    bot.sent.clear()
    await upd.callback(
        1002, f"g:gift_unsent:{gid}", username="bob_user", first_name="Bob"
    )
    assert gift_map() == {1001: False, 1002: False}
    assert f"g:gift_sent:{gid}" in callbacks(bot.edits[-1]["reply_markup"])
    assert any(
        m["chat_id"] == 1001 and "снял(а) отметку" in m["text"] for m in bot.sent
    )
    assert any(
        m["chat_id"] == 1001 and "Отправлено подарков: 0 из 2" in m["text"]
        for m in bot.sent
    )

    # Посторонний пользователь не может отметить подарок и не шлёт уведомлений.
    bot.sent.clear()
    bot.edits.clear()
    await upd.callback(1003, f"g:gift_sent:{gid}", username="stranger_user")
    assert gift_map() == {1001: False, 1002: False}
    assert "не участвуете" in bot.sent[-1]["text"]
    assert not any("отметил(а)" in m["text"] for m in bot.sent)


async def test_start_deep_link_escapes_and_shows_member_card(upd, bot):
    gid = GameManager.create_game(
        1001, "Alice <Admin>", "<i>Игра</i> & друзья", "alice_admin"
    )["id"]

    await upd.message(1002, f"/start join_{gid}", username="new_santa")
    info = GameManager.get_game_info(gid)
    assert 1002 in [p["user_id"] for p in info["participants"]]
    assert bot.sent, "бот должен ответить на deep link"

    combined = "\n".join(sent_texts(bot))
    assert "&lt;i&gt;Игра&lt;/i&gt; &amp; друзья" in combined
    assert "<i>Игра</i>" not in combined
    card = bot.sent[-1]
    assert card["chat_id"] == 1002
    cbs = callbacks(card["reply_markup"])
    assert f"g:wish:{gid}" in cbs and f"g:leave:{gid}" in cbs
    assert f"g:join:{gid}" not in cbs


async def test_group_personal_command_is_private_only(upd, bot):
    await upd.message(1001, "/mygames", chat_id=-100777, chat_type="group")
    assert bot.sent[-1]["chat_id"] == -100777
    assert "личном чате" in bot.sent[-1]["text"]
    assert "Мои игры" not in bot.sent[-1]["text"]


async def test_finish_delete_and_leave_flows(upd, bot):
    gid = GameManager.create_game(1001, "Alice", "Игра", "alice_admin")["id"]
    assert GameManager.join_game(gid, 1002, "bob_user", "Bob")[0]
    assert GameManager.start_game(gid, 1001)[0]

    await upd.callback(1002, f"g:finish:{gid}", username="bob_user")
    assert "Только создатель может завершить" in bot.edits[-1]["text"]
    await upd.callback(1001, f"g:finish:{gid}", username="alice_admin")
    assert "Завершить игру?" in bot.edits[-1]["text"]
    assert GameManager.get_game_info(gid)["status"] == "active"
    await upd.callback(1001, f"g:finish_yes:{gid}", username="alice_admin")
    assert GameManager.get_game_info(gid)["status"] == "finished"
    assert "завершена" in bot.edits[-1]["text"]
    assert any("завершена" in t for t in sent_texts(bot, 1002))
    assert GameManager.get_my_targets(1002) == []

    # удаление ещё не начатой игры — только создателем и с подтверждением
    gid2 = GameManager.create_game(1001, "Alice", "Удалить меня", "alice_admin")["id"]
    assert GameManager.join_game(gid2, 1002, "bob_user", "Bob")[0]
    await upd.callback(1002, f"g:delete:{gid2}", username="bob_user")
    assert "Только создатель может удалить" in bot.edits[-1]["text"]
    assert GameManager.get_game_info(gid2) is not None
    await upd.callback(1001, f"g:delete:{gid2}", username="alice_admin")
    assert "Удалить игру?" in bot.edits[-1]["text"]
    assert GameManager.get_game_info(gid2) is not None
    await upd.callback(1001, f"g:delete_yes:{gid2}", username="alice_admin")
    assert GameManager.get_game_info(gid2) is None
    assert "удалена" in bot.edits[-1]["text"]

    # выход участника до жеребьёвки
    gid3 = GameManager.create_game(1001, "Alice", "Выйти", "alice_admin")["id"]
    assert GameManager.join_game(gid3, 1002, "bob_user", "Bob")[0]
    await upd.callback(1002, f"g:leave:{gid3}", username="bob_user")
    assert "Выйти из игры" in bot.edits[-1]["text"]
    await upd.callback(1002, f"g:leave_yes:{gid3}", username="bob_user")
    assert [p["user_id"] for p in GameManager.get_game_info(gid3)["participants"]] == [1001]
    assert "вышли" in bot.edits[-1]["text"]


async def test_old_buttons_and_unknown_text_do_not_crash(upd, bot):
    await upd.callback(1001, "menu_mygames")
    assert "устарела" in bot.sent[-1]["text"]

    await upd.message(1001, "просто текст")
    assert "Не понял" in bot.sent[-1]["text"]

    # в группе бот не отвечает на обычный текст
    before = len(bot.sent)
    await upd.message(1001, "болтовня", chat_id=-100777, chat_type="group")
    assert len(bot.sent) == before


async def test_settings_screen_and_editing_name_budget_deadlines(upd, bot):
    gid = GameManager.create_game(1001, "Alice", "Старое имя", "alice_admin")["id"]

    # Не-организатор не может открыть настройки даже подделав callback.
    await upd.callback(1002, f"g:settings:{gid}", username="stranger_user")
    assert "только создателю" in bot.sent[-1]["text"]

    await upd.callback(1001, f"g:settings:{gid}", username="alice_admin")
    edit = bot.edits[-1]
    assert "Настройки игры" in edit["text"]
    assert "Старое имя" in edit["text"]
    assert "не задан" in edit["text"]
    settings_callbacks = set(callbacks(edit["reply_markup"]))
    assert {
        f"g:set_name:{gid}",
        f"g:set_budget:{gid}",
        f"g:set_wish_deadline:{gid}",
        f"g:set_gift_deadline:{gid}",
        f"g:clear_deadlines:{gid}",
        f"g:card:{gid}",
    } <= settings_callbacks

    # Название: callback открывает ввод, обычный текст сохраняет значение.
    await upd.callback(1001, f"g:set_name:{gid}", username="alice_admin")
    assert "Название игры" in bot.sent[-1]["text"]
    assert callbacks(bot.sent[-1]["reply_markup"]) == ["cancel"]
    await upd.message(1001, "Новое имя & ёлка")
    saved = bot.sent[-1]
    assert "Название обновлено" in saved["text"]
    assert "Новое имя &amp; ёлка" in saved["text"]
    assert f"g:set_name:{gid}" in callbacks(saved["reply_markup"])
    info = GameManager.get_game_info(gid)
    assert info["name"] == "Новое имя & ёлка"

    # Слишком длинное название не сохраняется, состояние ввода остаётся.
    await upd.callback(1001, f"g:set_name:{gid}", username="alice_admin")
    await upd.message(1001, "x" * 101)
    assert "от 1 до 100" in bot.sent[-1]["text"]
    assert GameManager.get_game_info(gid)["name"] == "Новое имя & ёлка"
    await upd.message(1001, "Короткое имя")
    assert GameManager.get_game_info(gid)["name"] == "Короткое имя"

    # Бюджет.
    await upd.callback(1001, f"g:set_budget:{gid}", username="alice_admin")
    assert "Бюджет игры" in bot.sent[-1]["text"]
    await upd.message(1001, "до 800 ₽")
    assert "Бюджет обновлён" in bot.sent[-1]["text"]
    assert GameManager.get_game_info(gid)["budget"] == "до 800 ₽"

    # Дедлайн пожеланий: неверный формат и прошедшая дата не сбрасывают ввод.
    await upd.callback(1001, f"g:set_wish_deadline:{gid}", username="alice_admin")
    prompt = bot.sent[-1]["text"]
    assert "Дедлайн пожеланий" in prompt
    assert "Europe/Moscow" in prompt
    await upd.message(1001, "завтра")
    assert "Не понял дату" in bot.sent[-1]["text"]
    await upd.message(1001, "01.01.2020 12:00")
    assert "уже прошла" in bot.sent[-1]["text"]

    msk = ZoneInfo("Europe/Moscow")
    future_local = datetime.now(msk) + timedelta(days=2)
    future_text = future_local.strftime("%d.%m.%Y %H:%M")
    await upd.message(1001, future_text)
    assert "Дедлайн пожеланий" in bot.sent[-1]["text"]
    assert future_local.strftime("%d.%m.%Y") in bot.sent[-1]["text"]
    info = GameManager.get_game_info(gid)
    assert info["wishlist_deadline_at"] is not None
    assert datetime.fromisoformat(info["wishlist_deadline_at"]) > utcnow_naive()

    # Дедлайн подарков можно задать только датой — время станет 23:59 по Москве.
    await upd.callback(1001, f"g:set_gift_deadline:{gid}", username="alice_admin")
    assert "Дедлайн подарков" in bot.sent[-1]["text"]
    date_only = (datetime.now(msk) + timedelta(days=3)).strftime("%d.%m.%Y")
    await upd.message(1001, date_only)
    assert "Дедлайн подарков" in bot.sent[-1]["text"]
    gift_deadline = datetime.fromisoformat(GameManager.get_game_info(gid)["gift_deadline_at"])
    assert (gift_deadline.hour, gift_deadline.minute) == (20, 59)

    # Убираем оба дедлайна кнопкой.
    await upd.callback(1001, f"g:clear_deadlines:{gid}", username="alice_admin")
    assert "Дедлайны убраны" in bot.edits[-1]["text"]
    assert "не задан" in bot.edits[-1]["text"]
    info = GameManager.get_game_info(gid)
    assert info["wishlist_deadline_at"] is None and info["gift_deadline_at"] is None


async def test_deadline_scheduler_sends_wishlist_reminders_once(upd, bot):
    base = utcnow_naive().replace(microsecond=0)
    gid = GameManager.create_game(1001, "Alice", "Игра & ёлка", "alice_admin")["id"]
    assert GameManager.join_game(gid, 1002, "bob_user", "Bob")[0]
    assert GameManager.join_game(gid, 1003, "carol_user", "Carol")[0]
    assert GameManager.set_wishlist(gid, 1001, "Книга")[0]
    deadline = base + timedelta(hours=23)
    assert GameManager.set_deadline(gid, 1001, "wishlist", deadline)[0]

    # Осталось 23 часа -> порог 24h. Напоминаем только тем, у кого нет пожеланий.
    assert await _run_deadline_tick(bot, now=base) == 2
    reminders = [m for m in bot.sent if "Дедлайн пожеланий" in m["text"]]
    assert {m["chat_id"] for m in reminders} == {1002, 1003}
    assert all(f"g:wish:{gid}" in callbacks(m["reply_markup"]) for m in reminders)
    assert all("Игра &amp; ёлка" in m["text"] for m in reminders)
    assert all("23 ч." in m["text"] for m in reminders)

    # Повторный тик ничего не дублирует (отметка в deadline_reminders).
    bot.sent.clear()
    assert await _run_deadline_tick(bot, now=base) == 0
    assert bot.sent == []

    # Осталось 30 минут -> порог 1h, снова только двое без пожеланий.
    assert await _run_deadline_tick(bot, now=deadline - timedelta(minutes=30)) == 2
    assert len([m for m in bot.sent if "Дедлайн пожеланий" in m["text"]]) == 2

    # После дедлайна напоминаний больше нет.
    bot.sent.clear()
    assert await _run_deadline_tick(bot, now=deadline + timedelta(minutes=1)) == 0
    assert bot.sent == []


async def test_deadline_scheduler_gift_reminders_only_after_start():
    # Отдельный бот без upd-фикстуры: планировщик работает напрямую с API-методами.
    bot = RecordingBot()
    base = utcnow_naive().replace(microsecond=0)
    gid = GameManager.create_game(1001, "Alice", "Подарки", "alice_admin")["id"]
    assert GameManager.join_game(gid, 1002, "bob_user", "Bob")[0]
    assert GameManager.join_game(gid, 1003, "carol_user", "Carol")[0]
    assert GameManager.start_game(gid, 1001)[0]
    assert GameManager.set_gift_sent(gid, 1001, True)[0]
    deadline = base + timedelta(hours=23)
    assert GameManager.set_deadline(gid, 1001, "gift", deadline)[0]

    # Напоминаем только тем, кто ещё не отметил отправку подарка.
    assert await _run_deadline_tick(bot, now=base) == 2
    reminders = [m for m in bot.sent if "Дедлайн подарков" in m["text"]]
    assert {m["chat_id"] for m in reminders} == {1002, 1003}
    for message in reminders:
        cbs = callbacks(message["reply_markup"])
        assert f"g:target:{gid}" in cbs
        assert f"g:gift_sent:{gid}" in cbs
    bot.sent.clear()
    assert await _run_deadline_tick(bot, now=base) == 0
    assert bot.sent == []

    # В игре без жеребьёвки о подарках не напоминаем и не занимаем порог заранее.
    gid2 = GameManager.create_game(2001, "Bob", "Ещё не началась", "bob_admin")["id"]
    assert GameManager.join_game(gid2, 2002, "carol_user", "Carol")[0]
    assert GameManager.set_deadline(gid2, 2001, "gift", deadline)[0]
    bot.sent.clear()
    assert await _run_deadline_tick(bot, now=base) == 0
    assert bot.sent == []
    assert GameManager.start_game(gid2, 2001)[0]
    assert await _run_deadline_tick(bot, now=base) == 2
    assert {m["chat_id"] for m in bot.sent if "Дедлайн подарков" in m["text"]} == {2001, 2002}
