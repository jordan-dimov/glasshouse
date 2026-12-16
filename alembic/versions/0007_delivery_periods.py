"""Positions per delivery period of the market, not per hour.

A market now declares how long its delivery periods are (glasshouse#116),
so two tables change and change their names with it: `position_hour`
becomes `position_period`, and `market_currency` becomes
`declared_market`, with the length beside the currency.

The projection-migration pattern (revision 0003): the read side is wiped
with its cursor and the next replay refills it, so nothing is copied.

This revision arrives with a change to the ledger's own rules. No ledger
was being kept when it was made, so a database from before it is
re-seeded, not migrated. See "Upgrading" in docs/development.md."""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None

KEPT = ("blotter_trade", "trade_terms_version", "trade_valuation", "projection_progress")


def _positions(name: str) -> None:
    op.create_table(
        name,
        sa.Column("org", sa.Text, primary_key=True),
        sa.Column("book", sa.Text, primary_key=True),
        sa.Column("market", sa.Text, primary_key=True),
        sa.Column("period_start", sa.DateTime(timezone=True), primary_key=True),
        sa.Column("net_mw", sa.Numeric, nullable=False),
        sa.Column("transition_id", sa.Text, nullable=False),
    )
    # As revision 0004 made it: a month to a chunk.
    op.execute(
        f"SELECT create_hypertable('{name}', 'period_start', "
        "chunk_time_interval => INTERVAL '1 month')"
    )


def upgrade() -> None:
    for table in KEPT:
        op.execute(f"DELETE FROM {table}")
    op.drop_table("position_hour")
    op.drop_table("market_currency")
    _positions("position_period")
    op.create_table(
        "declared_market",
        sa.Column("org", sa.Text, primary_key=True),
        sa.Column("market", sa.Text, primary_key=True),
        sa.Column("currency", sa.Text, nullable=False),
        sa.Column("delivery_minutes", sa.Integer, nullable=False),
        sa.Column("transition_id", sa.Text, nullable=False),
    )


def downgrade() -> None:
    for table in KEPT:
        op.execute(f"DELETE FROM {table}")
    op.drop_table("declared_market")
    op.drop_table("position_period")
    _positions("position_hour")
    op.create_table(
        "market_currency",
        sa.Column("org", sa.Text, primary_key=True),
        sa.Column("market", sa.Text, primary_key=True),
        sa.Column("currency", sa.Text, nullable=False),
        sa.Column("transition_id", sa.Text, nullable=False),
    )
