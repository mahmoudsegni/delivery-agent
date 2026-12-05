"""Keep the tracker's real creation date on tasks.

Task.created_at is "first seen" for synced rows, so right after the first
import every task of a live sprint read as unplanned work. This column keeps
what the tracker actually says; the investment query COALESCEs onto it.

Revision ID: 022
Revises: 021
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "022"
down_revision: Union[str, None] = "021"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "tasks", sa.Column("external_created_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("tasks", "external_created_at")
