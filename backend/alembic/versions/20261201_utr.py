"""Add opt-in UTR tournament integration."""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

revision = "20261201_utr"
down_revision = "20261102_checkin"
branch_labels = depends_on = None


def user_id():
    return sa.Column("user_id", sa.String(64).with_variant(
        mysql.VARCHAR(64, collation="utf8mb4_bin"), "mysql"),
        sa.ForeignKey("users.id"), primary_key=True)


def upgrade():
    op.add_column("tournaments", sa.Column("utr_certified", sa.Boolean(), server_default="0", nullable=False))
    op.add_column("tournament_registrations", sa.Column("utr_player_id", sa.String(20)))
    op.add_column("tournament_registrations", sa.Column("utr_authorized_at", sa.DateTime()))
    op.add_column("user_utr_records", sa.Column("utr_synced_at", sa.DateTime()))
    op.create_table(
        "utr_connections", user_id(),
        sa.Column("player_id", sa.String(20), nullable=False, unique=True),
        sa.Column("member_id", sa.String(20), nullable=False, unique=True),
        sa.Column("cookies", sa.LargeBinary(), nullable=False),
        sa.Column("expires_at", sa.DateTime()),
    )
    op.create_table(
        "utr_signups", user_id(),
        sa.Column("session", sa.LargeBinary(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("code_expires_at", sa.DateTime()),
        sa.Column("resend_at", sa.DateTime()),
    )
    op.create_table(
        "utr_score_jobs",
        sa.Column("match_id", sa.BigInteger(), sa.ForeignKey("tournament_matches.id"), primary_key=True),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("participants", sa.JSON(), nullable=False),
        sa.Column("result", sa.JSON()),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("working_slot", sa.String(12)),
        sa.Column("claim_id", sa.String(32)),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index("idx_utr_score_status_time", "utr_score_jobs", ["status", "updated_at"])


def downgrade():
    raise RuntimeError("UTR consent and submission history must be preserved")
