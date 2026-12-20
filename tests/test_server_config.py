import logging

import pytest

from sqlalchemy import create_engine

from app.config import ConfigError, Settings, load_settings
from app.database import engine, normalize_database_url
from app.server import APP_VERSION, SECRET_HEADER, create_app

TOKEN = "123456789:" + "B" * 35


def make_settings(**overrides):
    values = {
        "bot_token": TOKEN,
        "bot_username": "test_bot",
        "webhook_url": "https://example.test/webhook",
        "webhook_secret": "super_secret_header",
    }
    values.update(overrides)
    return Settings(**values)


def test_load_settings_from_railway_public_domain():
    settings = load_settings(
        {
            "BOT_TOKEN": TOKEN,
            "BOT_USERNAME": "@my_santa_bot",
            "RAILWAY_PUBLIC_DOMAIN": "my-app.up.railway.app",
        }
    )
    assert settings.bot_username == "my_santa_bot"
    assert settings.webhook_url == "https://my-app.up.railway.app/webhook"
    assert len(settings.webhook_secret) == 64
    assert TOKEN not in settings.webhook_secret
    # секрет детерминированный
    again = load_settings(
        {
            "BOT_TOKEN": TOKEN,
            "BOT_USERNAME": "my_santa_bot",
            "RAILWAY_PUBLIC_DOMAIN": "my-app.up.railway.app/",
        }
    )
    assert again.webhook_secret == settings.webhook_secret
    assert again.webhook_url == settings.webhook_url


def test_auto_webhook_setup_only_in_production_by_default():
    base = {
        "BOT_TOKEN": TOKEN,
        "BOT_USERNAME": "my_santa_bot",
        "RAILWAY_PUBLIC_DOMAIN": "example.up.railway.app",
    }
    assert load_settings(base).auto_set_webhook is True  # вне Railway — включено
    assert (
        load_settings({**base, "RAILWAY_ENVIRONMENT_NAME": "production"}).auto_set_webhook
        is True
    )
    assert (
        load_settings({**base, "RAILWAY_ENVIRONMENT_NAME": "test"}).auto_set_webhook
        is False
    )
    assert (
        load_settings(
            {
                **base,
                "RAILWAY_ENVIRONMENT_NAME": "test",
                "AUTO_SET_WEBHOOK": "1",
            }
        ).auto_set_webhook
        is True
    )
    assert (
        load_settings(
            {
                **base,
                "RAILWAY_ENVIRONMENT_NAME": "production",
                "AUTO_SET_WEBHOOK": "0",
            }
        ).auto_set_webhook
        is False
    )


def test_webhook_host_priority_and_custom_secret():
    settings = load_settings(
        {
            "BOT_TOKEN": TOKEN,
            "BOT_USERNAME": "my_santa_bot",
            "WEBHOOK_HOST": "https://custom.example/",
            "RAILWAY_PUBLIC_DOMAIN": "railway.example",
            "RAILWAY_STATIC_URL": "old.example",
            "WEBHOOK_SECRET": "custom_secret-123",
        }
    )
    assert settings.webhook_url == "https://custom.example/webhook"
    assert settings.webhook_secret == "custom_secret-123"


def test_bot_timezone_config():
    base = {
        "BOT_TOKEN": TOKEN,
        "BOT_USERNAME": "my_santa_bot",
        "WEBHOOK_HOST": "https://x.test",
    }
    assert load_settings(base).timezone_name == "Europe/Moscow"
    settings = load_settings({**base, "BOT_TIMEZONE": "Asia/Yekaterinburg"})
    assert settings.timezone_name == "Asia/Yekaterinburg"
    with pytest.raises(ConfigError, match="BOT_TIMEZONE"):
        load_settings({**base, "BOT_TIMEZONE": "Mars/Olympus"})


@pytest.mark.parametrize(
    "env, message_part",
    [
        ({"BOT_USERNAME": "my_santa_bot", "WEBHOOK_HOST": "https://x.test"}, "BOT_TOKEN"),
        ({"BOT_TOKEN": TOKEN, "BOT_USERNAME": "my_santa_bot"}, "WEBHOOK_HOST"),
        ({"BOT_TOKEN": TOKEN, "BOT_USERNAME": "ab", "WEBHOOK_HOST": "https://x.test"}, "BOT_USERNAME"),
        (
            {
                "BOT_TOKEN": TOKEN,
                "BOT_USERNAME": "my_santa_bot",
                "WEBHOOK_HOST": "https://x.test",
                "WEBHOOK_SECRET": "bad secret!",
            },
            "WEBHOOK_SECRET",
        ),
    ],
)
def test_invalid_config(env, message_part):
    with pytest.raises(ConfigError, match=message_part):
        load_settings(env)


