"""Persist run-level quality reports alongside human evaluations (#295 increment A)."""
from alembic import op
import sqlalchemy as sa

revision = "0099_run_quality_report"
down_revision = "0098_integration_ingest_token_hash"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "automation_run_quality_report",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("task_id", sa.String(36), nullable=False, index=True),
        sa.Column("artifact_version_id", sa.String(36), nullable=False, server_default="", index=True),
        sa.Column("scorer_id", sa.String(120), nullable=False, index=True),
        sa.Column("scorer_name", sa.String(120), nullable=False, server_default=""),
        sa.Column("schema_version", sa.String(40), nullable=False, server_default="soduwork.run-quality/1"),
        sa.Column("criteria", sa.JSON(), nullable=False, server_default="[]"),
        sa.Column("overall", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("summary", sa.Text(), nullable=False, server_default=""),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("task_id", "scorer_id", name="uq_run_quality_scorer"),
    )


def downgrade():
    op.drop_table("automation_run_quality_report")
