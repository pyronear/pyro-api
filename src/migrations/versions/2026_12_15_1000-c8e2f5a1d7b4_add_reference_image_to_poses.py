"""Add the reference image of a pose

Revision ID: c8e2f5a1d7b4
Revises: b7d1e4a2c9f6
Create Date: 2026-12-15 10:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
import sqlmodel
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c8e2f5a1d7b4"
down_revision: Union[str, None] = "b7d1e4a2c9f6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("poses", sa.Column("reference_image", sqlmodel.sql.sqltypes.AutoString(), nullable=True))
    # The current pose image is the one masks were last drawn against: it starts as the reference
    op.execute("UPDATE poses SET reference_image = image WHERE image IS NOT NULL")


def downgrade() -> None:
    op.drop_column("poses", "reference_image")
