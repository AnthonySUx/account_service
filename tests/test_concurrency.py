"""Concurrent requests with separate SQL connections on both supported databases."""

import base64
import hashlib
import random
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event, Lock
from time import monotonic
from uuid import uuid4

import pytest
from sqlalchemy import event

_REDEEM = "/internal/v1/grants/redeem"
_STATUS = "/internal/v1/accounts/status"
_REGISTER = "/v1/register"
_LOGIN = "/v1/login"
_PASSWORD = "/v1/account/password"
_CHANGE_EMAIL = "/v1/account/email"
_CONFIRM_EMAIL = "/v1/account/email/confirm"
_DELETE = "/v1/account/delete"
_APP = "stock_manager"


def _b64(value):
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


_KEY = _b64(b"a" * 32)
_NEW_KEY = _b64(b"b" * 32)
_VERIFIER = _b64(b"v" * 32)
_CHALLENGE = _b64(hashlib.sha256(_VERIFIER.encode("ascii")).digest())


def _registration(email):
    return {
        "email": email,
        "display_name": "Concurrent Account",
        "locale": "en",
        "salt": _b64(b"i" * 16),
        "auth_key": _KEY,
        "challenge": _CHALLENGE,
        "client_id": _APP,
    }


def _login(email):
    return {
        "email": email,
        "locale": "en",
        "auth_key": _KEY,
        "challenge": _CHALLENGE,
        "client_id": _APP,
    }


def _password(account_id):
    return {
        "account_id": account_id,
        "current_auth_key": _KEY,
        "auth_key": _NEW_KEY,
        "salt": _b64(b"j" * 16),
        "client_id": _APP,
        "challenge": _CHALLENGE,
    }


def _redemption(code):
    return {
        "kind": "login",
        "code": code,
        "verifier": _VERIFIER,
        "redemption_id": str(uuid4()),
    }


def _headers(client):
    key = client.app.state.settings.service_keys[_APP][0]
    return [(b"authorization", b"Bearer " + key)]


def _redeem(client, registration):
    assert registration.status_code == 201, registration.text
    redeemed = client.post(
        _REDEEM, headers=_headers(client), json=_redemption(registration.json()["code"])
    )
    assert redeemed.status_code == 200, redeemed.text
    return redeemed.json()


def _concurrently(database, operations):
    # Rendezvous before the first SQL statements, proving two real connections participate.
    connections = set()
    lock = Lock()
    connected = Barrier(2, timeout=20)
    start = Barrier(len(operations), timeout=20)

    def checkout(connection, _record, _proxy):
        with lock:
            if len(connections) >= 2:
                return
            connections.add(id(connection))
        connected.wait()

    def invoke(operation):
        start.wait()
        return operation()

    event.listen(database, "checkout", checkout)
    try:
        with ThreadPoolExecutor(max_workers=len(operations)) as executor:
            futures = [executor.submit(invoke, operation) for operation in operations]
            results = [future.result(timeout=45) for future in futures]
    finally:
        event.remove(database, "checkout", checkout)
    assert len(connections) == 2
    return results


@pytest.mark.parametrize("same_id", [False, True])
def test_twenty_concurrent_grant_redemptions(client, database, same_id):
    registration = client.post(_REGISTER, json=_registration("many@example.com"))
    assert registration.status_code == 201, registration.text
    code = registration.json()["code"]
    body = _redemption(code)
    requests = [body if same_id else _redemption(code) for _ in range(20)]
    headers = _headers(client)

    responses = _concurrently(
        database,
        [
            lambda payload=payload: client.post(_REDEEM, json=payload, headers=headers)
            for payload in requests
        ],
    )
    succeeded = [response for response in responses if response.status_code == 200]
    if same_id:
        assert len(succeeded) == 20
        assert all(response.json() == succeeded[0].json() for response in succeeded)
    else:
        assert len(succeeded) == 1
        for response in responses:
            if response.status_code != 200:
                assert response.status_code == 403
                assert response.json()["code"] == "grant_invalid"


