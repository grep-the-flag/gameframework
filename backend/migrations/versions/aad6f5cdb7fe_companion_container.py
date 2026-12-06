"""companion_container

Revision ID: aad6f5cdb7fe
Revises: 747148e09c2b
Create Date: 2026-12-06 12:01:38.370413

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "aad6f5cdb7fe"
down_revision: str | None = "747148e09c2b"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

minigame_port_container = postgresql.ENUM(
    "main", "companion", name="minigame_port_container", create_type=False
)


def upgrade() -> None:
    minigame_port_container.create(op.get_bind(), checkfirst=True)

    op.add_column("installed_artifact", sa.Column("companion_image_digest", sa.String()))
    op.add_column("challenge", sa.Column("minigame_companion_image_digest", sa.String()))
    op.add_column("minigame_instance", sa.Column("companion_image_ref", sa.String()))
    op.add_column("minigame_instance", sa.Column("companion_image_digest", sa.String()))
    op.add_column("minigame_instance", sa.Column("companion_container_ref", sa.String()))
    op.create_check_constraint(
        "ck_minigame_instance_companion_image_pair",
        "minigame_instance",
        "(companion_image_ref IS NULL) = (companion_image_digest IS NULL)",
    )
    op.add_column(
        "minigame_port",
        sa.Column("container", minigame_port_container, server_default="main", nullable=False),
    )


def downgrade() -> None:
    op.drop_column("minigame_port", "container")
    op.drop_column("minigame_instance", "companion_container_ref")
    op.drop_column("minigame_instance", "companion_image_digest")
    op.drop_column("minigame_instance", "companion_image_ref")
    op.drop_column("challenge", "minigame_companion_image_digest")
    op.drop_column("installed_artifact", "companion_image_digest")

    minigame_port_container.drop(op.get_bind(), checkfirst=True)
