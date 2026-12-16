"""Add the camera shift measured on the device to detections

Revision ID: d9f3a6b2e8c5
Revises: c8e2f5a1d7b4
Create Date: 2026-12-15 11:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d9f3a6b2e8c5"
down_revision: Union[str, None] = "c8e2f5a1d7b4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("detections", sa.Column("shift_x", sa.Float(), nullable=True))
    op.add_column("detections", sa.Column("shift_y", sa.Float(), nullable=True))
    op.add_column("detections", sa.Column("shift_score", sa.Float(), nullable=True))
    op.add_column("detections", sa.Column("shift_reference", sa.String(), nullable=True))
    op.create_index("ix_detections_shift_reference", "detections", ["shift_reference"])


def downgrade() -> None:
    op.drop_index("ix_detections_shift_reference", table_name="detections")
    op.drop_column("detections", "shift_reference")
    op.drop_column("detections", "shift_score")
    op.drop_column("detections", "shift_y")
    op.drop_column("detections", "shift_x")
