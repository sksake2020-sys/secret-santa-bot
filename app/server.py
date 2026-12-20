# app/server.py
# Flask-приложение: принимает вебхук Telegram и отвечает на health-check.
# Никаких токенов, ссылок на вебхук и дампов пользователей наружу не отдаёт.

from __future__ import annotations

import logging
import secrets

from flask import Flask, jsonify, request
from sqlalchemy import text

from app.config import Settings

logger = logging.getLogger(__name__)
APP_VERSION = "2.1.0"
SECRET_HEADER = "X-Telegram-Bot-Api-Secret-Token"


def create_app(enqueue_update, settings: Settings, db_engine=None) -> Flask:
    app = Flask(__name__)
    expected_secret = settings.webhook_secret.encode("utf-8")

    @app.post("/webhook")
    def webhook():
        supplied = (request.headers.get(SECRET_HEADER) or "").encode("utf-8")
        if not secrets.compare_digest(supplied, expected_secret):
            return jsonify({"ok": False}), 403

        data = request.get_json(silent=True)
        if not isinstance(data, dict) or not isinstance(data.get("update_id"), int):
            return jsonify({"ok": False}), 400

        try:
            enqueue_update(data)
        except Exception:
            logger.exception("Failed to enqueue update")
            return jsonify({"ok": False}), 503

        return jsonify({"ok": True}), 200

    @app.get("/")
    def index():
        return jsonify(
            {"service": "secret-santa-bot", "status": "ok", "version": APP_VERSION}
        )

    @app.get("/healthz")
    def healthz():
        try:
            engine = db_engine
            if engine is None:
                from app.database import engine as default_engine

                engine = default_engine
            with engine.connect() as connection:
                connection.execute(text("SELECT 1"))
        except Exception:
            logger.exception("Health check failed")
            return jsonify({"status": "unavailable"}), 503
        return jsonify({"status": "ok"}), 200

    @app.get("/version")
    def version():
        return jsonify({"version": APP_VERSION})

    return app
