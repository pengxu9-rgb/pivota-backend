"""offers.resolve: a partner names the product by GTIN, product URL or brand + name + variant (P5).

Today a partner can ask `offers.resolve` about a product only by OUR id (`product.product_id` /
`product.sku_id`). This module reads three more ways of naming it, and is read ONLY when the caller
named no product id (an id always wins):

  - `gtin`: a GS1 barcode, ASCII digits only, 8/12/13/14 long, with a valid check digit, compared
    as the 14-digit form (left-padded with zeros, GS1's own rule). Matched EXACTLY against the
    barcodes we store: `catalog_products.gtin` (GTIN-14, mig 178) and `catalog_skus.barcode` (the
    source's barcode as given, mig 262), through intake identity's `gtin_spellings` (the 14-digit
    form and its zero-stripped 13/12/8 forms). A barcode on a SKU names ONE VARIANT: the answer is
    for that variant (`product.sku_id` = its `source_variant_id`), and a barcode on two or more SKUs
    of one listing is `ambiguous`. A RESTRICTED-CIRCULATION code (GS1 prefixes 02, 04, 20-29; a GTIN-8
    starting 0 or 2) is a store's own local number, so one store's code can be another retailer's
    product: it is valid input and is never matched (`unresolved`, reason `restricted_gtin`).
  - `product_url`: an http(s) URL of at most 2048 characters, normalised (scheme and host lower-case,
    `www.` dropped, default port dropped, fragment dropped, a trailing slash dropped, tracking query
    parameters dropped, every other query parameter KEPT and sorted -- a store that names its
    product in the query (`detail?prdtNo=A`, `?product_no=12`, `?product_id=50`) is two products
    for two values). A host whose listing keys `retailer_listing_identity` knows
    (catalog_enrichment_agent.ingestion._LISTING_QUERY_KEYS) keeps exactly those keys. A URL with no
    path (a homepage) names no listing, nor does a fragment route (`#/product/12`, `#!/item/5`:
    the page is a router, and the route the fragment names is dropped with it), on either side: such
    a URL is `unresolved`, and a stored one never matches. Matched
    EXACTLY, after the same normalisation, against `catalog_products.canonical_url` and the active
    seed's `external_product_seeds.canonical_url` -- never `destination_url`, the affiliate network's
    tracking link, which normalises alike for a whole network. The SQL `LIKE` below is only a
    PREFILTER that can never decide a match: every row it returns is normalised here and compared for
    equality, and a prefilter that hits its cap never resolves. A URL is NEVER fetched.
  - `product` (`brand`, `title`, `variant_title`): never resolved by text here. It is only checked
    and echoed back (`partner_anchor`) for a later live search.

A FUZZY MATCH IS THE BUG THIS AVOIDS. A fallback once matched seeds across merchants by title/URL
`LIKE` and served another seller. So: one stored product -> resolved to it; none -> `unresolved`;
several distinct products -> `ambiguous`, no offers -- UNLESS every matched listing is a member of ONE
resolved group (the matcher-verdict evidence `_read_resolved_members` reads, the cross-merchant
matching M2 group) and group-siblings serving is on: then the group's keeper listing answers. Never
content_key equality. A stored product is one live catalog listing (`catalog_products.product_key`:
unsuppressed, `sync_status = 'live'`, not a test merchant's); a seed counts as the listing(s) it is
mirrored to, or, unmirrored, as its `external_product_id` (one product sold in two markets is two
seed rows with one id). A resolved product is named by its catalog signature (`pivota_signature_id`),
or, for an unmirrored seed, its `external_product_id`.

COST. The lookups run in one transaction under ONE deadline (LOOKUP_DEADLINE_SECONDS, client side),
and before each statement the server's `statement_timeout` is set to what remains of it less 250 ms,
so Postgres cancels a slow statement before the client gives up. They select only the columns they
read, and use the partial btrees on
the barcodes, prod's `idx_eps_active_any_canonical_url_trgm` (migration 270, `status = 'active'`) for
seeds and migration 306's trigram GIN on `LOWER(catalog_products.canonical_url)`. A lookup that fails
or times out (a resolved-group read included) is `unavailable` (retriable), never `unresolved`.

Switch: OFFERS_RESOLVE_PARTNER_INPUT = off (default) | authenticated | on, read per call.
Authenticated mode requires an active partner before lookup. Legacy on is process-wide. Off, none of this runs and
offers.resolve answers byte for byte as before. On, a request that carries no partner field also
answers byte for byte as before.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, FrozenSet, Iterable, List, Mapping, Optional, Tuple
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

logger = logging.getLogger(__name__)

PARTNER_INPUT_ENV = "OFFERS_RESOLVE_PARTNER_INPUT"

GTIN_LENGTHS = frozenset({8, 12, 13, 14})
PRODUCT_URL_MAX_CHARS = 2048
PRODUCT_FIELD_MAX_CHARS = 300
PRODUCT_FIELDS = ("brand", "title", "variant_title")
# Query parameters that name no product: the tracking keys of services/external_seed_destination_liveness
# (`_IDENTITY_IGNORED_QUERY_*`, minus `variant`, which names a variant here), by prefix or by key,
# compared case-folded. NOT `ref`, `src`, `source` or `aff`: that module's own measurement is that such a
# key can carry the product id on a handle-less URL (`/item?ref=SKU1`), and dropping one would make two
# products one. Kept, a partner's `?ref=partner` only fails to match (unresolved), never mismatches.
TRACKING_QUERY_PREFIXES = ("utm_", "mc_")
TRACKING_QUERY_KEYS = frozenset({
    "gclid", "fbclid", "yclid", "msclkid", "dclid", "gbraid", "wbraid", "ttclid", "igshid", "srsltid",
    "_ga", "_gl",
})
# Rows one prefilter may return. A prefilter that returns this many may have left out an exact match,
# so it never resolves (see `decide`).
URL_PREFILTER_CAP = 50
# Barcode hits (one per listing gtin, one per SKU) read for one GTIN. As many means some may be unread:
# never resolves.
GTIN_ROW_CAP = 20
# The whole lookup's client deadline (every statement in series), and how much earlier the server's
# statement_timeout ends than the client's wait for that statement. 250 ms, not 100: Postgres raises the
# cancel about 150 ms after statement_timeout (measured on PostgreSQL 15, whatever the statement: a
# sleep, a scan or many short sleeps), so with 100 ms the client gave up first and the statement kept
# running; tests/test_offers_resolve_partner_input_postgres.py pins that the server cancels first.
LOOKUP_DEADLINE_SECONDS = 1.5
SERVER_MARGIN_SECONDS = 0.25
# At most this many query key=value pairs join the URL prefilter (each an indexed LIKE conjunct).
URL_PREFILTER_MAX_PAIRS = 4

BY_VALUES = ("product_id", "product_group_id", "gtin", "product_url", "product", "none")
STATUS_VALUES = ("resolved", "ambiguous", "unresolved", "unavailable")
REFUSAL_REASONS = ("gtin_invalid", "product_url_invalid", "product_invalid")
RESTRICTED_GTIN_REASON = "restricted_gtin"
# The refusals by name a caller gets for a bad input; none of them carries `subject_resolution`.
NAMED_REFUSAL_REASONS = frozenset({"market_invalid", "market_not_priced", *REFUSAL_REASONS})

_ASCII_DIGITS = re.compile(r"[0-9]+")
_HOST_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HOST = re.compile(rf"{_HOST_LABEL}(?:\.{_HOST_LABEL})+")
_DEFAULT_PORTS = {"http": 80, "https": 443}
# The crawl lane's synthetic SKU repeats the PRODUCT barcode next to the native variant's: it names no
# variant (services/intake_identity._variant_title reads it the same way).
_CANONICAL_SKU_SUFFIX = "::canonical"


def partner_input_enabled(env: Optional[Mapping[str, str]] = None) -> bool:
    """The route separately checks credentials in authenticated mode."""
    source = os.environ if env is None else env
    return str(source.get(PARTNER_INPUT_ENV) or "").strip().lower() in {"on", "authenticated"}


def partner_auth_required() -> bool:
    return str(os.environ.get(PARTNER_INPUT_ENV) or "").strip().lower() == "authenticated"


# ── the inputs ────────────────────────────────────────────────────────────────────────────────


def _unnamed(raw: Any) -> bool:
    """Absent, null or a blank string names nothing (the market rule of the same route)."""
    return raw is None or (isinstance(raw, str) and not raw.strip())


def gs1_check_digit_ok(digits: str) -> bool:
    """GS1 mod-10: weights 3,1,3,... from the digit left of the check digit, leftwards."""
    body, check = digits[:-1], digits[-1]
    weighted = sum(int(d) * (3 if i % 2 == 0 else 1) for i, d in enumerate(reversed(body)))
    return (10 - weighted % 10) % 10 == int(check)


def gtin14_or_none(raw: Any) -> Optional[str]:
    """The GTIN-14 a partner's `gtin` names, or None when it is not one.

    ASCII digits only (`[0-9]`, so a full-width or Arabic-Indic digit is refused, not read as a
    digit), 8/12/13/14 long, not all zeros, check digit valid; surrounding whitespace is trimmed,
    nothing inside is. GS1 right-aligns the shorter forms inside the 14-digit one, so the comparison
    form is the code left-padded with zeros to 14."""
    if not isinstance(raw, str):
        return None
    digits = raw.strip()
    if not _ASCII_DIGITS.fullmatch(digits) or len(digits) not in GTIN_LENGTHS:
        return None
    if not any(d != "0" for d in digits) or not gs1_check_digit_ok(digits):
        return None
    return digits.zfill(14)


def gtin_is_restricted(gtin14: str) -> bool:
    """A GS1 RESTRICTED-CIRCULATION number: a code a store assigns for its own use (variable-measure,
    in-store, coupons), not a product's global identity. On the 14-digit form: a GTIN-8 (six leading
    zeros) starting 0 or 2; else the GTIN-13 prefix 02, 04 or 20-29 -- which is also a UPC-12 starting 2
    or 4, and the zero-padded GTIN-14 of either."""
    if gtin14.startswith("000000"):
        return gtin14[6] in "02"
    prefix = gtin14[1:3]
    return prefix in ("02", "04") or prefix[0] == "2"


def _has_control_or_space(text: str) -> bool:
    return any(ch.isspace() or unicodedata.category(ch).startswith("C") for ch in text)


def _is_tracking_key(key: str) -> bool:
    folded = key.strip().casefold()
    return folded.startswith(TRACKING_QUERY_PREFIXES) or folded in TRACKING_QUERY_KEYS


def _listing_query_keys(host: str) -> Optional[Tuple[str, ...]]:
    """The query keys a store names its listing by, when retailer_listing_identity knows the host."""
    from services.catalog_enrichment_agent.ingestion import _LISTING_QUERY_KEYS

    return _LISTING_QUERY_KEYS.get(host)


def _split_url(raw: Any) -> Optional[Tuple[str, str, str, str, List[Tuple[str, str]], str]]:
    """(scheme, host, port part, path, query pairs, fragment) of an http(s) product URL we can read, or None."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text or len(text) > PRODUCT_URL_MAX_CHARS or _has_control_or_space(text):
        return None
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in _DEFAULT_PORTS or "@" in parts.netloc:
        return None
    host = (parts.hostname or "").lower()
    # A dotted name whose last label is all digits is an IPv4 literal, not a store's host.
    if not _HOST.fullmatch(host) or host.rsplit(".", 1)[-1].isdigit():
        return None
    if host.startswith("www."):
        host = host[4:]
    port_part = f":{port}" if port is not None and port != _DEFAULT_PORTS[scheme] else ""
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    return scheme, host, port_part, parts.path.rstrip("/"), pairs, parts.fragment


