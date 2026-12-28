from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
import math
import re
import time
from contextlib import AsyncExitStack, contextmanager
from typing import Any, Dict, List, Optional

from services import market_telemetry
from services.region_pricing import normalize_region, pricing_currency_for_region_or_none
from utils.transient_errors import PoolCheckoutTimeout


_EXTERNAL_SEED_QUERY_STOPWORDS = {
    "a",
    "an",
    "and",
    "buy",
    "cart",
    "checkout",
    "find",
    "for",
    "item",
    "items",
    "me",
    "of",
    "or",
    "please",
    "product",
    "products",
    "recommend",
    "recommendation",
    "show",
    "the",
    "to",
    "with",
}


def stable_external_product_id(url: str) -> str:
    normalized = str(url or "").strip()
    if not normalized:
        return ""
    return "ext_" + hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:24]


def ensure_json_obj(value: Any) -> Dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}
    return {}


def seed_search_terms(raw_query: str) -> List[str]:
    query = str(raw_query or "").strip()
    if not query:
        return []
    terms = re.findall(r"[a-z0-9]+", query.lower())
    if not terms:
        terms = [t for t in query.lower().split() if t]

    filtered: List[str] = []
    for term in terms:
        if term in _EXTERNAL_SEED_QUERY_STOPWORDS:
            continue
        if len(term) <= 1:
            continue
        if term not in filtered:
            filtered.append(term)
        if len(filtered) >= 8:
            break
    return filtered or terms[:4]


# A benefit or concern can match more words than the product itself. Recognize
# explicit heads only, never use a concern ("for oily skin") as the type.
# These are literal title words, not synonyms or a restriction on recall.
_PRODUCT_HEADS = frozenset(
    "balm blush bronzer brush cleanser concealer conditioner cream essence exfoliant eyeshadow "
    "eyeliner foundation fragrance gel gloss lipstick lotion mascara mask moisturizer "
    "oil perfume primer scrub serum shampoo sunscreen toner".split()
)
_PRODUCT_PHRASES = frozenset({
    "eye cream", "face cream", "night cream", "day cream", "face oil", "facial oil",
    "sheet mask", "hair mask", "eye mask", "lip balm", "lip gloss", "lip oil", "eye serum",
})


# A shade or finish may follow a makeup type. Avoid guessing the head of
# arbitrary phrases such as "foundation brush holder".
_SHADE_WORDS = frozenset(
    "shade shades light medium deep dark warm cool neutral olive undertone undertones "
    "nude berry coral red black brown white pink matte shimmer".split()
)


def _requested_product_pattern(query: str, *, postgres: bool = True) -> Optional[str]:
    words = re.findall(r"[a-z0-9]+", query.lower())
    end = next((i for i, word in enumerate(words) if word in {"for", "with", "without"}), len(words))
    head = words[:end]
    if not head or any(word in {"and", "or", "no", "not", "avoid", "except"} for word in head):
        return None
    while len(head) > 1 and head[-1] in _SHADE_WORDS:
        head.pop()
    kind = head[-1].removesuffix("s") if head[-1] not in _PRODUCT_HEADS else head[-1]
    # The lean read can stop on a page with positive inline word scores.
    # Only promote titles that also match one of those literal scoring terms.
    if kind not in _PRODUCT_HEADS or head[-1] not in seed_search_terms(query):
        return None
    phrase = " ".join(head[-2:-1] + [kind])
    pattern = head[-1]
    if phrase in _PRODUCT_PHRASES:
        prefix = "(face|facial)" if phrase in {"face oil", "facial oil"} else head[-2]
        pattern = prefix + "[^[:alnum:]]+" + pattern
    if kind != "gloss" and head[-1] == kind:
        pattern += "s?"
    # Do not treat an accessory, a different formulation or "oil-free" as the product.
    pattern = (r"\m" + pattern + r"\M"
            r"(?![^[:alnum:]]+(free|brush(es)?|applicator(s)?|holder(s)?|remover(s)?|"
            r"cleanser(s)?|mask(s)?|shampoo(s)?|blush)\M)")
    if postgres:
        return pattern
    return pattern.replace(r"\m", r"\b").replace(r"\M", r"\b").replace("[^[:alnum:]]", r"[\W_]")


_INLINE_FIELDS = ("destination_url", "canonical_url", "domain", "title")
# OFFSET 0 keeps PostgreSQL from inlining each lower() back into every
# LIKE and scoring arm. No materialization of seed_data or extra rows.
_FOLDED_JOIN = " CROSS JOIN LATERAL (SELECT " + ", ".join(
    f"lower({name}) AS {name}_fold" for name in _INLINE_FIELDS
) + " OFFSET 0) AS inline_terms"


def _folded_match(pattern: str) -> str:
    return "(" + " OR ".join(f"inline_terms.{name}_fold LIKE {pattern}" for name in _INLINE_FIELDS) + ")"


def _broad_inline_read(patterns: Dict[str, Any]) -> bool:
    # Long ORs tend to scan the full active set. A two-character word
    # cannot supply a trigram. Keep short selective reads on their indexes.
    return len(patterns) >= 6 or (
        len(patterns) >= 3 and any(len(value) == 4 for value in patterns.values())
    )


def _build_text_match_clause(
    *, param_key: str, include_seed_data_text_match: bool, columns_only: bool = False
) -> str:
    parts = [
        f"LOWER(destination_url) LIKE :{param_key}",
        f"LOWER(canonical_url) LIKE :{param_key}",
        f"LOWER(domain) LIKE :{param_key}",
        f"LOWER(title) LIKE :{param_key}",
    ]
    if columns_only:
        # Rank-only path: match the cheap indexed columns and DO NOT touch the
        # seed_data JSON recall paths. Extracting those (#>>) detoasts the large
        # TOASTed seed_data per candidate for the ORDER BY — the dominant cost of
        # a broad multi-term seed query. Ranking is a soft signal (the caller
        # re-ranks), so the JSON paths are omitted for speed. Recall (the WHERE)
        # is unaffected — it still uses build_external_seed_text_clause with the
        # full path set.
        return "(" + " OR ".join(parts) + ")"
    parts_extra = [
        # Match the recall enrichment so a product's verified actives / search
        # aliases (e.g. "soy isoflavones", "adenosine", "korean firming cream")
        # count toward recall — these live in derived.recall, NOT the title, so
        # without this a product is only findable by its title words and its
        # differentiators are unsearchable. Each path has a dedicated trigram GIN
        # index (idx_external_product_seeds_recall_{retrieval_title,retrieval_summary,
        # ingredient_tokens,alias_tokens}_trgm + the attached_* variants), so these
        # LIKEs are index-backed, not a full seed_data scan.
        f"LOWER(COALESCE(seed_data->'derived'->'recall'->>'retrieval_title', '')) LIKE :{param_key}",
        f"LOWER(COALESCE(seed_data->'derived'->'recall'->>'retrieval_summary', '')) LIKE :{param_key}",
        f"LOWER(COALESCE(seed_data#>>'{{derived,recall,ingredient_tokens}}', '')) LIKE :{param_key}",
        f"LOWER(COALESCE(seed_data#>>'{{derived,recall,alias_tokens}}', '')) LIKE :{param_key}",
    ]
    parts.extend(parts_extra)
    if include_seed_data_text_match:
        parts.append(f"LOWER(CAST(seed_data AS TEXT)) LIKE :{param_key}")
    return "(" + " OR ".join(parts) + ")"


