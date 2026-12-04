"""Persist five-minute candidate windows.

Revision ID: 5b37d9ac8421
Revises: a62d1c34e921
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "5b37d9ac8421"
down_revision: str | None = "a62d1c34e921"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "short_term_selection_windows",
        sa.Column("window_start", sa.DateTime(timezone=True), primary_key=True),
        sa.Column("status", sa.String(16), nullable=False, server_default="OPEN"),
        sa.Column("closed_at", sa.DateTime(timezone=True)),
    )
    op.create_table(
        "short_term_selection_candidates",
        sa.Column("signal_id", sa.String(36), sa.ForeignKey("short_term_signals.id"), primary_key=True),
        sa.Column(
            "window_start",
            sa.DateTime(timezone=True),
            sa.ForeignKey("short_term_selection_windows.window_start"),
            nullable=False,
        ),
        sa.Column("discovered_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("data_quality", sa.Numeric(8, 4)),
        sa.Column("state", sa.String(16), nullable=False, server_default="PENDING"),
        sa.Column("dispatch_at", sa.DateTime(timezone=True)),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True)),
    )
    op.create_index(
        "ix_short_term_selection_candidates_dispatch_at", "short_term_selection_candidates", ["dispatch_at"]
    )
    op.create_index(
        "ix_short_term_selection_window", "short_term_selection_candidates", ["window_start", "state"]
    )


def downgrade() -> None:
    op.drop_index(
        "ix_short_term_selection_candidates_dispatch_at", table_name="short_term_selection_candidates"
    )
    op.drop_index("ix_short_term_selection_window", table_name="short_term_selection_candidates")
    op.drop_table("short_term_selection_candidates")
    op.drop_table("short_term_selection_windows")