def normalize_product_url(raw: Any) -> Optional[str]:
    """`raw` as the one form a partner's URL and a stored URL are compared in, or None when it is not
    an http(s) URL we can read.

    scheme and host lower-case; a leading `www.` dropped; the scheme's default port dropped; the
    fragment dropped; a trailing slash dropped; tracking query parameters (TRACKING_QUERY_*) dropped
    and every other one kept, sorted by key then value (keys and values exact). A host in
    `_LISTING_QUERY_KEYS` keeps exactly its listing keys. The path is otherwise kept as written (paths
    are case-sensitive). Refused: not a string, longer than 2048 characters, whitespace or a control
    character anywhere, another scheme, credentials, a port that is not a number, a host that is not
    a dotted DNS name (an IP literal included)."""
    split = _split_url(raw)
    if split is None:
        return None
    scheme, host, port_part, path, pairs, _fragment = split
    listing_keys = _listing_query_keys(host)
    if listing_keys:
        kept = [(k, v) for k, v in pairs if k in listing_keys]
    else:
        kept = [(k, v) for k, v in pairs if not _is_tracking_key(k)]
    query = f"?{urlencode(sorted(kept), quote_via=quote)}" if kept else ""
    return f"{scheme}://{host}{port_part}{path}{query}"


def product_url_listing(raw: Any) -> Optional[str]:
    """`normalize_product_url(raw)` when the URL names a LISTING, else None: it has a path (a homepage
    names none), its fragment is not a route (`#/product/12`, `#!/item/5`: the normalised form drops
    the fragment, so two routed products would be one URL), and a host that names its listing in the
    query (`_LISTING_QUERY_KEYS`) carries each of its keys exactly once with a value."""
    split = _split_url(raw)
    if split is None or not split[3] or split[5].startswith(("/", "!")):
        return None
    listing_keys = _listing_query_keys(split[1])
    if listing_keys:
        for key in listing_keys:
            if len([v for k, v in split[4] if k == key and v.strip()]) != 1:
                return None
    return normalize_product_url(raw)


