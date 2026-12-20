# app/manager.py
# Вся бизнес-логика игр: создание, участие, пожелания, жеребьёвка.
# Методы возвращают простые dict-и/кортежи, без ORM-объектов: сессия закрывается
# внутри каждого метода, поэтому detached-instance ошибок больше нет.

from __future__ import annotations

import logging
import secrets
from datetime import datetime
from typing import Any

from sqlalchemy import distinct, func
from sqlalchemy.exc import IntegrityError

from app.database import SessionLocal
from app.models import DeadlineReminder, Game, Participant
from app.utils import generate_game_id, normalize_username, utcnow_naive

logger = logging.getLogger(__name__)

MAX_GAME_NAME = 100
MAX_BUDGET_LENGTH = 100
MAX_WISHLIST_LENGTH = 1000
DEFAULT_BUDGET = "Без ограничений"

# Статусы игры в терминах API:
#   waiting  — is_active=True,  is_started=False  (ждём участников)
#   active   — is_active=True,  is_started=True   (жеребьёвка проведена)
#   finished — is_active=False                      (завершена/удалена)

STATUS_WAITING = "waiting"
STATUS_ACTIVE = "active"
STATUS_FINISHED = "finished"


def _normalize_code(game_id: str | None) -> str:
    return (game_id or "").strip().upper()


def _game_status(game: Game) -> str:
    if not game.is_active:
        return STATUS_FINISHED
    if game.is_started:
        return STATUS_ACTIVE
    return STATUS_WAITING


def _iso(value) -> str | None:
    return value.isoformat() if value is not None else None


def _target_dict(participant: Participant | None) -> dict[str, Any] | None:
    if participant is None:
        return None
    return {
        "user_id": participant.user_id,
        "username": participant.username,
        "full_name": participant.full_name,
        "wishlist": participant.wishlist,
    }


