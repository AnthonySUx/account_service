"""Public account service endpoints."""

import hmac
from uuid import uuid4

from fastapi import APIRouter, Request, Response
from sqlalchemy import select, text

from account_service import __version__
from account_service.api import account_email as codes
from account_service.api import account_services as service
from account_service.api import grants
from account_service.api.auth_kdf import SALT_BYTES, encode_base64url
from account_service.api.db import transaction
from account_service.api.email_delivery import AccountEmail
from account_service.api.errors import APIError
from account_service.api.limits import client_ip
from account_service.api.models import Account, EmailCode
from account_service.api.schemas import (
    AuthenticatedInput,
    ChangeEmailInput,
    CodeRequest,
    ConfirmationInput,
    ConfirmEmailInput,
    EmailInput,
    IDInput,
    LoginInput,
    PasswordInput,
    RegisterInput,
    ResetInput,
)

router = APIRouter()


@router.get("/health")
def health(request: Request):
    with transaction(request.app.state.engine) as db:
        db.execute(text("SELECT 1"))
    return {"status": "ok", "version": __version__}


@router.get("/v1/config")
def config(request: Request):
    settings = request.app.state.settings
    return {
        "service_id": settings.service_id,
        "email_verification": settings.email_delivery.mode != "disabled",
        "client_iterations": settings.client_iterations,
    }


@router.post("/v1/prelogin")
def prelogin(body: EmailInput | IDInput, request: Request):
    state = request.app.state
    state.limits.charge(("prelogin_ip", client_ip(request), 900, 100), code="login_locked")
    if isinstance(body, EmailInput):
        predicate = Account.email == body.email
        subject = f"prelogin:{body.email}"
    else:
        predicate = Account.id == str(body.account_id)
        subject = f"prelogin:id:{body.account_id}"
    with transaction(state.engine) as db:
        account = db.scalar(select(Account).where(predicate, Account.state == "active"))
        if account is not None:
            return {"salt": account.client_salt, "iterations": account.client_iterations}
    salt = hmac.digest(state.settings.auth_secret, subject.encode(), "sha256")[:SALT_BYTES]
    return {"salt": encode_base64url(salt), "iterations": state.settings.client_iterations}


def _require_email(state):
    if state.settings.email_delivery.mode == "disabled":
        raise APIError(409, "email_disabled", "Email delivery is disabled")


@router.post("/v1/email-codes", status_code=202, response_class=Response)
def send_code(body: CodeRequest, request: Request):
    state = request.app.state
    _require_email(state)
    codes.limit_send(state.limits, body.email, client_ip(request))
    with transaction(state.engine, write=True) as db:
        account = service.lock_email_account(db, body.email)
        account_id = account.id if account is not None else None
        _, code = codes.issue_code(
            db, secret=state.settings.auth_secret, email=body.email, purpose=body.purpose,
            account_id=account_id, now=state.now(),
        )
        if body.purpose == "register" and account is not None:
            notice = AccountEmail("register_existing", body.email, body.locale)
        else:
            notice = AccountEmail(body.purpose, body.email, body.locale, code)
    state.delivery.enqueue_email(notice)


def _verify(db, state, request, *, code, row, subject, account_id, account_required=False):
    return codes.verify_code(
        db, limits=state.limits, ip=client_ip(request), secret=state.settings.auth_secret,
        code=code, row=row, subject=subject, account_id=account_id, now=state.now(),
        account_required=account_required,
    )


@router.post("/v1/register", status_code=201)
def register(body: RegisterInput, request: Request):
    state = request.app.state
    service.require_client(state.settings, body.client_id)
    with transaction(state.engine, write=True) as db:
        email_match = Account.email == body.email
        if service.lock_email_account(db, body.email) is not None:
            raise service.email_taken()
        now = state.now()
        row = None
        if state.settings.email_delivery.mode != "disabled":
            row = codes.current_code(db, "register", EmailCode.email == body.email)
            # In MySQL another registration can commit while waiting for its code row.
            if row is None and db.scalar(select(Account.id).where(email_match)) is not None:
                raise service.email_taken()
            row = _verify(
                db, state, request, code=body.email_code, row=row, subject=body.email, account_id=None,
            )
        account = Account(
            id=str(uuid4()), email=body.email, display_name=body.display_name, locale=body.locale,
            client_iterations=state.settings.client_iterations, email_verified_at=now if row else None,
            session_version=1, state="active", created_at=now,
        )
        service.set_credential(account, body.salt, body.auth_key)
        db.add(account)
        service.flush_email(db)
        if row is not None:
            row.used_at = now
            row.account_id = account.id
        result = grants.issue_login(db, account, body.client_id, body.challenge, state.now())
        service.record_event(db, account, "register", now, body.client_id)
    return result


@router.post("/v1/login", status_code=201)
def login(body: LoginInput, request: Request):
    state = request.app.state
    service.require_client(state.settings, body.client_id)
    with state.limits.login_attempt(body.email, client_ip(request)):
        key = service.parse_key(body.auth_key)
        with transaction(state.engine, write=True) as db:
            account = service.lock_email_account(db, body.email)
            if not service.verify_key(key, account):
                raise APIError(401, "login_invalid", "Invalid login credentials")
            now = state.now()
            account.locale = body.locale
            notice = AccountEmail("new_device", account.email, body.locale, client_id=body.client_id)
            result = grants.issue_login(db, account, body.client_id, body.challenge, now)
            service.record_event(db, account, "login", now, body.client_id)
    state.delivery.enqueue_email(notice)
    return result


