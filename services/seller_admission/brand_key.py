"""The ADR-033 brand key (S1, as amended by Amendment 3 item 7).

    seller_brand_key(raw) = services.catalog_identity.normalize_brand(NFKC(raw)), with '' read as None

`normalize_brand` lower-cases with str.lower, removes the marks it knows (®, ™, "(r)", "(tm)"), strips trailing
company-suffix tokens (Inc, LLC, Ltd, Corp, Co, Company) and collapses whitespace.

LOWER CASE, NOT CASE FOLDING (owner decision, Amendment 3 item 7). Postgres has no case folding before version 18,
and the database copy (migration 303, `seller_brand_key(text)`) must give the same key. So German sharp s stays
"ß" (casefold would give "ss"), and Greek final sigma stays "ς". Two letters where Python's str.lower is not a
per-letter map are spelled out in the SQL copy, because the database's lower() would otherwise differ:
U+0130 (capital I with dot above) lower-cases to "i" + U+0307, and a capital sigma at the end of a word to "ς".

ONE STEP BEFORE NFKC. NFKC rewrites the trade mark sign U+2122 as the two letters "TM", which `normalize_brand`
then lower-cases into the brand ("Brand Alpha™" would key as "brand alphatm"). `normalize_brand` exists to remove
that sign, so it is removed before NFKC. ® has no NFKC decomposition and is removed by `normalize_brand` as before.

NOT `services.offer_seller_identity.normalize_brand`: that one empties every non-Latin name.

An accented and an unaccented spelling stay two keys until ADR-032's alias table joins them (S1).
"""

from __future__ import annotations

import unicodedata
from typing import Any, Optional

from services.catalog_identity import normalize_brand

#: Removed before NFKC, because NFKC turns them into letters (see the module docstring).
PRE_NFKC_MARKS = ("™",)

#: The brand key every admission may carry instead of a brand: every brand (S1). Only `excluded` and
#: `established` records may use it (migration 303's CHECK).
WILDCARD_BRAND = "*"


def seller_brand_key(raw: Any) -> Optional[str]:
    """The brand key of `raw`, or None when nothing is left (no admission is written or read for it)."""
    if not isinstance(raw, str):
        return None
    text = raw
    for mark in PRE_NFKC_MARKS:
        text = text.replace(mark, "")
    key = normalize_brand(unicodedata.normalize("NFKC", text))
    return key or None
