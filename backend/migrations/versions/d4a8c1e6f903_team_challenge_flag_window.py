"""team_challenge_flag_window

Revision ID: d4a8c1e6f903
Revises: b7e2f4a91c3d
Create Date: 2026-12-12 09:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d4a8c1e6f903"
down_revision: str | None = "b7e2f4a91c3d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "team_challenge", sa.Column("flag_window_started_at", sa.DateTime(timezone=True))
    )
    op.add_column(
        "team_challenge",
        sa.Column("flag_window_attempts", sa.Integer(), nullable=False, server_default="0"),
    )


def downgrade() -> None:
    op.drop_column("team_challenge", "flag_window_attempts")
    op.drop_column("team_challenge", "flag_window_started_at")