def _light_match_clause(param_key: str, *, whole_text: bool = False) -> str:
    """Exactly the rows of `_build_text_match_clause`, unpacking seed_data only where nothing smaller can decide.

    `search_text` (the gateway's migration 057, kept by a trigger) holds, lower-cased, every field that clause reads,
    and some more. So a row without the pattern there matches none of them, and a row with it in an inline column is a
    match already. The few rows left unpack seed_data ONCE: each of the four JSON arms unpacks it again, about 34 KB,
    and that, for every row a common word brings in, is what runs the read out of time.

    `whole_text` stands in for the match on seed_data as one text, which no index can answer in time: all of
    `search_text`, so the brand, the category, the description and every alias too, but not, say, an image address.
    """
    if whole_text:
        return f"(search_text LIKE :{param_key})"
    return (
        f"({_build_text_match_clause(param_key=param_key, include_seed_data_text_match=False, columns_only=True)}"
        f" OR (search_text LIKE :{param_key} AND (SELECT"
        f" LOWER(COALESCE(seed_recall.doc->>'retrieval_title', '')) LIKE :{param_key}"
        f" OR LOWER(COALESCE(seed_recall.doc->>'retrieval_summary', '')) LIKE :{param_key}"
        f" OR LOWER(COALESCE(seed_recall.doc->>'ingredient_tokens', '')) LIKE :{param_key}"
        f" OR LOWER(COALESCE(seed_recall.doc->>'alias_tokens', '')) LIKE :{param_key}"
        " FROM (SELECT seed_data->'derived'->'recall' AS doc OFFSET 0) seed_recall)))"
    )


def _normalize_text_terms(raw_terms: Optional[List[str]], *, max_terms: int = 8) -> List[str]:
    terms: List[str] = []
    seen = set()
    for item in raw_terms or []:
        token = str(item or "").strip().lower()
        if not token:
            continue
        normalized = " ".join(re.findall(r"[a-z0-9]+", token))
        if not normalized:
            continue
        if normalized in _EXTERNAL_SEED_QUERY_STOPWORDS:
            continue
        if len(normalized) <= 1:
            continue
        if normalized in seen:
            continue
        seen.add(normalized)
        terms.append(normalized)
        if len(terms) >= max_terms:
            break
    return terms


def build_external_seed_text_clause(
    *,
    raw_query: Optional[str],
    include_seed_data_text_match: bool = False,
    param_prefix: str = "q",
    skip_phrase_arms: bool = False,
    lean_columns: bool = False,
    skip_subsumed_terms: bool = False,
    light: bool = False,
) -> tuple[str, Dict[str, Any]]:
    query = str(raw_query or "").strip().lower()
    if not query:
        return "", {}

    values: Dict[str, Any] = {}
    clauses: List[str] = []

    def match(param_key: str) -> str:
        if light and not lean_columns:
            return _light_match_clause(param_key, whole_text=include_seed_data_text_match)
        return _build_text_match_clause(
            param_key=param_key,
            include_seed_data_text_match=include_seed_data_text_match,
            columns_only=lean_columns,
        )

    tokens = seed_search_terms(query)
    if skip_subsumed_terms:
        # Expansion appends the concatenated phrase as a new term. In this
        # OR over identical columns, LIKE '%abcxyz%' adds nothing after
        # LIKE '%abc%'. Keep ranking terms intact and never infer equivalence
        # from LIKE wildcards, backslashes or non-ASCII tokens.
        tokens = [
            word for word in tokens
            if not (word.isascii() and word.isalnum() and any(
                other != word and other in word for other in tokens
            ))
        ]

    # lean_columns restricts EVERY per-arm match to the four cheap inline columns
    # (destination_url/canonical_url/domain/title) and drops the seed_data->derived
    # ->recall JSON paths from the WHERE. Those paths are trgm-indexed, but GIN
    # trgm is lossy: every candidate the bitmap flags is heap-rechecked, and the
    # recheck detoasts the whole TOASTed seed_data blob. For a many-token query a
    # common token (e.g. "skin", "cream") matches thousands of rows via the long
    # retrieval_summary arm → thousands of detoasts → the query blows past the
    # stage-A timeout and returns nothing ("gentle foaming cleanser for oily skin"
    # ~2.4s → timeout → 0). Dropping the seed_data arms keeps the match on the
    # inline columns only (no detoast): worst-case ~0.06s, and title/url matching
    # is HIGHER precision for long natural-language queries. The caller only opts
    # into this above a token-count threshold, so short ingredient queries keep
    # the recall-rich full path.

    # The whole-phrase (%a b c%) and compact (%abc%) arms are a strict SUBSET of
    # the per-token OR (%a% OR %b% OR %c%) — anything matching the phrase matches
    # each token. When there ARE per-token arms they're redundant, and they bloat
    # the OR enough that the planner abandons the trgm GIN indexes for a full
    # parallel seq scan that detoasts seed_data per row (the multi-term perf
    # cliff: "brightening vitamin c serum" ~4s → ~1s once dropped). So skip them
    # when skip_phrase_arms and tokens exist — recall is unchanged (per-token is a
    # superset). If there are no usable tokens, keep the whole-phrase arm.
    if not (skip_phrase_arms and tokens):
        key = f"{param_prefix}_like"
        values[key] = f"%{query}%"
        clauses.append(match(key))

        compact = "".join(query.split())
        if compact and compact != query:
            compact_key = f"{param_prefix}_compact_like"
            values[compact_key] = f"%{compact}%"
            clauses.append(match(compact_key))

    for idx, term in enumerate(tokens):
        term_key = f"{param_prefix}_term_{idx}"
        values[term_key] = f"%{term}%"
        clauses.append(match(term_key))

    matches = "(" + " OR ".join(clauses) + ")"
    if light and not lean_columns:
        # Implied by the matches, and the one condition the planner can take from a single small index
        # (idx_eps_active_search_text_trgm).
        gate = " OR ".join(f"search_text LIKE :{key}" for key in values)
        return f"({gate}) AND {matches}", values
    return matches, values


def _normalize_seed_terms(
    terms: Optional[List[str]],
    *,
    max_items: int = 8,
) -> List[str]:
    normalized: List[str] = []
    for term in terms or []:
        token = re.sub(r"\s+", " ", str(term or "").strip().lower())
        if not token:
            continue
        if token in normalized:
            continue
        normalized.append(token)
        if len(normalized) >= max_items:
            break
    return normalized


