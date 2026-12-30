import getpass
import hashlib
import warnings
from uuid import uuid4

import pytest
from sqlalchemy import select

from account_service import admin
from account_service.api.auth_kdf import decode_base64url, derive_client_keys, encode_base64url
from account_service.api.db import transaction
from account_service.api.models import Account, EmailCode, Grant

_CLIENT_ID = "stock_manager"
_EMAIL = "admin-target@example.com"
_OLD_KEY = encode_base64url(b"o" * 32)
_VERIFIER = encode_base64url(b"v" * 32)
_CHALLENGE = encode_base64url(hashlib.sha256(_VERIFIER.encode("ascii")).digest())
_DISPLAY_NAME = "Test Account"


@pytest.fixture
def admin_database(migrated_database, monkeypatch, clock):
    monkeypatch.setenv("DATABASE_URL", migrated_database.url.render_as_string(hide_password=False))
    monkeypatch.setattr(admin, "utcnow", clock.now)
    return migrated_database


def _register(client, email):
    sent = client.post("/v1/email-codes", json={"email": email, "purpose": "register", "locale": "en"})
    assert sent.status_code == 202, sent.text
    delivered = client.app.state.delivery.emails[-1]
    registered = client.post("/v1/register", json={
        "email": email,
        "email_code": delivered.code,
        "display_name": _DISPLAY_NAME,
        "locale": "en",
        "salt": encode_base64url(b"s" * 16),
        "auth_key": _OLD_KEY,
        "challenge": _CHALLENGE,
        "client_id": _CLIENT_ID,
    })
    assert registered.status_code == 201, registered.text
    body = {
        "kind": "login",
        "code": registered.json()["code"],
        "verifier": _VERIFIER,
        "redemption_id": str(uuid4()),
    }
    redeemed = _redeem(client, body)
    assert redeemed.status_code == 200, redeemed.text
    return redeemed.json()["account_id"], body


def _redeem(client, body):
    key = client.app.state.settings.service_keys[_CLIENT_ID][0]
    return client.post("/internal/v1/grants/redeem", json=body, headers=[(b"authorization", b"Bearer " + key)])


def _login(client, email, key):
    return client.post("/v1/login", json={
        "email": email, "auth_key": key, "locale": "en", "client_id": _CLIENT_ID, "challenge": _CHALLENGE,
    })


def _snapshot(engine):
    with transaction(engine) as db:
        return [
            db.execute(select(table).order_by(table.c.id)).all()
            for table in (Account.__table__, EmailCode.__table__, Grant.__table__)
        ]


def _expect_invalid_grant(response):
    assert response.status_code == 403
    assert response.json()["code"] == "grant_invalid"


def test_reset_password_uses_hidden_input_and_invalidates_prior_credentials(
    mail_client, admin_database, monkeypatch, capsys,
):
    account_id, stale = _register(mail_client, _EMAIL)
    change = mail_client.post("/v1/account/email", json={
        "account_id": account_id, "auth_key": _OLD_KEY, "new_email": "pending@example.com",
    })
    assert change.status_code == 202, change.text
    delivery = mail_client.app.state.delivery
    pending = {"change_id": change.json()["change_id"], "email_code": delivery.emails[-1].code}
    delivery_counts = len(delivery.emails), len(delivery.notifications)

    password = "a new synthetic password"
    prompts = []

    def hidden_prompt(prompt):
        prompts.append(prompt)
        return password

    monkeypatch.setattr(admin.getpass, "getpass", hidden_prompt)
    assert admin.main(["reset-password", "--email", f"  {_EMAIL.upper()}  "]) == 0
    captured = capsys.readouterr()
    assert captured.out == "Password reset.\n"
    assert captured.err == ""
    assert prompts == ["New password: ", "Repeat new password: "]
    assert (len(delivery.emails), len(delivery.notifications)) == delivery_counts

    _expect_invalid_grant(_redeem(mail_client, stale))
    invalid_email = mail_client.post("/v1/account/email/confirm", json=pending)
    assert invalid_email.status_code == 422
    assert invalid_email.json()["code"] == "email_code_invalid"
    assert _login(mail_client, _EMAIL, _OLD_KEY).status_code == 401

    prelogin = mail_client.post("/v1/prelogin", json={"email": _EMAIL})
    assert prelogin.status_code == 200, prelogin.text
    settings = prelogin.json()
    salt = decode_base64url(settings["salt"], 16)
    assert salt != b"s" * 16
    key, _ = derive_client_keys(password, salt, settings["iterations"])
    login = _login(mail_client, _EMAIL, encode_base64url(key))
    assert login.status_code == 201, login.text
    result = _redeem(mail_client, stale | {"code": login.json()["code"], "redemption_id": str(uuid4())})
    assert result.status_code == 200, result.text
    assert result.json()["session_version"] == 2

    with transaction(admin_database) as db:
        assert db.get(EmailCode, pending["change_id"]).used_at is not None


@pytest.mark.parametrize("answers", [("short", "short"), ("synthetic password", "different password")])
def test_password_reset_rejects_bad_input_without_writes(mail_client, admin_database, monkeypatch, capsys, answers):
    _register(mail_client, _EMAIL)
    before = _snapshot(admin_database)
    inputs = iter(answers)
    monkeypatch.setattr(admin.getpass, "getpass", lambda _prompt: next(inputs))
    assert admin.main(["reset-password", "--email", _EMAIL]) != 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err
    assert all(answer not in captured.err for answer in answers)
    assert _snapshot(admin_database) == before


def test_password_arguments_are_rejected_without_echo(capsys):
    supplied = "unrecognized synthetic password"
    with pytest.raises(SystemExit) as result:
        admin.main(["reset-password", "--email", _EMAIL, "--password", supplied])
    assert result.value.code != 0
    captured = capsys.readouterr()
    assert supplied not in captured.out + captured.err


