"""team_challenge_callback_jti

Revision ID: b7e2f4a91c3d
Revises: 4101ec596b23
Create Date: 2026-12-11 09:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b7e2f4a91c3d"
down_revision: str | None = "4101ec596b23"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("team_challenge", sa.Column("callback_jti", sa.Uuid()))


def downgrade() -> None:
    op.drop_column("team_challenge", "callback_jti")
