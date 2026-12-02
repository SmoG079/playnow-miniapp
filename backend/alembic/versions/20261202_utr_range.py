"""Store the estimated range supplied by UTR for unrated players."""

import sqlalchemy as sa
from alembic import op

revision = "20261202_utr_range"
down_revision = "20261201_utr"
branch_labels = depends_on = None


def upgrade():
    op.add_column("user_utr_records", sa.Column("rating_range", sa.String(11), nullable=True))


def downgrade():
    op.drop_column("user_utr_records", "rating_range")
