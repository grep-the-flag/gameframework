"""instance_credentials

Revision ID: 3c9d41e7b2a8
Revises: aad6f5cdb7fe
Create Date: 2026-12-10 09:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "3c9d41e7b2a8"
down_revision: str | None = "aad6f5cdb7fe"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("minigame_instance", sa.Column("management_token_encrypted", sa.LargeBinary()))
    op.add_column("minigame_instance", sa.Column("peer_token_encrypted", sa.LargeBinary()))
    op.create_check_constraint(
        "ck_minigame_instance_peer_token_needs_companion",
        "minigame_instance",
        "peer_token_encrypted IS NULL OR companion_image_ref IS NOT NULL",
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_minigame_instance_peer_token_needs_companion", "minigame_instance", type_="check"
    )
    op.drop_column("minigame_instance", "peer_token_encrypted")
    op.drop_column("minigame_instance", "management_token_encrypted")
