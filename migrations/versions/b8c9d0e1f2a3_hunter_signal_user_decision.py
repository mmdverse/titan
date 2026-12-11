"""Add hunter signal user-decision tracking (enter / skip / timeout).

Revision ID: b8c9d0e1f2a3
Revises: b7c8d9e0f1a2
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b8c9d0e1f2a3"
down_revision: str | None = "b7c8d9e0f1a2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "hunter_signals",
        sa.Column("user_decision", sa.String(length=16), nullable=True),
    )
    op.add_column(
        "hunter_signals",
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "hunter_signals",
        sa.Column("message_deleted_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("hunter_signals", "message_deleted_at")
    op.drop_column("hunter_signals", "decided_at")
    op.drop_column("hunter_signals", "user_decision")
