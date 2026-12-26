"""Where the read tables were (revisions 0002 to 0008).

Until December 2026 the app kept copies of the ledger's facts in tables,
one of them a TimescaleDB hypertable. The book is now read from the
ledger's own views (DESIGN.md section 6), so a new database never makes
them. The revision keeps its number: a database that has the tables
stands at 0008, and 0009 drops them.
"""

from __future__ import annotations

revision = "0008"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
