"""The commit zone: the only write path to governed state.

This package wraps the morpholog binary behind the typed client the
binary itself generates (`morpholog generate python-client`), committed
byte-exact under `morpholog_client/` and drift-checked by regenerating
against the live binary in the integration leg. The client returns
``Committed | Rejected`` as typed outcomes and raises ``MorphologError``
on operational failure, so rejection-vs-failure confusion stays
unrepresentable. `GlasshouseClient` adds a typed read of one predicate,
now or as of a past moment. `ResidentClient` is the same client for a
process that makes many calls: it keeps Morpholog running between them.
`one_moment` reads several facts together, as they stand now, through the generated SQL views.

The one absolute rule of the codebase: writes to governed state only ever
go through this package. No ORM writes, no raw SQL writes, no exceptions.
"""

from pathlib import Path

from glasshouse.commit.client import GlasshouseClient, NamedClaimModel
from glasshouse.commit.decimals import EXACT_DECIMALS, exact_decimal, exact_decimals
from glasshouse.commit.moment import LedgerUnreadableError, Moment, one_moment
from glasshouse.commit.morpholog_client import (
    MODEL_HASH,
    PROGRAM,
    envelopes,
    models,
    values,
)
from glasshouse.commit.morpholog_client.adapter import (
    MorphologBatchIncomplete,
    MorphologError,
    MorphologOutcomeUnknown,
    MorphologRequestError,
)
from glasshouse.commit.morpholog_client.envelopes import Committed, Rejected
from glasshouse.commit.resident import ResidentClient
from glasshouse.commit.views import (
    VIEWS_FILE,
    VIEWS_SCHEMA,
    apply_views,
    views_model_hash,
)

# The rule model ships inside the package; the client, the generator and
# the deployment all point at this one file.
MODEL_FILE = Path(__file__).parent / "glasshouse.morph"

# A commit's two lawful endings; operational failure raises instead.
type Outcome = Committed | Rejected

__all__ = [
    "EXACT_DECIMALS",
    "MODEL_FILE",
    "MODEL_HASH",
    "PROGRAM",
    "VIEWS_FILE",
    "VIEWS_SCHEMA",
    "Committed",
    "GlasshouseClient",
    "LedgerUnreadableError",
    "Moment",
    "MorphologBatchIncomplete",
    "MorphologError",
    "MorphologOutcomeUnknown",
    "MorphologRequestError",
    "NamedClaimModel",
    "Outcome",
    "Rejected",
    "ResidentClient",
    "apply_views",
    "envelopes",
    "exact_decimal",
    "exact_decimals",
    "models",
    "one_moment",
    "values",
    "views_model_hash",
]