def build_external_seed_required_terms_clause(
    *,
    required_terms: Optional[List[str]],
    include_seed_data_text_match: bool = True,
    param_prefix: str = "required",
) -> tuple[str, Dict[str, Any]]:
    terms = _normalize_seed_terms(required_terms, max_items=6)
    if not terms:
        return "", {}
    values: Dict[str, Any] = {}
    clauses: List[str] = []
    for idx, term in enumerate(terms):
        key = f"{param_prefix}_{idx}"
        values[key] = f"%{term}%"
        clauses.append(
            _build_text_match_clause(
                param_key=key,
                include_seed_data_text_match=include_seed_data_text_match,
            )
        )
    return "(" + " AND ".join(clauses) + ")", values


def build_external_seed_prefer_terms_rank_sql(
    *,
    prefer_terms: Optional[List[str]],
    include_seed_data_text_match: bool = True,
    param_prefix: str = "prefer",
    columns_only: bool = False,
    light: bool = False,
    folded: bool = False,
) -> tuple[str, Dict[str, Any]]:
    terms = _normalize_seed_terms(prefer_terms, max_items=8)
    if not terms:
        return "0", {}
    values: Dict[str, Any] = {}
    rank_terms: List[str] = []
    for idx, term in enumerate(terms):
        key = f"{param_prefix}_{idx}"
        values[key] = f"%{term}%"
        if folded:
            match = _folded_match(f":{key}")
        elif light and not columns_only:
            match = _light_match_clause(key, whole_text=include_seed_data_text_match)
        else:
            match = _build_text_match_clause(
                param_key=key,
                include_seed_data_text_match=include_seed_data_text_match,
                columns_only=columns_only,
            )
        rank_terms.append(f"(CASE WHEN {match} THEN 1 ELSE 0 END)")
    return "(" + " + ".join(rank_terms) + ")", values


def _is_missing_external_seed_table(exc: Exception) -> bool:
    """Missing-table classifier for this query's tables — all three of them.

    The quarantine anti-join makes `catalog_source_quarantine` a hard dependency
    of every seed-search route. Matching only on `external_product_seeds` meant a
    database without migration 134 raised `relation "catalog_source_quarantine"
    does not exist`, which this classifier did not recognise and the timeout
    classifier did not either — so the exception escaped and every seed-search
    route 500'd instead of degrading to empty.

    Prod is unaffected (134 is applied, 15 quarantines live), but prod runs with
    SKIP_HEAVY_STARTUP_INIT=true and manual psql migrations, so a fresh staging
    DB is exactly the case that would have hit this.

    `catalog_products` joined the list with the suppressed-product anti-join
    (SEED_SUPPRESSED_PRODUCT_ANTI_JOIN), for the same reason.
    """
    msg = str(exc or "")
    names = ("external_product_seeds", "catalog_source_quarantine", "catalog_products")
    # NOT a bare `"relation" in msg`: that also matched
    # `permission denied for relation catalog_source_quarantine`, which would be
    # reported as table_missing and returned as an empty result — a silent total
    # blackout of the seed corpus dressed as "no seeds". Postgres always says
    # "does not exist" for a genuinely missing relation, and SQLite says
    # "no such table", so nothing is lost by requiring one of those.
    return any(name in msg for name in names) and (
        "does not exist" in msg
        or "UndefinedTable" in msg
        or "no such table" in msg.lower()
    )


def _is_external_seed_query_timeout(exc: Exception) -> bool:
    msg = str(exc or "").lower()
    return (
        "timeout" in msg
        or "querycancellederror" in msg
        or "query canceled" in msg
        or "statement timeout" in msg
        or "canceling statement due to statement timeout" in msg
    )


# The seed row's storefront column, passed RAW.
#
# Normalisation (lowercase, `www.` strip, empty-as-NULL) lives in
# `source_quarantine.sql_bare_domain` and is applied to BOTH sides of the
# comparison there. An earlier version normalised only here — which under-blocked
# a `www.`-prefixed quarantine value and split this gate from the Python matcher,
# each blocking a pair the other let through. One normaliser, both sides, one
# place: a second copy is how the first three drifted.
#
# A `destination_url` fallback for the 1,779 domain-less seeds was measured on
# prod and rescues exactly 0 additional rows, so it is deliberately NOT added —
# an unused branch is an untested branch.
# QUALIFIED, deliberately. Unqualified `domain` inside the correlated subquery
# binds to the outer seed table only because `catalog_source_quarantine` happens
# to have no `domain` column today. Add one — a plausible denormalisation — and
# every call site silently rebinds to `q.domain`, making the predicate
# `q.match_value = q.domain`, which matches nothing: the gate turns off
# everywhere at once, with a green suite. Every other consumer of this builder
# passes a qualified expression. All eight seed call sites use the unaliased
# table name, so the table name itself is the qualifier.
_SEED_QUARANTINE_DOMAIN_EXPR = "external_product_seeds.domain"


# THE COLUMNS A SERVED SEED ROW CARRIES — one list, for every serving SELECT.
#
# Every row selected here goes through `should_block_external_referral_runtime`, and that gate
# reads the row, not the table. A column left out of this list is not "unused": the gate sees
# it as absent and answers as if it were NULL. That is how the destination-liveness columns
# (migration 200) went missing for the life of the sweep that fills them: every served seed read
# as `destination_never_verified`, so no seed's catalog facts were ever accepted, and a
# confirmed-dead link could never trip `destination_dead` at serve time.
#
# This list used to be written out twice (here and in routes/agent_api's PDP-by-id loader), and
# the two copies had already drifted — the PDP copy had no `seller_ref` / `seed_kind`, so that
# lane dropped the seller-of-record the builder threads into the click. Keep ONE list;
# tests/test_external_seed_serving_select_carries_gate_columns.py records what the gate
# actually reads and fails if a serving SELECT does not load it.
EXTERNAL_SEED_SERVING_COLUMNS = (
    "id", "external_product_id", "market", "tool", "utm_template", "partner_type", "disclosure_text",
    "destination_url", "canonical_url", "domain", "title", "image_url",
    "price_amount", "price_currency", "availability",
    "seed_data",
    "status", "notes", "created_by_employee_id",
    "attached_product_key", "attached_variant_id",
    "seller_ref", "seed_kind",
    # Destination liveness (migration 200) — read by the referral gate.
    "destination_checked_at", "destination_http_status", "destination_verdict", "destination_failure_streak",
    "created_at", "updated_at",
)
EXTERNAL_SEED_SERVING_SELECT_LIST = ", ".join(EXTERNAL_SEED_SERVING_COLUMNS)


