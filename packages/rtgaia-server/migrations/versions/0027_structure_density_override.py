"""`structure.density_override`（ROI 物理性質的密度覆寫：TPS 指定的床板、假牙、bolus 密度，或使用者設的）。

Revision ID: 0027_structure_density_override
Revises: 0026_planning_item
Create Date: 2026-10-21
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0027_structure_density_override"
down_revision = "0026_planning_item"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("structure", sa.Column("density_override", JSONB, nullable=True))


def downgrade() -> None:
    op.drop_column("structure", "density_override")
