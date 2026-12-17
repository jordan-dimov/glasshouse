"""A trade names a delivery of one or more windows.

Base, peak and off-peak are one trade each over all their windows
(glasshouse#173), so the read side holds each delivery and its windows,
and a trade's current terms and every version of them name the
delivery. `delivery_start` and `delivery_end` stay, as the delivery's
first start and last end.

The projection-migration pattern (revision 0003): the read side is wiped
with its cursor and the next replay refills it, so nothing is copied.

This revision arrives with a change to the ledger's own rules. No ledger
was being kept when it was made, so a database from before it is
re-seeded, not migrated. See "Upgrading" in docs/development.md."""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None

WIPED = (
    "blotter_trade",
    "trade_terms_version",
    "position_period",
    "trade_valuation",
    "declared_market",
    "projection_progress",
)
NAMED = ("blotter_trade", "trade_terms_version")


def upgrade() -> None:
    for table in WIPED:
        op.execute(f"DELETE FROM {table}")
    for table in NAMED:
        op.add_column(table, sa.Column("delivery", sa.Text, nullable=False))
    op.create_table(
        "delivery",
        sa.Column("org", sa.Text, primary_key=True),
        sa.Column("delivery", sa.Text, primary_key=True),
        sa.Column("market", sa.Text, nullable=False),
        sa.Column("first_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_end", sa.DateTime(timezone=True), nullable=False),
        sa.Column("windows", sa.Integer, nullable=False),
        sa.Column("description", sa.Text, nullable=True),
        sa.Column("transition_id", sa.Text, nullable=False),
    )
    op.create_table(
        "delivery_window",
        sa.Column("org", sa.Text, primary_key=True),
        sa.Column("delivery", sa.Text, primary_key=True),
        sa.Column("starts", sa.DateTime(timezone=True), primary_key=True),
        sa.Column("ends", sa.DateTime(timezone=True), nullable=False),
        sa.Column("transition_id", sa.Text, nullable=False),
    )


def downgrade() -> None:
    for table in WIPED:
        op.execute(f"DELETE FROM {table}")
    op.drop_table("delivery_window")
    op.drop_table("delivery")
    for table in NAMED:
        op.drop_column(table, "delivery")
