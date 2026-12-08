"""Add deletion_frozen_at column to users for safe two-stage account deletion.

Revision ID: e3a5b9c1f402
Revises: c7a2d9e41b05
Create Date: 2026-12-08 16:55:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "e3a5b9c1f402"
down_revision: Union[str, Sequence[str], None] = "c7a2d9e41b05"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "users" in tables:
        user_cols = {c["name"] for c in inspector.get_columns("users")}
        user_indexes = {idx["name"] for idx in inspector.get_indexes("users")}

        if "deletion_frozen_at" not in user_cols:
            op.add_column(
                "users",
                sa.Column("deletion_frozen_at", sa.DateTime(timezone=True), nullable=True),
            )
        if "ix_users_deletion_frozen_at" not in user_indexes:
            op.create_index(
                "ix_users_deletion_frozen_at",
                "users",
                ["deletion_frozen_at"],
                unique=False,
            )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "users" in tables:
        user_cols = {c["name"] for c in inspector.get_columns("users")}
        user_indexes = {idx["name"] for idx in inspector.get_indexes("users")}

        if "ix_users_deletion_frozen_at" in user_indexes:
            op.drop_index("ix_users_deletion_frozen_at", table_name="users")
        if "deletion_frozen_at" in user_cols:
            op.drop_column("users", "deletion_frozen_at")