def make_app(settings=None):
    settings = settings or make_settings()
    queued = []
    app = create_app(queued.append, settings, db_engine=engine)
    app.logger.setLevel(logging.CRITICAL)
    app.testing = True
    return app, queued, settings


def test_webhook_requires_secret_and_enqueues_update():
    app, queued, settings = make_app()
    client = app.test_client()
    payload = {"update_id": 42, "message": {"message_id": 1}}

    assert client.post("/webhook", json=payload).status_code == 403
    assert (
        client.post(
            "/webhook", json=payload, headers={SECRET_HEADER: "wrong"}
        ).status_code
        == 403
    )
    assert queued == []

    response = client.post(
        "/webhook", json=payload, headers={SECRET_HEADER: settings.webhook_secret}
    )
    assert response.status_code == 200
    assert response.get_json() == {"ok": True}
    assert queued == [payload]


def test_webhook_rejects_malformed_json():
    app, queued, settings = make_app()
    client = app.test_client()
    headers = {SECRET_HEADER: settings.webhook_secret}

    assert client.post("/webhook", json={"hello": "world"}, headers=headers).status_code == 400
    assert (
        client.post("/webhook", json={"update_id": "abc"}, headers=headers).status_code
        == 400
    )
    assert client.post("/webhook", data="not json", headers=headers).status_code == 400
    assert queued == []


def test_public_endpoints_do_not_leak_secrets_and_old_admin_routes_removed():
    app, queued, settings = make_app()
    client = app.test_client()

    for path in ("/", "/healthz", "/version"):
        response = client.get(path)
        assert response.status_code == 200, path
        body = response.get_data(as_text=True)
        assert settings.bot_token not in body
        assert settings.webhook_secret not in body
        assert "/webhook" not in body

    assert client.get("/").get_json()["version"] == APP_VERSION
    assert client.get("/healthz").get_json() == {"status": "ok"}

    for old_path in (
        "/set_webhook",
        "/delete_webhook",
        "/status",
        "/dump_games",
        "/dump_games?admin_id=1",
    ):
        assert client.get(old_path).status_code == 404, old_path
    assert client.get("/webhook").status_code == 405


def test_healthz_returns_503_when_database_is_down():
    class BrokenEngine:
        def connect(self):
            raise RuntimeError("database is down")

    app = create_app(lambda data: None, make_settings(), db_engine=BrokenEngine())
    app.logger.setLevel(logging.CRITICAL)
    response = app.test_client().get("/healthz")
    assert response.status_code == 503
    assert response.get_json() == {"status": "unavailable"}


def test_database_url_uses_installed_psycopg2_driver():
    assert (
        normalize_database_url("postgres://u:p@host:5432/db")
        == "postgresql+psycopg2://u:p@host:5432/db"
    )
    assert (
        normalize_database_url("postgresql://u:p@host:5432/db")
        == "postgresql+psycopg2://u:p@host:5432/db"
    )
    custom = "postgresql+psycopg2://u:p@host/db"
    assert normalize_database_url(custom) == custom
    assert normalize_database_url("sqlite://") == "sqlite://"

    # Движок создаётся без подключения к серверу, но проверяет наличие DBAPI.
    pg_engine = create_engine(normalize_database_url("postgresql://u:p@localhost/db"))
    assert pg_engine.dialect.driver == "psycopg2"


def test_webhook_returns_503_if_queue_is_unavailable():
    def broken_enqueue(data):
        raise RuntimeError("queue is broken")

    app = create_app(broken_enqueue, make_settings(), db_engine=engine)
    app.logger.setLevel(logging.CRITICAL)
    response = app.test_client().post(
        "/webhook",
        json={"update_id": 1},
        headers={SECRET_HEADER: make_settings().webhook_secret},
    )
    assert response.status_code == 503
