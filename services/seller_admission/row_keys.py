"""The key of a STORED row, for the exclusion mark (ADR-033 S6 "Exclusion, in stored state"; phase 1 P3).

A row of external_product_seeds, catalog_offers or catalog_products is marked with the id of the live `excluded`
record that covers it. Which record covers it is `seller_exclusion_for_row(domain, brand, market, merchant_id)`
(migration 303); this module says what each table hands it. Migration 307 holds the database copy of every
function here (the trigger and the back-mark job call those); this copy serves the SQLite suite, the dry run's
counts (services.seller_admission.exclusions) and the back-mark's SQLite arm. The two are held together by
tests/test_seller_admission_m2_postgres.py, which runs ROW_KEY_CASES through both.

  the domain    the first of the row's address columns whose registrable domain (domain.seller_registrable_domain,
                which takes a host or a URL: scheme, user info, port, path, a trailing dot and one leading 'www.'
                removed) exists and is not an affiliate network's tracking host (AFFILIATE_HOSTS):
                  seeds     domain, canonical_url, destination_url
                  offers    source_domain, offer_payload's string `destination_url`
                  products  source_domain
                A row with none is looked up by its merchant id (seeds: seller_ref, the seller-of-record).
  the brand     seeds     the first non-empty STRING among SEED_BRAND_PATHS of seed_data: the order the backend
                          serves a seed product's brand in (routes/agent_api._build_external_seed_product);
                offers    the brand of the offer's catalog_products row (product_key);
                products  brand.
  the market    seeds     the market the row's own currency prices (services.seed_serving.seed_row_market, whose
                          SQL is frozen into migration 307 and pinned) -- NEVER the `market` column, which is a
                          storage partition (tests/test_seed_partition_is_not_a_market.py);
                offers    region_pricing.market_for_pricing_currency(currency) -- never catalog_offers.market,
                          a DEFAULT 'US';
                products  none: every phase-1 exclusion carries the wildcard market (Amendment 3 item 1).

KNOWN LIMITS (controller, 2026-11-29: kept as they are):
  * an offer with neither a source_domain nor a payload address never falls back to its product's
    source_domain: it is looked up by its merchant id, and a record the admin route writes covers none;
  * a seed's brand is the backend serving order only (SEED_BRAND_PATHS). The gateway also reads seed_data's
    `brand_name` and `merchant_display_name` in places; those are not read here, so a seed whose only brand
    field is one of them has no brand key and matches only a wildcard-brand record. A snapshot stored as a JSON
    string is not parsed (serving parses it).

AFFILIATE HOSTS. A tracking link's host is the network's, not the seller's: the repo's one list of them is
services.outbound_warm_handoff.AFFILIATE_HOST_SUFFIXES (the redirector networks a warm hand-off never touches).
Each entry is its own registrable domain (a test holds that), so "the row's registrable domain is in the list"
is the same as the list's suffix match.
"""

from __future__ import annotations

import json
from typing import Any, FrozenSet, Iterable, Mapping, Optional, Sequence, Tuple

from services.outbound_warm_handoff import AFFILIATE_HOST_SUFFIXES
from services.region_pricing import REGION_PRICING_CURRENCY, market_for_pricing_currency
from services.seller_admission.brand_key import WILDCARD_BRAND, seller_brand_key
from services.seller_admission.domain import seller_registrable_domain

#: The tracking hosts whose registrable domain is never a seller's (spelled in migration 307 between markers).
AFFILIATE_HOSTS: FrozenSet[str] = frozenset(AFFILIATE_HOST_SUFFIXES)

#: seed_data paths a seed's brand is read from, in order (spelled in migration 307 between markers).
SEED_BRAND_PATHS: Tuple[Tuple[str, ...], ...] = (
    ("brand",),
    ("snapshot", "brand"),
    ("vendor",),
    ("snapshot", "vendor"),
    ("manufacturer",),
    ("snapshot", "manufacturer"),
)

#: The address columns each table's domain is read from, in order (the offer's second is its payload URL).
SEED_DOMAIN_COLUMNS = ("domain", "canonical_url", "destination_url")


def _json(value: Any) -> Any:
    if isinstance(value, (str, bytes)):
        try:
            return json.loads(value)
        except (TypeError, ValueError):
            return None
    return value


def row_domain_key(candidates: Iterable[Any]) -> Optional[str]:
    """seller_exclusion_domain_key: the first candidate with a registrable domain that is not an affiliate host."""
    for value in candidates:
        if not isinstance(value, str):
            continue
        key = seller_registrable_domain(value)
        if key is not None and key not in AFFILIATE_HOSTS:
            return key
    return None


def seed_brand_values(seed_data: Any) -> Tuple[Optional[str], ...]:
    """Each SEED_BRAND_PATHS value of seed_data when it is a string (else None), as migration 307 reads them."""
    data = _json(seed_data)
    out = []
    for path in SEED_BRAND_PATHS:
        node = data
        for part in path:
            node = node.get(part) if isinstance(node, dict) else None
        out.append(node if isinstance(node, str) else None)
    return tuple(out)


def first_brand(values: Iterable[Optional[str]]) -> Optional[str]:
    for value in values:
        if isinstance(value, str) and value != "":
            return value
    return None


