import os
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import yaml
from alembic import command
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator
from sqlalchemy import inspect, select
from sqlalchemy.engine import make_url

from account_service.api import db, main
from account_service.api.config import Settings
from account_service.api.limits import AccountLimits
from account_service.api.models import Base
from account_service.api.schema_version import alembic_config

SPEC = yaml.safe_load(
    (Path(__file__).resolve().parents[1] / "docs/api/account-service.yaml").read_text(encoding="utf-8")
)
VALIDATOR = Draft202012Validator(SPEC, format_checker=Draft202012Validator.FORMAT_CHECKER)
ENV = {
    "SERVICE_ID": "baea6f26-79c0-42d3-8409-b0e53cdc2b63",
    "AUTH_SECRET": "disposable-test-authentication-secret",
    "STOCK_MANAGER_SERVICE_KEYS": "disposable-test-stock-key-00000000,disposable-test-stock-replacement-key",
    "PET_MANAGER_SERVICE_KEYS": "disposable-test-pet-key-0000000000",
    "EMAIL_DELIVERY": "disabled",
    "TRUSTED_PROXY_IP_HEADER": "x-test-client-ip",
}


class ContractClient(TestClient):
    def request(self, method, url, *args, **kwargs):
        response = super().request(method, url, *args, **kwargs)
        operation = SPEC["paths"].get(response.request.url.path, {}).get(method.lower())
        if operation is None:
            return response
        name = f"{method.upper()} {response.request.url.path} ({response.status_code})"
        assert response.headers["Cache-Control"] == "no-store", name
        definition = operation["responses"].get(str(response.status_code))
        assert definition is not None, name
        if "content" in definition:
            schema = definition["content"]["application/json"]["schema"]
            VALIDATOR.evolve(schema=schema).validate(response.json())
        else:
            assert not response.content, name
        if response.status_code == 429:
            header = response.headers["Retry-After"]
            assert int(header) == response.json()["params"]["retry_after"] > 0, name
        return response


class Clock:
    def __init__(self):
        self.elapsed = 0
        self.start = datetime(2026, 1, 12, 8)

    def now(self):
        return self.start + timedelta(seconds=self.elapsed)

    def monotonic(self):
        return self.elapsed

    def advance(self, seconds):
        self.elapsed += seconds


class RecordingDelivery:
    def __init__(self, _settings):
        self.emails = []
        self.notifications = []

    async def start(self):
        pass

    async def close(self):
        pass

    def enqueue_email(self, email):
        self.emails.append(email)

    def enqueue_notification(self, account_id):
        self.notifications.append(account_id)


@pytest.fixture(autouse=True)
def isolate_environment(monkeypatch):
    monkeypatch.setattr(db, "load_dotenv", lambda *args: False)


def pytest_sessionstart():
    raw = os.environ.get("TEST_DATABASE_URL")
    if not raw:
        return
    url = make_url(raw)
    if (
        url.drivername != "mysql+pymysql" or url.host not in ("127.0.0.1", "::1", "localhost")
        or not (url.database or "").endswith("_test") or url.port in (3307, 3308, 3309)
    ):
        pytest.exit("TEST_DATABASE_URL must use a disposable local MySQL *_test database on a test port.", 4)
    engine = db.database_engine(url)
    try:
        with engine.connect() as connection:
            names = set(inspect(connection).get_table_names())
            for table in Base.metadata.tables.values():
                if table.name in names and connection.scalar(select(1).select_from(table).limit(1)):
                    pytest.exit("TEST_DATABASE_URL contains data. Use a disposable database.", 4)
    finally:
        engine.dispose()


@pytest.fixture
def database(tmp_path):
    url = os.environ.get("TEST_DATABASE_URL", f"sqlite:///{tmp_path / 'account.sqlite3'}")
    engine = db.database_engine(url)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def migrate(database):
    def run(operation, target):
        config = alembic_config()
        with database.begin() as connection:
            config.attributes["connection"] = connection
            operation(config, target)

    yield run
    run(command.downgrade, "base")


@pytest.fixture
def migrated_database(database, migrate):
    migrate(command.upgrade, "head")
    return database


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def app_factory(migrated_database, clock, monkeypatch):
    monkeypatch.setattr(main, "Delivery", RecordingDelivery)

    def create(**overrides):
        env = {**ENV, "DATABASE_URL": migrated_database.url.render_as_string(hide_password=False), **overrides}
        return main.create_app(
            engine=migrated_database, settings=Settings.from_env(env),
            now=clock.now, limits=AccountLimits(clock.monotonic),
        )

    return create


@pytest.fixture
def app(app_factory):
    return app_factory()


@pytest.fixture
def client(app):
    with ContractClient(app, raise_server_exceptions=False, client=("127.0.0.1", 50000)) as connected:
        yield connected


@pytest.fixture
def mail_app(app_factory):
    return app_factory(EMAIL_DELIVERY="log")


@pytest.fixture
def mail_client(mail_app):
    with ContractClient(mail_app, raise_server_exceptions=False, client=("127.0.0.1", 50000)) as connected:
        yield connected
