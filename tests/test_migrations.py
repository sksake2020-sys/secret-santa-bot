from sqlalchemy import inspect, text

from app.database import engine, init_db


def columns_of(table):
    return {column["name"] for column in inspect(engine).get_columns(table)}


def test_init_db_adds_gift_sent_at_to_existing_database():
    # Имитируем старую базу: новых колонок ещё нет.
    with engine.begin() as connection:
        connection.execute(text("ALTER TABLE participants DROP COLUMN gift_sent_at"))
        connection.execute(text("ALTER TABLE games DROP COLUMN wishlist_deadline_at"))
        connection.execute(text("ALTER TABLE games DROP COLUMN gift_deadline_at"))
    assert "gift_sent_at" not in columns_of("participants")
    assert "wishlist_deadline_at" not in columns_of("games")
    assert "gift_deadline_at" not in columns_of("games")

    init_db()

    assert "gift_sent_at" in columns_of("participants")
    assert {"wishlist_deadline_at", "gift_deadline_at"} <= columns_of("games")
    assert "deadline_reminders" in inspect(engine).get_table_names()
    # Повторный запуск безопасен и ничего не ломает.
    init_db()
    assert "gift_sent_at" in columns_of("participants")
    assert {"wishlist_deadline_at", "gift_deadline_at"} <= columns_of("games")
