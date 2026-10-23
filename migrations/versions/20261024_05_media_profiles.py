from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "20261024_05"
down_revision: str | None = "20261014_04"
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "download_jobs",
        sa.Column("media_options", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
    )
    op.add_column("download_jobs", sa.Column("prepared_data", JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("download_jobs", "prepared_data")
    op.drop_column("download_jobs", "media_options")
