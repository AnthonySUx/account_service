import hashlib
import json
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from account_service.api import account_email, account_services
from account_service.api.auth_kdf import decode_base64url, derive_client_keys, encode_base64url
from account_service.api.db import transaction
from account_service.api.errors import APIError
from account_service.api.limits import AccountLimits
from account_service.api.models import Account, AccountEvent, EmailCode, Grant

ADDRESS = "account-user@example.test"
OTHER = "other-account@example.test"
APP = "stock_manager"
AUTH = encode_base64url(b"a" * 32)
NEW_AUTH = encode_base64url(b"b" * 32)
BAD_AUTH = encode_base64url(b"z" * 32)
NON_CANONICAL_KEY = AUTH[:-1] + "B"
SALT = encode_base64url(b"s" * 16)
NEW_SALT = encode_base64url(b"n" * 16)
VERIFIER = encode_base64url(b"v" * 32)
CHALLENGE = encode_base64url(hashlib.sha256(VERIFIER.encode()).digest())


def registration(email=ADDRESS, **changes):
    return {
        "email": email, "auth_key": AUTH, "salt": SALT, "locale": "en", "display_name": "A User",
        "challenge": CHALLENGE, "client_id": APP, **changes,
    }


def login(email=ADDRESS, **changes):
    return {
        "email": email, "auth_key": AUTH, "locale": "en", "challenge": CHALLENGE,
        "client_id": APP, **changes,
    }


def send(client, email=ADDRESS, purpose="register", **kwargs):
    return client.post("/v1/email-codes", json={"email": email, "purpose": purpose, "locale": "en"}, **kwargs)


def headers(client):
    key = client.app.state.settings.service_keys[APP][0]
    return {"Authorization": b"Bearer " + key}


def redeem(client, code):
    return client.post(
        "/internal/v1/grants/redeem", headers=headers(client),
        json={"kind": "login", "code": code, "verifier": VERIFIER, "redemption_id": str(uuid4())},
    )


def register(client, email=ADDRESS, *, verify=False):
    fields = {}
    if verify:
        assert send(client, email).status_code == 202
        fields["email_code"] = client.app.state.delivery.emails[-1].code
    response = client.post("/v1/register", json=registration(email, **fields))
    assert response.status_code == 201
    identity = redeem(client, response.json()["code"])
    assert identity.status_code == 200
    return identity.json()["account_id"]


def assert_error(response, status, code):
    assert (response.status_code, response.json()["code"]) == (status, code)


def reset_fields(code="111111"):
    return {
        "email": ADDRESS, "email_code": code, "salt": NEW_SALT, "auth_key": NEW_AUTH,
        "client_id": APP, "challenge": CHALLENGE,
    }


def password_fields(account_id, **changes):
    return {
        "account_id": account_id, "current_auth_key": AUTH, "salt": NEW_SALT, "auth_key": NEW_AUTH,
        "client_id": APP, "challenge": CHALLENGE, **changes,
    }


def confirmed_fields(account_id, **changes):
    return {"account_id": account_id, "auth_key": AUTH, **changes}


def change_address(client, account_id, new_email):
    response = client.post("/v1/account/email", json=confirmed_fields(account_id, new_email=new_email))
    assert response.status_code == 202
    return response.json()["change_id"], client.app.state.delivery.emails[-1].code


def confirm_address(client, change_id, code):
    return client.post("/v1/account/email/confirm", json={"change_id": change_id, "email_code": code})


def test_kdf_vectors_derived_with_node_crypto():
    path = Path(__file__).parent / "fixtures/kdf.json"
    for vector in json.loads(path.read_text(encoding="utf-8")):
        salt = decode_base64url(vector["salt"], 16)
        auth, encryption = derive_client_keys(vector["password"], salt, vector["iterations"])
        assert encode_base64url(auth) == vector["auth_key"]
        assert encode_base64url(encryption) == vector["enc_key"]
    with pytest.raises(ValueError):
        derive_client_keys("unused", b"short")


