"""AGENT_PRODUCT_BASKET_ENABLED, the basket dial (ADR-035 D7), read in ONE place.

The basket routes (routes/agent_product_baskets) and the basket crons (jobs/agent_product_basket_place,
jobs/agent_product_basket_purge) all read it here, so they never disagree about what "on" means. Default OFF: only
"1", "true", "on" or "yes" (any case, surrounding spaces ignored) turn it on; anything else, junk included, is off.
Read on every call, never cached. Import-free apart from `os`, so a job can read it without loading the routes.
"""

from __future__ import annotations

import os

ENABLED_ENV = "AGENT_PRODUCT_BASKET_ENABLED"
_TRUTHY = frozenset({"1", "true", "on", "yes"})


def is_enabled() -> bool:
    return (os.getenv(ENABLED_ENV) or "").strip().lower() in _TRUTHY
