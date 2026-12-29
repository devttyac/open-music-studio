"""Add users.must_change_password and user_mfa pending rotation columns.

Revision ID: 0002_user_password_mfa_rotation
Revises: 0001_initial_schema
Create Date: 2026-12-29
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0002_user_password_mfa_rotation"
down_revision: Union[str, None] = "0001_initial_schema"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column(
            "must_change_password",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.add_column(
        "user_mfa",
        sa.Column("pending_totp_secret_enc", sa.Text(), nullable=True),
    )
    op.add_column(
        "user_mfa",
        sa.Column("pending_created_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    with op.batch_alter_table("user_mfa") as batch_op:
        batch_op.drop_column("pending_created_at")
        batch_op.drop_column("pending_totp_secret_enc")
    with op.batch_alter_table("users") as batch_op:
        batch_op.drop_column("must_change_password")
