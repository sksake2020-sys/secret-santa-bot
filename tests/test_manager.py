import pytest
from datetime import datetime, timedelta

from app.database import SessionLocal
from app.manager import GameManager, MAX_WISHLIST_LENGTH
from app.models import DeadlineReminder, Participant
from app.utils import utcnow_naive


def make_game(creator=1001, name="Новый год", budget=None, join=()):
    game = GameManager.create_game(creator, f"User {creator}", name, f"user{creator}", budget)
    gid = game["id"]
    for uid in join:
        ok, res = GameManager.join_game(gid, uid, f"user{uid}", f"User {uid}")
        assert ok, res
    return gid


def wishlist_of(gid, uid):
    db = SessionLocal()
    try:
        p = (
            db.query(Participant)
            .filter(Participant.game_id == gid, Participant.user_id == uid)
            .first()
        )
        return p.wishlist if p else None
    finally:
        db.close()


def test_create_and_read_game():
    gid = make_game(name="Новый год & ёлка", budget="до 1000 ₽")
    assert len(gid) == 8 and gid.isalnum() and gid == gid.upper()

    info = GameManager.get_game_info(gid)
    assert info["name"] == "Новый год & ёлка"
    assert info["status"] == "waiting"
    assert info["budget"] == "до 1000 ₽"
    assert info["creator_id"] == 1001
    assert len(info["participants"]) == 1
    creator = info["participants"][0]
    assert creator["user_id"] == 1001
    assert creator["username"] == "user1001"
    assert creator["has_wishlist"] is False

    default_game = GameManager.get_game_info(make_game(2001, "Без бюджета"))
    assert default_game["budget"] == "Без ограничений"


def test_join_leave_rejoin_and_admin_cannot_leave():
    gid = make_game(join=[1002])
    ok, res = GameManager.join_game(gid, 1002, "user1002", "User 1002")
    assert not ok and "уже участвуете" in res

    # незнакомый пользователь не может выйти
    ok, res = GameManager.leave_game(gid, 1003)
    assert not ok and "не участвуете" in res

    # создатель не может выйти, пока не удалит игру
    ok, res = GameManager.leave_game(gid, 1001)
    assert not ok and "создатель" in res

    ok, res = GameManager.leave_game(gid, 1002)
    assert ok
    assert [p["user_id"] for p in GameManager.get_game_info(gid)["participants"]] == [1001]

    # пока жеребьёвка не началась, можно вернуться
    ok, _ = GameManager.join_game(gid, 1002, "user1002", "User 1002")
    assert ok

    ok, _ = GameManager.set_wishlist(gid, 1002, "Книга")
    assert ok
    ok, _ = GameManager.leave_game(gid, 1002)
    assert ok
    assert wishlist_of(gid, 1002) is None


def test_join_errors_and_multiple_games():
    gid = make_game(join=[1002])
    ok, res = GameManager.join_game("NOPE1234", 1003, None, "X")
    assert not ok and "не найдена" in res

    # один и тот же пользователь может быть в нескольких играх
    gid2 = make_game(1001, "Вторая игра", join=[1002])
    assert len([g for g in GameManager.get_my_games(1002) if g["id"] in (gid, gid2)]) == 2

    ok, _ = GameManager.start_game(gid, 1001)
    assert ok
    ok, res = GameManager.join_game(gid, 1003, "user1003", "User 1003")
    assert not ok and "Жеребьёвка" in res