def _clean_text(value: str) -> str:
    """A partner's text with control characters removed and whitespace collapsed (for the echo)."""
    kept = "".join(ch for ch in value if not unicodedata.category(ch).startswith("C"))
    return re.sub(r"\s+", " ", kept).strip()


class PartnerInputRefused(Exception):
    """A partner input that is malformed, refused by name. The value is never echoed."""

    _MESSAGES = {
        "gtin_invalid": (
            "`gtin` must be a GS1 barcode: 8, 12, 13 or 14 ASCII digits with a valid check digit; "
            "nothing was looked up."
        ),
        "product_url_invalid": (
            "`product_url` must be one http(s) URL of a product page, at most 2048 characters; "
            "nothing was looked up, and a URL is never fetched."
        ),
        "product_invalid": (
            "`product.brand`, `product.title` and `product.variant_title` must each be a string of at "
            "most 300 characters; nothing was looked up."
        ),
    }

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason

    def response(self) -> Dict[str, Any]:
        return {
            "status": "error",
            "offers": [],
            "offers_count": 0,
            "error": {
                "code": self.reason.upper(),
                "reason": self.reason,
                "message": self._MESSAGES[self.reason],
            },
        }


@dataclass(frozen=True)
class PartnerInput:
    """What a partner named, validated. `by` is the input the answer is decided by: the first present
    of gtin, product_url, product."""

    gtin14: Optional[str] = None
    gtin_as_sent: Optional[str] = None
    product_url: Optional[str] = None
    product: Dict[str, str] = field(default_factory=dict)

    @property
    def by(self) -> str:
        if self.gtin14:
            return "gtin"
        if self.product_url:
            return "product_url"
        if self.product:
            return "product"
        return "none"

    def anchor(self) -> Dict[str, Any]:
        """The caller's own inputs, sanitised and capped: never anything of ours."""
        out: Dict[str, Any] = {}
        if self.gtin_as_sent:
            out["gtin"] = self.gtin_as_sent
        if self.product_url:
            out["product_url"] = self.product_url
        if self.product:
            out["product"] = dict(self.product)
        return out


def carries_partner_input(*, gtin: Any = None, product_url: Any = None, product: Optional[Mapping[str, Any]] = None,
                          product_url_conflict: bool = False) -> bool:
    """The request names something by a partner field (blank and null name nothing)."""
    return (
        product_url_conflict
        or not _unnamed(gtin)
        or not _unnamed(product_url)
        or any(not _unnamed((product or {}).get(key)) for key in PRODUCT_FIELDS)
    )


def read_partner_input(
    *, gtin: Any = None, product_url: Any = None, product: Optional[Mapping[str, Any]] = None,
    product_url_conflict: bool = False,
) -> PartnerInput:
    """The partner's inputs, or PartnerInputRefused naming the first malformed one (gtin, then
    product_url, then product). Absent, null and blank values name nothing. `product_url_conflict`:
    the request sent `product_url` and `productUrl` with different values (one URL, or it is refused)."""
    gtin14: Optional[str] = None
    gtin_as_sent: Optional[str] = None
    if not _unnamed(gtin):
        gtin14 = gtin14_or_none(gtin)
        if gtin14 is None:
            raise PartnerInputRefused("gtin_invalid")
        gtin_as_sent = str(gtin).strip()
    if product_url_conflict:
        raise PartnerInputRefused("product_url_invalid")
    url: Optional[str] = None
    if not _unnamed(product_url):
        url = normalize_product_url(product_url)
        if url is None:
            raise PartnerInputRefused("product_url_invalid")
    described: Dict[str, str] = {}
    for key in PRODUCT_FIELDS:
        value = (product or {}).get(key)
        if _unnamed(value):
            continue
        if not isinstance(value, str) or len(value.strip()) > PRODUCT_FIELD_MAX_CHARS:
            raise PartnerInputRefused("product_invalid")
        cleaned = _clean_text(value)[:PRODUCT_FIELD_MAX_CHARS]
        if cleaned:
            described[key] = cleaned
    return PartnerInput(gtin14=gtin14, gtin_as_sent=gtin_as_sent, product_url=url, product=described)


