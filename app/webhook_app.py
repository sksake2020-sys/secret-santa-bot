# app/webhook_app.py
# Точка входа для Railway / gunicorn: настраивает логи, БД, бота и Flask.
# Вебхук Telegram выставляется автоматически при старте (см. app.worker).

import logging
import os

from app.config import load_settings
from app.database import init_db
from app.server import create_app
from app.worker import start_worker

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("santa")


def build_application():
    settings = load_settings()
    init_db()
    enqueue_update = start_worker(settings)
    return create_app(enqueue_update=enqueue_update, settings=settings)


app = build_application()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    logger.info("Starting Secret Santa Bot on port %s", port)
    app.run(host="0.0.0.0", port=port)
