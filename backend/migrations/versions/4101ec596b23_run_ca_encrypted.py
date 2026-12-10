"""run_ca_encrypted

Revision ID: 4101ec596b23
Revises: 3c9d41e7b2a8
Create Date: 2026-12-10 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "4101ec596b23"
down_revision: str | None = "3c9d41e7b2a8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("event_run", sa.Column("run_ca_encrypted", sa.LargeBinary()))


def downgrade() -> None:
    op.drop_column("event_run", "run_ca_encrypted")
