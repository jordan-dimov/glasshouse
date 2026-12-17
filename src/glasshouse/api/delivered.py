"""Deliveries as the ledger holds them, read at one moment.

A trade's terms and an instruction name a delivery (DESIGN.md section
6, "Products"). A month of peak is 23 windows, not one stretch from its
first start to its last end, so whoever reads a trade or an order can
look up the windows it delivers in: the screens, the API and the agents'
tools all read them here, kept to one organisation.
"""

from __future__ import annotations

from collections import defaultdict

from glasshouse.api.schemas import DeliveryView, WindowView
from glasshouse.commit import Moment, models
from glasshouse.compute.deliveries import Window


def windows_by_delivery(ledger: Moment, *, org: str) -> dict[str, tuple[Window, ...]]:
    """Every delivery of the organisation and its windows, in order."""
    found: defaultdict[str, list[Window]] = defaultdict(list)
    for window in ledger.read(models.DeliveryWindowClaim, org=org):
        found[window.delivery].append(Window(window.starts, window.ends))
    return {named: tuple(sorted(windows)) for named, windows in found.items()}


def descriptions(ledger: Moment, *, org: str) -> dict[str, str]:
    """The descriptions of the organisation's products of several windows."""
    return {
        d.delivery: d.description for d in ledger.read(models.DeliveryDescriptionClaim, org=org)
    }


def delivery(ledger: Moment, *, org: str, delivery: str) -> DeliveryView | None:
    """One delivery of the organisation with every window it delivers
    in, or None when the organisation has no such delivery. Another
    organisation's id finds nothing."""
    declared = ledger.read(models.DeliveryClaim, org=org, delivery=delivery)
    if not declared:
        return None
    (found,) = declared
    windows = sorted(
        (w.starts, w.ends)
        for w in ledger.read(models.DeliveryWindowClaim, org=org, delivery=delivery)
    )
    described = ledger.read(models.DeliveryDescriptionClaim, org=org, delivery=delivery)
    return DeliveryView(
        org=org,
        delivery=delivery,
        market=found.market,
        first_start=found.first,
        last_end=found.last,
        declared_by=found.declared_by,
        description=described[0].description if described else None,
        windows=[WindowView(starts=s, ends=e) for s, e in windows],
    )