# ── the decision ───────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Listing:
    """One stored product a partner input matched exactly.

    product_id   the id it is answered under (its signature; an unmirrored seed's external_product_id),
                 None when it has none.
    product_key  its catalog listing (None for an unmirrored seed: it can be in no resolved group).
    variant_ids  the variants of it the GTIN named (non-synthetic SKUs carrying the barcode)."""

    product_id: Optional[str]
    product_key: Optional[str] = None
    merchant_id: Optional[str] = None
    variant_ids: FrozenSet[str] = frozenset()


@dataclass(frozen=True)
class SubjectOutcome:
    status: str
    product_id: Optional[str] = None
    sku_id: Optional[str] = None
    candidates: int = 0
    reason: Optional[str] = None


class GroupReadUnavailable(Exception):
    """The resolved-group evidence could not be read: nothing is known, so the answer is `unavailable`."""


# (database, the matched listings' product keys) -> the keeper product_key of the ONE resolved group
# they all belong to, or None. Supplied by the route (`_partner_input_group_keeper`), which owns the
# resolved-group reads; None when group-siblings serving is off.
GroupKeeper = Callable[[Any, List[str]], Awaitable[Optional[str]]]


async def decide(
    identities: Mapping[str, Listing],
    *,
    overflow: bool = False,
    database: Any = None,
    group_keeper: Optional[GroupKeeper] = None,
    merchant_scope: Optional[str] = None,
    excluded_merchants: Iterable[str] = (),
) -> SubjectOutcome:
    """identities: one key per distinct stored product that matched exactly.

    A prefilter or row cap that was reached may have hidden another match: never resolved (ambiguous
    when something matched, unresolved when nothing did). A GTIN on two or more SKUs of one listing:
    ambiguous. One product named by an id: resolved to it (and its one variant, when the GTIN named
    one). Several: resolved ONLY to the keeper of the one resolved group they all belong to (the
    route's `group_keeper`), and only when the keeper is live, allowed and, under a merchant scope,
    that merchant's; when the GTIN named variants, the keeper must be one of the matches with its one
    variant. Anything else: ambiguous, never a pick."""
    count = len(identities)
    if overflow:
        return SubjectOutcome("ambiguous" if count else "unresolved", candidates=count)
    if count == 0:
        return SubjectOutcome("unresolved")
    listings = list(identities.values())
    if any(len(listing.variant_ids) >= 2 for listing in listings):
        return SubjectOutcome("ambiguous", candidates=count)
    if count == 1:
        only = listings[0]
        if not only.product_id:
            return SubjectOutcome("unresolved", candidates=1)
        return SubjectOutcome("resolved", product_id=only.product_id, sku_id=next(iter(only.variant_ids), None),
                              candidates=1)
    keys = [listing.product_key for listing in listings]
    if group_keeper is None or database is None or not all(keys):
        return SubjectOutcome("ambiguous", candidates=count)
    keeper_key = await group_keeper(database, [k for k in keys if k])
    if not keeper_key:
        return SubjectOutcome("ambiguous", candidates=count)
    keeper = await _keeper_listing(database, keeper_key, merchant_scope=merchant_scope,
                                   excluded_merchants=excluded_merchants)
    if keeper is None:
        return SubjectOutcome("ambiguous", candidates=count)
    sku_id: Optional[str] = None
    if any(listing.variant_ids for listing in listings):
        mine = identities.get(f"cp:{keeper_key}")
        if mine is None or len(mine.variant_ids) != 1:
            return SubjectOutcome("ambiguous", candidates=count)
        sku_id = next(iter(mine.variant_ids))
    return SubjectOutcome("resolved", product_id=keeper, sku_id=sku_id, candidates=count)


def _live_listing_clause(alias: str, *, scoped: bool) -> str:
    """A listing that may be matched: unsuppressed, live, not a test merchant's (and the scope's), and, with
    SELLER_EXCLUSION on, not marked by a person's exclusion of its seller (ADR-033 P4: an excluded seller's
    listing never names the product, so a barcode or URL it shares with another seller's still resolves to that
    one). With the switch off the clause is byte for byte what it was."""
    from services.seller_admission.exclusion_check import mark_clause

    scope = f" AND {alias}.merchant_id = :merchant_scope" if scoped else ""
    return (
        f"{alias}.suppression_reason IS NULL AND {alias}.suppressed_at IS NULL"
        f" AND {alias}.sync_status = 'live'"
        f" AND NOT ({alias}.merchant_id = ANY(:excluded_merchants)){scope}{mark_clause(alias)}"
    )


def _exclusion_values(excluded_merchants: Iterable[str], merchant_scope: Optional[str]) -> Dict[str, Any]:
    # "" pads an empty list: an untyped empty array cannot be bound, and "" is never a merchant id.
    values: Dict[str, Any] = {"excluded_merchants": sorted({str(m) for m in excluded_merchants if m}) or [""]}
    if merchant_scope:
        values["merchant_scope"] = merchant_scope
    return values


KEEPER_SQL_TEMPLATE = """
    SELECT cp.product_key, cp.pivota_signature_id
    FROM catalog_products cp
    WHERE cp.product_key = :keeper_key
      AND {live}
    """


