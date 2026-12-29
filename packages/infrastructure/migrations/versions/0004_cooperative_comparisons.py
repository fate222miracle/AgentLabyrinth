"""Add the recoverable cold-chain comparison table."""

from alembic import op
from sqlalchemy import BigInteger, Column, String, Text

revision = "0004_cooperative_comparisons"
down_revision = "0003_gridworld_reviews"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "cooperative_comparisons",
        Column("comparison_id", String(36), primary_key=True),
        Column("revision", BigInteger, nullable=False),
        Column("updated_at_ns", BigInteger, nullable=False),
        Column("payload", Text, nullable=False),
        Column("sha256", String(64), nullable=False),
    )
    op.create_index(
        "ix_cooperative_comparisons_updated", "cooperative_comparisons", ["updated_at_ns"]
    )


def downgrade() -> None:
    raise RuntimeError("Cooperative comparison downgrade requires a backup/export procedure")
