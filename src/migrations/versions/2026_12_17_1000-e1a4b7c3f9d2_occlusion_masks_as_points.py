"""Replace the box of occlusion masks by a point on the pose reference image

The existing box masks are deleted: they are not converted, points are placed again by hand.

Revision ID: e1a4b7c3f9d2
Revises: d9f3a6b2e8c5
Create Date: 2026-12-17 10:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e1a4b7c3f9d2"
down_revision: Union[str, None] = "d9f3a6b2e8c5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("DELETE FROM occlusion_masks")
    op.drop_column("occlusion_masks", "mask")
    op.add_column("occlusion_masks", sa.Column("x", sa.Float(), nullable=False))
    op.add_column("occlusion_masks", sa.Column("y", sa.Float(), nullable=False))
    op.add_column("occlusion_masks", sa.Column("reference_image", sa.String(), nullable=False))


def downgrade() -> None:
    # A point has no box: the points are deleted
    op.execute("DELETE FROM occlusion_masks")
    op.drop_column("occlusion_masks", "reference_image")
    op.drop_column("occlusion_masks", "y")
    op.drop_column("occlusion_masks", "x")
    op.add_column("occlusion_masks", sa.Column("mask", sa.String(length=255), nullable=False))
