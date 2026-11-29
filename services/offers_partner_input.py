"""offers.resolve: a partner names the product by GTIN, product URL or brand + name + variant (P5).

Today a partner can ask `offers.resolve` about a product only by OUR id (`product.product_id` /
`product.sku_id`). This module reads three more ways of naming it, and is read ONLY when the caller
named no product id (an id always wins):

  - `gtin`: a GS1 barcode, ASCII digits only, 8/12/13/14 long, with a valid check digit, compared
    as the 14-digit form (left-padded with zeros, GS1's own rule). Matched EXACTLY against the
    barcodes we store: `catalog_products.gtin` (GTIN-14, mig 178) and `catalog_skus.barcode` (the
    source's barcode as given, mig 262), through intake identity's `gtin_spellings` (the 14-digit
    form and its zero-stripped 13/12/8 forms), on live (unsuppressed) rows only.
  - `product_url`: an http(s) URL of at most 2048 characters, normalised (scheme and host lower-case,
    `www.` dropped, default port dropped, fragment dropped, every query parameter but `variant`
    dropped, a trailing slash dropped). Matched EXACTLY, after the same normalisation, against the
    URLs we store: `catalog_products.canonical_url` and the active seed's
    `external_product_seeds.canonical_url` / `destination_url`. The SQL `LIKE` below is only a
    PREFILTER that can never decide a match: every row it returns is normalised here and compared
    for equality, and a prefilter that hits its cap never resolves. A URL is NEVER fetched.
  - `product` (`brand`, `title`, `variant_title`): never resolved by text here. It is only checked
    and echoed back (`partner_anchor`) for a later live search.

A FUZZY MATCH IS THE BUG THIS AVOIDS. A fallback once matched seeds across merchants by title/URL
`LIKE` and served another seller. So: one stored product -> resolved to it; several distinct
products -> `ambiguous`, no offers; none -> `unresolved`. A stored product is one catalog listing
(`catalog_products.product_key`); a seed counts as the listing(s) it is mirrored to, or as itself
when it has none. A resolved product is named by its catalog signature (`pivota_signature_id`, the
id search and get_product hand out), or, for a seed with no mirror row, its `external_product_id`.

Switch: OFFERS_RESOLVE_PARTNER_INPUT = off (default) | on, read per call. Off, none of this runs and
offers.resolve answers byte for byte as before.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

logger = logging.getLogger(__name__)

PARTNER_INPUT_ENV = "OFFERS_RESOLVE_PARTNER_INPUT"

GTIN_LENGTHS = frozenset({8, 12, 13, 14})
PRODUCT_URL_MAX_CHARS = 2048
PRODUCT_FIELD_MAX_CHARS = 300
PRODUCT_FIELDS = ("brand", "title", "variant_title")
# The one query parameter a product URL keeps: a storefront's own variant selector (`?variant=<id>`).
URL_VARIANT_PARAM = "variant"
# How many rows one URL prefilter may return. A prefilter that returns this many may have left out an
# exact match, so it never resolves (see `decide`).
URL_PREFILTER_CAP = 50
# Two distinct listings already make a GTIN ambiguous; the third is read for the log line only.
GTIN_LOOKUP_LIMIT = 3
LOOKUP_TIMEOUT_SECONDS = 1.5

BY_VALUES = ("product_id", "product_group_id", "gtin", "product_url", "product", "none")
STATUS_VALUES = ("resolved", "ambiguous", "unresolved")
REFUSAL_REASONS = ("gtin_invalid", "product_url_invalid", "product_invalid")
# The refusals by name a caller gets for a bad input; none of them carries `subject_resolution`.
NAMED_REFUSAL_REASONS = frozenset({"market_invalid", "market_not_priced", *REFUSAL_REASONS})

_ASCII_DIGITS = re.compile(r"[0-9]+")
_HOST_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HOST = re.compile(rf"{_HOST_LABEL}(?:\.{_HOST_LABEL})+")
_DEFAULT_PORTS = {"http": 80, "https": 443}


def partner_input_enabled(env: Optional[Mapping[str, str]] = None) -> bool:
    """OFFERS_RESOLVE_PARTNER_INPUT=on, read per call. Anything else (absent, off, a typo) is off."""
    source = os.environ if env is None else env
    return str(source.get(PARTNER_INPUT_ENV) or "").strip().lower() == "on"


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


def _has_control_or_space(text: str) -> bool:
    return any(ch.isspace() or unicodedata.category(ch).startswith("C") for ch in text)


def normalize_product_url(raw: Any) -> Optional[str]:
    """`raw` as the one form a partner's URL and a stored URL are compared in, or None when it is not
    an http(s) product URL we can read.

    scheme and host lower-case; a leading `www.` dropped; the scheme's default port dropped; the
    fragment dropped; every query parameter except `variant` dropped (a `variant` keeps its value and
    order); a trailing slash dropped. The path is otherwise kept as written (paths are
    case-sensitive). Refused: not a string, longer than 2048 characters, whitespace or a control
    character anywhere, another scheme, credentials, a port that is not a number, a host that is
    not a dotted DNS name (an IP literal included)."""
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
    path = parts.path.rstrip("/")
    kept = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k == URL_VARIANT_PARAM]
    query = f"?{urlencode(kept, quote_via=quote)}" if kept else ""
    return f"{scheme}://{host}{port_part}{path}{query}"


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
            "`product_url` must be an http(s) URL of a product page, at most 2048 characters; "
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


def read_partner_input(
    *, gtin: Any = None, product_url: Any = None, product: Optional[Mapping[str, Any]] = None
) -> PartnerInput:
    """The partner's inputs, or PartnerInputRefused naming the first malformed one (gtin, then
    product_url, then product). Absent, null and blank values name nothing."""
    gtin14: Optional[str] = None
    gtin_as_sent: Optional[str] = None
    if not _unnamed(gtin):
        gtin14 = gtin14_or_none(gtin)
        if gtin14 is None:
            raise PartnerInputRefused("gtin_invalid")
        gtin_as_sent = str(gtin).strip()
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


# ── the lookups (exact matches in our own stored data; nothing is fetched) ─────────────────────


@dataclass(frozen=True)
class SubjectOutcome:
    status: str
    product_id: Optional[str] = None
    candidates: int = 0


def decide(identities: Mapping[str, Optional[str]], *, overflow: bool = False) -> SubjectOutcome:
    """identities: one key per distinct stored product that matched exactly -> the id it is named by
    (None when it has none we can serve it under).

    One product named by an id -> resolved to it. Two or more -> ambiguous: no offers, never a pick.
    None, or one we cannot name -> unresolved. A prefilter that hit its cap may have hidden another
    exact match, so it never resolves: ambiguous when it found one, unresolved when it found none."""
    count = len(identities)
    if count >= 2 or (overflow and count >= 1):
        return SubjectOutcome("ambiguous", candidates=count)
    if count == 1:
        (product_id,) = identities.values()
        if product_id:
            return SubjectOutcome("resolved", product_id=product_id, candidates=1)
    return SubjectOutcome("unresolved", candidates=count)


def gtin_spellings_for(gtin14: str) -> List[str]:
    """Every digit string a writer may have stored for this GTIN-14 (intake identity's rule)."""
    from services.intake_identity import gtin_spellings

    return gtin_spellings(gtin14)


def gtin_lookup_sql(n_spellings: int, *, scoped: bool) -> str:
    """The live listings carrying one of `n_spellings` bound barcodes (:b0..), as the product's gtin
    or as a live SKU's barcode. Each arm is an IN-list on a partial btree (idx_catalog_products_gtin,
    idx_catalog_skus_barcode); UNION makes one row per listing."""
    if n_spellings < 1:
        raise ValueError("gtin_lookup_sql needs at least one spelling")
    ph = ", ".join(f":b{i}" for i in range(n_spellings))
    scope = " AND cp.merchant_id = :merchant_scope" if scoped else ""
    return f"""
        SELECT hit.product_key, hit.merchant_id, hit.pivota_signature_id
        FROM (
            SELECT cp.product_key, cp.merchant_id, cp.pivota_signature_id
            FROM catalog_products cp
            WHERE cp.gtin IN ({ph})
              AND cp.suppression_reason IS NULL{scope}
            UNION
            SELECT cp.product_key, cp.merchant_id, cp.pivota_signature_id
            FROM catalog_skus cs
            JOIN catalog_products cp ON cp.product_key = cs.product_key
            WHERE cs.barcode IN ({ph})
              AND cs.suppression_reason IS NULL
              AND cp.suppression_reason IS NULL{scope}
        ) hit
        ORDER BY hit.product_key
        LIMIT {GTIN_LOOKUP_LIMIT}
        """


def _row(row: Any) -> Dict[str, Any]:
    if isinstance(row, dict):
        return row
    try:
        return dict(row._mapping)  # type: ignore[attr-defined]
    except AttributeError:
        return dict(row)


async def _fetch_all(database: Any, sql: str, values: Dict[str, Any]) -> List[Dict[str, Any]]:
    rows = await asyncio.wait_for(database.fetch_all(sql, values), timeout=LOOKUP_TIMEOUT_SECONDS)
    return [_row(r) for r in rows or []]


async def lookup_gtin(database: Any, gtin14: str, *, merchant_scope: Optional[str]) -> SubjectOutcome:
    spellings = gtin_spellings_for(gtin14)
    values: Dict[str, Any] = {f"b{i}": s for i, s in enumerate(spellings)}
    if merchant_scope:
        values["merchant_scope"] = merchant_scope
    rows = await _fetch_all(database, gtin_lookup_sql(len(spellings), scoped=bool(merchant_scope)), values)
    identities: Dict[str, Optional[str]] = {}
    for row in rows:
        key = str(row.get("product_key") or "").strip()
        if key:
            identities[f"cp:{key}"] = str(row.get("pivota_signature_id") or "").strip() or None
    return decide(identities)


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def url_prefilter_pattern(normalized: str) -> str:
    """The LIKE prefilter for a normalised URL: its host and path, lower-cased, anywhere in the stored
    URL (so `www.`, a trailing slash, a query or a fragment on the stored side do not hide it). It
    only narrows the rows read; equality after normalisation decides."""
    rest = normalized.split("://", 1)[1]
    host_path = rest.split("?", 1)[0]
    return f"%{_escape_like(host_path.lower())}%"


SEED_URL_PREFILTER_SQL = f"""
    SELECT id, external_product_id, canonical_url, destination_url
    FROM external_product_seeds
    WHERE status = 'active'
      AND (LOWER(canonical_url) LIKE :url_like ESCAPE '\\'
           OR LOWER(destination_url) LIKE :url_like ESCAPE '\\')
    ORDER BY id
    LIMIT {URL_PREFILTER_CAP}
    """

SEED_MIRROR_SQL = """
    SELECT source_ref, source_product_id, product_key, merchant_id, pivota_signature_id
    FROM catalog_products
    WHERE (source_ref = ANY(:seed_ids) OR source_product_id = ANY(:external_ids))
      AND suppression_reason IS NULL
    ORDER BY product_key
    """


def catalog_url_prefilter_sql(*, scoped: bool) -> str:
    scope = " AND merchant_id = :merchant_scope" if scoped else ""
    return f"""
        SELECT product_key, merchant_id, pivota_signature_id, canonical_url
        FROM catalog_products
        WHERE suppression_reason IS NULL
          AND LOWER(canonical_url) LIKE :url_like ESCAPE '\\'{scope}
        ORDER BY product_key
        LIMIT {URL_PREFILTER_CAP}
        """


async def lookup_product_url(database: Any, normalized: str, *, merchant_scope: Optional[str]) -> SubjectOutcome:
    like = url_prefilter_pattern(normalized)
    identities: Dict[str, Optional[str]] = {}
    overflow = False

    catalog_values: Dict[str, Any] = {"url_like": like}
    if merchant_scope:
        catalog_values["merchant_scope"] = merchant_scope
    catalog_rows = await _fetch_all(database, catalog_url_prefilter_sql(scoped=bool(merchant_scope)), catalog_values)
    overflow = overflow or len(catalog_rows) >= URL_PREFILTER_CAP
    for row in catalog_rows:
        if normalize_product_url(row.get("canonical_url")) != normalized:
            continue
        key = str(row.get("product_key") or "").strip()
        if key:
            identities[f"cp:{key}"] = str(row.get("pivota_signature_id") or "").strip() or None

    seed_rows = await _fetch_all(database, SEED_URL_PREFILTER_SQL, {"url_like": like})
    overflow = overflow or len(seed_rows) >= URL_PREFILTER_CAP
    seeds = [
        r for r in seed_rows
        if normalized in (normalize_product_url(r.get("canonical_url")), normalize_product_url(r.get("destination_url")))
    ]
    if seeds:
        seed_ids = [str(s.get("id") or "").strip() for s in seeds]
        external_ids = [str(s.get("external_product_id") or "").strip() for s in seeds]
        mirrors = await _fetch_all(
            database,
            SEED_MIRROR_SQL,
            {
                # An empty list binds as an untyped array; "" is never an id (see offers.resolve's sig arm).
                "seed_ids": [i for i in seed_ids if i] or [""],
                "external_ids": [i for i in external_ids if i] or [""],
            },
        )
        for seed_id, external_id in zip(seed_ids, external_ids):
            mirrored = [
                m for m in mirrors
                if (seed_id and str(m.get("source_ref") or "").strip() == seed_id)
                or (external_id and str(m.get("source_product_id") or "").strip() == external_id)
            ]
            if merchant_scope:
                mirrored = [m for m in mirrored if str(m.get("merchant_id") or "").strip() == merchant_scope]
            for m in mirrored:
                key = str(m.get("product_key") or "").strip()
                if key:
                    identities[f"cp:{key}"] = str(m.get("pivota_signature_id") or "").strip() or None
            # A seed with no mirror row is its own product; under a merchant scope it names no seller
            # we can check, so it does not count.
            if not mirrored and not merchant_scope and seed_id:
                identities[f"seed:{seed_id}"] = external_id or None
    return decide(identities, overflow=overflow)


async def resolve_subject(database: Any, partner: PartnerInput, *, merchant_scope: Optional[str]) -> SubjectOutcome:
    """The stored product `partner` names. A `product` description is never resolved by text here."""
    try:
        if partner.by == "gtin" and partner.gtin14:
            return await lookup_gtin(database, partner.gtin14, merchant_scope=merchant_scope)
        if partner.by == "product_url" and partner.product_url:
            return await lookup_product_url(database, partner.product_url, merchant_scope=merchant_scope)
    except Exception as e:  # noqa: BLE001 -- a lookup we could not finish resolves nothing
        logger.warning("offers.resolve.partner_input.lookup_failed by=%s error_type=%s", partner.by, type(e).__name__)
    return SubjectOutcome("unresolved")


# ── the answer ─────────────────────────────────────────────────────────────────────────────────


def is_named_refusal(response: Any) -> bool:
    if not isinstance(response, dict) or response.get("status") != "error":
        return False
    error = response.get("error")
    return isinstance(error, dict) and error.get("reason") in NAMED_REFUSAL_REASONS


def with_subject_resolution(
    response: Any, *, by: str, status: str, anchor: Optional[Dict[str, Any]] = None
) -> Any:
    """`response` with `subject_resolution` (and, when not resolved, `partner_anchor`). A refusal by
    name is returned as it is."""
    if not isinstance(response, dict) or is_named_refusal(response):
        return response
    out = dict(response)
    out["subject_resolution"] = {"by": by, "status": status}
    if status != "resolved":
        out["partner_anchor"] = dict(anchor or {})
    return out


def not_resolved_response(partner: PartnerInput, status: str, *, merchant_scope: Optional[str]) -> Dict[str, Any]:
    """The answer for a partner input that names no single stored product: no offers, and why."""
    reason = "subject_ambiguous" if status == "ambiguous" else "subject_unresolved"
    requested_target = {"merchant_id": merchant_scope} if merchant_scope else {}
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
            "sources": [],
        },
        "subject_resolution": {"by": partner.by, "status": status},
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
    "NAMED_REFUSAL_REASONS",
    "PARTNER_INPUT_ENV",
    "PartnerInput",
    "PartnerInputRefused",
    "STATUS_VALUES",
    "SubjectOutcome",
    "decide",
    "gs1_check_digit_ok",
    "gtin14_or_none",
    "gtin_lookup_sql",
    "is_named_refusal",
    "lookup_gtin",
    "lookup_product_url",
    "named_product",
    "normalize_product_url",
    "not_resolved_response",
    "partner_input_enabled",
    "product_fields_of",
    "read_partner_input",
    "resolve_subject",
    "url_prefilter_pattern",
    "with_subject_resolution",
]
