"""Agent：委派金鑰、執行與每一步的紀錄；`structure.agent`（agent 畫的結構）。

Revision ID: 0028_agent
Revises: 0027_structure_density_override
Create Date: 2026-11-23
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0028_agent"
down_revision = "0027_structure_density_override"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("structure", sa.Column("agent", JSONB, nullable=True))
    op.create_table(
        "agent_token",
        sa.Column("token_id", sa.String(32), primary_key=True),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("owner_user_id", sa.String(64), nullable=False, index=True),
        sa.Column("owner_username", sa.String(64), nullable=False),
        sa.Column("label", sa.String(128), nullable=False, server_default=""),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("role_cap", sa.String(16), nullable=False),
        sa.Column("read_only", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("run_id", sa.String(32), nullable=True),
        sa.Column("profile_id", sa.String(64), nullable=True),
        sa.Column("created_at", sa.String(32), nullable=False),
        sa.Column("expires_at", sa.String(32), nullable=False),
        sa.Column("revoked_at", sa.String(32), nullable=True),
        sa.Column("last_used_at", sa.String(32), nullable=True),
    )
    op.create_table(
        "agent_run",
        sa.Column("run_id", sa.String(32), primary_key=True),
        sa.Column("owner", sa.String(64), nullable=False, index=True),
        sa.Column("case_id", sa.String(32), nullable=True, index=True),
        sa.Column("study_id", sa.String(64), nullable=True),
        sa.Column("profile_id", sa.String(64), nullable=False),
        sa.Column("profile_name", sa.String(128), nullable=False, server_default=""),
        sa.Column("model", sa.String(128), nullable=False, server_default=""),
        sa.Column("mode", sa.String(16), nullable=False),
        sa.Column("runner", sa.String(16), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("summary", sa.Text, nullable=False, server_default=""),
        sa.Column("label", sa.Text, nullable=False, server_default=""),
        sa.Column("status", sa.String(16), nullable=False, index=True),
        sa.Column("created_at", sa.String(32), nullable=False, index=True),
        sa.Column("updated_at", sa.String(32), nullable=False),
        sa.Column("ended_at", sa.String(32), nullable=True),
        sa.Column("calls", sa.Integer, nullable=False, server_default="0"),
        sa.Column("token_id", sa.String(32), nullable=True),
        sa.Column("stats", JSONB, nullable=False, server_default="{}"),
        sa.Column("plan", JSONB, nullable=False, server_default="[]"),
        sa.Column("report", JSONB, nullable=False, server_default="{}"),
        sa.Column("error", sa.Text, nullable=True),
    )
    op.create_table(
        "agent_step",
        sa.Column("run_id", sa.String(32), sa.ForeignKey("agent_run.run_id", ondelete="CASCADE"), primary_key=True),
        sa.Column("seq", sa.Integer, primary_key=True),
        sa.Column("at", sa.String(32), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("payload", JSONB, nullable=False, server_default="{}"),
        sa.Column("image", sa.LargeBinary, nullable=True),
        sa.Column("image_type", sa.String(32), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("agent_step")
    op.drop_table("agent_run")
    op.drop_table("agent_token")
    op.drop_column("structure", "agent")
