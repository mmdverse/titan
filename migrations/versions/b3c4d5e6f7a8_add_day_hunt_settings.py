"""Add day_hunt_settings singleton table (موتور شکار روز).

Revision ID: b3c4d5e6f7a8
Revises: d9e1f2a3b4c5
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "b3c4d5e6f7a8"
down_revision: str | None = "d9e1f2a3b4c5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "day_hunt_settings",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("min_quote_volume_24h", sa.Numeric(precision=38, scale=18), nullable=False, server_default=sa.text("1000000")),
        sa.Column("cooldown_minutes", sa.Integer(), nullable=False, server_default=sa.text("1440")),
        sa.Column("max_signals_per_scan", sa.Integer(), nullable=False, server_default=sa.text("5")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.execute(
        "INSERT INTO day_hunt_settings (id, enabled, min_quote_volume_24h, cooldown_minutes, max_signals_per_scan) "
        "VALUES (1, false, 1000000, 1440, 5)"
    )


def downgrade() -> None:
    op.drop_table("day_hunt_settings")
