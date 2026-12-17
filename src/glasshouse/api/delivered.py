"""The windows of each delivery, read from the ledger at one moment.

A trade's terms and an instruction name a delivery (DESIGN.md section
6, "Products"); the screens show its first start and last end, and the
room under a limit is worked out over every window of it.
"""

from __future__ import annotations

from collections import defaultdict

from glasshouse.commit import Moment, models
from glasshouse.compute.deliveries import Window


def windows_by_delivery(ledger: Moment, *, org: str) -> dict[str, tuple[Window, ...]]:
    """Every delivery of the organisation and its windows, in order."""
    found: defaultdict[str, list[Window]] = defaultdict(list)
    for window in ledger.read(models.DeliveryWindowClaim, org=org):
        found[window.delivery].append(Window(window.starts, window.ends))
    return {named: tuple(sorted(windows)) for named, windows in found.items()}
