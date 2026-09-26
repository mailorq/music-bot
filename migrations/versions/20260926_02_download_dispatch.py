from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20260926_02"
down_revision: str | None = "20260925_01"
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "download_jobs",
        sa.Column(
            "next_dispatch_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.create_index(
        "ix_download_jobs_status_dispatch",
        "download_jobs",
        ["status", "next_dispatch_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_download_jobs_status_dispatch", table_name="download_jobs")
    op.drop_column("download_jobs", "next_dispatch_at")