def seed_row_brand(seed_data: Any) -> Optional[str]:
    """seller_exclusion_seed_brand: the first non-empty string among SEED_BRAND_PATHS."""
    return first_brand(seed_brand_values(seed_data))


def offer_payload_url(offer_payload: Any) -> Optional[str]:
    """seller_exclusion_offer_payload_url: offer_payload's `destination_url` when it is a string."""
    data = _json(offer_payload)
    value = data.get("destination_url") if isinstance(data, dict) else None
    return value if isinstance(value, str) else None


def seed_row_domain_key(domain: Any, canonical_url: Any, destination_url: Any) -> Optional[str]:
    return row_domain_key((domain, canonical_url, destination_url))


def offer_row_domain_key(source_domain: Any, offer_payload: Any) -> Optional[str]:
    return row_domain_key((source_domain, offer_payload_url(offer_payload)))


def product_row_domain_key(source_domain: Any) -> Optional[str]:
    return row_domain_key((source_domain,))


def seed_row_market(price_currency: Any, seed_data: Any) -> Optional[str]:
    """seller_exclusion_seed_market: services.seed_serving.seed_row_market over the row's currency columns."""
    from services.seed_serving import seed_row_market as _seed_row_market

    return _seed_row_market({"price_currency": price_currency, "seed_data": _json(seed_data)})


def offer_row_market(currency: Any) -> Optional[str]:
    """seller_exclusion_offer_market: the one market `currency` prices (region_pricing), or None."""
    return market_for_pricing_currency(currency if isinstance(currency, str) else None)


def offer_market_sql(currency_expr: str) -> str:
    """market_for_pricing_currency in SQL over a currency expression: one WHEN per currency exactly one market
    prices (so EUR is NULL), from REGION_PRICING_CURRENCY. Migration 307 holds this text frozen (and pinned)."""
    currencies = dict.fromkeys(REGION_PRICING_CURRENCY.values())
    whens = " ".join(
        f"WHEN '{currency}' THEN '{market_for_pricing_currency(currency)}'"
        for currency in currencies
        if market_for_pricing_currency(currency) is not None
    )
    return f"(CASE nullif(upper(trim({currency_expr})), '') {whens} ELSE NULL END)"


# ── the lookup, for SQLite (migration 303's seller_exclusion_for_row on Postgres) ─────────────────────────────


def _merchant_ids(value: Any) -> Tuple[str, ...]:
    if isinstance(value, (list, tuple)):
        return tuple(str(v) for v in value)
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("["):
            parsed = _json(text)
            return tuple(str(v) for v in parsed) if isinstance(parsed, list) else ()
        text = text.strip("{}")
        return tuple(part.strip().strip('"') for part in text.split(",") if part.strip())
    return ()


def exclusion_for_row(
    records: Sequence[Mapping[str, Any]],
    domain: Any,
    brand: Any,
    market: Any,
    merchant_id: Any,
) -> Optional[int]:
    """seller_exclusion_for_row over `records` (live `excluded` rows of seller_admissions): the lowest id whose
    domain (else covered merchant id), brand key and market cover the row, or None."""
    registrable = seller_registrable_domain(domain) if isinstance(domain, str) else None
    brand_key = (seller_brand_key(brand) if isinstance(brand, str) else None) or WILDCARD_BRAND
    market_key = market.strip().upper() if isinstance(market, str) else "*"
    best: Optional[int] = None
    for record in records:
        if record.get("tier", "excluded") != "excluded" or record.get("withdrawn_at") is not None:
            continue
        if registrable is not None:
            if record["selling_domain"] != registrable:
                continue
        elif merchant_id is None or str(merchant_id) not in _merchant_ids(record.get("covered_merchant_ids")):
            continue
        if record["brand_key"] not in (brand_key, WILDCARD_BRAND):
            continue
        if record["market"] not in (market_key, "*"):
            continue
        record_id = int(record["id"])
        best = record_id if best is None else min(best, record_id)
    return best


def _blank_to_none(value: Any) -> Any:
    return value.strip() or None if isinstance(value, str) else value


def seed_exclusion(records: Sequence[Mapping[str, Any]], row: Mapping[str, Any]) -> Optional[int]:
    """seller_exclusion_for_seed over a seed row's columns."""
    return exclusion_for_row(
        records,
        seed_row_domain_key(row.get("domain"), row.get("canonical_url"), row.get("destination_url")),
        seed_row_brand(row.get("seed_data")),
        seed_row_market(row.get("price_currency"), row.get("seed_data")),
        _blank_to_none(row.get("seller_ref")),
    )


def offer_exclusion(records: Sequence[Mapping[str, Any]], row: Mapping[str, Any], product_brand: Any) -> Optional[int]:
    """seller_exclusion_for_offer over an offer row's columns and its product's brand."""
    return exclusion_for_row(
        records,
        offer_row_domain_key(row.get("source_domain"), row.get("offer_payload")),
        product_brand,
        offer_row_market(row.get("currency")),
        row.get("merchant_id"),
    )


def product_exclusion(records: Sequence[Mapping[str, Any]], row: Mapping[str, Any]) -> Optional[int]:
    """seller_exclusion_for_product over a catalog product row's columns."""
    return exclusion_for_row(
        records, product_row_domain_key(row.get("source_domain")), row.get("brand"), None, row.get("merchant_id"),
    )
