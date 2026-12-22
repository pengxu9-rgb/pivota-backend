"""Stage 3 ingestion — read validated.jsonl produced by the Stage 2 codex
routine and INSERT into the canonical four-table chain plus the seed
audit row:
  catalog_merchants  — one synthetic merchant row per validated retailer
  catalog_products   — the PDP (multi_merchant_canonical, see Phase 6)
  catalog_skus       — one synthetic 'canonical' SKU per PDP (no variants)
  catalog_offers     — one row per validated retailer offering this PDP
  external_product_seeds — kept for audit + legacy compatibility; the
                           offer's source-of-truth is now catalog_offers

Phase 7a (this revision): Phase 4 originally only wrote catalog_products
and external_product_seeds. The deployed canonical recall path
(pivot_query_service._fetch_canonical_search_rows) JOINs catalog_skus
and catalog_offers, so without those rows agent-authored PDPs were
invisible to canonical recall and only reachable via the external-seed
fallback (which itself filters out attached seeds via a Node-side gate).
This revision writes the full chain at ingestion time so agent PDPs are
shaped identically to merchant-sync PDPs.

Idempotency contract:
- An official PDP keeps its historical (brand_normalized, canonical_product_name) key, except that a
  name whose slug dropped non-Latin text hashes its full-script identity (derive_product_key).
- An explicit retailer PDP is keyed by its storefront listing URL; content identity is separate.
- An SKU is identified by (product_key + '::canonical') — one per PDP.
- An offer is identified by a deterministic id derived from
  (product_key, sku_key, destination_url) so re-runs UPSERT cleanly.
- A merchant is identified by 'agent_seed::' + slug(merchant_inferred).
- An external_product_seeds row is identified by (product_key,
  destination_url). Re-runs UPSERT.

Provenance written into catalog_products.product_payload.enrichment_meta:
  {agent_version, source_jsonl, ingested_at, candidate_attribute_summary,
   stage2_validated_at}.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import unicodedata
from typing import Any, Dict, Iterable, List, Optional, Tuple

from services.beauty_external_ranking import (
    normalize_external_seed_structured_ingredient_ids,
)
from services.category_kind import resolve_category_kind
from services.catalog_identity import make_content_key, validated_source_gtin
from services.catalog_sync_service import make_pivota_canonical_fields
from services.offer_seller_identity import (
    OFFER_TYPE_RETAILER,
    derive_offer_seller_identity,
)
from services.seed_option_evidence import (
    OPTION_EVIDENCE_KEY,
    option_evidence_enabled,
    option_evidence_for_seed,
    valid_option_evidence,
)
from services.seller_identity import (
    BANNED_BUCKET_MERCHANT_ID,
    resolve_seed_seller_identity,
)
from services.pdp_lifecycle import compute_lifecycle_stage
from services.pdp_taxonomy import derive_taxonomy_v1
from services.region_pricing import require_market_currency
from services.strong_identifier import (
    MPN_CAPTURED_AS_BARCODE,
    NO_STRONG_IDENTIFIER,
    StrongIdentifier,
    extract_strong_identifier,
)
from services.text_normalization.brand_case import proper_case_brand
from services.variant_identity import MERCHANT_ISSUED, PRODUCT_DERIVED, variant_id_provenance
from utils.crawled_price import decimal_hint_from_currency, parse_crawled_price


def variant_own_price(variant: Dict[str, Any]) -> Optional[float]:
    """The variant's OWN positive price, or None.

    One rule for every writer of a variant offer (ingest here, the backfill in
    scripts/backfill_variant_identity_skus.py): a variant is priced only when it
    carries a parseable amount > 0 under one of the keys this repo's variant
    dicts use. `price_amount` is read first, as beauty_external_ranking,
    external_seed_audit, employee_products and source_pdp_offer_image_repair
    already do, so every lane prices the same row the same way. The product's
    price is never substituted -- variants differ precisely in the things that
    carry price (30 ml vs 50 ml, a set vs a single) -- and a 0 or missing amount
    is never projected as an offer, because the serving price gate and recall
    both read catalog_offers and a priceless row there is at best inert and at
    worst a 0.00 on a PDP.

    A TEXT amount is read by utils.crawled_price, the crawl's own rule. This used to drop every
    comma, so a stored "28,80" projected as 2880 and "1.234,56" as 1.23456. The variant's own
    currency is the only signal here; an amount that needs more ("1,234" with no currency) is
    refused rather than guessed.
    """
    currency = variant.get("price_currency") or variant.get("currency")
    for key in ("price_amount", "price", "list_price"):
        raw = variant.get(key)
        if raw is None or raw == "":
            continue
        value = parse_crawled_price(
            raw, currency=currency, decimal_hint=decimal_hint_from_currency(currency)
        ).amount
        if value is not None and value > 0:
            return value
    return None

logger = logging.getLogger("catalog_enrichment_agent.ingestion")

AGENT_VERSION = "catalog_enrichment_agent_v1"
SYNTHETIC_MERCHANT_ID = "external_seed"
SYNTHETIC_PLATFORM = "external_seed"
DEFAULT_CATEGORY_CONFIDENCE = 0.7
DEFAULT_CATEGORY_LABEL_SOURCE = "enrichment_agent_v1"
def _category_confidence_or_none(value):
    """Coerce a lane-supplied category confidence, or None to fall back to the default.

    Returns None rather than 0.0 on junk: 0.0 is a legitimate confidence and would be persisted
    as one, silently replacing the default with a claim the lane never made.
    """
    if value is None:
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if parsed != parsed:  # NaN
        return None
    return max(0.0, min(1.0, parsed))
DEFAULT_TRUTH_TIER = "primary"
DEFAULT_READINESS_TIER = "referral_only"
DEFAULT_CATALOG_TRACK = "external_referral"
DEFAULT_PDP_SCOPE = "multi_merchant_canonical"
DEFAULT_PDP_SCOPE_SOURCE = "enrichment_agent_v1"

# Phase 7a — canonical chain
SKU_SUFFIX = "::canonical"
OFFER_CATALOG_TRACK = "external_referral"
OFFER_TRUTH_TIER = "primary"
OFFER_READINESS_TIER = "referral_only"
OFFER_MODE = "external_referral"
#: How the buyer actually transacts, which is a DIFFERENT axis from catalog_track: the
#: track says where the row came from, the mode says what happens when the buyer acts.
#: scripts/attach_retailer_offer.py — the existing owner of retailer offers — writes the
#: pair (catalog_track='external_referral', offer_mode='redirect') for exactly this shape:
#: a listing whose destination is the seller's own page, with no Pivota checkout. This lane
#: wrote 'external_referral' into BOTH columns, which is why its retailer offers never
#: appeared on the gateway's catalog_offers arm (it selects offer_mode='redirect').
#: Applied to retailer-typed offers only; brand-direct/unknown rows keep the old value
#: until that cohort is reviewed on its own.
OFFER_MODE_REDIRECT = "redirect"
MERCHANT_ID_PREFIX = "agent_seed::"
MERCHANT_PLATFORM = "external_seed"

_NORMALIZE_RE = re.compile(r"[^a-z0-9]+")


def _normalize_token(value: Optional[str]) -> str:
    if value is None:
        return ""
    return _NORMALIZE_RE.sub(" ", str(value).lower()).strip()


def canonical_product_name(brand: Optional[str], product_name: Optional[str]) -> str:
    """Stable (brand_normalized, product_name_normalized) key. Two PDPs
    with identical brand + product name (modulo punctuation/case) collapse
    to the same key — by design, so the agent can re-run without
    duplicating rows.

    NFC first: a decomposed "crème" (e + U+0300) would otherwise slug to "cre-me", not the "cr-me"
    of the composed spelling (prod census 2026-09-29: 2 of 17,315 stored names are not NFC, and
    NFC moves neither key)."""
    text = unicodedata.normalize("NFC", f"{brand or ''} {product_name or ''}")
    norm = _normalize_token(text).replace(" ", "-")
    return norm or "unknown"


#: Dropped before anything else: invisible format characters (zero-width space/joiner, soft hyphen,
#: bidi marks -- category Cf), variation selectors and the keycap mark, none of which the eye sees,
#: so "자음\u200b생크림" and "자음생크림" are one product.
_INVISIBLE_RANGES = ((0xFE00, 0xFE0F), (0xE0100, 0xE01EF), (0x20E3, 0x20E3))
#: Spacing modifier letters (ʼ ʻ ʹ ˆ): apostrophe-like punctuation in Latin names ("Kiehlʼs",
#: "Hawaiʻi"), read as a word break exactly as the ASCII slug reads "'".
_MODIFIER_LETTERS = (0x02B0, 0x02FF)
#: Letters Vietnamese spells words with: diacritics there are lexical everywhere ("mắt" eye / "mặt"
#: face), unlike the occasional crème, and the ASCII slug reduces both to "m-t".
_VIETNAMESE_LETTERS = frozenset("ơưđƠƯĐ") | frozenset(chr(c) for c in range(0x1EA0, 0x1EFA))


def _is_invisible(ch: str) -> bool:
    code = ord(ch)
    return unicodedata.category(ch) == "Cf" or any(lo <= code <= hi for lo, hi in _INVISIBLE_RANGES)


def _unit_or_nothing(symbol: str) -> str:
    """A symbol drops out of the identity -- except a unit sign, which is its letters: "50㎖" is
    "50ml", "㎎" is "mg". The trademark signs spell letters too ("™" -> "TM") and are dropped."""
    if symbol in "™℠":
        return ""
    spelled = unicodedata.normalize("NFKC", symbol)
    return spelled if any(ch.isalnum() for ch in spelled) else ""


def product_identity_text(brand: Optional[str], product_name: Optional[str]) -> str:
    """(brand, product name) in every script: symbols and invisible characters dropped (so "Glow™" is
    "Glow"), NFKC (fullwidth ＭＶ is MV, Ⅱ is ii), casefolded, runs of letters/marks/digits joined by
    "-". `canonical_product_name` is its ASCII shadow, which keeps nothing of "설화수 자음생크림".

    The digest this feeds depends on the Unicode tables of the running Python
    (unicodedata.unidata_version); an upgrade that re-categorises a code point in a stored name would
    move that key."""
    text = "".join(
        " " if _MODIFIER_LETTERS[0] <= ord(ch) <= _MODIFIER_LETTERS[1] else _unit_or_nothing(ch)
        if unicodedata.category(ch).startswith("S") else ch
        for ch in f"{brand or ''} {product_name or ''}"
        if not _is_invisible(ch)
    )
    text = unicodedata.normalize("NFKC", text).casefold()
    words = "".join(ch if unicodedata.category(ch)[0] in "LMN" else " " for ch in text)
    return "-".join(words.split())


#: Hex digits of the full-identity digest. The ASCII prefix of an all-Hangul/CJK name is "unknown",
#: so this digest alone tells such products apart: 8 hex (32 bits) would expect a birthday collision
#: within ~77k of them, 16 hex needs ~5 billion.
_IDENTITY_DIGEST_HEX = 16


def _script_identity(brand: Optional[str], product_name: Optional[str]) -> Optional[Tuple[str, str]]:
    """(ASCII prefix, 16-hex sha1 of `product_identity_text`) when the legacy slug cannot stand for
    the product; None otherwise, and the legacy key applies unchanged.

    The legacy digest hashes the slug, so it carried nothing the slug had lost: ("Sulwhasoo", "자음생크림")
    and ("Sulwhasoo", "윤조에센스") were both ext:sulwhasoo::971a96b9, every all-CJK name was
    ext:unknown::50d8b4a9, and ingest UPSERTs by key -- the second product landed its offers, SKUs,
    URL and image on the first one's row (adversarial review 2026-09-29).

    "Cannot stand for" = the name has a character `_names_the_product` counts, or its slug is empty
    ("é è" would be ext:unknown:: too). Every existing key not at risk stays byte-identical. Measured on
    prod 2026-09-29, 6,191 content-keyed enrichment rows: 580 carry non-ASCII; 497 only lose symbols
    (™ ® –), 82 lose Latin diacritics or superscripts (crème, B², 360º), none has a Vietnamese letter,
    Roman numeral, circled number, fraction or modifier letter, and 1 (a Cos de BAHA Japanese title,
    draft) loses non-Latin text -- the only key this changes. The other Latin cases stay on the legacy
    digest: they collide only when two names differ in nothing but accented letters, and moving 80
    live keys to close that would duplicate every one of them on its next ingest.

    The prefix is the ASCII slug of the identity text, not of the raw name, so width variants of one
    product ("ＭＶマルチビタ" / "MVマルチビタ") share the whole key, not only the digest."""
    # NFC so a decomposed Vietnamese "mặt" (a + U+0323 + U+0302) is the precomposed letter it spells --
    # after dropping invisibles, which product_identity_text drops too and which would block composition.
    text = unicodedata.normalize("NFC", "".join(
        ch for ch in f"{brand or ''} {product_name or ''}" if not _is_invisible(ch)))
    if not any(_names_the_product(ch) for ch in text) and _normalize_token(text):
        return None
    identity = product_identity_text(brand, product_name)
    if not identity:
        return None
    prefix = _normalize_token(identity).replace(" ", "-") or "unknown"
    return prefix, hashlib.sha1(identity.encode("utf-8")).hexdigest()[:_IDENTITY_DIGEST_HEX]


def _names_the_product(ch: str) -> bool:
    """A character the ASCII slug drops that tells products apart: a letter of a script other than
    Latin (Hangul, Kana, CJK, Thai, Cyrillic, ... and fullwidth Ｇｌｏｗ), a Vietnamese letter, a
    non-ASCII digit or numeral (５, Ⅱ, ①, ½). Superscript/subscript forms ("²", the "º" of "360º") and
    modifier letters (ʼ) are Latin-class residue and stay on the legacy key."""
    if ch.isascii() or _MODIFIER_LETTERS[0] <= ord(ch) <= _MODIFIER_LETTERS[1]:
        return False
    if ch in _VIETNAMESE_LETTERS:
        return True
    category = unicodedata.category(ch)
    if category in ("Nd", "Nl"):
        return True
    superscript = unicodedata.decomposition(ch).startswith(("<super>", "<sub>"))
    if category == "No":
        return not superscript
    if category not in ("Lu", "Ll", "Lt", "Lo"):   # Lm (ー, 々) rides with the script letters it modifies
        return False
    return not unicodedata.name(ch, "").startswith("LATIN ") and not superscript


#: The legacy key of every name whose ASCII slug is empty or literally "unknown". Ingest refuses it
#: (_build_pdp_payload); the gateway's Reap cart-link lane refuses it too (PIVOTA-Agent #2329/#2330).
SHARED_UNKNOWN_PRODUCT_KEY = "ext:unknown::" + hashlib.sha1(b"unknown").hexdigest()[:8]


#: catalog_products / catalog_skus.source_product_id is VARCHAR(128) (migration 058).
SOURCE_PRODUCT_ID_MAX = 128


def bounded_source_product_id(brand: Optional[str], product_name: Optional[str]) -> str:
    """`canonical_product_name`, bounded to the column: byte-identical up to 128 chars, and past it the
    first 119 chars plus "-" and 8 hex of the full name's sha1 (still deterministic, still distinct).

    Measured 2026-09-26: kissusa.com's "Kiss Professional Full Cover Press On Fake Toenails - Tippy Toes
    | 130 Toenails, Includes Nail Glue, Solid, White, Short, Squoval, Pedicure" slugs to 134 chars; its
    insert failed on the column, and one missing product marked the whole 362-product store job partial.
    No stored row changes: a longer id could never have been written."""
    canonical = canonical_product_name(brand, product_name)
    script_identity = _script_identity(brand, product_name)
    if script_identity:
        # Two same-merchant products that differ only in non-Latin text share `canonical`; without the
        # digest they would share (merchant_id, platform, source_product_id), a unique index.
        prefix, digest = script_identity
        return f"{prefix[:SOURCE_PRODUCT_ID_MAX - 1 - len(digest)]}-{digest}"
    if len(canonical) <= SOURCE_PRODUCT_ID_MAX:
        return canonical
    digest = hashlib.sha1(canonical.encode("utf-8")).hexdigest()[:8]
    return f"{canonical[:SOURCE_PRODUCT_ID_MAX - 9]}-{digest}"


def canonical_sku_variant_id(product_key: str, source_product_id: str) -> str:
    """The canonical ("the product is the variant") SKU's source_variant_id: the product_key, as every
    writer spells it -- unless the key cannot fit the column, where the bounded source_product_id is
    the restatement instead (see _build_sku_insert)."""
    return product_key if len(product_key) <= SOURCE_PRODUCT_ID_MAX else source_product_id


def derive_product_key(brand: Optional[str], product_name: Optional[str]) -> str:
    """Stable product_key derived from (brand, product_name). Uses a
    deterministic hash to bound the length to the catalog_products
    VARCHAR(255) limit while preserving readability of the prefix.
    Format: 'ext:<canonical>::<8-char-hash>', or 'ext:<canonical>::<16-char-hash>' when the ASCII
    slug cannot stand for the product (see _script_identity) -- the only case where the slug is not
    the product. Both are at most 214 chars."""
    canonical = canonical_product_name(brand, product_name)
    script_identity = _script_identity(brand, product_name)
    if script_identity:
        prefix, digest = script_identity
        return f"ext:{prefix[:208 - len(digest)]}::{digest}"
    digest = hashlib.sha1(canonical.encode("utf-8")).hexdigest()[:8]
    # Truncate canonical prefix to keep total length sensible.
    prefix = canonical[:200]
    return f"ext:{prefix}::{digest}"


# Hosts whose product URLs name the product in the QUERY, not the path. Measured 2026-09-23:
# every global.oliveyoung.com product page is /product/detail?prdtNo=GA...; host+path alone would
# collapse the whole store into ONE listing. For these hosts only, the named parameters join the
# identity in the table's order (so URL parameter order and tracking params like utm_* never change it). Every other
# host is byte-identical to host+path. One table, read by every caller of the function below --
# the ingest key, the planned listings and the legacy-owner finder -- so they cannot disagree.
_LISTING_QUERY_KEYS = {
    "global.oliveyoung.com": ("prdtNo",),
}


def retailer_listing_identity(source_domain: str, canonical_url: str) -> str:
    """A retailer listing belongs to its storefront URL, independently of content identity."""
    from urllib.parse import parse_qs, urlsplit

    host = str(source_domain or "").lower().removeprefix("www.")
    parsed = urlsplit(str(canonical_url or ""))
    url_host = (parsed.hostname or "").lower().removeprefix("www.")
    if (not host or host != url_host or parsed.scheme not in {"http", "https"}
            or parsed.username or parsed.password or parsed.port or not parsed.path.strip("/")):
        raise ValueError("retailer_listing_identity_unproven: source storefront URL must match its host")
    identity = host + parsed.path.rstrip("/")
    keys = _LISTING_QUERY_KEYS.get(host)
    if keys:
        query = parse_qs(parsed.query, keep_blank_values=False)
        values = []
        for key in keys:
            found = [v.strip() for v in query.get(key, []) if v.strip()]
            if len(found) != 1:
                raise ValueError(f"retailer_listing_identity_unproven: {host} names its product in "
                                 f"?{key}=, which this URL does not carry exactly once")
            values.append(f"{key}={found[0]}")
        identity += "?" + "&".join(values)
    return identity


def retailer_product_key(source_domain: Optional[str], canonical_url: Optional[str]) -> str:
    """The `ext:retailer:` product_key of a retailer listing: its listing identity (host + path), hashed.
    The ONE derivation: the ingest key, and any tool that must name the row a listing was written under
    (the retailer lane's shade-fold supersede preview), call this. Raises ValueError like
    retailer_listing_identity when the URL is not on its storefront host."""
    listing = retailer_listing_identity(str(source_domain or ""), str(canonical_url or ""))
    return "ext:retailer:" + hashlib.sha256(listing.encode("utf-8")).hexdigest()[:32]


#: A seed variant's "url_source" when its "url" is the listing the EXTENDED shade fold took it from (the only
#: per-variant url the public seed projection serves; routes/agent_shop_gateway._normalize_seed_variants).
SEED_VARIANT_URL_SOURCE = "shade_fold_listing"


def own_listing_url(listing_url: Optional[str], candidate: Optional[str]) -> Optional[str]:
    """`candidate` -- the listing an EXTENDED-fold variant is sold on (curated_brand_feed stamps it as
    `own_listing_url` on the pdp variant) -- when it is a /products/ page on the same storefront host as the
    record's own listing, else None.

    A folded shade is a variant taken from ANOTHER Shopify product (curated_brand_feed.fold_shade_listings),
    so its variant id is in that product's /products/<handle>.js, not the base's: an offer pointing at the
    base page sends a buyer to a page that does not sell that variant, and a shopify_markets capture (which
    reads the .js of the handle in each offer's own URL) skips it as variant_not_in_product_js. Only the
    extended fold stamps the key: the legacy fold's offers (brand CLI, curated onboard queue) were written at
    the base URL, and re-pointing them would re-key each offer (offer_id hashes the URL) beside the old one."""
    from urllib.parse import urlsplit

    try:  # a malformed URL ("https://h:abc/", "https://[bad/") names no listing
        own, base = urlsplit(str(candidate or "")), urlsplit(str(listing_url or ""))
        host = (own.hostname or "").lower().removeprefix("www.")
        if (not candidate or own.scheme not in {"http", "https"} or not host
                # one plain storefront URL, as retailer_listing_identity demands of a listing: no credentials,
                # no port, and nothing after the path -- not even an empty query or fragment ("/products/x?" is
                # another string for the same page, and would mint a second offer_id)
                or own.username or own.password or own.port
                or "?" in str(candidate) or "#" in str(candidate)
                or host != (base.hostname or "").lower().removeprefix("www.")
                or not own.path.startswith("/products/") or not own.path[len("/products/"):].strip("/")):
            return None
    except ValueError:
        return None
    return str(candidate)


def listing_handle(canonical_url: Optional[str]) -> Optional[str]:
    """The per-product token an operator names to exclude or accept one listing: the Shopify handle
    (/products/<handle>), or -- for a host in _LISTING_QUERY_KEYS -- the product id its URL carries
    exactly once. None when the URL names neither. Casefolded."""
    from urllib.parse import parse_qs, urlsplit

    url = str(canonical_url or "")
    try:
        parsed = urlsplit(url)
        keys = _LISTING_QUERY_KEYS.get((parsed.hostname or "").lower().removeprefix("www."))
    except ValueError:  # a malformed host ("https://[bad/...") still has a readable /products/ handle
        keys = None
    if keys:
        query = parse_qs(parsed.query, keep_blank_values=False)
        found = [v.strip() for key in keys for v in query.get(key, []) if v.strip()]
        return found[0].casefold() if len(found) == 1 else None
    marker = "/products/"
    if marker not in url:
        return None
    return url.split(marker, 1)[1].split("?", 1)[0].split("#", 1)[0].strip("/").casefold() or None


def content_listing(canonical_url: Optional[str]) -> Optional[Tuple[str, str]]:
    """(host, listing) of a storefront URL: the host without `www.`, and the listing's handle
    (listing_handle), else its casefolded path. None when the URL names no host or no path.

    The handle, not the path, so one listing stays one listing under a market subfolder
    (/en-gb/products/x and /products/x), and percent-decoded, so one listing is one listing however a
    lane spelled it (`makewaves%C2%AE-mascara` and `makewaves®-mascara`)."""
    from urllib.parse import unquote, urlsplit

    url = str(canonical_url or "").strip()
    try:
        host = (urlsplit(url).hostname or "").lower().removeprefix("www.")
        path = urlsplit(url).path
    except ValueError:
        return None
    listing = unquote(listing_handle(url) or path.strip("/").casefold()).casefold()
    if not host or not listing:
        return None
    return host, listing


#: The record fields that name a listing URL, and so feed an offer_id or a seed id (both hash the URL).
_LISTING_URL_FIELDS = ("canonical_url", "destination_url")


def respell_listing_host(record: Dict[str, Any], stored_url: Optional[str],
                         stored_source_domain: Optional[str] = None) -> Dict[str, Any]:
    """`record` with every listing URL on the host spelling `stored_url` uses, when the two differ by `www.`
    or letter case only; `record` itself (the same object) when nothing differs.

    WHY. A content-keyed row is the same row whether its store was crawled as `www.<host>` or `<host>`
    (content_listing drops `www.`, so it is not a move), but derive_offer_id and derive_seed_id hash the URL
    as spelled. A store crawled once under each spelling therefore kept the row and minted a SECOND offer and
    seed for the same page beside the first -- both live, both refreshed nightly. Measured on prod 2026-10-13:
    a brand store crawled as `www.` in September and as the apex in October (the queue named the host both
    ways). The row's own spelling wins, so a re-crawl upserts the offers it already has.

    Only offers' canonical/destination URLs and an extended-fold variant's own_listing_url are re-spelled --
    and, for a retailer record, `pdp.source_domain`: it scopes the `ext:retailer:` row's variant SKU keys
    (derive_variant_sku_key `seller_scope`, hashed as spelled), so a re-spelled URL alone would still re-key every
    variant SKU and its offer. It takes the row's own `stored_source_domain` verbatim -- the string those keys
    hashed -- and the stored URL's host only when the row has none (or names no plain spelling of that host).
    A subdomain other than `www.`, a port or credentials are never treated as the same host.

    The host is written AS STORED (`stored.netloc`), letter case included: the ids hash it as spelled, so a
    lowercased copy of a stored `WWW.Host.example` would re-mint just the same. Hosts are compared ignoring
    case. Prod 2026-10-13 stored no upper-case host (the curated producer lowercases its domain); another
    lane's URL may keep one."""
    from urllib.parse import urlsplit, urlunsplit

    try:
        stored = urlsplit(str(stored_url or "").strip())
        to_netloc = stored.netloc  # the host exactly as stored: no port or credentials, refused below
        bare = (stored.hostname or "").lower().removeprefix("www.")
        if (not bare or stored.port or stored.username or stored.password
                or stored.scheme not in {"http", "https"}):
            return record
    except ValueError:
        return record

    def respelled(url: Any) -> Any:
        try:
            parsed = urlsplit(str(url or "").strip())
            host = (parsed.hostname or "").lower()
            if (not host or parsed.netloc == to_netloc or host.removeprefix("www.") != bare or parsed.port
                    or parsed.username or parsed.password or parsed.scheme not in {"http", "https"}):
                return url
        except ValueError:
            return url
        return urlunsplit((parsed.scheme, to_netloc, parsed.path, parsed.query, parsed.fragment))

    offers = [{**o, **{f: respelled(o[f]) for f in _LISTING_URL_FIELDS if o.get(f)}} if isinstance(o, dict) else o
              for o in record.get("offers") or []]
    pdp = record.get("pdp") if isinstance(record.get("pdp"), dict) else None
    variants = None
    if pdp is not None and isinstance(pdp.get("variants"), list):
        variants = [{**v, "own_listing_url": respelled(v["own_listing_url"])}
                    if isinstance(v, dict) and v.get("own_listing_url") else v for v in pdp["variants"]]
    source_domain = None
    if pdp is not None and pdp.get("source_role") == "retailer" and pdp.get("source_domain"):
        # Prod 2026-10-13: every `ext:retailer:` row stores source_domain spelled as its canonical_url host,
        # so the URL's host is the fallback; the row's own value is what its variant SKU keys hashed.
        own = str(stored_source_domain or "").strip()
        # a port, credentials or a path never equals the bare host: only a plain spelling of it is taken
        target = own if own and own.lower().removeprefix("www.") == bare else to_netloc
        crawled = str(pdp["source_domain"]).strip()
        if crawled != target and crawled.lower().removeprefix("www.") == bare:
            source_domain = target
    if (offers == (record.get("offers") or []) and (variants is None or variants == pdp["variants"])
            and source_domain is None):
        return record
    out = {**record, "offers": offers}
    if variants is not None or source_domain is not None:
        out["pdp"] = {**pdp, **({"variants": variants} if variants is not None else {}),
                      **({"source_domain": source_domain} if source_domain is not None else {})}
    return out


def _normalize_url(url: Optional[str]) -> str:
    if not url:
        return ""
    return str(url).strip()


#: The most images a row keeps from its storefront's structured product gallery (a Shopify
#: `/products.json` product's `images[].src`). A storefront's own gallery is the product shots
#: first; past a dozen it is lifestyle and campaign imagery, and nothing renders that many. Below
#: the HTML refresh's own cap (external_offers_service.MAX_IMAGES), so a structured gallery is never
#: longer than a scraped one would have been, and one row's payload stays small.
MAX_STRUCTURED_GALLERY_IMAGES = 12

#: Rollout flag for the structured gallery, DEFAULT OFF. Every runner that crawls and applies (the
#: retailer-ingest drain job and the worker's onboard-queue drain alike) reads it from its OWN
#: environment, so turning it on is an explicit env change per runner. Off, every record, product
#: payload and seed is exactly what it was before galleries were carried.
STRUCTURED_GALLERY_FLAG = "CRAWL_STRUCTURED_IMAGE_GALLERY_ENABLED"


#: Stamped beside a seed's `seed_data.image_urls` whenever the seed writer stores a structured gallery
#: there: `seed_data[SEED_IMAGE_URLS_SOURCE_KEY] = SEED_IMAGE_URLS_SOURCE_STOREFRONT_FEED`. The external-seed
#: refresh stamps its own page read differently and never replaces a list stamped with any other value.
#: An unstamped seed (every seed without a structured gallery) keeps the refresh's rule as it was.
SEED_IMAGE_URLS_SOURCE_KEY = "image_urls_source"
SEED_IMAGE_URLS_SOURCE_STOREFRONT_FEED = "storefront_products_json"


def structured_gallery_enabled() -> bool:
    return os.getenv(STRUCTURED_GALLERY_FLAG, "").strip().lower() in {"1", "true", "yes", "on"}


def _gallery_dedupe_key(url: str) -> str:
    """Two entries name ONE image when host + path match. The scheme, query and fragment are left out
    of the KEY only (a CDN cache-buster `?v=` or a width hint does not make another image); the URL
    kept is the first occurrence exactly as the feed spelled it, the way `image_url` keeps it."""
    from urllib.parse import urlsplit

    parts = urlsplit(url)
    return f"{parts.netloc.lower()}{parts.path}"


def structured_image_gallery(urls: Any, *, cap: int = MAX_STRUCTURED_GALLERY_IMAGES) -> List[str]:
    """A product's structured image gallery as a row stores it: feed order, each URL stripped and
    otherwise as written, http(s) only, one entry per image (`_gallery_dedupe_key`), at most `cap`.
    Pure and deterministic, so one feed gives byte-identical output on every run. Anything that is not
    a list or tuple gives []."""
    if not isinstance(urls, (list, tuple)):
        return []
    out: List[str] = []
    seen: set = set()
    for raw in urls:
        url = raw.strip() if isinstance(raw, str) else ""
        if not url.lower().startswith(("http://", "https://")):
            continue
        key = _gallery_dedupe_key(url)
        if key in seen:
            continue
        seen.add(key)
        out.append(url)
        if len(out) >= cap:
            break
    return out


def _row_gallery(pdp_payload: Dict[str, Any], image_url: Optional[str]) -> List[str]:
    """The gallery a row writes beside its `image_url`, or [] to write none (the row is then exactly what
    it was before galleries were carried). Written only when its first image IS the row's `image_url`, so
    nothing a buyer sees reorders: the PDP view puts `image_url` first either way. And only when it adds an
    image: a one-image gallery shows nothing `image_url` does not, so writing it would change the payload
    (a content_changed_at bump and a view rebuild, migration 138) for nothing visible. `pdp_payload` is
    `_build_pdp_payload`'s, which normalised the list (structured_image_gallery) once."""
    gallery = pdp_payload.get("image_urls") or []
    return list(gallery) if len(gallery) > 1 and gallery[0] == image_url else []


def _observed_stock(value: Any) -> Optional[bool]:
    return value if isinstance(value, bool) else None


def _availability(value: Any) -> str:
    return "in_stock" if value is True else "out_of_stock" if value is False else "unknown"


def _validated_offers(record: Dict[str, Any]) -> List[Dict[str, Any]]:
    raw_offers = record.get("offers") or []
    offers: List[Dict[str, Any]] = []
    for offer in raw_offers:
        if not isinstance(offer, dict):
            continue
        canonical_url = _normalize_url(offer.get("canonical_url"))
        destination_url = _normalize_url(offer.get("destination_url"))
        if not (canonical_url or destination_url):
            continue
        offers.append({
            "merchant_inferred": str(offer.get("merchant_inferred") or "").strip(),
            "seller_domain": str(offer.get("seller_domain") or "").strip() or None,
            "canonical_url": canonical_url,
            "destination_url": destination_url or canonical_url,
            "image_url": _normalize_url(offer.get("image_url")),
            "price": offer.get("price"),
            "in_stock": _observed_stock(offer.get("in_stock")),
            "validated_at": str(offer.get("validated_at") or "").strip() or None,
        })
        if "affiliate_binding" in offer:
            from services.retailer_ingest.affiliate_feed import FeedError, affiliate_binding, feed_provenance

            raw = offer["affiliate_binding"]
            if (not isinstance(raw, dict) or set(raw) != {"program_id", "network", "advertiser_id"}
                    or offer.get("validated_at") != feed_provenance(raw)):
                raise FeedError("invalid affiliate offer provenance")
            offers[-1]["affiliate_binding"] = affiliate_binding(raw)
        if offer.get("seller_merchant_id"):
            # Carried only when the job pinned it, so every other offer dict is exactly what it was.
            offers[-1]["seller_merchant_id"] = str(offer["seller_merchant_id"])
    return offers


def _build_pdp_payload(record: Dict[str, Any]) -> Dict[str, Any]:
    from services.category_path_aliases import resolve
    pdp = record.get("pdp") or {}
    if not isinstance(pdp, dict):
        return {}
    # Phase O-1 followup: optional tags field in JSONL. Accept either a
    # list of strings or a comma-separated string (some hand-curated
    # JSONLs may use either form). Default to []; keep the
    # "empty list = ingest saw and was empty" semantic from Path A/B.
    raw_tags = pdp.get("tags")
    tags: List[str] = []
    if isinstance(raw_tags, list):
        tags = [str(t).strip() for t in raw_tags if str(t or "").strip()]
    elif isinstance(raw_tags, str):
        tags = [t.strip() for t in raw_tags.split(",") if t.strip()]
    # Codex review 2026-05-12 P0: gtin was dropped here even though
    # _build_pdp_insert reads it for content_key computation. A JSONL
    # record with a real GTIN would produce a no-GTIN content_key,
    # diverging from Path A's GTIN-included key for the same product.
    # Pass through unchanged; downstream callers handle empty values.
    gtin_raw = pdp.get("gtin") or pdp.get("barcode") or ""
    upc_raw = pdp.get("upc") or ""
    ean_raw = pdp.get("ean") or ""
    barcode_raw = pdp.get("barcode") or ""
    mpn_raw = pdp.get("mpn") or ""
    source_domain = str(pdp.get("source_domain") or "").strip() or None
    # Display-cased — upstream candidates routinely arrive lowercase
    # ("fenty beauty"). Identity/dedup keys use lowercase via
    # canonical_product_name() below, so this only fixes display.
    payload = {
        "brand": proper_case_brand(pdp.get("brand")),
        "product_name": str(pdp.get("product_name") or "").strip(),
        "category_path": str(pdp.get("category_path") or "").strip(),
        "category_resolution_status": "resolved" if resolve(pdp.get("category_path")) else "unresolved",
        "category_input_path": pdp.get("category_input_path") or pdp.get("category_path"),
        "category_source_product_type": pdp.get("category_source_product_type"),
        # Category confidence from the producing lane, when it has any. This payload is a
        # WHITELIST -- a field absent here is dropped no matter what the record carried -- so a
        # lane's classification would be silently discarded without this line, exactly as the
        # currency passthrough was before it. None when the lane does not classify; the default
        # below applies then.
        #
        # category_label_source is deliberately NOT threaded through. It reads as provenance but
        # doubles as a LANE IDENTIFIER -- pdp_scope_classifier and CANONICAL_SCOPE_PREDICATE grant
        # canonical scope on `== 'enrichment_agent_v1'` -- so letting a lane overwrite it would
        # silently forfeit Rule-1 protection for those rows. Confidence carries provenance instead.
        "category_confidence": _category_confidence_or_none(
            pdp.get("category_confidence")
        ),
        "attribute_summary": str(pdp.get("attribute_summary") or "").strip(),
        "gtin": str(gtin_raw).strip() if gtin_raw else None,
        "upc": str(upc_raw).strip() if upc_raw else None,
        "ean": str(ean_raw).strip() if ean_raw else None,
        "barcode": str(barcode_raw).strip() if barcode_raw else None,
        "mpn": str(mpn_raw).strip() if mpn_raw else None,
        "strong_identity": {
            "gtin": str(pdp.get("gtin") or "").strip() or None,
            "upc": str(upc_raw).strip() if upc_raw else None,
            "ean": str(ean_raw).strip() if ean_raw else None,
            "barcode": str(barcode_raw).strip() if barcode_raw else None,
            "mpn": str(mpn_raw).strip() if mpn_raw else None,
        },
        "source_domain": source_domain,
        "source_role": pdp.get("source_role"),
        # The storefront's own currency. This payload is a WHITELIST -- a field absent here is
        # dropped no matter what the record carried -- so omitting it made the passthrough a
        # silent no-op even with every consumer reading it. Validated at the point of USE
        # (`_currency_of`), so a record arriving from any other lane gets the same check.
        #
        # CURRENCY ONLY. `market` is a different axis (destination served vs store base
        # currency) and this lane does not own it: `external_product_seeds.market` is a HARD
        # serving partition -- `external_seed_search` appends `market = :market`, called with
        # DEFAULT_EXTERNAL_SEED_MARKET="US" -- so stamping a storefront's country there deletes
        # it from US seed search. `catalog_offers.market` only feeds a warn-only counter. See
        # services/storefront_currency.py for the axis argument.
        "currency": pdp.get("currency"),
        "tags": tags,
        "agent_version": AGENT_VERSION,
        # Optional review signal → catalog_products.rating_value/rating_count.
        # Absent/unparseable stays None (never fabricated); ingest is never
        # blocked on a missing rating.
        "rating_value": _coerce_rating_value(pdp.get("rating_value")),
        "rating_count": _coerce_rating_count(pdp.get("rating_count")),
        # Optional published INCI → beauty_sku_ingredients at apply time, with
        # its provenance tier (brand_official > reseller_listing). Kept out of the
        # catalog_products columns on purpose — INCI lives in the beauty tables.
        "raw_inci": (str(pdp.get("raw_inci")).strip() or None) if pdp.get("raw_inci") else None,
        "inci_source": str(pdp.get("inci_source") or "").strip() or None,
        # Real variants when the record carries them (the curated Shopify feed
        # emits one entry per sellable variant on multi-variant products, and a
        # folded shade line arrives this way). Each becomes a SKU + offer beside
        # the canonical SKU — see _build_variant_sku_inserts.
        "variants": [v for v in (pdp.get("variants") or []) if isinstance(v, dict)],
        # The storefront's own structured image gallery, when the producing lane read one (the curated
        # Shopify feed's `images[].src`; see `_row_gallery` for when a row writes it). [] otherwise, and
        # always [] while STRUCTURED_GALLERY_FLAG is off -- a record replayed with a gallery included.
        "image_urls": (structured_image_gallery(pdp.get("image_urls"))
                       if structured_gallery_enabled() else []),
        # The listing's own option axes and values (services.seed_option_evidence), for the seed row
        # only. None while its flag is off, also for a record replayed with one included.
        OPTION_EVIDENCE_KEY: (valid_option_evidence(pdp.get(OPTION_EVIDENCE_KEY))
                              if option_evidence_enabled() else None),
    }
    if not payload["brand"] or not payload["product_name"]:
        return {}
    # A brand + name made only of symbols ("™" "—") identifies nothing.
    if not product_identity_text(payload["brand"], payload["product_name"]):
        return {}
    # A content-keyed row whose brand + name slug to nothing or to literally "unknown" ("Unknown" "™")
    # would land on the one key all such rows share. Retailer rows are keyed by their URL
    # (_build_pdp_insert) and never use this key, so they are not refused for it: a refused record
    # fails the whole store's primary apply (primary_ingestion: records_skipped).
    if (pdp.get("source_role") != "retailer"
            and derive_product_key(payload["brand"], payload["product_name"]) == SHARED_UNKNOWN_PRODUCT_KEY):
        return {}
    return payload


VARIANT_SKU_INFIX = "::v:"
# The serving lane renders at most 30 variants (routes/agent_api.py); this bounds
# what a pathological feed can put in one seed_data row. MAC's widest line carries
# 82 shades — catalog_skus keeps every one of them, which is the authority.
MAX_SEED_VARIANTS = 100


# catalog_skus.sku_key is VARCHAR(255) and product_key alone can reach 214 chars
# (derive_product_key: 'ext:' + canonical[:200] + '::' + 8 hex), so the variant
# suffix has to fit in what is left rather than assume the 11 chars '::canonical'
# always did. A token that would overflow is hashed, which keeps the key stable
# across re-runs (the whole point of deriving it from the merchant's variant id).
_SKU_KEY_MAX = 255
#: `catalog_skus.source_variant_id` is varchar(128). The id a row STORES is the
#: merchant's id bound to this width, and the identity index
#: (merchant_id, platform, product_key, source_variant_id) sees only the bound
#: string — so two merchant ids sharing a 128-char prefix are ONE identity, and
#: everything derived from the id for that row (its sku_key above all) must be
#: derived from the bound string, not the full one. The full id stays in
#: `sku_payload.variant_id`.
SOURCE_VARIANT_ID_MAX = 128


def derive_variant_sku_key(product_key: str, variant_id: str, *, seller_scope: Optional[str] = None) -> str:
    """One SKU per real variant, keyed on the merchant's own variant id so
    re-runs UPSERT; distinct from the canonical '::canonical' SKU."""
    if seller_scope:
        # Two retailer stores may use the same native variant ID. Scope the new
        # retailer lane's SKU key by its host while storing the native ID unchanged.
        # Official-mode callers retain exactly their established keys.
        scoped = f"{seller_scope}|{variant_id}"
        variant_id = "retailer-" + hashlib.sha256(scoped.encode("utf-8")).hexdigest()[:32]
    token = _normalize_token(str(variant_id)).replace(" ", "-")[:60] or "v"
    budget = _SKU_KEY_MAX - len(product_key) - len(VARIANT_SKU_INFIX)
    if budget < len(token):
        digest = hashlib.sha1(str(variant_id).encode("utf-8")).hexdigest()[:16]
        token = digest if budget >= len(digest) else digest[: max(budget, 0)]
    return f"{product_key}{VARIANT_SKU_INFIX}{token}"


def _build_variant_sku_inserts(
    *,
    product_key: str,
    pdp_payload: Dict[str, Any],
    seller: Dict[str, str],
    canonical_url: Optional[str],
) -> List[Dict[str, Any]]:
    """One catalog_skus row per real variant, in the shape merchant sync writes
    for a shade: title = shade name, visible_option_labels = ['shade_<name>']
    (the label prefix catalog_sync_service's shade extractor keys on), the
    variant's own sku / barcode / image.

    SINGLE-VARIANT PRODUCTS. This used to `return []` for anything with fewer
    than two variants, on the reasoning that "the canonical SKU already
    represents the product". It does not, for the purpose that matters: the
    canonical SKU's `source_variant_id` is the *product_key* (see
    _build_canonical_sku_insert), a storage token minted to satisfy
    idx_catalog_skus_source_identity, and the gateway's isRestatedProductId
    guard correctly refuses to spend money against an id derivable from the
    product id. So a product whose one variant carried a REAL merchant id had
    that id in hand and dropped it, and ended up with no purchasable SKU at
    all. Measured on prod 2026-09-07: 519 products in exactly that state.

    The count is therefore no longer the test — provenance is. A lone variant
    earns its own SKU only when `variant_identity` can positively place its id
    as the merchant's; otherwise emitting one would just mint a second decoy
    beside the canonical row. Multi-variant products keep their existing
    admission rule (any non-empty id), because those rows also drive the PDP
    shade selector and recall, and tightening them here would silently drop
    display data that has nothing to do with checkout. Every row carries its
    provenance in sku_payload so the money path can filter without re-deriving
    it from the string."""
    variants = pdp_payload.get("variants") or []
    product_id = canonical_product_name(
        pdp_payload["brand"], pdp_payload["product_name"]
    )
    single = len(variants) < 2
    rows: List[Dict[str, Any]] = []
    #: sku_key -> the (full, bound) merchant variant id that first claimed it, so the drop
    #: below can name what it collapsed into rather than just how many.
    seen: Dict[str, Tuple[str, str]] = {}
    for v in variants:
        vid = str(v.get("variant_id") or "").strip()
        if not vid:
            continue
        provenance = variant_id_provenance(
            vid,
            product_id=product_id,
            product_key=product_key,
            handle=v.get("source_handle"),
        )
        if single and provenance != MERCHANT_ISSUED:
            continue
        # BIND FIRST, DERIVE SECOND. The row stores `vid[:128]`; the key used to be
        # derived from the FULL id, so a key could encode characters of an id the row
        # does not hold, and two ids sharing a 128-char prefix — one identity tuple
        # — could plan under two keys (the digest fallback in derive_variant_sku_key
        # hashes the whole id). `apply._adopt_existing_sku_identities` absorbed that
        # pair as `skus_deduped_same_identity`; deriving from the bound id makes the
        # two keys equal, so the `seen` check below drops the duplicate here, the
        # same way it always dropped two ids that normalise to one token. Provenance
        # above is asked of the id the MERCHANT issued, never of the bound copy.
        stored_vid = vid[:SOURCE_VARIANT_ID_MAX]
        sku_key = derive_variant_sku_key(
            product_key, stored_vid,
            seller_scope=pdp_payload.get("source_domain") if pdp_payload.get("source_role") == "retailer" else None,
        )
        if sku_key in seen:
            # SAY SO. Until this branch existed the pair reached apply, where
            # `_adopt_existing_sku_identities` counted it as `skus_deduped_same_identity` and
            # logged both keys; dropping it at build time is correct but it also removed the
            # only record that a shade vanished. This is reachable today with no 128-char id
            # at all — `derive_variant_sku_key` normalises the id to a 60-char token, so
            # `ABC_1` and `abc-1` are one key — and the symptom is silent: one shade missing
            # from the PDP selector and from recall, with healthy-looking counts. Mirrors the
            # backfill's warning at scripts/backfill_variant_identity_skus.py.
            kept_vid, kept_stored = seen[sku_key]
            logger.warning(
                "variant dropped (same SKU identity as an earlier variant of %s): merchant "
                "variant id %r (source_variant_id=%r) derives sku_key=%r, already claimed by "
                "%r (source_variant_id=%r); writing it would DO UPDATE the earlier row, not "
                "add a variant",
                product_key, vid, stored_vid, sku_key, kept_vid, kept_stored,
            )
            continue
        seen[sku_key] = (vid, stored_vid)
        shade = str(v.get("title") or "").strip()
        shade_token = _normalize_token(shade).replace(" ", "_").strip("_")
        labels = [f"shade_{shade_token}"] if shade_token else []
        rows.append({
            "sku_key": sku_key,
            "product_key": product_key,
            "merchant_id": seller["merchant_id"],
            "platform": SYNTHETIC_PLATFORM,
            "source_product_id": bounded_source_product_id(pdp_payload["brand"], pdp_payload["product_name"]),
            "source_variant_id": stored_vid,
            "source_domain": pdp_payload.get("source_domain") or None,
            "sku": str(v.get("sku") or "").strip() or None,
            "barcode": str(v.get("barcode") or "").strip() or None,
            "title": shade or pdp_payload["product_name"],
            "currency": _currency_of(pdp_payload),
            "image_url": str(v.get("image_url") or "").strip() or None,
            "visible_attributes": json.dumps({"shade": shade} if shade else {}),
            "visible_option_labels": json.dumps(labels),
            "ingredient_ids": json.dumps([]),
            "sku_payload": json.dumps({
                "agent_version": AGENT_VERSION,
                "variant_id": vid,
                # Where this id came from, decided once at write time, so a money
                # path can read THIS rather than re-sniff the string. As of
                # 2026-09-07 no consumer reads it yet; the ingest-time gate above
                # (single-variant admission on MERCHANT_ISSUED only) is the guard.
                "variant_id_provenance": provenance,
                "source_handle": v.get("source_handle"),
                "canonical_url": canonical_url,
            }),
            "readiness_tier": OFFER_READINESS_TIER,
        })
    return rows


def _coerce_rating_value(value: Any) -> Optional[float]:
    """Coerce to a 0–5 star rating; NULL outside that range (defense-in-depth for
    a hand-authored Path-C JSONL that bypasses the JSON-LD parser's range guard —
    a mis-scaled/negative rating is dropped, never stored)."""
    if value is None or value == "":
        return None
    try:
        rating = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return rating if 0 <= rating <= 5 else None


def _coerce_rating_count(value: Any) -> Optional[int]:
    if value is None or value == "":
        return None
    try:
        count = int(float(str(value).strip()))
    except (TypeError, ValueError):
        return None
    return count if count >= 0 else None


def _build_pdp_insert(
    *,
    pdp_payload: Dict[str, Any],
    offers: List[Dict[str, Any]],
    source_jsonl: Optional[str],
    seller: Dict[str, str],
) -> Dict[str, Any]:
    """Construct the catalog_products row dict that the runner will
    INSERT. The product_key is deterministic so re-runs UPSERT cleanly."""
    product_key = derive_product_key(pdp_payload["brand"], pdp_payload["product_name"])
    source_product_id = bounded_source_product_id(
        pdp_payload["brand"],
        pdp_payload["product_name"],
    )
    # NOTE (R3 packet): the sig inputs deliberately stay on the historical
    # SYNTHETIC literals — sigs are write-once (T5). Any future re-derivation
    # of sigs FROM ROW COLUMNS (backfill_pivota_canonical_pdp.py does this)
    # would diverge on W2 rows; that re-deriver must keep using the historical
    # namespace, not the live merchant_id.
    pivota_fields = make_pivota_canonical_fields(
        SYNTHETIC_MERCHANT_ID,
        SYNTHETIC_PLATFORM,
        source_product_id,
    )
    canonical_url = ""
    image_url = ""
    if offers:
        # Prefer the first validated offer's canonical_url + image_url
        # for catalog_products' canonical_url field. Future passes can
        # promote a different offer.
        canonical_url = offers[0].get("canonical_url") or offers[0].get("destination_url") or ""
        image_url = offers[0].get("image_url") or ""
    if pdp_payload.get("source_role") == "retailer":
        # Listing identity and shared content identity are different axes. Native
        # Shopify IDs are local to a store; title/GTIN cannot own a seller's row.
        product_key = retailer_product_key(pdp_payload.get("source_domain"), canonical_url)
        source_product_id = product_key[len("ext:"):]
        pivota_fields = make_pivota_canonical_fields(
            SYNTHETIC_MERCHANT_ID, SYNTHETIC_PLATFORM, source_product_id,
        )
    enrichment_meta = {
        "agent_version": AGENT_VERSION,
        "source_jsonl": source_jsonl or None,
        "candidate_attribute_summary": pdp_payload.get("attribute_summary") or None,
        "offer_count": len(offers),
        "category_resolution_status": pdp_payload.get("category_resolution_status"),
        "category_input_path": pdp_payload.get("category_input_path"),
        "category_source_product_type": pdp_payload.get("category_source_product_type"),
        # WHOSE copy this row holds: "brand_official" marks the brand's own storefront as the row's
        # canonical owner, which apply._guard_canonical_owner reads back so a second storefront of
        # the brand attaches offers without overwriting it (multi-market storefronts ADR 3.4 item 4).
        "source_role": pdp_payload.get("source_role"),
    }
    gallery = _row_gallery(pdp_payload, image_url)
    return {
        "product_key": product_key,
        # Seller of record: retailer domains key on etld1, brand-direct on
        # (brand, etld1). Official keys/signatures retain historical inputs;
        # explicit retailer listings use the distinct URL identity above.
        "merchant_id": seller["merchant_id"],
        "platform": SYNTHETIC_PLATFORM,
        "source_product_id": source_product_id,
        "pivota_signature_id": pivota_fields["pivota_signature_id"],
        "pivota_canonical_url": pivota_fields["pivota_canonical_url"],
        "pivota_signature_minted_at": pivota_fields["pivota_signature_minted_at"],
        "catalog_track": DEFAULT_CATALOG_TRACK,
        "truth_tier": DEFAULT_TRUTH_TIER,
        "readiness_tier": DEFAULT_READINESS_TIER,
        "source_system": AGENT_VERSION,
        "source_domain": pdp_payload.get("source_domain") or None,
        "title": pdp_payload["product_name"],
        "description": pdp_payload.get("attribute_summary") or None,
        "brand": pdp_payload["brand"],
        # Preserve captured strong identity through the pure plan to the apply
        # gate. Without this column, native SKUs retained their barcode but the
        # PDP identity resolver never received it. Use the same canonicalizer
        # as the gate after checking the source GS1 shape/check digit; missing,
        # all-zero and invalid identifiers remain absent.
        # `gtin` already has a SQL bind in both apply executors; do not forward
        # the input-only `barcode` alias as an extra row/bind field.
        "gtin": validated_source_gtin(pdp_payload.get("gtin") or pdp_payload.get("barcode")),
        "product_type": pdp_payload.get("category_path", "").split("/")[-1] or None,
        "category": pdp_payload.get("category_path", "").split("/")[-1] or None,
        "category_path": pdp_payload.get("category_path") or None,
        # Durable category_kind (skincare/haircare/supplement) — drives
        # claim-safety, required disclaimers, and the serving gate. Resolved from
        # the same authoritative category_path the row is stamped with; None
        # ("unknown") when the path isn't a contract kind (makeup, tools, etc.),
        # never text-guessed for skincare/haircare. Previously omitted, so every
        # Path-C mint landed category_kind NULL.
        "category_kind": resolve_category_kind(
            category_path=pdp_payload.get("category_path"),
            product_type=pdp_payload.get("category_path", "").split("/")[-1] or None,
            title=pdp_payload["product_name"],
            tags=pdp_payload.get("tags"),
        ),
        # Prefer what the producing lane actually determined; the constants are the fallback for
        # lanes that do not classify. They were previously unconditional, so every Path-C row
        # claimed the enrichment agent had chosen its category at 0.7 confidence even when the
        # value came from a per-domain command-line flag.
        "category_confidence": (
            pdp_payload.get("category_confidence")
            if pdp_payload.get("category_confidence") is not None
            else DEFAULT_CATEGORY_CONFIDENCE
        ),
        "category_label_source": DEFAULT_CATEGORY_LABEL_SOURCE,
        "canonical_url": canonical_url or None,
        "image_url": image_url or None,
        # The structured gallery rides beside enrichment_meta, the key agent_pdp_view_assembler's
        # read_image_urls takes a row's own images from. That reader takes a decoded dict, and the view
        # rebuild's raw fetch hands JSONB over as text, so until that read decodes it the view shows only
        # a brand store's copy, from the row's own seed (_build_seed_inserts). Omitted, not [], when the
        # row has none, so a product with no structured gallery writes exactly the payload it always did.
        "product_payload": json.dumps({
            "enrichment_meta": enrichment_meta,
            **({"image_urls": gallery} if gallery else {}),
        }),
        # Phase O-1 followup: persist optional curator-supplied tags from
        # JSONL (always a list, possibly empty). Same semantic as Path A
        # and Path B: `[]` means "ingest saw the candidate and the JSONL
        # didn't list any tags", NULL means "row predates the column".
        # Stringified here because run_catalog_enrichment.py wraps the
        # bind value with CAST(:tags AS jsonb).
        "tags": json.dumps(list(pdp_payload.get("tags") or []), ensure_ascii=False),
        # Phase O-2: derived taxonomy v1. Catalog enrichment agent
        # candidates rarely have explicit price (validator finds offer
        # prices, not candidate prices), so price_tier may be NULL —
        # that's expected. Title + attribute_summary + tags drive the
        # extractors. Stringified for CAST(:... AS jsonb) in the
        # runner. mig 076.
        **_taxonomy_v1_payload(pdp_payload, offers),
        # Phase O-4: lifecycle stage. Path C ingests under
        # source_system='catalog_enrichment_agent_v1' which is one of
        # the published-readiness triggers, so a curated row with
        # category_path + at-least-one taxonomy signal lands as
        # 'published' directly. mig 077.
        "pdp_lifecycle_stage": _lifecycle_stage_for_agent_pdp(pdp_payload, offers, canonical_url, image_url),
        "pdp_scope": DEFAULT_PDP_SCOPE,
        "pdp_scope_source": DEFAULT_PDP_SCOPE_SOURCE,
        # Stage 1 (mig 083): content-derived identity. Path C is the
        # path most likely to share a content_key with Path A/B rows
        # (same physical product enriched by the agent + scraped by
        # the mirror + sold via a connected merchant). This is still a
        # pure-plan candidate key, not proof of cross-retailer attachment.
        # Captured GTIN is carried separately above for the flag-gated
        # apply resolver; no DB matching or product/signature rekey here.
        "content_key": make_content_key(
            pdp_payload.get("brand"),
            pdp_payload.get("product_name"),
            pdp_payload.get("gtin") or None,
        ),
        # Review signal columns (mig 186). Additive + nullable — a product with no
        # reviews lands NULL, and these never touch offer pricing. Consumed by the
        # decision-intelligence lane as rating_value / rating_count.
        "rating_value": pdp_payload.get("rating_value"),
        "rating_count": pdp_payload.get("rating_count"),
    }


def _lifecycle_stage_for_agent_pdp(
    pdp_payload: Dict[str, Any],
    offers: List[Dict[str, Any]],
    canonical_url: str,
    image_url: str,
) -> str:
    """Compute the lifecycle stage for a Path C agent-ingested row.
    Reuses the same compute_lifecycle_stage gates as Path A/B —
    inputs reshape to the row dict the gate expects."""
    from services.category_path_aliases import resolve
    if not resolve(pdp_payload.get("category_path")):
        return "draft"
    # The taxonomy v1 derivation runs again here to get list values
    # (the main return path serializes to JSON strings for the runner;
    # the gate needs Python lists).
    price = None
    if offers:
        raw_price = offers[0].get("price")
        try:
            price = float(raw_price) if raw_price is not None else None
        except (TypeError, ValueError):
            price = None
    taxonomy = derive_taxonomy_v1(
        price=price,
        title=pdp_payload.get("product_name"),
        description=pdp_payload.get("attribute_summary"),
        tags=list(pdp_payload.get("tags") or []),
    )
    return compute_lifecycle_stage(
        {
            "title": pdp_payload.get("product_name"),
            "description": pdp_payload.get("attribute_summary"),
            "image_url": image_url or None,
            "category_path": pdp_payload.get("category_path") or None,
            "tags": list(pdp_payload.get("tags") or []),
            "demographic": taxonomy.get("demographic"),
            "use_case_tags": taxonomy.get("use_case_tags"),
            "lifestyle_tags": taxonomy.get("lifestyle_tags"),
            "pdp_scope": DEFAULT_PDP_SCOPE,
            "source_system": AGENT_VERSION,
        }
    )


def _taxonomy_v1_payload(pdp_payload: Dict[str, Any], offers: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Compute the 4 taxonomy v1 columns from a catalog enrichment agent
    record. Price defaults to the first offer's price when present.
    Returns the dict shape Postgres expects for jsonb columns wrapped
    via CAST(:... AS jsonb): scalars stay scalars, lists become JSON
    string literals."""
    price = None
    if offers:
        raw_price = offers[0].get("price")
        try:
            price = float(raw_price) if raw_price is not None else None
        except (TypeError, ValueError):
            price = None
    taxonomy = derive_taxonomy_v1(
        price=price,
        title=pdp_payload.get("product_name"),
        description=pdp_payload.get("attribute_summary"),
        tags=list(pdp_payload.get("tags") or []),
    )
    return {
        "price_tier": taxonomy["price_tier"],
        "use_case_tags": json.dumps(taxonomy["use_case_tags"], ensure_ascii=False),
        "lifestyle_tags": json.dumps(taxonomy["lifestyle_tags"], ensure_ascii=False),
        "demographic": taxonomy["demographic"],
    }


_ISO_CURRENCY = re.compile(r"^[A-Z]{3}$")


def _currency_of(pdp_payload: Dict[str, Any]) -> str:
    """Return explicitly observed currency; unknown money cannot become USD."""
    value = (pdp_payload or {}).get("currency")
    raw = value.strip().upper() if isinstance(value, str) else ""
    if not _ISO_CURRENCY.fullmatch(raw):
        raise ValueError("currency_unproven: explicit storefront currency is required before ingestion")
    return raw


#: The market every external_product_seeds row this lane writes is stamped with, whatever market its
#: OFFERS declare. external_product_seeds.market is a HARD serving partition (external_seed_search
#: appends `market = :market`, every serving caller passes "US"), not a destination claim, and the
#: multi-market storefronts ADR (section 3.4 item 3, open question 7) keeps it that way until the seed
#: partition is decoupled from the offer market. So an acquisition-market row (AU/JP: stored, not
#: served) gets a 'US'-partition seed carrying its TRUE price_currency (AUD/JPY) -- the SG shape
#: (market 'US', currency 'SGD') -- because (a) primary readiness requires an attached seed per
#: product, (b) once a USD sibling offer makes the product servable its seed must already sit in the
#: served partition, and (c) a seed stamped 'AU' would be invisible to every US lane, which is the
#: partition-hiding this constant exists to prevent. Serving is decided by the offer CURRENCY gate
#: (index_pipeline_state has_serving_region_offer), never by the seed's market.
SEED_PARTITION_MARKET = "US"


def _build_seed_inserts(
    *,
    product_key: str,
    pdp_payload: Dict[str, Any],
    offers: List[Dict[str, Any]],
    market: str = "US",
) -> List[Dict[str, Any]]:
    """Produce one external_product_seeds row per validated offer.

    Phase 7c: each row carries a single synthetic variant inside
    seed_data and a column-level `availability` value. Without this,
    services.external_referral_readiness.evaluate_external_referral_seed
    audits the row, finds zero variants, returns status='blocked', and
    routes/agent_api.py:_build_external_seed_product silently drops the
    seed (no metric reason recorded). This is what made probe v9 return
    0/9 lipstick queries even though Option A's Node-side patch landed
    — the wrong code path entirely. The correct hot path is
    pivota-backend's external_seed loader, and it gates on the audit.
    """
    rows: List[Dict[str, Any]] = []
    seen_urls: set = set()
    # The structured gallery belongs to the listing the row's `image_url` came from, offers[0]
    # (_build_pdp_insert), and a seed carries it only when that listing is the BRAND'S OWN store's: the
    # PDP view takes ONE seed per content_key cluster and appends its image_urls whichever row it is
    # attached to, so a retailer's seed in the brand's cluster would put the retailer's pictures on the
    # brand's page. A retailer row's gallery stays in its own product_payload. Every other seed keeps its
    # one image, as before. An off-market store whose product another brand store owns is decided at
    # apply (apply._guard_canonical_owner strips its seed's gallery there).
    gallery = (_row_gallery(pdp_payload, offers[0].get("image_url"))
               if offers and pdp_payload.get("source_role") == "brand_official" else [])
    for index, offer in enumerate(offers):
        canonical_url = offer.get("canonical_url") or ""
        destination_url = offer.get("destination_url") or canonical_url
        if not destination_url or destination_url in seen_urls:
            continue
        seen_urls.add(destination_url)
        seed_id = derive_seed_id(product_key, destination_url)
        merchant_slug = _normalize_token(offer.get("seller_domain") or offer.get("merchant_inferred") or "merchant").replace(" ", "-") or "merchant"
        external_product_id = f"{merchant_slug}:{seed_id.split(':')[-1]}"
        in_stock = _observed_stock(offer.get("in_stock"))
        availability = _availability(in_stock)
        price = offer.get("price")
        # One synthetic variant — the audit only requires a non-empty
        # variant list with currency matching the row's price_currency.
        # We don't have real merchant variant data; this represents the
        # canonical purchasable identity and matches the same shape used
        # by Phase 7a's catalog_skus + catalog_offers chain.
        synthetic_variant = {
            "variant_id": f"{external_product_id}::canonical",
            "id": f"{external_product_id}::canonical",
            "sku": external_product_id,
            "title": pdp_payload["product_name"],
            "currency": _currency_of(pdp_payload),
            "price_amount": price,
            "price": price,
            "availability": availability,
            "in_stock": in_stock,
            # The id above is minted from the product; say so on the row, as
            # scripts/onboard_external_brand_from_crawl.py does for its default
            # variant, so the ratchet's exemption rests on a stamp that is written.
            "variant_id_provenance": PRODUCT_DERIVED,
            "purchasable": False,
        }
        # REAL variants when the record carries them. Every external-seed lane
        # builds its variant list from seed_data['variants'], NOT from
        # catalog_skus — the deployed PDP reads this column directly with its own
        # SQL, and the backend's search and checkout builders read it through
        # `_seed_variants`. So a folded shade line whose shades exist as SKUs
        # still served a single synthetic "canonical" variant and the shade
        # identity was invisible on the PDP (measured on MAC 2026-09-05: 1,869
        # shade SKUs in the catalog, one variant on the page).
        #
        # Keys are the ones that builder reads: variant_id / title / price_amount
        # / price_currency / availability / image_url, plus sku for display.
        # Cart prefill is unaffected: `sole_stamped_variant_id` reads
        # seed_data['snapshot']['variants'], which this lane never writes, so it
        # declines here exactly as it did before.
        #
        # A LONE variant rides too, when its id is the merchant's. This branch
        # used to require two or more variants, on the same reasoning
        # `_build_variant_sku_inserts` once used: one variant, the product is
        # the variant, the synthetic canonical will do. #2113 lifted that gate
        # for the SKU row and #2120 made the curated feed emit the id, so a
        # one-variant product now gets `<pk>::v:<real id>` in catalog_skus and
        # catalog_offers -- and, until this change, a seed row that still said
        # `<epid>::canonical`, which is what the PDP renders. Measured in prod
        # 2026-09-08 on Flower Beauty's Petal Pout Lip Color: SKU
        # `…::v:17281773207622`, seed variant_ids
        # ['flower-beauty:eb5ff15f3e267039::canonical'], served as
        # source_quality_status=blocked / hidden_from_selector, while the three
        # multi-variant Flower Beauty products carried 8-10 real ids.
        #
        # The gate is PROVENANCE, not count and not title. Forty real
        # single-variant Shopify products in the corpus carry a variant title
        # equal to the parent title, so a title test would drop them; and a
        # lone id we minted ourselves (`<epid>-default`, a digest of the key)
        # must still fall through to the synthetic canonical, because
        # `services.external_referral_readiness` treats `zero_variants` as a
        # blocker and a seed with no variant at all leaves recall entirely.
        # Multi-variant products keep their admission rule (any non-empty id)
        # for the reason the SKU writer states: those rows drive the shade
        # selector, and tightening them would drop display data.
        seed_variants = [synthetic_variant]
        option_evidence = None
        real_variants = pdp_payload.get("variants") or []
        if real_variants:
            single = len(real_variants) < 2
            # The lone-variant fall-through below trades the real id for the synthetic
            # only when the synthetic actually carries a price; a null-priced synthetic
            # is strictly worse than a null-priced real variant.
            synthetic_priced = variant_own_price({"price": price}) is not None
            product_id = canonical_product_name(
                pdp_payload["brand"], pdp_payload["product_name"]
            )
            built: List[Dict[str, Any]] = []
            for v in real_variants[:MAX_SEED_VARIANTS]:
                vid = str(v.get("variant_id") or "").strip()
                if not vid:
                    continue
                provenance = variant_id_provenance(
                    vid,
                    product_id=product_id,
                    product_key=product_key,
                    handle=v.get("source_handle"),
                )
                if single and provenance != MERCHANT_ISSUED:
                    continue
                if single and synthetic_priced and variant_own_price(v) is None:
                    # Mirror of the offer writer's guard: a lone variant with no price
                    # of its own would put `price_amount: null` on the seed the PDP
                    # reads, where the synthetic canonical carries the offer price.
                    # The SKU row still lands (its identity is real); the seed keeps
                    # the priced synthetic, exactly as before #2123. Multi-variant
                    # seeds still carry a null for an unpriced shade: there is no
                    # per-shade substitute, and dropping it would delete selector data.
                    continue
                v_in_stock = _observed_stock(v.get("in_stock"))
                shade = str(v.get("title") or "").strip()
                image_url = str(v.get("image_url") or "").strip() or None
                variant_url = own_listing_url(offer.get("canonical_url") or destination_url, v.get("own_listing_url"))
                built.append({
                    "variant_id": vid,
                    "id": vid,
                    "sku": str(v.get("sku") or "").strip() or None,
                    "barcode": str(v.get("barcode") or "").strip() or None,
                    "title": shade or pdp_payload["product_name"],
                    "currency": _currency_of(pdp_payload),
                    "price_currency": _currency_of(pdp_payload),
                    # Same rule as the offer writer, or the PDP (which reads this
                    # column directly) and search would price one shade differently.
                    "price_amount": variant_own_price(v),
                    "price": variant_own_price(v),
                    "availability": _availability(v_in_stock),
                    "in_stock": v_in_stock,
                    "image_url": image_url,
                    "options": _seed_variant_options(
                        shade,
                        v.get("option_name"),
                        pdp_payload["product_name"],
                    ),
                    # Decided once here, as the SKU row's sku_payload is, so a
                    # reader of this column can tell a merchant's id from one
                    # of ours without re-sniffing the string.
                    "variant_id_provenance": provenance,
                    # A variant the EXTENDED shade fold took from another listing is sold THERE, not at the
                    # seed's destination_url: the seed-variant reader's per-variant "url"
                    # (external_seed_audit.normalize_seed_variants). Only that fold names one, so every
                    # other seed is byte-identical. Stamped with its source, because other writers store a
                    # variant "url" too (a ?variant= link on the seed's own page): the public seed projection
                    # (routes/agent_shop_gateway._normalize_seed_variants) serves only the fold's.
                    **({"url": variant_url, "url_source": SEED_VARIANT_URL_SOURCE} if variant_url else {}),
                })
            if built:
                _drop_options_that_do_not_distinguish(built)
                seed_variants = built
                option_evidence = option_evidence_for_seed(
                    pdp_payload.get(OPTION_EVIDENCE_KEY), [b["variant_id"] for b in built])
        rows.append({
            "id": seed_id,
            "external_product_id": external_product_id,
            "market": market,
            "tool": AGENT_VERSION,
            "title": pdp_payload["product_name"],
            "image_url": offer.get("image_url") or None,
            "price_amount": price,
            "price_currency": _currency_of(pdp_payload),
            "destination_url": destination_url,
            "canonical_url": canonical_url or None,
            "domain": _domain_of(canonical_url or destination_url),
            "attached_product_key": product_key,
            "status": "active",
            "availability": availability,
            "seed_data": json.dumps({
                "brand": pdp_payload["brand"],
                "product_name": pdp_payload["product_name"],
                "title": pdp_payload["product_name"],
                "category_path": pdp_payload.get("category_path"),
                "merchant_inferred": offer.get("merchant_inferred"),
                "in_stock": in_stock,
                "availability": availability,
                "validated_at": offer.get("validated_at"),
                "agent_version": AGENT_VERSION,
                "variants": seed_variants,
                # The full structured gallery, first image first (== image_url), on the row's own
                # listing; the offer's one image otherwise, as before.
                "image_urls": (
                    gallery if index == 0 and gallery
                    else [offer.get("image_url")] if offer.get("image_url") else []
                ),
                # Where that list came from, only when it is the structured gallery (see the constant).
                **({SEED_IMAGE_URLS_SOURCE_KEY: SEED_IMAGE_URLS_SOURCE_STOREFRONT_FEED}
                   if index == 0 and gallery else {}),
                **({OPTION_EVIDENCE_KEY: option_evidence} if option_evidence else {}),
            }),
        })
    return rows


_PLACEHOLDER_SHADE_VALUES = {
    "default",
    "default title",
    "title",
    "variant",
    "single item",
    "one size",
    "n/a",
}


def _seed_variant_options(
    shade: str, option_name: Any, product_name: str
) -> List[Dict[str, str]]:
    """The name/value pair that makes a seed variant a labelled CHOICE.

    WHAT THIS BUYS. The renderer already exposed the variant LIST — a variant
    with a non-placeholder title was enough for that. What it would not do
    without a named axis is render the SELECTOR: `variantHasDisplayableChoice`
    reads `options` first and an explicit `display_label` second, so #2073's real
    MAC shades arrived as an unlabelled list with no way to pick one (measured on
    the deployed gateway 2026-09-05). Real variant identity was necessary and not
    sufficient.

    A pair is emitted only for a value that names something, on an axis we were
    TOLD about. The mapper's fallback title is the product name, and
    "Default Title" is what a shop with no axis returns; either would render as a
    selector entry naming no choice. An absent `option_name` is not a shade
    signal either — `_build_seed_inserts` runs on any record carrying a real
    variant (two or more, or one the merchant issued and priced, since #2123/#2124), including
    hand-validated JSONL for a lane that never folded anything, and guessing
    "Shade" there published a volume axis as "Shade: 30 ml". Only the fold knows
    the axis, and it always names it.
    """
    value = (shade or "").strip()
    if not value:
        return []
    if value.lower() in _PLACEHOLDER_SHADE_VALUES:
        return []
    if value.lower() == (product_name or "").strip().lower():
        return []
    name = str(option_name or "").strip()
    if not name:
        return []
    return [{"name": name, "value": value}]


def _drop_options_that_do_not_distinguish(variants: List[Dict[str, Any]]) -> None:
    """A product's variants carry ONE axis, every variant labelled, all labels
    distinct — or no variant is labelled at all.

    Three ways a partial labelling makes the page worse than the bare list it
    replaces, all measured against the deployed renderer:

    LABELS ON SOME. The renderer shows a picker as soon as ONE variant is
    displayable, and lists only the displayable ones. A base whose own variants
    sit on an axis the renderer does not recognise, with shades folded in beside
    them, rendered a picker offering 1 of 3 purchasable variants — the other two
    titled "Default". Before this lane wrote any options that product showed
    nothing, so a partial labelling is a regression, not a partial win.

    TWO AXES. The renderer accepts a colour axis only on a product its own
    keyword gate reads as cosmetic, and drops the option otherwise — so on a
    mixed product whose gate is closed it keeps "Size", drops the shades, and
    manufactures the partial picker above downstream of us whatever we write.
    When that gate is OPEN it renders both axes correctly (measured: a foundation
    with Size and Shade renders 4/4), so this rule is deliberately CONSERVATIVE
    rather than forced: we cannot see the gate from here, and a product served as
    the bare list it was before is a worse outcome than a correct two-axis picker
    but a better one than a picker missing half its variants. Revisit if the gate
    ever becomes visible to this side.

    THE SAME LABEL TWICE. `option1` is only the first axis, so a gloss sold
    Full/Pink and Full/Sample yields two variants both labelled "Size: Full" —
    a picker whose entries cannot be told apart.

    All-or-nothing is the point rather than a shortcut: dropping just the
    offending labels lands back in the first case. A product that loses its
    labels is served exactly as it was before this lane named any axis.

    LIMIT OF THIS RULE. It reasons about LABELS, and the renderer additionally
    demands per-variant visual evidence on a colour axis — so a product whose
    variants are labelled but partly imageless can still render a partial picker,
    and nothing here can see that. In this lane variant images fall back to the
    product image, so it does not arise today.
    """
    labelled = [v for v in variants if v.get("options")]
    if not labelled:
        return

    axes = {o.get("name") for v in labelled for o in v["options"]}
    keys = {tuple((o.get("name"), o.get("value")) for o in v["options"]) for v in labelled}
    if len(labelled) == len(variants) and len(keys) == len(labelled) and len(axes) == 1:
        return

    for v in variants:
        v["options"] = []


def derive_seed_id(product_key: str, destination_url: str) -> str:
    """Stable seed id from (product_key, destination_url) so re-runs
    UPSERT cleanly."""
    digest = hashlib.sha1(f"{product_key}|{destination_url}".encode("utf-8")).hexdigest()[:16]
    return f"seed:{AGENT_VERSION}:{digest}"


def derive_sku_key(product_key: str) -> str:
    """One synthetic SKU per PDP. Agent-authored PDPs have no real
    variants — the SKU represents the PDP's canonical purchasable
    identity. The suffix is fixed so re-runs UPSERT."""
    return f"{product_key}{SKU_SUFFIX}"


def derive_offer_id(product_key: str, sku_key: str, destination_url: str) -> str:
    """One offer per (PDP, retailer URL). The triple keys idempotency:
    re-running the agent updates price/availability without churn."""
    digest = hashlib.sha1(
        f"{product_key}|{sku_key}|{destination_url}".encode("utf-8")
    ).hexdigest()[:16]
    return f"offer:{AGENT_VERSION}:{digest}"


#: A brand's own store pinned to the offer seller it ALREADY has (retailer_ingest options.seller_merchant_id):
#: `agent_seed::<slug>` exactly as the branch below spells one -- lower-case letters and digits joined by
#: single hyphens -- and short enough for catalog_merchants.merchant_id (VARCHAR(64)). A retailer's
#: `agent_seed::retailer::<host>` id is derived from its host and never pinned.
PINNED_MERCHANT_ID_RE = re.compile(r"agent_seed::[a-z0-9]+(?:-[a-z0-9]+)*")
PINNED_MERCHANT_ID_MAX = 64


def validate_pinned_merchant_id(value: Any) -> str:
    """The pinned offer seller id, or ValueError. Shape only: whether the seller EXISTS is the dry run's
    to read (retailer_ingest refuses an unknown id there, so a typo cannot mint a seller)."""
    text = value if isinstance(value, str) else ""
    if not PINNED_MERCHANT_ID_RE.fullmatch(text) or len(text) > PINNED_MERCHANT_ID_MAX:
        raise ValueError(f"seller_merchant_id must be agent_seed::<slug> (lower-case letters, digits and single "
                         f"hyphens, at most {PINNED_MERCHANT_ID_MAX} chars), got {value!r}")
    return text


def derive_merchant_id(merchant_inferred: Optional[str], domain: Optional[str], *,
                       seller_domain: Optional[str] = None, pinned: Optional[str] = None) -> str:
    """Stable merchant_id derived from the validated retailer name (or
    domain as fallback). Format: 'agent_seed::<slug>'. Two offers from
    the same retailer collapse to the same merchant_id, which is what
    Phase 6's seller_count rule needs to compute pdp_scope correctly.

    `pinned`: a brand_official offer's seller id named by the job (options.seller_merchant_id), used
    as is -- the store already sells under it, and a re-spelled brand must not mint a second seller for
    the same store. Never combined with a retailer's seller_domain."""
    if pinned:
        if seller_domain:
            raise ValueError("a pinned seller id is for a brand's own store, not a retailer offer")
        return validate_pinned_merchant_id(pinned)
    if seller_domain:
        # Explicit retailer identity cannot collapse across same-named stores or
        # punctuation-equivalent hosts. Existing official IDs take the old branch.
        host = _domain_of(f"https://{seller_domain}")
        if not host or host != domain:
            raise ValueError("retailer seller_domain must match its offer URL host")
        return f"{MERCHANT_ID_PREFIX}retailer::{host}"
    raw = merchant_inferred or domain or "unknown"
    slug = _normalize_token(raw).replace(" ", "-") or "unknown"
    return f"{MERCHANT_ID_PREFIX}{slug[:80]}"


def _build_sku_insert(
    *,
    product_key: str,
    pdp_payload: Dict[str, Any],
    canonical_url: Optional[str],
    image_url: Optional[str],
    seller: Dict[str, str],
) -> Dict[str, Any]:
    """One row per PDP. The SKU mirrors the PDP's identity (no variant
    axes), which lets canonical recall JOIN through catalog_skus to
    catalog_offers without our agent rows looking different from
    merchant-sync rows."""
    sku_key = derive_sku_key(product_key)
    strong_identifier = extract_strong_identifier(pdp_payload.get("strong_identity"))
    # Infer ingredient ids from the PDP name + summary (the enrichment pdp_payload carries no structured
    # ingredient field). Previously hardcoded [] which dropped ingredient evidence at migration, so
    # ingredient-constrained beauty search returned nothing. (#1659)
    _ingredient_text = " ".join(
        [
            str(pdp_payload.get("product_name") or ""),
            str(pdp_payload.get("attribute_summary") or ""),
        ]
    ).strip()
    sku_ingredient_ids = normalize_external_seed_structured_ingredient_ids(
        {"title": _ingredient_text}, {}
    )
    sku_payload = {"agent_version": AGENT_VERSION}
    if strong_identifier is not None:
        sku_payload["strong_identifier_kind"] = strong_identifier.kind
    return {
        "sku_key": sku_key,
        "product_key": product_key,
        # W2: the row rides under its seller of record. The sku_key /
        # source_variant_id derivations are untouched storage tokens.
        "merchant_id": seller["merchant_id"],
        "platform": SYNTHETIC_PLATFORM,
        "source_product_id": bounded_source_product_id(
            pdp_payload["brand"], pdp_payload["product_name"]
        ),
        # The identity index is `idx_catalog_skus_source_identity_v2`
        # (merchant_id, platform, product_key, source_variant_id).
        # Migration 123 added `product_key` and DROPPED the 3-column
        # `idx_catalog_skus_source_identity` this comment used to cite, so
        # uniqueness no longer rests on source_variant_id varying per PDP —
        # product_key already carries that.
        #
        # product_key stays anyway, and is the shape the rest of the system
        # reads: `services/variant_identity.variant_id_provenance` classifies
        # an id that restates the product key as PRODUCT_DERIVED, and the
        # gateway's `isRestatedProductId` guard refuses to spend money against
        # it. The mirror lane spells its canonical row the same way
        # (scripts/mirror_external_seeds_to_catalog_products), so the two
        # converge on one row rather than two rival spellings of one product.
        #
        # EXCEPT where product_key cannot fit the VARCHAR(128) column (derive_product_key reaches 214):
        # there the INSERT failed, dropping the canonical SKU and its offer and failing the store job
        # as partial (15 live brand rows had no canonical SKU, 2026-09-26). Such a SKU restates the
        # (bounded) source_product_id instead -- still PRODUCT_DERIVED to variant_id_provenance, dropped
        # as the singleton placeholder by agent_pdp_view_assembler.aggregate_variants (svid == spid, so
        # never published as a variant for the gateway's guard to judge), and never a Shopify numeric
        # id for a cart. Every key that fits is byte-identical to before.
        "source_variant_id": canonical_sku_variant_id(
            product_key, bounded_source_product_id(pdp_payload["brand"], pdp_payload["product_name"])),
        "source_domain": pdp_payload.get("source_domain") or None,
        "sku": None,
        "barcode": strong_identifier.value if strong_identifier else None,
        "title": pdp_payload["product_name"],
        "currency": _currency_of(pdp_payload),
        "image_url": image_url or None,
        "visible_attributes": json.dumps({}),
        "visible_option_labels": json.dumps([]),
        "ingredient_ids": json.dumps(sku_ingredient_ids),
        "sku_payload": json.dumps(sku_payload),
        "readiness_tier": OFFER_READINESS_TIER,
    }


def _identifier_audit_reasons(identifier: Optional[StrongIdentifier]) -> Dict[str, int]:
    if identifier is None:
        return {NO_STRONG_IDENTIFIER: 1}
    if identifier.kind == "mpn":
        return {MPN_CAPTURED_AS_BARCODE: 1}
    return {}


def _build_merchant_upserts(
    offers: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Distinct catalog_merchants rows for the validated retailers.
    De-duped by merchant_id since two offers from the same retailer
    (e.g. two MAC products from maccosmetics.com) share one merchant
    row."""
    seen: Dict[str, Dict[str, Any]] = {}
    for offer in offers:
        merchant_inferred = str(offer.get("merchant_inferred") or "").strip() or None
        domain = _domain_of(offer.get("canonical_url") or offer.get("destination_url"))
        merchant_id = derive_merchant_id(merchant_inferred, domain, seller_domain=offer.get("seller_domain"),
                                         pinned=offer.get("seller_merchant_id"))
        if offer.get("seller_merchant_id"):
            # A pinned seller already exists (the dry run refuses an unknown one): its row is the store's own,
            # written by whichever lane created it, and this lane neither mints nor rewrites it.
            continue
        if merchant_id in seen:
            continue
        seen[merchant_id] = {
            "merchant_id": merchant_id,
            "merchant_name": merchant_inferred or domain or "Unknown retailer",
            "primary_platform": MERCHANT_PLATFORM,
            "status": "active",
            "source_system": AGENT_VERSION,
            "source_ref": domain or None,
            "metadata_json": json.dumps({
                "agent_version": AGENT_VERSION,
                "domain": domain,
            }),
        }
    return list(seen.values())


def resolve_offer_type(pdp_payload: Dict[str, Any]) -> Dict[str, Any]:
    """The seller identity this lane can actually evidence: {offer_type, is_first_party}.

    `offer_type` decides whether an offer is servable: the gateway's catalog_offers arm
    (routes/agent_shop_gateway.py, `_handle_offers_resolve`) selects on
    `offer_type = 'retailer'`, so a row that leaves it NULL is written and then never
    served — which is what happened to every curated retailer offer before this.

    `source_role='retailer'` IS the positive evidence: the operator named the seller with
    --source-role, and _build_pdp_insert already mints a `merch_obs_` observed-retailer
    identity from it. Otherwise the domain verdict decides. NO default:
    `derive_offer_seller_identity` returns None rather than guess ("unknown — do not
    guess"), and inventing 'brand_direct' would label a third party's listing as the
    brand's own.

    `is_first_party` travels WITH the type, as in scripts/attach_retailer_offer.py and
    services/external_offer_dual_write.py: pivot_query_service derives `official_source`
    from the stored bit, so a brand_direct offer written without it is never "official".

    There is deliberately no explicit-caller branch: `_build_pdp_payload` is a whitelist
    that carries neither `offer_type` nor `official_domain`, so such a branch would be
    unreachable from this lane and would write an unvalidated value outside the
    brand_direct|retailer vocabulary migration 149 defines.
    """
    if pdp_payload.get("source_role") == "retailer":
        return {"offer_type": OFFER_TYPE_RETAILER, "is_first_party": False}
    verdict = derive_offer_seller_identity(
        domain=pdp_payload.get("source_domain"),
        canonical_url=pdp_payload.get("canonical_url"),
        brand=pdp_payload.get("brand"),
    )
    return {"offer_type": verdict["offer_type"], "is_first_party": bool(verdict["is_first_party"])}


def _build_offer_inserts(
    *,
    product_key: str,
    sku_key: str,
    offers: List[Dict[str, Any]],
    source_domain: Optional[str] = None,
    currency: Optional[str] = None,
    offer_type: Optional[str] = None,
    is_first_party: bool = False,
    market: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """One catalog_offers row per validated offer. merchant_id resolves
    to the per-retailer synthetic id (see derive_merchant_id), which is
    what makes Phase 6 seller_count meaningful for the canonical
    classification.

    `market`: the buyer market a writer DECLARES these offers are priced for (the retailer_ingest
    job's; multi-market storefronts ADR section 3.4 item 3). Declared, it is stamped on every row
    and the currency must be that market's (region_pricing.require_market_currency refuses anything
    else, before a row exists). None -- every other lane -- binds nothing, exactly as before."""
    currency = _currency_of({"currency": currency})
    if market is not None:
        market = require_market_currency(market, currency)
    rows: List[Dict[str, Any]] = []
    seen_offer_ids: set = set()
    for offer in offers:
        canonical_url = offer.get("canonical_url") or ""
        destination_url = offer.get("destination_url") or canonical_url
        if not destination_url:
            continue
        offer_id = derive_offer_id(product_key, sku_key, destination_url)
        if offer_id in seen_offer_ids:
            continue
        seen_offer_ids.add(offer_id)
        merchant_inferred = str(offer.get("merchant_inferred") or "").strip() or None
        domain = _domain_of(canonical_url or destination_url)
        merchant_id = derive_merchant_id(merchant_inferred, domain, seller_domain=offer.get("seller_domain"),
                                         pinned=offer.get("seller_merchant_id"))
        availability = _availability(_observed_stock(offer.get("in_stock")))
        price = offer.get("price")
        try:
            price_value = float(price) if price is not None else None
        except (TypeError, ValueError):
            price_value = None
        rows.append({
            "offer_id": offer_id,
            "sku_key": sku_key,
            "product_key": product_key,
            "merchant_id": merchant_id,
            "catalog_track": OFFER_CATALOG_TRACK,
            "truth_tier": OFFER_TRUTH_TIER,
            "readiness_tier": OFFER_READINESS_TIER,
            "offer_mode": (
                OFFER_MODE_REDIRECT if offer_type == OFFER_TYPE_RETAILER else OFFER_MODE
            ),
            # Persisted, not inferred at read time: the serving side selects on these and
            # cannot recover a seller identity the writer declined to record. `market` is
            # bound ONLY when the caller declared one (below): catalog_offers.market is NOT
            # NULL DEFAULT 'US' (db/catalog.py:300), and binding a value nobody declared
            # would only add a way to write NULL into a NOT NULL column.
            "offer_type": offer_type,
            "is_first_party": is_first_party,
            "channel": "default",
            "availability": availability,
            "inventory_quantity": 0 if offer.get("in_stock") is False else None,
            "currency": currency,
            "list_price": price_value,
            "merchant_effective_price": price_value,
            "estimated_best_price": price_value,
            "price_confidence": 0.7 if price_value is not None else None,
            "source_system": AGENT_VERSION,
            "source_ref": destination_url,
            "source_domain": source_domain,
            "offer_payload": json.dumps({
                "agent_version": AGENT_VERSION,
                "destination_url": destination_url,
                "canonical_url": canonical_url or None,
                "merchant_inferred": merchant_inferred,
                "domain": domain,
                "validated_at": offer.get("validated_at"),
                # Only explicit retailer jobs attest a market. A database default cannot grant feed rights.
                **({"affiliate_binding": {**offer["affiliate_binding"], "market": market}}
                   if offer_type == OFFER_TYPE_RETAILER and market and offer.get("affiliate_binding") else {}),
            }),
        })
        if market is not None:
            rows[-1]["market"] = market
    return rows


def _domain_of(url: Optional[str]) -> Optional[str]:
    if not url:
        return None
    raw = str(url).strip()
    if not raw:
        return None
    try:
        from urllib.parse import urlparse

        parsed = urlparse(raw)
        host = (parsed.netloc or "").lower()
        if host.startswith("www."):
            host = host[4:]
        return host or None
    except Exception:
        return None


def ingest_validated_record(record: Dict[str, Any], *, source_jsonl: Optional[str] = None,
                            market: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Pure function: take one validated record and return the rows to
    INSERT/UPSERT for the canonical chain (merchants, products, skus,
    offers) plus the audit seed rows. Returns None for malformed
    records, and {"skipped_reason": ...} for records whose seller of
    record cannot be resolved (blocked, retried on a later run — never
    the legacy bucket).

    The caller (runner) is responsible for actually executing the
    INSERT/UPSERT statements against the DB in FK order:
      1. catalog_merchants (FK target for offers)
      2. catalog_products  (FK target for skus + offers)
      3. catalog_skus      (FK target for offers)
      4. catalog_offers
      5. external_product_seeds (audit; no FK enforcement on the offer
         side, attached_product_key references catalog_products)
    """
    pdp_payload = _build_pdp_payload(record)
    if not pdp_payload:
        return None
    offers = _validated_offers(record)
    if not offers:
        # Record without any validated offer is not actionable —
        # we don't create empty PDPs.
        return None
    _currency_of(pdp_payload)  # Fail the pure plan before any row can be applied.
    # W2 (ADR-011 R5 closure): resolve the seller of record BEFORE building any
    # row. Retailer domains key on etld1 alone; brand-direct keys on
    # (brand, etld1). Unresolvable -> the record is BLOCKED (skipped loudly and
    # retried on a later run) — never landed in the 'external_seed' bucket,
    # which is a retiring legacy population, not a landing zone (founder rule).
    # The seller derives from the PDP's OWN source_domain, never from
    # "whichever offer happens to be first" — that would make the identity
    # order-dependent, a fallback producing wrong-but-plausible sellers. A PDP
    # that cannot name where it came from cannot name its seller: blocked.
    try:
        seller = resolve_seed_seller_identity(
            brand=pdp_payload.get("brand"), domain=pdp_payload.get("source_domain")
        )
        if pdp_payload.get("source_role") == "retailer":
            from services.seller_identity import make_observed_retailer_id
            seller = {**seller, "kind": "retailer",
                      "merchant_id": make_observed_retailer_id(seller["registrable"]),
                      "merchant_name": seller["registrable"]}
    except ValueError as exc:
        return {"skipped_reason": f"seller_of_record_unresolved: {exc}"}
    pdp_row = _build_pdp_insert(
        pdp_payload=pdp_payload, offers=offers, source_jsonl=source_jsonl, seller=seller
    )
    sku_row = _build_sku_insert(
        product_key=pdp_row["product_key"],
        pdp_payload=pdp_payload,
        canonical_url=pdp_row.get("canonical_url"),
        image_url=pdp_row.get("image_url"),
        seller=seller,
    )
    merchant_rows = _build_merchant_upserts(offers)
    # The observed seller-of-record row rides in the same merchants list so the
    # FK order (merchants -> products) already holds. `_ensure_only` tells apply
    # to insert-if-missing with claimed-attach — NEVER the clobbering upsert,
    # whose `status = EXCLUDED.status` would downgrade a graduated merchant.
    merchant_rows = merchant_rows + [{
        "merchant_id": seller["merchant_id"],
        "merchant_name": seller["merchant_name"],
        "primary_platform": MERCHANT_PLATFORM,
        "status": "observed",
        "source_system": AGENT_VERSION,
        "source_ref": seller["registrable"],
        "metadata_json": json.dumps({
            "observed": True,
            "minted_by": "catalog_enrichment_agent.ingestion (W2)",
            "adr": "ADR-009-D2",
            "seller_identity": {"kind": seller["kind"], "etld1": seller["registrable"]},
        }),
        "_ensure_only": True,
    }]
    # Resolved ONCE for both offer call sites below (canonical + per-variant): two offers
    # of the same listing cannot legitimately disagree about who is selling it, and the
    # variant call site is exactly where a second resolution would silently drift.
    seller_type = resolve_offer_type(pdp_payload)
    offer_rows = _build_offer_inserts(
        product_key=pdp_row["product_key"],
        sku_key=sku_row["sku_key"],
        offers=offers,
        source_domain=pdp_row.get("source_domain"),
        # Resolved HERE because this builder is the one consumer without the pdp payload in
        # scope; passing the payload just to read one field would widen its interface.
        currency=_currency_of(pdp_payload),
        offer_type=seller_type["offer_type"],
        is_first_party=seller_type["is_first_party"],
        market=market,
    )
    # Real variants ride beside the canonical SKU: one SKU + one offer each,
    # priced and stocked per variant, at the brand-direct destination.
    variant_sku_rows = _build_variant_sku_inserts(
        product_key=pdp_row["product_key"],
        pdp_payload=pdp_payload,
        seller=seller,
        canonical_url=pdp_row.get("canonical_url"),
    )
    if pdp_payload.get("source_role") == "retailer":
        for row in [sku_row, *variant_sku_rows]:
            row["source_product_id"] = pdp_row["source_product_id"]
    variant_offer_rows: List[Dict[str, Any]] = []
    if variant_sku_rows and offers:
        primary = offers[0]
        by_vid = {str(v.get("variant_id") or ""): v for v in (pdp_payload.get("variants") or [])}
        for vsku in variant_sku_rows:
            v = by_vid.get(str(vsku["source_variant_id"])) or {}
            price = variant_own_price(v)
            if price is None:
                # The SKU still lands (its identity is real); the offer does not. Before
                # #2113 a single-variant record could not reach this loop at all, so
                # lifting the count gate would have projected a None/0-priced offer for
                # every recovered product whose variant carried no price of its own.
                continue
            sold_at = primary
            # A variant the EXTENDED fold took from another listing is sold on that listing (own_listing_url).
            own = own_listing_url(primary.get("canonical_url") or primary.get("destination_url"),
                                  v.get("own_listing_url"))
            if own:
                sold_at = dict(primary, canonical_url=own, destination_url=own)
            variant_offer_rows.extend(_build_offer_inserts(
                product_key=pdp_row["product_key"],
                sku_key=vsku["sku_key"],
                offers=[dict(sold_at, price=price, in_stock=_observed_stock(v.get("in_stock")))],
                source_domain=pdp_row.get("source_domain"),
                # THE EIGHTH SITE. There were seven "USD" literals, and introducing the parameter
                # created an eighth CALL that silently took the default -- so a shade line landed
                # canonical=SGD beside variants=USD. Worse than the uniform wrongness it replaced:
                # `_HAS_US_OFFER_EXISTS` is an EXISTS over catalog_offers by PRODUCT_KEY, so one
                # USD variant offer keeps the whole product on the US surface, now serving SGD
                # amounts labelled USD. Measured on a 3-shade SGD line: offers {SGD: 1, USD: 3}.
                currency=_currency_of(pdp_payload),
                offer_type=seller_type["offer_type"],
                is_first_party=seller_type["is_first_party"],
                market=market,
            ))
    # The seed row keeps the SERVING PARTITION, never the offer's declared market: see
    # SEED_PARTITION_MARKET. An acquisition-market (AU/JP) record lands here too.
    seed_rows = _build_seed_inserts(
        product_key=pdp_row["product_key"],
        pdp_payload=pdp_payload,
        offers=offers,
        market=SEED_PARTITION_MARKET,
    )
    inci_row = _build_inci_row(
        product_key=pdp_row["product_key"],
        sku_key=sku_row["sku_key"],
        pdp_payload=pdp_payload,
    )
    return {
        "pdp": pdp_row,
        "sku": sku_row,
        "variant_skus": variant_sku_rows,
        "merchants": merchant_rows,
        "offers": offer_rows + variant_offer_rows,
        "seeds": seed_rows,
        "inci": inci_row,
        "audit_reasons": _identifier_audit_reasons(
            extract_strong_identifier(pdp_payload.get("strong_identity"))
        ),
    }


def _build_inci_row(
    *,
    product_key: str,
    sku_key: str,
    pdp_payload: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """One optional beauty_sku_ingredients write intent per PDP that carried a
    published INCI list. sku_key is the canonical SKU (product_key || '::canonical').
    None when the record exposed no INCI — ingest is never blocked on it. Source
    precedence (brand_official > reseller_listing) is enforced by the apply-time
    writer (canonical_inci_intake.may_write), not here."""
    raw_inci = pdp_payload.get("raw_inci")
    if not raw_inci:
        return None
    return {
        "product_key": product_key,
        "sku_key": sku_key,
        "raw_inci": str(raw_inci),
        "source": pdp_payload.get("inci_source") or "reseller_listing",
    }


def ingest_validated_jsonl(
    rows: Iterable[Dict[str, Any]],
    *,
    source_jsonl: Optional[str] = None,
    market: Optional[str] = None,
    current_listings: Optional[Dict[str, Tuple[str, ...]]] = None,
    allow_moves: Iterable[str] = (),
    listing_spellings: Optional[Dict[str, Any]] = None,
    include_reviewed_cohort_a: bool = False,
    reviewed_retailer_keys: tuple[str, ...] = (),
) -> Dict[str, Any]:
    """Drive ingest_validated_record across an iterable of records and
    return all five row collections plus skipped_count. Pure — no DB
    calls.

    `market` (optional): the destination market the caller DECLARES for every offer (see
    `_build_offer_inserts`); a record priced in another currency fails the whole plan.

    `current_listings` (optional): product_key -> the (host, listing) its catalog row names today
    (apply.current_listings), and as a third element the row's canonical_url as stored: a record whose
    listing URLs spell that host with or without `www.` where the row does not is re-spelled to the row's
    (respell_listing_host, named in `listing_respellings`), so a re-crawl under the other spelling refreshes the
    row's offers and seeds instead of minting a second set.

    `listing_spellings` (optional): product_key -> the row's canonical_url as stored, or a
    (canonical_url, source_domain) pair as stored (apply passes the pair), for rows whose listing
    cannot move (apply.plan_with_current_listings passes the `ext:retailer:` rows': their key is the listing
    without `www.`, so the other spelling is the same row and, without this, a second offer and seed set).
    It picks the host spelling exactly like the third element of `current_listings` and NOTHING ELSE: it never
    names a listing, so it never keeps, holds or moves one (`listing_moves` reads `current_listings` only).

    A plan NEVER MOVES A ROW OFF THE LISTING IT NAMES: that listing keeps
    the key whenever the crawl carries it, in or out of stock; when the crawl does not (unpublished, a
    renamed handle, a page the crawl dropped), every record of that key on that host is left out and
    named in `listing_moves` -- unless the key is in `allow_moves` (a reviewer accepted the move).
    Measured by the review of #2463: one out-of-stock crawl elected another page, re-pointed the row
    and re-activated that page's seed while the old offer stayed live and the new one suppressed.
    Only a row with no listing yet on the host, or an accepted move, is elected
    (scripts/repair_same_title_listings.py moves rows on purpose, under review).

    Returns a dict with keys: pdps, skus, merchants, offers, seeds,
    skipped, listing_collisions, listing_moves, listing_respellings. Lists are de-duped by their natural primary key so re-runs
    across files don't stack duplicate row dicts.

    ONE LISTING PER CONTENT KEY PER HOST. A content-keyed row (derive_product_key: brand + title,
    merchant-agnostic) is the SAME row for every record with that title, so a second listing on
    the same host with the same title used to land its offers and seeds under the first one's PDP:
    first-wins kept the title, the upsert re-pointed canonical_url/image_url, and the offers of
    both pages sat under one product. Measured 2026-09-29: 189 live rows carried offers from more
    than one page of one host -- COCODOR titles every diffuser, refill and candle of a scent with
    the scent alone ("Black Cherry": 16 pages, $6.99-$19.59), Mr. Smith's full size, mini and
    sachet share a title, beautyofjoseon.com lists each set once per region at different prices.
    One listing per (key, host) keeps the key -- elected by `elect_listing_keeper`, never by record
    order -- and every record naming another listing on that host for the same key is left out WHOLE
    (pdp, skus, offers, seeds) and named in `listing_collisions`, with the evidence a reviewer needs
    to tell a duplicate page of one product (same price, same merchant type) from a different
    product wearing its title. Not
    counted in `skipped`: the plan is still ready, and the drain decides what holds
    (services/retailer_ingest/detectors.listing_collision_flags). An `ext:retailer:` row is keyed
    by its listing URL, so it never meets another listing under its key.
    """
    from services.exact_retailer_cohorts import (
        COHORT_A_CONFIG, COHORT_B_BARE_LISTING_KEY, COHORT_B_CONFIG, COHORT_B_PROTECTED_LISTING_KEYS,
        COHORT_C_SKIP_REASON, RETAILER_COHORT_C, RETAILERS as COHORT_A_LISTINGS,
    )

    pdp_rows: List[Dict[str, Any]] = []
    sku_rows: List[Dict[str, Any]] = []
    merchant_rows: List[Dict[str, Any]] = []
    offer_rows: List[Dict[str, Any]] = []
    seed_rows: List[Dict[str, Any]] = []
    inci_rows: List[Dict[str, Any]] = []
    audit_reasons: Dict[str, int] = {}
    skipped = 0
    skipped_reasons: Dict[str, int] = {}
    planned: List[Tuple[Dict[str, Any], Optional[Tuple[str, str]], Optional[Dict[str, Any]]]] = []
    listings: Dict[Tuple[str, str], Dict[str, Dict[str, Any]]] = {}
    listing_respellings: List[Dict[str, Any]] = []
    for record in rows:
        result = ingest_validated_record(record, source_jsonl=source_jsonl, market=market)
        if result is None:
            skipped += 1
            continue
        if result.get("skipped_reason"):
            skipped += 1
            reason = str(result["skipped_reason"]).split(":")[0]
            skipped_reasons[reason] = skipped_reasons.get(reason, 0) + 1
            continue
        key = str(result["pdp"].get("product_key") or "")
        if key in COHORT_A_LISTINGS and not include_reviewed_cohort_a:
            skipped += 1
            reason = COHORT_A_CONFIG["ingest_skip_reason"]
            skipped_reasons[reason] = skipped_reasons.get(reason, 0) + 1
            continue
        if key in COHORT_B_PROTECTED_LISTING_KEYS and (key == COHORT_B_BARE_LISTING_KEY or key not in reviewed_retailer_keys):
            skipped += 1
            reason = COHORT_B_CONFIG["ingest_skip_reason"]
            skipped_reasons[reason] = skipped_reasons.get(reason, 0) + 1
            continue
        if RETAILER_COHORT_C is not None and key in RETAILER_COHORT_C.listings and key not in reviewed_retailer_keys:
            skipped += 1
            reason = COHORT_C_SKIP_REASON
            skipped_reasons[reason] = skipped_reasons.get(reason, 0) + 1
            continue
        named = (current_listings or {}).get(key)
        spelled = (listing_spellings or {}).get(key)
        stored_url, stored_source_domain = spelled if isinstance(spelled, tuple) else (spelled, None)
        if named and len(named) > 2:
            stored_url = named[2]
        respelled = (respell_listing_host(record, stored_url, stored_source_domain=stored_source_domain)
                     if stored_url else record)
        if respelled is not record:
            again = ingest_validated_record(respelled, source_jsonl=source_jsonl, market=market)
            # the key is (brand, title) or the listing without `www.`: a spelling never moves it
            if again and not again.get("skipped_reason") and \
                    again["pdp"].get("product_key") == result["pdp"].get("product_key"):
                listing_respellings.append({"product_key": result["pdp"].get("product_key"),
                                            "crawled": result["pdp"].get("canonical_url"),
                                            "stored": stored_url})
                result = again
        listing = content_listing(result["pdp"].get("canonical_url"))
        group = evidence = None
        if listing is not None:
            group = (str(result["pdp"].get("product_key") or ""), listing[0])
            evidence = listings.setdefault(group, {}).setdefault(listing[1], _listing_evidence(record, listing[1]))
        planned.append((result, group, evidence))

    def _current(group: Tuple[str, str]) -> Optional[str]:
        named = (current_listings or {}).get(group[0])
        return named[1] if named and named[0] == group[1] else None

    allowed = {str(k) for k in allow_moves or ()}
    keepers: Dict[Tuple[str, str], Optional[Dict[str, Any]]] = {}
    listing_moves: List[Dict[str, Any]] = []
    for group, by_handle in listings.items():
        current = _current(group)
        if current is not None and current in by_handle:
            keepers[group] = by_handle[current]
        elif current is not None and group[0] not in allowed:
            keepers[group] = None  # held: the row stays on the listing it names
            would_keep = elect_listing_keeper(list(by_handle.values()), market=market)["handle"]
            listing_moves.append({"product_key": group[0], "host": group[1], "current": current,
                                  "crawled": sorted(by_handle), "would_keep": would_keep})
        else:
            keepers[group] = elect_listing_keeper(list(by_handle.values()), market=market)
    listing_collisions: List[Dict[str, Any]] = []
    for group, by_handle in listings.items():
        kept = keepers[group]
        if kept is None:
            continue
        for handle, evidence in by_handle.items():
            if handle != kept["handle"]:
                listing_collisions.append({"product_key": group[0], "host": group[1],
                                           "kept": kept, "dropped": evidence})
    for result, group, evidence in planned:
        if group is not None and (keepers[group] is None or evidence["handle"] != keepers[group]["handle"]):
            continue
        pdp_rows.append(result["pdp"])
        sku_rows.append(result["sku"])
        sku_rows.extend(result.get("variant_skus") or [])
        merchant_rows.extend(result["merchants"])
        offer_rows.extend(result["offers"])
        seed_rows.extend(result["seeds"])
        if result.get("inci"):
            inci_rows.append(result["inci"])
        for reason, count in (result.get("audit_reasons") or {}).items():
            audit_reasons[reason] = audit_reasons.get(reason, 0) + int(count or 0)

    def _dedupe(rows_in: List[Dict[str, Any]], key: str) -> List[Dict[str, Any]]:
        by_key: Dict[str, Dict[str, Any]] = {}
        for row in rows_in:
            k = row.get(key)
            if k is None:
                continue
            kept = by_key.setdefault(str(k), row)
            # W2: two records collapsing onto one product_key with DIFFERENT
            # resolved sellers is an ownership conflict, not a dedupe. The
            # first row wins deterministically (apply-time existing-rows-win
            # makes cross-run order irrelevant), but the conflict is COUNTED —
            # silent first-crawl-wins is exactly the order-dependence the
            # seller resolution forbids elsewhere.
            if kept is not row and key == "product_key" and "merchant_id" in row:
                if str(kept.get("merchant_id")) != str(row.get("merchant_id")):
                    skipped_reasons["seller_of_record_conflict"] = (
                        skipped_reasons.get("seller_of_record_conflict", 0) + 1
                    )
        return list(by_key.values())

    return {
        "pdps": _dedupe(pdp_rows, "product_key"),
        "skus": _dedupe(sku_rows, "sku_key"),
        "merchants": _dedupe(merchant_rows, "merchant_id"),
        "offers": _dedupe(offer_rows, "offer_id"),
        "seeds": _dedupe(seed_rows, "id"),
        "incis": _dedupe(inci_rows, "sku_key"),
        "skipped": skipped,
        "skipped_reasons": skipped_reasons,
        "audit_reasons": audit_reasons,
        "listing_collisions": listing_collisions,
        "listing_moves": listing_moves,
        "listing_respellings": listing_respellings,
    }


def _listing_evidence(record: Dict[str, Any], handle: str) -> Dict[str, Any]:
    """What a reviewer compares across two listings that share a content key -- the storefront's own
    product type, every price the record carries (its variants', else its offers'), its first image --
    and what elect_listing_keeper ranks on: whether any of it is in stock, and its lowest storefront
    variant id (its age)."""
    pdp = record.get("pdp") if isinstance(record.get("pdp"), dict) else {}
    variants = [v for v in pdp.get("variants") or [] if isinstance(v, dict)]
    offers = [o for o in record.get("offers") or [] if isinstance(o, dict)]
    prices = set()
    for source in (variants, offers):
        for item in source:
            try:
                price = round(float(item.get("price")), 2)
            except (TypeError, ValueError):
                continue
            if price > 0:
                prices.add(price)
        if prices:
            break
    stock = [item.get("in_stock") for item in variants + offers if isinstance(item.get("in_stock"), bool)]
    variant_ids = [int(str(v.get("variant_id")).strip()) for v in variants
                   if str(v.get("variant_id") or "").strip().isdigit()]
    image = next((str(o.get("image_url") or "") for o in offers if o.get("image_url")), "")
    product_type = str(pdp.get("category_source_product_type") or "").strip()
    return {"handle": handle, "product_name": pdp.get("product_name"),
            "product_type": product_type or None, "prices": sorted(prices),
            "image": image.split("?", 1)[0].rsplit("/", 1)[-1].casefold() or None,
            "available": any(stock) if stock else None,
            "oldest_variant_id": min(variant_ids) if variant_ids else None}


#: Handle suffixes a store uses to name a region's copy of a listing, by the job market they serve.
#: Measured 2026-09-29: meritbeauty.com -ukeu/-uk/-eu/-ca, beautyofjoseon.com -us/-uk/-eu/-global,
#: iliabeauty.com -ca/-uk/-gb. `-global` names no region: it is never "another region's copy".
REGION_HANDLE_SUFFIXES = {
    "US": ("us",), "CA": ("ca",), "AU": ("au",), "JP": ("jp",), "SG": ("sg",), "KR": ("kr",),
    "GB": ("uk", "ukeu", "gb"), "EU": ("eu", "ukeu"),
}
_EU_MARKETS = frozenset({"AT", "BE", "DE", "DK", "ES", "FI", "FR", "IE", "IT", "NL", "PL", "PT", "SE"})


def _region_suffixes(market: Optional[str]) -> Tuple[str, ...]:
    code = str(market or "US").strip().upper()
    return REGION_HANDLE_SUFFIXES.get("EU" if code in _EU_MARKETS else "GB" if code == "UK" else code, ())


def _region_copy(handle: str, handles: List[str], suffixes: Iterable[str]) -> bool:
    """`handle` is `<stem>-<suffix>` for one of `suffixes` AND another listing of the group shares that
    stem (is it, or `<stem>-...`): a region copy, not a product whose name ends in "-us"."""
    for suffix in suffixes:
        if handle.endswith("-" + suffix):
            stem = handle[:-len(suffix) - 1]
            if any(o != handle and (o == stem or o.startswith(stem + "-")) for o in handles):
                return True
    return False


def elect_listing_keeper(listings: List[Dict[str, Any]], *, market: Optional[str] = None,
                         current: Optional[str] = None) -> Dict[str, Any]:
    """Which of a host's same-title listings keeps the content key. `listings` are _listing_evidence
    dicts (the repair builds the same shape from the catalog); `current` is the handle the row names today.

    Never record order: Shopify's /products.json lists newest-published first, so first-wins kept
    whatever the merchant published last -- measured 2026-09-29 on meritbeauty.com, 32 of 36
    price-identical pairs kept a `-ukeu`/`-ca`/`-eu` copy that 404s for a US shopper over the US page,
    and every new ad-landing clone would have moved the key's listing again. In order:
      1. the region copy named for the market (`<stem>-us` for US; the CLI and Path C declare none: US);
      2. available: in stock first, unknown next, out of stock last (a stale base never beats a live relist,
         and the repair, which often knows nothing of an ad clone, never trades a selling page for it);
      3. not another region's copy (`-ukeu` for a US job; `-global` is no region);
      4. a base listing: not another listing's handle plus a suffix (`serum` over `serum-sachet`);
      5. `current`, the listing the row names today: the repair's tie-break (the ingest never elects for
         a row that names a listing on the host -- it keeps it, see ingest_validated_jsonl);
      6. the oldest listing: lowest storefront variant id (issued in creation order); none ranks last;
      7. the handle, so the choice is total.
    ONE function for the ingest and scripts/repair_same_title_listings.py, so the two keep one page."""
    own = _region_suffixes(market)
    foreign = {s for suffixes in REGION_HANDLE_SUFFIXES.values() for s in suffixes} - set(own)
    handles = [str(item["handle"]) for item in listings]

    def rank(item: Dict[str, Any]) -> tuple:
        handle = str(item["handle"])
        derived = any(handle != other and handle.startswith(other + "-") for other in handles)
        oldest = item.get("oldest_variant_id")
        stock = {True: 0, None: 1, False: 2}.get(item.get("available"), 1)
        return (not _region_copy(handle, handles, own), stock,
                _region_copy(handle, handles, foreign), derived, handle != current,
                oldest is None, oldest or 0, handle)

    return min(listings, key=rank)
