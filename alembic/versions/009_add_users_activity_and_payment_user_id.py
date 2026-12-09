"""add users, activity_logs, user_state_items, and payments.user_id

Revision ID: 009_users_activity_payment_user
Revises: 008_idempotency_key_unique
Create Date: 2026-12-08 14:30:00
"""
from decimal import Decimal

from alembic import op
import sqlalchemy as sa

revision = "009_users_activity_payment_user"
down_revision = "008_idempotency_key_unique"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("payments", sa.Column("user_id", sa.String(), nullable=True))
    op.create_index("ix_payments_user_id", "payments", ["user_id"])

    op.create_table(
        "users",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("email", sa.String(), nullable=False),
        sa.Column("phone", sa.String(), nullable=True),
        sa.Column("password_hash", sa.String(), nullable=False),
        sa.Column("role", sa.String(), nullable=False, server_default="consumer"),
        sa.Column("is_synthetic", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("status", sa.String(), nullable=False, server_default="ACTIVE"),
        sa.Column("preferred_currency", sa.String(length=3), nullable=False, server_default="INR"),
        sa.Column("theme", sa.String(), nullable=False, server_default="dark"),
        sa.Column("timezone", sa.String(), nullable=False, server_default="Asia/Kolkata"),
        sa.Column(
            "gateway_cascade",
            sa.String(),
            nullable=False,
            server_default="HDFC Nodal -> ICICI Acquirer -> Axis Backup",
        ),
        sa.Column("payout_rail", sa.String(), nullable=False, server_default="IMPS"),
        sa.Column(
            "wallet_balance",
            sa.Numeric(precision=18, scale=4),
            nullable=False,
            server_default=str(Decimal("0.0000")),
        ),
        sa.Column("bank_name", sa.String(), nullable=True),
        sa.Column("account_number", sa.String(), nullable=True),
        sa.Column("ifsc", sa.String(), nullable=True),
        sa.Column("vpa", sa.String(), nullable=True),
        sa.Column("business_name", sa.String(), nullable=True),
        sa.Column("gstin", sa.String(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("email", name="uq_users_email"),
    )
    op.create_index("ix_users_email", "users", ["email"])

    op.create_table(
        "activity_logs",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("user_id", sa.String(), nullable=True),
        sa.Column("user_email", sa.String(), nullable=True),
        sa.Column("user_name", sa.String(), nullable=True),
        sa.Column("user_role", sa.String(), nullable=True),
        sa.Column("action", sa.String(), nullable=False),
        sa.Column("category", sa.String(), nullable=False, server_default="general"),
        sa.Column("resource_type", sa.String(), nullable=True),
        sa.Column("resource_id", sa.String(), nullable=True),
        sa.Column("detail", sa.Text(), nullable=False, server_default=""),
        sa.Column("metadata_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("ip_address", sa.String(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_activity_logs_user_id", "activity_logs", ["user_id"])
    op.create_index("ix_activity_logs_action", "activity_logs", ["action"])
    op.create_index("ix_activity_logs_category", "activity_logs", ["category"])
    op.create_index("ix_activity_logs_resource_id", "activity_logs", ["resource_id"])
    op.create_index("ix_activity_logs_created_at", "activity_logs", ["created_at"])

    op.create_table(
        "user_state_items",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("user_id", sa.String(), nullable=False),
        sa.Column("item_type", sa.String(), nullable=False),
        sa.Column("payload_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_user_state_items_user_id", "user_state_items", ["user_id"])
    op.create_index("ix_user_state_items_item_type", "user_state_items", ["item_type"])
    op.create_index("ix_user_state_items_created_at", "user_state_items", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_user_state_items_created_at", table_name="user_state_items")
    op.drop_index("ix_user_state_items_item_type", table_name="user_state_items")
    op.drop_index("ix_user_state_items_user_id", table_name="user_state_items")
    op.drop_table("user_state_items")

    op.drop_index("ix_activity_logs_created_at", table_name="activity_logs")
    op.drop_index("ix_activity_logs_resource_id", table_name="activity_logs")
    op.drop_index("ix_activity_logs_category", table_name="activity_logs")
    op.drop_index("ix_activity_logs_action", table_name="activity_logs")
    op.drop_index("ix_activity_logs_user_id", table_name="activity_logs")
    op.drop_table("activity_logs")

    op.drop_index("ix_users_email", table_name="users")
    op.drop_table("users")

    op.drop_index("ix_payments_user_id", table_name="payments")
    op.drop_column("payments", "user_id")