def seed_exclusion_clause() -> str:
    """ADR-033 P4: the SERVING-ONLY companion of `build_seed_quarantine_anti_join`, placed beside it at every serving
    seed statement and before its LIMIT: `AND external_product_seeds.excluded_by_admission_id IS NULL` with
    SELLER_EXCLUSION on, the EMPTY string off (so the statement is byte for byte what it was). Deliberately NOT
    folded into the quarantine fragment: that fragment's non-serving users (scripts/ops/relgraph_freshness_refresh,
    the external_referral_readiness refresh queue, routes/accounts_orders_api, the census scripts) must still see
    an excluded seller's rows. See services/seller_admission/exclusion_check."""
    from services.seller_admission.exclusion_check import seed_exclusion_clause as _clause

    return _clause()


def build_seed_quarantine_anti_join() -> str:
    """The shared quarantine anti-join, scoped to what a seed row can supply.

    `external_product_seeds` has no merchant_id / platform / source_system /
    source_ref columns, so those three match types are passed NULL: `NULL || ':'
    || NULL` is NULL on both engines, and `match_value = NULL` is never TRUE, so
    they cannot match rather than matching wrongly.

    That means only `domain` quarantines bite at this seam. Stated rather than
    implied: an operator adding a `merchant_platform` quarantine expecting it to
    stop external seeds would otherwise get a quarantine that reports success and
    does nothing. The per-consumer Python gate in `services/offer_currency_policy`
    still covers merchant_platform on the lanes it runs on.
    """
    from services.source_quarantine import build_quarantine_anti_join_sql

    return build_quarantine_anti_join_sql(
        row_domain_expr=_SEED_QUARANTINE_DOMAIN_EXPR,
        row_merchant_expr="NULL",
        row_platform_expr="NULL",
        row_source_system_expr="NULL",
        row_source_ref_expr="NULL",
    )


#: A seed attached to a WITHDRAWN catalog product is not served. `catalog_products.suppressed_at`
#: is THE gate column (#1648): every catalog serving surface reads it. This lane never joined
#: catalog_products, so the withdrawal stopped at the catalog and the product's seed kept serving
#: it. Measured prod 2026-09-27: 682 active seeds attached to suppressed products, 334 of them past
#: the quarantine anti-join and priced USD (athiscosmetics.com 140 wrong_brand_namesake,
#: vmintree.in 108, headandshoulders.com 76 placeholder_price_store, ownist.com 4, ...). "athis",
#: "head and shoulders" and "mintree" each returned 50/50 suppressed seeds on stage A.
#:
#: UNCORRELATED, so Postgres hashes the suppressed keys once instead of probing catalog_products_pkey
#: once per matched seed. EXPLAIN ANALYZE on prod 2026-09-27, correlated NOT EXISTS -> this form:
#: unfiltered count 448 -> 126 ms (none: 105), "serum" page 78 -> 62 ms, "vitamin c serum" 1,182 ->
#: 428 ms, refresh queue 97 -> 23 ms (none: 16). The price is a fixed ~5-10 ms to build the set
#: (a bitmap scan of idx_catalog_products_suppressed, 4,648 rows), visible only on tiny queries.
#: The set must fit hash memory (work_mem 4MB in prod) or Postgres falls back to a linear scan
#: per row; at 4,648 short keys that is far off, but re-measure if suppressions grow ~10x. Same
#: trade the quarantine anti-join made (services/source_quarantine.build_quarantine_anti_join_sql).
#:
#: `IS NULL OR NOT IN`: an UNATTACHED seed is kept (NOT IN on a NULL is NULL, never TRUE), and so is
#: a seed whose key names no catalog row -- this gate withdraws what the catalog withdrew, it does
#: not require an attachment. `product_key` is the primary key, so the subquery holds no NULL and
#: NOT IN cannot silently exclude every row; the IS NOT NULL is there so that stays true by
#: construction. Portable SQL -- the suite that executes it runs on SQLite.
SEED_SUPPRESSED_PRODUCT_ANTI_JOIN = """
AND (
  external_product_seeds.attached_product_key IS NULL
  OR external_product_seeds.attached_product_key NOT IN (
    SELECT seed_cp.product_key FROM catalog_products seed_cp
    WHERE seed_cp.suppressed_at IS NOT NULL AND seed_cp.product_key IS NOT NULL
  )
)
"""


#: The market a seed read serves when its caller names none. A find_products_multi request that
#: names no market is answered as a US request everywhere else on this door (market_telemetry's
#: `market_resolved` is "US" with `market_source` "defaulted"; the seed partition default is
#: routes/agent_api.DEFAULT_EXTERNAL_SEED_MARKET), so the seed lanes default the same way.
DEFAULT_SEED_SERVING_MARKET = "US"


def seed_serving_currency(serving_market: Optional[str]) -> Optional[str]:
    """The currency a seed row must be priced in to be SERVED to `serving_market`, or None.

    The owner 2026-09-26: a seed priced in another currency is a wrong result for the buyer, and the
    fallback lanes must not show it. "currency = market" is region_pricing's rule
    (REGION_PRICING_CURRENCY, the table require_market_currency enforces on writers); this is the
    same table read on the SERVING side, never a second spelling of it.

    `external_product_seeds.market` is not that market: SG (SGD) rows are stored in the 'US'
    partition on purpose, and the multi lane binds no partition at all. So the partition cannot
    stand in for the currency -- the row's own `price_currency` has to be read.

    None means the market has no known currency (e.g. 'DE', 'EU-DE'): nothing can be shown to be
    priced for it, so the caller serves no seed at all rather than guessing one.
    """
    return pricing_currency_for_region_or_none(normalize_region(serving_market) or DEFAULT_SEED_SERVING_MARKET)


# The conjunct, spelled exactly as region_pricing.region_currency_predicate spells it for
# catalog_offers: padded / lower-case codes normalise, and a NULL or blank price_currency is ''
# and never equal -- an unknown currency is REFUSED, not assumed to be the market's.
SEED_SERVING_CURRENCY_CLAUSE = "upper(trim(coalesce(price_currency, ''))) = :serving_currency"


def _database_supports_statement_timeout(database: Any) -> bool:
    db_url = getattr(database, "url", None)
    if db_url is None:
        return False
    raw_url = str(db_url).strip().lower()
    return raw_url.startswith("postgres://") or raw_url.startswith("postgresql://")


TITLE_PAGE_CAP = 64
_TITLE_UNIT = r"(?:oz|ml|kg|lbs?|cm|mm|mg|g|l)"


def _title_tokens(value: Any) -> List[str]:
    # Keep model fractions, decimal sizes and leading zeros intact. SQL LIKE
    # supplies candidates only. Check word boundaries on the displayed title.
    if not isinstance(value, str):
        return []
    text = re.sub(rf"(?<=\d)(?={_TITLE_UNIT}\b)", " ", value.lower())
    return re.findall(r"[^\W_]+(?:[./]\d+)?", text)


