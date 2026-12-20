# app/database.py
# Создаёт SQLAlchemy engine, сессии и базовый класс моделей.
# Совместимо с PostgreSQL на Railway; SQLite используется в тестах.

from __future__ import annotations

import logging
import os

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import declarative_base, sessionmaker
from sqlalchemy.pool import StaticPool

logger = logging.getLogger(__name__)


def normalize_database_url(url: str) -> str:
    """Приводит URL Railway к драйверу psycopg2 (он указан в requirements.txt).

    SQLAlchemy 2.1 для postgresql:// по умолчанию ищет psycopg v3, поэтому
    диалект нужно указать явно. Уже заданный драйвер не переопределяем.
    """
    url = url.strip()
    if url.startswith("postgres://"):
        return "postgresql+psycopg2://" + url[len("postgres://"):]
    if url.startswith("postgresql://"):
        return "postgresql+psycopg2://" + url[len("postgresql://"):]
    return url


def _database_url_from_env() -> str:
    url = (os.environ.get("DATABASE_URL") or "").strip()
    if not url:
        raise RuntimeError("DATABASE_URL is not set in environment variables")
    return normalize_database_url(url)


def _build_engine(url: str):
    kwargs: dict = {"future": True}
    if url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False}
        if ":memory:" in url or url in ("sqlite://", "sqlite+pysqlite://"):
            kwargs["poolclass"] = StaticPool
    else:
        kwargs.update(
            pool_size=int(os.environ.get("DB_POOL_SIZE", "5")),
            max_overflow=int(os.environ.get("DB_MAX_OVERFLOW", "10")),
            pool_pre_ping=True,
            pool_recycle=int(os.environ.get("DB_POOL_RECYCLE", "3600")),
        )
    return create_engine(url, **kwargs)


DATABASE_URL = _database_url_from_env()

# Создаём движок
engine = _build_engine(DATABASE_URL)

# Фабрика обычных (не scoped) сессий: каждый обработчик сам открывает и закрывает свою.
SessionLocal = sessionmaker(
    bind=engine,
    autocommit=False,
    autoflush=False,
    expire_on_commit=False,
)

# Базовый класс моделей
Base = declarative_base()


def _ensure_schema_upgrades() -> None:
    """Безопасно добавляет новые nullable-колонки в уже существующую базу.

    create_all() не изменяет существующие таблицы, поэтому для старой базы
    PostgreSQL колонка participants.gift_sent_at добавляется отдельным
    идемпотентным ALTER TABLE. Данные и старые колонки не затрагиваются.
    """
    inspector = inspect(engine)
    if "participants" not in inspector.get_table_names():
        return
    columns = {column["name"] for column in inspector.get_columns("participants")}
    if "gift_sent_at" not in columns:
        # На PostgreSQL используем IF NOT EXISTS: production и test могли стартовать
        # одновременно и оба увидеть старую схему. SQLite такого синтаксиса для
        # ADD COLUMN не поддерживает, но там миграцию выполняет один процесс.
        if_not_exists = "IF NOT EXISTS " if engine.dialect.name == "postgresql" else ""
        with engine.begin() as connection:
            connection.execute(
                text(
                    "ALTER TABLE participants ADD COLUMN "
                    + if_not_exists
                    + "gift_sent_at TIMESTAMP NULL"
                )
            )
        logger.info("Schema upgrade applied: participants.gift_sent_at")


def init_db() -> None:
    """Создаёт недостающие таблицы и безопасные новые колонки. Данные не трогает."""
    from app import models  # noqa: F401  (регистрирует модели в Base.metadata)

    try:
        Base.metadata.create_all(bind=engine)
        _ensure_schema_upgrades()
        logger.info("Database tables created/checked successfully")
    except Exception as exc:  # pragma: no cover - зависит от инфраструктуры
        logger.exception("Error creating database tables: %s", exc)
        raise