def test_password_prompt_refuses_visible_fallback(admin_database, monkeypatch, capsys):
    echoed = []

    def insecure_fallback(_prompt):
        warnings.warn("Cannot control echo on the terminal.", getpass.GetPassWarning)
        echoed.append(True)
        return "synthetic fallback password"

    monkeypatch.setattr(admin.getpass, "getpass", insecure_fallback)
    assert admin.main(["reset-password", "--email", _EMAIL]) != 0
    assert not echoed
    assert capsys.readouterr().err


def test_password_reset_for_missing_email_fails_cleanly(admin_database, monkeypatch, capsys):
    monkeypatch.setattr(admin.getpass, "getpass", lambda _prompt: "synthetic password")
    assert admin.main(["reset-password", "--email", _EMAIL]) != 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert _EMAIL not in captured.err


def test_after_restore_dry_run_and_bad_file_leave_data_untouched(
    mail_client, admin_database, tmp_path, capsys,
):
    account_id, existing = _register(mail_client, _EMAIL)
    before = _snapshot(admin_database)
    missing = str(uuid4())
    ids_file = tmp_path / "deleted.txt"
    ids_file.write_text(f"{account_id}\n{missing}\n", encoding="utf-8")
    command = ["after-restore", "--deleted-ids", str(ids_file)]
    assert admin.main(command) == 0
    captured = capsys.readouterr()
    assert captured.out.startswith("Dry run")
    assert "accounts to erase 1" in captured.out
    assert "new deleted records 1" in captured.out
    assert account_id not in captured.out
    assert missing not in captured.out
    assert captured.err == ""
    assert _snapshot(admin_database) == before

    ids_file.write_text(f"{account_id}\nmalformed account id\n{missing}\n", encoding="utf-8")
    assert admin.main([*command, "--apply"]) != 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "one UUID per line" in captured.err
    assert "malformed account id" not in captured.err
    assert _snapshot(admin_database) == before
    assert _redeem(mail_client, existing).status_code == 200


def test_after_restore_applies_erasure_and_invalidates_all_old_credentials(
    mail_client, admin_database, clock, tmp_path, capsys,
):
    survivor, old_redeemed = _register(mail_client, _EMAIL)
    erased_email = "erase-on-restore@example.com"
    erased, erased_token = _register(mail_client, erased_email)
    earlier_deleted = str(uuid4())
    with transaction(admin_database, write=True) as db:
        db.add(Account(
            id=earlier_deleted, state="deleted", created_at=clock.now(), deleted_at=clock.now(), session_version=9,
        ))
    pending_login = _login(mail_client, _EMAIL, _OLD_KEY)
    assert pending_login.status_code == 201, pending_login.text
    confirmation = mail_client.post("/v1/confirmations", json={
        "account_id": survivor, "auth_key": _OLD_KEY, "client_id": _CLIENT_ID,
        "action": "space.remove_member", "resource": {"space_id": 1, "member_id": 2},
    })
    assert confirmation.status_code == 201, confirmation.text
    pending_email = mail_client.post("/v1/account/email", json={
        "account_id": survivor, "auth_key": _OLD_KEY, "new_email": "restore-pending@example.com",
    })
    assert pending_email.status_code == 202, pending_email.text
    delivery = mail_client.app.state.delivery
    delivery_counts = len(delivery.emails), len(delivery.notifications)

    missing = str(uuid4())
    ids_file = tmp_path / "deleted.txt"
    ids_file.write_text(f"{erased}\n{missing}\n{erased}\n", encoding="utf-8")
    assert admin.main(["after-restore", "--deleted-ids", str(ids_file), "--apply"]) == 0
    captured = capsys.readouterr()
    assert captured.out.startswith("Applied")
    for count in (
        "account versions 3", "unused email codes 1", "unused grants 2",
        "accounts to erase 1", "new deleted records 1",
    ):
        assert count in captured.out
    for private in (_EMAIL, erased_email, survivor, erased, missing, _DISPLAY_NAME):
        assert private not in captured.out
    assert captured.err == ""
    assert (len(delivery.emails), len(delivery.notifications)) == delivery_counts

    with transaction(admin_database) as db:
        assert db.get(Account, survivor).session_version == 1001
        assert db.get(Account, earlier_deleted).session_version == 1009
        assert db.get(Account, missing).state == "deleted"
        tombstone = db.get(Account, erased)
        assert tombstone.state == "deleted"
        assert tombstone.session_version == 1002
        assert tombstone.deleted_at == clock.now()
        for field in (
            "email", "display_name", "locale", "client_salt", "client_iterations", "auth_hash", "email_verified_at",
        ):
            assert getattr(tombstone, field) is None
        assert db.get(EmailCode, pending_email.json()["change_id"]) is None
        assert list(db.scalars(select(EmailCode.account_id))) == [survivor]
        assert list(db.scalars(select(Grant.account_id))) == [survivor]

    _expect_invalid_grant(_redeem(mail_client, old_redeemed))
    _expect_invalid_grant(_redeem(mail_client, erased_token))
    _expect_invalid_grant(_redeem(mail_client, old_redeemed | {"code": pending_login.json()["code"]}))
    _expect_invalid_grant(_redeem(mail_client, {
        "kind": "confirmation", "code": confirmation.json()["confirmation"], "redemption_id": str(uuid4()),
    }))

    # Advance the issuance limit without a real delay so the erased address can register again.
    clock.advance(61)
    new_account, _ = _register(mail_client, erased_email)
    assert new_account != erased


def test_after_restore_without_deleted_ids(admin_database, capsys):
    assert admin.main(["after-restore"]) == 0
    assert "account versions 0" in capsys.readouterr().out