def test_disabled_mail_paths_and_unverified_registration(client, database):
    assert client.get("/v1/config").json()["email_verification"] is False
    assert send(client).status_code == 409
    account_id = register(client)
    assert_error(client.post("/v1/register", json=registration()), 409, "email_taken")
    cases = [
        ("/v1/password-reset", reset_fields()),
        ("/v1/account/email", confirmed_fields(account_id, new_email=OTHER)),
        ("/v1/account/email/confirm", {"change_id": str(uuid4()), "email_code": "123456"}),
    ]
    for path, data in cases:
        assert_error(client.post(path, json=data), 409, "email_disabled")
    with transaction(database) as db:
        assert db.get(Account, account_id).email_verified_at is None
    assert client.app.state.delivery.emails == []


def test_prelogin_and_bad_login_do_not_disclose_registration(client, monkeypatch, clock):
    account_id = register(client)
    signatures = []
    actual = account_services._scrypt

    def spy(key, salt, n, r, p):
        signatures.append((len(salt), n, r, p))
        return actual(key, salt, n, r, p)

    monkeypatch.setattr(account_services, "_scrypt", spy)
    real = client.post("/v1/prelogin", json={"email": f"  {ADDRESS.upper()}  "}).json()
    assert real == {"salt": SALT, "iterations": 600000}
    assert client.post("/v1/prelogin", json={"account_id": account_id}).json() == real
    for request in ({"email": OTHER}, {"account_id": str(uuid4())}):
        unknown = client.post("/v1/prelogin", json=request).json()
        clock.advance(1)
        assert client.post("/v1/prelogin", json=request).json() == unknown
        assert unknown["iterations"] == real["iterations"]
        assert len(decode_base64url(unknown["salt"], 16)) == 16
    existing = client.post("/v1/login", json=login(auth_key=BAD_AUTH))
    missing = client.post("/v1/login", json=login(OTHER, auth_key=BAD_AUTH))
    assert existing.json() == missing.json()
    assert_error(missing, 401, "login_invalid")
    missing_id = client.post("/v1/account/delete", json=confirmed_fields(str(uuid4()), auth_key=AUTH))
    real_id = client.post("/v1/account/delete", json=confirmed_fields(account_id, auth_key=BAD_AUTH))
    assert missing_id.json() == real_id.json()
    assert client.post("/v1/account/delete", json=confirmed_fields(account_id)).status_code == 204
    erased = client.post("/v1/account/delete", json=confirmed_fields(account_id))
    assert erased.json() == real_id.json()
    assert signatures == [signatures[0]] * 6
    assert signatures[0] == (16, 16384, 8, 1)


def test_disabled_app_client_id_and_noncanonical_keys(app_factory, client):
    from conftest import ContractClient

    app = app_factory(PET_MANAGER_SERVICE_KEYS="")
    with ContractClient(app, raise_server_exceptions=False) as limited:
        assert_error(limited.post("/v1/register", json=registration(client_id="pet_manager")), 422, "validation_error")
    assert_error(client.post("/v1/register", json=registration(auth_key=NON_CANONICAL_KEY)), 422, "auth_key_invalid")
    account_id = register(client)
    bad_requests = {
        "/v1/login": login(auth_key=NON_CANONICAL_KEY),
        "/v1/account/password": password_fields(account_id, current_auth_key=BAD_AUTH),
        "/v1/account/sign-out-everywhere": confirmed_fields(account_id, auth_key=BAD_AUTH),
        "/v1/account/delete": confirmed_fields(account_id, auth_key=BAD_AUTH),
        "/v1/confirmations": confirmed_fields(
            account_id, auth_key=BAD_AUTH, client_id=APP,
            action="space.remove_member", resource={"space_id": 1, "member_id": 2},
        ),
    }
    for path, body in bad_requests.items():
        assert_error(client.post(path, json=body), 422, "auth_key_invalid")


