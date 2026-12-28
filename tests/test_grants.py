"""Exercise grant validity, retry semantics and internal account status."""

import base64
import hashlib
from datetime import datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import event, select

from account_service.api.db import transaction
from account_service.api.models import Grant

_REDEEM = "/internal/v1/grants/redeem"
_STATUS = "/internal/v1/accounts/status"
_STOCK = "stock_manager"
_PET = "pet_manager"
_EMAIL = "example-user@example.com"
_ACTION = "space.remove_member"
_RESOURCE = {"space_id": 1, "member_id": 2}


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


_KEY = _b64(bytes(range(32)))
_VERIFIER = _b64(bytes(reversed(range(32))))
_CHALLENGE = _b64(hashlib.sha256(_VERIFIER.encode("ascii")).digest())


def _request_fields(client_id=_STOCK):
    return {"auth_key": _KEY, "client_id": client_id, "challenge": _CHALLENGE}


def _reg(client, email=_EMAIL):
    result = client.post(
        "/v1/register",
        json={
            "email": email,
            "display_name": "Sample Name",
            "locale": "en",
            "salt": _b64(b"r" * 16),
            **_request_fields(),
        },
    )
    assert result.status_code == 201, result.text
    return result.json()


def _login(client, locale="en"):
    result = client.post(
        "/v1/login", json={"email": _EMAIL, "locale": locale, **_request_fields()}
    )
    assert result.status_code == 201, result.text
    return result.json()


def _confirmation(client, account_id, client_id=_STOCK):
    result = client.post(
        "/v1/confirmations",
        json={
            "account_id": account_id,
            "auth_key": _KEY,
            "client_id": client_id,
            "action": _ACTION,
            "resource": _RESOURCE,
        },
    )
    assert result.status_code == 201, result.text
    return result.json()


def _headers(client, app_id=_STOCK, key_index=0):
    return [
        (
            b"authorization",
            b"Bearer " + client.app.state.settings.service_keys[app_id][key_index],
        )
    ]


def _redemption(code, kind="login", **fields):
    body = {"code": code, "kind": kind, "redemption_id": str(uuid4())}
    if kind == "login":
        body["verifier"] = _VERIFIER
    return body | fields


def _redeem(client, body, app_id=_STOCK):
    return client.post(_REDEEM, json=body, headers=_headers(client, app_id))


def _assert_invalid(response):
    assert response.status_code == 403
    assert response.json() == {
        "code": "grant_invalid",
        "params": {},
        "detail": "Invalid grant",
    }


def _identity(client, email=_EMAIL):
    issued = _reg(client, email)
    result = _redeem(client, _redemption(issued["code"]))
    assert result.status_code == 200, result.text
    return result.json()


def test_login_code_hash_lifetime_and_failed_attempts(client, database, clock):
    issued = _reg(client)
    code = issued["code"]
    expires_at = datetime.fromisoformat(issued["expires_at"].removesuffix("Z"))
    assert expires_at == clock.now() + timedelta(seconds=60)
    with transaction(database) as db:
        grant = db.scalar(select(Grant))
        assert grant.code_hash == hashlib.sha256(code.encode("ascii")).hexdigest()
        assert grant.redemption_id is None
        assert grant.redeemed_at is None
        account_id = grant.account_id

    body = _redemption(code)
    _assert_invalid(_redeem(client, body, _PET))
    _assert_invalid(_redeem(client, _redemption(code, "confirmation")))
    _assert_invalid(_redeem(client, body | {"verifier": _b64(b"w" * 32)}))
    _assert_invalid(_redeem(client, body | {"code": _b64(b"w" * 32)}))

    first = _redeem(client, body)
    assert first.status_code == 200, first.text
    assert first.json() == {
        "service_id": client.app.state.settings.service_id,
        "account_id": account_id,
        "kind": "login",
        "session_version": 1,
        "display_name": "Sample Name",
        "locale": "en",
    }
    _assert_invalid(_redeem(client, _redemption(code)))
    _assert_invalid(_redeem(client, body | {"verifier": _b64(b"w" * 32)}))
    _assert_invalid(_redeem(client, body, _PET))
    with transaction(database) as db:
        grant = db.scalar(select(Grant))
        assert grant.redemption_id == body["redemption_id"]
        assert grant.redeemed_at == clock.now()


def test_password_confirmations_are_bound_to_action_resource_and_app(client, clock):
    account_id = _identity(client)["account_id"]
    issued = _confirmation(client, account_id, _PET)
    code = issued["confirmation"]
    expires_at = datetime.fromisoformat(issued["expires_at"].removesuffix("Z"))
    assert expires_at == clock.now() + timedelta(minutes=5)
    body = _redemption(code, "confirmation")
    _assert_invalid(_redeem(client, body))
    _assert_invalid(_redeem(client, _redemption(code), _PET))
    redeemed = _redeem(client, body, _PET)
    assert redeemed.status_code == 200, redeemed.text
    assert redeemed.json() == {
        "service_id": client.app.state.settings.service_id,
        "kind": "confirmation",
        "account_id": account_id,
        "session_version": 1,
        "action": _ACTION,
        "resource": _RESOURCE,
    }
    retry = _redeem(client, body, _PET)
    assert retry.status_code == 200
    assert retry.json() == redeemed.json()
    _assert_invalid(_redeem(client, _redemption(code, "confirmation"), _PET))