def test_start_game_builds_derangement_and_notifications_data():
    uids = [1001, 1002, 1003, 1004]
    gid = make_game(join=uids[1:])
    for uid in uids:
        ok, res = GameManager.set_wishlist(gid, uid, f"wish {uid}")
        assert ok, res

    assert GameManager.get_my_targets(1001) == []
    ok, res = GameManager.start_game(gid, 1002)
    assert not ok and "создатель" in res

    ok, res = GameManager.start_game(gid, 1001)
    assert ok, res

    info = GameManager.get_game_info(gid)
    assert info["status"] == "active"
    assert info["started_at"]

    ok, _ = GameManager.start_game(gid, 1001)
    assert not ok
    ok, _ = GameManager.join_game(gid, 1005, "user1005", "User 1005")
    assert not ok
    ok, _ = GameManager.leave_game(gid, 1002)
    assert not ok

    assignments = GameManager.get_game_assignments(gid)
    assert len(assignments) == len(uids)
    mapping = {a["giver_id"]: a["target"]["user_id"] for a in assignments}
    assert set(mapping) == set(uids)
    assert set(mapping.values()) == set(uids)
    assert all(giver != target for giver, target in mapping.items())

    # это один цикл: обход возвращает к началу и посещает всех ровно один раз
    visited = []
    current = uids[0]
    for _ in uids:
        visited.append(current)
        current = mapping[current]
    assert current == uids[0]
    assert len(set(visited)) == len(uids)

    for uid in uids:
        rows = GameManager.get_my_targets(uid)
        assert len(rows) == 1
        assert rows[0]["game_id"] == gid
        assert rows[0]["target_id"] == mapping[uid]
        assert rows[0]["target_wishlist"] == f"wish {mapping[uid]}"

    # пожелания можно обновлять после старта, и получатель видит новую версию
    target_uid = mapping[uids[0]]
    ok, _ = GameManager.set_wishlist(gid, target_uid, "обновлённые пожелания <3")
    assert ok
    assert GameManager.get_my_targets(uids[0])[0]["target_wishlist"] == "обновлённые пожелания <3"


def test_two_participants_swap_and_single_participant_cannot_start():
    gid = make_game(join=[1002])
    ok, _ = GameManager.start_game(gid, 1001)
    assert ok
    rows_a = GameManager.get_my_targets(1001)
    rows_b = GameManager.get_my_targets(1002)
    assert rows_a[0]["target_id"] == 1002
    assert rows_b[0]["target_id"] == 1001

    lonely = make_game(1003)
    ok, res = GameManager.start_game(lonely, 1003)
    assert not ok and "минимум 2" in res


def test_wishlist_is_per_game_and_validated():
    gid1 = make_game(1001, "Первая", join=[1002])
    gid2 = make_game(1001, "Вторая", join=[1002])

    assert GameManager.set_wishlist(gid1, 1002, "Книга")[0]
    assert GameManager.set_wishlist(gid2, 1002, "Наушники")[0]
    assert wishlist_of(gid1, 1002) == "Книга"
    assert wishlist_of(gid2, 1002) == "Наушники"

    ok, res = GameManager.set_wishlist(gid1, 1003, "Чужие пожелания")
    assert not ok and "не участвуете" in res
    ok, res = GameManager.set_wishlist(gid1, 1002, "   ")
    assert not ok
    ok, res = GameManager.set_wishlist(gid1, 1002, "x" * (MAX_WISHLIST_LENGTH + 1))
    assert not ok and str(MAX_WISHLIST_LENGTH) in res
    assert GameManager.set_wishlist(gid1, 1002, "x" * MAX_WISHLIST_LENGTH)[0]

    # после старта менять можно, после завершения — уже нет
    assert GameManager.start_game(gid1, 1001)[0]
    assert GameManager.set_wishlist(gid1, 1002, "Новые пожелания")[0]
    assert wishlist_of(gid1, 1002) == "Новые пожелания"

    assert GameManager.finish_game(gid1, 1001)[0]
    ok, res = GameManager.set_wishlist(gid1, 1002, "Поздние пожелания")
    assert not ok and "завершена" in res


