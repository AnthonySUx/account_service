from datetime import datetime
from io import StringIO
from uuid import uuid4

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import inspect, select, text
from sqlalchemy.exc import DBAPIError

from account_service.api.db import database_engine, require_database_url, transaction
from account_service.api.models import Account, AccountEvent, Base
from account_service.api.schema_version import alembic_config, check_schema_current

EXPECTED_TABLES = set(Base.metadata.tables) | {"alembic_version"}
NOW = datetime(2026, 1, 1, 0, 0, 0, 123456)


def test_migration_round_trip(database, migrate):
    script = ScriptDirectory.from_config(alembic_config())
    assert len(script.get_heads()) == 1
    migrate(command.downgrade, "base")
    assert set(inspect(database).get_table_names()) <= {"alembic_version"}
    with pytest.raises(RuntimeError, match="out of date"):
        check_schema_current(database)

    migrate(command.upgrade, "head")
    check_schema_current(database)
    assert set(inspect(database).get_table_names()) == EXPECTED_TABLES

    account_id = str(uuid4())
    with transaction(database, write=True) as db:
        db.add(Account(id=account_id, state="deleted", created_at=NOW, deleted_at=NOW))
    migrate(command.upgrade, "head")
    with database.connect() as connection:
        context = MigrationContext.configure(connection, opts={"compare_server_default": True})
        assert compare_metadata(context, Base.metadata) == []
        assert context.get_current_heads() == (script.get_current_head(),)
        table = Account.__table__
        assert connection.execute(select(table.c.id, table.c.created_at)).one() == (account_id, NOW)

    migrate(command.downgrade, "base")
    with database.connect() as connection:
        assert set(inspect(connection).get_table_names()) == {"alembic_version"}
        assert MigrationContext.configure(connection).get_current_heads() == ()


def test_offline_sql(monkeypatch):
    config = alembic_config()
    config.output_buffer = StringIO()
    monkeypatch.setenv("DATABASE_URL", "sqlite://")
    command.upgrade(config, "head", sql=True)
    sql = config.output_buffer.getvalue()
    for table in EXPECTED_TABLES:
        assert f"CREATE TABLE {table} " in sql


def test_online_migration_uses_explicit_url(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'migration.db'}"
    monkeypatch.setenv("DATABASE_URL", url)
    command.upgrade(alembic_config(), "head")
    engine = database_engine(url)
    try:
        check_schema_current(engine)
        assert set(inspect(engine).get_table_names()) == EXPECTED_TABLES
        command.downgrade(alembic_config(), "base")
        assert set(inspect(engine).get_table_names()) == {"alembic_version"}
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "fields",
    [
        {"state": "active"},
        {"state": "deleted", "deleted_at": NOW, "email": "deleted@example.test"},
        {"state": "deleted", "deleted_at": NOW, "session_version": 0},
    ],
)
def test_account_constraints(migrated_database, fields):
    with pytest.raises(DBAPIError), transaction(migrated_database, write=True) as db:
        db.add(Account(id=str(uuid4()), created_at=NOW, **fields))
    with transaction(migrated_database) as db:
        assert db.scalar(select(Account.id)) is None


def test_database_connection_settings(migrated_database):
    with transaction(migrated_database) as db:
        if migrated_database.dialect.name == "mysql":
            assert db.scalar(text("SELECT @@session.transaction_isolation")) == "READ-COMMITTED"
            assert db.scalar(text("SELECT @@session.time_zone")) == "+00:00"
        else:
            assert db.scalar(text("PRAGMA foreign_keys")) == 1

    with pytest.raises(DBAPIError), transaction(migrated_database, write=True) as db:
        db.add(AccountEvent(account_id=str(uuid4()), action="register", created_at=NOW))


def test_database_url_errors_are_sanitized(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(RuntimeError, match="required"):
        require_database_url()

    for url in ("secret-value", "sqlite+unknown:///secret-value.db", "postgresql://secret-value@localhost/db"):
        with pytest.raises(RuntimeError) as error:
            database_engine(url)
        assert "secret-value" not in str(error.value)


def test_sqlite_memory_engine():
    engine = database_engine("sqlite://")
    try:
        with transaction(engine) as db:
            assert db.scalar(text("PRAGMA foreign_keys")) == 1
    finally:
        engine.dispose()
