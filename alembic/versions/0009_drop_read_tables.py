"""Drop the tables that held copies of the ledger's facts.

Nothing is lost: each row was worked out from the ledger, which still
holds everything they were made from. The TimescaleDB extension is left
where a database has it: removing it is the operator's decision, and
nothing here uses it.
"""

from __future__ import annotations

from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None

TABLES = (
    "blotter_trade",
    "declared_market",
    "delivery",
    "delivery_window",
    "position_period",
    "projection_progress",
    "trade_terms_version",
    "trade_valuation",
)


def upgrade() -> None:
    for table in TABLES:
        op.execute(f"DROP TABLE IF EXISTS {table}")


def downgrade() -> None:
    raise NotImplementedError(
        "the read tables belong to an earlier release: reset with that release to go back"
    )
