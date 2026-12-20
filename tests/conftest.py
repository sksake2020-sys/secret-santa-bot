import os

# Тестовые настройки должны быть выставлены до импорта app.database / app.config.
os.environ["DATABASE_URL"] = "sqlite://"
os.environ["BOT_TOKEN"] = "123456789:" + "A" * 35
os.environ["BOT_USERNAME"] = "test_bot"
os.environ["WEBHOOK_HOST"] = "https://example.test"

import pytest  # noqa: E402

from app import models  # noqa: E402,F401
from app.database import Base, engine  # noqa: E402


@pytest.fixture(autouse=True)
def clean_database():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    yield
    Base.metadata.drop_all(bind=engine)