def test_finish_hides_targets_and_delete_rules():
    gid = make_game(join=[1002, 1003])
    assert GameManager.start_game(gid, 1001)[0]

    ok, res = GameManager.finish_game(gid, 1002)
    assert not ok and "создатель" in res
    ok, res = GameManager.finish_game(gid, 1001)
    assert ok, res

    info = GameManager.get_game_info(gid)
    assert info["status"] == "finished"
    for uid in (1001, 1002, 1003):
        assert GameManager.get_my_targets(uid) == []
    assert GameManager.get_game_assignments(gid) == []
    assert not GameManager.finish_game(gid, 1001)[0]
    assert not GameManager.delete_game(gid, 1001)[0]

    waiting = make_game(join=[1002])
    ok, res = GameManager.delete_game(waiting, 1002)
    assert not ok and "создатель" in res
    ok, res = GameManager.delete_game(waiting, 1001)
    assert ok, res
    assert GameManager.get_game_info(waiting) is None
    db = SessionLocal()
    try:
        assert db.query(Participant).filter(Participant.game_id == waiting).count() == 0
    finally:
        db.close()


def test_get_my_games_order_and_stats():
    waiting = make_game(1001, "Ждёт", join=[1002])
    active = make_game(1001, "Идёт", join=[1002])
    assert GameManager.start_game(active, 1001)[0]
    finished = make_game(1001, "Была", join=[1002])
    assert GameManager.start_game(finished, 1001)[0]
    assert GameManager.finish_game(finished, 1001)[0]

    games = GameManager.get_my_games(1002)
    assert [g["id"] for g in games] == [waiting, active, finished]
    assert [g["status"] for g in games] == ["waiting", "active", "finished"]
    assert all(g["is_admin"] is False for g in games)
    assert all(g["participant_count"] == 2 for g in games)

    admin_games = GameManager.get_my_games(1001)
    assert all(g["is_admin"] is True for g in admin_games)
    assert GameManager.get_my_games(9999) == []

    stats = GameManager.get_stats()
    assert stats == {
        "total": 3,
        "waiting": 1,
        "active": 1,
        "finished": 1,
        "players": 2,
    }


def test_gift_status_can_be_marked_only_in_active_game():
    gid = make_game(join=[1002, 1003])
    ok, res = GameManager.set_gift_sent(gid, 1001, True)
    assert not ok and "жеребьёвка" in res.lower()

    assert GameManager.start_game(gid, 1001)[0]

    def sent_map():
        info = GameManager.get_game_info(gid)
        return {p["user_id"]: p["gift_sent"] for p in info["participants"]}

    assert sent_map() == {1001: False, 1002: False, 1003: False}
    ok, res = GameManager.set_gift_sent(gid, 1002, True)
    assert ok and "отправлен" in res
    assert sent_map() == {1001: False, 1002: True, 1003: False}
    # повторная отметка идемпотентна
    assert GameManager.set_gift_sent(gid, 1002, True)[0]
    assert sent_map()[1002] is True
    # снять отметку
    assert GameManager.set_gift_sent(gid, 1002, False)[0]
    assert sent_map()[1002] is False
    # посторонний пользователь не может менять статус
    ok, res = GameManager.set_gift_sent(gid, 1004, True)
    assert not ok and "не участвуете" in res
    assert sent_map() == {1001: False, 1002: False, 1003: False}

    assert GameManager.finish_game(gid, 1001)[0]
    ok, res = GameManager.set_gift_sent(gid, 1001, True)
    assert not ok and "завершена" in res


def test_game_name_and_budget_can_be_edited_by_admin_while_active():
    gid = make_game(join=[1002])

    ok, res = GameManager.set_game_name(gid, 1002, "Захват")
    assert not ok and "создатель" in res
    ok, res = GameManager.set_game_budget(gid, 1002, "1000 ₽")
    assert not ok and "создатель" in res

    ok, res = GameManager.set_game_name(gid, 1001, "Новогодний обмен 2027")
    assert ok, res
    assert GameManager.get_game_info(gid)["name"] == "Новогодний обмен 2027"
    assert not GameManager.set_game_name(gid, 1001, "x" * 101)[0]
    assert not GameManager.set_game_name(gid, 1001, "   ")[0]

    ok, res = GameManager.set_game_budget(gid, 1001, "до 700 ₽")
    assert ok, res
    assert GameManager.get_game_info(gid)["budget"] == "до 700 ₽"
    assert GameManager.set_game_budget(gid, 1001, "-")[0]
    assert GameManager.get_game_info(gid)["budget"] == "Без ограничений"
    assert not GameManager.set_game_budget(gid, 1001, "x" * 101)[0]

    # Название можно поправить и после жеребьёвки, пока игра не завершена.
    assert GameManager.start_game(gid, 1001)[0]
    assert GameManager.set_game_name(gid, 1001, "Финальное название")[0]
    assert GameManager.finish_game(gid, 1001)[0]
    ok, res = GameManager.set_game_name(gid, 1001, "Поздно")
    assert not ok and "завершена" in res
    assert not GameManager.set_game_budget(gid, 1001, "100 ₽")[0]