@router.post("/v1/password-reset", status_code=201)
def reset_password(body: ResetInput, request: Request):
    state = request.app.state
    _require_email(state)
    service.require_client(state.settings, body.client_id)
    with transaction(state.engine, write=True) as db:
        account = service.lock_email_account(db, body.email)
        row = codes.current_code(db, "reset", EmailCode.email == body.email)
        _verify(
            db, state, request, code=body.email_code, row=row, subject=body.email,
            account_id=account.id if account is not None else None, account_required=True,
        )
        service.set_credential(account, body.salt, body.auth_key)
        now = state.now()
        row.used_at = now
        account.email_verified_at = now
        service.bump_session(db, account, now)
        result = grants.issue_login(db, account, body.client_id, body.challenge, now)
        service.record_event(db, account, "password_reset", now, body.client_id)
        notice = AccountEmail("password_reset", account.email, account.locale)
        account_id = account.id
    state.delivery.enqueue_notification(account_id)
    state.delivery.enqueue_email(notice)
    return result


def _confirm(db, state, request, account_id, key):
    return service.confirm_key(db, str(account_id), key, state.limits, client_ip(request))


@router.post("/v1/account/password", status_code=201)
def change_password(body: PasswordInput, request: Request):
    state = request.app.state
    service.require_client(state.settings, body.client_id)
    with transaction(state.engine, write=True) as db:
        account = _confirm(db, state, request, body.account_id, body.current_auth_key)
        service.set_credential(account, body.salt, body.auth_key)
        now = state.now()
        service.bump_session(db, account, now)
        result = grants.issue_login(db, account, body.client_id, body.challenge, now)
        service.record_event(db, account, "password_change", now, body.client_id)
        notice = AccountEmail("password_changed", account.email, account.locale)
    state.delivery.enqueue_notification(str(body.account_id))
    state.delivery.enqueue_email(notice)
    return result


@router.post("/v1/account/email", status_code=202)
def change_email(body: ChangeEmailInput, request: Request):
    state = request.app.state
    _require_email(state)
    with transaction(state.engine, write=True) as db:
        account = _confirm(db, state, request, body.account_id, body.auth_key)
        codes.limit_send(state.limits, body.new_email, client_ip(request))
        change_id, code = codes.issue_code(
            db, secret=state.settings.auth_secret, email=body.new_email, purpose="change_email",
            account_id=account.id, now=state.now(),
        )
        notice = AccountEmail("change_email", body.new_email, account.locale, code)
    state.delivery.enqueue_email(notice)
    return {"change_id": change_id}


@router.post("/v1/account/email/confirm", status_code=204, response_class=Response)
def confirm_email(body: ConfirmEmailInput, request: Request):
    state = request.app.state
    _require_email(state)
    change_id = str(body.change_id)
    with transaction(state.engine, write=True) as db:
        account_id = db.scalar(select(EmailCode.account_id).where(
            EmailCode.id == change_id, EmailCode.purpose == "change_email",
        ))
        account = service.lock_account(db, Account.id == account_id) if account_id else None
        row = None
        if account is not None and account.state == "active":
            row = codes.current_code(db, "change_email", EmailCode.id == change_id)
        verified = _verify(
            db, state, request, code=body.email_code, row=row, subject=change_id,
            account_id=account_id, account_required=True,
        )
        now = state.now()
        old_email = account.email
        new_email = verified.email
        if new_email != old_email and db.scalar(select(Account.id).where(Account.email == new_email)):
            raise service.email_taken()
        account.email = new_email
        account.email_verified_at = now
        service.flush_email(db)
        verified.used_at = now
        service.record_event(db, account, "email_change", now)
        notice = AccountEmail("email_changed", old_email, account.locale)
    if old_email != new_email:
        state.delivery.enqueue_email(notice)


@router.post("/v1/account/sign-out-everywhere", status_code=204, response_class=Response)
def sign_out(body: AuthenticatedInput, request: Request):
    state = request.app.state
    with transaction(state.engine, write=True) as db:
        account = _confirm(db, state, request, body.account_id, body.auth_key)
        now = state.now()
        service.bump_session(db, account, now)
        service.record_event(db, account, "sign_out_everywhere", now)
    state.delivery.enqueue_notification(str(body.account_id))


@router.post("/v1/account/delete", status_code=204, response_class=Response)
def delete_account(body: AuthenticatedInput, request: Request):
    state = request.app.state
    with transaction(state.engine, write=True) as db:
        account = _confirm(db, state, request, body.account_id, body.auth_key)
        now = state.now()
        service.delete_account(db, account, now)
        service.record_event(db, account, "delete", now)
    state.delivery.enqueue_notification(str(body.account_id))


@router.post("/v1/confirmations", status_code=201)
def create_confirmation(body: ConfirmationInput, request: Request):
    state = request.app.state
    service.require_client(state.settings, body.client_id)
    with transaction(state.engine, write=True) as db:
        account = _confirm(db, state, request, body.account_id, body.auth_key)
        return grants.issue_confirmation(
            db, account, body.client_id, body.action, body.resource.model_dump(), state.now(),
        )