def test_registration_email_opacity_replacement_and_normalization(mail_client, database, clock, monkeypatch):
    sequence = iter((111111, 222222, 333333))
    monkeypatch.setattr(account_email.secrets, "randbelow", lambda _max: next(sequence))
    assert mail_client.get("/v1/config").json()["email_verification"] is True
    first = send(mail_client)
    old_secret = mail_client.app.state.delivery.emails[-1].code
    clock.advance(60)
    latest = send(mail_client)
    latest_secret = mail_client.app.state.delivery.emails[-1].code
    with transaction(database) as db:
        rows = db.scalars(select(EmailCode).order_by(EmailCode.expires_at)).all()
        assert rows[0].used_at == clock.now()
        assert rows[1].used_at is None
    wrong = mail_client.post("/v1/register", json=registration(email_code=old_secret))
    assert_error(wrong, 422, "email_code_invalid")
    result = mail_client.post("/v1/register", json=registration(f"  {ADDRESS.upper()}  ", email_code=latest_secret))
    assert result.status_code == 201
    identity = redeem(mail_client, result.json()["code"]).json()
    with transaction(database) as db:
        assert db.get(Account, identity["account_id"]).email == ADDRESS
        assert db.get(Account, identity["account_id"]).email_verified_at == clock.now()
    assert_error(mail_client.post("/v1/register", json=registration()), 422, "email_code_invalid")
    clock.advance(60)
    existing = send(mail_client)
    assert [first.status_code, latest.status_code, existing.status_code] == [202] * 3
    assert first.content == existing.content
    assert mail_client.app.state.delivery.emails[-1].kind == "register_existing"
    assert mail_client.app.state.delivery.emails[-1].code is None


def test_registration_errors_do_not_reveal_addresses(mail_client, clock, monkeypatch):
    generated = iter((111111, 222222, 333333))
    monkeypatch.setattr(account_email.secrets, "randbelow", lambda _limit: next(generated))
    register(mail_client, verify=True)

    def compare(expected_status, expected_code, **fields):
        existing = mail_client.post("/v1/register", json=registration(**fields))
        missing = mail_client.post("/v1/register", json=registration(OTHER, **fields))
        assert_error(existing, expected_status, expected_code)
        assert (existing.status_code, existing.content) == (missing.status_code, missing.content)
        assert existing.headers.get("Retry-After") == missing.headers.get("Retry-After")

    compare(422, "email_code_invalid", email_code="999999")
    compare(422, "email_code_invalid")
    clock.advance(60)
    assert send(mail_client, ADDRESS).status_code == 202
    assert send(mail_client, OTHER).status_code == 202
    for _ in range(5):
        compare(422, "email_code_invalid", email_code="999999")
    compare(429, "email_code_locked", email_code="999999")
    compare(429, "email_code_locked")


def test_verified_registration_reports_address_taken_after_email_change(mail_client, clock):
    account_id = register(mail_client, verify=True)
    assert send(mail_client, OTHER).status_code == 202
    registration_code = mail_client.app.state.delivery.emails[-1].code
    clock.advance(60)
    change_id, change_code = change_address(mail_client, account_id, OTHER)
    assert confirm_address(mail_client, change_id, change_code).status_code == 204
    response = mail_client.post("/v1/register", json=registration(OTHER, email_code=registration_code))
    assert_error(response, 409, "email_taken")


def test_reset_increments_version_invalidates_old_grants_and_codes(mail_client, database, clock):
    account_id = register(mail_client, verify=True)
    change_id, change_code = change_address(mail_client, account_id, OTHER)
    old_login = mail_client.post("/v1/login", json=login(locale="zh-CN")).json()["code"]
    clock.advance(60)
    assert send(mail_client, purpose="reset").status_code == 202
    code = mail_client.app.state.delivery.emails[-1].code
    non_canonical = mail_client.post("/v1/password-reset", json={
        **reset_fields(code), "auth_key": NON_CANONICAL_KEY,
    })
    assert_error(non_canonical, 422, "auth_key_invalid")
    reset = mail_client.post("/v1/password-reset", json=reset_fields(code))
    assert reset.status_code == 201
    assert redeem(mail_client, reset.json()["code"]).json()["session_version"] == 2
    assert_error(redeem(mail_client, old_login), 403, "grant_invalid")
    assert_error(confirm_address(mail_client, change_id, change_code), 422, "email_code_invalid")
    assert_error(mail_client.post("/v1/password-reset", json=reset_fields(code)), 422, "email_code_invalid")
    assert mail_client.app.state.delivery.notifications == [account_id]
    assert mail_client.app.state.delivery.emails[-1].kind == "password_reset"
    assert mail_client.app.state.delivery.emails[-1].locale == "zh-CN"
    with transaction(database) as db:
        assert db.get(Account, account_id).client_salt == NEW_SALT