class GameManager:

    # ------------------------------------------------------------------ создание

    @staticmethod
    def create_game(
        creator_id: int,
        creator_name: str,
        game_name: str,
        creator_tg: str | None = None,
        budget: str | None = None,
    ) -> dict[str, Any]:
        """Создаёт новую игру и сразу добавляет создателя как участника."""
        name = (game_name or "").strip()[:MAX_GAME_NAME].strip()
        if not name:
            raise ValueError("game_name must not be empty")

        budget_text = (budget or "").strip() or None
        if budget_text:
            budget_text = budget_text[:MAX_BUDGET_LENGTH].strip()

        db = SessionLocal()
        try:
            game_id = generate_game_id()
            for _ in range(20):
                if db.get(Game, game_id) is None:
                    break
                game_id = generate_game_id()
            else:  # pragma: no cover - практически недостижимо
                raise RuntimeError("Could not generate a unique game id")

            game = Game(
                id=game_id,
                name=name,
                admin_id=creator_id,
                admin_username=creator_name,
                chat_id=str(creator_id),
                is_active=True,
                is_started=False,
                created_at=utcnow_naive(),
                gift_price=budget_text or DEFAULT_BUDGET,
            )
            participant = Participant(
                game_id=game_id,
                user_id=creator_id,
                username=normalize_username(creator_tg),
                full_name=creator_name,
            )
            db.add_all([game, participant])
            db.commit()
            logger.info("game_created: %s by %s", game_id, creator_id)

            return {
                "id": game_id,
                "name": name,
                "creator_id": creator_id,
                "creator_name": creator_name,
                "budget": budget_text or DEFAULT_BUDGET,
            }
        except Exception:
            db.rollback()
            logger.exception("Error create_game")
            raise
        finally:
            db.close()

    # ------------------------------------------------------------------ участие

    @staticmethod
    def join_game(
        game_id: str,
        user_id: int,
        tg_username: str | None,
        full_name: str,
    ) -> tuple[bool, str]:
        """Присоединяет пользователя к игре, пока жеребьёвка не началась."""
        code = _normalize_code(game_id)
        db = SessionLocal()
        try:
            game = db.get(Game, code)
            if not game:
                return False, "❌ Игра не найдена. Проверьте код."
            if not game.is_active:
                return False, "🏁 Игра уже завершена."
            if game.is_started:
                return False, "⏳ Жеребьёвка уже прошла — присоединиться нельзя."

            exists = (
                db.query(Participant)
                .filter(Participant.game_id == code, Participant.user_id == user_id)
                .first()
            )
            if exists:
                return False, "Вы уже участвуете в этой игре."

            db.add(
                Participant(
                    game_id=code,
                    user_id=user_id,
                    username=normalize_username(tg_username),
                    full_name=full_name,
                )
            )
            db.commit()
            logger.info("player_joined: game=%s user=%s", code, user_id)
            return True, "🎉 Вы присоединились к игре!"
        except Exception:
            db.rollback()
            logger.exception("Error join_game")
            return False, "❌ Не удалось присоединиться к игре. Попробуйте ещё раз."
        finally:
            db.close()

    @staticmethod
    def leave_game(game_id: str, user_id: int) -> tuple[bool, str]:
        """Участник выходит из игры до начала жеребьёвки."""
        code = _normalize_code(game_id)
        db = SessionLocal()
        try:
            game = db.get(Game, code)
            if not game:
                return False, "❌ Игра не найдена. Проверьте код."
            if not game.is_active:
                return False, "🏁 Игра уже завершена."
            if game.is_started:
                return False, "⏳ Жеребьёвка уже прошла — выйти из игры нельзя."
            if game.admin_id == user_id:
                return False, "👑 Вы создатель игры. Чтобы закрыть игру, удалите её в карточке."

            participant = (
                db.query(Participant)
                .filter(Participant.game_id == code, Participant.user_id == user_id)
                .first()
            )
            if not participant:
                return False, "Вы не участвуете в этой игре."

            db.delete(participant)
            db.commit()
            logger.info("player_left: game=%s user=%s", code, user_id)
            return True, "🚪 Вы вышли из игры."
        except Exception:
            db.rollback()
            logger.exception("Error leave_game")
            return False, "❌ Не удалось выйти из игры. Попробуйте ещё раз."
        finally:
            db.close()

    @staticmethod
    def delete_game(game_id: str, user_id: int) -> tuple[bool, str]:
        """Создатель удаляет игру, которая ещё не была начата."""
        code = _normalize_code(game_id)
        db = SessionLocal()
        try:
            game = db.get(Game, code)
            if not game:
                return False, "❌ Игра не найдена. Проверьте код."
            if game.admin_id != user_id:
                return False, "👑 Только создатель может удалить игру."
            if not game.is_active:
                return False, "🏁 Завершённую игру удалить нельзя."
            if game.is_started:
                return False, "⏳ Нельзя удалить игру после начала жеребьёвки. Сначала завершите её."

            db.delete(game)
            db.commit()
            logger.info("game_deleted: %s by %s", code, user_id)
            return True, "🗑 Игра удалена."
        except Exception:
            db.rollback()
            logger.exception("Error delete_game")
            return False, "❌ Не удалось удалить игру. Попробуйте ещё раз."
        finally:
            db.close()

    # ------------------------------------------------------------------ жеребьёвка

    @staticmethod
    def start_game(game_id: str, creator_id: int) -> tuple[bool, str]:
        """Проводит жеребьёвку: случайный цикл без подарков самому себе."""
        code = _normalize_code(game_id)
        db = SessionLocal()
        try:
            game = db.query(Game).filter(Game.id == code).with_for_update().first()
            if not game:
                return False, "❌ Игра не найдена. Проверьте код."
            if game.admin_id != creator_id:
                return False, "👑 Только создатель может провести жеребьёвку."
            if not game.is_active:
                return False, "🏁 Игра уже завершена."
            if game.is_started:
                return False, "⏳ Жеребьёвка уже проведена."

            participants = (
                db.query(Participant)
                .filter(Participant.game_id == code)
                .order_by(Participant.id)
                .all()
            )
            if len(participants) < 2:
                return False, "🎁 Для жеребьёвки нужно минимум 2 участника."

            secrets.SystemRandom().shuffle(participants)
            count = len(participants)
            assignments: list[tuple[int, int]] = []
            for i, giver in enumerate(participants):
                receiver = participants[(i + 1) % count]
                giver.target_id = receiver.user_id
                assignments.append((giver.user_id, receiver.user_id))

            game.is_started = True
            game.started_at = utcnow_naive()
            db.commit()

            for giver_id, receiver_id in assignments:
                logger.info(
                    "pair_assigned: game=%s santa=%s receiver=%s",
                    code,
                    giver_id,
                    receiver_id,
                )
            logger.info("game_started: %s", code)
            return True, "🎲 Жеребьёвка проведена!"
        except Exception:
            db.rollback()
            logger.exception("Error start_game")
            return False, "❌ Ошибка при старте игры. Попробуйте ещё раз."
        finally:
            db.close()

    @staticmethod
    def finish_game(game_id: str, user_id: int) -> tuple[bool, str]:
        """Создатель завершает идущую игру. Назначения остаются в базе."""
        code = _normalize_code(game_id)
        db = SessionLocal()
        try:
            game = db.query(Game).filter(Game.id == code).with_for_update().first()
            if not game:
                return False, "❌ Игра не найдена. Проверьте код."
            if game.admin_id != user_id:
                return False, "👑 Только создатель может завершить игру."
            if not game.is_active:
                return False, "🏁 Игра уже завершена."
            if not game.is_started:
                return False, "⏳ Игра ещё не началась."

            game.is_active = False
            game.is_started = False
            db.commit()
            logger.info("game_finished: %s", code)
            return True, "🏁 Игра завершена."
        except Exception:
            db.rollback()
            logger.exception("Error finish_game")
            return False, "❌ Ошибка при завершении игры. Попробуйте ещё раз."
        finally:
            db.close()

    # ------------------------------------------------------------------ пожелания

    @staticmethod
    def set_wishlist(game_id: str, user_id: int, wishlist_text: str) -> tuple[bool, str]:
        """Сохраняет пожелания участника в конкретной игре."""
        code = _normalize_code(game_id)
        text = (wishlist_text or "").strip()
        if not text:
            return False, "Пожелания не могут быть пустыми."
        if len(text) > MAX_WISHLIST_LENGTH:
            return (
                False,
                f"Слишком длинные пожелания: {len(text)} символов. "
                f"Максимум — {MAX_WISHLIST_LENGTH}.",
            )

        db = SessionLocal()
        try:
            game = db.get(Game, code)
            if not game:
                return False, "❌ Игра не найдена. Проверьте код."
            if not game.is_active:
                return False, "🏁 Игра уже завершена — пожелания больше нельзя менять."

            participant = (
                db.query(Participant)
                .filter(Participant.game_id == code, Participant.user_id == user_id)
                .first()
            )
            if not participant:
                return False, "Вы не участвуете в этой игре."

            participant.wishlist = text
            db.commit()
            logger.info("wishlist_saved: user=%s game=%s", user_id, code)
            return True, "✅ Пожелания сохранены!"
        except Exception:
            db.rollback()
            logger.exception("Error set_wishlist")
            return False, "❌ Не удалось сохранить пожелания. Попробуйте ещё раз."
        finally:
            db.close()

    # ------------------------------------------------------------------ статус подарков

    @staticmethod
    def set_gift_sent(game_id: str, user_id: int, sent: bool) -> tuple[bool, str]:
        """Участник отмечает (или снимает отметку), что его подарок отправлен."""
        code = _normalize_code(game_id)
        db = SessionLocal()
        try:
            game = db.get(Game, code)
            if not game:
                return False, "❌ Игра не найдена. Проверьте код."
            if not game.is_active:
                return False, "🏁 Игра уже завершена."
            if not game.is_started:
                return False, "⏳ Сначала должна пройти жеребьёвка."

            participant = (
                db.query(Participant)
                .filter(Participant.game_id == code, Participant.user_id == user_id)
                .first()
            )
            if not participant:
                return False, "Вы не участвуете в этой игре."

            if sent:
                if participant.gift_sent_at is None:
                    participant.gift_sent_at = utcnow_naive()
            else:
                participant.gift_sent_at = None
            db.commit()
            logger.info("gift_status: game=%s user=%s sent=%s", code, user_id, sent)
            if sent:
                return True, "✅ Отмечено: подарок отправлен."
            return True, "↩️ Отметка об отправке снята."
        except Exception:
            db.rollback()
            logger.exception("Error set_gift_sent")
            return False, "❌ Не удалось сохранить отметку. Попробуйте ещё раз."
        finally:
            db.close()

    # ------------------------------------------------------------------ настройки игры

    @staticmethod
    def set_game_name(game_id: str, user_id: int, name: str) -> tuple[bool, str]:
        code = _normalize_code(game_id)
        new_name = (name or "").strip()
        if not new_name or len(new_name) > MAX_GAME_NAME:
            return False, f"Название должно быть от 1 до {MAX_GAME_NAME} символов."
        db = SessionLocal()
        try:
            game = db.get(Game, code)
            if not game:
                return False, "❌ Игра не найдена. Проверьте код."
            if game.admin_id != user_id:
                return False, "👑 Только создатель может менять настройки игры."
            if not game.is_active:
                return False, "🏁 Игра уже завершена."
            game.name = new_name
            db.commit()
            logger.info("game_renamed: %s by %s", code, user_id)
            return True, "✅ Название обновлено."
        except Exception:
            db.rollback()
            logger.exception("Error set_game_name")
            return False, "❌ Не удалось сохранить название. Попробуйте ещё раз."
        finally:
            db.close()

    @staticmethod
    def set_game_budget(game_id: str, user_id: int, budget: str | None) -> tuple[bool, str]:
        code = _normalize_code(game_id)
        new_budget = (budget or "").strip()
        if len(new_budget) > MAX_BUDGET_LENGTH:
            return False, f"Бюджет должен быть не длиннее {MAX_BUDGET_LENGTH} символов."
        if new_budget.lower() in {"-", "—", "нет", "сбросить", "без ограничений"}:
            new_budget = ""
        db = SessionLocal()
        try:
            game = db.get(Game, code)
            if not game:
                return False, "❌ Игра не найдена. Проверьте код."
            if game.admin_id != user_id:
                return False, "👑 Только создатель может менять настройки игры."
            if not game.is_active:
                return False, "🏁 Игра уже завершена."
            game.gift_price = new_budget or DEFAULT_BUDGET
            db.commit()
            logger.info("game_budget_changed: %s by %s", code, user_id)
            return True, "✅ Бюджет обновлён."
        except Exception:
            db.rollback()
            logger.exception("Error set_game_budget")
            return False, "❌ Не удалось сохранить бюджет. Попробуйте ещё раз."
        finally:
            db.close()

    @staticmethod
    def set_deadline(
        game_id: str,
        user_id: int,
        kind: str,
        deadline_utc: datetime | None,
    ) -> tuple[bool, str]:
        """Устанавливает (или снимает) дедлайн пожеланий/подарков. Время — UTC naive."""
        if kind not in {"wishlist", "gift"}:
            raise ValueError("kind must be 'wishlist' or 'gift'")
        code = _normalize_code(game_id)
        db = SessionLocal()
        try:
            game = db.get(Game, code)
            if not game:
                return False, "❌ Игра не найдена. Проверьте код."
            if game.admin_id != user_id:
                return False, "👑 Только создатель может менять настройки игры."
            if not game.is_active:
                return False, "🏁 Игра уже завершена."
            if kind == "wishlist":
                game.wishlist_deadline_at = deadline_utc
            else:
                game.gift_deadline_at = deadline_utc
            # Старые отметки для прежнего дедлайна больше не нужны.
            db.query(DeadlineReminder).filter(
                DeadlineReminder.game_id == code,
                DeadlineReminder.kind == kind,
            ).delete(synchronize_session=False)
            db.commit()
            logger.info("deadline_set: game=%s kind=%s value=%s", code, kind, deadline_utc)
            return True, "✅ Дедлайн обновлён."
        except Exception:
            db.rollback()
            logger.exception("Error set_deadline")
            return False, "❌ Не удалось сохранить дедлайн. Попробуйте ещё раз."
        finally:
            db.close()

    @staticmethod
    def clear_deadlines(game_id: str, user_id: int) -> tuple[bool, str]:
        code = _normalize_code(game_id)
        db = SessionLocal()
        try:
            game = db.get(Game, code)
            if not game:
                return False, "❌ Игра не найдена. Проверьте код."
            if game.admin_id != user_id:
                return False, "👑 Только создатель может менять настройки игры."
            if not game.is_active:
                return False, "🏁 Игра уже завершена."
            game.wishlist_deadline_at = None
            game.gift_deadline_at = None
            db.query(DeadlineReminder).filter(
                DeadlineReminder.game_id == code
            ).delete(synchronize_session=False)
            db.commit()
            logger.info("deadlines_cleared: %s by %s", code, user_id)
            return True, "✅ Дедлайны убраны."
        except Exception:
            db.rollback()
            logger.exception("Error clear_deadlines")
            return False, "❌ Не удалось убрать дедлайны. Попробуйте ещё раз."
        finally:
            db.close()

    # ------------------------------------------------------------------ автонапоминания

    @staticmethod
    def get_games_for_reminders() -> list[dict[str, Any]]:
        """Активные игры с дедлайнами и участниками — для планировщика."""
        db = SessionLocal()
        try:
            games = db.query(Game).filter(Game.is_active.is_(True)).all()
            result: list[dict[str, Any]] = []
            for game in games:
                if game.wishlist_deadline_at is None and game.gift_deadline_at is None:
                    continue
                participants = (
                    db.query(Participant)
                    .filter(Participant.game_id == game.id)
                    .order_by(Participant.id)
                    .all()
                )
                result.append(
                    {
                        "id": game.id,
                        "name": game.name,
                        "is_started": bool(game.is_started),
                        "wishlist_deadline_at": game.wishlist_deadline_at,
                        "gift_deadline_at": game.gift_deadline_at,
                        "participants": [
                            {
                                "user_id": p.user_id,
                                "username": p.username,
                                "full_name": p.full_name,
                                "has_wishlist": bool(p.wishlist and p.wishlist.strip()),
                                "gift_sent": p.gift_sent_at is not None,
                            }
                            for p in participants
                        ],
                    }
                )
            return result
        except Exception:
            logger.exception("Error get_games_for_reminders")
            return []
        finally:
            db.close()

    @staticmethod
    def claim_deadline_reminder(
        game_id: str,
        kind: str,
        threshold: str,
        deadline_at: datetime,
    ) -> bool:
        """Атомарно «занимает» напоминание; False — оно уже было отправлено."""
        db = SessionLocal()
        try:
            exists = (
                db.query(DeadlineReminder.id)
                .filter(
                    DeadlineReminder.game_id == game_id,
                    DeadlineReminder.kind == kind,
                    DeadlineReminder.threshold == threshold,
                    DeadlineReminder.deadline_at == deadline_at,
                )
                .first()
            )
            if exists:
                return False
            db.add(
                DeadlineReminder(
                    game_id=game_id,
                    kind=kind,
                    threshold=threshold,
                    deadline_at=deadline_at,
                    sent_at=utcnow_naive(),
                )
            )
            try:
                db.commit()
            except IntegrityError:
                db.rollback()
                return False
            return True
        except Exception:
            db.rollback()
            logger.exception("Error claim_deadline_reminder")
            return False
        finally:
            db.close()

    # ------------------------------------------------------------------ чтение

    @staticmethod
    def get_my_targets(user_id: int) -> list[dict[str, Any]]:
        """Все активные назначения пользователя (только идущие игры)."""
        db = SessionLocal()
        try:
            rows = (
                db.query(Participant)
                .join(Game, Game.id == Participant.game_id)
                .filter(
                    Participant.user_id == user_id,
                    Game.is_active.is_(True),
                    Game.is_started.is_(True),
                )
                .all()
            )
            results: list[dict[str, Any]] = []
            for p in rows:
                game = db.get(Game, p.game_id)
                if not game:
                    continue
                target = None
                if p.target_id is not None:
                    target = (
                        db.query(Participant)
                        .filter(
                            Participant.game_id == p.game_id,
                            Participant.user_id == p.target_id,
                        )
                        .first()
                    )
                results.append(
                    {
                        "game_id": p.game_id,
                        "game_name": game.name,
                        "target_id": target.user_id if target else None,
                        "target_username": target.username if target else None,
                        "target_full_name": target.full_name if target else None,
                        "target_wishlist": target.wishlist if target else None,
                    }
                )
            return results
        except Exception:
            logger.exception("Error get_my_targets")
            return []
        finally:
            db.close()

    @staticmethod
    def get_game_assignments(game_id: str) -> list[dict[str, Any]]:
        """Пары для рассылки после жеребьёвки (только для идущей игры)."""
        code = _normalize_code(game_id)
        db = SessionLocal()
        try:
            game = db.get(Game, code)
            if not game or not game.is_active or not game.is_started:
                return []
            participants = (
                db.query(Participant)
                .filter(Participant.game_id == code)
                .order_by(Participant.id)
                .all()
            )
            by_user = {p.user_id: p for p in participants}
            assignments: list[dict[str, Any]] = []
            for giver in participants:
                target = by_user.get(giver.target_id)
                if target is None:
                    logger.warning("Missing target for giver=%s game=%s", giver.user_id, code)
                    continue
                assignments.append(
                    {
                        "giver_id": giver.user_id,
                        "giver_username": giver.username,
                        "giver_full_name": giver.full_name,
                        "game_id": code,
                        "game_name": game.name,
                        "target": _target_dict(target),
                    }
                )
            return assignments
        except Exception:
            logger.exception("Error get_game_assignments")
            return []
        finally:
            db.close()

    @staticmethod
    def get_game_info(game_id: str) -> dict[str, Any] | None:
        """Публичная информация об игре без текстов пожеланий."""
        code = _normalize_code(game_id)
        db = SessionLocal()
        try:
            game = db.get(Game, code)
            if not game:
                return None
            participants = (
                db.query(Participant)
                .filter(Participant.game_id == code)
                .order_by(Participant.id)
                .all()
            )
            participants_info = [
                {
                    "user_id": p.user_id,
                    "username": p.username,
                    "full_name": p.full_name,
                    "has_wishlist": bool(p.wishlist and p.wishlist.strip()),
                    "gift_sent": p.gift_sent_at is not None,
                }
                for p in participants
            ]
            return {
                "id": game.id,
                "name": game.name,
                "creator_id": game.admin_id,
                "creator_name": game.admin_username or str(game.admin_id),
                "status": _game_status(game),
                "budget": game.gift_price or DEFAULT_BUDGET,
                "created_at": _iso(game.created_at),
                "started_at": _iso(game.started_at),
                "wishlist_deadline_at": _iso(game.wishlist_deadline_at),
                "gift_deadline_at": _iso(game.gift_deadline_at),
                "participants": participants_info,
            }
        except Exception:
            logger.exception("Error get_game_info")
            return None
        finally:
            db.close()

    @staticmethod
    def get_my_games(user_id: int) -> list[dict[str, Any]]:
        """Игры пользователя с состоянием и ролью, отсортированные по статусу."""
        db = SessionLocal()
        try:
            rows = (
                db.query(Participant)
                .filter(Participant.user_id == user_id)
                .order_by(Participant.id)
                .all()
            )
            games: list[dict[str, Any]] = []
            seen: set[str] = set()
            for p in rows:
                if p.game_id in seen:
                    continue
                seen.add(p.game_id)
                game = db.get(Game, p.game_id)
                if not game:
                    continue
                count = (
                    db.query(func.count(Participant.id))
                    .filter(Participant.game_id == game.id)
                    .scalar()
                    or 0
                )
                games.append(
                    {
                        "id": game.id,
                        "name": game.name,
                        "status": _game_status(game),
                        "is_admin": game.admin_id == user_id,
                        "participant_count": int(count),
                        "created_at": _iso(game.created_at),
                        "started_at": _iso(game.started_at),
                    }
                )
            games.sort(key=lambda g: g["created_at"] or "", reverse=True)
            priority = {STATUS_WAITING: 0, STATUS_ACTIVE: 1, STATUS_FINISHED: 2}
            games.sort(key=lambda g: priority.get(g["status"], 3))
            return games
        except Exception:
            logger.exception("Error get_my_games")
            return []
        finally:
            db.close()

    @staticmethod
    def get_stats() -> dict[str, int]:
        """Общая статистика для команды /status."""
        db = SessionLocal()
        try:
            return {
                "total": int(db.query(func.count(Game.id)).scalar() or 0),
                "waiting": int(
                    db.query(func.count(Game.id))
                    .filter(Game.is_active.is_(True), Game.is_started.is_(False))
                    .scalar()
                    or 0
                ),
                "active": int(
                    db.query(func.count(Game.id))
                    .filter(Game.is_active.is_(True), Game.is_started.is_(True))
                    .scalar()
                    or 0
                ),
                "finished": int(
                    db.query(func.count(Game.id)).filter(Game.is_active.is_(False)).scalar()
                    or 0
                ),
                "players": int(
                    db.query(func.count(distinct(Participant.user_id))).scalar() or 0
                ),
            }
        except Exception:
            logger.exception("Error get_stats")
            return {"total": 0, "waiting": 0, "active": 0, "finished": 0, "players": 0}
        finally:
            db.close()
