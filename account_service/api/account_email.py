"""Issue, verify and consume email codes under account and code locks."""

import hmac
import secrets
from datetime import timedelta
from math import ceil
from uuid import uuid4

from account_service.api.db import lock_rows, matching_ids
from account_service.api.errors import APIError
from account_service.api.models import EmailCode

CODE_LIFETIME = timedelta(minutes=10)
MAX_ATTEMPTS = 5


def _code_hash(secret, code_id, code):
    return hmac.digest(secret, (code_id + code).encode("ascii"), "sha256").hex()


def issue_code(db, *, secret, email, purpose, account_id, now):
    column, subject = (EmailCode.account_id, account_id) if purpose == "change_email" else (EmailCode.email, email)
    ids = matching_ids(
        db, EmailCode, column == subject, EmailCode.purpose == purpose,
        EmailCode.used_at.is_(None), EmailCode.expires_at > now,
    )
    for row in lock_rows(db, EmailCode, ids):
        if (
            getattr(row, column.key) == subject and row.purpose == purpose
            and row.used_at is None and row.expires_at > now
        ):
            row.used_at = now
    code_id = str(uuid4())
    code = f"{secrets.randbelow(1_000_000):06d}"
    db.add(EmailCode(
        id=code_id, email=email, purpose=purpose, account_id=account_id,
        code_hash=_code_hash(secret, code_id, code), expires_at=now + CODE_LIFETIME,
    ))
    return code_id, code


def limit_send(limits, email, ip):
    limits.charge(
        ("email_send", email, 60, 1), ("email_send", email, 3600, 5),
        ("email_send_ip", ip, 3600, 20), code="email_code_locked",
    )


def invalid_code():
    return APIError(422, "email_code_invalid", "Invalid, used or expired email verification code")


def current_code(db, purpose, *, email=None, code_id=None):
    column, subject = (EmailCode.id, code_id) if code_id is not None else (EmailCode.email, email)
    ids = matching_ids(db, EmailCode, column == subject, EmailCode.purpose == purpose, EmailCode.used_at.is_(None))
    candidates = (
        row for row in lock_rows(db, EmailCode, ids)
        if getattr(row, column.key) == subject and row.purpose == purpose and row.used_at is None
    )
    return max(candidates, key=lambda row: (row.expires_at, row.id), default=None)


def verify_code(db, *, limits, ip, secret, code, row, subject, account_id, now, account_required=False):
    limits.charge(
        ("email_check", subject, 600, 10), ("email_check_ip", ip, 600, 60),
        code="email_code_locked",
    )
    if row is None or row.expires_at <= now:
        raise invalid_code()
    if row.attempts >= MAX_ATTEMPTS:
        raise APIError(
            429, "email_code_locked", "Too many verification attempts",
            retry_after=ceil((row.expires_at - now).total_seconds()),
        )
    valid = code is not None and hmac.compare_digest(row.code_hash, _code_hash(secret, row.id, code))
    if not valid or (account_required and (account_id is None or row.account_id != account_id)):
        row.attempts += 1
        # This failure must persist the attempt without committing an account mutation.
        db.commit()
        raise invalid_code()
    return row