def test_reset_unknown_address_accepts_delivery_but_rejects_supplied_code(mail_client):
    assert send(mail_client, purpose="reset").status_code == 202
    code = mail_client.app.state.delivery.emails[-1].code
    assert_error(mail_client.post("/v1/password-reset", json=reset_fields(code)), 422, "email_code_invalid")
    assert not mail_client.app.state.delivery.notifications


def test_change_email_taken_superseded_success_and_delete(mail_client, database, clock):
    account_id = register(mail_client, verify=True)
    register(mail_client, OTHER, verify=True)
    clock.advance(60)
    old_id, old_code = change_address(mail_client, account_id, OTHER)
    assert_error(confirm_address(mail_client, old_id, old_code), 409, "email_taken")
    new_email = "new-account@example.test"
    new_id, new_code = change_address(mail_client, account_id, new_email)
    assert_error(confirm_address(mail_client, old_id, old_code), 422, "email_code_invalid")
    assert confirm_address(mail_client, new_id, new_code).status_code == 204
    assert_error(confirm_address(mail_client, new_id, new_code), 422, "email_code_invalid")
    old_address_notice = mail_client.app.state.delivery.emails[-1]
    assert (old_address_notice.kind, old_address_notice.recipient) == ("email_changed", ADDRESS)
    with transaction(database) as db:
        account = db.get(Account, account_id)
        assert account.email == new_email
        assert account.session_version == 1
    clock.advance(61)
    assert mail_client.post("/v1/account/delete", json=confirmed_fields(account_id)).status_code == 204
    assert mail_client.app.state.delivery.notifications == [account_id]
    with transaction(database) as db:
        account = db.get(Account, account_id)
        assert (account.state, account.session_version) == ("deleted", 2)
        assert account.deleted_at == clock.now()
        assert all(getattr(account, attribute) is None for attribute in (
            "email", "auth_hash", "client_salt", "client_iterations", "email_verified_at", "display_name", "locale",
        ))
        for model in (EmailCode, Grant):
            assert db.scalar(select(func.count()).select_from(model).where(model.account_id == account_id)) == 0
        assert db.scalar(select(AccountEvent.action).where(
            AccountEvent.account_id == account_id, AccountEvent.action == "delete",
        )) == "delete"
    assert register(mail_client, new_email, verify=True) != account_id


def test_change_email_expiry_wrong_key_quota_and_send_windows(mail_client, clock):
    account_id = register(mail_client, verify=True)
    bad = mail_client.post("/v1/account/email", json=confirmed_fields(account_id, auth_key=BAD_AUTH, new_email=OTHER))
    assert_error(bad, 422, "auth_key_invalid")
    clock.advance(60)
    assert send(mail_client, OTHER).status_code == 202
    limited = mail_client.post("/v1/account/email", json=confirmed_fields(account_id, new_email=OTHER))
    assert_error(limited, 429, "email_code_locked")
    clock.advance(60)
    change_id, code = change_address(mail_client, account_id, OTHER)
    clock.advance(600)
    assert_error(confirm_address(mail_client, change_id, code), 422, "email_code_invalid")


def test_email_code_failed_attempts_and_subject_windows(mail_client, clock):
    assert send(mail_client).status_code == 202
    code = mail_client.app.state.delivery.emails[-1].code
    wrong_code = "000000" if code != "000000" else "000001"
    for _ in range(5):
        assert_error(
            mail_client.post("/v1/register", json=registration(email_code=wrong_code)), 422, "email_code_invalid",
        )
    locked = mail_client.post("/v1/register", json=registration(email_code=code))
    assert_error(locked, 429, "email_code_locked")
    assert locked.headers["Retry-After"] == "600"
    clock.advance(600)
    assert_error(mail_client.post("/v1/register", json=registration(email_code=code)), 422, "email_code_invalid")
    for _ in range(9):
        assert_error(mail_client.post("/v1/password-reset", json=reset_fields()), 422, "email_code_invalid")
    assert_error(mail_client.post("/v1/password-reset", json=reset_fields()), 429, "email_code_locked")


def test_email_confirmation_limits_failed_attempts(mail_client):
    account_id = register(mail_client, verify=True)
    change_id, code = change_address(mail_client, account_id, OTHER)
    wrong_code = "000000" if code != "000000" else "000001"
    for _ in range(5):
        assert_error(confirm_address(mail_client, change_id, wrong_code), 422, "email_code_invalid")
    assert_error(confirm_address(mail_client, change_id, code), 429, "email_code_locked")