def test_deadline_settings_claim_dedupe_and_cascade_delete():
    gid = make_game(join=[1002, 1003])
    future = utcnow_naive() + timedelta(hours=23)

    ok, res = GameManager.set_deadline(gid, 1002, "wishlist", future)
    assert not ok and "создатель" in res
    assert GameManager.set_deadline(gid, 1001, "wishlist", future)[0]
    assert GameManager.set_deadline(gid, 1001, "gift", future)[0]
    with pytest.raises(ValueError):
        GameManager.set_deadline(gid, 1001, "other", future)

    info = GameManager.get_game_info(gid)
    saved_wish = datetime.fromisoformat(info["wishlist_deadline_at"])
    saved_gift = datetime.fromisoformat(info["gift_deadline_at"])
    assert abs((saved_wish - future).total_seconds()) < 1
    assert abs((saved_gift - future).total_seconds()) < 1

    games = GameManager.get_games_for_reminders()
    target = next(g for g in games if g["id"] == gid)
    assert target["is_started"] is False
    assert target["wishlist_deadline_at"] == future
    assert target["gift_deadline_at"] == future
    assert {p["user_id"] for p in target["participants"]} == {1001, 1002, 1003}
    assert all("has_wishlist" in p and "gift_sent" in p for p in target["participants"])

    # Одно и то же напоминание можно «занять» только один раз.
    assert GameManager.claim_deadline_reminder(gid, "wishlist", "24h", future) is True
    assert GameManager.claim_deadline_reminder(gid, "wishlist", "24h", future) is False
    assert GameManager.claim_deadline_reminder(gid, "wishlist", "1h", future) is True

    # Смена дедлайна сбрасывает старые отметки этого вида.
    later = future + timedelta(days=1)
    assert GameManager.set_deadline(gid, 1001, "wishlist", later)[0]
    assert GameManager.claim_deadline_reminder(gid, "wishlist", "24h", future) is True
    assert GameManager.claim_deadline_reminder(gid, "wishlist", "24h", later) is True
    assert GameManager.claim_deadline_reminder(gid, "wishlist", "24h", later) is False

    ok, res = GameManager.clear_deadlines(gid, 1001)
    assert ok, res
    info = GameManager.get_game_info(gid)
    assert info["wishlist_deadline_at"] is None and info["gift_deadline_at"] is None
    assert all(g["id"] != gid for g in GameManager.get_games_for_reminders())

    # Удаление игры каскадно удаляет отметки напоминаний.
    assert GameManager.set_deadline(gid, 1001, "wishlist", later)[0]
    assert GameManager.claim_deadline_reminder(gid, "wishlist", "24h", later) is True
    assert GameManager.delete_game(gid, 1001)[0]
    db = SessionLocal()
    try:
        assert db.query(DeadlineReminder).filter(DeadlineReminder.game_id == gid).count() == 0
    finally:
        db.close()

    # Нельзя менять дедлайн завершённой игры.
    gid2 = make_game(join=[1002])
    assert GameManager.start_game(gid2, 1001)[0]
    assert GameManager.finish_game(gid2, 1001)[0]
    ok, res = GameManager.set_deadline(gid2, 1001, "gift", future)
    assert not ok and "завершена" in res