def test_password_change_and_redemption_observe_commit_order(client, database):
    email = "password-race@example.com"
    identity = _redeem(client, client.post(_REGISTER, json=_registration(email)))
    login = client.post(_LOGIN, json=_login(email))
    assert login.status_code == 201, login.text
    old = _redemption(login.json()["code"])
    fresh = client.post(_LOGIN, json=_login(email))
    assert fresh.status_code == 201, fresh.text
    old_unused = _redemption(fresh.json()["code"])
    commits = []

    def track_write(conn, _cursor, statement, _params, _context, _executemany):
        if statement.startswith("UPDATE grants SET") and "redemption_id" in statement:
            conn.info["race_operation"] = "grant"
        if statement.startswith("UPDATE accounts SET") and "auth_hash" in statement:
            conn.info["race_operation"] = "password"

    def track_commit(conn):
        # The write lock is held until each tracked transaction commits.
        operation = conn.info.pop("race_operation", None)
        if operation is not None:
            commits.append(operation)

    event.listen(database, "after_cursor_execute", track_write)
    event.listen(database, "commit", track_commit)
    try:
        password, redemption = _concurrently(
            database,
            [
                lambda: client.post(_PASSWORD, json=_password(identity["account_id"])),
                lambda: client.post(_REDEEM, json=old, headers=_headers(client)),
            ],
        )
    finally:
        event.remove(database, "after_cursor_execute", track_write)
        event.remove(database, "commit", track_commit)
    assert password.status_code == 201, password.text
    if redemption.status_code == 200:
        assert redemption.json()["session_version"] == identity["session_version"]
        assert commits == ["grant", "password"]
    else:
        assert redemption.status_code == 403
        assert redemption.json()["code"] == "grant_invalid"
        assert commits == ["password"]
    for body in (old, old_unused):
        stale = client.post(_REDEEM, json=body, headers=_headers(client))
        assert stale.status_code == 403
        assert stale.json()["code"] == "grant_invalid"
    new_identity = _redeem(client, password)
    assert new_identity["session_version"] == identity["session_version"] + 1


def test_concurrent_registration_same_email_has_one_winner(client, database):
    registration = _registration("register-race@example.com")
    responses = _concurrently(
        database, [lambda: client.post(_REGISTER, json=registration)] * 2
    )
    assert sorted(response.status_code for response in responses) == [201, 409]
    rejected = next(response for response in responses if response.status_code == 409)
    assert rejected.json()["code"] == "email_taken"


def _register_with_email_code(client, email):
    send = client.post(
        "/v1/email-codes", json={"email": email, "purpose": "register", "locale": "en"}
    )
    assert send.status_code == 202, send.text
    code = client.app.state.delivery.emails[-1].code
    return _redeem(
        client, client.post(_REGISTER, json=_registration(email) | {"email_code": code})
    )


def _start_email_change(client, account_id, email):
    change = client.post(
        _CHANGE_EMAIL,
        json={"new_email": email, "account_id": account_id, "auth_key": _KEY},
    )
    assert change.status_code == 202, change.text
    return {
        "change_id": change.json()["change_id"],
        "email_code": client.app.state.delivery.emails[-1].code,
    }


def test_same_verification_code_can_be_consumed_only_once(mail_client, database):
    account = _register_with_email_code(mail_client, "verify-race@example.com")
    body = _start_email_change(
        mail_client, account["account_id"], "verify-new@example.com"
    )
    responses = _concurrently(
        database, [lambda: mail_client.post(_CONFIRM_EMAIL, json=body)] * 2
    )
    assert sorted(response.status_code for response in responses) == [204, 422]
    rejected = next(response for response in responses if response.status_code == 422)
    assert rejected.json()["code"] == "email_code_invalid"


