# app/models.py
# SQLAlchemy модели: Game и Participant.
# Схема полностью совместима с уже существующей базой PostgreSQL на Railway:
# новые колонки не добавляются.

from datetime import datetime

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import relationship

from app.database import Base


class Game(Base):
    __tablename__ = "games"

    id = Column(String(50), primary_key=True)  # код игры (ABC12345)
    name = Column(String(200), nullable=False)

    admin_id = Column(Integer, nullable=False)
    admin_username = Column(String(200), nullable=True)

    chat_id = Column(String(50), nullable=True)

    is_active = Column(Boolean, default=True)
    is_started = Column(Boolean, default=False)

    created_at = Column(DateTime, default=datetime.utcnow)
    started_at = Column(DateTime, nullable=True)
    wishlist_deadline_at = Column(DateTime, nullable=True)
    gift_deadline_at = Column(DateTime, nullable=True)

    gift_price = Column(String(100), nullable=True)
    wishlist = Column(Text, nullable=True)  # не используется, оставлено для совместимости

    participants = relationship(
        "Participant",
        back_populates="game",
        cascade="all, delete-orphan",
    )
    deadline_reminders = relationship(
        "DeadlineReminder",
        back_populates="game",
        cascade="all, delete-orphan",
    )


class Participant(Base):
    __tablename__ = "participants"
    __table_args__ = (
        # Ограничение появится в новых базах; в существующей базе его нет,
        # поэтому дубли дополнительно проверяются в коде GameManager.
        UniqueConstraint("game_id", "user_id", name="uq_participants_game_user"),
    )

    id = Column(Integer, primary_key=True)

    game_id = Column(String(50), ForeignKey("games.id"), nullable=False, index=True)
    user_id = Column(Integer, nullable=False, index=True)

    username = Column(String(100), nullable=True)
    full_name = Column(String(200), nullable=True)

    wishlist = Column(Text, nullable=True)

    # кому этот участник дарит
    target_id = Column(Integer, nullable=True, index=True)

    # когда Санта отметил, что подарок отправлен (NULL — ещё не отправлен)
    gift_sent_at = Column(DateTime, nullable=True)

    game = relationship("Game", back_populates="participants")


class DeadlineReminder(Base):
    """Отметка об уже отправленном автоматическом напоминании.

    Уникальный ключ (игра, вид, порог, время дедлайна) не даёт отправить одно
    и то же напоминание дважды, даже после перезапуска или смены дедлайна.
    """

    __tablename__ = "deadline_reminders"
    __table_args__ = (
        UniqueConstraint(
            "game_id", "kind", "threshold", "deadline_at",
            name="uq_deadline_reminders_key",
        ),
    )

    id = Column(Integer, primary_key=True)
    game_id = Column(String(50), ForeignKey("games.id"), nullable=False, index=True)
    kind = Column(String(20), nullable=False)       # wishlist | gift
    threshold = Column(String(10), nullable=False)  # 24h | 1h
    deadline_at = Column(DateTime, nullable=False)
    sent_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    game = relationship("Game", back_populates="deadline_reminders")
