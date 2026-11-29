"""Make one live approval gate per version/action/environment structural."""
from alembic import op
import sqlalchemy as sa

revision = "0101_approval_request_active_gate_unique"
down_revision = "0100_approval_decision_actor_unique"
branch_labels = None
depends_on = None

# Concurrent check-then-insert (no task lock held by every direct caller)
# could create duplicate pending gates for the same version. Keep the newest
# pending request per key and cancel the rest before the unique index lands;
# cancelled gates are outside the index, so later rounds keep working.
_DEDUPE = """
UPDATE automation_approval_request
SET status = 'cancelled', resolved_at = CURRENT_TIMESTAMP
WHERE status = 'pending' AND id IN (
    SELECT id FROM (
        SELECT id, ROW_NUMBER() OVER (
            PARTITION BY artifact_version_id, action, environment_id
            ORDER BY created_at DESC, id DESC
        ) AS rn
        FROM automation_approval_request
        WHERE status = 'pending'
    ) WHERE rn > 1
)
"""


def upgrade():
    op.execute(_DEDUPE)
    op.create_index(
        "uq_approval_request_active_gate", "automation_approval_request",
        ["artifact_version_id", "action", "environment_id"], unique=True,
        sqlite_where=sa.text("status = 'pending'"),
        postgresql_where=sa.text("status = 'pending'"))


def downgrade():
    op.drop_index("uq_approval_request_active_gate", table_name="automation_approval_request")