@pytest.mark.parametrize("root_path", ["", "/account-service"])
def test_failed_registration_is_charged_after_validation_failure(app, clock, root_path):
    from conftest import ContractClient

    with ContractClient(app, raise_server_exceptions=False, root_path=root_path) as client:
        path = f"{root_path}/v1/register"
        for _ in range(20):
            assert_error(client.post(path, json={}), 422, "validation_error")
        assert_error(client.post(path, json=registration()), 429, "register_locked")
        clock.advance(3600)
        assert client.post(path, json=registration()).status_code == 201


def test_prelogin_allowance_independent_of_login_failures(client, clock):
    for _ in range(100):
        assert client.post("/v1/prelogin", json={"email": ADDRESS}).status_code == 200
    assert_error(client.post("/v1/prelogin", json={"email": ADDRESS}), 429, "login_locked")
    for _ in range(5):
        assert_error(client.post("/v1/login", json=login()), 401, "login_invalid")
    assert_error(client.post("/v1/login", json=login()), 429, "login_locked")
    clock.advance(900)
    assert client.post("/v1/prelogin", json={"email": ADDRESS}).status_code == 200


def test_confirmation_limit_shared_across_operations_and_released_on_success(mail_client, clock):
    account_id = register(mail_client, verify=True)
    auth = confirmed_fields(account_id)
    bad = confirmed_fields(account_id, auth_key=BAD_AUTH)
    confirmation = {**auth, "client_id": APP, "action": "space.remove_member", "resource": {"space_id": 1, "member_id": 2}}
    for _ in range(6):
        assert mail_client.post("/v1/confirmations", json=confirmation).status_code == 201
    for endpoint, body in (
        ("password", password_fields(account_id, current_auth_key=BAD_AUTH)),
        ("email", {**bad, "new_email": OTHER}),
        ("sign-out-everywhere", bad),
        ("delete", bad),
        (None, {**confirmation, "auth_key": BAD_AUTH}),
    ):
        path = f"/v1/account/{endpoint}" if endpoint is not None else "/v1/confirmations"
        assert_error(mail_client.post(path, json=body), 422, "auth_key_invalid")
    for endpoint, body in (
        ("password", password_fields(account_id)), ("email", {**auth, "new_email": OTHER}),
        ("sign-out-everywhere", auth), ("delete", auth),
    ):
        assert_error(mail_client.post(f"/v1/account/{endpoint}", json=body), 429, "login_locked")
    assert_error(mail_client.post("/v1/confirmations", json=confirmation), 429, "login_locked")
    clock.advance(900)
    assert mail_client.post("/v1/confirmations", json=confirmation).status_code == 201


@pytest.mark.parametrize("header", ["192.0.2.61, 192.0.2.62", "bad%zone", ""])
def test_trusted_ip_selects_first_valid_ip_or_connection(client, header):
    from account_service.api.limits import client_ip
    from starlette.requests import Request

    request = Request({
        "type": "http", "app": client.app, "client": ("127.0.0.9", 1234),
        "headers": [(b"x-test-client-ip", header.encode())],
    })
    assert client_ip(request) == ("192.0.2.61" if "," in header else "127.0.0.9")


def test_process_windows_global_limits_and_sweep(clock):
    limits = AccountLimits(clock.monotonic)
    for i in range(50):
        with pytest.raises(APIError, match="^login_invalid$"), limits.login_attempt(f"login-{i}", "ip"):
            raise APIError(401, "login_invalid")
        with pytest.raises(APIError, match="^auth_key_invalid$"), limits.confirmation_attempt(f"confirm-{i}", "ip"):
            raise APIError(422, "auth_key_invalid")
    for attempt in (limits.login_attempt, limits.confirmation_attempt):
        with pytest.raises(APIError, match="^login_locked$"), attempt("unused", "ip"):
            pytest.fail("The shared IP window accepted an extra request")
    assert not any(subject == "unused" for _, subject, _ in limits._windows)
    clock.advance(900)
    limits.sweep()
    assert not limits._windows


