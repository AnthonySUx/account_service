"""Verify the ASGI boundary against the published account service contract."""

import asyncio
import json
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, select
from sqlalchemy.exc import SQLAlchemyError

from account_service.api import main
from account_service.api.config import Settings
from account_service.api.db import transaction
from account_service.api.limits import AccountLimits
from account_service.api.models import Account, AccountEvent, EmailCode, Grant
from conftest import ENV, SPEC, VALIDATOR

_ACCOUNT_ID = str(uuid4())
_CODE = "123456"
_AUTH_KEY = "A" * 43
_SALT = "A" * 22
_CLIENT = "stock_manager"
_EMAIL = "boundary@example.com"
_AUTH = {"account_id": _ACCOUNT_ID, "auth_key": _AUTH_KEY}
_LOGIN = {
    "email": _EMAIL,
    "auth_key": _AUTH_KEY,
    "locale": "en",
    "client_id": _CLIENT,
    "challenge": _AUTH_KEY,
}
_BODIES = {
    "/v1/prelogin": {"email": _EMAIL},
    "/v1/email-codes": {"email": _EMAIL, "locale": "en", "purpose": "register"},
    "/v1/register": _LOGIN
    | {"email_code": _CODE, "salt": _SALT, "display_name": "Boundary"},
    "/v1/login": _LOGIN,
    "/v1/password-reset": {
        "email": _EMAIL,
        "auth_key": _AUTH_KEY,
        "email_code": _CODE,
        "client_id": _CLIENT,
        "challenge": _AUTH_KEY,
        "salt": _SALT,
    },
    "/v1/account/password": _AUTH
    | {
        "current_auth_key": _AUTH_KEY,
        "challenge": _AUTH_KEY,
        "client_id": _CLIENT,
        "salt": _SALT,
    },
    "/v1/account/email": _AUTH | {"new_email": _EMAIL},
    "/v1/account/email/confirm": {"change_id": str(uuid4()), "email_code": _CODE},
    "/v1/account/sign-out-everywhere": _AUTH,
    "/v1/account/delete": _AUTH,
    "/v1/confirmations": _AUTH
    | {
        "client_id": _CLIENT,
        "action": "space.remove_member",
        "resource": {"space_id": 1, "member_id": 2},
    },
    "/internal/v1/grants/redeem": {
        "kind": "login",
        "code": _AUTH_KEY,
        "verifier": _AUTH_KEY,
        "redemption_id": str(uuid4()),
    },
    "/internal/v1/accounts/status": {"account_ids": [_ACCOUNT_ID]},
}
_OPERATIONS = [
    (method, path) for path, methods in SPEC["paths"].items() for method in methods
]


def test_exposed_application_routes_match_contract(app):
    documented = {
        (method, path)
        for path, methods in app.openapi()["paths"].items()
        for method in methods
    }
    assert documented == set(_OPERATIONS)
    assert set(_BODIES) == {path for method, path in _OPERATIONS if method == "post"}


@pytest.mark.parametrize(
    "path", [path for method, path in _OPERATIONS if method == "post"]
)
def test_every_body_operation_rejects_oversize_request(client, path):
    result = client.post(path, content=b"x" * (main.MAX_BODY_BYTES + 1))
    assert result.status_code == 413
    assert result.json()["code"] == "request_too_large"
    assert result.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("path", list(_BODIES))
def test_every_body_operation_has_sanitized_validation_error(client, path):
    headers = None
    if path.startswith("/internal/"):
        key = client.app.state.settings.service_keys[_CLIENT][0]
        headers = {"Authorization": b"Bearer " + key}
    result = client.post(path, json={}, headers=headers)
    assert result.status_code == 422
    assert result.json() == {"code": "validation_error", "params": {}, "detail": "Invalid request"}


