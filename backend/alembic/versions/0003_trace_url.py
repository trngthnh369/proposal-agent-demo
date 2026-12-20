"""Add optional `runs.trace_url` column for opt-in LangSmith tracing (P10).

Revision ID: 0003_trace_url
Revises: 0002_mock_records
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0003_trace_url"
down_revision: str | None = "0002_mock_records"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE runs ADD COLUMN IF NOT EXISTS trace_url TEXT NULL;")


def downgrade() -> None:
    op.execute("ALTER TABLE runs DROP COLUMN IF EXISTS trace_url;")
