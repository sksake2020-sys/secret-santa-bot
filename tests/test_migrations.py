from sqlalchemy import inspect, text

from app.database import engine, init_db


def participant_columns():
    return {column["name"] for column in inspect(engine).get_columns("participants")}


def test_init_db_adds_gift_sent_at_to_existing_database():
    # Имитируем старую базу: колонки gift_sent_at ещё нет.
    with engine.begin() as connection:
        connection.execute(text("ALTER TABLE participants DROP COLUMN gift_sent_at"))
    assert "gift_sent_at" not in participant_columns()

    init_db()

    assert "gift_sent_at" in participant_columns()
    # Повторный запуск безопасен и ничего не ломает.
    init_db()
    assert "gift_sent_at" in participant_columns()
