"""Grant redemption and account status for authenticated app backends."""

import hmac
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from pydantic import Field, field_validator
from sqlalchemy import select

from account_service.api import grants
from account_service.api.db import transaction
from account_service.api.errors import APIError
from account_service.api.limits import client_ip
from account_service.api.models import Account
from account_service.api.schemas import Input, Key

router = APIRouter(prefix="/internal/v1")


class _Redemption(Input):
    code: Key
    redemption_id: UUID


class _LoginRedemption(_Redemption):
    kind: Literal["login"]
    verifier: Key


class _ConfirmationRedemption(_Redemption):
    kind: Literal["confirmation"]


class _AccountStatusRequest(Input):
    account_ids: Annotated[list[UUID], Field(min_length=1, max_length=500)]

    @field_validator("account_ids")
    @classmethod
    def _unique_ids(cls, account_ids: list[UUID]) -> list[UUID]:
        if len(set(account_ids)) != len(account_ids):
            raise ValueError("Account IDs must be unique")
        return account_ids


def _service_client_id(request: Request) -> str:
    headers = request.headers.getlist("authorization")
    if len(headers) == 1:
        scheme, _, value = headers[0].partition(" ")
        if scheme.lower() == "bearer":
            supplied = value.encode("latin-1")
            matched = None
            for client_id, keys in request.app.state.settings.service_keys.items():
                for key in keys:
                    if hmac.compare_digest(supplied, key):
                        matched = client_id
            if matched is not None:
                return matched

    # A client presenting a valid key remains usable behind the same proxy or NAT.
    request.app.state.limits.charge(
        ("service_key_ip", client_ip(request), 900, 20), code="service_key_locked"
    )
    raise APIError(401, "service_key_invalid", "Invalid service key")


_ServiceClient = Annotated[str, Depends(_service_client_id)]
_RedemptionBody = Annotated[
    _LoginRedemption | _ConfirmationRedemption, Field(discriminator="kind")
]


@router.post("/grants/redeem", operation_id="redeemGrant")
def redeem_grant(body: _RedemptionBody, request: Request, client_id: _ServiceClient):
    state = request.app.state
    with transaction(state.engine, write=True) as db:
        return grants.redeem(
            db,
            kind=body.kind,
            code=body.code,
            verifier=body.verifier if isinstance(body, _LoginRedemption) else None,
            redemption_id=str(body.redemption_id),
            client_id=client_id,
            service_id=state.settings.service_id,
            clock=state.now,
        )


@router.post("/accounts/status", operation_id="getAccountStatus")
def get_account_status(
    body: _AccountStatusRequest, request: Request, _client_id: _ServiceClient
):
    state = request.app.state
    account_ids = [str(account_id) for account_id in body.account_ids]
    with transaction(state.engine) as db:
        rows = db.execute(
            select(Account.id, Account.state, Account.session_version).where(
                Account.id.in_(account_ids)
            )
        ).all()
        found = {row.id: row for row in rows}
        statuses = []
        for account_id in account_ids:
            row = found.get(account_id)
            status = {
                "account_id": account_id,
                "state": row.state if row else "unknown",
            }
            if row is not None and row.state == "active":
                status["session_version"] = row.session_version
            statuses.append(status)
        return {"service_id": state.settings.service_id, "accounts": statuses}
