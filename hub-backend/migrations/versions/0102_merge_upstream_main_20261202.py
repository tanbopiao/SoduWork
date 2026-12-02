"""Merge migration: join adaptation chain (0101) with upstream main chain (0099_main_mcp_task_receipts).

Merged upstream main 3b7f7993 (2026-12-02) into internal/evidence-hardening; both
branches added independent revisions after 0097_model_advertised_window, so a
merge point is required for a single alembic head.
"""
from typing import Sequence, Union

from alembic import op  # noqa: F401
import sqlalchemy as sa  # noqa: F401


revision: str = "0102_merge_upstream_main_20261202"
down_revision: Union[str, Sequence[str], None] = (
    "0101_approval_request_active_gate_unique",
    "0099_main_mcp_task_receipts",
)
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
