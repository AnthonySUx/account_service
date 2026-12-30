"""Deployment settings reject malformed or conflicting values without exposing them."""

import pytest

from account_service.api.config import Settings
from account_service.api.email_delivery import EmailDelivery

SERVICE_ID = "9d35f830-51c9-4e5c-9e86-9de079d6bb3f"
AUTH_SECRET = "auth" * 10
STOCK_KEY = "stock" * 8
OLD_STOCK_KEY = "previous" * 5
PET_KEY = "pet" * 14
STOCK_NOTIFY_KEY = "stock-notify" * 4
PET_NOTIFY_KEY = "pet-notify" * 4


def base_env():
    return {
        "DATABASE_URL": "sqlite:///test-config.sqlite3",
        "SERVICE_ID": SERVICE_ID,
        "AUTH_SECRET": AUTH_SECRET,
        "STOCK_MANAGER_SERVICE_KEYS": STOCK_KEY,
        "EMAIL_DELIVERY": "disabled",
    }


def test_defaults_and_environment(monkeypatch):
    variables = base_env()
    for name, value in variables.items():
        monkeypatch.setenv(name, value)
    for name in (
        "API_DOCS_ENABLED", "TRUSTED_PROXY_IP_HEADER", "AUTH_CLIENT_ITERATIONS",
        "STOCK_MANAGER_NOTIFY_URL", "STOCK_MANAGER_NOTIFY_KEY", "PET_MANAGER_NOTIFY_URL",
        "PET_MANAGER_NOTIFY_KEY", "PET_MANAGER_SERVICE_KEYS",
    ):
        monkeypatch.delenv(name, raising=False)
    settings = Settings.from_env()
    assert settings.service_id == SERVICE_ID
    assert settings.client_iterations == 600_000
    assert settings.service_keys == {"stock_manager": (STOCK_KEY.encode(),)}
    assert settings.notifications == {}
    assert settings.email_delivery.mode == "disabled"
    assert settings.trusted_proxy_ip_header is None
    assert settings.docs_enabled is False


def test_key_rotation_and_notifications():
    env = {
        **base_env(),
        "DATABASE_URL": "mysql+pymysql://dbuser:dbpass@127.0.0.1/test",
        "AUTH_SECRET": "密" * 11,
        "AUTH_CLIENT_ITERATIONS": "600001",
        "STOCK_MANAGER_SERVICE_KEYS": f" {STOCK_KEY}, {OLD_STOCK_KEY} ",
        "PET_MANAGER_SERVICE_KEYS": PET_KEY,
        "STOCK_MANAGER_NOTIFY_URL": " https://stock.example.test/service/ ",
        "STOCK_MANAGER_NOTIFY_KEY": STOCK_NOTIFY_KEY,
        "PET_MANAGER_NOTIFY_URL": "http://[::1]:8001/",
        "PET_MANAGER_NOTIFY_KEY": PET_NOTIFY_KEY,
        "TRUSTED_PROXY_IP_HEADER": " X-Real-IP ",
        "API_DOCS_ENABLED": "TRUE",
        "EMAIL_DELIVERY": "log",
    }
    settings = Settings.from_env(env)
    assert settings.auth_secret == env["AUTH_SECRET"].encode()
    assert settings.client_iterations == 600_001
    assert settings.service_keys == {
        "stock_manager": (STOCK_KEY.encode(), OLD_STOCK_KEY.encode()),
        "pet_manager": (PET_KEY.encode(),),
    }
    assert settings.notifications == {
        "stock_manager": ("https://stock.example.test/service", STOCK_NOTIFY_KEY),
        "pet_manager": ("http://[::1]:8001", PET_NOTIFY_KEY),
    }
    assert settings.trusted_proxy_ip_header == "X-Real-IP"
    assert settings.email_delivery.mode == "log"
    assert settings.docs_enabled
    for secret in (*env.values(), "dbpass"):
        if len(secret) > 20 and secret != SERVICE_ID:
            assert secret not in repr(settings)
    with pytest.raises(TypeError):
        settings.service_keys["stock_manager"] = ()
    with pytest.raises(TypeError):
        settings.notifications["stock_manager"] = ()


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"DATABASE_URL": ""}, "DATABASE_URL"),
        ({"DATABASE_URL": "not-a-valid-url"}, "DATABASE_URL"),
        ({"DATABASE_URL": "postgresql://private@localhost/other"}, "DATABASE_URL"),
        ({"DATABASE_URL": "mysql+pymysql://user:secret@localhost"}, "DATABASE_URL"),
        ({"DATABASE_URL": "mysql+pymysql://user:secret@localhost:private/db"}, "DATABASE_URL"),
        ({"SERVICE_ID": ""}, "SERVICE_ID"),
        ({"SERVICE_ID": "not-a-uuid"}, "SERVICE_ID"),
        ({"AUTH_SECRET": ""}, "AUTH_SECRET"),
        ({"AUTH_SECRET": "X" * 31}, "AUTH_SECRET"),
        ({"AUTH_SECRET": "\udcff" * 32}, "AUTH_SECRET"),
        ({"AUTH_CLIENT_ITERATIONS": "599999"}, "AUTH_CLIENT_ITERATIONS"),
        ({"AUTH_CLIENT_ITERATIONS": "2147483648"}, "AUTH_CLIENT_ITERATIONS"),
        ({"AUTH_CLIENT_ITERATIONS": "secret-iterations"}, "AUTH_CLIENT_ITERATIONS"),
        ({"STOCK_MANAGER_SERVICE_KEYS": " "}, "at least one app"),
        ({"STOCK_MANAGER_SERVICE_KEYS": f"{STOCK_KEY},"}, "STOCK_MANAGER_SERVICE_KEYS"),
        ({"STOCK_MANAGER_SERVICE_KEYS": "Y" * 31}, "STOCK_MANAGER_SERVICE_KEYS"),
        ({"STOCK_MANAGER_SERVICE_KEYS": "Y" * 31 + "\nZ"}, "Bearer header"),
        ({"STOCK_MANAGER_SERVICE_KEYS": f"{STOCK_KEY},{OLD_STOCK_KEY},{PET_KEY}"}, "one or two keys"),
        ({"STOCK_MANAGER_SERVICE_KEYS": f"{STOCK_KEY},{STOCK_KEY}"}, "distinct"),
        ({"PET_MANAGER_SERVICE_KEYS": STOCK_KEY}, "distinct"),
        ({"PET_MANAGER_SERVICE_KEYS": AUTH_SECRET}, "distinct"),
        ({"STOCK_MANAGER_NOTIFY_URL": "http://127.0.0.1"}, "must be set together"),
        ({"PET_MANAGER_NOTIFY_KEY": PET_NOTIFY_KEY}, "must be set together"),
        (
            {"PET_MANAGER_NOTIFY_URL": "https://private.example.test", "PET_MANAGER_NOTIFY_KEY": "Z" * 31},
            "PET_MANAGER_NOTIFY_KEY",
        ),
        (
            {"PET_MANAGER_NOTIFY_URL": "https://private.example.test", "PET_MANAGER_NOTIFY_KEY": STOCK_KEY},
            "distinct",
        ),
        (
            {"PET_MANAGER_NOTIFY_URL": "https://private.example.test", "PET_MANAGER_NOTIFY_KEY": AUTH_SECRET},
            "distinct",
        ),
        (
            {
                "STOCK_MANAGER_NOTIFY_URL": "https://private.example.test",
                "PET_MANAGER_NOTIFY_URL": "https://private.example.test",
                "STOCK_MANAGER_NOTIFY_KEY": STOCK_NOTIFY_KEY,
                "PET_MANAGER_NOTIFY_KEY": STOCK_NOTIFY_KEY,
            },
            "distinct",
        ),
        ({"API_DOCS_ENABLED": "secret-bool"}, "API_DOCS_ENABLED"),
        ({"TRUSTED_PROXY_IP_HEADER": "invalid header private"}, "TRUSTED_PROXY_IP_HEADER"),
        ({"EMAIL_DELIVERY": ""}, "EMAIL_DELIVERY"),
        ({"EMAIL_DELIVERY": "unsupported-private"}, "EMAIL_DELIVERY"),
    ],
)
def test_invalid_settings_redact_values(changes, message):
    with pytest.raises(RuntimeError, match=message) as error:
        Settings.from_env({**base_env(), **changes})
    for value in (*changes.values(), AUTH_SECRET, STOCK_KEY):
        if value.strip():
            assert value not in str(error.value)