async def _keeper_listing(database: Any, keeper_key: str, *, merchant_scope: Optional[str],
                          excluded_merchants: Iterable[str]) -> Optional[str]:
    """The keeper listing's signature, when it is live, allowed and (scoped) the scope's merchant's."""
    rows = await _fetch_all(
        database,
        KEEPER_SQL_TEMPLATE.format(live=_live_listing_clause("cp", scoped=bool(merchant_scope))),
        {"keeper_key": keeper_key, **_exclusion_values(excluded_merchants, merchant_scope)},
    )
    sig = str((rows[0] if rows else {}).get("pivota_signature_id") or "").strip()
    return sig or None


# ── the lookups (exact matches in our own stored data; nothing is fetched) ─────────────────────


def gtin_spellings_for(gtin14: str) -> List[str]:
    """Every digit string a writer may have stored for this GTIN-14 (intake identity's rule)."""
    from services.intake_identity import gtin_spellings

    return gtin_spellings(gtin14)


def gtin_lookup_sql(n_spellings: int, *, scoped: bool) -> str:
    """One row per way a live listing carries one of `n_spellings` bound barcodes (:b0..): its own
    gtin (no SKU), or a live SKU's barcode (that SKU and its variant). Each arm is an IN-list on a
    partial btree (idx_catalog_products_gtin, idx_catalog_skus_barcode)."""
    if n_spellings < 1:
        raise ValueError("gtin_lookup_sql needs at least one spelling")
    ph = ", ".join(f":b{i}" for i in range(n_spellings))
    live = _live_listing_clause("cp", scoped=scoped)
    return f"""
        SELECT hit.product_key, hit.merchant_id, hit.pivota_signature_id, hit.sku_key, hit.source_variant_id
        FROM (
            SELECT cp.product_key, cp.merchant_id, cp.pivota_signature_id,
                   CAST(NULL AS TEXT) AS sku_key, CAST(NULL AS TEXT) AS source_variant_id
            FROM catalog_products cp
            WHERE cp.gtin IN ({ph})
              AND {live}
            UNION ALL
            SELECT cp.product_key, cp.merchant_id, cp.pivota_signature_id,
                   CAST(cs.sku_key AS TEXT), CAST(cs.source_variant_id AS TEXT)
            FROM catalog_skus cs
            JOIN catalog_products cp ON cp.product_key = cs.product_key
            WHERE cs.barcode IN ({ph})
              AND cs.suppression_reason IS NULL
              AND cs.suppressed_at IS NULL
              AND {live}
        ) hit
        ORDER BY hit.product_key, hit.sku_key
        LIMIT {GTIN_ROW_CAP}
        """


def _row(row: Any) -> Dict[str, Any]:
    if isinstance(row, dict):
        return row
    try:
        return dict(row._mapping)  # type: ignore[attr-defined]
    except AttributeError:
        return dict(row)


async def _fetch_all(database: Any, sql: str, values: Dict[str, Any]) -> List[Dict[str, Any]]:
    """One statement through the lookup's budgeted database (`_BudgetedDb`): it carries the
    deadline, client and server side."""
    rows = await database.fetch_all(sql, values)
    return [_row(r) for r in rows or []]


async def lookup_gtin(
    database: Any, gtin14: str, *, merchant_scope: Optional[str], excluded_merchants: Iterable[str] = (),
) -> Tuple[Dict[str, Listing], bool]:
    """(the listings carrying the GTIN, whether the row cap was reached)."""
    spellings = gtin_spellings_for(gtin14)
    values: Dict[str, Any] = {f"b{i}": s for i, s in enumerate(spellings)}
    values.update(_exclusion_values(excluded_merchants, merchant_scope))
    rows = await _fetch_all(database, gtin_lookup_sql(len(spellings), scoped=bool(merchant_scope)), values)
    found: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        key = str(row.get("product_key") or "").strip()
        if not key:
            continue
        entry = found.setdefault(key, {
            "product_id": str(row.get("pivota_signature_id") or "").strip() or None,
            "merchant_id": row.get("merchant_id"),
            "variants": set(),
        })
        sku_key = str(row.get("sku_key") or "")
        variant = str(row.get("source_variant_id") or "").strip()
        if sku_key and not sku_key.endswith(_CANONICAL_SKU_SUFFIX) and variant:
            entry["variants"].add(variant)
    identities = {
        f"cp:{key}": Listing(e["product_id"], key, e["merchant_id"], frozenset(e["variants"]))
        for key, e in found.items()
    }
    return identities, len(rows) >= GTIN_ROW_CAP


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def url_prefilter_pattern(normalized: str) -> str:
    """The LIKE prefilter for a normalised URL: its host and path, lower-cased, anywhere in the stored
    URL (so `www.`, a trailing slash, a query or a fragment on the stored side do not hide it). It
    only narrows the rows read; equality after normalisation decides."""
    rest = normalized.split("://", 1)[1]
    host_path = rest.split("?", 1)[0]
    return f"%{_escape_like(host_path.lower())}%"


def url_prefilter_pair_patterns(normalized: str) -> List[str]:
    """One more LIKE conjunct per kept query pair (`%product\\_no=12%`), so a store that names its
    products in the query is narrowed to the asked product, not capped at its first 50 rows. Only a
    pair spelt with unreserved characters joins (its percent-encoded and plain spellings are the same
    string, so a stored URL cannot hide it), at most URL_PREFILTER_MAX_PAIRS of them; the others are
    still compared exactly after normalisation."""
    query = normalized.split("?", 1)[1] if "?" in normalized else ""
    out: List[str] = []
    for key, value in parse_qsl(query, keep_blank_values=True):
        pair = f"{key}={value}"
        if not key or not value or quote(key, safe="") != key or quote(value, safe="") != value:
            continue
        out.append(f"%{_escape_like(pair.lower())}%")
        if len(out) >= URL_PREFILTER_MAX_PAIRS:
            break
    return out


