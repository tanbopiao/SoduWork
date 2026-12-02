"""Persist MCP task creation receipts and direct dispatch intent."""
import sqlalchemy as sa
from alembic import op

revision = "0099_main_mcp_task_receipts"
down_revision = "0098_main_workflow_poll_fairness"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "mcp_task_create_receipt",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("request_digest", sa.String(64), nullable=False),
        sa.Column("task_id", sa.String(36), nullable=False),
        sa.Column("direct_started", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("result", sa.JSON(), nullable=True),
        sa.Column("legacy_until", sa.BigInteger(), nullable=True),
    )


def downgrade():
    op.drop_table("mcp_task_create_receipt")