def test_notifications_and_email_enqueue_after_commit(mail_client, database, monkeypatch):
    account_id = register(mail_client, verify=True)
    delivery = mail_client.app.state.delivery
    original_email = delivery.enqueue_email
    original_notify = delivery.enqueue_notification

    def check_version(expected):
        with transaction(database) as db:
            assert db.get(Account, account_id).session_version == expected

    def email(msg):
        check_version(2)
        original_email(msg)

    def notify(id_):
        assert id_ == account_id
        check_version(2)
        original_notify(id_)

    monkeypatch.setattr(delivery, "enqueue_email", email)
    monkeypatch.setattr(delivery, "enqueue_notification", notify)
    assert_error(mail_client.post("/v1/account/password", json=password_fields(account_id, salt=SALT)), 422, "auth_key_invalid")
    assert len(delivery.emails) == 1 and delivery.notifications == []
    assert mail_client.post("/v1/account/password", json=password_fields(account_id)).status_code == 201
    assert delivery.notifications == [account_id]
    assert delivery.emails[-1].kind == "password_changed"


def test_send_email_per_hour_and_per_ip_windows(mail_client, clock):
    for _ in range(5):
        assert send(mail_client).status_code == 202
        clock.advance(60)
    limited = send(mail_client)
    assert_error(limited, 429, "email_code_locked")
    assert limited.headers["Retry-After"] == "3300"
    for index in range(15):
        assert send(mail_client, f"send-{index}@example.test").status_code == 202
    assert_error(send(mail_client, OTHER), 429, "email_code_locked")
    assert send(mail_client, OTHER, headers={"x-test-client-ip": "192.0.2.18"}).status_code == 202


def test_verification_ip_window_spans_different_subjects(mail_client):
    for index in range(60):
        data = {**reset_fields(), "email": f"verify-{index}@example.test"}
        assert_error(mail_client.post("/v1/password-reset", json=data), 422, "email_code_invalid")
    assert_error(mail_client.post("/v1/password-reset", json=reset_fields()), 429, "email_code_locked")


def test_account_requests_keep_credentials_and_emails_out_of_logs(mail_client, caplog, clock):
    import logging

    caplog.set_level(logging.INFO)
    app = mail_client.app
    account = register(mail_client, verify=True)
    old_email_code = app.state.delivery.emails[-1].code
    assert mail_client.get("/health").status_code == 200
    assert mail_client.get("/v1/config").status_code == 200
    assert mail_client.post("/v1/prelogin", json={"email": ADDRESS}).status_code == 200
    login_response = mail_client.post("/v1/login", json=login())
    assert login_response.status_code == 201
    login_code = login_response.json()["code"]
    assert redeem(mail_client, login_code).status_code == 200
    assert mail_client.post("/internal/v1/accounts/status", headers=headers(mail_client), json={
        "account_ids": [account],
    }).status_code == 200
    confirmation = mail_client.post("/v1/confirmations", json=confirmed_fields(
        account, client_id=APP, action="space.remove_member", resource={"space_id": 1, "member_id": 2},
    ))
    assert confirmation.status_code == 201
    assert mail_client.post("/v1/account/sign-out-everywhere", json=confirmed_fields(account)).status_code == 204
    clock.advance(60)
    assert send(mail_client, purpose="reset").status_code == 202
    reset_code = app.state.delivery.emails[-1].code
    assert mail_client.post("/v1/password-reset", json=reset_fields(reset_code)).status_code == 201
    assert mail_client.post(
        "/v1/account/password", json=password_fields(
            account, current_auth_key=NEW_AUTH, auth_key=AUTH, salt=SALT,
        ),
    ).status_code == 201
    change_id, change_code = change_address(mail_client, account, OTHER)
    assert confirm_address(mail_client, change_id, change_code).status_code == 204
    assert mail_client.post("/v1/account/delete", json=confirmed_fields(account)).status_code == 204
    assert_error(mail_client.post("/v1/login", json=login()), 401, "login_invalid")
    assert_error(mail_client.post("/v1/password-reset", json=reset_fields(reset_code)), 422, "email_code_invalid")
    assert_error(redeem(mail_client, login_code), 403, "grant_invalid")
    sensitive = (
        ADDRESS, OTHER, old_email_code, reset_code, change_code, AUTH, NEW_AUTH, SALT,
        login_code, confirmation.json()["confirmation"], VERIFIER, app.state.settings.service_keys[APP][0].decode(),
    )
    for value in sensitive:
        assert value not in caplog.text
