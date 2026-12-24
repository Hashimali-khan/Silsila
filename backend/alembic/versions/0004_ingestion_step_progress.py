"""track detailed ingestion step progress

Revision ID: 0004_ingestion_step_progress
Revises: 0003_cascade_perf_indexes
Create Date: 2026-12-24 13:45:00

"""
from typing import Sequence, Union
from alembic import op

revision: str = "0004_ingestion_step_progress"
down_revision: Union[str, Sequence[str], None] = "0003_cascade_perf_indexes"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("""
    ALTER TABLE public.ingestion_jobs
        ADD COLUMN IF NOT EXISTS current_step_progress INTEGER NOT NULL DEFAULT 0,
        ADD COLUMN IF NOT EXISTS current_step_total INTEGER NOT NULL DEFAULT 0;
    """)


def downgrade() -> None:
    op.execute("""
    ALTER TABLE public.ingestion_jobs
        DROP COLUMN IF EXISTS current_step_progress,
        DROP COLUMN IF EXISTS current_step_total;
    """)
