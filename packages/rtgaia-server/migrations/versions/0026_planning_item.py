"""逆向計畫的病例資料：`planning_item`（條件組、情境；每筆一個 JSON，帶擁有者與寫入版本）。

不掛 rt_case 的外鍵：病例列在第一次存檔時才寫，條件組可能更早存。

Revision ID: 0026_planning_item
Revises: 0025_job_version
Create Date: 2026-10-17
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0026_planning_item"
down_revision = "0025_job_version"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "planning_item",
        sa.Column("item_id", sa.String(32), primary_key=True),
        sa.Column("case_id", sa.String(32), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("owner", sa.String(64), nullable=False, server_default=""),
        sa.Column("name", sa.Text, nullable=False, server_default=""),
        sa.Column("body", JSONB, nullable=False, server_default="{}"),
        sa.Column("created_at", sa.String(32), nullable=False),
        sa.Column("updated_at", sa.String(32), nullable=False),
        sa.Column("version", sa.Integer, nullable=False, server_default="0"),
    )
    op.create_index("ix_planning_item_case_id", "planning_item", ["case_id"])


def downgrade() -> None:
    op.drop_index("ix_planning_item_case_id", table_name="planning_item")
    op.drop_table("planning_item")