def _title_match(row: Dict[str, Any], terms: List[str], option: List[str]) -> int:
    """Score a full lexical match only. Neither URLs nor descriptions prove a brand or option."""
    data = ensure_json_obj(row.get("seed_data"))
    snapshot = ensure_json_obj(data.get("snapshot"))
    title = _title_tokens(data.get("title") or snapshot.get("title") or row.get("title"))
    wanted = terms
    if not set(terms) <= set(title):
        # A leading brand may be stored separately. Accept the entire explicit
        # brand, never a substring or a guess from the shop's domain.
        brand = _title_tokens(data.get("brand") or snapshot.get("brand") or data.get("vendor") or snapshot.get("vendor"))
        if not brand or terms[:len(brand)] != brand:
            return 0
        wanted = terms[len(brand):]
        if not wanted or not set(wanted) <= set(title):
            return 0
    # Size and unit have to agree as a pair, even if both also occur
    # independently elsewhere on the page.
    for size, unit in zip(wanted, wanted[1:]):
        if size[0].isdigit() and re.fullmatch(_TITLE_UNIT, unit) and (size, unit) not in zip(title, title[1:]):
            return 0
    if option and title[-len(option):] != option:
        variants = data.get("variants")
        if not isinstance(variants, list):
            variants = snapshot.get("variants")
        if not isinstance(variants, list) or not any(
            isinstance(v, dict) and _title_tokens(v.get("title") or v.get("name")) == option
            for v in variants[:30]
        ):
            return 0
    if title == wanted or title == wanted + option:
        return 3
    return 2 if " ".join(wanted) in " ".join(title) else 1


def _title_parts(query: str) -> tuple[str, List[str], List[str]]:
    base, separator, suffix = query.partition("•")
    if not separator:
        marker = re.search(r"(?<!\S)#(?=\d)", query)
        if marker:
            base, separator, suffix = query[:marker.start()], "#", query[marker.end():]
    terms = _title_tokens(base)
    option = _title_tokens(suffix)
    if not 2 <= len(terms) <= 20 or (separator and not option):
        return "", [], []
    return base, terms, option


def matches_displayed_seed_title(product: Dict[str, Any], query: str) -> bool:
    """A raw option may have been withheld or deduplicated by the product builder."""
    _, terms, option = _title_parts(query)
    return bool(terms and _title_match({"seed_data": product}, terms, option))


def _remaining_ms(deadline: float) -> int:
    remaining = deadline - time.perf_counter()
    # A zero statement_timeout disables PostgreSQL's limit.
    if not math.isfinite(remaining) or remaining < 0.001:
        raise TimeoutError("seed retrieval deadline exhausted")
    return int(remaining * 1000)


class SeedReadWindow:
    """Local to one admitted load. Never cache this object or expose its predicate."""

    def __init__(self) -> None:
        self.empty_predicate = None


class _InvalidSeedPage(ValueError):
    """An invalid adapter response cannot prove a miss or allow a second read."""


def _guarded_sql_timeout(exc: Exception) -> bool:
    # Do not mask programming errors containing the word "timeout".
    return isinstance(exc, TimeoutError) or getattr(exc, "sqlstate", None) == "57014"


@contextmanager
def _phase(timings: Optional[Dict[str, Any]], phase: str):
    if timings is None:
        yield
        return
    started = time.perf_counter()
    try:
        yield
    except Exception as exc:
        if _guarded_sql_timeout(exc):
            timings["timeout_phase"] = phase
        raise
    finally:
        elapsed = int((time.perf_counter() - started) * 1000)
        spans = timings.setdefault("timing_ms", {})
        spans[phase] = spans.get(phase, 0) + max(0, elapsed)


async def _bounded_seed_page(
    database: Any, sql: str, params: Dict[str, Any], *,
    deadline: float, timings: Optional[Dict[str, Any]], title_probe: bool = False,
    count_sql: Optional[str] = None, count_values: Optional[Dict[str, Any]] = None,
) -> tuple[Any, int]:
    """One isolated page and optional count under one absolute perf_counter deadline."""
    postgres = (
        _database_supports_statement_timeout(database)
        and getattr(database, "is_connected", True)
        and callable(getattr(database, "transaction", None))
        and callable(getattr(database, "execute", None))
    )

    page_started = False

    async def statement(fetch, query, values, phase):
        nonlocal page_started
        with _phase(timings, "setup"):
            remaining_ms = _remaining_ms(deadline)
            if postgres:
                # Only the server cancels running SQL. Keep rollback and release
                # outside wait_for and stop before a late setup can start a read.
                await database.execute(f"SET LOCAL statement_timeout = {remaining_ms}")
                _remaining_ms(deadline)
        with _phase(timings, phase):
            page_started = True
            if not postgres:
                return await asyncio.wait_for(fetch(query, values), timeout=remaining_ms / 1000)
            return await fetch(query, values)

    async def read():
        rows = await statement(database.fetch_all, sql, params, "title_sql" if title_probe else "page_sql")
        if timings is not None:
            if not isinstance(rows, (list, tuple)):
                raise _InvalidSeedPage()
            for row in rows:
                try:
                    if not str(row["id"] or "").strip():
                        raise _InvalidSeedPage()
                except (KeyError, IndexError, TypeError) as exc:
                    raise _InvalidSeedPage() from exc
        if count_sql is None:
            return rows, len(rows or [])
        count = await statement(database.fetch_one, count_sql, count_values, "count_sql")
        return rows, int(dict(count or {}).get("total_count") or 0)

    async def postgres_read():
        async with AsyncExitStack() as stack:
            if callable(getattr(database, "connection", None)):
                timeout_ms = _remaining_ms(deadline)
                started = time.perf_counter()
                try:
                    async with asyncio.timeout(timeout_ms / 1000):
                        await stack.enter_async_context(database.connection())
                except TimeoutError as exc:
                    raise PoolCheckoutTimeout("seed read pool checkout timed out") from exc
                finally:
                    if timings is not None:
                        timings["pool_wait_ms"] += int((time.perf_counter() - started) * 1000)
                if deadline - time.perf_counter() < 0.001:
                    raise PoolCheckoutTimeout("seed read checkout consumed its budget")
            with _phase(timings, "setup"):
                await stack.enter_async_context(database.transaction(force_rollback=True))
            return await read()

    if not postgres:
        return await read()
    # databases 0.7 stores its session in a ContextVar. Keep the caller's
    # transaction and statement_timeout independent. All market and policy
    # predicates have already been generated in the caller's context.
    try:
        return await asyncio.create_task(postgres_read(), context=contextvars.Context())
    except TimeoutError as exc:
        # No SQL page has run. BEGIN or SET LOCAL timed out or already used
        # up the title probe's allowance. Never retry through ordinary recall.
        if title_probe and not page_started and not isinstance(exc, PoolCheckoutTimeout):
            raise PoolCheckoutTimeout("seed setup consumed its budget") from exc
        raise


