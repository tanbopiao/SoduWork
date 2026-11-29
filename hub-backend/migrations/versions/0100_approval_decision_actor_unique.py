"""Make one-decision-per-actor structural for multi-worker SQLite deployments."""
from alembic import op
import sqlalchemy as sa

revision = "0100_approval_decision_actor_unique"
down_revision = "0099_run_quality_report"
branch_labels = None
depends_on = None


def upgrade():
    op.create_index("uq_approval_decision_actor", "automation_approval_decision",
                    ["request_id", "user_id"], unique=True)


def downgrade():
    op.drop_index("uq_approval_decision_actor", table_name="automation_approval_decision")
