"""The ADR-033 brand key (S1, as amended by Amendment 3 item 7).

    step(raw)             = NFKC(services.catalog_identity.normalize_brand(NFKC(raw without ™))), '' read as None
    seller_brand_key(raw) = step(raw), kept only when step(step(raw)) == step(raw); else None

`normalize_brand` lower-cases with str.lower, removes the marks it knows (®, ™, "(r)", "(tm)"), strips trailing
company-suffix tokens (Inc, LLC, Ltd, Corp, Co, Company) and collapses whitespace.

LOWER CASE, NOT CASE FOLDING (owner decision, Amendment 3 item 7). Postgres has no case folding before version 18,
and the database copy (migration 303, `seller_brand_key(text)`) must give the same key. So German sharp s stays
"ß" (casefold would give "ss"). The database copy lower-cases with the ICU root collation ("und-x-icu"), which,
like str.lower, lowers in context (a capital sigma ending a word becomes "ς", U+0130 becomes "i" + U+0307) and does
not depend on the database's own LC_CTYPE.

ONE STEP BEFORE NFKC. NFKC rewrites the trade mark sign U+2122 as the two letters "TM", which `normalize_brand`
then lower-cases into the brand ("Brand Alpha™" would key as "brand alphatm"). `normalize_brand` exists to remove
that sign, so it is removed before NFKC. ® has no NFKC decomposition and is removed by `normalize_brand` as before.

NFKC AGAIN AFTER LOWER CASE. Lower-casing NFKC text can leave text that is not NFKC: "Ϊ́" (U+03AA U+0301) is NFKC,
and lower-cases to "ΐ" decomposed, whose NFKC is U+0390. Without the second NFKC the key would not be its own key,
and migration 303's CHECK (`brand_key = seller_brand_key(brand_key)`) would refuse it.

ITS OWN KEY, OR NONE. A key is kept only when it maps to itself, in both copies, so the CHECK accepts every key the
function returns. No case in the shared file needs this; it is the guarantee, not a rule that changes any of them.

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


def _brand_key_step(raw: Any) -> Optional[str]:
    if not isinstance(raw, str):
        return None
    text = raw
    for mark in PRE_NFKC_MARKS:
        text = text.replace(mark, "")
    key = unicodedata.normalize("NFKC", normalize_brand(unicodedata.normalize("NFKC", text)))
    return key or None


def seller_brand_key(raw: Any) -> Optional[str]:
    """The brand key of `raw`, or None when nothing is left (no admission is written or read for it)."""
    key = _brand_key_step(raw)
    if key is None or _brand_key_step(key) != key:
        return None
    return key