async def _title_page(
    *, database: Any, query: str, constraints: List[str], binds: Dict[str, Any],
    gates: str, timeout: float, deadline: Optional[float] = None, timings: Optional[Dict[str, Any]] = None,
    title_brand_terms: Optional[List[str]] = None,
) -> tuple[List[Dict[str, Any]], bool]:
    # No expansion, no full-document JSON scan and no count. At least two
    # distinct three-character anchors let pg_trgm intersect selective terms.
    # Bound the number of rows whose JSON we decode, including on dense topics.
    base, terms, option = _title_parts(query)
    if not terms:
        return [], False
    # A merchant may store the whole brand separately. Only omit a recognized
    # leading phrase from the SQL anchors. The original query still has to
    # match the row and displayed card, including the brand and any option.
    prefix = max((len(tokens) for name in title_brand_terms or []
                  if (tokens := _title_tokens(name)) and terms[:len(tokens)] == tokens), default=0)
    anchors = list(dict.fromkeys(
        word for word in terms[prefix:] if re.search(r"[^\W_]{3}", word) and word not in _EXTERNAL_SEED_QUERY_STOPWORDS
    ))
    if len(anchors) < 2:
        return [], False
    if not prefix and len(anchors) >= 3 and anchors[0] == terms[0]:
        anchors = anchors[1:]  # the first word can be stored in the brand field
    # The caller slices the merged, ranked results. Always retrieve the
    # same prefix here so an early continuation is not offset twice.
    params = dict(binds, offset=0, limit=min(TITLE_PAGE_CAP, max(16, binds["limit"])),
                  exact=base.strip().lower(), first=f"%{terms[0]}%")
    where = list(constraints)
    for i, word in enumerate(anchors):
        where.append(f"LOWER(title) LIKE :title_term_{i}")
        params[f"title_term_{i}"] = f"%{word}%"
    # A literal status predicate lets PostgreSQL use the partial active-title
    # index (migration 270) even under a generic prepared statement plan.
    sql = f"""
        SELECT {EXTERNAL_SEED_SERVING_SELECT_LIST}
        FROM external_product_seeds
        WHERE status = 'active' AND {" AND ".join(where)}
        {gates}
        ORDER BY CASE WHEN LOWER(title) = :exact THEN 2 WHEN LOWER(title) LIKE :first THEN 1 ELSE 0 END DESC,
                 created_at DESC, id DESC
        LIMIT :limit OFFSET :offset
    """

    try:
        probe_deadline = time.perf_counter() + timeout
        if deadline is not None:
            probe_deadline = min(deadline, probe_deadline)
        rows, _ = await _bounded_seed_page(database, sql, params, deadline=probe_deadline, timings=timings, title_probe=True)
    except PoolCheckoutTimeout:
        raise
    except Exception as exc:
        if _guarded_sql_timeout(exc) or (deadline is None and _is_external_seed_query_timeout(exc)):
            raise TimeoutError("title query timeout") from exc
        raise
    with _phase(timings, "title_match"):
        scored = [(_title_match(row, terms, option), row) for row in map(dict, rows)]
        scored.sort(key=lambda pair: pair[0], reverse=True)
        matches = [row for score, row in scored if score]
        if deadline is not None:
            _remaining_ms(probe_deadline)
    capped = len(rows) == params["limit"] or len(matches) > binds["limit"]
    return matches[:binds["limit"]], capped