def _pair_conjuncts(column: str, n_pairs: int) -> str:
    return "".join(f"\n      AND LOWER({column}) LIKE :url_q{i} ESCAPE '\\'" for i in range(n_pairs))


def _prefilter_values(listing_url: str) -> Dict[str, Any]:
    values: Dict[str, Any] = {"url_like": url_prefilter_pattern(listing_url)}
    for i, pattern in enumerate(url_prefilter_pair_patterns(listing_url)):
        values[f"url_q{i}"] = pattern
    return values


def _n_pairs(values: Mapping[str, Any]) -> int:
    return sum(1 for key in values if key.startswith("url_q"))


def seed_url_prefilter_sql(n_pairs: int = 0) -> str:
    """Prod's idx_eps_active_any_canonical_url_trgm (recorded in migration 270) is keyed on
    `gin (lower(canonical_url) gin_trgm_ops) WHERE status = 'active'`, which this predicate matches. The
    older 051 index adds `attached_product_key IS NULL`, true of 5 of 26,950 active rows (2026-10-19):
    a seed attached to a listing is still a seed this URL names, so the predicate does not add it."""
    return f"""
    SELECT id, external_product_id, canonical_url
    FROM external_product_seeds
    WHERE status = 'active'
      AND LOWER(canonical_url) LIKE :url_like ESCAPE '\\'{_pair_conjuncts("canonical_url", n_pairs)}
    ORDER BY id
    LIMIT {URL_PREFILTER_CAP}
    """


SEED_URL_PREFILTER_SQL = seed_url_prefilter_sql(0)


def mirror_source_system() -> str:
    """The source_system the seed mirror stamps on a seed's catalog row, beside source_ref = the seed's
    id (services/external_offer_dual_write: "that pair is the stable seed->product link")."""
    from services.external_offer_dual_write import MIRROR_SOURCE_SYSTEM

    return MIRROR_SOURCE_SYSTEM


# Every mirror row of the matched seeds, live or not, by the mirror's own link only (source_ref = the
# seed's id AND the mirror's source_system). Not source_product_id = external_product_id: that column is
# any writer's product id, and a row of another writer that happens to carry the same string is not this
# seed's mirror. A seed whose only mirror is suppressed, not live or a test merchant's is not served
# under its external id instead.
SEED_MIRROR_SQL = """
    SELECT source_ref, product_key, merchant_id, pivota_signature_id,
           suppression_reason, suppressed_at, sync_status
    FROM catalog_products
    WHERE source_ref = ANY(:seed_ids)
      AND source_system = :mirror_system
    ORDER BY product_key
    """


def seed_mirror_sql() -> str:
    """SEED_MIRROR_SQL; with SELLER_EXCLUSION on it also reads the mirror's exclusion mark, and a marked mirror is
    not allowed (`_mirror_allowed`). The mirror is still read, so its seed is not taken for an unmirrored one and
    served under its external id instead (ADR-033 P4)."""
    from services.seller_admission.exclusion_check import MARK_COLUMN, seller_exclusion_enabled

    if not seller_exclusion_enabled():
        return SEED_MIRROR_SQL
    return SEED_MIRROR_SQL.replace("suppressed_at, sync_status\n", f"suppressed_at, sync_status, {MARK_COLUMN}\n", 1)


def seed_servable_sql() -> str:
    """The unmirrored seeds that pass the seed lane's own gates: active, priced in the buyer market's
    serving currency (external_seed_search.SEED_SERVING_CURRENCY_CLAUSE) and past the shared quarantine
    anti-join (external_seed_search.build_seed_quarantine_anti_join) -- the predicates every seed lane of
    offers.resolve reads, imported, not spelt again."""
    from services.external_seed_search import (
        SEED_SERVING_CURRENCY_CLAUSE,
        build_seed_quarantine_anti_join,
        seed_exclusion_clause,
    )

    return f"""
    SELECT id
    FROM external_product_seeds
    WHERE id = ANY(:seed_ids)
      AND status = 'active'
      AND {SEED_SERVING_CURRENCY_CLAUSE}
    {build_seed_quarantine_anti_join()}{seed_exclusion_clause()}
    """


def catalog_url_prefilter_sql(*, scoped: bool, n_pairs: int = 0) -> str:
    """Served by migration 306's idx_catalog_products_canonical_url_trgm (LOWER(canonical_url))."""
    return f"""
        SELECT cp.product_key, cp.merchant_id, cp.pivota_signature_id, cp.canonical_url
        FROM catalog_products cp
        WHERE LOWER(cp.canonical_url) LIKE :url_like ESCAPE '\\'{_pair_conjuncts("cp.canonical_url", n_pairs)}
          AND {_live_listing_clause("cp", scoped=scoped)}
        ORDER BY cp.product_key
        LIMIT {URL_PREFILTER_CAP}
        """


def _mirror_allowed(row: Mapping[str, Any], *, merchant_scope: Optional[str], excluded: FrozenSet[str]) -> bool:
    merchant = str(row.get("merchant_id") or "").strip()
    return (
        not row.get("suppression_reason")
        and row.get("suppressed_at") is None
        and str(row.get("sync_status") or "") == "live"
        and merchant not in excluded
        and (not merchant_scope or merchant == merchant_scope)
        # ADR-033 P4: read only with SELLER_EXCLUSION on (seed_mirror_sql); absent, so None, with it off.
        and row.get("excluded_by_admission_id") is None
    )