@pytest.mark.parametrize("method,path", _OPERATIONS)
def test_every_operation_has_sanitized_internal_error(
    mail_client, database, monkeypatch, caplog, method, path
):
    private_marker = "test-only-operation-error-value"

    def fail(*_args):
        raise RuntimeError(private_marker)

    if path == "/v1/config":
        broken = type("BrokenSettings", (), {"service_id": property(fail)})()
        monkeypatch.setattr(mail_client.app.state, "settings", broken)
    else:
        event.listen(database, "before_cursor_execute", fail)
    try:
        headers = None
        if path.startswith("/internal/"):
            key = mail_client.app.state.settings.service_keys[_CLIENT][0]
            headers = [(b"authorization", b"Bearer " + key)]
        result = mail_client.request(
            method, path, json=_BODIES.get(path), headers=headers
        )
    finally:
        if path != "/v1/config":
            event.remove(database, "before_cursor_execute", fail)
    assert result.status_code == 500
    assert result.json() == {
        "code": "internal_error",
        "params": {},
        "detail": "Internal server error",
    }
    assert private_marker not in result.text + caplog.text


@pytest.mark.parametrize("with_length", [False, True])
def test_request_size_limit_does_not_drain_the_body(with_length):
    async def downstream(*_args):
        pytest.fail("An oversized body must not reach the endpoint")

    chunks = iter((b"x" * main.MAX_BODY_BYTES, b"!", b"must remain unread"))
    reads = 0
    sent = []

    async def receive():
        nonlocal reads
        reads += 1
        return {"type": "http.request", "body": next(chunks), "more_body": True}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "path": "/v1/prelogin", "method": "POST", "headers": []}
    if with_length:
        scope["headers"] = [
            (b"content-length", str(main.MAX_BODY_BYTES + 1).encode("ascii"))
        ]
    asyncio.run(main.RequestBoundary(downstream)(scope, receive, send))
    assert reads == (0 if with_length else 2)
    assert sent[0]["status"] == 413
    assert (b"cache-control", b"no-store") in sent[0]["headers"]
    schema = SPEC["paths"]["/v1/prelogin"]["post"]["responses"]["413"]["content"][
        "application/json"
    ]["schema"]
    VALIDATOR.evolve(schema=schema).validate(json.loads(sent[1]["body"]))


def test_exactly_64_kib_is_accepted(client):
    body = json.dumps({"email": _EMAIL}).encode("ascii")
    body += b" " * (main.MAX_BODY_BYTES - len(body))
    result = client.post(
        "/v1/prelogin", content=body, headers={"content-type": "application/json"}
    )
    assert result.status_code == 200


def test_malformed_json_and_unknown_fields_do_not_echo_input(client, caplog):
    raw_secret = "test-only-invalid-request-value"
    invalid_json = client.post(
        "/v1/prelogin",
        content=f'{{"email":"{raw_secret}"',
        headers={"content-type": "application/json"},
    )
    extra_field = client.post(
        "/v1/prelogin", json={"email": _EMAIL, raw_secret: _AUTH_KEY}
    )
    for result in (invalid_json, extra_field):
        assert result.status_code == 422
        assert result.json() == {
            "code": "validation_error",
            "params": {},
            "detail": "Invalid request",
        }
        assert raw_secret not in result.text
        assert _AUTH_KEY not in result.text
    assert raw_secret not in caplog.text
    assert _AUTH_KEY not in caplog.text


def test_docs_toggle_and_other_http_errors_are_not_cacheable(app_factory, client):
    for path in ("/docs", "/openapi.json", "/redoc", "/health/"):
        result = client.get(path)
        assert result.status_code == 404
        assert result.headers["cache-control"] == "no-store"
    wrong_method = client.get("/v1/register")
    assert wrong_method.status_code == 405
    assert wrong_method.headers["allow"] == "POST"
    assert wrong_method.headers["cache-control"] == "no-store"

    with TestClient(app_factory(API_DOCS_ENABLED="true")) as docs_client:
        docs = docs_client.get("/docs")
        spec = docs_client.get("/openapi.json")
        assert docs.status_code == spec.status_code == 200
        assert spec.json() == SPEC
        assert (
            docs.headers["cache-control"] == spec.headers["cache-control"] == "no-store"
        )


def test_startup_rejects_database_without_current_migration(database):
    settings = Settings.from_env(
        ENV | {"DATABASE_URL": database.url.render_as_string(hide_password=False)}
    )
    app = main.create_app(engine=database, settings=settings)
    with pytest.raises(RuntimeError, match="out of date"), TestClient(app):
        pytest.fail("An unmigrated database must not serve requests")


