from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261014_04"
down_revision: str | None = "20260926_03"
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "download_jobs", sa.Column("delivery_started_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("download_jobs", "delivery_started_at")
