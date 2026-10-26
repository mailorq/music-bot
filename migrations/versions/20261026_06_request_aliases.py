from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261026_06"
down_revision: str | None = "20261024_05"
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "download_request_aliases",
        sa.Column("request_key", sa.String(64), primary_key=True),
        sa.Column(
            "job_id",
            sa.Uuid(),
            sa.ForeignKey("download_jobs.id", ondelete="CASCADE"),
            nullable=False,
        ),
    )
    op.create_index("ix_download_request_aliases_job_id", "download_request_aliases", ["job_id"])


def downgrade() -> None:
    op.drop_table("download_request_aliases")