def test_startup_sanitizes_database_inspection_errors(app_factory, monkeypatch):
    marker = "test-only-database-inspection-value"

    def fail(_engine):
        raise SQLAlchemyError(marker)

    monkeypatch.setattr(main, "check_schema_current", fail)
    with pytest.raises(
        RuntimeError, match="Could not check the database schema"
    ) as error:
        with TestClient(app_factory()):
            pytest.fail("A startup inspection failure must prevent serving requests")
    assert marker not in str(error.value)


def _seed_cleanup(database, clock):
    now = clock.now()
    account_id = str(uuid4())
    with transaction(database, write=True) as session:
        session.add(
            Account(id=account_id, state="deleted", created_at=now, deleted_at=now)
        )
        session.flush()
        for suffix, expires_at, created_at in (
            ("a", now, now - timedelta(days=90, seconds=1)),
            ("b", now + timedelta(seconds=1), now - timedelta(days=90)),
        ):
            session.add_all(
                [
                    EmailCode(
                        id=str(uuid4()),
                        email=_EMAIL,
                        purpose="register",
                        code_hash=suffix * 64,
                        expires_at=expires_at,
                    ),
                    Grant(
                        id=str(uuid4()),
                        kind="login",
                        account_id=account_id,
                        client_id=_CLIENT,
                        code_hash=suffix * 64,
                        session_version=1,
                        challenge=_AUTH_KEY,
                        expires_at=expires_at,
                    ),
                    AccountEvent(
                        account_id=account_id, action=suffix, created_at=created_at
                    ),
                ]
            )


def _remaining(database):
    with transaction(database) as session:
        return [
            set(session.scalars(select(EmailCode.code_hash))),
            set(session.scalars(select(Grant.code_hash))),
            set(session.scalars(select(AccountEvent.action))),
        ]


def test_startup_prunes_expired_data_using_current_time(app, migrated_database, clock):
    _seed_cleanup(migrated_database, clock)
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        assert _remaining(migrated_database) == [{"b" * 64}, {"b" * 64}, {"b"}]


def test_cleanup_write_failure_rolls_back_without_preventing_startup(
    app, migrated_database, clock, caplog
):
    _seed_cleanup(migrated_database, clock)
    with transaction(migrated_database, write=True) as session:
        account_id = session.scalar(select(Account.id))
        session.add_all(
            Grant(
                id=f"00000000-0000-0000-0000-{index:012d}",
                kind="login",
                account_id=account_id,
                client_id=_CLIENT,
                code_hash=f"{index:064x}",
                session_version=1,
                challenge=_AUTH_KEY,
                expires_at=clock.now(),
            )
            for index in range(500)
        )
    marker = "test-only-cleanup-error-value"
    batches = []

    def fail_first_batch(_connection, cursor, statement, _params, _context, _executemany):
        if statement.startswith("DELETE FROM grants"):
            batches.append(cursor.rowcount)
            if len(batches) == 1:
                raise RuntimeError(marker)

    event.listen(migrated_database, "after_cursor_execute", fail_first_batch)
    try:
        with TestClient(app) as client:
            assert client.get("/health").status_code == 200
    finally:
        event.remove(migrated_database, "after_cursor_execute", fail_first_batch)
    assert batches == [500, 1]
    remaining_email_codes, remaining_grants, remaining_events = _remaining(migrated_database)
    assert remaining_email_codes == {"b" * 64}
    assert remaining_grants == {"b" * 64, *(f"{index:064x}" for index in range(500))}
    assert remaining_events == {"b"}
    assert "Account data cleanup failed" in caplog.text
    assert marker not in caplog.text


def test_periodic_cleanup_runs_after_hour_without_waiting(
    migrated_database, clock, monkeypatch
):
    _seed_cleanup(migrated_database, clock)
    stop = asyncio.Event()
    limits = AccountLimits(clock.monotonic)
    limits.charge(("test_group", "test_subject", 900, 1), code="login_locked")

    async def elapse(waiting, *, timeout):
        waiting.close()
        assert timeout == 3600
        clock.advance(timeout)
        raise TimeoutError

    async def clean(task, engine, now):
        task(engine, now)
        stop.set()

    monkeypatch.setattr(main, "asyncio", SimpleNamespace(wait_for=elapse))
    monkeypatch.setattr(main, "run_in_threadpool", clean)
    asyncio.run(main._periodic_cleanup(migrated_database, clock.now, stop, limits))
    assert _remaining(migrated_database) == [set(), set(), set()]
    assert not limits._windows
