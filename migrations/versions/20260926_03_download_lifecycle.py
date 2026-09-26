from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20260926_03"
down_revision: str | None = "20260926_02"
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "download_jobs",
        sa.Column(
            "available_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.execute(
        "update download_jobs set available_at = next_dispatch_at "
        "where status = 'pending' and attempts > 0"
    )
    op.create_index(
        "ix_download_jobs_status_updated",
        "download_jobs",
        ["status", "updated_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_download_jobs_status_updated", table_name="download_jobs")
    op.drop_column("download_jobs", "available_at")