@pytest.mark.parametrize("url", [
    "ftp://private.example.test",
    "https:///missing-host",
    "https://private@example.test",
    "https://private:private@example.test",
    "https://example.test/?private",
    "https://example.test/#private",
    "https://private example.test",
    "https://private.example.test/\x01",
    "https://private.example.test:65536",
    "https://private.example.test:0",
    "http://[private",
    "https://private.example.test\n/invalid",
])
def test_notification_urls_reject_credentials_and_unsafe_shapes(url):
    with pytest.raises(RuntimeError, match="PET_MANAGER_NOTIFY_URL") as error:
        Settings.from_env({**base_env(), "PET_MANAGER_NOTIFY_URL": url, "PET_MANAGER_NOTIFY_KEY": PET_NOTIFY_KEY})
    assert url not in str(error.value)


def test_smtp_configuration():
    env = {**base_env(), "EMAIL_DELIVERY": "smtp", "EMAIL_FROM": "sender@example.test", "SMTP_HOST": "mail.example.test"}
    settings = Settings.from_env(env)
    assert str(settings.email_delivery.sender) == "sender@example.test"
    assert settings.email_delivery.port == 587
    assert settings.email_delivery.starttls
    assert settings.email_delivery.user == ""
    assert settings.email_delivery.password == ""
    assert "mail.example.test" not in repr(settings)
    assert "sender@example.test" not in repr(settings)


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"EMAIL_FROM": ""}, "EMAIL_FROM"),
        ({"EMAIL_FROM": "<private@example.test>"}, "EMAIL_FROM"),
        ({"SMTP_HOST": ""}, "SMTP_HOST"),
        ({"SMTP_HOST": "private value"}, "SMTP_HOST"),
        ({"SMTP_PORT": "private-port"}, "SMTP_PORT"),
        ({"SMTP_PORT": "65536"}, "SMTP_PORT"),
        ({"SMTP_USER": "private-user"}, "SMTP_USER"),
        ({"SMTP_PASSWORD": "private-password"}, "SMTP_PASSWORD"),
        ({"SMTP_STARTTLS": "private-tls"}, "SMTP_STARTTLS"),
    ],
)
def test_invalid_smtp_redacts_values(changes, message):
    env = {"EMAIL_DELIVERY": "smtp", "EMAIL_FROM": "sender@example.test", "SMTP_HOST": "mail.example.test"}
    with pytest.raises(RuntimeError, match=message) as error:
        EmailDelivery.from_env({**env, **changes})
    for value in changes.values():
        if value:
            assert value not in str(error.value)


def test_email_delivery_has_no_default(monkeypatch):
    monkeypatch.delenv("EMAIL_DELIVERY", raising=False)
    with pytest.raises(RuntimeError, match="EMAIL_DELIVERY"):
        EmailDelivery.from_env()