def test_mixed_account_operations_do_not_deadlock(mail_client, database):
    operations = []
    headers = _headers(mail_client)
    for index in range(4):
        email = f"mixed-{index}@example.com"
        info = _register_with_email_code(mail_client, email)
        account_id = info["account_id"]
        credentials = {"account_id": account_id, "auth_key": _KEY}
        change = _start_email_change(
            mail_client, account_id, f"pending-{index}@example.com"
        )
        operations.extend(
            [
                (_LOGIN, _login(email), {}, {201, 401}),
                (_PASSWORD, _password(account_id), {}, {201, 422}),
                (
                    _CHANGE_EMAIL,
                    credentials | {"new_email": f"new-{index}@example.com"},
                    {},
                    {202, 422},
                ),
                (_CONFIRM_EMAIL, change, {}, {204, 422}),
                (_DELETE, credentials, {}, {204, 422}),
                (_STATUS, {"account_ids": [account_id]}, headers, {200}),
            ]
        )
    random.Random(1736).shuffle(operations)
    responses = _concurrently(
        database,
        [
            lambda path=path, payload=payload, auth=auth: mail_client.post(
                path, json=payload, headers=auth
            )
            for path, payload, auth, _ in operations
        ],
    )
    for response, (path, _, _, expected) in zip(responses, operations, strict=True):
        assert response.status_code in expected, (path, response.text)


def test_mysql_unrelated_deletion_does_not_deadlock_registration(mail_client, database):
    if database.dialect.name != "mysql":
        pytest.skip("Requires MySQL row and secondary-index locks")

    victim = _register_with_email_code(mail_client, "deleting@example.test")
    email = "registering@example.test"
    sent = mail_client.post(
        "/v1/email-codes", json={"email": email, "purpose": "register", "locale": "en"}
    )
    assert sent.status_code == 202
    body = _registration(email) | {"email_code": mail_client.app.state.delivery.emails[-1].code}

    registration_locked = Event()
    deletion_connected = Event()
    deletion_done = Event()
    connection_ids = {}
    driver_errors = []

    def before_write(connection, _cursor, statement, parameters, _context, _executemany):
        driver = connection.connection.driver_connection
        if statement.startswith("UPDATE email_codes SET account_id"):
            connection_ids["register"] = driver.thread_id()
            registration_locked.set()
            assert deletion_connected.wait(10)
            deadline = monotonic() + 10
            with driver.cursor() as cursor:
                while not deletion_done.is_set() and monotonic() < deadline:
                    # Both transactions use the same MySQL user, so no PROCESS grant is needed.
                    cursor.execute("SHOW FULL PROCESSLIST")
                    if any(
                        row[0] == connection_ids["delete"]
                        and row[5] >= 1
                        and (row[7] or "").startswith("DELETE")
                        for row in cursor.fetchall()
                    ):
                        break
                    deletion_done.wait(0.01)
                else:
                    assert deletion_done.is_set(), "Deletion never reached its write"
        elif statement.startswith("DELETE FROM email_codes"):
            connection_ids["delete"] = driver.thread_id()
            deletion_connected.set()
            if "email_codes.account_id" in statement:
                # Pin the legacy account-index plan so small fixtures reproduce its lock order.
                statement = statement.replace(
                    "DELETE FROM email_codes",
                    "DELETE /*+ INDEX(email_codes ix_email_codes_account_purpose_used) */ FROM email_codes",
                    1,
                )
        return statement, parameters

    def capture_error(context):
        driver_errors.append(context.original_exception.args[0])

    def delete():
        try:
            return mail_client.post(
                _DELETE, json={"account_id": victim["account_id"], "auth_key": _KEY}
            )
        finally:
            deletion_done.set()
            deletion_connected.set()

    event.listen(database, "before_cursor_execute", before_write, retval=True)
    event.listen(database, "handle_error", capture_error)
    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            registration = executor.submit(mail_client.post, _REGISTER, json=body)
            assert registration_locked.wait(10)
            deletion = executor.submit(delete)
            result = (registration.result(timeout=25).status_code, deletion.result(timeout=25).status_code)
    finally:
        event.remove(database, "before_cursor_execute", before_write)
        event.remove(database, "handle_error", capture_error)
    assert connection_ids["register"] != connection_ids["delete"]
    assert (result, driver_errors) == ((201, 204), [])
