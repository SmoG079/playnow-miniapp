"""Store opted-in UTR credentials for automatic sign-in."""

import sqlalchemy as sa
from alembic import op

revision = "20261202_utr_relogin"
down_revision = "20261202_utr_match_history"
branch_labels = depends_on = None


def upgrade():
    op.add_column("utr_connections", sa.Column("login_credentials", sa.LargeBinary(), nullable=True))
    op.add_column("utr_connections", sa.Column("login_retry_at", sa.DateTime(), nullable=True))
    op.add_column("utr_signups", sa.Column("login_credentials", sa.LargeBinary(), nullable=True))


def downgrade():
    op.drop_column("utr_signups", "login_credentials")
    op.drop_column("utr_connections", "login_retry_at")
    op.drop_column("utr_connections", "login_credentials")
