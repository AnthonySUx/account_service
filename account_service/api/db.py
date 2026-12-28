"""Configure the database engines and transaction boundaries."""

import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from dotenv import load_dotenv
from sqlalchemy import create_engine, event, select
from sqlalchemy.engine import Engine, URL, make_url
from sqlalchemy.exc import ArgumentError, NoSuchModuleError
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def load_local_env() -> None:
    load_dotenv(PROJECT_ROOT / ".env")


def require_database_url() -> str:
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        raise RuntimeError("DATABASE_URL is required.")
    return url


def database_engine(url: str | URL) -> Engine:
    try:
        target = make_url(url)
        backend = target.get_backend_name()
        options = {}
        if backend == "mysql":
            options["isolation_level"] = "READ COMMITTED"
        elif backend == "sqlite":
            options["connect_args"] = {"timeout": 30}
            if target.database in (None, "", ":memory:"):
                options["poolclass"] = StaticPool
                options["connect_args"]["check_same_thread"] = False
        else:
            raise RuntimeError("DATABASE_URL must use SQLite or MySQL.")
        engine = create_engine(target, pool_pre_ping=True, hide_parameters=True, **options)
    except (ArgumentError, NoSuchModuleError, ImportError, ValueError):
        raise RuntimeError("DATABASE_URL could not configure a database driver.") from None
    event.listen(engine, "connect", _set_mysql_utc if backend == "mysql" else _enable_sqlite_foreign_keys)
    return engine


def _configure_connection(connection, statement: str) -> None:
    cursor = connection.cursor()
    try:
        cursor.execute(statement)
    finally:
        cursor.close()


def _set_mysql_utc(connection, _record) -> None:
    _configure_connection(connection, "SET time_zone = '+00:00'")


def _enable_sqlite_foreign_keys(connection, _record) -> None:
    _configure_connection(connection, "PRAGMA foreign_keys=ON")


@contextmanager
def transaction(engine: Engine, *, write: bool = False) -> Iterator[Session]:
    with Session(engine, autoflush=False, expire_on_commit=False) as db, db.begin():
        if engine.dialect.name == "sqlite":
            # Reserve the SQLite writer before reads because SQLite has no row locks.
            db.connection().exec_driver_sql("BEGIN IMMEDIATE" if write else "BEGIN")
        yield db



def matching_ids(db, model, *criteria, limit=None):
    return list(db.scalars(select(model.id).where(*criteria).order_by(model.id).limit(limit)))


def lock_rows(db, model, ids):
    # Secondary indexes may locate candidates, but locking reads use the primary key.
    for row_id in ids:
        row = db.get(model, row_id, with_for_update=True, populate_existing=True)
        if row is not None:
            yield row
