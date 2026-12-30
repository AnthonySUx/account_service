"""Localized account email and SMTP transport."""

import logging
import os
import smtplib
import ssl
from collections.abc import Mapping
from dataclasses import dataclass, field
from email.errors import MessageError
from email.headerregistry import Address
from email.message import EmailMessage
from html import escape

logger = logging.getLogger(__name__)

_ACCOUNT_EN = "Stock Manager / Pet Manager account"
_ACCOUNT_ZH = "Stock Manager / Pet Manager 账号"
_APP_NAMES = {"stock_manager": "Stock Manager", "pet_manager": "Pet Manager"}
_COPY = {
    "register": (
        ("Verify your email", f"Your sign-up code for your {_ACCOUNT_EN} is {{code}}. It expires in 10 minutes."),
        ("验证邮箱", f"你的{_ACCOUNT_ZH}注册验证码是 {{code}}，10 分钟内有效。"),
    ),
    "register_existing": (
        ("Sign-up attempt", f"Someone tried to sign up for a {_ACCOUNT_EN} with your email address."),
        ("注册尝试", f"有人尝试使用你的邮箱地址注册{_ACCOUNT_ZH}。"),
    ),
    "reset": (
        ("Password reset request",
         f"If you have a {_ACCOUNT_EN}, use code {{code}} to reset your password. It expires in 10 minutes."),
        ("密码重置请求", f"如果你有{_ACCOUNT_ZH}，请使用验证码 {{code}} 重置密码。验证码 10 分钟内有效。"),
    ),
    "change_email": (
        ("Verify your new email",
         f"Your email change code for your {_ACCOUNT_EN} is {{code}}. It expires in 10 minutes."),
        ("验证新邮箱", f"你的{_ACCOUNT_ZH}邮箱更换验证码是 {{code}}，10 分钟内有效。"),
    ),
    "email_changed": (
        ("Email address changed", f"The email address on your {_ACCOUNT_EN} was changed."),
        ("邮箱地址已更换", f"你的{_ACCOUNT_ZH}邮箱地址已更换。"),
    ),
    "new_device": (
        ("New sign-in", f"Someone signed in to {{app}} with your {_ACCOUNT_EN}."),
        ("新登录", f"你的{_ACCOUNT_ZH}刚刚登录了 {{app}}。"),
    ),
    "password_changed": (
        ("Password changed", f"The password for your {_ACCOUNT_EN} was changed."),
        ("密码已更改", f"你的{_ACCOUNT_ZH}密码已更改。"),
    ),
    "password_reset": (
        ("Password reset", f"The password for your {_ACCOUNT_EN} was reset and earlier sessions were revoked."),
        ("密码已重置", f"你的{_ACCOUNT_ZH}密码已重置，之前的会话已注销。"),
    ),
}


@dataclass(frozen=True, slots=True)
class AccountEmail:
    kind: str
    recipient: str = field(repr=False)
    locale: str
    code: str | None = field(default=None, repr=False)
    client_id: str | None = None

    def build_message(self, sender: Address) -> EmailMessage:
        subject, template = _COPY[self.kind][0 if self.locale == "en" else 1]
        body = template.format(code=self.code, app=_APP_NAMES[self.client_id] if self.kind == "new_device" else "")
        message = EmailMessage()
        message["From"] = sender
        message["To"] = Address(addr_spec=self.recipient)
        message["Subject"] = subject
        message.set_content(body)
        message.add_alternative(f"<p>{escape(body)}</p>", subtype="html")
        return message


@dataclass(frozen=True, slots=True)
class EmailDelivery:
    mode: str
    sender: Address | None = field(default=None, repr=False)
    host: str = field(default="", repr=False)
    port: int = field(default=587, repr=False)
    user: str = field(default="", repr=False)
    password: str = field(default="", repr=False)
    starttls: bool = field(default=True, repr=False)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "EmailDelivery":
        env = os.environ if env is None else env
        mode = env.get("EMAIL_DELIVERY", "").strip().lower()
        if mode in ("log", "disabled"):
            return cls(mode)
        if mode != "smtp":
            raise RuntimeError("EMAIL_DELIVERY must be smtp, log, or disabled")
        try:
            sender = Address(addr_spec=env.get("EMAIL_FROM", "").strip())
        except (ValueError, MessageError, IndexError):
            raise RuntimeError("EMAIL_FROM must be a valid sender address in smtp mode") from None
        host = env.get("SMTP_HOST", "").strip()
        if not host or any(char.isspace() or ord(char) < 32 for char in host):
            raise RuntimeError("SMTP_HOST must be a valid hostname in smtp mode")
        try:
            port = int(env.get("SMTP_PORT", "587"))
            if not 1 <= port <= 65535:
                raise ValueError
        except ValueError:
            raise RuntimeError("SMTP_PORT must be an integer between 1 and 65535") from None
        user = env.get("SMTP_USER", "").strip()
        password = env.get("SMTP_PASSWORD", "")
        if bool(user) != bool(password):
            raise RuntimeError("SMTP_USER and SMTP_PASSWORD must be set together")
        raw_tls = env.get("SMTP_STARTTLS", "true").strip().lower()
        if raw_tls not in ("true", "false"):
            raise RuntimeError("SMTP_STARTTLS must be true or false")
        return cls(mode, sender, host, port, user, password, raw_tls == "true")

    def send(self, email: AccountEmail) -> None:
        if self.mode == "disabled":
            return
        if self.mode == "log":
            if email.code is None:
                logger.info("Development account email: %s", email.kind)
            else:
                logger.info("Development email verification code: %s", email.code)
            return
        message = email.build_message(self.sender)
        tls = ssl.create_default_context()
        if self.port == 465 and not self.starttls:
            connection = smtplib.SMTP_SSL(self.host, self.port, timeout=10, context=tls)
        else:
            connection = smtplib.SMTP(self.host, self.port, timeout=10)
        with connection as smtp:
            if self.starttls:
                smtp.starttls(context=tls)
            if self.user:
                smtp.login(self.user, self.password)
            smtp.send_message(message)


def deliver(delivery: EmailDelivery, email: AccountEmail) -> None:
    try:
        delivery.send(email)
    except Exception:
        logger.warning("Account email delivery failed")
