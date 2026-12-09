"""RULES FIRST for the request-path judge (services/identity_request_judge.py): settle a pair with no model call when
the rules alone can say "same", and only then.

The owner, 2026-12-09: "Yes, rules first" (the three-layer live model: "rules first: exact barcode, or same brand+line+
shade, settles the pair with no model"). The vetoes (identity_live_judge.vetoes) already END a pair on a stated conflict
before any model call; this module adds the other half, a positive settle. It is DECISIVE ONLY: a pair the rules cannot
call the same is UNCLEAR, and the agents read it as today. The rules never refuse a pair beyond the vetoes.

TWO RULES, in this order:
  gtin  both sides carry a GTIN (the view's `gtins`, beside the sides: identity_request_judge.request_view; a judge
        never sees a gtin), both GS1-valid (catalog_identity.validated_source_gtin, the global match-key rule), and
        equal as GTIN-14. A barcode names one variant. A partner's line never carries one (its three text fields).
  text  every field the normaliser reads agrees on both sides, read from the text itself:
          brand  read on both sides and equal (canonical_brand), with ONE agree-only reading below;
          line   the ORDERED title cores are equal and non-empty (identity_live_judge.rules_sceptic's reading, the
                 strictest the judge has: "Lines Smarter Kit" and "Lines Smarter Kit Expansion Pack" are not equal);
          size   equal, or named by neither side;
          shade  the same shade words on both sides (none on both included);
          form   the same conflict words on both sides (refill, mini, tester, ...).
        Price is not a rule: the band veto has already run when both prices are checkable, and a partner's line has no
        price at all.

THE STORE'S OWN DOMAIN AS ITS BRAND (agree-only; this module only). A Shopify store's UCP product names no brand (read on
staging 2026-12-08), so the text rule would settle almost nothing. When ONE side names no brand, its `host`'s domain
label IS the other side's brand (canonical_brand of the label equals canonical_brand of that brand: "zq-alpha.invalid"
for "Zq Alpha"; "zqalpha2" is not "zqalpha"), AND its own title or variant title names that brand (a run of its words
spells the brand key), that side reads as that brand. The title condition is what keeps a store named after one brand
that also sells others from passing another brand's product off as its own: "Glow Serum" at zqalpha.invalid stays
unclear; "Zq Alpha Glow Serum" there reads as Zq Alpha. It never makes a brand differ (a retailer's host simply stays
unknown), and the vetoes and the agents' grounding never see it.

THE SWITCH, IDENTITY_REQUEST_JUDGE_RULES_FIRST, read per call (mode()):
  off     (default, and any unknown value) nothing here runs; the judge is byte for byte as before.
  shadow  each pair is settled or not, AND every pair still goes to the agents: the counts say how often the rules
          would have settled a pair and what the agents then said of it.
  on      a settled pair finishes without a model call; an unclear one goes to the agents.
  only    a settled pair finishes without a model call; an unclear one is not shown (`rules:unclear`). NO model call at
          all: a pass in this mode measures the rules alone and sends no listing to any model.
"""

from __future__ import annotations

import os
import re
import unicodedata
from typing import Any, Mapping, Optional

from services import identity_live_judge as lj
from services.offer_seller_identity import domain_name_label
from services.product_match_normalizer import canonical_brand

MODE_ENV = "IDENTITY_REQUEST_JUDGE_RULES_FIRST"
MODES = ("off", "shadow", "on", "only")

KIND_GTIN = "gtin"
KIND_TEXT = "text"
REASON_PREFIX = "rules:"
REASON_UNCLEAR = "rules:unclear"


def mode() -> str:
    """IDENTITY_REQUEST_JUDGE_RULES_FIRST, read per call: off (default, and for any unknown value), shadow, on, only."""
    v = str(os.getenv(MODE_ENV) or "").strip().lower()
    return v if v in MODES else "off"


def _gtin(raw: Any) -> Optional[str]:
    if not isinstance(raw, str) or not raw.strip():
        return None
    from services.catalog_identity import validated_source_gtin  # the global match-key rule, not a copy of it
    return validated_source_gtin(raw)


MAX_BRAND_WORDS = 6


def _words(text: Any) -> list:
    folded = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode("ascii").lower()
    return re.findall(r"[a-z0-9]+", folded)


def _names_brand(side: Mapping[str, Any], key: str) -> bool:
    """Does a run of the side's own title (or variant title) words spell the brand key, as canonical_brand reads it?"""
    for field in ("title", "variant_title"):
        words = _words(side.get(field))
        for i in range(len(words)):
            for j in range(i + 1, min(len(words), i + MAX_BRAND_WORDS) + 1):
                if canonical_brand(" ".join(words[i:j])) == key:
                    return True
    return False


def _brand_from_own_domain(side: Mapping[str, Any], other: Mapping[str, Any]) -> Mapping[str, Any]:
    """`side`, reading as `other`'s brand when it names none, its host's domain label IS that brand, and its own title
    names that brand; else as is."""
    if canonical_brand(side.get("brand")):
        return side
    want = canonical_brand(other.get("brand"))
    label = domain_name_label(side.get("host")) if isinstance(side.get("host"), str) else None
    if not want or not label or canonical_brand(label) != want or not _names_brand(side, want):
        return side
    return {**side, "brand": other.get("brand")}


def settle(view: Mapping[str, Any]) -> Optional[str]:
    """KIND_GTIN or KIND_TEXT when the rules alone call the pair the same, else None (unclear). `view` is the view the
    RULES read (identity_request_judge.rules_view); the caller has already run the vetoes and found none."""
    a, b = view.get("a"), view.get("b")
    if not isinstance(a, Mapping) or not isinstance(b, Mapping):
        return None
    gtins = view.get("gtins") if isinstance(view.get("gtins"), Mapping) else {}
    ga, gb = _gtin(gtins.get("a")), _gtin(gtins.get("b"))
    if ga and gb and ga == gb:
        return KIND_GTIN
    ra = lj.normalise(_brand_from_own_domain(a, b))
    rb = lj.normalise(_brand_from_own_domain(b, a))
    same = (bool(ra.brand) and ra.brand == rb.brand
            and bool(ra.core) and ra.core == rb.core
            and ra.size == rb.size
            and ra.shade == rb.shade
            and ra.conflicts == rb.conflicts)
    return KIND_TEXT if same else None


def reason(kind: str) -> str:
    return f"{REASON_PREFIX}{kind}"
