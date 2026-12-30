"""Create account service tables."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

_UTC_DATETIME = sa.DateTime().with_variant(mysql.DATETIME(fsp=6), "mysql")
_MYSQL_TABLE = {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4", "mysql_collate": "utf8mb4_bin"}


def upgrade() -> None:
    op.create_table(
        "accounts",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("email", sa.String(254), unique=True),
        sa.Column("display_name", sa.String(30)),
        sa.Column("locale", sa.String(5)),
        sa.Column("client_salt", sa.String(22)),
        sa.Column("client_iterations", sa.Integer()),
        sa.Column("auth_hash", sa.String(128)),
        sa.Column("email_verified_at", _UTC_DATETIME),
        sa.Column("session_version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("state", sa.String(7), nullable=False),
        sa.Column("created_at", _UTC_DATETIME, nullable=False),
        sa.Column("deleted_at", _UTC_DATETIME),
        sa.CheckConstraint(
            "(state = 'active' AND email IS NOT NULL AND display_name IS NOT NULL "
            "AND locale IS NOT NULL AND client_salt IS NOT NULL AND client_iterations IS NOT NULL "
            "AND auth_hash IS NOT NULL AND deleted_at IS NULL) OR "
            "(state = 'deleted' AND email IS NULL AND display_name IS NULL AND locale IS NULL "
            "AND client_salt IS NULL AND client_iterations IS NULL AND auth_hash IS NULL "
            "AND email_verified_at IS NULL AND deleted_at IS NOT NULL)",
            name="ck_accounts_state_fields",
        ),
        sa.CheckConstraint("session_version >= 1", name="ck_accounts_session_version"),
        **_MYSQL_TABLE,
    )
    op.create_table(
        "email_codes",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("purpose", sa.String(16), nullable=False),
        sa.Column("email", sa.String(254), nullable=False),
        sa.Column("account_id", sa.String(36), sa.ForeignKey("accounts.id", ondelete="CASCADE")),
        sa.Column("code_hash", sa.String(64), nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("expires_at", _UTC_DATETIME, nullable=False),
        sa.Column("used_at", _UTC_DATETIME),
        sa.CheckConstraint("purpose IN ('register', 'reset', 'change_email')", name="ck_email_codes_purpose"),
        **_MYSQL_TABLE,
    )
    op.create_index("ix_email_codes_account_purpose_used", "email_codes", ["account_id", "purpose", "used_at"])
    op.create_index("ix_email_codes_email_purpose_used", "email_codes", ["email", "purpose", "used_at"])
    op.create_index("ix_email_codes_expires_at", "email_codes", ["expires_at"])

    op.create_table(
        "grants",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("code_hash", sa.String(64), unique=True, nullable=False),
        sa.Column("kind", sa.String(12), nullable=False),
        sa.Column("account_id", sa.String(36), sa.ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("client_id", sa.String(16), nullable=False),
        sa.Column("session_version", sa.Integer(), nullable=False),
        sa.Column("challenge", sa.String(43)),
        sa.Column("action", sa.String(64)),
        sa.Column("resource", sa.JSON(none_as_null=True)),
        sa.Column("expires_at", _UTC_DATETIME, nullable=False),
        sa.Column("redemption_id", sa.String(36)),
        sa.Column("redeemed_at", _UTC_DATETIME),
        sa.CheckConstraint(
            "(kind = 'login' AND challenge IS NOT NULL AND action IS NULL AND resource IS NULL) OR "
            "(kind = 'confirmation' AND challenge IS NULL AND action IS NOT NULL AND resource IS NOT NULL)",
            name="ck_grants_kind_fields",
        ),
        sa.CheckConstraint(
            "(redemption_id IS NULL AND redeemed_at IS NULL) OR "
            "(redemption_id IS NOT NULL AND redeemed_at IS NOT NULL)",
            name="ck_grants_redemption",
        ),
        **_MYSQL_TABLE,
    )
    op.create_index("ix_grants_account_id", "grants", ["account_id"])
    op.create_index("ix_grants_expires_at", "grants", ["expires_at"])

    op.create_table(
        "account_events",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("account_id", sa.String(36), sa.ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("action", sa.String(48), nullable=False),
        sa.Column("client_id", sa.String(16)),
        sa.Column("created_at", _UTC_DATETIME, nullable=False),
        **_MYSQL_TABLE,
    )
    op.create_index("ix_account_events_account_id", "account_events", ["account_id"])
    op.create_index("ix_account_events_created_at", "account_events", ["created_at"])


def downgrade() -> None:
    op.drop_table("account_events")
    op.drop_table("grants")
    op.drop_table("email_codes")
    op.drop_table("accounts")