async def lookup_product_url(
    database: Any, listing_url: str, *, merchant_scope: Optional[str], excluded_merchants: Iterable[str] = (),
    market: Optional[str] = None,
) -> Tuple[Dict[str, Listing], bool]:
    """(the listings whose stored canonical URL is `listing_url` after normalisation, whether a
    prefilter reached its cap). `market`: the buyer market an unmirrored seed must be served in."""
    prefilter = _prefilter_values(listing_url)
    n_pairs = _n_pairs(prefilter)
    excluded = frozenset(str(m) for m in excluded_merchants if m)
    identities: Dict[str, Listing] = {}

    catalog_rows = await _fetch_all(
        database,
        catalog_url_prefilter_sql(scoped=bool(merchant_scope), n_pairs=n_pairs),
        {**prefilter, **_exclusion_values(excluded, merchant_scope)},
    )
    overflow = len(catalog_rows) >= URL_PREFILTER_CAP
    for row in catalog_rows:
        if product_url_listing(row.get("canonical_url")) != listing_url:
            continue
        key = str(row.get("product_key") or "").strip()
        if key:
            identities[f"cp:{key}"] = Listing(
                str(row.get("pivota_signature_id") or "").strip() or None, key, row.get("merchant_id")
            )

    seed_rows = await _fetch_all(database, seed_url_prefilter_sql(n_pairs), prefilter)
    overflow = overflow or len(seed_rows) >= URL_PREFILTER_CAP
    seeds = [r for r in seed_rows if product_url_listing(r.get("canonical_url")) == listing_url]
    if not seeds:
        return identities, overflow
    seed_ids = [str(s.get("id") or "").strip() for s in seeds]
    mirrors = await _fetch_all(
        database,
        seed_mirror_sql(),
        # An empty list binds as an untyped array; "" is never an id (see offers.resolve's sig arm).
        {"seed_ids": [i for i in seed_ids if i] or [""], "mirror_system": mirror_source_system()},
    )
    unmirrored: List[Tuple[str, str]] = []
    for seed, seed_id in zip(seeds, seed_ids):
        external_id = str(seed.get("external_product_id") or "").strip()
        mirrored = [m for m in mirrors if seed_id and str(m.get("source_ref") or "").strip() == seed_id]
        for m in mirrored:
            if not _mirror_allowed(m, merchant_scope=merchant_scope, excluded=excluded):
                continue
            key = str(m.get("product_key") or "").strip()
            if key:
                identities[f"cp:{key}"] = Listing(
                    str(m.get("pivota_signature_id") or "").strip() or None, key, m.get("merchant_id")
                )
        # A seed with no mirror row is its own product, keyed by its external_product_id (one product in
        # two markets is two seed rows with one id). Under a merchant scope it names no seller we can
        # check, so it does not count.
        if not mirrored and not merchant_scope and seed_id:
            unmirrored.append((seed_id, external_id))
    if unmirrored:
        # ... and it counts only when the seed lane itself would serve it (currency, quarantine).
        from services.external_seed_search import seed_serving_currency

        currency = seed_serving_currency(market)
        servable: set = set()
        if currency is not None:
            rows = await _fetch_all(
                database, seed_servable_sql(),
                {"seed_ids": [i for i, _ in unmirrored], "serving_currency": currency},
            )
            servable = {str(r.get("id") or "").strip() for r in rows}
        for seed_id, external_id in unmirrored:
            if seed_id not in servable:
                continue
            if external_id:
                identities[f"ext:{external_id}"] = Listing(external_id)
            else:
                identities[f"seed:{seed_id}"] = Listing(None)
    return identities, overflow


def _supports_statement_timeout(database: Any) -> bool:
    url = str(getattr(database, "url", "") or "").strip().lower()
    return url.startswith("postgres") and hasattr(database, "transaction") and hasattr(database, "execute")


class _BudgetedDb:
    """The lookup's ONLY way to the database: every statement, the resolved-group reads included, runs
    inside one overall client deadline, and (Postgres) under a server statement_timeout of what remains
    of it less SERVER_MARGIN_SECONDS, set right before the statement, so the server always cancels
    first. A statement that would start with no more than the margin left is not sent.

    It wraps the shared Database and opens no pool. Its name avoids the "Database" suffix on purpose:
    tests/test_only_one_connection_pool.py reads any call ending in it as a second pool."""

    def __init__(self, database: Any, *, deadline: float, server_side: bool):
        self._db = database
        self.deadline = deadline
        self._server_side = server_side
        self.url = getattr(database, "url", None)

    def _remaining(self) -> float:
        remaining = self.deadline - time.perf_counter()
        if remaining <= SERVER_MARGIN_SECONDS:
            raise asyncio.TimeoutError("partner-input lookup deadline spent")
        return remaining

    async def _bounded(self, method: str, query: Any, values: Any) -> Any:
        remaining = self._remaining()
        if self._server_side:
            server_ms = max(1, int((remaining - SERVER_MARGIN_SECONDS) * 1000))
            await self._db.execute(f"SET LOCAL statement_timeout = {server_ms}")
        return await asyncio.wait_for(getattr(self._db, method)(query, values), timeout=remaining)

    async def fetch_all(self, query: Any, values: Any = None) -> Any:
        return await self._bounded("fetch_all", query, values)

    async def fetch_one(self, query: Any, values: Any = None) -> Any:
        return await self._bounded("fetch_one", query, values)


async def _bounded(database: Any, work: Callable[[Any], Awaitable[SubjectOutcome]]) -> SubjectOutcome:
    """`work(db)` under ONE deadline (LOOKUP_DEADLINE_SECONDS), in one transaction on Postgres so each
    statement's `SET LOCAL statement_timeout` holds on its connection and ends with it."""
    deadline = time.perf_counter() + LOOKUP_DEADLINE_SECONDS
    if not _supports_statement_timeout(database):
        return await work(_BudgetedDb(database, deadline=deadline, server_side=False))
    async with database.transaction():
        return await work(_BudgetedDb(database, deadline=deadline, server_side=True))


