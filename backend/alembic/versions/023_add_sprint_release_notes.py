"""Give approved release notes a home on the sprint.

POST /sprints/{id}/release-notes drafts a proposal, but approving it only
recorded a sign-off: nothing was saved, so the markdown died with the queue
entry. Sprint.release_notes is where the approved text lives, read by
/dashboard and shown on the Sprint page above the retro.

Revision ID: 023
Revises: 022
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "023"
down_revision: Union[str, None] = "022"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("sprints", sa.Column("release_notes", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("sprints", "release_notes")
