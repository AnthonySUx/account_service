"""Short-lived credentials issued by the account service to app backends."""

import base64
import hashlib
import hmac
import secrets
from collections.abc import Callable
from datetime import datetime, timedelta
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from account_service.api.errors import APIError
from account_service.api.models import Account, Grant

LOGIN_LIFETIME = timedelta(seconds=60)
CONFIRMATION_LIFETIME = timedelta(minutes=5)


def _digest(code: str) -> str:
    return hashlib.sha256(code.encode("ascii")).hexdigest()


def _issue(
    db: Session,
    account: Account,
    client_id: str,
    kind: str,
    expires_at: datetime,
    **fields,
) -> str:
    code = secrets.token_urlsafe(32)
    db.add(
        Grant(
            id=str(uuid4()),
            code_hash=_digest(code),
            kind=kind,
            account_id=account.id,
            client_id=client_id,
            session_version=account.session_version,
            expires_at=expires_at,
            **fields,
        )
    )
    return code


def issue_login(
    db: Session, account: Account, client_id: str, challenge: str, now: datetime
) -> dict[str, str]:
    expires_at = now + LOGIN_LIFETIME
    code = _issue(db, account, client_id, "login", expires_at, challenge=challenge)
    return {"code": code, "expires_at": expires_at.isoformat() + "Z"}


def issue_confirmation(
    db: Session,
    account: Account,
    client_id: str,
    action: str,
    resource: dict[str, int],
    now: datetime,
) -> dict[str, str]:
    expires_at = now + CONFIRMATION_LIFETIME
    code = _issue(
        db,
        account,
        client_id,
        "confirmation",
        expires_at,
        action=action,
        resource=resource,
    )
    return {"confirmation": code, "expires_at": expires_at.isoformat() + "Z"}


def _invalid_grant() -> APIError:
    return APIError(403, "grant_invalid", "Invalid grant")


def _matches_verifier(challenge: str, verifier: str) -> bool:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    encoded = base64.urlsafe_b64encode(digest).rstrip(b"=")
    return hmac.compare_digest(challenge.encode("ascii"), encoded)


def redeem(
    db: Session,
    *,
    kind: str,
    code: str,
    verifier: str | None,
    redemption_id: str,
    client_id: str,
    service_id: str,
    clock: Callable[[], datetime],
) -> dict[str, object]:
    code_hash = _digest(code)
    target = db.execute(select(Grant.id, Grant.account_id).where(Grant.code_hash == code_hash)).one_or_none()
    if target is None:
        raise _invalid_grant()
    grant_id, account_id = target

    # Account changes take the same lock before changing or deleting grants.
    account = db.scalar(
        select(Account).where(Account.id == account_id).with_for_update()
    )
    if account is None or account.state != "active":
        raise _invalid_grant()
    grant = db.get(Grant, grant_id, with_for_update=True, populate_existing=True)
    now = clock()
    if (
        grant is None
        or grant.code_hash != code_hash
        or grant.account_id != account_id
        or grant.kind != kind
        or grant.client_id != client_id
        or grant.expires_at <= now
        or grant.session_version != account.session_version
        or (
            kind == "login"
            and (
                grant.challenge is None
                or verifier is None
                or not _matches_verifier(grant.challenge, verifier)
            )
        )
        or grant.redemption_id not in (None, redemption_id)
    ):
        raise _invalid_grant()
    if grant.redemption_id is None:
        grant.redemption_id = redemption_id
        grant.redeemed_at = now

    result: dict[str, object] = {
        "service_id": service_id,
        "kind": kind,
        "account_id": account_id,
        "session_version": account.session_version,
    }
    if kind == "login":
        result.update(display_name=account.display_name, locale=account.locale)
    else:
        result.update(action=grant.action, resource=grant.resource)
    return result
