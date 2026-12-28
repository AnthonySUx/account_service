"""Request types shared by the account routes."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints

_EMAIL_ATOM = r"[A-Za-z0-9!#$%&'*+/=?^_\x60{|}~-]+"
_DOMAIN_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"


def _check_local_part(value: str) -> str:
    if len(value.partition("@")[0]) > 64:
        raise ValueError("Invalid email address")
    return value


Email = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, to_lower=True, max_length=254,
        pattern=rf"^{_EMAIL_ATOM}(?:\.{_EMAIL_ATOM})*@{_DOMAIN_LABEL}(?:\.{_DOMAIN_LABEL})+$",
    ),
    AfterValidator(_check_local_part),
]
Locale = Literal["zh-CN", "en"]
ClientID = Literal["stock_manager", "pet_manager"]
Key = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{43}$")]
Salt = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{22}$")]
Code = Annotated[str, StringConstraints(pattern=r"^[0-9]{6}$")]
DisplayName = Annotated[str, StringConstraints(min_length=1, max_length=30)]
SQLInteger = Annotated[int, Field(strict=True, ge=1, le=2147483647)]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class EmailInput(Input):
    email: Email


class IDInput(Input):
    account_id: UUID


class CodeRequest(EmailInput):
    purpose: Literal["register", "reset"]
    locale: Locale


class LoginInput(EmailInput):
    auth_key: Key
    locale: Locale
    client_id: ClientID
    challenge: Key


class RegisterInput(LoginInput):
    salt: Salt
    display_name: DisplayName
    email_code: Code = Field(default=None)


class ResetInput(EmailInput):
    email_code: Code
    salt: Salt
    auth_key: Key
    client_id: ClientID
    challenge: Key


class AuthenticatedInput(IDInput):
    auth_key: Key


class PasswordInput(AuthenticatedInput):
    current_auth_key: Key
    salt: Salt
    client_id: ClientID
    challenge: Key


class ChangeEmailInput(AuthenticatedInput):
    new_email: Email


class ConfirmEmailInput(Input):
    change_id: UUID
    email_code: Code


class Resource(Input):
    space_id: SQLInteger
    member_id: SQLInteger


class ConfirmationInput(AuthenticatedInput):
    client_id: ClientID
    action: Literal["space.remove_member"]
    resource: Resource
