"""add demo_access_requests table

Revision ID: 010_add_demo_access_requests
Revises: 009_users_activity_payment_user
Create Date: 2026-12-09 06:00:00
"""
from alembic import op
import sqlalchemy as sa

revision = "010_add_demo_access_requests"
down_revision = "009_users_activity_payment_user"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "demo_access_requests",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("user_id", sa.String(), nullable=True),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("email", sa.String(), nullable=False),
        sa.Column("phone", sa.String(), nullable=False),
        sa.Column("requested_role", sa.String(), nullable=False, server_default="walkthrough"),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("status", sa.String(), nullable=False, server_default="PENDING"),
        sa.Column("grant_token", sa.String(), nullable=True),
        sa.Column("admin_note", sa.Text(), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_demo_access_requests_user_id", "demo_access_requests", ["user_id"])
    op.create_index("ix_demo_access_requests_email", "demo_access_requests", ["email"])
    op.create_index("ix_demo_access_requests_status", "demo_access_requests", ["status"])
    op.create_index(
        "ix_demo_access_requests_grant_token", "demo_access_requests", ["grant_token"]
    )
    op.create_index(
        "ix_demo_access_requests_created_at", "demo_access_requests", ["created_at"]
    )


def downgrade() -> None:
    op.drop_index("ix_demo_access_requests_created_at", table_name="demo_access_requests")
    op.drop_index("ix_demo_access_requests_grant_token", table_name="demo_access_requests")
    op.drop_index("ix_demo_access_requests_status", table_name="demo_access_requests")
    op.drop_index("ix_demo_access_requests_email", table_name="demo_access_requests")
    op.drop_index("ix_demo_access_requests_user_id", table_name="demo_access_requests")
    op.drop_table("demo_access_requests")