async def resolve_subject(
    database: Any,
    partner: PartnerInput,
    *,
    merchant_scope: Optional[str],
    excluded_merchants: Iterable[str] = (),
    group_keeper: Optional[GroupKeeper] = None,
    market: Optional[str] = None,
) -> SubjectOutcome:
    """The stored product `partner` names. A `product` description is never resolved by text here; a
    URL that names no listing, and a restricted-circulation GTIN, are unresolved without a lookup; a
    lookup that fails or times out is `unavailable`."""
    excluded = frozenset(str(m) for m in excluded_merchants if m)
    if partner.by == "gtin" and partner.gtin14 and gtin_is_restricted(partner.gtin14):
        return SubjectOutcome("unresolved", reason=RESTRICTED_GTIN_REASON)
    listing_url = product_url_listing(partner.product_url) if partner.by == "product_url" else None
    if partner.by not in ("gtin", "product_url") or (partner.by == "product_url" and not listing_url):
        return SubjectOutcome("unresolved")

    async def work(db: Any) -> SubjectOutcome:
        if partner.by == "gtin" and partner.gtin14:
            identities, overflow = await lookup_gtin(
                db, partner.gtin14, merchant_scope=merchant_scope, excluded_merchants=excluded
            )
        else:
            identities, overflow = await lookup_product_url(
                db, listing_url or "", merchant_scope=merchant_scope, excluded_merchants=excluded, market=market
            )
        return await decide(identities, overflow=overflow, database=db, group_keeper=group_keeper,
                            merchant_scope=merchant_scope, excluded_merchants=excluded)

    try:
        return await _bounded(database, work)
    except Exception as e:  # noqa: BLE001 -- a lookup we could not finish names nothing, and says so
        logger.warning("offers.resolve.partner_input.lookup_failed by=%s error_type=%s", partner.by, type(e).__name__)
        return SubjectOutcome("unavailable")


# ── the answer ─────────────────────────────────────────────────────────────────────────────────


def is_named_refusal(response: Any) -> bool:
    if not isinstance(response, dict) or response.get("status") != "error":
        return False
    error = response.get("error")
    return isinstance(error, dict) and error.get("reason") in NAMED_REFUSAL_REASONS


def subject_resolution(by: str, status: str, reason: Optional[str] = None) -> Dict[str, Any]:
    out: Dict[str, Any] = {"by": by, "status": status}
    if status == "unavailable":
        out["retriable"] = True
    if reason:
        out["reason"] = reason
    return out


def with_subject_resolution(
    response: Any, *, by: str, status: str, anchor: Optional[Dict[str, Any]] = None
) -> Any:
    """`response` with `subject_resolution` (and, when not resolved, `partner_anchor`). A refusal by
    name is returned as it is."""
    if not isinstance(response, dict) or is_named_refusal(response):
        return response
    out = dict(response)
    out["subject_resolution"] = subject_resolution(by, status)
    if status != "resolved":
        out["partner_anchor"] = dict(anchor or {})
    return out


def not_resolved_response(
    partner: PartnerInput, status: str, *, merchant_scope: Optional[str], why: Optional[str] = None,
) -> Dict[str, Any]:
    """The answer for a partner input that names no single stored product: no offers, and why."""
    reason = why or {
        "ambiguous": "subject_ambiguous",
        "unavailable": "subject_lookup_unavailable",
    }.get(status, "subject_unresolved")
    requested_target = {"merchant_id": merchant_scope} if merchant_scope else {}
    sources: List[Dict[str, Any]] = []
    if status == "unavailable":
        # Read by the gateway's empty-reason door as a lookup that failed (retriable).
        sources.append({"source": "partner_input", "status": "error", "reason_code": "lookup_unavailable",
                        "reason": "DB_ERROR", "ok": False})
    return {
        "status": "success",
        "input": {"product_id": None, "sku_id": None},
        "resolution_mode": "not_servable",
        "requested_target": requested_target,
        "resolved_target": None,
        "substitution_reason_codes": [],
        "offers": [],
        "offers_count": 0,
        "mapping": {
            "canonical_ref": None,
            "canonical_product_group_id": None,
            "canonical_identity_status": "no_canonical_identity",
            "candidates": [],
        },
        "metadata": {
            "source": "offers.resolve",
            "has_external": False,
            "has_internal": False,
            "merchant_scope": merchant_scope,
            "reason_code": reason.upper(),
            "reason": reason,
            "sources": sources,
        },
        "subject_resolution": subject_resolution(partner.by, status, why),
        "partner_anchor": partner.anchor(),
    }


def named_product(product_ref: Any) -> bool:
    """The caller named the product by our id (`product.product_id` or `product.sku_id`)."""
    for key in ("product_id", "sku_id"):
        value = getattr(product_ref, key, None)
        if value is not None and str(value).strip():
            return True
    return False


def product_fields_of(product_ref: Any) -> Dict[str, Any]:
    return {key: getattr(product_ref, key, None) for key in PRODUCT_FIELDS}


__all__ = [
    "BY_VALUES",
    "GroupKeeper",
    "Listing",
    "NAMED_REFUSAL_REASONS",
    "PARTNER_INPUT_ENV",
    "PartnerInput",
    "PartnerInputRefused",
    "STATUS_VALUES",
    "SubjectOutcome",
    "carries_partner_input",
    "decide",
    "gs1_check_digit_ok",
    "gtin14_or_none",
    "gtin_is_restricted",
    "gtin_lookup_sql",
    "is_named_refusal",
    "lookup_gtin",
    "lookup_product_url",
    "named_product",
    "normalize_product_url",
    "not_resolved_response",
    "partner_input_enabled",
    "product_fields_of",
    "product_url_listing",
    "read_partner_input",
    "resolve_subject",
    "subject_resolution",
    "url_prefilter_pattern",
    "with_subject_resolution",
]