async def fetch_external_seed_rows(
    *,
    database: Any,
    market: Optional[str],
    query: Optional[str],
    limit: int,
    offset: int = 0,
    include_seed_data_text_match: bool = False,
    only_unattached: bool = True,
    query_timeout_seconds: float = 0.8,
    required_terms: Optional[List[str]] = None,
    prefer_terms: Optional[List[str]] = None,
    scope: str = "default",
    use_required_terms_filter: bool = False,
    include_total_count: bool = True,
    fast_multiterm: bool = False,
    lean_where_min_tokens: Optional[int] = None,
    title_page_end: int = 0,
    title_brand_terms: Optional[List[str]] = None,
    serving_market: Optional[str] = None,
    deadline: Optional[float] = None,
    read_window: Optional[SeedReadWindow] = None,
    rank_query: Optional[str] = None,
    light: bool = False,
) -> Dict[str, Any]:
    # `market` is the storage PARTITION to read (None = every partition); `serving_market` is the
    # market the BUYER is served in, and decides the currency every returned row must be priced
    # in (seed_serving_currency). It defaults to `market`, then to DEFAULT_SEED_SERVING_MARKET --
    # a caller that reads no partition (the find_products_multi lane) passes the request's market.
    # For queries at/above lean_where_min_tokens tokens, restrict the WHERE to the
    # cheap inline columns (no seed_data->recall JSON arms) so a broad many-token
    # OR can't detoast thousands of rows and blow the stage-A timeout. Below the
    # threshold the recall-rich full path is unchanged. None/0 disables entirely.
    lean_where_applied = bool(
        lean_where_min_tokens
        and lean_where_min_tokens > 0
        and len(seed_search_terms(query)) >= lean_where_min_tokens
    )
    # `light`: the same rows in the same order, without unpacking seed_data for each row a common word brings in
    # (_light_match_clause). It needs external_product_seeds.search_text and its index.
    where = ["status = :status"]
    values: Dict[str, Any] = {
        "status": "active",
        "limit": max(1, int(limit or 1)),
        "offset": max(0, int(offset or 0)),
    }
    if only_unattached:
        where.append("attached_product_key IS NULL")
    normalized_market = str(market or "").strip().upper()
    # The value that decides the partition, recorded where it decides it -- every seed bind on the
    # shop door goes through here, whichever lane made it (services/market_telemetry.py).
    market_telemetry.record_seed_bind(normalized_market)
    if normalized_market:
        where.append("market = :market")
        values["market"] = normalized_market
    serving_currency = seed_serving_currency(normalize_region(serving_market) or normalized_market)
    if serving_currency is None:
        # No currency is known for the buyer's market, so no seed can be shown to be priced for
        # it. Serve none rather than every currency at once.
        return {
            "rows": [],
            "total_count": 0,
            "query_ms": 0,
            "query_timeout": False,
            "table_missing": False,
            "serving_currency_unknown": True,
        }
    where.append(SEED_SERVING_CURRENCY_CLAUSE)
    values["serving_currency"] = serving_currency
    # Share every serving constraint with the ordinary recall path. This fast
    # page is only for a requested window within the bounded prefix. The
    # ordinary path keeps its original offset and filters on every miss.
    title_first = (
        values["offset"] < title_page_end < TITLE_PAGE_CAP and title_page_end <= values["limit"]
        and not include_total_count and not use_required_terms_filter and bool(query) and len(query) <= 200
    )
    if title_first:
        title_constraints, title_binds = list(where), dict(values)
    # Guarded multi-term search can omit redundant whole-phrase and
    # compact LIKEs. A match on either already includes one of the literal
    # alphanumeric terms. Keep all JSON fields, ranking and serving gates.
    guarded_multiterm = False
    if deadline is not None or light:
        # A generic prepared plan can use the active-only trigram indexes
        # with this fixed predicate, just as on the title probe above.
        where[0] = "status = 'active'"
        values.pop("status")
        guarded_multiterm = bool(
            query and query.isascii() and "\\" not in query
            and sum(token.isalnum() for token in seed_search_terms(query)) >= (1 if light else 3)
        )
    text_clause, text_values = build_external_seed_text_clause(
        raw_query=query,
        include_seed_data_text_match=include_seed_data_text_match,
        param_prefix="q",
        skip_phrase_arms=fast_multiterm or guarded_multiterm,
        lean_columns=lean_where_applied,
        skip_subsumed_terms=guarded_multiterm,
        light=light,
    )
    folded = bool(
        rank_query and fast_multiterm and lean_where_applied
        and _database_supports_statement_timeout(database) and _broad_inline_read(text_values)
    )
    if folded:
        # The lean WHERE is an OR over exactly these four columns and
        # the same bound patterns. Preserve wildcard and null behavior.
        patterns = ", ".join(f":{key}" for key in text_values)
        text_clause = _folded_match(f"ANY (ARRAY[{patterns}])")
    if text_clause:
        where.append(text_clause)
        values.update(text_values)
    if use_required_terms_filter:
        required_clause, required_values = build_external_seed_required_terms_clause(
            required_terms=required_terms,
            include_seed_data_text_match=include_seed_data_text_match,
            param_prefix="required",
        )
        if required_clause:
            where.append(required_clause)
            values.update(required_values)
    # Recall-first policy: required_terms are ranking hints only (via prefer_terms),
    # never a hard SQL filter.
    rank_sql, rank_values = build_external_seed_prefer_terms_rank_sql(
        prefer_terms=prefer_terms or required_terms,
        include_seed_data_text_match=include_seed_data_text_match,
        param_prefix="prefer",
        columns_only=fast_multiterm,
        light=light,
    )
    scope_token = str(scope or "default").strip().lower() or "default"
    rank_enabled = scope_token in {"brand_strict", "brand_broad", "brand", "default"}
    rank_expr = rank_sql if rank_enabled else "0"
    query_values: Dict[str, Any] = {**values}
    if rank_enabled:
        query_values.update(rank_values)
    # The WHERE keeps a row that has ANY query word, so newest-first alone can cut the row that has
    # all of them. `rank_query` counts the shopper's words a row names and sorts on that before
    # recency. It reads the inline columns only: no seed_data is loaded to order the rows. None
    # leaves the statement and its binds exactly as they were.
    word_rank_select = word_rank_order = ""
    if rank_query:
        word_rank_sql, word_rank_values = build_external_seed_prefer_terms_rank_sql(
            prefer_terms=seed_search_terms(rank_query), param_prefix="word", columns_only=True, folded=folded,
        )
        if word_rank_values:
            word_rank_select = f",\n                  {word_rank_sql} AS query_words_hit"
            word_rank_order = "query_words_hit DESC, "
            query_values.update(word_rank_values)
            # PostgreSQL word boundaries keep "oil" distinct from "oily".
            # Keep brand first, then the explicit title type, then word overlap.
            product_pattern = _requested_product_pattern(rank_query)
            if product_pattern and _database_supports_statement_timeout(database):
                word_rank_order = (
                    "CASE WHEN title ~* :requested_product THEN 1 ELSE 0 END DESC, "
                    + word_rank_order
                )
                query_values["requested_product"] = product_pattern

    # Applied to BOTH statements. A quarantine clause on the page query but not
    # the count would make total_count advertise rows the page cannot contain —
    # the caller then pages into a tail that is permanently empty.
    # The suppressed-product anti-join likewise.
    # ADR-033 P4: the exclusion mark, serving only ("" with SELLER_EXCLUSION off: the text is unchanged).
    quarantine_clause = build_seed_quarantine_anti_join() + seed_exclusion_clause()
    suppression_clause = SEED_SUPPRESSED_PRODUCT_ANTI_JOIN

    query_sql = f"""
                SELECT
                  {EXTERNAL_SEED_SERVING_SELECT_LIST},
                  {rank_expr} AS brand_term_hit{word_rank_select}
                FROM external_product_seeds{_FOLDED_JOIN if folded else ""}
                WHERE {" AND ".join(where)}
                {quarantine_clause}
                {suppression_clause}
                ORDER BY brand_term_hit DESC, {word_rank_order}created_at DESC, id DESC
                LIMIT :limit OFFSET :offset
                """
    count_sql = f"""
                SELECT COUNT(*) AS total_count
                FROM external_product_seeds{_FOLDED_JOIN if folded else ""}
                WHERE {" AND ".join(where)}
                {quarantine_clause}
                {suppression_clause}
                """
    count_values: Dict[str, Any] = {
        k: v for k, v in values.items() if k not in {"limit", "offset"}
    }
    timeout_seconds = max(0.05, float(query_timeout_seconds or 0.8))
    timeout_ms = max(50, int(timeout_seconds * 1000))

    started = time.perf_counter()
    title_probe_timeout = False
    timings: Dict[str, Any] = {"pool_wait_ms": 0} if deadline is not None else {}
    # Ranks and LIMIT cannot turn a complete offset-zero miss into a hit.
    # Compare the generated WHERE and every predicate bind, including JSON
    # scope, currency, suppression and quarantine. A new request starts fresh.
    predicate = None
    if read_window is not None and deadline is not None and not values["offset"] and not include_total_count:
        predicate = (count_sql, count_values)

    def incomplete(*, pool: bool = False) -> Dict[str, Any]:
        if deadline is not None:
            timings.setdefault("timeout_phase", "pool" if pool else "deadline")
        return {
            "rows": [], "total_count": 0, "query_ms": int((time.perf_counter() - started) * 1000),
            "query_timeout": True, "table_missing": False, "scope": scope_token, **timings,
            **({"pool_exhausted": True} if pool else {"deadline_exhausted": True}),
        }

    try:
        if deadline is not None:
            # A caller can shorten the stage, never extend it. The same
            # absolute deadline travels through a probe miss, page and count.
            deadline = min(deadline, started + timeout_seconds)
            _remaining_ms(deadline)
        if title_first:
            try:
                title_rows, title_capped = await _title_page(
                    database=database, query=query, constraints=title_constraints, binds=title_binds,
                    title_brand_terms=title_brand_terms if scope_token == "brand_strict" else None,
                    gates=quarantine_clause + suppression_clause, timeout=min(0.35, timeout_seconds / 3),
                    deadline=deadline, timings=timings if deadline is not None else None,
                )
            except PoolCheckoutTimeout:
                # A second query would queue for the same saturated pool.
                return incomplete(pool=True)
            except TimeoutError:
                if deadline is not None:
                    return incomplete()
                # A slow statement can still use ordinary recall on this request.
                title_rows, title_capped, title_probe_timeout = [], False, True
            elapsed = time.perf_counter() - started
            if title_rows:
                return {
                    "rows": title_rows, "total_count": len(title_rows), "query_ms": int(elapsed * 1000),
                    "query_timeout": False, "table_missing": False, "scope": scope_token,
                    "title_matched": True, "title_capped": title_capped, **timings,
                }
            # Preserve semantic/ingredient recall on misses. Charge the probe to
            # this stage rather than extending its database timeout.
            timeout_seconds = max(0.001, timeout_seconds - elapsed)
            timeout_ms = max(1, int(timeout_seconds * 1000))
        rows = None
        total_count = 0
        if deadline is not None:
            # No retry outside the transaction, even on a setup failure.
            if predicate is not None and read_window.empty_predicate == predicate:
                return {
                    "rows": [], "total_count": 0, "query_ms": 0, "query_timeout": False,
                    "table_missing": False, "scope": scope_token, "skipped_equivalent": True, **timings,
                }
            rows, total_count = await _bounded_seed_page(
                database, query_sql, query_values, deadline=deadline, timings=timings,
                count_sql=count_sql if include_total_count else None, count_values=count_values,
            )
            _remaining_ms(deadline)
        elif (
            _database_supports_statement_timeout(database)
            and hasattr(database, "transaction")
            and hasattr(database, "execute")
        ):
            try:
                async with database.transaction():
                    await database.execute(f"SET LOCAL statement_timeout = {timeout_ms}")
                    rows = await database.fetch_all(query_sql, query_values)
                    if include_total_count:
                        try:
                            count_row = await database.fetch_one(count_sql, count_values)
                            total_count = int(
                                (count_row.get("total_count") if isinstance(count_row, dict) else dict(count_row).get("total_count"))
                                or 0
                            )
                        except Exception:
                            total_count = len(rows or [])
                    else:
                        total_count = len(rows or [])
            except Exception as exc:
                if _is_missing_external_seed_table(exc):
                    return {
                        "rows": [],
                        "total_count": 0,
                        "query_ms": int((time.perf_counter() - started) * 1000),
                        "query_timeout": False,
                        "table_missing": True,
                    }
                if _is_external_seed_query_timeout(exc):
                    return {
                        "rows": [],
                        "total_count": 0,
                        "query_ms": int((time.perf_counter() - started) * 1000),
                        "query_timeout": True,
                        "table_missing": False,
                    }
                rows = await asyncio.wait_for(
                    database.fetch_all(query_sql, query_values),
                    timeout=timeout_seconds,
                )
                if include_total_count:
                    try:
                        count_row = await asyncio.wait_for(
                            database.fetch_one(count_sql, count_values),
                            timeout=timeout_seconds,
                        )
                        total_count = int(
                            (
                                count_row.get("total_count")
                                if isinstance(count_row, dict)
                                else dict(count_row).get("total_count")
                            )
                            or 0
                        )
                    except Exception:
                        total_count = len(rows or [])
                else:
                    total_count = len(rows or [])
        else:
            rows = await asyncio.wait_for(
                database.fetch_all(query_sql, query_values),
                timeout=timeout_seconds,
            )
            if include_total_count:
                try:
                    count_row = await asyncio.wait_for(
                        database.fetch_one(count_sql, count_values),
                        timeout=timeout_seconds,
                    )
                    total_count = int(
                        (
                            count_row.get("total_count")
                            if isinstance(count_row, dict)
                            else dict(count_row).get("total_count")
                        )
                        or 0
                    )
                except Exception:
                    total_count = len(rows or [])
            else:
                total_count = len(rows or [])
        if total_count <= 0:
            total_count = len(rows or [])
        page = [dict(row) for row in (rows or [])]
        if deadline is not None:
            _remaining_ms(deadline)
            if not page and predicate is not None:
                read_window.empty_predicate = predicate
        return {
            "rows": page,
            "total_count": total_count,
            "query_ms": int((time.perf_counter() - started) * 1000),
            "query_timeout": False,
            "table_missing": False,
            "scope": str(scope or "default"),
            "lean_where_applied": lean_where_applied,
            **timings,
            **({"title_probe_timeout": True} if title_probe_timeout else {}),
        }
    except _InvalidSeedPage:
        return {
            "rows": [], "source_unavailable": True, "query_timeout": False,
            "query_ms": int((time.perf_counter() - started) * 1000), **timings,
        }
    except asyncio.TimeoutError as exc:
        if deadline is not None:
            return incomplete(pool=isinstance(exc, PoolCheckoutTimeout))
        return {
            "rows": [],
            "total_count": 0,
            "query_ms": int((time.perf_counter() - started) * 1000),
            "query_timeout": True,
            "table_missing": False,
        }
    except Exception as exc:
        if _is_missing_external_seed_table(exc):
            return {
                "rows": [],
                "total_count": 0,
                "query_ms": int((time.perf_counter() - started) * 1000),
                "query_timeout": False,
                "table_missing": True,
            }
        if _guarded_sql_timeout(exc) or (deadline is None and _is_external_seed_query_timeout(exc)):
            if deadline is not None:
                return incomplete()
            return {
                "rows": [],
                "total_count": 0,
                "query_ms": int((time.perf_counter() - started) * 1000),
                "query_timeout": True,
                "table_missing": False,
            }
        raise


