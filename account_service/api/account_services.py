"""Credential verification and account lifecycle operations."""

import hashlib
import hmac
import secrets
import sqlite3
from threading import BoundedSemaphore

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from account_service.api.auth_kdf import KEY_BYTES, SALT_BYTES, decode_base64url, encode_base64url
from account_service.api.db import lock_rows, matching_ids
from account_service.api.errors import APIError
from account_service.api.models import Account, AccountEvent, EmailCode, Grant

_SCRYPT_N = 2**14
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_SLOTS = BoundedSemaphore(4)
_DUMMY_HASH = (
    f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}$"
    f"{encode_base64url(bytes(SALT_BYTES))}${encode_base64url(bytes(KEY_BYTES))}"
)


def invalid_key() -> APIError:
    return APIError(422, "auth_key_invalid", "Invalid authentication key or salt")


def parse_key(value: str, *, size: int = KEY_BYTES) -> bytes:
    try:
        return decode_base64url(value, size)
    except ValueError:
        raise invalid_key() from None


def _scrypt(key, salt, n, r, p):
    with _SCRYPT_SLOTS:
        return hashlib.scrypt(key, salt=salt, n=n, r=r, p=p, dklen=KEY_BYTES)


def hash_key(key: bytes) -> str:
    salt = secrets.token_bytes(SALT_BYTES)
    digest = _scrypt(key, salt, _SCRYPT_N, _SCRYPT_R, _SCRYPT_P)
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${encode_base64url(salt)}${encode_base64url(digest)}"


def verify_key(key: bytes, account: Account | None) -> bool:
    active = account is not None and account.state == "active"
    stored = account.auth_hash if active else _DUMMY_HASH
    _, n, r, p, salt, digest = stored.split("$")
    actual = _scrypt(key, decode_base64url(salt, SALT_BYTES), int(n), int(r), int(p))
    matches = hmac.compare_digest(actual, decode_base64url(digest, KEY_BYTES))
    return active and matches


def lock_account(db, predicate) -> Account | None:
    return db.scalar(
        select(Account).where(predicate).with_for_update().execution_options(populate_existing=True)
    )


def lock_email_account(db, email) -> Account | None:
    # Use the primary key for every account lock, even for email lookups.
    account_id = db.scalar(select(Account.id).where(Account.email == email))
    if account_id is None:
        return None
    account = lock_account(db, Account.id == account_id)
    if account is not None and account.email == email:
        return account
    return None


def confirm_key(db, account_id, key, limits, ip) -> Account:
    with limits.confirmation_attempt(account_id, ip):
        parsed = parse_key(key)
        account = lock_account(db, Account.id == account_id)
        if not verify_key(parsed, account):
            raise invalid_key()
    return account


def require_client(settings, client_id):
    if client_id not in settings.service_keys:
        raise APIError(422, "validation_error", "Invalid request")


def email_taken() -> APIError:
    return APIError(409, "email_taken", "Email address is already in use")


def flush_email(db):
    try:
        db.flush()
    except IntegrityError as error:
        original = error.orig
        sqlite_email = (
            getattr(original, "sqlite_errorcode", None) == sqlite3.SQLITE_CONSTRAINT_UNIQUE
            and "accounts.email" in str(original)
        )
        mysql_email = original.args[:1] == (1062,) and "email" in str(original).rsplit("for key", 1)[-1]
        if sqlite_email or mysql_email:
            raise email_taken() from None
        raise


def set_credential(account, salt, key):
    parse_key(salt, size=SALT_BYTES)
    if account.client_salt == salt:
        raise invalid_key()
    account.auth_hash = hash_key(parse_key(key))
    account.client_salt = salt


def bump_session(db, account, now):
    account.session_version += 1
    ids = matching_ids(
        db, EmailCode, EmailCode.account_id == account.id,
        EmailCode.purpose == "change_email", EmailCode.used_at.is_(None),
    )
    for row in lock_rows(db, EmailCode, ids):
        if row.account_id == account.id and row.purpose == "change_email" and row.used_at is None:
            row.used_at = now


def delete_account(db, account, now):
    by_account = EmailCode.account_id == account.id
    by_address = EmailCode.account_id.is_(None) & (EmailCode.email == account.email)
    ids = matching_ids(db, EmailCode, by_account | by_address)
    for row in lock_rows(db, EmailCode, ids):
        if row.account_id == account.id or (row.account_id is None and row.email == account.email):
            db.delete(row)
    ids = matching_ids(db, Grant, Grant.account_id == account.id)
    for row in lock_rows(db, Grant, ids):
        if row.account_id == account.id:
            db.delete(row)
    account.state = "deleted"
    account.deleted_at = now
    account.session_version += 1
    account.email = None
    account.display_name = None
    account.locale = None
    account.client_salt = None
    account.client_iterations = None
    account.auth_hash = None
    account.email_verified_at = None


def record_event(db, account, action, now, client_id=None):
    db.add(AccountEvent(account_id=account.id, action=action, client_id=client_id, created_at=now))
