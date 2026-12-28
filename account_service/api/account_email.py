"""Issue, verify and consume email codes under account and code locks."""

import hmac
import secrets
from datetime import timedelta
from math import ceil
from uuid import uuid4

from sqlalchemy import select, update

from account_service.api.errors import APIError
from account_service.api.models import EmailCode

CODE_LIFETIME = timedelta(minutes=10)
MAX_ATTEMPTS = 5


def _code_hash(secret, code_id, code):
    return hmac.digest(secret, (code_id + code).encode("ascii"), "sha256").hex()


def issue_code(db, *, secret, email, purpose, account_id, now):
    target = EmailCode.account_id == account_id if purpose == "change_email" else EmailCode.email == email
    db.execute(update(EmailCode).where(
        target, EmailCode.purpose == purpose, EmailCode.used_at.is_(None),
    ).values(used_at=now))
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


def current_code(db, purpose, predicate):
    return db.scalar(
        select(EmailCode).where(
            predicate, EmailCode.purpose == purpose, EmailCode.used_at.is_(None),
        ).order_by(EmailCode.expires_at.desc(), EmailCode.id.desc()).limit(1)
        .with_for_update().execution_options(populate_existing=True)
    )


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
    if not valid or row.account_id != account_id or (account_required and account_id is None):
        row.attempts += 1
        # This failure must persist the attempt without committing an account mutation.
        db.commit()
        raise invalid_code()
    return row