def dedupe_external_seed_rows(rows: List[Dict[str, Any]], *, limit: int) -> List[Dict[str, Any]]:
    seen: set[str] = set()
    deduped: List[Dict[str, Any]] = []
    max_items = max(1, int(limit or 1))
    for raw in rows or []:
        seed_row = dict(raw or {})
        seed_data = ensure_json_obj(seed_row.get("seed_data"))
        snapshot = ensure_json_obj(seed_data.get("snapshot"))
        canonical_url = (
            str(seed_row.get("canonical_url") or "").strip()
            or str(snapshot.get("canonical_url") or "").strip()
            or str(snapshot.get("destination_url") or "").strip()
            or str(seed_data.get("canonical_url") or "").strip()
            or str(seed_data.get("destination_url") or "").strip()
        )
        destination_url = (
            str(seed_row.get("destination_url") or "").strip()
            or str(snapshot.get("destination_url") or "").strip()
            or str(snapshot.get("canonical_url") or "").strip()
            or str(seed_data.get("destination_url") or "").strip()
            or str(seed_data.get("canonical_url") or "").strip()
        )
        external_product_id = (
            str(seed_row.get("external_product_id") or "").strip()
            or str(seed_data.get("external_product_id") or "").strip()
            or str(snapshot.get("external_product_id") or "").strip()
            or stable_external_product_id(canonical_url or destination_url or str(seed_row.get("id") or ""))
        )
        if not external_product_id or external_product_id in seen:
            continue
        seen.add(external_product_id)
        deduped.append(seed_row)
        if len(deduped) >= max_items:
            break
    return deduped
