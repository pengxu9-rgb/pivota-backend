"""The real PG JSON and UPDATE RETURNING branches of the order provenance tests."""
import os

import pytest

from order_create_one_per_quote_cases import world  # noqa: F401
from test_order_create_strips_caller_buyer_ids import (  # noqa: F401
    test_v2_restrictive_provenance_survives_order_writes_only_when_asserted,
    test_bound_intent_restricts_order_even_when_metadata_disagrees,
)

pytestmark = pytest.mark.skipif(
    not os.getenv("DATABASE_URL", "").startswith(("postgres://", "postgresql://")),
    reason="needs the Postgres dialect gate",
)
