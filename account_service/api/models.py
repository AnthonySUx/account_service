"""Database records for the shared account service."""

from datetime import datetime

from sqlalchemy import JSON, CheckConstraint, DateTime, ForeignKey, Index, Integer, String
from sqlalchemy.dialects import mysql
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

_UTC_DATETIME = DateTime().with_variant(mysql.DATETIME(fsp=6), "mysql")
_MYSQL_TABLE = {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4", "mysql_collate": "utf8mb4_bin"}


class Base(DeclarativeBase):
    pass


class Account(Base):
    __tablename__ = "accounts"
    __table_args__ = (
        CheckConstraint(
            "(state = 'active' AND email IS NOT NULL AND display_name IS NOT NULL "
            "AND locale IS NOT NULL AND client_salt IS NOT NULL AND client_iterations IS NOT NULL "
            "AND auth_hash IS NOT NULL AND deleted_at IS NULL) OR "
            "(state = 'deleted' AND email IS NULL AND display_name IS NULL AND locale IS NULL "
            "AND client_salt IS NULL AND client_iterations IS NULL AND auth_hash IS NULL "
            "AND email_verified_at IS NULL AND deleted_at IS NOT NULL)",
            name="ck_accounts_state_fields",
        ),
        CheckConstraint("session_version >= 1", name="ck_accounts_session_version"),
        _MYSQL_TABLE,
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    email: Mapped[str | None] = mapped_column(String(254), unique=True)
    display_name: Mapped[str | None] = mapped_column(String(30))
    locale: Mapped[str | None] = mapped_column(String(5))
    client_salt: Mapped[str | None] = mapped_column(String(22))
    client_iterations: Mapped[int | None]
    auth_hash: Mapped[str | None] = mapped_column(String(128))
    email_verified_at: Mapped[datetime | None] = mapped_column(_UTC_DATETIME)
    session_version: Mapped[int] = mapped_column(default=1, server_default="1")
    state: Mapped[str] = mapped_column(String(7))
    created_at: Mapped[datetime] = mapped_column(_UTC_DATETIME)
    deleted_at: Mapped[datetime | None] = mapped_column(_UTC_DATETIME)


class EmailCode(Base):
    __tablename__ = "email_codes"
    __table_args__ = (
        CheckConstraint("purpose IN ('register', 'reset', 'change_email')", name="ck_email_codes_purpose"),
        Index("ix_email_codes_email_purpose_used", "email", "purpose", "used_at"),
        Index("ix_email_codes_account_purpose_used", "account_id", "purpose", "used_at"),
        _MYSQL_TABLE,
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    purpose: Mapped[str] = mapped_column(String(16))
    email: Mapped[str] = mapped_column(String(254))
    account_id: Mapped[str | None] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"))
    code_hash: Mapped[str] = mapped_column(String(64))
    attempts: Mapped[int] = mapped_column(default=0, server_default="0")
    expires_at: Mapped[datetime] = mapped_column(_UTC_DATETIME, index=True)
    used_at: Mapped[datetime | None] = mapped_column(_UTC_DATETIME)


class Grant(Base):
    __tablename__ = "grants"
    __table_args__ = (
        CheckConstraint(
            "(kind = 'login' AND challenge IS NOT NULL AND action IS NULL AND resource IS NULL) OR "
            "(kind = 'confirmation' AND challenge IS NULL AND action IS NOT NULL AND resource IS NOT NULL)",
            name="ck_grants_kind_fields",
        ),
        CheckConstraint(
            "(redemption_id IS NULL AND redeemed_at IS NULL) OR "
            "(redemption_id IS NOT NULL AND redeemed_at IS NOT NULL)",
            name="ck_grants_redemption",
        ),
        _MYSQL_TABLE,
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    code_hash: Mapped[str] = mapped_column(String(64), unique=True)
    kind: Mapped[str] = mapped_column(String(12))
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), index=True)
    client_id: Mapped[str] = mapped_column(String(16))
    session_version: Mapped[int]
    challenge: Mapped[str | None] = mapped_column(String(43))
    action: Mapped[str | None] = mapped_column(String(64))
    resource: Mapped[dict[str, int] | None] = mapped_column(JSON(none_as_null=True))
    expires_at: Mapped[datetime] = mapped_column(_UTC_DATETIME, index=True)
    redemption_id: Mapped[str | None] = mapped_column(String(36))
    redeemed_at: Mapped[datetime | None] = mapped_column(_UTC_DATETIME)


class AccountEvent(Base):
    __tablename__ = "account_events"
    __table_args__ = _MYSQL_TABLE

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), index=True)
    action: Mapped[str] = mapped_column(String(48))
    client_id: Mapped[str | None] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(_UTC_DATETIME, index=True)