def test_retry_returns_current_locale_after_another_login(client):
    issued = _reg(client)
    body = _redemption(issued["code"])
    first = _redeem(client, body)
    assert first.status_code == 200, first.text
    assert first.json()["locale"] == "en"

    _login(client, "zh-CN")
    retry = _redeem(client, body)
    assert retry.status_code == 200, retry.text
    assert retry.json() == first.json() | {"locale": "zh-CN"}


@pytest.mark.parametrize("kind,lifetime", [("login", 60), ("confirmation", 300)])
def test_expired_grants_cannot_be_used_or_retried(client, clock, kind, lifetime):
    identity = _identity(client)
    grants = []
    for _ in range(2):
        if kind == "login":
            code = _login(client)["code"]
        else:
            code = _confirmation(client, identity["account_id"])["confirmation"]
        grants.append(_redemption(code, kind))
    assert _redeem(client, grants[0]).status_code == 200
    clock.advance(lifetime)
    for body in grants:
        _assert_invalid(_redeem(client, body))


@pytest.mark.parametrize("kind", ["login", "confirmation"])
@pytest.mark.parametrize("operation", ["password", "sign-out-everywhere", "delete"])
def test_account_changes_invalidate_issued_grants(client, operation, kind):
    identity = _identity(client)
    account_id = identity["account_id"]
    if kind == "login":
        code = _login(client)["code"]
    else:
        code = _confirmation(client, account_id)["confirmation"]
    payload = {"account_id": account_id, "auth_key": _KEY}
    if operation == "password":
        payload |= _request_fields() | {
            "current_auth_key": _KEY,
            "auth_key": _b64(b"n" * 32),
            "salt": _b64(b"s" * 16),
        }
    result = client.post(f"/v1/account/{operation}", json=payload)
    assert result.status_code == (201 if operation == "password" else 204), result.text
    _assert_invalid(_redeem(client, _redemption(code, kind)))
    if operation == "password":
        redeemed = _redeem(client, _redemption(result.json()["code"]))
        assert redeemed.status_code == 200
        assert redeemed.json()["session_version"] == 2


def test_status_preserves_request_order_for_active_deleted_and_unknown(client):
    active_id = _identity(client)["account_id"]
    deleted_id = _identity(client, "deleted@example.com")["account_id"]
    unknown_id = str(uuid4())
    deleted = client.post(
        "/v1/account/delete",
        json={"account_id": deleted_id, "auth_key": _KEY},
    )
    assert deleted.status_code == 204, deleted.text
    result = client.post(
        _STATUS,
        json={"account_ids": [unknown_id, deleted_id, active_id]},
        headers=_headers(client),
    )
    assert result.status_code == 200, result.text
    assert result.json() == {
        "service_id": client.app.state.settings.service_id,
        "accounts": [
            {"account_id": unknown_id, "state": "unknown"},
            {"account_id": deleted_id, "state": "deleted"},
            {"account_id": active_id, "state": "active", "session_version": 1},
        ],
    }


@pytest.mark.parametrize("path", [_REDEEM, _STATUS])
def test_internal_database_errors_return_no_success(client, database, path):
    if path == _REDEEM:
        body = _redemption(_reg(client)["code"])
        table = "grants"
    else:
        body = {"account_ids": [str(uuid4())]}
        table = "accounts"

    def break_query(_conn, _cursor, statement, _params, _context, _executemany):
        if f"FROM {table}" in statement:
            raise RuntimeError("synthetic database failure")

    event.listen(database, "before_cursor_execute", break_query)
    try:
        result = client.post(path, json=body, headers=_headers(client))
    finally:
        event.remove(database, "before_cursor_execute", break_query)
    assert result.status_code == 500
    assert result.json()["code"] == "internal_error"


@pytest.mark.parametrize("path", [_REDEEM, _STATUS])
def test_internal_key_limits_never_block_rotated_valid_keys(client, clock, path):
    body = (
        _redemption(_b64(b"q" * 32))
        if path == _REDEEM
        else {"account_ids": [str(uuid4())]}
    )
    for _ in range(20):
        bad = client.post(path, json=body, headers={"Authorization": "Bearer wrong"})
        assert bad.status_code == 401
        assert bad.json()["code"] == "service_key_invalid"
    locked = client.post(path, json=body)
    assert locked.status_code == 429
    assert locked.json()["code"] == "service_key_locked"
    assert (
        locked.json()["params"]["retry_after"]
        == int(locked.headers["Retry-After"])
        == 900
    )
    for index in range(2):
        good = client.post(path, json=body, headers=_headers(client, key_index=index))
        assert good.status_code == (403 if path == _REDEEM else 200), good.text
    clock.advance(900)
    unlocked = client.post(path, json=body)
    assert unlocked.status_code == 401


@pytest.mark.parametrize("path", [_REDEEM, _STATUS])
def test_internal_oversize_and_validation_errors(client, path):
    valid_id = str(uuid4())
    token = _b64(b"j" * 32)
    invalid = (
        _redemption(token, "confirmation", verifier=_VERIFIER)
        if path == _REDEEM
        else {"account_ids": [valid_id, valid_id]}
    )
    result = client.post(path, json=invalid, headers=_headers(client))
    assert result.status_code == 422
    assert result.json()["code"] == "validation_error"
    assert valid_id not in result.text
    assert _VERIFIER not in result.text
    oversize = client.post(
        path, content=b"x" * (64 * 1024 + 1), headers=_headers(client)
    )
    assert oversize.status_code == 413
    assert oversize.json()["code"] == "request_too_large"
