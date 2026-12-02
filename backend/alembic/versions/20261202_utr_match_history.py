"""Cache public UTR player names for PlayNow match history."""

import sqlalchemy as sa
from alembic import op

revision = "20261202_utr_match_history"
down_revision = "20261202_utr_range"
branch_labels = depends_on = None


def upgrade():
    op.add_column("utr_connections", sa.Column("player_name", sa.String(128), nullable=True))


def downgrade():
    op.drop_column("utr_connections", "player_name")
