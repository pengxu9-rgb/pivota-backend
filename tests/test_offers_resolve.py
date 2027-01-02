import asyncio
import json
import logging
import re
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient


from main import app

# A SEED ONLY SERVES IF ITS DESTINATION HAS ACTUALLY BEEN VERIFIED.
#
# `should_block_external_referral_runtime` used to infer freshness from `updated_at` — a column
# any writer bumps — and its staleness check was guarded on "if we have a timestamp at all", so
# a row nobody had ever fetched passed. `destination_checked_at` is written only by a fetch that
# reached the origin (services/external_seed_destination_liveness), and NULL now blocks.
#
# Spread into every seed fixture below so these tests exercise the OFFER lane rather than the
# readiness gate — which has its own suite in tests/test_external_referral_readiness.py.
_VERIFIED_DESTINATION = {
    "destination_checked_at": datetime.now(timezone.utc).isoformat(),
    "destination_http_status": 200,
    "destination_verdict": "live",
    "destination_failure_streak": 0,
}

# ...AND ITS CONTENT HAS ACTUALLY BEEN READ. A SECOND, INDEPENDENT FACT.
#
# The sweep proves the LINK resolves without ever reading a price; a content refresh reads the
# price without proving the link still resolves. `stale_snapshot` asks the first question and
# `destination_stale` the second, and a seed needs both before it may serve. Collapsing them
# onto one column is what would have let ~11.3k rows with a 99-day-old price start serving the
# day the first destination sweep completed.
_VERIFIED_CONTENT = {"extracted_at": datetime.now(timezone.utc).isoformat()}


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


# Parametrized over the surface because the two cases used to behave differently: an explicit
# commerce_surface flipped strict mode, and strict mode silently disabled the external lane
# entirely. External offers are first-class on every surface now (founder directive 2026-08-26) —
# the agent/MCP door pins commerce_surface=agent_api on every get_offers call, so the explicit
# row is exactly the door that served zero offers in prod on a 100%-external corpus.
@pytest.mark.parametrize("commerce_surface", [None, "agent_api"])
def test_offers_resolve_prefers_external_outbound(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, commerce_surface
) -> None:
    import routes.agent_shop_gateway as gateway

    async def fake_fetch_all(query: str, values=None):
        q = str(query)
        if "FROM external_product_seeds" in q:
            return [
                {
                    "id": "eps_1",
                    "external_product_id": "ext_1",
                    "market": "US",
                    "tool": "*",
                    "destination_url": "https://fentybeauty.com/products/gloss-bomb",
                    "canonical_url": "https://fentybeauty.com/products/gloss-bomb",
                    "domain": "fentybeauty.com",
                    "title": "Gloss Bomb",
                    "price_amount": 19.0,
                    "price_currency": "USD",
                    "availability": "in_stock",
                    "utm_template": None,
                    "seed_data": {
                        "snapshot": dict(_VERIFIED_CONTENT),
                        "brand": "Fenty Beauty",
                        "variants": [
                            {
                                "variant_id": "SKU_FENTY_001",
                                "title": "Gloss Bomb 9ml",
                                "price_amount": 19.0,
                                "price_currency": "USD",
                                "availability": "in_stock",
                            }
                        ],
                    },
                    "status": "active",
                    **_VERIFIED_DESTINATION,
                }
            ]
        if "FROM products_cache" in q:
            # Internal exists but should not be used when external has high confidence.
            return [
                {
                    "merchant_id": "merch_1",
                    "product_data": {
                        "id": "prod_internal_1",
                        "title": "Internal Product",
                        "currency": "USD",
                        "price": 20.0,
                        "inventory_quantity": 10,
                        "variants": [{"id": "SKU_FENTY_001", "price": 20.0, "inventory_quantity": 10}],
                    },
                }
            ]
        return []

    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(gateway, "_make_external_redirect_url", AsyncMock(return_value="https://example.com/r?token=test"))

    res = client.post(
        "/agent/shop/v1/invoke",
        json={
            "operation": "offers.resolve",
            "payload": {
                "product": {"sku_id": "SKU_FENTY_001"},
                "limit": 10,
                "market": "US",
                "tool": "*",
                **({"commerce_surface": commerce_surface} if commerce_surface else {}),
            },
            "metadata": {"source": "creator-agent-ui"},
        },
    )
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "success"
    offers = body.get("offers") or []
    assert offers, "should return at least one offer"
    assert any(offer.get("purchase_route") == "affiliate_outbound" for offer in offers)
    external_offer = next(offer for offer in offers if offer.get("purchase_route") == "affiliate_outbound")
    assert external_offer["affiliate_url"].startswith("https://example.com/r?token=")
    assert external_offer["seller"].lower().find("fenty") >= 0


def test_offers_resolve_falls_back_to_internal_checkout(monkeypatch: pytest.MonkeyPatch, client: TestClient) -> None:
    import routes.agent_shop_gateway as gateway

    async def fake_fetch_all(query: str, values=None):
        q = str(query)
        if "FROM external_product_seeds" in q:
            return []
        if "FROM products_cache" in q:
            return [
                {
                    "merchant_id": "merch_2",
                    "product_data": {
                        "id": "prod_internal_2",
                        "title": "Internal Product 2",
                        "currency": "USD",
                        "price": 55.0,
                        "inventory_quantity": 3,
                        "variants": [{"id": "SKU_INT_002", "price": 55.0, "inventory_quantity": 3}],
                        "merchant_name": "Internal Store",
                    },
                }
            ]
        return []

    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)

    res = client.post(
        "/agent/shop/v1/invoke",
        json={
            "operation": "offers.resolve",
            "payload": {"product": {"product_id": "prod_internal_2"}, "limit": 10},
            "metadata": {"source": "creator-agent-ui"},
        },
    )
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "success"
    offers = body.get("offers") or []
    assert offers, "should return at least one offer"
    assert offers[0]["purchase_route"] == "internal_checkout"
    assert offers[0]["affiliate_url"] is None
    assert isinstance(offers[0]["internal_checkout_items"], list)


def test_offers_resolve_recovers_attached_seed_after_broad_seed_timeout(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    import routes.agent_shop_gateway as gateway

    async def fake_fetch_all(query: str, values=None):
        q = str(query)
        if "FROM external_product_seeds" in q and "attached_product_key IS NOT NULL" in q:
            return [
                {
                    "id": "eps_attached_1",
                    "external_product_id": "ext_attached_1",
                    "market": "EU-DE",
                    "tool": "*",
                    "destination_url": "https://merchant.example/products/prod-internal-1",
                    "canonical_url": "https://merchant.example/products/prod-internal-1",
                    "domain": "merchant.example",
                    "title": "Attached Offer",
                    "price_amount": 29.0,
                    "price_currency": "EUR",
                    "availability": "in_stock",
                    "utm_template": None,
                    "attached_product_key": "merch_2|shopify|prod_internal_1",
                    "attached_variant_id": "SKU_INT_002",
                    "seed_data": {
                        "snapshot": dict(_VERIFIED_CONTENT),
                        "brand": "Merchant Example",
                        "variants": [
                            {
                                "variant_id": "SKU_INT_002",
                                "title": "Attached Variant",
                                "price_amount": 29.0,
                                "price_currency": "EUR",
                                "availability": "in_stock",
                            }
                        ],
                    },
                    "status": "active",
                    **_VERIFIED_DESTINATION,
                }
            ]
        if "FROM external_product_seeds" in q:
            raise asyncio.TimeoutError()
        if "FROM products_cache" in q:
            return [
                {
                    "merchant_id": "merch_2",
                    "platform": "shopify",
                    "platform_product_id": "prod_internal_1",
                    "product_data": {
                        "id": "prod_internal_1",
                        "title": "Internal Product 1",
                        "currency": "EUR",
                        "price": 29.0,
                        "inventory_quantity": 3,
                        "variants": [{"id": "SKU_INT_002", "price": 29.0, "inventory_quantity": 3}],
                        "merchant_name": "Internal Store",
                    },
                }
            ]
        return []

    async def fake_gate(*args, **kwargs):
        return False, type("GateStatus", (), {"blocker_anomaly_types": []})()

    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(gateway, "should_block_external_referral_runtime", fake_gate)
    monkeypatch.setattr(gateway, "_make_external_redirect_url", AsyncMock(return_value="https://example.com/r?token=attached"))

    res = client.post(
        "/agent/shop/v1/invoke",
        json={
            "operation": "offers.resolve",
            "payload": {"product": {"product_id": "prod_internal_1"}, "limit": 10, "market": "FR", "tool": "*"},
            "metadata": {"source": "creator-agent-ui"},
        },
    )
    assert res.status_code == 200
    body = res.json()
    offers = body.get("offers") or []
    assert len(offers) >= 2
    assert offers[0]["purchase_route"] == "internal_checkout"
    assert any(offer.get("purchase_route") == "affiliate_outbound" for offer in offers)
    metadata = body.get("metadata") or {}
    assert metadata.get("has_external") is True
    assert any(
        str(source.get("source")) in {"external_product_seeds_attached_retry", "external_product_seeds"}
        and str(source.get("status")) == "ok"
        for source in (metadata.get("sources") or [])
    )


def test_offers_resolve_prefetches_attached_seed_before_broad_seed_query(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    import routes.agent_shop_gateway as gateway

    async def fake_fetch_all(query: str, values=None):
        q = str(query)
        if "FROM external_product_seeds" in q and "attached_product_key IS NOT NULL" in q:
            return [
                {
                    "id": "eps_prefetch_1",
                    "external_product_id": "ext_prefetch_1",
                    "market": "EU-DE",
                    "tool": "*",
                    "destination_url": "https://merchant.example/products/prod-internal-prefetch",
                    "canonical_url": "https://merchant.example/products/prod-internal-prefetch",
                    "domain": "merchant.example",
                    "title": "Prefetch Offer",
                    "price_amount": 31.0,
                    "price_currency": "EUR",
                    "availability": "in_stock",
                    "utm_template": None,
                    "attached_product_key": "merch_9|shopify|prod_internal_prefetch",
                    "attached_variant_id": "SKU_PREFETCH_1",
                    "seed_data": {
                        "snapshot": dict(_VERIFIED_CONTENT),
                        "brand": "Merchant Example",
                        "variants": [
                            {
                                "variant_id": "SKU_PREFETCH_1",
                                "title": "Attached Variant",
                                "price_amount": 31.0,
                                "price_currency": "EUR",
                                "availability": "in_stock",
                            }
                        ],
                    },
                    "status": "active",
                    **_VERIFIED_DESTINATION,
                }
            ]
        # The catalog-offers arm names external_product_seeds too (the seed-currency rule), and is
        # no seed query.
        if "FROM external_product_seeds" in q and "JOIN catalog_offers" not in q:
            raise AssertionError("broad external seed query should be skipped when attached prefetch succeeds")
        if "FROM products_cache" in q:
            return [
                {
                    "merchant_id": "merch_9",
                    "platform": "shopify",
                    "platform_product_id": "prod_internal_prefetch",
                    "product_data": {
                        "id": "prod_internal_prefetch",
                        "title": "Internal Product Prefetch",
                        "currency": "EUR",
                        "price": 31.0,
                        "inventory_quantity": 5,
                        "variants": [{"id": "SKU_PREFETCH_1", "price": 31.0, "inventory_quantity": 5}],
                        "merchant_name": "Internal Store",
                    },
                }
            ]
        return []

    async def fake_gate(*args, **kwargs):
        return False, type("GateStatus", (), {"blocker_anomaly_types": []})()

    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(gateway, "should_block_external_referral_runtime", fake_gate)
    monkeypatch.setattr(gateway, "_make_external_redirect_url", AsyncMock(return_value="https://example.com/r?token=prefetch"))

    res = client.post(
        "/agent/shop/v1/invoke",
        json={
            "operation": "offers.resolve",
            "payload": {"product": {"product_id": "prod_internal_prefetch"}, "limit": 10, "market": "FR", "tool": "*"},
            "metadata": {"source": "creator-agent-ui"},
        },
    )
    assert res.status_code == 200
    body = res.json()
    offers = body.get("offers") or []
    assert len(offers) >= 2
    assert any(offer.get("purchase_route") == "affiliate_outbound" for offer in offers)
    metadata = body.get("metadata") or {}
    assert metadata.get("failure_breakdown") in ({}, None)
    assert any(
        str(source.get("source")) == "external_product_seeds"
        and str(source.get("status")) == "ok"
        and str(source.get("query")) == "external_seed_by_canonical_attached_prefetch"
        for source in (metadata.get("sources") or [])
    )


# The agent_api row pins the identity-retry lane specifically under an explicit surface: the
# retry used to be conjunct-gated on `allow_external_fallback`, so a strict caller lost it even
# after the primary external lane was made unconditional.
@pytest.mark.parametrize("commerce_surface", [None, "agent_api"])
def test_offers_resolve_recovers_external_seed_by_internal_identity_after_store_rebind(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, commerce_surface
) -> None:
    import routes.agent_shop_gateway as gateway

    async def fake_fetch_all(query: str, values=None):
        q = str(query)
        if "FROM external_product_seeds" in q and ":identity_title_0" in q:
            assert values["identity_title_0"] == "%kravebeauty great barrier relief%"
            assert values["identity_title_1"] == "%great barrier relief%"
            return [
                {
                    "id": "eps_krave_gbr",
                    "external_product_id": "ext_krave_gbr",
                    "market": "US",
                    "tool": "*",
                    "destination_url": "https://kravebeauty.com/products/great-barrier-relief",
                    "canonical_url": "https://kravebeauty.com/products/great-barrier-relief",
                    "domain": "kravebeauty.com",
                    "title": "Great Barrier Relief",
                    "price_amount": 32.0,
                    "price_currency": "USD",
                    "availability": "in_stock",
                    "utm_template": None,
                    "attached_product_key": "old_merch|shopify|old_product",
                    "attached_variant_id": "old_variant",
                    "seed_data": {
                        "snapshot": dict(_VERIFIED_CONTENT),
                        "brand": "KraveBeauty",
                        "variants": [
                            {
                                "variant_id": "external_standard",
                                "title": "Standard - 45 mL",
                                "price_amount": 32.0,
                                "price_currency": "USD",
                                "availability": "in_stock",
                            }
                        ],
                    },
                    "status": "active",
                    **_VERIFIED_DESTINATION,
                }
            ]
        if "FROM external_product_seeds" in q:
            raise asyncio.TimeoutError()
        if "FROM products_cache" in q:
            return [
                {
                    "merchant_id": "merch_new",
                    "platform": "shopify",
                    "platform_product_id": "prod_new_gbr",
                    "product_data": {
                        "id": "prod_new_gbr",
                        "title": "KraveBeauty Great Barrier Relief",
                        "brand": "KraveBeauty",
                        "currency": "USD",
                        "price": 28.0,
                        "inventory_quantity": 10,
                        "variants": [{"id": "variant_new_standard", "price": 28.0, "inventory_quantity": 10}],
                        "merchant_name": "KraveBeauty",
                    },
                }
            ]
        return []

    async def fake_gate(*args, **kwargs):
        return False, type("GateStatus", (), {"blocker_anomaly_types": []})()

    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(gateway, "should_block_external_referral_runtime", fake_gate)
    monkeypatch.setattr(gateway, "_make_external_redirect_url", AsyncMock(return_value="https://example.com/r?token=identity"))

    res = client.post(
        "/agent/shop/v1/invoke",
        json={
            "operation": "offers.resolve",
            "payload": {
                "product": {"product_id": "prod_new_gbr"},
                "limit": 10,
                "market": "US",
                "tool": "*",
                **({"commerce_surface": commerce_surface} if commerce_surface else {}),
            },
            "metadata": {"source": "creator-agent-ui"},
        },
    )
    assert res.status_code == 200
    body = res.json()
    offers = body.get("offers") or []
    assert len(offers) >= 2
    assert offers[0]["purchase_route"] == "internal_checkout"
    external = next(offer for offer in offers if offer.get("purchase_route") == "affiliate_outbound")
    assert external["source"]["external_product_id"] == "ext_krave_gbr"
    metadata = body.get("metadata") or {}
    assert metadata.get("has_external") is True
    assert any(
        str(source.get("source")) == "external_product_seeds_identity_retry"
        and str(source.get("status")) == "ok"
        and str(source.get("query")) == "external_seed_by_internal_identity"
        for source in (metadata.get("sources") or [])
    )
    # Mixed internal+external must never read "external_only": the internal offer
    # resolved (no variant was requested, so both surfaces report exact_match).
    assert body["resolution_mode"] == "exact_match"


def _identity_seed_row(seed_id: str, currency, domain: str) -> dict:
    return {
        "id": seed_id,
        "external_product_id": f"ext_{seed_id}",
        "market": "US",
        "tool": "*",
        "destination_url": f"https://{domain}/products/great-barrier-relief",
        "canonical_url": f"https://{domain}/products/great-barrier-relief",
        "domain": domain,
        "title": "Great Barrier Relief",
        "price_amount": 32.0,
        "price_currency": currency,
        "availability": "in_stock",
        "utm_template": None,
        "attached_product_key": None,
        "attached_variant_id": None,
        "seed_data": {
            "snapshot": dict(_VERIFIED_CONTENT),
            "brand": "KraveBeauty",
            "variants": [
                {"variant_id": "external_standard", "price_amount": 32.0,
                 "price_currency": currency, "availability": "in_stock"}
            ],
        },
        "status": "active",
        **_VERIFIED_DESTINATION,
    }


# The owner 2026-09-26: a fallback in the wrong currency is a wrong result. The identity retry finds a
# seed BY TITLE -- one the buyer never held -- so it is a fallback, and it serves only a seed
# priced in the buyer market's currency (the #2389 rule). The fake evaluates the currency
# conjunct the way Postgres would, so dropping it from the SQL serves the SGD / JPY / NULL rows.
@pytest.mark.parametrize(
    ("market", "served_currency"),
    [(None, "USD"), ("US", "USD"), ("us ", "USD"), ("SG", "SGD"), ("DE", None)],
)
def test_offers_resolve_identity_retry_serves_only_the_buyer_market_currency(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, market, served_currency
) -> None:
    import routes.agent_shop_gateway as gateway
    from services.external_seed_search import SEED_SERVING_CURRENCY_CLAUSE

    rows = [
        _identity_seed_row("eps_usd", "USD", "kravebeauty.com"),
        _identity_seed_row("eps_sgd", "SGD", "jsmbeauty.sg"),
        _identity_seed_row("eps_jpy", "JPY", "kravebeauty.jp"),
        _identity_seed_row("eps_null", None, "nullbeauty.com"),
        _identity_seed_row("eps_blank", " ", "blankbeauty.com"),
    ]
    identity_calls = []

    async def fake_fetch_all(query: str, values=None):
        q = str(query)
        if "FROM external_product_seeds" in q and "identity_title_0" in q:
            identity_calls.append(dict(values or {}))
            if SEED_SERVING_CURRENCY_CLAUSE.replace(":serving_currency", "") not in q:
                return rows
            wanted = values["serving_currency"]
            return [r for r in rows if str(r["price_currency"] or "").strip().upper() == wanted]
        if "FROM external_product_seeds" in q:
            raise asyncio.TimeoutError()
        if "FROM products_cache" in q:
            return [
                {
                    "merchant_id": "merch_new",
                    "platform": "shopify",
                    "platform_product_id": "prod_new_gbr",
                    "product_data": {
                        "id": "prod_new_gbr",
                        "title": "KraveBeauty Great Barrier Relief",
                        "brand": "KraveBeauty",
                        "currency": "USD",
                        "price": 28.0,
                        "inventory_quantity": 10,
                        "variants": [{"id": "variant_new_standard", "price": 28.0, "inventory_quantity": 10}],
                        "merchant_name": "KraveBeauty",
                    },
                }
            ]
        return []

    async def fake_gate(*args, **kwargs):
        return False, type("GateStatus", (), {"blocker_anomaly_types": []})()

    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(gateway, "should_block_external_referral_runtime", fake_gate)
    monkeypatch.setattr(gateway, "_make_external_redirect_url", AsyncMock(return_value="https://example.com/r?token=identity"))

    payload = {"product": {"product_id": "prod_new_gbr"}, "limit": 10, "tool": "*"}
    if market is not None:
        payload["market"] = market
    res = client.post(
        "/agent/shop/v1/invoke",
        json={"operation": "offers.resolve", "payload": payload, "metadata": {"source": "creator-agent-ui"}},
    )
    assert res.status_code == 200
    external = [o for o in (res.json().get("offers") or []) if o.get("purchase_route") == "affiliate_outbound"]
    served_seeds = sorted(o["source"]["external_product_id"] for o in external)
    if served_currency is None:
        # A market with no known currency: the retry never queries and serves no seed at all.
        assert identity_calls == []
        assert served_seeds == []
    else:
        assert [c["serving_currency"] for c in identity_calls] == [served_currency]
        assert served_seeds == [f"ext_eps_{served_currency.lower()}"]


# The owner 2026-09-27: "treat market-less offers.resolve callers as US too". The fuzzy ref (title / url /
# seed_data LIKE on the product id) is a fallback that can surface a seed the buyer never held, so it
# gets #2389's rule: no market = US = USD, SG = SGD, NULL/blank never, an unknown market gets no
# fuzzy seed and the query is not run. The fake evaluates the conjunct the way Postgres would.
@pytest.mark.parametrize(
    ("market", "served_currency"),
    [(None, "USD"), ("US", "USD"), ("SG", "SGD"), ("DE", None)],
)
def test_offers_resolve_fuzzy_ref_serves_only_the_buyer_market_currency(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, market, served_currency
) -> None:
    import routes.agent_shop_gateway as gateway
    from services.external_seed_search import SEED_SERVING_CURRENCY_CLAUSE

    rows = [
        _identity_seed_row("eps_usd", "USD", "kravebeauty.com"),
        _identity_seed_row("eps_sgd", "SGD", "jsmbeauty.sg"),
        _identity_seed_row("eps_jpy", "JPY", "kravebeauty.jp"),
        _identity_seed_row("eps_null", None, "nullbeauty.com"),
        _identity_seed_row("eps_blank", " ", "blankbeauty.com"),
    ]
    fuzzy_calls = []

    async def fake_fetch_all(query: str, values=None):
        q = str(query)
        if "FROM external_product_seeds" in q and "pid_like_0" in q:
            fuzzy_calls.append(dict(values or {}))
            if SEED_SERVING_CURRENCY_CLAUSE.replace(":serving_currency", "") not in q:
                return rows
            wanted = values["serving_currency"]
            return [r for r in rows if str(r["price_currency"] or "").strip().upper() == wanted]
        return []

    async def fake_gate(*args, **kwargs):
        return False, type("GateStatus", (), {"blocker_anomaly_types": []})()

    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(gateway, "should_block_external_referral_runtime", fake_gate)
    monkeypatch.setattr(gateway, "_make_external_redirect_url", AsyncMock(return_value="https://example.com/r?token=fuzzy"))

    payload = {"product": {"product_id": "great-barrier-relief"}, "limit": 10, "tool": "*"}
    if market is not None:
        payload["market"] = market
    res = client.post(
        "/agent/shop/v1/invoke",
        json={"operation": "offers.resolve", "payload": payload, "metadata": {"source": "creator-agent-ui"}},
    )
    assert res.status_code == 200
    external = [o for o in (res.json().get("offers") or []) if o.get("purchase_route") == "affiliate_outbound"]
    served_seeds = sorted(o["source"]["external_product_id"] for o in external)
    if served_currency is None:
        assert fuzzy_calls == []
        assert served_seeds == []
    else:
        assert [c["serving_currency"] for c in fuzzy_calls] == [served_currency]
        assert served_seeds == [f"ext_eps_{served_currency.lower()}"]


@pytest.mark.parametrize("commerce_surface", [None, "agent_api"])
def test_offers_resolve_external_only_product_serves_on_explicit_surface(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, commerce_surface
) -> None:
    """The prod symptom this contract exists for (2026-08-26): a product with NO internal
    offer at all — the whole external_seed corpus — asked for on the agent/MCP door, which
    pins commerce_surface=agent_api. With no internal match there is no canonical product and
    no internal identity, so neither retry lane can recover: the PRIMARY external lane must
    itself run under an explicit surface, or the caller gets zero offers for every seed row.

    Follow-up (same probe): serving the offer is not enough — the metadata has to say so.
    Only the internal lane wrote resolution_mode, so this exact response used to carry
    resolution_mode="not_servable" (strict) / "exact_match" (relaxed) next to offers_count=1.
    External-only now stamps "external_only" on every surface; resolved_target stays None
    because nothing internal resolved."""
    import routes.agent_shop_gateway as gateway

    async def fake_fetch_all(query: str, values=None):
        q = str(query)
        if "FROM external_product_seeds" in q:
            return [
                {
                    "id": "eps_only_1",
                    "external_product_id": "ext_only_1",
                    "market": "US",
                    "tool": "*",
                    "destination_url": "https://seedbrand.example/products/serum",
                    "canonical_url": "https://seedbrand.example/products/serum",
                    "domain": "seedbrand.example",
                    "title": "Seed Brand Serum",
                    "price_amount": 18.0,
                    "price_currency": "USD",
                    "availability": "in_stock",
                    "utm_template": None,
                    "seed_data": {
                        "snapshot": dict(_VERIFIED_CONTENT),
                        "brand": "Seed Brand",
                        "variants": [
                            {
                                "variant_id": "SKU_SEED_1",
                                "title": "Seed Brand Serum 30ml",
                                "price_amount": 18.0,
                                "price_currency": "USD",
                                "availability": "in_stock",
                            }
                        ],
                    },
                    "status": "active",
                    **_VERIFIED_DESTINATION,
                }
            ]
        return []

    async def fake_gate(*args, **kwargs):
        return False, type("GateStatus", (), {"blocker_anomaly_types": []})()

    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(gateway, "should_block_external_referral_runtime", fake_gate)
    monkeypatch.setattr(gateway, "_make_external_redirect_url", AsyncMock(return_value="https://example.com/r?token=seedonly"))

    res = client.post(
        "/agent/shop/v1/invoke",
        json={
            "operation": "offers.resolve",
            "payload": {
                "product": {"sku_id": "SKU_SEED_1"},
                "limit": 10,
                "market": "US",
                "tool": "*",
                **({"commerce_surface": commerce_surface} if commerce_surface else {}),
            },
            "metadata": {"source": "creator-agent-ui"},
        },
    )
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "success"
    offers = body.get("offers") or []
    assert offers, "an external-only product must still yield its outbound offer on the agent surface"
    assert offers[0]["purchase_route"] == "affiliate_outbound"
    metadata = body.get("metadata") or {}
    if commerce_surface:
        assert metadata.get("commerce_surface") == commerce_surface
    assert metadata.get("has_external") is True
    assert metadata.get("has_internal") is False
    assert metadata.get("reason_code") == "OK"
    assert body["resolution_mode"] == "external_only"
    assert body["resolved_target"] is None
    assert (body.get("mapping") or {}).get("resolution_mode") == "external_only"
    assert metadata.get("resolution_mode") == "external_only"


def _sig_lane_seed_row() -> dict:
    return {
        "id": "eps_sig_1",
        "external_product_id": "ext_sig_1",
        "market": "US",
        "tool": "*",
        "destination_url": "https://sigbrand.example/products/treatment",
        "canonical_url": "https://sigbrand.example/products/treatment",
        "domain": "sigbrand.example",
        "title": "Sig Brand Treatment",
        "price_amount": 45.0,
        "price_currency": "USD",
        "availability": "in_stock",
        "utm_template": None,
        "seed_data": {
            "snapshot": dict(_VERIFIED_CONTENT),
            "brand": "Sig Brand",
            "variants": [
                {
                    "variant_id": "SKU_SIG_1",
                    "title": "Sig Brand Treatment 50ml",
                    "price_amount": 45.0,
                    "price_currency": "USD",
                    "availability": "in_stock",
                }
            ],
        },
        "status": "active",
        **_VERIFIED_DESTINATION,
    }


def _sig_lane_fetch_all(query: str, values=None):
    """A seed findable ONLY through the catalog mirror: a Pivota signature appears nowhere in the
    seed row itself, so the fuzzy arm and the retry lanes must all miss."""
    q = str(query)
    if "FROM catalog_products" in q and "pivota_signature_id = ANY" in q:
        assert values["sig_aliases"] == ["sig_test_mirror_1"]
        return [{"source_ref": "eps_sig_1"}]
    if "FROM external_product_seeds" in q and "id = ANY(:mapped_seed_ids)" in q:
        assert values["mapped_seed_ids"] == ["eps_sig_1"]
        assert values["mapped_external_ids"] == [""], "the absent arm must still bind a typed match-nothing value"
        return [_sig_lane_seed_row()]
    return []


def test_offers_resolve_sig_ref_resolves_via_catalog_mirror(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """The live symptom (2026-08-27): get_offers(product_id=sig_…) answered zero offers for a
    product whose PDP served fine — no arm of the external lane could turn a signature into a
    seed row. The mirror holds the join (pivota_signature_id ↔ source_ref); this pins it."""
    import routes.agent_shop_gateway as gateway

    async def fake_fetch_all(query: str, values=None):
        return _sig_lane_fetch_all(query, values)

    async def fake_gate(*args, **kwargs):
        return False, type("GateStatus", (), {"blocker_anomaly_types": []})()

    # Anon-limiter budget: the store is MODULE-LEVEL shared state (60 rpm per IP per minute) and
    # every anonymous invoke here spends budget a later file needs — adding this PR's first tests
    # tipped test_pdp_resolution_stability's 30-call loop into a 429 in the sweep. rpm == 0
    # short-circuits BEFORE the store increments, so these spend nothing.
    monkeypatch.setenv("SHOP_INVOKE_ANON_RPM", "0")
    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(gateway, "should_block_external_referral_runtime", fake_gate)
    monkeypatch.setattr(gateway, "_make_external_redirect_url", AsyncMock(return_value="https://example.com/r?token=sig"))

    res = client.post(
        "/agent/shop/v1/invoke",
        json={
            "operation": "offers.resolve",
            "payload": {
                "product": {"product_id": "sig_test_mirror_1"},
                "limit": 10,
                "market": "US",
                "tool": "*",
                "commerce_surface": "agent_api",
            },
            "metadata": {"source": "creator-agent-ui"},
        },
    )
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "success"
    offers = body.get("offers") or []
    assert offers, "a sig-only ref must resolve through the catalog mirror to its seed offer"
    assert offers[0]["purchase_route"] == "affiliate_outbound"
    metadata = body.get("metadata") or {}
    assert metadata.get("has_external") is True
    assert any(
        str(source.get("source")) == "external_product_seeds"
        and str(source.get("status")) == "ok"
        and str(source.get("query")) == "external_seed_by_pivota_signature"
        for source in (metadata.get("sources") or [])
    )


def test_offers_resolve_legacy_mirror_row_resolves_via_external_product_id(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """Prod (2026-08-27): the first shipped sig arm matched NOTHING — its source_system conjunct
    said 'external_product_seeds' while the mirror writes 'external_product_seeds_mirror_v1', and
    the probed legacy-cohort row ALSO had no source_ref. The arm now maps through BOTH mirror
    keys; this pins the legacy path: source_ref NULL, source_product_id carries the seed's
    external_product_id."""
    import routes.agent_shop_gateway as gateway

    async def fake_fetch_all(query: str, values=None):
        q = str(query)
        if "FROM catalog_products" in q and "pivota_signature_id = ANY" in q:
            assert "source_system" not in q, (
                "no source_system conjunct — the mirror's system name is versioned "
                "(external_product_seeds_mirror_v1) and filtering on the wrong literal matched nothing in prod"
            )
            return [{"source_ref": None, "source_product_id": "ext_legacy_1"}]
        if "FROM external_product_seeds" in q and "id = ANY(:mapped_seed_ids)" in q:
            assert values["mapped_seed_ids"] == [""], "no seed-id arm for this row"
            assert values["mapped_external_ids"] == ["ext_legacy_1"]
            return [_sig_lane_seed_row() | {"external_product_id": "ext_legacy_1"}]
        return []

    async def fake_gate(*args, **kwargs):
        return False, type("GateStatus", (), {"blocker_anomaly_types": []})()

    monkeypatch.setenv("SHOP_INVOKE_ANON_RPM", "0")
    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(gateway, "should_block_external_referral_runtime", fake_gate)
    monkeypatch.setattr(gateway, "_make_external_redirect_url", AsyncMock(return_value="https://example.com/r?token=legacy"))

    res = client.post(
        "/agent/shop/v1/invoke",
        json={
            "operation": "offers.resolve",
            "payload": {"product": {"product_id": "sig_test_mirror_1"}, "limit": 10, "market": "US", "tool": "*"},
            "metadata": {"source": "creator-agent-ui"},
        },
    )
    assert res.status_code == 200
    body = res.json()
    offers = body.get("offers") or []
    assert offers, "a legacy mirror row (source_ref NULL) must still resolve via external_product_id"
    assert offers[0]["purchase_route"] == "affiliate_outbound"
    metadata = body.get("metadata") or {}
    assert any(
        str(source.get("query")) == "external_seed_by_pivota_signature"
        and str(source.get("status")) == "ok"
        for source in (metadata.get("sources") or [])
    )


def test_offers_resolve_sentinel_merchant_scope_is_ignored(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """Seed products ADVERTISE merchant_id='external_seed' (a sourcing bucket, not a merchant),
    and callers echo advertised fields back. A sentinel scope must resolve exactly like no scope —
    never point the lanes at a merchant that does not exist."""
    import routes.agent_shop_gateway as gateway

    async def fake_fetch_all(query: str, values=None):
        return _sig_lane_fetch_all(query, values)

    async def fake_gate(*args, **kwargs):
        return False, type("GateStatus", (), {"blocker_anomaly_types": []})()

    # Anon-limiter budget: the store is MODULE-LEVEL shared state (60 rpm per IP per minute) and
    # every anonymous invoke here spends budget a later file needs — adding this PR's first tests
    # tipped test_pdp_resolution_stability's 30-call loop into a 429 in the sweep. rpm == 0
    # short-circuits BEFORE the store increments, so these spend nothing.
    monkeypatch.setenv("SHOP_INVOKE_ANON_RPM", "0")
    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(gateway, "should_block_external_referral_runtime", fake_gate)
    monkeypatch.setattr(gateway, "_make_external_redirect_url", AsyncMock(return_value="https://example.com/r?token=sig"))

    res = client.post(
        "/agent/shop/v1/invoke",
        json={
            "operation": "offers.resolve",
            "payload": {
                "product": {"merchant_id": "external_seed", "product_id": "sig_test_mirror_1"},
                "limit": 10,
                "market": "US",
                "tool": "*",
                "commerce_surface": "agent_api",
            },
            "metadata": {"source": "creator-agent-ui"},
        },
    )
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "success"
    offers = body.get("offers") or []
    assert offers, "the advertised sentinel must not cost the caller the offers"
    metadata = body.get("metadata") or {}
    assert metadata.get("merchant_scope") is None, (
        "the sentinel is a sourcing bucket, not a scope — reporting it as one means the lanes ran scoped"
    )


@pytest.mark.parametrize(
    "payload_extra, metadata_extra",
    [
        ({"product_merchant": "external_seed"}, {}),
        ({}, {"merchant_id": "external_seed"}),
        ({}, {"merchantId": "external_seed"}),
        ({}, {"merchant_scope": ["external_seed"]}),
        ({}, {"merchant_scope": "external_seed"}),
    ],
    ids=["payload", "meta_merchant_id", "meta_merchantId", "meta_scope_list", "meta_scope_str"],
)
def test_offers_resolve_sentinel_is_unscoped_at_every_extraction_point(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, payload_extra, metadata_extra
) -> None:
    """Review finding on the first commit: only the payload extraction point was pinned —
    reverting the metadata `merchant_id` extraction survived every test. Callers echo advertised
    fields through metadata too, so each of the four sanitizer sites must treat the sentinel as
    unscoped, and each row here kills that site's revert individually."""
    import routes.agent_shop_gateway as gateway

    async def fake_fetch_all(query: str, values=None):
        return _sig_lane_fetch_all(query, values)

    async def fake_gate(*args, **kwargs):
        return False, type("GateStatus", (), {"blocker_anomaly_types": []})()

    # Anon-limiter budget: the store is MODULE-LEVEL shared state (60 rpm per IP per minute) and
    # every anonymous invoke here spends budget a later file needs — adding this PR's first tests
    # tipped test_pdp_resolution_stability's 30-call loop into a 429 in the sweep. rpm == 0
    # short-circuits BEFORE the store increments, so these spend nothing.
    monkeypatch.setenv("SHOP_INVOKE_ANON_RPM", "0")
    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(gateway, "should_block_external_referral_runtime", fake_gate)
    monkeypatch.setattr(gateway, "_make_external_redirect_url", AsyncMock(return_value="https://example.com/r?token=sig"))

    product = {"product_id": "sig_test_mirror_1"}
    if payload_extra.get("product_merchant"):
        product["merchant_id"] = payload_extra["product_merchant"]
    res = client.post(
        "/agent/shop/v1/invoke",
        json={
            "operation": "offers.resolve",
            "payload": {"product": product, "limit": 10, "market": "US", "tool": "*"},
            "metadata": {"source": "creator-agent-ui", **metadata_extra},
        },
    )
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "success"
    metadata = body.get("metadata") or {}
    assert metadata.get("merchant_scope") is None, (
        "the sentinel arrived via this extraction point and must not become a scope"
    )
    assert body.get("offers"), "and the seed offer still serves"


def test_offers_resolve_inactive_mirror_seed_falls_through_to_later_arms(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """The arm's own design claim, previously untested (review finding): when the mirror maps a
    sig to a seed the gated query refuses (inactive/quarantined), seed_rows stays empty and the
    LATER arms must still run — the sig arm must never eat the lane. Deleting `status='active'`
    from the new seed query flips this test (the inactive seed would serve)."""
    import routes.agent_shop_gateway as gateway

    fuzzy_ran = {"seen": False}

    async def fake_fetch_all(query: str, values=None):
        q = str(query)
        if "FROM catalog_products" in q and "pivota_signature_id = ANY" in q:
            return [{"source_ref": "eps_sig_dead"}]
        if "FROM external_product_seeds" in q and "id = ANY(:mapped_seed_ids)" in q:
            # This fake plays the DATABASE, so it must honour the query it is handed: with the
            # status filter present the retired seed is refused (empty result); if a mutant
            # deletes the filter, the retired row comes back — and the assertions below turn
            # that into a failure instead of letting the fake hide it.
            if "status = 'active'" in q:
                return []
            return [
                _sig_lane_seed_row()
                | {"id": "eps_sig_dead", "external_product_id": "ext_dead", "title": "Retired Seed", "status": "retired"}
            ]
        if "FROM external_product_seeds" in q and "status = 'active'" in q:
            fuzzy_ran["seen"] = True
            return [_sig_lane_seed_row() | {"id": "eps_sig_alive", "external_product_id": "sig_test_mirror_1"}]
        return []

    async def fake_gate(*args, **kwargs):
        return False, type("GateStatus", (), {"blocker_anomaly_types": []})()

    # Anon-limiter budget: the store is MODULE-LEVEL shared state (60 rpm per IP per minute) and
    # every anonymous invoke here spends budget a later file needs — adding this PR's first tests
    # tipped test_pdp_resolution_stability's 30-call loop into a 429 in the sweep. rpm == 0
    # short-circuits BEFORE the store increments, so these spend nothing.
    monkeypatch.setenv("SHOP_INVOKE_ANON_RPM", "0")
    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(gateway, "should_block_external_referral_runtime", fake_gate)
    monkeypatch.setattr(gateway, "_make_external_redirect_url", AsyncMock(return_value="https://example.com/r?token=sig"))

    res = client.post(
        "/agent/shop/v1/invoke",
        json={
            "operation": "offers.resolve",
            "payload": {"product": {"product_id": "sig_test_mirror_1"}, "limit": 10, "market": "US", "tool": "*"},
            "metadata": {"source": "creator-agent-ui"},
        },
    )
    assert res.status_code == 200
    body = res.json()
    assert fuzzy_ran["seen"], "an empty mirror resolution must fall through to the fuzzy arm"
    offers = body.get("offers") or []
    assert offers, "the fuzzy arm's live seed serves"
    assert all(
        (offer.get("source") or {}).get("external_product_id") != "ext_dead" for offer in offers
    ), "a retired seed must never serve — if it did, the status filter is gone"


def test_offers_resolve_attached_retry_serves_external_on_explicit_surface(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """The attached-retry lane (canonical product from the internal offer → attached seeds)
    must run under an explicit commerce_surface. It carried its own `allow_external_fallback`
    conjunct, so reverting only that conjunct would pass the primary-lane tests while a strict
    caller still lost every external offer whose seed is findable only via the internal match."""
    import routes.agent_shop_gateway as gateway

    async def fake_fetch_all(query: str, values=None):
        q = str(query)
        if "FROM external_product_seeds" in q and "attached_product_key IS NOT NULL" in q:
            return [
                {
                    "id": "eps_arm_1",
                    "external_product_id": "ext_arm_1",
                    "market": "US",
                    "tool": "*",
                    "destination_url": "https://armbrand.example/products/prod-arm-1",
                    "canonical_url": "https://armbrand.example/products/prod-arm-1",
                    "domain": "armbrand.example",
                    "title": "Arm Brand Serum",
                    "price_amount": 24.0,
                    "price_currency": "USD",
                    "availability": "in_stock",
                    "utm_template": None,
                    "attached_product_key": "merch_arm|shopify|prod_arm_1",
                    "attached_variant_id": "SKU_ARM_1",
                    "seed_data": {
                        "snapshot": dict(_VERIFIED_CONTENT),
                        "brand": "Arm Brand",
                        "variants": [
                            {
                                "variant_id": "SKU_ARM_1",
                                "title": "Arm Brand Serum 30ml",
                                "price_amount": 24.0,
                                "price_currency": "USD",
                                "availability": "in_stock",
                            }
                        ],
                    },
                    "status": "active",
                    **_VERIFIED_DESTINATION,
                }
            ]
        if "FROM external_product_seeds" in q:
            # The broad fuzzy lane misses: this seed is only reachable via the attached ref.
            return []
        if "FROM product_group_members" in q:
            return []
        if "FROM products_cache" in q and "LIMIT 20" in q:
            # The canonical-context prefetch misses too, so lane 1 has no attached ref to try —
            # only the post-internal attached retry can surface the seed.
            return []
        if "FROM products_cache" in q:
            return [
                {
                    "merchant_id": "merch_arm",
                    "platform": "shopify",
                    "platform_product_id": "prod_arm_1",
                    "product_data": {
                        "id": "prod_arm_1",
                        "title": "Arm Brand Serum",
                        "brand": "Arm Brand",
                        "currency": "USD",
                        "price": 26.0,
                        "inventory_quantity": 5,
                        "variants": [{"id": "SKU_ARM_1", "price": 26.0, "inventory_quantity": 5}],
                        "merchant_name": "Arm Brand",
                    },
                }
            ]
        return []

    async def fake_gate(*args, **kwargs):
        return False, type("GateStatus", (), {"blocker_anomaly_types": []})()

    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(gateway, "should_block_external_referral_runtime", fake_gate)
    from services.commerce_attribution_service import IssuedClick

    minted, issued_batches = [], []

    async def fake_redirect(**kwargs):
        # Honours the `issued_clicks` sink the way the real builder does (ADR-025 D1).
        link = f"https://example.com/r?token={kwargs['click_id']}"
        minted.append(kwargs["click_id"])
        sink = kwargs.get("issued_clicks")
        if sink is not None:
            sink.append(IssuedClick(click_id=kwargs["click_id"], surface="offers_resolve", link=link))
        return link

    async def fake_issue(clicks):
        issued_batches.append([c.click_id for c in clicks])
        return len(clicks)

    monkeypatch.setattr(gateway, "_make_external_redirect_url", fake_redirect)
    monkeypatch.setattr(gateway, "issue_clicks", fake_issue)

    res = client.post(
        "/agent/shop/v1/invoke",
        json={
            "operation": "offers.resolve",
            "payload": {
                "product": {"product_id": "prod_arm_1"},
                "limit": 10,
                "market": "US",
                "tool": "*",
                "commerce_surface": "agent_api",
            },
            "metadata": {"source": "creator-agent-ui"},
        },
    )
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "success"
    offers = body.get("offers") or []
    assert any(offer.get("purchase_route") == "affiliate_outbound" for offer in offers)
    assert any(offer.get("purchase_route") == "internal_checkout" for offer in offers)
    metadata = body.get("metadata") or {}
    assert metadata.get("commerce_surface") == "agent_api"
    assert metadata.get("has_external") is True
    assert any(
        str(source.get("source")) == "external_product_seeds_attached_retry"
        and str(source.get("status")) == "ok"
        and str(source.get("query")) == "external_seed_by_canonical_attached_ref"
        for source in (metadata.get("sources") or [])
    )
    # The retry lane runs after the primary lanes, so its links must still reach the one issue
    # flush that runs on what actually ships: a served link is an issued link (ADR-025 D1).
    served = {
        str(offer.get("affiliate_url")) for offer in offers
        if offer.get("purchase_route") == "affiliate_outbound"
    }
    assert served and len(issued_batches) == 1
    assert {f"https://example.com/r?token={c}" for c in issued_batches[0]} == served


def test_offers_resolve_strict_surface_substitutes_same_product_variant(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    import routes.agent_shop_gateway as gateway

    async def fake_fetch_all(query: str, values=None):
        q = str(query)
        if "FROM external_product_seeds" in q:
            # External offers are a first-class source on every surface (founder directive
            # 2026-08-26): strict mode tightens internal servability, never sourcing. No
            # seeds exist for this product, so the lane comes back empty — but it must ask.
            return []
        if "FROM product_group_members" in q:
            return []
        if "FROM products_cache" in q:
            return [
                {
                    "merchant_id": "merch_strict_1",
                    "platform": "shopify",
                    "platform_product_id": "prod_strict_1",
                    "product_data": {
                        "id": "prod_strict_1",
                        "title": "Strict Product",
                        "currency": "USD",
                        "price": 29.0,
                        "inventory_quantity": 0,
                        "orderable": True,
                        "variants": [
                            {"id": "sku_blocked", "sku": "sku_blocked", "price": 29.0, "inventory_quantity": 0},
                            {"id": "sku_ok", "sku": "sku_ok", "price": 31.0, "inventory_quantity": 8},
                        ],
                    },
                }
            ]
        return []

    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)

    res = client.post(
        "/agent/shop/v1/invoke",
        json={
            "operation": "offers.resolve",
            "payload": {
                "product": {"sku_id": "sku_blocked"},
                "limit": 10,
                "commerce_surface": "agent_api",
            },
            "metadata": {"source": "creator-agent-ui"},
        },
    )
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "success"
    assert body["resolution_mode"] == "same_product_substitution"
    assert body["requested_target"]["sku_id"] == "sku_blocked"
    assert body["resolved_target"]["variant_id"] == "sku_ok"
    assert "requested_variant_not_servable" in (body.get("substitution_reason_codes") or [])
    offers = body.get("offers") or []
    assert len(offers) == 1
    assert offers[0]["purchase_route"] == "internal_checkout"
    assert offers[0]["source"]["variant_id"] == "sku_ok"
    metadata = body.get("metadata") or {}
    assert metadata.get("has_external") is False
    assert metadata.get("commerce_surface") == "agent_api"


def test_offers_resolve_strict_surface_fails_closed_without_eligible_variant(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    import routes.agent_shop_gateway as gateway

    async def fake_fetch_all(query: str, values=None):
        q = str(query)
        if "FROM external_product_seeds" in q:
            # Queried on every surface; empty here so the strict fail-closed path is what
            # this test still exercises.
            return []
        if "FROM product_group_members" in q:
            return []
        if "FROM products_cache" in q:
            return [
                {
                    "merchant_id": "merch_strict_2",
                    "platform": "shopify",
                    "platform_product_id": "prod_strict_2",
                    "product_data": {
                        "id": "prod_strict_2",
                        "title": "Strict Product 2",
                        "currency": "USD",
                        "price": 20.0,
                        "inventory_quantity": 0,
                        "orderable": True,
                        "variants": [
                            {"id": "sku_none", "sku": "sku_none", "price": 20.0, "inventory_quantity": 0},
                        ],
                    },
                }
            ]
        return []

    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)

    res = client.post(
        "/agent/shop/v1/invoke",
        json={
            "operation": "offers.resolve",
            "payload": {
                "product": {"sku_id": "sku_none"},
                "limit": 10,
                "commerceSurface": "agent_api",
            },
            "metadata": {"source": "creator-agent-ui"},
        },
    )
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "success"
    assert body["resolution_mode"] == "not_servable"
    assert body["resolved_target"] is None
    assert body.get("offers") == []
    metadata = body.get("metadata") or {}
    assert metadata.get("reason_code") == "NOT_SERVABLE"
    assert metadata.get("reason") == "not_servable"
    assert "out_of_stock" in (metadata.get("servable_reason_codes") or [])


# ---------------------------------------------------------------------------
# T2-4 — merit-first ranking neutrality (decision #3) + honest buy-here/referral labels
# ---------------------------------------------------------------------------


def _internal_offer(offer_id: str, confidence: float) -> dict:
    return {
        "offer_id": offer_id,
        "confidence": confidence,
        "purchase_route": "internal_checkout",
        "affiliate_url": None,
        "internal_checkout_items": [{"merchant_id": "m", "product_id": "p", "quantity": 1}],
        "source": {"type": "internal_product"},
    }


def _external_offer(offer_id: str, confidence: float) -> dict:
    return {
        "offer_id": offer_id,
        "confidence": confidence,
        "purchase_route": "affiliate_outbound",
        "affiliate_url": "https://example.com/r?token=x",
        "internal_checkout_items": None,
        "source": {"type": "external_seed"},
    }


def test_rank_offers_merit_first_higher_merit_external_beats_lower_merit_internal() -> None:
    """Neutrality invariant: a higher-merit external (referred) offer ranks ABOVE a
    lower-merit internal (buy-here) offer — no blanket down-rank by integration status."""
    import routes.agent_shop_gateway as gateway

    internal = _internal_offer("of:internal", 0.8)
    external = _external_offer("of:external", 1.0)

    ranked = gateway._rank_offers_merit_first([internal, external])

    assert [o["offer_id"] for o in ranked] == ["of:external", "of:internal"]
    assert ranked[0]["purchase_route"] == "affiliate_outbound"
    assert ranked[0]["confidence"] > ranked[1]["confidence"]


def test_rank_offers_merit_first_checkout_transport_does_not_break_ties() -> None:
    """Equal-fit offers keep stable order regardless of checkout transport."""
    import routes.agent_shop_gateway as gateway

    external = _external_offer("of:external", 0.9)
    internal = _internal_offer("of:internal", 0.9)

    ranked = gateway._rank_offers_merit_first([external, internal])

    assert [o["offer_id"] for o in ranked] == ["of:external", "of:internal"]


def test_rank_offers_merit_first_exact_tiers_collapse_across_scales() -> None:
    """Scale-artifact guard: internal exact (0.95) and external exact (1.0) are the SAME fit
    tier; the raw fit score is the final deterministic tiebreak."""
    import routes.agent_shop_gateway as gateway

    external_exact = _external_offer("of:external_exact", 1.0)
    internal_exact = _internal_offer("of:internal_exact", 0.95)

    ranked = gateway._rank_offers_merit_first([external_exact, internal_exact])

    assert [o["offer_id"] for o in ranked] == ["of:external_exact", "of:internal_exact"]


def test_rank_offers_merit_first_exact_external_beats_lower_tier_internal() -> None:
    """Merit still wins ACROSS tiers: an exact external (1.0) outranks a product-tier (0.8)
    or loose (0.7) internal offer — genuinely higher fit, not a scale artifact."""
    import routes.agent_shop_gateway as gateway

    external_exact = _external_offer("of:external_exact", 1.0)
    internal_product = _internal_offer("of:internal_product", 0.8)
    internal_loose = _internal_offer("of:internal_loose", 0.7)

    ranked = gateway._rank_offers_merit_first([internal_product, internal_loose, external_exact])

    assert ranked[0]["offer_id"] == "of:external_exact"


def test_rank_offers_merit_first_pure_internal_order_unchanged() -> None:
    """Regression: a pure-internal set is ordered identically to the old
    ``internal_offers + external_offers`` construction (stable sort, no internal churn)."""
    import routes.agent_shop_gateway as gateway

    # Same-product internal offers share a confidence in real runs -> stable => input order.
    internal_offers = [
        _internal_offer("of:internal_a", 0.95),
        _internal_offer("of:internal_b", 0.95),
        _internal_offer("of:internal_c", 0.95),
    ]

    ranked = gateway._rank_offers_merit_first(list(internal_offers))

    assert [o["offer_id"] for o in ranked] == [o["offer_id"] for o in internal_offers]


def test_rank_offers_merit_first_puts_a_sold_out_offer_behind_a_sellable_one_of_equal_fit() -> None:
    """The Purito case at the ranker: equal fit, the cheaper-but-sold-out seller must not lead.
    Every lane spells "cannot sell" through `in_stock`; the catalog arm also ships `availability`."""
    import routes.agent_shop_gateway as gateway

    sold_out = {**_external_offer("of:eyurs", 0.8), "availability": "out_of_stock",
                "in_stock": False}
    in_stock = {**_external_offer("of:sokoglam", 0.8), "availability": "in_stock",
                "in_stock": True}
    ranked = gateway._rank_offers_merit_first([sold_out, in_stock])
    assert [o["offer_id"] for o in ranked] == ["of:sokoglam", "of:eyurs"]


def test_rank_offers_merit_first_reads_the_flag_alone_when_a_lane_ships_no_availability() -> None:
    """The seed and internal lanes emit `in_stock` and no `availability` key at all."""
    import routes.agent_shop_gateway as gateway

    sold_out = {**_external_offer("of:seed_sold_out", 0.8), "in_stock": False}
    sellable = {**_external_offer("of:seed_sellable", 0.8), "in_stock": True}
    ranked = gateway._rank_offers_merit_first([sold_out, sellable])
    assert [o["offer_id"] for o in ranked] == ["of:seed_sellable", "of:seed_sold_out"]


def test_rank_offers_merit_first_does_not_demote_unknown_availability() -> None:
    """Unknown is not out of stock: an offer that states nothing keeps its place (stable sort)
    ahead of a later in-stock one — only an explicit "cannot sell" moves an offer down."""
    import routes.agent_shop_gateway as gateway

    unknown = {**_external_offer("of:unknown", 0.8), "availability": "unknown", "in_stock": True}
    silent = _external_offer("of:silent", 0.8)  # no stock statement of any kind
    in_stock = {**_external_offer("of:in_stock", 0.8), "availability": "in_stock",
                "in_stock": True}
    ranked = gateway._rank_offers_merit_first([unknown, silent, in_stock])
    assert [o["offer_id"] for o in ranked] == ["of:unknown", "of:silent", "of:in_stock"]


def test_rank_offers_merit_first_puts_a_sold_out_buy_here_offer_behind_an_equal_fit_referral() -> None:
    """The internal exemption is gone: a buy-here offer whose flag says sold out no longer wins
    an equal-fit tie on transactability. Its flag is the eligibility gate's own stock verdict
    now, so False means the gate would refuse the variant (see `_build_internal_offer_summary`).
    """
    import routes.agent_shop_gateway as gateway

    internal_sold_out = {**_internal_offer("of:internal", 0.95), "in_stock": False}
    external_in_stock = {**_external_offer("of:external", 1.0), "in_stock": True}
    ranked = gateway._rank_offers_merit_first([internal_sold_out, external_in_stock])
    assert [o["offer_id"] for o in ranked] == ["of:external", "of:internal"]


def test_rank_offers_merit_first_sellable_checkout_routes_compete_on_merit() -> None:
    import routes.agent_shop_gateway as gateway

    internal_in_stock = {**_internal_offer("of:internal", 0.95), "in_stock": True}
    external_in_stock = {**_external_offer("of:external", 1.0), "in_stock": True}
    ranked = gateway._rank_offers_merit_first([external_in_stock, internal_in_stock])
    assert [o["offer_id"] for o in ranked] == ["of:external", "of:internal"]


# The internal offer's `in_stock` IS the gate's stock verdict. Each row: the variant the offer
# ships (None = no variant; the product is read the way the gate reads a product with none), the
# product around it, and the flag an agent must see. Expected values are spelled out rather than
# only compared to the gate, so a change that broke both the same way would still fail here.
_INTERNAL_STOCK_CASES = [
    # untracked / keep-selling: the platform says buyable at quantity 0
    pytest.param({"available": True, "inventory_quantity": 0}, {}, True, id="untracked_available_qty0"),
    pytest.param({"available": False, "inventory_quantity": 5}, {}, False, id="available_false_beats_qty"),
    pytest.param({"inventory_quantity": 0}, {}, False, id="qty0"),
    pytest.param({"inventory_quantity": 3}, {}, True, id="qty3"),
    pytest.param({"availability": "out_of_stock"}, {}, False, id="availability_oos"),
    pytest.param({"availability": "in_stock"}, {}, True, id="availability_in_stock"),
    pytest.param({}, {"inventory_quantity": 0, "in_stock": False}, True,
                 id="variant_states_nothing_is_not_oos_whatever_the_product_says"),
    pytest.param(None, {"in_stock": False, "inventory_quantity": 5}, False,
                 id="no_variant_product_in_stock_false_beats_qty"),
    pytest.param(None, {"inventory_quantity": 0}, False, id="no_variant_product_qty0"),
    pytest.param(None, {"inventory_quantity": 4}, True, id="no_variant_product_qty4"),
]


@pytest.mark.parametrize("variant, product_extra, expected", _INTERNAL_STOCK_CASES)
def test_internal_offer_in_stock_is_the_eligibility_gates_verdict(variant, product_extra, expected) -> None:
    import routes.agent_shop_gateway as gateway
    from services.product_exposure_service import (
        _standard_variant_reason_codes,
        product_as_standard_variant,
    )

    product = {"id": "p1", "title": "P", "price": 10.0, "currency": "USD", **product_extra}
    variant_payload = {"id": "v1", "price": 10.0, **variant} if variant is not None else {}
    summary = gateway._build_internal_offer_summary(
        merchant_id="m1", platform="shopify", product_payload=product,
        variant_payload=variant_payload, confidence=0.95,
        canonical_ref=None, canonical_group_id=None,
    )
    gate_view = variant_payload or product_as_standard_variant(product)
    gate_says_in_stock = "out_of_stock" not in _standard_variant_reason_codes(
        gate_view, product_currency="USD")
    assert summary["in_stock"] is expected
    assert summary["in_stock"] is gate_says_in_stock


def test_rank_offers_merit_first_stock_does_not_jump_a_fit_tier() -> None:
    """A product-grain "in stock" says SOME variant is on the shelf, not the one that matched
    exactly, so it stays behind an exact match even when that match is sold out."""
    import routes.agent_shop_gateway as gateway

    exact_sold_out = {**_external_offer("of:exact", 1.0), "in_stock": False}
    product_in_stock = {**_external_offer("of:product", 0.8), "in_stock": True}
    ranked = gateway._rank_offers_merit_first([product_in_stock, exact_sold_out])
    assert [o["offer_id"] for o in ranked] == ["of:exact", "of:product"]


def test_offers_resolve_ranks_higher_merit_external_above_lower_merit_internal(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """End-to-end: an exact-match external referral (confidence 1.0) outranks a loose-match
    internal offer (confidence 0.8) in the resolved output, and every offer carries an
    unambiguous buy-here vs referral label."""
    import routes.agent_shop_gateway as gateway

    async def fake_fetch_all(query: str, values=None):
        q = str(query)
        if "FROM external_product_seeds" in q:
            return [
                {
                    "id": "eps_merit_1",
                    "external_product_id": "ext_merit_1",
                    "market": "US",
                    "tool": "*",
                    "destination_url": "https://brand.example/products/serum",
                    "canonical_url": "https://brand.example/products/serum",
                    "domain": "brand.example",
                    "title": "Brand Serum",
                    "price_amount": 25.0,
                    "price_currency": "USD",
                    "availability": "in_stock",
                    "utm_template": None,
                    "seed_data": {
                        "snapshot": dict(_VERIFIED_CONTENT),
                        "brand": "Brand Example",
                        "variants": [
                            {
                                "variant_id": "SKU_MERIT_WIN",
                                "title": "Brand Serum 30ml",
                                "price_amount": 25.0,
                                "price_currency": "USD",
                                "availability": "in_stock",
                            }
                        ],
                    },
                    "status": "active",
                    **_VERIFIED_DESTINATION,
                }
            ]
        if "FROM products_cache" in q:
            # Internal product exists but its variant does NOT match the queried sku -> a
            # lower-merit (0.8) loose match, versus the external exact match (1.0).
            return [
                {
                    "merchant_id": "merch_loose",
                    "product_data": {
                        "id": "prod_loose_1",
                        "title": "Loose Internal Product",
                        "currency": "USD",
                        "price": 30.0,
                        "inventory_quantity": 5,
                        "merchant_name": "Loose Internal Store",
                        "variants": [{"id": "SKU_INTERNAL_OTHER", "price": 30.0, "inventory_quantity": 5}],
                    },
                }
            ]
        return []

    async def fake_gate(*args, **kwargs):
        return False, type("GateStatus", (), {"blocker_anomaly_types": []})()

    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(gateway, "should_block_external_referral_runtime", fake_gate)
    monkeypatch.setattr(
        gateway, "_make_external_redirect_url", AsyncMock(return_value="https://example.com/r?token=merit")
    )

    res = client.post(
        "/agent/shop/v1/invoke",
        json={
            "operation": "offers.resolve",
            "payload": {"product": {"sku_id": "SKU_MERIT_WIN"}, "limit": 10, "market": "US", "tool": "*"},
            "metadata": {"source": "creator-agent-ui"},
        },
    )
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "success"
    offers = body.get("offers") or []
    assert len(offers) >= 2, "both the external and the internal offer should be present"

    # Neutrality invariant: the higher-merit external referral ranks first.
    assert offers[0]["purchase_route"] == "affiliate_outbound"
    assert offers[0]["source"]["type"] == "external_seed"
    internal = next(o for o in offers if o["purchase_route"] == "internal_checkout")
    assert offers[0]["confidence"] > internal["confidence"]
    assert offers.index(offers[0]) < offers.index(internal)

    # Honest, unambiguous labels: referral vs buy-here on every offer.
    assert offers[0]["affiliate_url"].startswith("https://example.com/r?token=")
    assert offers[0]["internal_checkout_items"] is None
    assert internal["affiliate_url"] is None
    assert isinstance(internal["internal_checkout_items"], list)


def test_offers_resolve_exact_offers_do_not_rank_by_checkout_transport_end_to_end(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """An exact external offer can lead an exact internal offer on merit."""
    import routes.agent_shop_gateway as gateway

    async def fake_fetch_all(query: str, values=None):
        q = str(query)
        if "FROM external_product_seeds" in q:
            return [
                {
                    "id": "eps_tie_1",
                    "external_product_id": "ext_tie_1",
                    "market": "US",
                    "tool": "*",
                    "destination_url": "https://brand.example/products/serum",
                    "canonical_url": "https://brand.example/products/serum",
                    "domain": "brand.example",
                    "title": "Brand Serum (referral)",
                    "price_amount": 25.0,
                    "price_currency": "USD",
                    "availability": "in_stock",
                    "utm_template": None,
                    "seed_data": {
                        "snapshot": dict(_VERIFIED_CONTENT),
                        "brand": "Brand Example",
                        "variants": [
                            {
                                "variant_id": "SKU_TIE_EXACT",
                                "title": "Brand Serum 30ml",
                                "price_amount": 25.0,
                                "price_currency": "USD",
                                "availability": "in_stock",
                            }
                        ],
                    },
                    "status": "active",
                    **_VERIFIED_DESTINATION,
                }
            ]
        if "FROM products_cache" in q:
            # Internal product's variant matches the SAME queried sku -> exact (0.95).
            return [
                {
                    "merchant_id": "merch_tie",
                    "product_data": {
                        "id": "prod_tie_1",
                        "title": "Internal Serum (buy-here)",
                        "currency": "USD",
                        "price": 24.0,
                        "inventory_quantity": 5,
                        "merchant_name": "Buy-Here Store",
                        "variants": [{"id": "SKU_TIE_EXACT", "price": 24.0, "inventory_quantity": 5}],
                    },
                }
            ]
        return []

    async def fake_gate(*args, **kwargs):
        return False, type("GateStatus", (), {"blocker_anomaly_types": []})()

    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(gateway, "should_block_external_referral_runtime", fake_gate)
    monkeypatch.setattr(
        gateway, "_make_external_redirect_url", AsyncMock(return_value="https://example.com/r?token=tie")
    )

    res = client.post(
        "/agent/shop/v1/invoke",
        json={
            "operation": "offers.resolve",
            "payload": {"product": {"sku_id": "SKU_TIE_EXACT"}, "limit": 10, "market": "US", "tool": "*"},
            "metadata": {"source": "creator-agent-ui"},
        },
    )
    assert res.status_code == 200
    body = res.json()
    offers = body.get("offers") or []
    assert len(offers) >= 2, "both the exact internal and exact external offer should be present"

    assert offers[0]["purchase_route"] == "affiliate_outbound"
    external = next(o for o in offers if o["purchase_route"] == "affiliate_outbound")
    internal = next(o for o in offers if o["purchase_route"] == "internal_checkout")
    assert offers.index(external) < offers.index(internal)
    assert external["confidence"] > internal["confidence"]

    # Honest labels remain on both.
    assert internal["affiliate_url"] is None
    assert isinstance(internal["internal_checkout_items"], list)
    assert external["affiliate_url"].startswith("https://example.com/r?token=")
    assert external["internal_checkout_items"] is None


def _stock_tie_fetch_all(internal_variant: dict):
    """One exact internal row (the queried sku, confidence 0.95) and one exact, in-stock
    referral seed for the same sku (1.0) -- the same fit tier, so stock and then merit
    decide the order. The cache product is a valid StandardProduct so the
    gate exercises the same normalization path as real synced products."""

    async def fake_fetch_all(query: str, values=None):
        q = str(query)
        if "FROM external_product_seeds" in q:
            return [
                {
                    "id": "eps_stock_1",
                    "external_product_id": "ext_stock_1",
                    "market": "US",
                    "tool": "*",
                    "destination_url": "https://brand.example/products/serum",
                    "canonical_url": "https://brand.example/products/serum",
                    "domain": "brand.example",
                    "title": "Brand Serum (referral)",
                    "price_amount": 25.0,
                    "price_currency": "USD",
                    "availability": "in_stock",
                    "utm_template": None,
                    "seed_data": {
                        "snapshot": dict(_VERIFIED_CONTENT),
                        "brand": "Brand Example",
                        "variants": [
                            {
                                "variant_id": "SKU_STOCK_EXACT",
                                "title": "Brand Serum 30ml",
                                "price_amount": 25.0,
                                "price_currency": "USD",
                                "availability": "in_stock",
                            }
                        ],
                    },
                    "status": "active",
                    **_VERIFIED_DESTINATION,
                }
            ]
        if "FROM products_cache" in q:
            return [
                {
                    "merchant_id": "merch_stock",
                    "product_data": {
                        "id": "prod_stock_1",
                        "platform": "shopify",
                        "merchant_id": "merch_stock",
                        "title": "Internal Serum (buy-here)",
                        "currency": "USD",
                        "price": 24.0,
                        "merchant_name": "Buy-Here Store",
                        "variants": [{"id": "SKU_STOCK_EXACT", "title": "30ml", "price": 24.0,
                                      **internal_variant}],
                    },
                }
            ]
        return []

    return fake_fetch_all


def _post_stock_tie(monkeypatch, client, internal_variant: dict, *, limit: int,
                    commerce_surface=None) -> dict:
    import routes.agent_shop_gateway as gateway

    async def fake_gate(*args, **kwargs):
        return False, type("GateStatus", (), {"blocker_anomaly_types": []})()

    monkeypatch.setattr(gateway.database, "fetch_all", _stock_tie_fetch_all(internal_variant))
    monkeypatch.setattr(gateway, "should_block_external_referral_runtime", fake_gate)
    monkeypatch.setattr(
        gateway, "_make_external_redirect_url", AsyncMock(return_value="https://example.com/r?token=stock")
    )
    payload = {"product": {"sku_id": "SKU_STOCK_EXACT"}, "limit": limit, "market": "US", "tool": "*"}
    if commerce_surface:
        payload["commerce_surface"] = commerce_surface
    res = client.post(
        "/agent/shop/v1/invoke",
        json={"operation": "offers.resolve", "payload": payload,
              "metadata": {"source": "creator-agent-ui"}},
    )
    assert res.status_code == 200
    return res.json()


def test_relaxed_fallback_sold_out_buy_here_offer_ranks_behind_an_in_stock_referral(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """RELAXED mode (no commerce_surface): no variant passes the gate, so the handler falls back
    to variants[0] and ships a buy-here offer that cannot be bought. While internal offers were
    exempt from the stock rank, it won the equal-fit tie over the in-stock referral on
    transactability. It now prints the gate's verdict (False) and ranks behind it."""
    body = _post_stock_tie(monkeypatch, client, {"inventory_quantity": 0}, limit=10)
    offers = body.get("offers") or []
    assert [o["purchase_route"] for o in offers] == ["affiliate_outbound", "internal_checkout"]
    assert [o["in_stock"] for o in offers] == [True, False]
    # Both still ship, so the internal row is still the resolution; the order is what changed.
    assert body["resolution_mode"] == "exact_match"


def test_relaxed_fallback_sold_out_buy_here_offer_at_limit_1_reports_external_only(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """limit=1 cuts the sold-out buy-here offer, and resolution_mode is reconciled against what
    SHIPS: a response holding one referral says external_only, names no resolved_target, and
    does not claim an internal offer."""
    body = _post_stock_tie(monkeypatch, client, {"inventory_quantity": 0}, limit=1)
    offers = body.get("offers") or []
    assert [o["purchase_route"] for o in offers] == ["affiliate_outbound"]
    assert offers[0]["in_stock"] is True
    assert body["resolution_mode"] == "external_only"
    assert body.get("resolved_target") is None
    assert body["substitution_reason_codes"] == []
    assert body["metadata"]["has_internal"] is False
    assert body["metadata"]["has_external"] is True


@pytest.mark.parametrize("commerce_surface", [None, "agent_api"], ids=["relaxed", "strict"])
def test_untracked_inventory_does_not_create_a_checkout_transport_preference_at_limit_1(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, commerce_surface
) -> None:
    """A sellable internal offer remains eligible but does not outrank by source."""
    body = _post_stock_tie(
        monkeypatch, client, {"inventory_quantity": 0, "available": True},
        limit=1, commerce_surface=commerce_surface,
    )
    offers = body.get("offers") or []
    assert [o["purchase_route"] for o in offers] == ["affiliate_outbound"]
    assert offers[0]["in_stock"] is True
    assert body["resolution_mode"] == "external_only"
    assert body.get("resolved_target") is None
    assert body["metadata"]["has_internal"] is False


@pytest.mark.parametrize(
    "inventory_management, inventory_policy, expected",
    [
        pytest.param(None, "deny", True, id="untracked"),
        pytest.param("shopify", "continue", True, id="keep_selling"),
        pytest.param("shopify", "deny", False, id="tracked_sold_out"),
    ],
)
def test_shopify_variant_sellability_survives_cache_roundtrip(
    inventory_management, inventory_policy, expected
) -> None:
    import json

    from adapters.product_adapters import ShopifyProductAdapter
    from models.standard_product import StandardProduct
    from services.product_exposure_service import pick_first_eligible_variant_from_standard_product

    raw = {
        "id": 100,
        "title": "Shopify serum",
        "status": "active",
        "variants": [{
            "id": 200,
            "title": "30ml",
            "price": "24.00",
            "inventory_quantity": 0,
            "inventory_management": inventory_management,
            "inventory_policy": inventory_policy,
        }],
    }
    product = ShopifyProductAdapter.convert_to_standard(raw, merchant_id="merch_stock")
    # The sync caches product.json(); the gate then validates that JSON as StandardProduct.
    cached = json.loads(product.model_dump_json())
    revived = StandardProduct.model_validate(cached)
    assert revived.variants[0].available is expected
    assert bool(pick_first_eligible_variant_from_standard_product(cached)) is expected
    assert product.in_stock is expected


def test_offers_resolve_pure_internal_order_unchanged_end_to_end(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """Regression: with no external seeds, the resolved output is internal-only and preserves
    the source row order (no internal-only churn from the merit-first sort)."""
    import routes.agent_shop_gateway as gateway

    async def fake_fetch_all(query: str, values=None):
        q = str(query)
        if "FROM external_product_seeds" in q:
            return []
        if "FROM products_cache" in q:
            return [
                {
                    "merchant_id": "merch_a",
                    "product_data": {
                        "id": "prod_pure_a",
                        "title": "Pure Internal A",
                        "currency": "USD",
                        "price": 10.0,
                        "inventory_quantity": 4,
                        "variants": [{"id": "SKU_PURE_A", "price": 10.0, "inventory_quantity": 4}],
                    },
                },
                {
                    "merchant_id": "merch_b",
                    "product_data": {
                        "id": "prod_pure_b",
                        "title": "Pure Internal B",
                        "currency": "USD",
                        "price": 12.0,
                        "inventory_quantity": 4,
                        "variants": [{"id": "SKU_PURE_B", "price": 12.0, "inventory_quantity": 4}],
                    },
                },
            ]
        return []

    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)

    res = client.post(
        "/agent/shop/v1/invoke",
        json={
            "operation": "offers.resolve",
            "payload": {"product": {"product_id": "prod_pure_a"}, "limit": 10},
            "metadata": {"source": "creator-agent-ui"},
        },
    )
    assert res.status_code == 200
    body = res.json()
    offers = body.get("offers") or []
    assert offers, "should return at least one internal offer"
    assert all(o["purchase_route"] == "internal_checkout" for o in offers)
    # Source row order (merch_a before merch_b) is preserved.
    sellers_or_ids = [str((o.get("source") or {}).get("product_id") or "") for o in offers]
    assert sellers_or_ids[0] == "prod_pure_a"


# ---------------------------------------------------------------------------
# T1 — attached-seed mainline matches the STORAGE format (prod::…), never pipe.
# Regression for the confirmed dead path in _fetch_attached_seed_rows
# (docs/IDENTITY_REFERENCE.md "Trap T1"; ADR-009 §Prerequisite fix). The existing
# offers.resolve tests mock fetch_all by query STRING and return canned rows
# regardless of the WHERE params, so they never exercised the match-key format —
# which is exactly how the pipe-vs-prod:: bug survived. These tests SIMULATE the SQL
# match so the key construction is actually load-bearing.
# ---------------------------------------------------------------------------


def _like_to_regex(pattern: str) -> "re.Pattern[str]":
    """Translate a SQL ``LIKE ... ESCAPE '\\'`` pattern to an anchored regex."""
    out: list[str] = []
    i = 0
    while i < len(pattern):
        c = pattern[i]
        if c == "\\" and i + 1 < len(pattern):
            out.append(re.escape(pattern[i + 1]))
            i += 2
            continue
        if c == "%":
            out.append(".*")
        elif c == "_":
            out.append(".")
        else:
            out.append(re.escape(c))
        i += 1
    return re.compile("^" + "".join(out) + "$")


def _attached_query_matches(stored: dict, params: dict) -> bool:
    """Replay the _fetch_attached_seed_rows WHERE clause against one stored seed:
    ``attached_product_key LIKE :attached_prefix AND (pid clauses OR variant clauses)``.

    pid params (``attached_pid_*``) match ``attached_product_key`` as LIKE/equality;
    variant params (``attached_sku_*``) match ``attached_variant_id`` by equality.
    """
    apk = str(stored.get("attached_product_key") or "")
    avid = str(stored.get("attached_variant_id") or "")
    prefix = params.get("attached_prefix")
    if not prefix or not _like_to_regex(prefix).match(apk):
        return False
    for key, value in params.items():
        if key.startswith("attached_pid_") and _like_to_regex(str(value)).match(apk):
            return True
        if key.startswith("attached_sku_") and str(value) == avid:
            return True
    return False


_STORAGE_SEED = {
    "id": "eps_storage_1",
    "external_product_id": "ext_storage_1",
    "market": "US",
    "tool": "*",
    "destination_url": "https://brand.example/products/thing",
    "canonical_url": "https://brand.example/products/thing",
    "domain": "brand.example",
    "title": "Storage Format Offer",
    "price_amount": 42.0,
    "price_currency": "USD",
    "availability": "in_stock",
    "utm_template": None,
    # REAL prod:: storage-format key (make_catalog_product_key(merch_x, shopify, 123)).
    "attached_product_key": "prod::merch_x::shopify::123",
    "attached_variant_id": "var_9",
    "seed_data": {
        "snapshot": dict(_VERIFIED_CONTENT),
        "brand": "Brand Example",
        "variants": [
            {
                "variant_id": "var_9",
                "title": "Variant Nine",
                "price_amount": 42.0,
                "price_currency": "USD",
                "availability": "in_stock",
            }
        ],
    },
    "status": "active",
                    **_VERIFIED_DESTINATION,
}


def test_fetch_attached_seed_matches_storage_format_key(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """POSITIVE: a seed whose attached_product_key is the REAL prod:: storage form is
    matched by _fetch_attached_seed_rows when the caller passes the raw platform ids
    (product '123', variant 'var_9'). If the handler built pipe-format keys (the bug),
    the simulated SQL match would find nothing and no external offer would surface."""
    import routes.agent_shop_gateway as gateway

    captured: dict = {}

    async def fake_fetch_all(query: str, values=None):
        q = str(query)
        if "FROM external_product_seeds" in q and "attached_product_key IS NOT NULL" in q and "attached_prefix" in q:
            captured["attached_params"] = dict(values or {})
            return [dict(_STORAGE_SEED)] if _attached_query_matches(_STORAGE_SEED, values or {}) else []
        if "FROM external_product_seeds" in q:
            return []  # fuzzy must not be needed
        if "FROM products_cache" in q:
            return []  # external-only; no internal offer
        return []

    async def fake_gate(*args, **kwargs):
        return False, type("GateStatus", (), {"blocker_anomaly_types": []})()

    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(gateway, "should_block_external_referral_runtime", fake_gate)
    monkeypatch.setattr(gateway, "_make_external_redirect_url", AsyncMock(return_value="https://example.com/r?token=storage"))

    res = client.post(
        "/agent/shop/v1/invoke",
        json={
            "operation": "offers.resolve",
            "payload": {
                "product": {"product_id": "123", "sku_id": "var_9", "merchant_id": "merch_x"},
                "limit": 10,
                "market": "US",
                "tool": "*",
            },
            "metadata": {"source": "creator-agent-ui"},
        },
    )
    assert res.status_code == 200
    body = res.json()
    offers = body.get("offers") or []
    external = [o for o in offers if o.get("purchase_route") == "affiliate_outbound"]
    assert external, "the storage-format attached seed must surface via the attached-ref mainline"
    assert external[0]["source"]["external_product_id"] == "ext_storage_1"

    metadata = body.get("metadata") or {}
    assert any(
        str(s.get("source")) == "external_product_seeds"
        and str(s.get("query")) == "external_seed_by_attached_ref"
        for s in (metadata.get("sources") or [])
    ), "the match must be labeled as the attached-ref mainline, not fuzzy"

    # Format pin: the match keys the handler built are prod:: storage form, never pipe.
    params = captured.get("attached_params") or {}
    assert params, "the attached-ref query must have run"
    assert str(params["attached_prefix"]).startswith("prod::merch")
    for key, value in params.items():
        if key.startswith("attached_pid_"):
            assert str(value).startswith("prod::"), f"{key}={value!r} must be prod:: storage form"
        if key != "limit":
            assert "|" not in str(value), f"no pipe-format key may be built: {key}={value!r}"


def test_fetch_attached_seed_pipe_format_key_finds_nothing(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """NEGATIVE (pins the storage format): a seed stored in the legacy PIPE form is NOT
    matched by the (now storage-format) match keys — reproducing the exact prod fact
    (8,004 prod:: rows match, 0 pipe rows). It must not surface via the attached-ref path."""
    import routes.agent_shop_gateway as gateway

    pipe_seed = dict(_STORAGE_SEED, id="eps_pipe_1", attached_product_key="merch_x|shopify|123")
    saw_fuzzy = {"ran": False}

    async def fake_fetch_all(query: str, values=None):
        q = str(query)
        if "FROM external_product_seeds" in q and "attached_product_key IS NOT NULL" in q and "attached_prefix" in q:
            # Simulate matching the storage-format params against a PIPE-stored seed.
            return [dict(pipe_seed)] if _attached_query_matches(pipe_seed, values or {}) else []
        if "FROM external_product_seeds" in q:
            saw_fuzzy["ran"] = True
            return []  # fuzzy also finds nothing in this test
        if "FROM products_cache" in q:
            return []
        return []

    async def fake_gate(*args, **kwargs):
        return False, type("GateStatus", (), {"blocker_anomaly_types": []})()

    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(gateway, "should_block_external_referral_runtime", fake_gate)
    monkeypatch.setattr(gateway, "_make_external_redirect_url", AsyncMock(return_value="https://example.com/r?token=pipe"))

    res = client.post(
        "/agent/shop/v1/invoke",
        json={
            "operation": "offers.resolve",
            "payload": {
                "product": {"product_id": "123", "sku_id": "var_9", "merchant_id": "merch_x"},
                "limit": 10,
                "market": "US",
                "tool": "*",
            },
            "metadata": {"source": "creator-agent-ui"},
        },
    )
    assert res.status_code == 200
    body = res.json()
    offers = body.get("offers") or []
    assert not [o for o in offers if o.get("purchase_route") == "affiliate_outbound"], (
        "a pipe-format attached_product_key must NOT match the storage-format mainline"
    )
    assert saw_fuzzy["ran"], "control: the fuzzy path still ran (the pipe seed simply matched nothing)"


def test_fetch_attached_seed_fuzzy_surfacing_is_observable_mainline_miss(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    """OBSERVABILITY: when the fuzzy path surfaces a seed that HAS a storage-format
    attached_product_key for a (merchant, pid) the attached-ref mainline actually
    searched, that is a mainline MISS — it must be logged (attached_seed_mainline_miss)
    and stamped on the source metadata, while the offer is still delivered honestly."""
    import routes.agent_shop_gateway as gateway

    async def fake_fetch_all(query: str, values=None):
        q = str(query)
        if "FROM external_product_seeds" in q and "attached_product_key IS NOT NULL" in q and "attached_prefix" in q:
            return []  # simulate a residual attached-ref gap
        if "FROM external_product_seeds" in q and "external_product_id =" in q:
            return [dict(_STORAGE_SEED, id="eps_miss_1")]  # fuzzy surfaces the attached seed
        if "FROM external_product_seeds" in q:
            return []
        if "FROM products_cache" in q:
            return []
        return []

    async def fake_gate(*args, **kwargs):
        return False, type("GateStatus", (), {"blocker_anomaly_types": []})()

    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(gateway, "should_block_external_referral_runtime", fake_gate)
    monkeypatch.setattr(gateway, "_make_external_redirect_url", AsyncMock(return_value="https://example.com/r?token=miss"))

    with caplog.at_level(logging.WARNING):
        res = client.post(
            "/agent/shop/v1/invoke",
            json={
                "operation": "offers.resolve",
                "payload": {
                    "product": {"product_id": "123", "sku_id": "var_9", "merchant_id": "merch_x"},
                    "limit": 10,
                    "market": "US",
                    "tool": "*",
                },
                "metadata": {"source": "creator-agent-ui"},
            },
        )
    assert res.status_code == 200
    body = res.json()

    # Honest delivery: the offer still surfaces.
    offers = body.get("offers") or []
    assert [o for o in offers if o.get("purchase_route") == "affiliate_outbound"], "the offer must still be delivered"

    # Observable: a distinct WARNING fired naming the missed seed.
    miss_records = [r for r in caplog.records if r.message == "attached_seed_mainline_miss"]
    assert miss_records, "the fuzzy surfacing of an attached seed must emit a mainline-miss warning"
    assert "eps_miss_1" in (getattr(miss_records[0], "seed_ids", []) or [])

    # Truthful label + stamped metadata so telemetry can alarm on the fuzzy:attached ratio.
    metadata = body.get("metadata") or {}
    seed_source = next(
        (s for s in (metadata.get("sources") or []) if str(s.get("source")) == "external_product_seeds"),
        None,
    )
    assert seed_source is not None
    assert str(seed_source.get("query")) == "external_seed_by_fuzzy_ref"
    assert "eps_miss_1" in (seed_source.get("mainline_miss_seed_ids") or [])


# ---------------------------------------------------------------------------
# ADR-009 ratified decision 1 (no-fallback) — offers key on product_group_id
# UNCONDITIONALLY. canonical_ref is `pg:…` or ABSENT (honest
# `no_canonical_identity`), never a merchant-scoped `pc:{merchant}:{platform}:
# {pid}` substitute.
# ---------------------------------------------------------------------------


def _iter_strings(obj):
    """Yield every string anywhere inside a JSON-shaped payload."""
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            yield from _iter_strings(k)
            yield from _iter_strings(v)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            yield from _iter_strings(item)


def test_offers_resolve_grouped_product_keys_on_pg_and_reports_resolved(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """A product WITH a product_group_members row resolves with canonical_ref ==
    `pg:<gid>` and mapping.canonical_identity_status == 'resolved'."""
    import routes.agent_shop_gateway as gateway

    group_id = "pg_32de31827aded89c8d0339895b6a2786"

    async def fake_fetch_all(query: str, values=None):
        q = str(query)
        if "FROM external_product_seeds" in q:
            return []
        if "FROM product_group_members" in q:
            return [
                {
                    "product_group_id": group_id,
                    "merchant_id": "merch_grp",
                    "platform": "shopify",
                    "platform_product_id": "prod_grp_1",
                    "is_primary": True,
                }
            ]
        if "FROM products_cache" in q:
            return [
                {
                    "merchant_id": "merch_grp",
                    "platform": "shopify",
                    "platform_product_id": "prod_grp_1",
                    "product_data": {
                        "id": "prod_grp_1",
                        "title": "Grouped Product",
                        "currency": "USD",
                        "price": 18.0,
                        "inventory_quantity": 7,
                        "variants": [{"id": "SKU_GRP_1", "price": 18.0, "inventory_quantity": 7}],
                        "merchant_name": "Grouped Store",
                    },
                }
            ]
        return []

    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)

    res = client.post(
        "/agent/shop/v1/invoke",
        json={
            "operation": "offers.resolve",
            "payload": {"product": {"product_id": "prod_grp_1"}, "limit": 10},
            "metadata": {"source": "creator-agent-ui"},
        },
    )
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "success"
    assert body.get("offers"), "should return the internal offer"

    mapping = body.get("mapping") or {}
    assert mapping.get("canonical_ref") == f"pg:{group_id}"
    assert mapping.get("canonical_product_group_id") == group_id
    assert mapping.get("canonical_identity_status") == "resolved"
    assert body.get("canonical_product_ref") == f"pg:{group_id}"
    canonical_product = mapping.get("canonical_product") or {}
    assert canonical_product.get("product_group_id") == group_id


def test_offers_resolve_ungrouped_product_is_honest_absent_never_pc(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """A product with NO group membership yields canonical_ref None and
    canonical_identity_status == 'no_canonical_identity' — and NOTHING in the
    mapping payload carries a merchant-scoped `pc:` ref (the removed fallback
    must not resurface anywhere, including nested candidates/sources)."""
    import routes.agent_shop_gateway as gateway

    async def fake_fetch_all(query: str, values=None):
        q = str(query)
        if "FROM external_product_seeds" in q:
            return []
        if "FROM product_group_members" in q:
            return []  # pg-NULL product: no membership row anywhere
        if "FROM products_cache" in q:
            return [
                {
                    "merchant_id": "merch_nogroup",
                    "platform": "shopify",
                    "platform_product_id": "prod_nogroup_1",
                    "product_data": {
                        "id": "prod_nogroup_1",
                        "title": "Ungrouped Product",
                        "currency": "USD",
                        "price": 22.0,
                        "inventory_quantity": 4,
                        "variants": [{"id": "SKU_NOGRP_1", "price": 22.0, "inventory_quantity": 4}],
                        "merchant_name": "Ungrouped Store",
                    },
                }
            ]
        return []

    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)

    res = client.post(
        "/agent/shop/v1/invoke",
        json={
            "operation": "offers.resolve",
            "payload": {"product": {"product_id": "prod_nogroup_1"}, "limit": 10},
            "metadata": {"source": "creator-agent-ui"},
        },
    )
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "success"
    assert body.get("offers"), "the offer itself is still served — only the canonical ref is absent"

    mapping = body.get("mapping") or {}
    assert mapping.get("canonical_ref") is None
    assert mapping.get("canonical_identity_status") == "no_canonical_identity"
    assert "canonical_product_ref" not in body

    # The banned fallback must not resurface ANYWHERE in the mapping payload —
    # not in candidates, canonical_product, targets, or any nested string.
    pc_strings = [s for s in _iter_strings(mapping) if s.startswith("pc:")]
    assert pc_strings == [], f"merchant-scoped pc: refs must never be minted: {pc_strings}"
    # Belt-and-braces: nor anywhere else in the response body.
    pc_strings_body = [s for s in _iter_strings(body) if s.startswith("pc:")]
    assert pc_strings_body == [], f"pc: ref leaked outside mapping: {pc_strings_body}"


def test_the_cart_id_reaching_the_builder_is_the_evidenced_one_not_the_sku(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """THE WIRE BETWEEN IDENTITY AND BUILDER, which nothing covered.

    `_external_seed_redirect_identity` is tested, and `_make_external_redirect_url` is
    tested, but every seed call site reaches the builder through a monkeypatched AsyncMock
    that discards its kwargs — so the argument connecting them was unverified at three of
    four production call sites. Round-6 review demonstrated the consequence: reinstating the
    round-5 P0 verbatim (`cart_variant_id=redirect_identity.get("variant_id")`) left the
    whole suite GREEN.

    This records the real call. The seed below is the dangerous shape: storefront evidence
    present, and an all-digit SKU on the seed variant — the combination that used to build a
    cart for a product Shopify never had under that id.
    """
    import routes.agent_shop_gateway as gateway

    async def fake_fetch_all(query: str, values=None):
        if "FROM external_product_seeds" in str(query):
            return [
                {
                    "id": "eps_wire",
                    "external_product_id": "ext_wire",
                    "market": "US",
                    "tool": "*",
                    "destination_url": "https://brand.com/products/serum",
                    "canonical_url": "https://brand.com/products/serum",
                    "domain": "brand.com",
                    "title": "Serum",
                    "price_amount": 19.0,
                    "price_currency": "USD",
                    "availability": "in_stock",
                    "utm_template": None,
                    "seed_data": {
                        "brand": "Brand",
                        "snapshot": {
                            **_VERIFIED_CONTENT,
                            "storefront_platform": "shopify",
                            "storefront_platform_source": "products_js_v1",
                            "variants": [
                                {
                                    # all-digit SKU: passes extract_shopify_numeric_variant_id
                                    # by shape, but is NOT a Shopify-issued variant id
                                    "variant_id": "80072940",
                                    "shopify_variant_id": "41234567890123",
                                    "title": "30ml",
                                    "price_amount": 19.0,
                                    "price_currency": "USD",
                                    "availability": "in_stock",
                                }
                            ],
                        },
                    },
                    "status": "active",
                    **_VERIFIED_DESTINATION,
                }
            ]
        return []

    seen: dict = {}

    async def recording_builder(**kwargs):
        seen.update(kwargs)
        return "https://example.com/r?token=test"

    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(gateway, "_make_external_redirect_url", recording_builder)

    res = client.post(
        "/agent/shop/v1/invoke",
        json={
            "operation": "offers.resolve",
            "payload": {"product": {"sku_id": "80072940"}, "limit": 10, "market": "US", "tool": "*"},
            "metadata": {"source": "creator-agent-ui"},
        },
    )
    assert res.status_code == 200, res.text

    assert seen, "the redirect builder was never reached — this test would prove nothing"
    assert "cart_variant_id" in seen, "the required argument must actually be threaded"
    assert seen["cart_variant_id"] == "41234567890123", (
        "the cart must use the STAMPED id; passing variant_id here is the round-5 P0"
    )
    assert seen.get("variant_id") != seen["cart_variant_id"], (
        "attribution and the cart are different channels — if they are equal here the "
        "fixture no longer exercises the divergence this test exists for"
    )


def _seed_row_for_exec_spec(*, evidence: bool):
    snapshot = {**_VERIFIED_CONTENT,
                "variants": [{"variant_id": "SKU-1", "title": "30ml",
                              "price_amount": 19.0, "price_currency": "USD",
                              "availability": "in_stock"}]}
    if evidence:
        snapshot["storefront_platform"] = "shopify"
        snapshot["storefront_platform_source"] = "products_js_v1"
        snapshot["variants"][0]["shopify_variant_id"] = "41234567890123"
    return {
        "id": "eps_spec", "external_product_id": "ext_spec", "market": "US", "tool": "*",
        "destination_url": "https://brand.com/products/serum",
        "canonical_url": "https://brand.com/products/serum",
        "domain": "brand.com", "title": "Serum", "price_amount": 19.0,
        "price_currency": "USD", "availability": "in_stock", "utm_template": None,
        "seed_data": {"brand": "Brand", "snapshot": snapshot}, "status": "active",
                    **_VERIFIED_DESTINATION,
    }


@pytest.mark.parametrize("evidence,expected", [(True, True), (False, False)])
def test_cart_prefilled_tells_the_agent_what_the_link_actually_does(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, evidence: bool, expected: bool
) -> None:
    """EXECUTION SPEC v0. `affiliate_url` resolves either to a pre-filled cart or a bare PDP,
    and the agent could not tell which — the decision lived inside the redirect builder,
    was stamped into the signed token as `join_mode`, and was never returned.

    The flag must track what the LINK does, so both are asserted from the same request: a
    claim that can drift from the URL it describes is worse than no claim.
    """
    import routes.agent_shop_gateway as gateway

    async def fake_fetch_all(query: str, values=None):
        if "FROM external_product_seeds" in str(query):
            return [_seed_row_for_exec_spec(evidence=evidence)]
        return []

    real_builder = gateway._make_external_redirect_url
    built: dict = {}

    async def recording_builder(**kwargs):
        url = await real_builder(**kwargs)
        # decode the signed token to see the destination the buyer would actually reach
        import base64
        import json as _json
        from urllib.parse import parse_qs, urlparse

        tok = parse_qs(urlparse(url).query)["token"][0].split(".")[0]
        payload = _json.loads(base64.urlsafe_b64decode(tok + "=" * ((4 - len(tok) % 4) % 4)))
        built["dest"] = payload["dest"]
        return url

    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(gateway, "_make_external_redirect_url", recording_builder)
    monkeypatch.setattr(gateway, "get_allowed_domains_for_market",
                        AsyncMock(return_value=["brand.com"]))

    res = client.post(
        "/agent/shop/v1/invoke",
        json={
            "operation": "offers.resolve",
            "payload": {"product": {"sku_id": "SKU-1"}, "limit": 10, "market": "US", "tool": "*"},
            "metadata": {"source": "creator-agent-ui"},
        },
    )
    assert res.status_code == 200, res.text
    offers = [o for o in (res.json().get("offers") or [])
              if o.get("purchase_route") == "affiliate_outbound"]
    assert offers, "the external offer must be returned for this to prove anything"

    assert offers[0]["cart_prefilled"] is expected
    # and the flag agrees with the link it describes
    assert built, "the real builder was never reached"
    assert ("/cart/" in built["dest"]) is expected, built["dest"]


# ---------------------------------------------------------------------------
# cart_prefilled vs the warm-handoff click lane
#
# `cart_prefilled: false` is a POSITIVE claim relayed to a buyer ("this link lands on a
# product page, you pick the variant yourself"). The warm-handoff lane on `GET /r` can land
# that same buyer in a prefilled cart, and its eligibility fires on exactly the cold
# population — so an unguarded `false` is a statement we already sent and cannot correct.
# The field is a tri-state (PIVOTA-Agent #2082); these prove the `false` leg is only emitted
# where it is PROVABLE, and that `true` is never collateral damage.
# See docs/runbooks/outbound_warm_handoff_rollout.md.
# ---------------------------------------------------------------------------

_WARM_HUMAN_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


@pytest.fixture
def warm_lane(monkeypatch: pytest.MonkeyPatch):
    """The warm canary as deployed (flag on, key set, brand allowlist) — prod posture.

    Also swaps in a throwaway anonymous-invoke rate-limit store. That counter is
    module-level and keyed on the shared "testclient" IP with a 60/min ceiling, so a
    test that spends from it silently starves whatever runs later in the same minute —
    adding these tests tripped a 429 in test_pdp_resolution_stability's 30-call loop.
    Replacing the dict (rather than clearing it) isolates in both directions.
    """
    import routes.agent_shop_gateway as gateway
    from config.settings import settings as app_settings

    monkeypatch.setattr(gateway, "_INVOKE_ANON_IP_LIMIT_STORE", {})
    monkeypatch.setattr(app_settings, "outbound_warm_handoff_enabled", True)
    monkeypatch.setattr(app_settings, "outbound_warm_handoff_internal_key", "test-key")
    monkeypatch.setattr(app_settings, "outbound_warm_handoff_brands_raw", "brand.com")
    monkeypatch.setattr(app_settings, "outbound_warm_handoff_rollout_pct", 0)
    return app_settings


def _resolve_exec_spec_offer(
    monkeypatch: pytest.MonkeyPatch,
    client: TestClient,
    *,
    evidence: bool,
    row_overrides: dict = None,
    allowed_domains: list = None,
    product: dict = None,
    payload_extra: dict = None,
) -> dict:
    """One external offer for the exec-spec fixture, through the real route.

    Named (`sku_id: SKU-1`) by default. `product=_PRODUCT_GRAIN` asks for the listing instead,
    which the warm-lane claim tests need: a NAMED variant's cartless link is signed
    `variant_declined` and never warmed (a handle-only click-time cart would be a guess at the
    variant), so only a product-grain link is the cold population the lane upgrades."""
    import routes.agent_shop_gateway as gateway

    row = _seed_row_for_exec_spec(evidence=evidence)
    row.update(row_overrides or {})

    async def fake_fetch_all(query: str, values=None):
        if "FROM external_product_seeds" in str(query):
            return [row]
        return []

    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(gateway, "get_allowed_domains_for_market",
                        AsyncMock(return_value=allowed_domains or ["brand.com"]))
    res = client.post(
        "/agent/shop/v1/invoke",
        json={
            "operation": "offers.resolve",
            "payload": {"product": product or {"sku_id": "SKU-1"}, "limit": 10, "market": "US",
                        "tool": "*", **(payload_extra or {})},
            "metadata": {"source": "creator-agent-ui"},
        },
    )
    assert res.status_code == 200, res.text
    offers = [o for o in (res.json().get("offers") or [])
              if o.get("purchase_route") == "affiliate_outbound"]
    assert offers, "the external offer must be returned for this to prove anything"
    return offers[0]


#: The listing, not a named variant -- see `_resolve_exec_spec_offer`.
_PRODUCT_GRAIN = {"product_id": "ext_spec"}


def _token_of(offer: dict) -> str:
    from urllib.parse import parse_qs, urlparse

    token = parse_qs(urlparse(offer["affiliate_url"]).query).get("token", [""])[0]
    assert token, f"no signed token on the affiliate_url: {offer.get('affiliate_url')!r}"
    return token


def test_cart_prefilled_is_null_not_false_when_the_warm_lane_could_contradict_it(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, warm_lane
) -> None:
    """The defect: a cold PDP offer on a warm-eligible brand must NOT claim `false`.

    Without the guard this is `False` — and the buyer lands in a prefilled cart anyway.
    """
    offer = _resolve_exec_spec_offer(monkeypatch, client, evidence=False, product=_PRODUCT_GRAIN)
    assert "cart_prefilled" in offer, "the field must still be present — null is a STATE, not an omission"
    assert offer["cart_prefilled"] is None, (
        "a `false` here is a claim the warm-handoff lane can contradict after the answer "
        "was sent; the honest tri-state answer is null/unknown"
    )


def test_cart_prefilled_true_is_never_downgraded_by_warm_eligibility(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, warm_lane
) -> None:
    """One-sided exposure: the warm lane only ever BUILDS a cart, so `true` stays `true`.

    Guards the over-correction — blanket-nulling on an eligible host would destroy the
    field's whole purpose for the offers that CAN answer it.
    """
    offer = _resolve_exec_spec_offer(monkeypatch, client, evidence=True)
    assert offer["cart_prefilled"] is True


def test_cart_prefilled_false_survives_when_the_host_is_not_warm_eligible(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, warm_lane
) -> None:
    """`false` is still emitted where it is PROVABLE — here, a brand outside the allowlist."""
    monkeypatch.setattr(warm_lane, "outbound_warm_handoff_brands_raw", "someone-else.com")
    offer = _resolve_exec_spec_offer(monkeypatch, client, evidence=False)
    assert offer["cart_prefilled"] is False, (
        "an offer the warm lane can never touch must keep its claim — otherwise the guard "
        "is a blanket null and the field says nothing"
    )


def test_cart_prefilled_false_survives_when_the_lane_is_off(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, warm_lane
) -> None:
    monkeypatch.setattr(warm_lane, "outbound_warm_handoff_enabled", False)
    offer = _resolve_exec_spec_offer(monkeypatch, client, evidence=False)
    assert offer["cart_prefilled"] is False


def test_cart_prefilled_false_survives_when_the_internal_key_is_unset(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, warm_lane
) -> None:
    """The lane fail-closes without a key even with the flag on — so `false` holds."""
    monkeypatch.setattr(warm_lane, "outbound_warm_handoff_internal_key", None)
    offer = _resolve_exec_spec_offer(monkeypatch, client, evidence=False)
    assert offer["cart_prefilled"] is False


@pytest.mark.parametrize("pct,expected", [(0, False), (100, None)])
def test_cart_prefilled_tracks_the_percentage_rollout(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, warm_lane, pct: int, expected
) -> None:
    """With an empty allowlist the rollout pct decides — and the claim must follow it."""
    monkeypatch.setattr(warm_lane, "outbound_warm_handoff_brands_raw", "")
    monkeypatch.setattr(warm_lane, "outbound_warm_handoff_rollout_pct", pct)
    offer = _resolve_exec_spec_offer(monkeypatch, client, evidence=False, product=_PRODUCT_GRAIN)
    assert offer["cart_prefilled"] is expected


def test_cart_prefilled_agrees_with_the_click_lane_on_the_SAME_token(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, warm_lane
) -> None:
    """The INTERPRETATION must hold: `cart_prefilled is None` exactly when the click lane
    would find the link eligible, evaluated on the token the offer actually carries.

    Deliberately NOT the token-identity guarantee — this test cannot give it. A substituted
    token only changes the answer when the two happen to land in different buckets, so
    measured against a fabricated-token mutant this assertion kills it 3-4 times in 12. Token
    identity is pinned deterministically by
    test_the_token_we_evaluate_is_the_token_we_hand_out; this test covers the mapping from
    eligibility to tri-state, which that one does not.
    """
    from services.outbound_warm_handoff import evaluate_warm_eligibility

    monkeypatch.setattr(warm_lane, "outbound_warm_handoff_brands_raw", "")
    monkeypatch.setattr(warm_lane, "outbound_warm_handoff_rollout_pct", 50)
    offer = _resolve_exec_spec_offer(monkeypatch, client, evidence=False, product=_PRODUCT_GRAIN)

    click_eligible, reason = evaluate_warm_eligibility(
        dest=_dest_of(offer),
        user_agent=_WARM_HUMAN_UA,
        token=_token_of(offer),
        ctx=_ctx_of(offer),
        settings=warm_lane,
    )
    assert reason in {"rollout", "control"}, (
        f"the fixture no longer exercises the token-keyed bucket (reason={reason}) — "
        "this test would prove nothing about token parity"
    )
    assert (offer["cart_prefilled"] is None) is click_eligible, (
        "resolve time and click time disagreed about the SAME token: the claim we send is "
        f"cart_prefilled={offer['cart_prefilled']!r} but the click lane says "
        f"eligible={click_eligible} ({reason})"
    )


def _dest_of(offer: dict) -> str:
    """The destination the buyer actually reaches, decoded from the signed token."""
    return str(_payload_of(offer)["dest"])


def _payload_of(offer: dict) -> dict:
    import base64
    import json as _json

    tok = _token_of(offer).split(".")[0]
    return _json.loads(base64.urlsafe_b64decode(tok + "=" * ((4 - len(tok) % 4) % 4)))


def _ctx_of(offer: dict) -> dict:
    """The signed ctx the CLICK path would read off this exact token.

    Passing the real ctx (not `{}`) is what keeps the parity test below honest: eligibility
    now reads `join_mode` from it, so an empty dict would compare the click lane against
    inputs it never sees.
    """
    ctx = _payload_of(offer).get("ctx")
    return ctx if isinstance(ctx, dict) else {}


def test_a_null_claim_is_warranted_because_the_click_really_does_land_in_a_cart(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, warm_lane
) -> None:
    """End-to-end, both layers in one test: resolve says "unknown", and the very link it
    handed out then 302s the buyer into a prefilled cart.

    This is the test that would have caught the defect. Asserting the field in isolation
    cannot: `false` looks perfectly reasonable until you follow the link it describes.
    """
    import routes.outbound_links as outbound_routes
    import services.outbound_warm_handoff as warm

    warm.memo_clear()
    offer = _resolve_exec_spec_offer(monkeypatch, client, evidence=False, product=_PRODUCT_GRAIN)
    assert offer["cart_prefilled"] is None

    cart_url = "https://brand.myshopify.com/cart/c/abc123?key=k"

    async def _fake_resolve(**kwargs):
        return {"continue_url": cart_url, "cart_id": "c_1"}

    async def _fake_log(**kwargs):
        return None

    monkeypatch.setattr(outbound_routes, "resolve_warm_handoff", _fake_resolve)
    monkeypatch.setattr(outbound_routes, "log_outbound_click", _fake_log)
    try:
        res = client.get(
            "/r",
            params={"token": _token_of(offer)},
            headers={"user-agent": _WARM_HUMAN_UA},
            follow_redirects=False,
        )
        assert res.status_code == 302, res.text
        assert res.headers["location"] == cart_url, (
            "the buyer landed in a prefilled cart — had the offer claimed "
            "cart_prefilled=false, that answer was already sent and now wrong"
        )
    finally:
        warm.memo_clear()


def test_cart_url_is_load_bearing_for_the_cart_verdict(
    monkeypatch: pytest.MonkeyPatch, warm_lane
) -> None:
    """`cart_url` — the decision compose_attributed_destinations already made — is what
    drives the `True` leg, and it must be READ rather than re-derived.

    Same warm-eligible host in both calls, so only `cart_url` differs: a `True` here proves
    the cart leg short-circuits before the warm guard, and the `None` proves the guard runs
    when there is no cart.
    """
    import routes.agent_shop_gateway as gateway

    kwargs = dict(
        destination_url="https://brand.com/products/serum",
        redirect_url="https://api.example.com/r?token=t",
    )
    assert gateway._cart_prefilled_claim(cart_url="https://brand.com/cart/41234567890123:1",
                                         **kwargs) is True
    assert gateway._cart_prefilled_claim(cart_url=None, **kwargs) is None
    monkeypatch.setattr(warm_lane, "outbound_warm_handoff_enabled", False)
    assert gateway._cart_prefilled_claim(cart_url=None, **kwargs) is False


def test_cart_prefilled_says_unknown_when_the_token_cannot_be_recovered(
    monkeypatch: pytest.MonkeyPatch, warm_lane
) -> None:
    """Defensive leg of _cart_prefilled_claim, asserted directly.

    The rollout bucket is keyed on the token, so a link we cannot read a token back out of
    makes `false` unprovable. Unknown beats a guess.

    Pinned on the ROLLOUT branch (empty allowlist), because that is the only configuration
    where the guard changes the answer: `rollout_bucket` refuses every token at pct=0, so
    without the guard a token-less link confidently answers `false`. Asserting this against
    an allowlisted brand instead would pass with the guard deleted — eligibility answers
    `None` there on the host alone, and the test would prove nothing.
    """
    import routes.agent_shop_gateway as gateway

    monkeypatch.setattr(warm_lane, "outbound_warm_handoff_brands_raw", "")
    monkeypatch.setattr(warm_lane, "outbound_warm_handoff_rollout_pct", 0)
    kwargs = dict(
        cart_url=None,
        destination_url="https://brand.com/products/serum",
        redirect_url="https://api.example.com/r",  # no token param at all
    )
    assert gateway._cart_prefilled_claim(**kwargs) is None, (
        "without a token the pct branch cannot be evaluated, so `false` is not provable"
    )
    # A real token in the same configuration IS provable, and answers `false`.
    from services.outbound_links_service import make_redirect_token

    token = make_redirect_token({"market": "US", "tool": "*",
                                 "dest": "https://brand.com/products/serum", "ctx": {}})
    assert gateway._cart_prefilled_claim(
        **{**kwargs, "redirect_url": f"https://api.example.com/r?token={token}"}
    ) is False, "the guard must be about the MISSING token, not a blanket null"
    # And with the lane off there is nothing to be unknown about.
    monkeypatch.setattr(warm_lane, "outbound_warm_handoff_enabled", False)
    assert gateway._cart_prefilled_claim(**kwargs) is False


def test_the_token_we_evaluate_is_the_token_we_hand_out(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, warm_lane
) -> None:
    """The rollout bucket is a stable hash of the token, so the claim is only sound if the
    token weighed at resolve time is the one the click will actually carry.

    Asserted by identity, not by outcome: re-minting or fabricating a token still yields a
    plausible boolean that agrees with the click roughly half the time, so an outcome-only
    test detects it as a COIN FLIP. (Measured: a `token="fabricated"` mutant passed the
    outcome test on the first run.)
    """
    import routes.agent_shop_gateway as gateway

    real = gateway.could_upgrade_at_click_time
    seen: dict = {}

    def spy(**kwargs):
        seen.update(kwargs)
        return real(**kwargs)

    monkeypatch.setattr(gateway, "could_upgrade_at_click_time", spy)
    monkeypatch.setattr(warm_lane, "outbound_warm_handoff_brands_raw", "")
    monkeypatch.setattr(warm_lane, "outbound_warm_handoff_rollout_pct", 50)

    # A host/path no other fixture uses. Against the shared default a hardcoded
    # `dest="https://brand.com/products/serum"` at the call site passes, because every
    # fixture in this file happens to equal that literal.
    distinctive = "https://brand.com/products/uniquely-named-fixture-sku"
    offer = _resolve_exec_spec_offer(
        monkeypatch, client, evidence=False,
        row_overrides={"canonical_url": distinctive, "destination_url": distinctive},
    )
    assert seen, "the eligibility predicate was never consulted — this test proves nothing"
    assert seen["token"] == _token_of(offer), (
        "resolve time weighed a DIFFERENT token than the buyer's link carries; the rollout "
        "bucket, and therefore the claim, is decided on the wrong input"
    )
    assert seen["dest"] == distinctive, (
        "the predicate was handed a different URL than the link was built from"
    )


def test_redirect_token_is_recovered_byte_identically(client: TestClient) -> None:
    """No percent-decoding gap between the link we write and the token `GET /r` receives."""
    import routes.agent_shop_gateway as gateway
    from services.outbound_links_service import make_redirect_token

    token = make_redirect_token({"market": "US", "tool": "*", "dest": "https://brand.com/x", "ctx": {}})
    assert "." in token and "=" not in token, "fixture no longer resembles a real token"
    assert gateway._redirect_token_from_url(f"https://api.example.com/r?token={token}") == token
    # It must key on `token=` specifically, not "the first param" or "anything with an =".
    # Without these two rows a selector of `item.startswith("t")`, `"=" in item`, or
    # "return the first value" passes — every other fixture URL carries a single param.
    assert gateway._redirect_token_from_url(
        f"https://api.example.com/r?utm_source=x&token={token}") == token
    assert gateway._redirect_token_from_url(
        f"https://api.example.com/r?tokenish=nope&token={token}") == token
    # and the absent/odd cases degrade to "" rather than raising
    assert gateway._redirect_token_from_url("https://api.example.com/r") == ""
    assert gateway._redirect_token_from_url("https://api.example.com/r?utm_source=x") == ""
    assert gateway._redirect_token_from_url("") == ""


def test_the_claim_follows_the_url_the_link_was_actually_built_from(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, warm_lane
) -> None:
    """The redirect is built from `canonical_url or destination_url`. When those two point at
    different HOSTS, warm eligibility must be judged on the one the buyer will actually reach.

    Judging the wrong column flips the answer silently: here `other.com` is off the allowlist,
    so reading it would restore a `false` the warm lane can contradict.
    """
    offer = _resolve_exec_spec_offer(
        monkeypatch, client, evidence=False, product=_PRODUCT_GRAIN,
        row_overrides={
            "canonical_url": "https://brand.com/products/serum",
            "destination_url": "https://other.com/products/serum",
        },
        allowed_domains=["brand.com", "other.com"],
    )
    assert _dest_of(offer).startswith("https://brand.com/"), (
        "fixture drift: the link no longer resolves to the canonical host, so this test "
        "cannot distinguish the two columns"
    )
    assert offer["cart_prefilled"] is None


def _resolve_offer_with_spec(monkeypatch, client, *, evidence: bool, payload_extra=None, currency=None, expect_status=200):
    """Drive the REAL route and return (offer, decoded_token_dest).

    The real `_make_external_redirect_url` runs — only the DB read is faked. The token is
    decoded so every assertion can compare the published spec against the destination a buyer
    would actually reach, rather than against another copy of our own intent.
    """
    import base64
    import json as _json
    from urllib.parse import parse_qs, urlparse

    import routes.agent_shop_gateway as gateway

    async def fake_fetch_all(query: str, values=None):
        if "FROM external_product_seeds" in str(query):
            row = _seed_row_for_exec_spec(evidence=evidence)
            if currency:
                row["price_currency"] = currency
                for v in row["seed_data"]["snapshot"]["variants"]:
                    v["price_currency"] = currency
            return [row]
        return []

    # These tests are about the execution spec, not about rate limiting, and the anon limiter is
    # MODULE-LEVEL shared state (`_INVOKE_ANON_IP_LIMIT_STORE`, 60 rpm per IP per minute). Every
    # request here would spend budget that a later file needs — adding these tests tipped
    # test_pdp_resolution_stability's 30-call loop into a 429. `rpm == 0` short-circuits BEFORE
    # the store is incremented, so this spends nothing rather than merely resetting a counter.
    monkeypatch.setenv("SHOP_INVOKE_ANON_RPM", "0")

    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(gateway, "get_allowed_domains_for_market",
                        AsyncMock(return_value=["brand.com"]))

    res = client.post(
        "/agent/shop/v1/invoke",
        json={
            "operation": "offers.resolve",
            "payload": {"product": {"sku_id": "SKU-1"}, "limit": 10, "market": "US", "tool": "*", **(payload_extra or {})},
            "metadata": {"source": "creator-agent-ui"},
        },
    )
    assert res.status_code == expect_status, res.text
    if expect_status != 200:
        return res, None
    offers = [o for o in (res.json().get("offers") or [])
              if o.get("purchase_route") == "affiliate_outbound"]
    assert offers, "the external offer must be returned for this to prove anything"
    offer = offers[0]

    tok = parse_qs(urlparse(offer["affiliate_url"]).query)["token"][0].split(".")[0]
    payload = _json.loads(base64.urlsafe_b64decode(tok + "=" * ((4 - len(tok) % 4) % 4)))
    return offer, payload


def test_cart_url_is_byte_identical_to_what_the_redirect_signs(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """THE anti-drift assertion for execution spec v0.

    `cart_url` is published to the agent; `affiliate_url` resolves to the token's `dest`. Two
    code paths compose them. If they can disagree, the spec is worse than absent — the agent
    would plan against a URL the buyer never reaches. They are equal by construction only
    because both go through `compose_attributed_destinations` with the same click id, and this
    is what proves it stays that way.
    """
    offer, payload = _resolve_offer_with_spec(monkeypatch, client, evidence=True)
    spec = offer["execution_spec"]

    assert spec["cart_url"], "evidence-stamped seed must produce a cart"
    assert spec["cart_url"] == payload["dest"], (
        "the published cart_url and the destination the token resolves to must be the SAME "
        "string — a spec that describes a different URL from the one the buyer reaches is a "
        "fabrication, not an approximation"
    )
    assert "/cart/41234567890123:1" in spec["cart_url"]


def test_one_click_id_spans_the_agents_lane_and_the_signed_token(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """T2-12. The join key must be ONE id across every surface, or attribution splits.

    Before this, the id lived only inside the signed `/r` token: an agent that used the
    destination URL directly produced revenue with no way to join it back. Minting per-surface
    would look correct in every isolated test and still split the join in production, so the
    identity is asserted across all three at once.
    """
    import routes.agent_shop_gateway as gateway

    offer, payload = _resolve_offer_with_spec(monkeypatch, client, evidence=True)
    spec = offer["execution_spec"]
    click_id = spec["tracking"]["click_id"]

    assert click_id, "a spec with no join key attributes nothing"
    assert payload["ctx"]["pvt_click_id"] == click_id, (
        "the token ctx feeds surface_click_events; a different id here means the click row and "
        "the merchant order can never be joined"
    )
    # The cart carries it as a cart ATTRIBUTE (Shopify persists that into note_attributes);
    # the PDP carries it as a plain query param. Same id, two carriers.
    assert f"attributes[pivota_click_id]={click_id}" in spec["cart_url"]
    assert f"{gateway.REFERRAL_CLICK_PARAM}={click_id}" in spec["pdp_url"]


def test_a_seed_with_no_variant_evidence_gets_a_pdp_but_never_a_cart(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """Honest degradation. No justifiable numeric variant id means no cart — and the spec must
    say so consistently across FOUR fields, not just the one an agent happens to read."""
    offer, payload = _resolve_offer_with_spec(monkeypatch, client, evidence=False)
    spec = offer["execution_spec"]

    assert spec["cart_url"] is None
    assert spec["variant_id"] is None
    assert spec["rail"] == "referral"
    assert offer["cart_prefilled"] is False
    assert spec["tracking"]["join_mode"] == "referral_only"
    # ...and the PDP is still attributed, which is the whole point of degrading rather than
    # dropping the offer.
    assert spec["pdp_url"].startswith("https://brand.com/products/serum")
    assert spec["tracking"]["click_id"] in spec["pdp_url"]
    assert "/cart/" not in payload["dest"]


def test_rail_and_variant_id_track_the_cart_rather_than_being_asserted(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """`rail` names what we will actually execute. It is derived from the composed cart, never
    from the platform label — a seed can be Shopify and still have no cart-able variant, and
    claiming `shopify_cart` there would send an agent down a path we cannot deliver."""
    offer, _payload = _resolve_offer_with_spec(monkeypatch, client, evidence=True)
    spec = offer["execution_spec"]

    assert spec["rail"] == "shopify_cart"
    assert spec["variant_id"] == "41234567890123", "the NUMERIC storefront id, not the SKU"
    assert spec["merchant_domain"] == "brand.com"
    # `rail` is never a rail we do not execute on this route.
    assert spec["rail"] in {"shopify_cart", "referral"}


def test_expires_at_is_read_off_the_token_not_recomputed(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """An agent caching a spec needs to know when `affiliate_url` stops resolving. Recomputing
    the TTL beside the signer would be free to drift from it, so the value is read back off the
    token that was actually signed — and this asserts they are the same instant."""
    from datetime import datetime

    offer, payload = _resolve_offer_with_spec(monkeypatch, client, evidence=True)
    spec = offer["execution_spec"]

    assert spec["expires_at"], "a spec with no expiry invites an agent to cache it forever"
    parsed = datetime.fromisoformat(spec["expires_at"].replace("Z", "+00:00"))
    assert int(parsed.timestamp()) == int(payload["exp"]), (
        "expires_at must be the token's own exp; any other number is a second TTL that can "
        "disagree with the one that signed the link"
    )


def test_the_allowlist_still_sees_the_destination_without_the_join_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression guard for the refactor that introduced `compose_attributed_destinations`.

    The domain allowlist historically ran on the UTM'd destination BEFORE the join key was
    appended. Passing the keyed URL instead would hand the allowlist reader literal `[` and `]`
    from the cart-attribute form. Nothing else in the suite pins which of the two it receives.
    """
    import asyncio

    import routes.agent_shop_gateway as gateway

    seen: dict = {}

    def recording_allowed(*, destination_url: str, allowed_domains):
        seen["destination_url"] = destination_url
        return True

    monkeypatch.setattr(gateway, "is_destination_domain_allowed", recording_allowed)

    url = asyncio.run(
        gateway._make_external_redirect_url(
            market="US", tool="*",
            market_observed=True,
            destination_url="https://brand.com/products/serum",
            utm_template=None, ctx={},
            merchant_id=None, product_id=None, variant_id="SKU-1",
            cart_variant_id="41234567890123",
            shop_domain="brand.com", platform="shopify",
            seller_ref=None, seed_kind=None,
            allowed_domains=["brand.com"],
        )
    )
    assert url, "the redirect must still be built"
    checked = seen["destination_url"]
    assert "/cart/41234567890123:1" in checked, "it must still be the CART destination"
    assert "attributes[" not in checked, (
        "the allowlist must not receive the cart-attribute form — literal brackets are not part "
        "of a domain decision"
    )
    assert "pivota_click_id" not in checked and "pvt_click_id" not in checked


def _seed_row_split_hosts():
    """A seed whose canonical_url is on a DIFFERENT host from its shop domain.

    Nothing corrupt: the crawl can legitimately record a mirror/CDN canonical while the
    storefront evidence names the real shop. It is exactly the case where the allowlist gate
    and the published PDP part company.
    """
    row = _seed_row_for_exec_spec(evidence=True)
    row["canonical_url"] = "https://cdn-mirror.example/products/serum"
    row["destination_url"] = "https://cdn-mirror.example/products/serum"
    row["domain"] = "brand.com"
    row["seed_data"]["snapshot"]["shop_domain"] = "brand.com"
    return row


def test_pdp_url_is_never_published_for_a_host_the_allowlist_did_not_approve(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """The allowlist gate runs on ONE url. When a cart exists that url is the CART, built on the
    shop domain — so a `pdp_url` composed from `canonical_url` can be a host nothing vetted.

    Publishing it would be net-new egress to an unapproved destination carrying our click id,
    and would contradict the `merchant_domain` printed beside it. Withhold it instead: a spec
    that omits a field is honest, one that points at an unvetted host is not.
    """
    import routes.agent_shop_gateway as gateway

    async def fake_fetch_all(query: str, values=None):
        if "FROM external_product_seeds" in str(query):
            return [_seed_row_split_hosts()]
        return []

    # These tests are about the execution spec, not about rate limiting, and the anon limiter is
    # MODULE-LEVEL shared state (`_INVOKE_ANON_IP_LIMIT_STORE`, 60 rpm per IP per minute). Every
    # request here would spend budget that a later file needs — adding these tests tipped
    # test_pdp_resolution_stability's 30-call loop into a 429. `rpm == 0` short-circuits BEFORE
    # the store is incremented, so this spends nothing rather than merely resetting a counter.
    monkeypatch.setenv("SHOP_INVOKE_ANON_RPM", "0")

    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(gateway, "get_allowed_domains_for_market",
                        AsyncMock(return_value=["brand.com"]))

    res = client.post(
        "/agent/shop/v1/invoke",
        json={
            "operation": "offers.resolve",
            "payload": {"product": {"sku_id": "SKU-1"}, "limit": 10, "market": "US", "tool": "*"},
            "metadata": {"source": "creator-agent-ui"},
        },
    )
    assert res.status_code == 200, res.text
    offers = [o for o in (res.json().get("offers") or [])
              if o.get("purchase_route") == "affiliate_outbound"]
    if not offers:
        pytest.skip("this seed shape produced no external offer; the gate is unreachable here")

    spec = offers[0]["execution_spec"]
    assert spec["cart_url"], "the cart is on the approved host and must still be served"
    assert spec["pdp_url"] is None, (
        f"pdp_url on an unvetted host must be withheld, got {spec['pdp_url']!r}"
    )
    # And the spec stays internally consistent: no field names a host another field contradicts.
    assert "cdn-mirror.example" not in json.dumps(spec)


def test_tracking_param_names_the_carrier_that_is_actually_in_the_url(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """`tracking.param` tells an agent where to FIND the join key. A cart carries it as a cart
    attribute, a referral as a plain query param. A constant here points an agent following
    `cart_url` at a string that appears nowhere in it — the key looks missing when it is present.
    """
    import routes.agent_shop_gateway as gateway

    cart_offer, _ = _resolve_offer_with_spec(monkeypatch, client, evidence=True)
    cart_spec = cart_offer["execution_spec"]
    assert cart_spec["cart_url"]
    assert cart_spec["tracking"]["param"] == gateway.SHOPIFY_CART_CLICK_ATTRIBUTE
    assert f'{cart_spec["tracking"]["param"]}={cart_spec["tracking"]["click_id"]}' in (
        cart_spec["cart_url"]
    ), "the named carrier must literally appear in the url it describes"


def test_tracking_param_names_the_referral_carrier_when_there_is_no_cart(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    import routes.agent_shop_gateway as gateway

    offer, _ = _resolve_offer_with_spec(monkeypatch, client, evidence=False)
    spec = offer["execution_spec"]
    assert spec["cart_url"] is None
    assert spec["tracking"]["param"] == gateway.REFERRAL_CLICK_PARAM
    assert f'{spec["tracking"]["param"]}={spec["tracking"]["click_id"]}' in spec["pdp_url"]


def test_pdp_url_stays_the_product_page_even_when_a_cart_exists(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """Review F3. The only test pinning `pdp_url` as a product page ran in the NO-CART branch,
    where composing it from `cart_base or destination_url` is inert. An agent may legitimately
    want to show the PDP while still handing off to the cart, so the distinction has to hold
    exactly where it is destroyable.
    """
    offer, _payload = _resolve_offer_with_spec(monkeypatch, client, evidence=True)
    spec = offer["execution_spec"]

    assert spec["cart_url"] and "/cart/" in spec["cart_url"]
    assert spec["pdp_url"], "the PDP must still be published on the approved host"
    assert "/cart/" not in spec["pdp_url"], "pdp_url must be the PRODUCT page, not the cart"
    assert "/products/serum" in spec["pdp_url"]
    assert spec["pdp_url"] != spec["cart_url"]


def test_merchant_domain_is_normalized_not_echoed(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """Review F3. `merchant_domain` is a HOST, and the fixture's bare `domain` column made the
    normalization unassertable. Drive a shop_domain carrying scheme, userinfo, port and path —
    every part that must not survive into a field an agent may compare or key on.
    """
    import routes.agent_shop_gateway as gateway

    # The messy value must go on the `domain` COLUMN: _external_seed_redirect_identity reads
    # `row["domain"] or seed_data["domain"]` RAW and only falls back to a URL-derived host,
    # which is already normalized. Putting it anywhere else makes this test pass without ever
    # exercising the normalization — which is exactly how it failed to kill its mutant first time.
    row = _seed_row_for_exec_spec(evidence=True)
    row["domain"] = "https://User:Pass@Brand.COM:443/shop/"

    async def fake_fetch_all(query: str, values=None):
        if "FROM external_product_seeds" in str(query):
            return [row]
        return []

    # These tests are about the execution spec, not about rate limiting, and the anon limiter is
    # MODULE-LEVEL shared state (`_INVOKE_ANON_IP_LIMIT_STORE`, 60 rpm per IP per minute). Every
    # request here would spend budget that a later file needs — adding these tests tipped
    # test_pdp_resolution_stability's 30-call loop into a 429. `rpm == 0` short-circuits BEFORE
    # the store is incremented, so this spends nothing rather than merely resetting a counter.
    monkeypatch.setenv("SHOP_INVOKE_ANON_RPM", "0")

    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(gateway, "get_allowed_domains_for_market",
                        AsyncMock(return_value=["brand.com"]))

    res = client.post(
        "/agent/shop/v1/invoke",
        json={
            "operation": "offers.resolve",
            "payload": {"product": {"sku_id": "SKU-1"}, "limit": 10, "market": "US", "tool": "*"},
            "metadata": {"source": "creator-agent-ui"},
        },
    )
    assert res.status_code == 200, res.text
    offers = [o for o in (res.json().get("offers") or [])
              if o.get("purchase_route") == "affiliate_outbound"]
    if not offers:
        pytest.skip("no external offer for this shape")

    domain = offers[0]["execution_spec"]["merchant_domain"]
    assert domain == "brand.com", f"expected a bare lowercase host, got {domain!r}"
    for leaked in ("https://", "User", "Pass", ":443", "/shop"):
        assert leaked not in (domain or ""), f"{leaked!r} must not survive into merchant_domain"


# ---------------------------------------------------------------------------
# execution_spec.rail vs the warm-handoff click lane (#1846 shipped `rail` after the
# cart_prefilled guard landed, carrying the same exposure into a second field).
# ---------------------------------------------------------------------------


def test_rail_is_null_rather_than_referral_when_the_warm_lane_could_upgrade(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, warm_lane
) -> None:
    """`"referral"` is a positive claim about where the buyer ends up, on exactly the cold
    population the warm lane targets — the same defect `cart_prefilled: false` had.

    An agent that hands the buyer `affiliate_url` (the attributed link we WANT it to use) is
    told "referral" and the buyer can land in a prefilled cart.
    """
    offer = _resolve_exec_spec_offer(monkeypatch, client, evidence=False, product=_PRODUCT_GRAIN)
    spec = offer["execution_spec"]
    assert "rail" in spec, "the field must stay present — null is a STATE, not an omission"
    assert spec["rail"] is None


def test_rail_and_cart_prefilled_can_never_contradict_each_other(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, warm_lane
) -> None:
    """THE invariant. Both answer "what does following our link land the buyer in", so a single
    offer must not carry two different answers in one payload.

    Asserted across every configuration that moves the verdict, because computing them from two
    separate expressions is exactly how they would drift.

    LIMIT, stated so nobody over-trusts this: the single shared call is a STRUCTURAL property
    and no behavioural test can enforce it. Re-splitting it into two byte-identical calls is
    invisible here and always will be — only a recomputation that actually DIVERGES (a wrong
    `destination_url`, say) gets caught. This test guards the agreement, not the sharing.
    """
    cases = [
        ("allowlisted brand, cold", "brand.com", 0, False),
        ("allowlisted brand, warm", "brand.com", 0, True),
        ("host off the allowlist", "someone-else.com", 0, False),
        ("no allowlist, full rollout", "", 100, False),
        ("no allowlist, no rollout", "", 0, False),
    ]
    for label, brands, pct, evidence in cases:
        monkeypatch.setattr(warm_lane, "outbound_warm_handoff_brands_raw", brands)
        monkeypatch.setattr(warm_lane, "outbound_warm_handoff_rollout_pct", pct)
        offer = _resolve_exec_spec_offer(monkeypatch, client, evidence=evidence)
        rail = offer["execution_spec"]["rail"]
        prefilled = offer["cart_prefilled"]
        assert (rail is None) is (prefilled is None), (
            f"{label}: rail={rail!r} but cart_prefilled={prefilled!r} — one hedges and the "
            "other commits, about the same link in the same payload"
        )
        if prefilled is True:
            assert rail == "shopify_cart", f"{label}: {rail!r}"
        elif prefilled is False:
            assert rail == "referral", f"{label}: {rail!r}"


def test_rail_still_says_referral_where_that_claim_is_provable(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, warm_lane
) -> None:
    """The guard must not blanket the field with nulls — a host the lane can never touch keeps
    its rail, or the field stops carrying information at all."""
    monkeypatch.setattr(warm_lane, "outbound_warm_handoff_brands_raw", "someone-else.com")
    offer = _resolve_exec_spec_offer(monkeypatch, client, evidence=False)
    assert offer["execution_spec"]["rail"] == "referral"

    # Put the host BACK on the allowlist before flipping the flag, or this leg proves nothing
    # about the flag: eligibility returns `not_allowlisted` before it is ever consulted, and the
    # leg silently becomes a weaker duplicate of the one above. Measured — without this line,
    # deleting the resolve-time flag check entirely left all four of these tests green.
    monkeypatch.setattr(warm_lane, "outbound_warm_handoff_brands_raw", "brand.com")
    monkeypatch.setattr(warm_lane, "outbound_warm_handoff_enabled", False)
    offer = _resolve_exec_spec_offer(monkeypatch, client, evidence=False)
    assert offer["execution_spec"]["rail"] == "referral"


def test_a_shopify_cart_rail_is_never_nulled_by_the_guard(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, warm_lane
) -> None:
    """One-sided, like cart_prefilled: the lane only ever BUILDS carts (and since #1848 refuses
    a dest that is already one), so a cart rail cannot be falsified and must survive."""
    offer = _resolve_exec_spec_offer(monkeypatch, client, evidence=True)
    assert offer["execution_spec"]["rail"] == "shopify_cart"
    assert offer["cart_prefilled"] is True


# ---------------------------------------------------------------------------
# resolution_mode HONESTY (follow-up to #1907)
#
# #1907 fixed the external-only half of a two-part mislabel and its own body called the
# remaining half "equally untrue". This is that half, pinned.
#
# The handler used to initialize `resolution_mode` from the surface --
# `"not_servable" if strict_serving_mode else "exact_match"` -- and the internal lane's
# three assignments all sat inside `if strict_serving_mode:`. On the RELAXED surface
# nothing ever wrote the field, so it emitted the initializer unconditionally: a request
# that matched nothing at all still answered "we matched your product exactly" next to
# offers_count=0.
# ---------------------------------------------------------------------------


def test_relaxed_surface_zero_offers_must_not_claim_exact_match(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """THE NEGATIVE. A relaxed-surface request that resolves nothing must not say exact_match.

    Probe-verified on the #1907 branch and on main, this exact request answered:
        offers_count=0  resolution_mode=exact_match  reason_code=NO_CANDIDATES

    Every source returns empty, so there is no product, no variant and no offer anywhere in
    this response for "exact_match" to refer to. Asserted on all three placements because the
    field ships three times (top level, `mapping`, `metadata`) and an agent may read any one.
    """
    import routes.agent_shop_gateway as gateway

    async def fake_fetch_all(query: str, values=None):
        return []

    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)

    res = client.post(
        "/agent/shop/v1/invoke",
        json={
            "operation": "offers.resolve",
            # NO commerce_surface -> commerce_surface_explicit False -> the relaxed lane.
            "payload": {"product": {"sku_id": "sku_nonexistent_xyz"}, "limit": 10},
            "metadata": {"source": "creator-agent-ui"},
        },
    )
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "success"
    assert body["offers_count"] == 0
    assert body.get("offers") == []

    metadata = body.get("metadata") or {}
    mapping = body.get("mapping") or {}

    # The lie, named directly: zero offers can never be an exact match.
    assert body["resolution_mode"] != "exact_match"
    assert mapping.get("resolution_mode") != "exact_match"
    assert metadata.get("resolution_mode") != "exact_match"

    # ...and the truthful value, so this cannot be satisfied by emitting junk.
    assert body["resolution_mode"] == "not_servable"
    assert mapping.get("resolution_mode") == "not_servable"
    assert metadata.get("resolution_mode") == "not_servable"

    assert metadata.get("reason_code") == "NO_CANDIDATES"
    assert metadata.get("has_external") is False
    assert metadata.get("has_internal") is False


def test_relaxed_surface_reports_substitution_when_variant_was_substituted(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """The relaxed surface must ANSWER the variant question, not skip it.

    The caller asks for `sku_blocked`; it is out of stock, so the offer ships `sku_ok`
    instead. That is a substitution on any surface -- the predicate compares requested
    against shipped and has nothing to do with commerce_surface. The strict surface already
    said so (test_offers_resolve_substitutes_variant_...); the relaxed surface said
    "exact_match" because the assignment block was gated on strict_serving_mode.
    """
    import routes.agent_shop_gateway as gateway

    async def fake_fetch_all(query: str, values=None):
        q = str(query)
        if "FROM products_cache" in q:
            return [
                {
                    "merchant_id": "merch_relaxed_sub",
                    "platform": "shopify",
                    "platform_product_id": "prod_relaxed_sub",
                    "product_data": {
                        "id": "prod_relaxed_sub",
                        "title": "Relaxed Substitution Product",
                        "currency": "USD",
                        "price": 30.0,
                        "orderable": True,
                        "variants": [
                            {"id": "sku_blocked", "sku": "sku_blocked", "price": 30.0, "inventory_quantity": 0},
                            {"id": "sku_ok", "sku": "sku_ok", "price": 30.0, "inventory_quantity": 7},
                        ],
                    },
                }
            ]
        return []

    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)

    res = client.post(
        "/agent/shop/v1/invoke",
        json={
            "operation": "offers.resolve",
            # Relaxed: no commerce_surface.
            "payload": {"product": {"sku_id": "sku_blocked"}, "limit": 10},
            "metadata": {"source": "creator-agent-ui"},
        },
    )
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "success"

    # An offer DID ship -- this is not the zero-offer case.
    assert body["offers_count"] >= 1
    assert body["resolved_target"]["variant_id"] == "sku_ok"
    assert body["requested_target"]["sku_id"] == "sku_blocked"

    # ...for a variant the caller did not ask for.
    assert body["resolution_mode"] == "same_product_substitution"
    assert (body.get("mapping") or {}).get("resolution_mode") == "same_product_substitution"
    assert (body.get("metadata") or {}).get("resolution_mode") == "same_product_substitution"
    assert "requested_variant_not_servable" in (body.get("substitution_reason_codes") or [])


# A seed row shaped like the ones that actually SERVE (see
# test_offers_resolve_prefers_external_outbound). An earlier cut of the two tests below used a
# differently-shaped row, `should_block_external_referral_runtime` filtered it, and the
# assertions passed against zero offers WITHOUT live verification ever running -- green for the
# wrong reason. Both tests now assert the verifier was actually handed offers.
def _servable_seed_row(*, seed_id: str, external_product_id: str, variant_id: str) -> dict:
    return {
        "id": seed_id,
        "external_product_id": external_product_id,
        "market": "US",
        "tool": "*",
        "destination_url": "https://fentybeauty.com/products/gloss-bomb",
        "canonical_url": "https://fentybeauty.com/products/gloss-bomb",
        "domain": "fentybeauty.com",
        "title": "Gloss Bomb",
        "price_amount": 19.0,
        "price_currency": "USD",
        "availability": "in_stock",
        "utm_template": None,
        "seed_data": {
            "snapshot": dict(_VERIFIED_CONTENT),
            "brand": "Fenty Beauty",
            "variants": [
                {
                    "variant_id": variant_id,
                    "title": "Gloss Bomb 9ml",
                    "price_amount": 19.0,
                    "price_currency": "USD",
                    "availability": "in_stock",
                }
            ],
        },
        "status": "active",
        **_VERIFIED_DESTINATION,
    }


def test_live_verification_dropping_every_offer_downgrades_resolution_mode(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """`external_only` over offers_count=0, and `has_external` true over an empty list.

    `live_offer_verification.apply_verdicts` DROPS offers it proved GONE and can drop all of
    them. #1907 stamped "external_only" ABOVE that block, and metadata computed `has_external`
    from the pre-verification candidate list, so a response whose only offer was verified away
    announced "external_only" + has_external=true next to an empty `offers` list.

    Latent on main only because LIVE_OFFER_VERIFICATION_ENABLED defaults OFF. This test arms
    the flag, which is the state arming it in prod would produce.
    """
    import routes.agent_shop_gateway as gateway
    from services import live_offer_verification as lov

    async def fake_fetch_all(query: str, values=None):
        if "FROM external_product_seeds" in str(query):
            return [
                _servable_seed_row(
                    seed_id="eps_gone",
                    external_product_id="ext_gone_1",
                    variant_id="SKU_GONE_001",
                )
            ]
        return []

    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(
        gateway, "_make_external_redirect_url", AsyncMock(return_value="https://example.com/r?t=x")
    )

    verified: dict = {}

    async def fake_verify_offers(offers):
        # Records that verification actually ran, and on how much. Without this the test can
        # go green on a response that had zero offers before the verifier was ever consulted.
        verified["count"] = len(offers)
        return {index: lov.Verdict(status=lov.GONE, reason="probe_dead_link") for index in range(len(offers))}

    # apply_verdicts is left REAL so the genuine drop path runs, not a simulation of it.
    monkeypatch.setattr(lov, "is_enabled", lambda: True)
    monkeypatch.setattr(lov, "verify_offers", fake_verify_offers)

    res = client.post(
        "/agent/shop/v1/invoke",
        json={
            "operation": "offers.resolve",
            "payload": {"product": {"sku_id": "SKU_GONE_001"}, "limit": 10},
            "metadata": {"source": "creator-agent-ui"},
        },
    )
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "success"

    # The offer EXISTED and was handed to the verifier -- this is a drop, not a no-match.
    assert verified.get("count"), "live verification never ran; the seed never became an offer"

    # ...and then every one of them was dropped.
    assert body["offers_count"] == 0
    assert body.get("offers") == []

    # So nothing is external-only, and nothing is external at all.
    metadata = body.get("metadata") or {}
    assert body["resolution_mode"] != "external_only"
    assert body["resolution_mode"] == "not_servable"
    assert (body.get("mapping") or {}).get("resolution_mode") == "not_servable"
    assert metadata.get("resolution_mode") == "not_servable"
    assert metadata.get("has_external") is False
    assert metadata.get("has_internal") is False
    # ...and nothing internal is named as resolved, either.
    assert body.get("resolved_target") is None
    assert body.get("substitution_reason_codes") == []


def test_live_verification_dropping_the_internal_offer_reports_external_only(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """Internal resolved, then died. What ships is external, so the answer is external_only.

    The old stamp keyed on `external_offers and not internal_offers` -- pre-verification
    candidate lists -- so an internal offer that verification proved GONE still suppressed the
    external_only stamp, and the response kept the internal lane's "exact_match" while
    shipping nothing but a referral. Deriving from the shipped list is what sees this.
    """
    import routes.agent_shop_gateway as gateway
    from services import live_offer_verification as lov

    async def fake_fetch_all(query: str, values=None):
        q = str(query)
        if "FROM external_product_seeds" in q:
            return [
                _servable_seed_row(
                    seed_id="eps_survivor",
                    external_product_id="ext_survivor",
                    variant_id="SKU_MIX_001",
                )
            ]
        if "FROM products_cache" in q:
            return [
                {
                    "merchant_id": "merch_mix",
                    "platform": "shopify",
                    "platform_product_id": "prod_mix",
                    "product_data": {
                        "id": "prod_mix",
                        "title": "Internal Product",
                        "currency": "USD",
                        "price": 20.0,
                        "orderable": True,
                        "variants": [{"id": "SKU_MIX_001", "price": 20.0, "inventory_quantity": 5}],
                    },
                }
            ]
        return []

    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(
        gateway, "_make_external_redirect_url", AsyncMock(return_value="https://example.com/r?t=x")
    )

    routes_seen: dict = {}

    async def fake_verify_offers(offers):
        # Kill ONLY the internal offer; the referral survives.
        routes_seen["routes"] = [str(o.get("purchase_route") or "") for o in offers]
        return {
            index: lov.Verdict(status=lov.GONE, reason="internal_dead")
            for index, offer in enumerate(offers)
            if str(offer.get("purchase_route") or "") == "internal_checkout"
        }

    monkeypatch.setattr(lov, "is_enabled", lambda: True)
    monkeypatch.setattr(lov, "verify_offers", fake_verify_offers)

    res = client.post(
        "/agent/shop/v1/invoke",
        json={
            "operation": "offers.resolve",
            "payload": {"product": {"sku_id": "SKU_MIX_001"}, "limit": 10},
            "metadata": {"source": "creator-agent-ui"},
        },
    )
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "success"

    # Both lanes really did produce an offer, and the internal one really was verified.
    assert "internal_checkout" in (routes_seen.get("routes") or []), routes_seen
    assert "affiliate_outbound" in (routes_seen.get("routes") or []), routes_seen

    offers = body.get("offers") or []
    assert offers, "the external offer should have survived verification"
    assert all(o.get("purchase_route") == "affiliate_outbound" for o in offers), offers

    metadata = body.get("metadata") or {}
    assert body["resolution_mode"] == "external_only"
    assert (body.get("mapping") or {}).get("resolution_mode") == "external_only"
    assert metadata.get("resolution_mode") == "external_only"
    assert metadata.get("has_internal") is False
    assert metadata.get("has_external") is True
    assert body.get("resolved_target") is None


# ---------------------------------------------------------------------------
# resolution_mode DESCRIBES THE RESPONSE, NOT A ROW.
#
# The four tests below are the review findings on the first cut of this fix. Un-gating the
# per-row assignment block so it ran on the relaxed surface made three latent strict-surface
# defects reachable there, and traded one false label for another. They share one root cause:
# a per-row assignment cannot answer a question about the response, because rows are a loop.
# The verdict is now taken once, from the offers that actually ship.
# ---------------------------------------------------------------------------


def _cache_row(product_id: str, variants: list, merchant_id: str = "m_x") -> dict:
    return {
        "merchant_id": merchant_id,
        "platform": "shopify",
        "platform_product_id": product_id,
        "product_data": {
            "id": product_id,
            "title": product_id,
            "currency": "USD",
            "price": 10.0,
            "orderable": True,
            "variants": variants,
        },
    }


def test_relaxed_surface_shipping_the_requested_variant_is_not_a_substitution(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """Ships EXACTLY what was asked for -- calling that a substitution is the same class of lie.

    `chosen_variant_id` is bound before the relaxed-only fallback (`chosen_variant = variants[0]`)
    swaps in a different variant object, and was left stale. The requested-vs-shipped comparison
    reads it, so on the fallback path equality could never hold: an out-of-stock product whose
    only variant IS the requested one shipped that variant and reported
    same_product_substitution, with requested_target.sku_id == resolved_target.sku_id in the
    same payload. Ordinary out-of-stock products, not a corner case.
    """
    import routes.agent_shop_gateway as gateway

    async def fake_fetch_all(query: str, values=None):
        if "FROM products_cache" in str(query):
            return [
                _cache_row(
                    "prod_only",
                    [{"id": "sku_only", "sku": "sku_only", "price": 10.0, "inventory_quantity": 0}],
                )
            ]
        return []

    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)

    res = client.post(
        "/agent/shop/v1/invoke",
        json={
            "operation": "offers.resolve",
            "payload": {"product": {"sku_id": "sku_only"}, "limit": 10},
            "metadata": {"source": "creator-agent-ui"},
        },
    )
    body = res.json()
    offers = body.get("offers") or []
    assert offers, "the fallback should still ship an offer"
    # The offer really does carry the requested variant -- this is what makes the label wrong.
    assert [(o.get("source") or {}).get("variant_id") for o in offers] == ["sku_only"]

    assert body["resolution_mode"] == "exact_match"
    assert body["substitution_reason_codes"] == []
    # The stale id also robbed resolved_target of its variant_id while giving it a sku_id.
    assert body["resolved_target"]["variant_id"] == "sku_only"
    assert body["requested_target"]["sku_id"] == body["resolved_target"]["sku_id"]


def test_an_exact_match_in_any_shipped_row_beats_a_later_substituting_row(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """Best wins, not last wins.

    The assignment block sat inside the per-row loop with no precedence rule, so the LAST row
    overwrote every earlier one. Row 1 ships the requested variant, row 2 substitutes, BOTH
    offers ship -- and the response reported same_product_substitution while `offers` visibly
    contained an offer for exactly the requested sku.
    """
    import routes.agent_shop_gateway as gateway

    async def fake_fetch_all(query: str, values=None):
        if "FROM products_cache" in str(query):
            return [
                _cache_row(
                    "prod_good",
                    [{"id": "sku_req", "sku": "sku_req", "price": 10.0, "inventory_quantity": 9}],
                    merchant_id="m_good",
                ),
                _cache_row(
                    "prod_bad",
                    [
                        {"id": "sku_req", "sku": "sku_req", "price": 10.0, "inventory_quantity": 0},
                        {"id": "sku_alt", "sku": "sku_alt", "price": 10.0, "inventory_quantity": 4},
                    ],
                    merchant_id="m_bad",
                ),
            ]
        return []

    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)

    res = client.post(
        "/agent/shop/v1/invoke",
        json={
            "operation": "offers.resolve",
            "payload": {"product": {"sku_id": "sku_req"}, "limit": 10},
            "metadata": {"source": "creator-agent-ui"},
        },
    )
    body = res.json()

    # Both rows shipped, and one of them carries the requested variant.
    assert body["offers_count"] == 2
    shipped = [(o.get("source") or {}).get("variant_id") for o in body.get("offers") or []]
    assert "sku_req" in shipped, shipped

    assert body["resolution_mode"] == "exact_match"
    assert body["substitution_reason_codes"] == []
    # ...and resolved_target names the row that actually satisfied the request.
    assert body["resolved_target"]["merchant_id"] == "m_good"
    assert body["resolved_target"]["variant_id"] == "sku_req"


def test_exact_match_never_ships_another_rows_substitution_reason_codes(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """`substitution_reason_codes` was set by a substituting row and never cleared.

    Row 1 substitutes and populates the codes; row 2 does not identify the requested variant at
    all, takes the exact_match branch, and leaves the codes in place. The response then said
    "exact match" while carrying `requested_variant_not_servable`.
    """
    import routes.agent_shop_gateway as gateway

    async def fake_fetch_all(query: str, values=None):
        if "FROM products_cache" in str(query):
            return [
                _cache_row(
                    "p1",
                    [
                        {"id": "sku_req", "sku": "sku_req", "price": 10.0, "inventory_quantity": 0},
                        {"id": "sku_alt", "sku": "sku_alt", "price": 10.0, "inventory_quantity": 5},
                    ],
                    merchant_id="m_one",
                ),
                _cache_row(
                    "p2",
                    [{"id": "sku_zzz", "sku": "sku_zzz", "price": 10.0, "inventory_quantity": 5}],
                    merchant_id="m_other",
                ),
            ]
        return []

    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)

    res = client.post(
        "/agent/shop/v1/invoke",
        json={
            "operation": "offers.resolve",
            "payload": {"product": {"sku_id": "sku_req"}, "limit": 10},
            "metadata": {"source": "creator-agent-ui"},
        },
    )
    body = res.json()

    # Whatever the verdict, the two fields must agree with each other.
    if body["resolution_mode"] == "exact_match":
        assert body["substitution_reason_codes"] == []
    else:
        assert body["resolution_mode"] == "same_product_substitution"
        assert body["substitution_reason_codes"]


def test_truncating_the_internal_offer_away_clears_resolved_target(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """external_only with a stale resolved_target -- reachable TODAY, no feature flag needed.

    `limit=1` plus merit-first ranking: the exact external seed (confidence 1.0, fit tier 0)
    outranks an internal row that lacks the requested variant (0.8, tier 1), so truncation drops
    the internal offer. resolution_mode and has_internal were reconciled against the shipped
    list but resolved_target was not, leaving a target naming a merchant whose offer the caller
    never received -- a state the field's own documented vocabulary calls impossible.
    """
    import routes.agent_shop_gateway as gateway

    async def fake_fetch_all(query: str, values=None):
        q = str(query)
        if "FROM external_product_seeds" in q:
            return [
                _servable_seed_row(
                    seed_id="eps_hi",
                    external_product_id="SKU_WANTED",
                    variant_id="SKU_WANTED",
                )
            ]
        if "FROM products_cache" in q:
            return [
                _cache_row(
                    "prod_lo",
                    [{"id": "SKU_DIFFERENT", "sku": "SKU_DIFFERENT", "price": 9.0, "inventory_quantity": 3}],
                    merchant_id="m_lo",
                )
            ]
        return []

    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(
        gateway, "_make_external_redirect_url", AsyncMock(return_value="https://example.com/r?t=x")
    )

    res = client.post(
        "/agent/shop/v1/invoke",
        json={
            "operation": "offers.resolve",
            "payload": {"product": {"sku_id": "SKU_WANTED"}, "limit": 1},
            "metadata": {"source": "creator-agent-ui"},
        },
    )
    body = res.json()

    # An internal candidate existed but was truncated away; only the referral ships.
    assert body["offers_count"] == 1
    assert [o.get("purchase_route") for o in body.get("offers") or []] == ["affiliate_outbound"]

    metadata = body.get("metadata") or {}
    assert body["resolution_mode"] == "external_only"
    assert metadata.get("has_internal") is False
    assert body["resolved_target"] is None
    assert body["substitution_reason_codes"] == []


def test_the_resolution_mode_vocabulary_is_exactly_four_values() -> None:
    """Pins the vocabulary itself, because the AST gate below is only as tight as this set.

    `test_every_resolution_mode_assignment_is_in_the_vocabulary` checks assignments AGAINST
    `RESOLUTION_MODES`, so widening that set silently widens the gate -- adding a fifth value
    would let a fifth value through, which is precisely the drift the gate exists to stop.
    A change here is a deliberate contract change and should have to edit this list.
    """
    import typing

    import routes.agent_shop_gateway as gateway

    assert gateway.RESOLUTION_MODES == {
        "exact_match",
        "same_product_substitution",
        "external_only",
        "not_servable",
    }
    # ...and the frozenset must not drift from the Literal it claims to mirror.
    assert gateway.RESOLUTION_MODES == set(typing.get_args(gateway.ResolutionMode))


def test_every_resolution_mode_assignment_is_in_the_vocabulary() -> None:
    """The real gate behind the `ResolutionMode` Literal.

    The Literal annotates a local variable, and this repo runs NO static type checker in CI --
    no mypy, pyright, pytype or pyre in .github/workflows, requirements*.txt, or any config
    file -- so nothing would catch a fifth value or a typo at review time. `resolution_mode` is
    parsed by third-party agents we cannot grep, which is exactly the situation where an
    unenforced contract rots.

    Asserted on the AST so a reformat cannot defeat it and a comment cannot satisfy it, in the
    style of tests/test_external_seed_currency_not_fabricated.py's call-site guard.
    """
    import ast
    import inspect

    import routes.agent_shop_gateway as gateway

    tree = ast.parse(inspect.getsource(gateway._handle_offers_resolve))

    assigned: list[str] = []
    for node in ast.walk(tree):
        targets = []
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        else:
            continue
        if not any(isinstance(t, ast.Name) and t.id == "resolution_mode" for t in targets):
            continue
        value = node.value
        assert value is not None, "a bare `resolution_mode:` annotation leaves it unbound"
        rendered = ast.unparse(value)
        assert isinstance(value, ast.Constant) and isinstance(value.value, str), (
            "resolution_mode must be assigned a plain string literal so this gate can read it "
            f"-- got: {rendered}"
        )
        assigned.append(value.value)

    assert assigned, "no resolution_mode assignments found — the handler was renamed or gutted"

    unknown = sorted(set(assigned) - gateway.RESOLUTION_MODES)
    assert not unknown, (
        f"resolution_mode assigned value(s) outside the documented vocabulary: {unknown}. "
        f"Extend ResolutionMode additively and document the meaning, or fix the typo."
    )

    # The initializer must not claim a resolution. This is the #1907 follow-up in one line.
    assert assigned[0] == "not_servable", (
        f"the first resolution_mode assignment is the initializer and it claims {assigned[0]!r} "
        "before anything has been established"
    )


def test_product_level_match_without_the_requested_sku_is_documented_not_fixed(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """CHARACTERIZATION. Pins a known residual so a future change to it is deliberate.

    When the requested sku_id is absent from the matched product entirely, no variant was ever
    identified to compare the shipped one against, so the handler reports `exact_match` for what
    is really a product-level (confidence 0.8) match. Identical on main and on this branch --
    this PR does not change it, and deliberately does not try to: distinguishing "matched the
    product, could not find your variant" from "matched your variant" needs a fifth vocabulary
    value, which is a contract change for third-party parsers, not a bug fix.

    It is written into the ResolutionMode docstring rather than left implied. This test exists
    so that if someone does fix it, this file forces them to notice they are changing a
    published contract.
    """
    import routes.agent_shop_gateway as gateway

    async def fake_fetch_all(query: str, values=None):
        if "FROM products_cache" in str(query):
            return [
                _cache_row(
                    "prod_other",
                    [{"id": "sku_present", "sku": "sku_present", "price": 10.0, "inventory_quantity": 4}],
                    merchant_id="m_only",
                )
            ]
        return []

    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)

    res = client.post(
        "/agent/shop/v1/invoke",
        json={
            "operation": "offers.resolve",
            "payload": {"product": {"sku_id": "sku_never_stocked"}, "limit": 10},
            "metadata": {"source": "creator-agent-ui"},
        },
    )
    body = res.json()

    assert body["offers_count"] == 1
    # The shipped variant is NOT the requested one...
    assert [(o.get("source") or {}).get("variant_id") for o in body["offers"]] == ["sku_present"]
    assert body["requested_target"]["sku_id"] == "sku_never_stocked"
    # ...and the handler still says exact_match. Known, documented, unchanged by this PR.
    assert body["resolution_mode"] == "exact_match"
    assert body["substitution_reason_codes"] == []


def test_verification_dropping_an_internal_substitution_clears_the_target_too(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """not_servable must not explain a substitution it did not ship.

    The sibling test above reaches `not_servable` with only an EXTERNAL candidate, so
    `resolved_target` was never populated and asserting it is None there proves nothing --
    a mutant that deletes the clearing survives it. This builds a real internal substitution
    first (requested `sku_req` is out of stock, `sku_alt` ships), THEN has verification drop
    everything. Without the clearing, the envelope carries a buy-here target and
    `requested_variant_not_servable` reasons next to `offers_count: 0`.
    """
    import routes.agent_shop_gateway as gateway
    from services import live_offer_verification as lov

    async def fake_fetch_all(query: str, values=None):
        if "FROM products_cache" in str(query):
            return [
                _cache_row(
                    "prod_sub",
                    [
                        {"id": "sku_req", "sku": "sku_req", "price": 10.0, "inventory_quantity": 0},
                        {"id": "sku_alt", "sku": "sku_alt", "price": 10.0, "inventory_quantity": 6},
                    ],
                    merchant_id="m_sub",
                )
            ]
        return []

    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)

    verified: dict = {}

    async def fake_verify_offers(offers):
        verified["routes"] = [str(o.get("purchase_route") or "") for o in offers]
        return {index: lov.Verdict(status=lov.GONE, reason="dead") for index in range(len(offers))}

    monkeypatch.setattr(lov, "is_enabled", lambda: True)
    monkeypatch.setattr(lov, "verify_offers", fake_verify_offers)

    res = client.post(
        "/agent/shop/v1/invoke",
        json={
            "operation": "offers.resolve",
            "payload": {"product": {"sku_id": "sku_req"}, "limit": 10},
            "metadata": {"source": "creator-agent-ui"},
        },
    )
    body = res.json()

    # An INTERNAL substitution really was built and handed to the verifier -- this is the
    # part the sibling test cannot establish.
    assert verified.get("routes") == ["internal_checkout"], verified

    assert body["offers_count"] == 0
    assert body["resolution_mode"] == "not_servable"
    assert body["resolved_target"] is None
    assert body["substitution_reason_codes"] == []
    assert (body.get("metadata") or {}).get("has_internal") is False


# --- catalog_offers arm -------------------------------------------------------------------
#
# WHAT WAS DARK. offers.resolve sourced internal offers from `products_cache` and external offers
# from `external_product_seeds`, and read `catalog_offers` nowhere. Measured in prod 2026-09-06:
# 13,151 priced offers over 137 merchants, 1,246 of them `offer_type='retailer'` on 729
# multi-seller products — and `get_offers` returned a retailer for none of them, because
# `products_cache` held 24 unexpired rows against 15,419 catalog products.

_CATALOG_OFFER_ROW = {
    "offer_id": "of_sk_1",
    "product_key": "prod::merch_obs_x::external_seed::cosrx-snail-essence",
    "merchant_id": "stylekorean_global",
    "currency": "USD",
    "availability": "in_stock",
    "offer_type": "retailer",
    "is_first_party": False,
    "readiness_tier": "referral_only",
    "price_confidence": 0.9,
    "updated_at": None,
    "price_amount": 17.50,
    "destination_url": "https://www.stylekorean.com/product/detail?pid=123",
    "merchant_name": "StyleKorean",
    "content_key": "ck_cosrx_snail",
}


def _catalog_arm_fetch_all(query: str, values=None, *, offer_rows=None):
    """Every OTHER source misses, so only the catalog arm can answer."""
    q = str(query)
    if "FROM catalog_products" in q and "JOIN catalog_offers" in q:
        return list(offer_rows if offer_rows is not None else [_CATALOG_OFFER_ROW])
    return []


def test_catalog_offers_arm_surfaces_a_retailer_by_signature(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """A retailer offer attached by scripts/attach_retailer_offer.py becomes visible to an agent."""
    import routes.agent_shop_gateway as gateway

    async def fake_fetch_all(query: str, values=None):
        return _catalog_arm_fetch_all(query, values)

    monkeypatch.setenv("SHOP_INVOKE_ANON_RPM", "0")
    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(
        gateway, "_make_external_redirect_url",
        AsyncMock(return_value="https://example.com/r?token=catalog"))

    res = client.post(
        "/agent/shop/v1/invoke",
        json={"operation": "offers.resolve",
              "payload": {"product": {"product_id": "sig_catalog_1"}, "limit": 10,
                          "market": "US", "tool": "*", "commerce_surface": "agent_api"},
              "metadata": {"source": "creator-agent-ui"}},
    )
    assert res.status_code == 200
    body = res.json()
    offers = body.get("offers") or []
    assert offers, "an attached retailer offer must reach the agent"
    o = offers[0]
    # THE SHAPE THE GATEWAY READS. offerToSignal reads TOP-LEVEL merchant_id/merchant_name/
    # availability/url; the seed and internal lanes emit seller/in_stock/source.merchant_id only,
    # which is why their offers reach an agent that cannot name the merchant.
    assert o["merchant_id"] == "stylekorean_global"
    assert o["merchant_name"] == "StyleKorean"
    assert o["availability"] == "in_stock"
    assert o["url"] == "https://www.stylekorean.com/product/detail?pid=123"
    assert o["price"] == 17.5 and o["currency"] == "USD"
    assert o["purchase_route"] == "affiliate_outbound"
    assert o["affiliate_url"] == "https://example.com/r?token=catalog"
    assert o["cart_prefilled"] is None, "we do not know what a retailer destination lands on"
    metadata = body.get("metadata") or {}
    assert metadata.get("has_external") is True
    assert any(
        str(s.get("source")) == "catalog_offers"
        and str(s.get("status")) == "ok"
        and str(s.get("query")) == "catalog_offers_by_canonical_identity"
        for s in (metadata.get("sources") or [])
    )
    # No new resolution_mode literal: an external-only answer keeps the existing vocabulary.
    assert body.get("resolution_mode") == "external_only"


def test_catalog_offers_arm_ships_an_in_stock_seller_ahead_of_a_cheaper_sold_out_one(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """Measured 2026-09-18 on the Purito Oat-in Calming Gel Cream: best offer eyurs.com $13
    out_of_stock over sokoglam.com $19.50 in_stock. The fake returns the rows in the old
    price-only order, so this proves the ranker downstream of the SQL holds the line too (the
    SQL half, ORDER BY before LIMIT, can only be proved on Postgres — see
    tests/test_offers_resolve_catalog_arm_postgres.py). It also pins that the SQL is handed the
    SAME vocabulary the `in_stock` flag is computed from."""
    import routes.agent_shop_gateway as gateway

    rows = [
        {**_CATALOG_OFFER_ROW, "offer_id": "of_eyurs", "merchant_id": "eyurs",
         "merchant_name": "eyurs", "availability": "out_of_stock", "price_amount": 13.00,
         "destination_url": "https://eyurs.com/products/purito-oat"},
        {**_CATALOG_OFFER_ROW, "offer_id": "of_sokoglam", "merchant_id": "sokoglam",
         "merchant_name": "Soko Glam", "availability": "in_stock", "price_amount": 19.50,
         "destination_url": "https://sokoglam.com/products/purito-oat"},
        {**_CATALOG_OFFER_ROW, "offer_id": "of_ohlolly", "merchant_id": "ohlolly",
         "merchant_name": "Oh Lolly", "availability": "OUT_OF_STOCK ", "price_amount": 21.00,
         "destination_url": "https://ohlolly.com/products/purito-oat"},
    ]
    bound = {}

    async def fake_fetch_all(query: str, values=None):
        q = str(query)
        if "FROM catalog_products" in q and "JOIN catalog_offers" in q:
            bound.update(values or {})
        return _catalog_arm_fetch_all(query, values, offer_rows=rows)

    monkeypatch.setenv("SHOP_INVOKE_ANON_RPM", "0")
    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(
        gateway, "_make_external_redirect_url",
        AsyncMock(return_value="https://example.com/r?token=catalog"))

    res = client.post(
        "/agent/shop/v1/invoke",
        json={"operation": "offers.resolve",
              "payload": {"product": {"product_id": "ext:retailer:purito"}, "limit": 10,
                          "market": "US", "tool": "*", "commerce_surface": "agent_api"},
              "metadata": {"source": "creator-agent-ui"}},
    )
    assert res.status_code == 200
    offers = res.json().get("offers") or []
    assert [o["source"]["offer_id"] for o in offers] == ["of_sokoglam", "of_eyurs", "of_ohlolly"]
    assert [o["in_stock"] for o in offers] == [True, False, False]
    assert bound.get("unavailable") == sorted(gateway.OFFER_UNAVAILABLE_AVAILABILITIES)


def test_catalog_offers_arm_now_RUNS_beside_the_seed_lane(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """UNGATED. The first cut ran only when nothing else resolved, which made it nearly inert:
    measured 2026-09-06, 1,124 products carry an unsuppressed retailer offer and 1,110 of them are
    ALSO seeded — so the gate left the arm serving about 14. The competition worth showing lives
    on exactly the products the gate excluded."""
    import routes.agent_shop_gateway as gateway

    async def fake_fetch_all(query: str, values=None):
        q = str(query)
        if "FROM catalog_products" in q and "JOIN catalog_offers" in q:
            return [_CATALOG_OFFER_ROW]
        return _sig_lane_fetch_all(query, values)

    async def fake_gate(*args, **kwargs):
        return False, type("GateStatus", (), {"blocker_anomaly_types": []})()

    monkeypatch.setenv("SHOP_INVOKE_ANON_RPM", "0")
    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(gateway, "should_block_external_referral_runtime", fake_gate)
    monkeypatch.setattr(
        gateway, "_make_external_redirect_url",
        AsyncMock(return_value="https://example.com/r?token=x"))

    res = client.post(
        "/agent/shop/v1/invoke",
        json={"operation": "offers.resolve",
              "payload": {"product": {"product_id": "sig_test_mirror_1"}, "limit": 10,
                          "market": "US", "tool": "*", "commerce_surface": "agent_api"},
              "metadata": {"source": "creator-agent-ui"}},
    )
    assert res.status_code == 200
    offers = res.json().get("offers") or []
    ids = [str(o.get("offer_id") or "") for o in offers]
    assert any(i.startswith("of:external_seed:") for i in ids), "the seed lane still answers"
    assert any(i.startswith("of:catalog_offer:") for i in ids), (
        "the retailer must now appear BESIDE the seed offer — that is the competition"
    )
    # `row_count` is what the query FOUND; `emitted` is what this arm APPENDED. Without the second
    # number a fully-truncated arm reads as "ok, row_count=1" while the buyer saw nothing from it.
    assert any(
        str(src.get("source")) == "catalog_offers" and src.get("emitted") == 1
        for src in ((res.json().get("metadata") or {}).get("sources") or [])
    ), "the arm must report what it actually emitted"


def test_the_same_destination_is_not_offered_twice(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """`external_offer_dual_write` writes some destinations into BOTH stores, so the same retailer
    can arrive twice. Measured over 400 product/offer/seed triples, 19 shared a destination host.
    The key is the HOST, not the product: same host means we would send the buyer to the same
    place twice."""
    import routes.agent_shop_gateway as gateway

    # a catalog offer pointing at the SAME host the seed lane's offer uses
    same_host_row = {**_CATALOG_OFFER_ROW,
                     "destination_url": "https://www.sigbrand.example/products/dup",
                     "merchant_id": "dup_merchant"}

    async def fake_fetch_all(query: str, values=None):
        q = str(query)
        if "FROM catalog_products" in q and "JOIN catalog_offers" in q:
            return [same_host_row]
        return _sig_lane_fetch_all(query, values)

    async def fake_gate(*args, **kwargs):
        return False, type("GateStatus", (), {"blocker_anomaly_types": []})()

    monkeypatch.setenv("SHOP_INVOKE_ANON_RPM", "0")
    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(gateway, "should_block_external_referral_runtime", fake_gate)
    monkeypatch.setattr(
        gateway, "_make_external_redirect_url",
        AsyncMock(return_value="https://example.com/r?token=x"))

    res = client.post(
        "/agent/shop/v1/invoke",
        json={"operation": "offers.resolve",
              "payload": {"product": {"product_id": "sig_test_mirror_1"}, "limit": 10,
                          "market": "US", "tool": "*", "commerce_surface": "agent_api"},
              "metadata": {"source": "creator-agent-ui"}},
    )
    assert res.status_code == 200
    body = res.json()
    ids = [str(o.get("offer_id") or "") for o in (body.get("offers") or [])]
    assert not any(i.startswith("of:catalog_offer:") for i in ids), (
        "a catalog offer pointing at a host the seed lane already claimed is a duplicate"
    )
    assert any(
        str(s.get("source")) == "catalog_offers" and s.get("deduped") == 1
        and s.get("emitted") is None  # deduped away, so nothing was emitted
        for s in ((body.get("metadata") or {}).get("sources") or [])
    ), "the dedupe must be counted, not silent"


def test_catalog_offers_arm_reports_an_empty_answer_as_such(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """A zero must be diagnosable. The failure this system keeps producing is a silent empty that
    reads as 'nothing matched' when a filter quietly dropped everything."""
    import routes.agent_shop_gateway as gateway

    async def fake_fetch_all(query: str, values=None):
        return _catalog_arm_fetch_all(query, values, offer_rows=[])

    monkeypatch.setenv("SHOP_INVOKE_ANON_RPM", "0")
    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)

    res = client.post(
        "/agent/shop/v1/invoke",
        json={"operation": "offers.resolve",
              "payload": {"product": {"product_id": "sig_catalog_empty"}, "limit": 10,
                          "market": "US", "tool": "*", "commerce_surface": "agent_api"},
              "metadata": {"source": "creator-agent-ui"}},
    )
    assert res.status_code == 200
    metadata = res.json().get("metadata") or {}
    assert any(
        str(s.get("source")) == "catalog_offers" and str(s.get("status")) == "empty"
        and str(s.get("reason_code")) == "no_candidates"
        for s in (metadata.get("sources") or [])
    ), "the arm must record that it ran and matched nothing"


def test_catalog_offers_arm_ships_the_offer_even_when_attribution_fails(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """_make_external_redirect_url returns None for a destination it will not sign. The seed lane
    `continue`s on that — a silent drop. Here the offer still ships with its plain destination and
    the shortfall is COUNTED, because an agent seeing nothing cannot tell 'no offers' from
    'we refused to sign the link'. The outbound allowlist is empty in every market today
    (measured 2026-09-06) and an empty allowlist allows all, so this is the guard, not the norm."""
    import routes.agent_shop_gateway as gateway

    async def fake_fetch_all(query: str, values=None):
        return _catalog_arm_fetch_all(query, values)

    monkeypatch.setenv("SHOP_INVOKE_ANON_RPM", "0")
    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(gateway, "_make_external_redirect_url", AsyncMock(return_value=None))

    res = client.post(
        "/agent/shop/v1/invoke",
        json={"operation": "offers.resolve",
              "payload": {"product": {"product_id": "sig_catalog_1"}, "limit": 10,
                          "market": "US", "tool": "*", "commerce_surface": "agent_api"},
              "metadata": {"source": "creator-agent-ui"}},
    )
    assert res.status_code == 200
    body = res.json()
    offers = body.get("offers") or []
    assert offers, "an unsignable destination must not silently drop the offer"
    # VISIBLE, but not mislabelled: `affiliate_url` means an attributed /r link, so a refusal
    # leaves it None rather than smuggling the raw destination under the signed-link key.
    assert offers[0]["affiliate_url"] is None
    assert offers[0]["url"] == "https://www.stylekorean.com/product/detail?pid=123"
    assert any(
        str(s.get("source")) == "catalog_offers" and s.get("unattributed") == 1
        for s in ((body.get("metadata") or {}).get("sources") or [])
    ), "the unattributed count must be visible in the source entry"


def test_catalog_offers_arm_sources_only_retailer_offers(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """DEDUPE GUARD. `catalog_offers` also holds a `brand_direct` row for the same product, and the
    seed lane already emits that destination — sourcing both would double-list the brand.

    The fake SIMULATES THE DATABASE rather than ignoring the query: it applies the conjunct the way
    Postgres would, so deleting the filter from the SQL changes what comes back. A fake that
    returns its row whatever the query says cannot see this filter at all — the first version of
    this suite had exactly that hole, and the mutant survived."""
    import routes.agent_shop_gateway as gateway

    brand_direct_row = {
        **_CATALOG_OFFER_ROW,
        "offer_id": "of_brand_1",
        "merchant_id": "cosrx_direct",
        "merchant_name": "COSRX",
        "offer_type": "brand_direct",
        "is_first_party": True,
        "destination_url": "https://cosrx.com/products/snail-essence",
    }

    async def fake_fetch_all(query: str, values=None):
        q = str(query)
        if "FROM catalog_products" in q and "JOIN catalog_offers" in q:
            # apply the conjunct as the DB would
            if "offer_type = 'retailer'" in q:
                return [_CATALOG_OFFER_ROW]
            return [brand_direct_row, _CATALOG_OFFER_ROW]
        return []

    monkeypatch.setenv("SHOP_INVOKE_ANON_RPM", "0")
    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(
        gateway, "_make_external_redirect_url",
        AsyncMock(return_value="https://example.com/r?token=catalog"))

    res = client.post(
        "/agent/shop/v1/invoke",
        json={"operation": "offers.resolve",
              "payload": {"product": {"product_id": "sig_catalog_1"}, "limit": 10,
                          "market": "US", "tool": "*", "commerce_surface": "agent_api"},
              "metadata": {"source": "creator-agent-ui"}},
    )
    assert res.status_code == 200
    offers = res.json().get("offers") or []
    assert offers, "the retailer offer must still ship"
    assert all(o["source"]["offer_type"] == "retailer" for o in offers), (
        "a brand_direct row must never be sourced here — the seed lane already emits that "
        "destination"
    )
    assert all(o["merchant_id"] != "cosrx_direct" for o in offers)


# --- catalog_offers arm: a merchant-scoped (merchant_id, source product id) ref -------------------
#
# Search hands out `canonical_product_ref` as (merchant_id, product_id = the listing's
# source_product_id). The arm matched only a signature, content_key or product_key, so that ref found
# no catalog offer at all. The ONE live listing the merchant holds under that source id now joins by
# its product_key. Made-up ids and placeholder hosts throughout.

_SCOPED_MERCHANT = "merch_obs_0a1b2c3d4e5f6071"
_SCOPED_OTHER_MERCHANT = "merch_obs_8f7e6d5c4b3a2910"
_SCOPED_HEX = "c0ffee00" * 4
_SCOPED_SOURCE_ID = f"retailer:{_SCOPED_HEX}"
_SCOPED_LISTING_KEY = f"ext:retailer:{_SCOPED_HEX}"
_SCOPED_OFFER_ROW = {
    **_CATALOG_OFFER_ROW,
    "offer_id": "of_scoped_1",
    "product_key": _SCOPED_LISTING_KEY,
    "merchant_id": _SCOPED_MERCHANT,
    "merchant_name": "Placeholder Retailer",
    "currency": "USD",
    "price_amount": 12.50,
    "destination_url": "https://retailer.example.test/products/lip-tint",
    "content_key": "ck_" + "d00d" * 8,
}


def _is_scoped_listing_lookup(query: str, values=None) -> bool:
    """Routed on the statement's own binds, never on its text."""
    v = values or {}
    return "FROM catalog_products" in str(query) and {"merchant_id", "platforms", "aliases"} <= set(v)


def _scoped_fetch_all(*, listings, lookup_error=None, honour_market=True, seen=None):
    """`listings`: (merchant_id, source_product_id, product_key[, platform]) rows the lookup can find
    (platform defaults to the seed platform). The fake applies the merchant, platform and source id
    filters as the database would. The catalog statement answers the US/USD offer only when its listing
    key is among the bound aliases and, with `honour_market`, only as its `o.market` conjunct would."""

    async def fake_fetch_all(query: str, values=None):
        values = values or {}
        if seen is not None:
            seen.append((str(query), dict(values)))
        if _is_scoped_listing_lookup(query, values):
            if lookup_error is not None:
                raise lookup_error
            rows = []
            for listing in listings:
                merchant, source_id, key = listing[:3]
                platform = listing[3] if len(listing) > 3 else "external_seed"
                if (merchant == values["merchant_id"] and platform in values["platforms"]
                        and source_id in values["aliases"]):
                    rows.append({"product_key": key})
            return rows[:2]
        q = str(query)
        if "FROM catalog_products" in q and "JOIN catalog_offers" in q:
            if _SCOPED_LISTING_KEY not in (values.get("aliases") or []):
                return []
            if honour_market and values.get("market") not in (None, "US"):
                return []
            return [dict(_SCOPED_OFFER_ROW)]
        return []

    return fake_fetch_all


def _post_scoped(client, *, merchant_id=_SCOPED_MERCHANT, product_id=_SCOPED_SOURCE_ID, market="US"):
    product = {"product_id": product_id, **({"merchant_id": merchant_id} if merchant_id else {})}
    payload = {"product": product, "limit": 10, "tool": "*", "commerce_surface": "agent_api",
               **({"market": market} if market is not None else {})}
    res = client.post(
        "/agent/shop/v1/invoke",
        json={"operation": "offers.resolve", "payload": payload, "metadata": {"source": "creator-agent-ui"}},
    )
    assert res.status_code == 200
    return res.json()


def _scoped_setup(monkeypatch, fake_fetch_all):
    import routes.agent_shop_gateway as gateway

    monkeypatch.setenv("SHOP_INVOKE_ANON_RPM", "0")
    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(
        gateway, "_make_external_redirect_url",
        AsyncMock(return_value="https://example.com/r?token=catalog"))


def _catalog_binds(seen):
    return [v for q, v in seen if "FROM catalog_products" in q and "JOIN catalog_offers" in q]


def test_a_merchant_scoped_source_product_ref_serves_its_listings_catalog_offer(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    seen: list = []
    _scoped_setup(monkeypatch, _scoped_fetch_all(
        listings=[(_SCOPED_MERCHANT, _SCOPED_SOURCE_ID, _SCOPED_LISTING_KEY)], seen=seen))
    body = _post_scoped(client)
    offers = body.get("offers") or []
    assert [o["source"]["offer_id"] for o in offers] == ["of_scoped_1"]
    assert offers[0]["merchant_id"] == _SCOPED_MERCHANT
    assert offers[0]["url"] == "https://retailer.example.test/products/lip-tint"
    assert offers[0]["price"] == 12.5 and offers[0]["currency"] == "USD"
    # The lookup is merchant-exact and bounded, and the listing key is ADDED to the caller's aliases.
    lookups = [v for q, v in seen if _is_scoped_listing_lookup(q, v)]
    assert len(lookups) == 1
    assert lookups[0]["merchant_id"] == _SCOPED_MERCHANT
    assert lookups[0]["platforms"] == ["external_seed"]
    assert lookups[0]["aliases"] == [_SCOPED_SOURCE_ID, _SCOPED_HEX]
    lookup_sql = next(q for q, v in seen if _is_scoped_listing_lookup(q, v))
    assert "LIMIT 2" in lookup_sql
    assert "merchant_id = :merchant_id" in lookup_sql and "platform = ANY(:platforms)" in lookup_sql
    assert "source_product_id = ANY(:aliases)" in lookup_sql
    assert "suppressed_at IS NULL" in lookup_sql and "suppression_reason IS NULL" in lookup_sql
    (binds,) = _catalog_binds(seen)
    assert binds["aliases"][:-1] == [_SCOPED_SOURCE_ID, _SCOPED_HEX]
    assert binds["aliases"][-1] == _SCOPED_LISTING_KEY
    assert binds["market"] == "US" and binds["buyer_currency"] == "USD"


def test_a_source_product_ref_under_another_merchant_finds_no_listing(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    seen: list = []
    _scoped_setup(monkeypatch, _scoped_fetch_all(
        listings=[(_SCOPED_MERCHANT, _SCOPED_SOURCE_ID, _SCOPED_LISTING_KEY)], seen=seen))
    body = _post_scoped(client, merchant_id=_SCOPED_OTHER_MERCHANT)
    assert (body.get("offers") or []) == []
    (binds,) = _catalog_binds(seen)
    assert _SCOPED_LISTING_KEY not in binds["aliases"]


def test_a_source_product_ref_naming_two_listings_names_none(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    seen: list = []
    _scoped_setup(monkeypatch, _scoped_fetch_all(listings=[
        (_SCOPED_MERCHANT, _SCOPED_SOURCE_ID, _SCOPED_LISTING_KEY),
        (_SCOPED_MERCHANT, _SCOPED_SOURCE_ID, f"ext:retailer:{'beef0000' * 4}"),
    ], seen=seen))
    body = _post_scoped(client)
    assert (body.get("offers") or []) == []
    (binds,) = _catalog_binds(seen)
    assert _SCOPED_LISTING_KEY not in binds["aliases"]


def test_a_failed_listing_lookup_leaves_the_answer_as_it_was(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    def shape(body):
        return {
            "offers": body.get("offers"),
            "offers_count": body.get("offers_count"),
            "resolution_mode": body.get("resolution_mode"),
            "sources": [
                (s.get("source"), s.get("status"), s.get("reason_code"), s.get("row_count"))
                for s in (body.get("metadata") or {}).get("sources") or []
            ],
        }

    _scoped_setup(monkeypatch, _scoped_fetch_all(listings=[]))
    baseline = shape(_post_scoped(client))
    for error in (RuntimeError("db down"), asyncio.TimeoutError()):
        _scoped_setup(monkeypatch, _scoped_fetch_all(
            listings=[(_SCOPED_MERCHANT, _SCOPED_SOURCE_ID, _SCOPED_LISTING_KEY)], lookup_error=error))
        with caplog.at_level(logging.WARNING, logger="routes.agent_shop_gateway"):
            failed = shape(_post_scoped(client))
        assert failed == baseline, type(error).__name__
        assert any("merchant_listing_lookup.failed" in r.getMessage() for r in caplog.records)
        caplog.clear()
    # The catalog arm itself still ran (its own source entry, not an error).
    assert ("catalog_offers", "empty", "no_candidates", 0) in baseline["sources"]


def test_a_gb_request_gets_no_us_dollar_offer_through_a_merchant_scoped_ref(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """Even with the market conjunct ignored (the fake hands back the US/USD offer whatever market is
    bound), the buyer-currency rule withholds it from a GB buyer."""
    seen: list = []
    _scoped_setup(monkeypatch, _scoped_fetch_all(
        listings=[(_SCOPED_MERCHANT, _SCOPED_SOURCE_ID, _SCOPED_LISTING_KEY)], honour_market=False, seen=seen))
    body = _post_scoped(client, market="GB")
    assert (body.get("offers") or []) == []
    (binds,) = _catalog_binds(seen)
    assert binds["market"] == "GB" and binds["buyer_currency"] == "GBP"
    assert binds["aliases"][-1] == _SCOPED_LISTING_KEY, "the listing was found; the market withheld its offer"


@pytest.mark.parametrize("market", ["US", "SG", "GB", "DE", None, "ZZ"])
def test_every_market_cell_answers_the_merchant_scoped_ref_as_the_listing_key_itself(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, market
) -> None:
    """The merchant-scoped ref is answered exactly as the listing's own product_key is, market by
    market: same offers, same binds (the market and its currency are never defaulted or rewritten).
    A market this backend does not price (DE, ZZ) is refused by name for both refs alike, before any
    catalog read."""

    unpriced = market in ("DE", "ZZ")

    def answer(**kwargs):
        seen: list = []
        _scoped_setup(monkeypatch, _scoped_fetch_all(
            listings=[(_SCOPED_MERCHANT, _SCOPED_SOURCE_ID, _SCOPED_LISTING_KEY)], seen=seen))
        body = _post_scoped(client, market=market, **kwargs)
        if unpriced:
            assert (body["status"], body["error"]["reason"], body["market"]) == ("error", "market_not_priced", market)
            assert _catalog_binds(seen) == [] and not body.get("offers")
            return [], None
        (binds,) = _catalog_binds(seen)
        return [(o["source"]["offer_id"], o["price"], o["currency"]) for o in body.get("offers") or []], binds

    if unpriced:
        answer()
        answer(merchant_id=None, product_id=_SCOPED_LISTING_KEY)
        return

    scoped, scoped_binds = answer()
    direct, direct_binds = answer(merchant_id=None, product_id=_SCOPED_LISTING_KEY)
    assert scoped == direct
    for key in ("market", "buyer_currency", "limit", "unavailable"):
        assert scoped_binds[key] == direct_binds[key], key
    assert scoped_binds["market"] == market
    expected_currency = {"US": "USD", "SG": "SGD", "GB": "GBP"}.get(market)
    assert scoped_binds["buyer_currency"] == expected_currency
    # Served only where the offer's own market and currency can be: US, or no market stated.
    assert bool(scoped) is (market in ("US", None))


def test_the_merchant_listing_lookup_never_runs_without_a_merchant_scope(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    seen: list = []
    _scoped_setup(monkeypatch, _scoped_fetch_all(
        listings=[(_SCOPED_MERCHANT, _SCOPED_SOURCE_ID, _SCOPED_LISTING_KEY)], seen=seen))
    body = _post_scoped(client, merchant_id=None)
    assert (body.get("offers") or []) == []
    assert not any(_is_scoped_listing_lookup(q, v) for q, v in seen)


def test_the_merchant_listing_lookup_reads_product_refs_only_never_sku_aliases(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    seen: list = []
    _scoped_setup(monkeypatch, _scoped_fetch_all(
        listings=[(_SCOPED_MERCHANT, "48000000000001", f"ext:retailer:{'beef0000' * 4}")], seen=seen))
    res = client.post("/agent/shop/v1/invoke", json={
        "operation": "offers.resolve",
        "payload": {"product": {"product_id": _SCOPED_SOURCE_ID, "sku_id": "48000000000001",
                                "merchant_id": _SCOPED_MERCHANT},
                    "limit": 10, "market": "US", "tool": "*", "commerce_surface": "agent_api"},
        "metadata": {"source": "creator-agent-ui"},
    })
    assert res.status_code == 200
    (lookup,) = [v for q, v in seen if _is_scoped_listing_lookup(q, v)]
    assert lookup["aliases"] == [_SCOPED_SOURCE_ID, _SCOPED_HEX]
    assert not any("48000000000001" in str(a) for a in lookup["aliases"]), "a variant id is never a listing ref"
    (binds,) = _catalog_binds(seen)
    assert f"ext:retailer:{'beef0000' * 4}" not in binds["aliases"]


@pytest.mark.parametrize("ref", ["sig_" + "a1" * 16, "ck_" + "b2" * 16, "SIG_" + "C3" * 16])
def test_the_merchant_listing_lookup_never_runs_for_a_signature_or_content_key(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, ref
) -> None:
    seen: list = []
    _scoped_setup(monkeypatch, _scoped_fetch_all(
        listings=[(_SCOPED_MERCHANT, ref, _SCOPED_LISTING_KEY)], seen=seen))
    _post_scoped(client, product_id=ref)
    assert not any(_is_scoped_listing_lookup(q, v) for q, v in seen), ref
    (binds,) = _catalog_binds(seen)
    assert binds["aliases"][0] == ref, "the arm still asks by the id itself"


def test_a_listing_on_a_platform_outside_the_lookup_set_is_not_widened(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """A connected merchant's own product is answered by the internal lane: its scoped ref is not
    widened to the retailer offers on its content key (today's answer)."""
    seen: list = []
    _scoped_setup(monkeypatch, _scoped_fetch_all(
        listings=[(_SCOPED_MERCHANT, _SCOPED_SOURCE_ID, _SCOPED_LISTING_KEY, "placeholder_platform")], seen=seen))
    body = _post_scoped(client)
    assert (body.get("offers") or []) == []
    (binds,) = _catalog_binds(seen)
    assert _SCOPED_LISTING_KEY not in binds["aliases"]


def test_the_lookup_platform_is_the_seed_platform_the_catalog_writes():
    import routes.agent_shop_gateway as gateway
    import scripts.mirror_external_seeds_to_catalog_products as mirror
    from services.external_seed_servability import EXTERNAL_SEED_PLATFORM

    assert gateway._MERCHANT_SCOPED_LISTING_PLATFORMS == (EXTERNAL_SEED_PLATFORM,) == (mirror.PLATFORM,)


def test_the_merchant_listing_lookup_is_bounded_at_one_second_and_never_hangs(monkeypatch: pytest.MonkeyPatch) -> None:
    """A lookup that never answers is given up after at most 1 s, even when the seed-query budget is
    larger, and answers None (the arm then runs without it). Bounded from outside so a regression fails
    instead of hanging the suite."""
    import time

    import routes.agent_shop_gateway as gateway

    monkeypatch.setattr(gateway, "OFFERS_RESOLVE_SEED_QUERY_TIMEOUT_SECONDS", 30.0)

    class _NeverAnswers:
        async def fetch_all(self, query, values=None):
            await asyncio.Event().wait()

    async def go():
        started = time.monotonic()
        result = await asyncio.wait_for(
            gateway._merchant_scoped_listing_product_key(
                _NeverAnswers(), merchant_id=_SCOPED_MERCHANT, aliases=[_SCOPED_SOURCE_ID]),
            timeout=3.0,
        )
        return result, time.monotonic() - started

    result, elapsed = asyncio.run(go())
    assert result is None
    assert 0.9 <= elapsed < 2.0, elapsed


def test_a_sku_matched_seed_offer_outranks_a_catalog_offer(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """RANKING, now that both sources compete. A catalog retailer offer names a PRODUCT page, so
    it carries the handler's product-grain confidence (0.8); a seed offer that matched a variant
    carries 1.0 and must stay ahead of it. Before the merge nothing ranked against this arm, so
    its earlier 1.0 was an unfalsifiable overclaim — this is the test that would have caught it."""
    import routes.agent_shop_gateway as gateway

    async def fake_fetch_all(query: str, values=None):
        q = str(query)
        if "FROM catalog_products" in q and "JOIN catalog_offers" in q:
            # cheaper than the seed offer, to prove ordering is by tier and not by price alone
            return [{**_CATALOG_OFFER_ROW, "price_amount": 1.00}]
        return _sig_lane_fetch_all(query, values)

    async def fake_gate(*args, **kwargs):
        return False, type("GateStatus", (), {"blocker_anomaly_types": []})()

    monkeypatch.setenv("SHOP_INVOKE_ANON_RPM", "0")
    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(gateway, "should_block_external_referral_runtime", fake_gate)
    monkeypatch.setattr(
        gateway, "_make_external_redirect_url",
        AsyncMock(return_value="https://example.com/r?token=x"))

    res = client.post(
        "/agent/shop/v1/invoke",
        json={"operation": "offers.resolve",
              "payload": {"product": {"product_id": "sig_test_mirror_1"}, "limit": 10,
                          "market": "US", "tool": "*", "commerce_surface": "agent_api"},
              "metadata": {"source": "creator-agent-ui"}},
    )
    assert res.status_code == 200
    offers = res.json().get("offers") or []
    ids = [str(o.get("offer_id") or "") for o in offers]
    assert len(ids) >= 2, ids
    seed_at = next(i for i, x in enumerate(ids) if x.startswith("of:external_seed:"))
    cat_at = next(i for i, x in enumerate(ids) if x.startswith("of:catalog_offer:"))
    assert seed_at < cat_at, (
        "a variant-matched seed offer must outrank a product-grain catalog offer even when the "
        "catalog offer is cheaper"
    )
    assert offers[cat_at]["confidence"] == 0.8


def _many_variant_seed_row(n: int):
    row = _sig_lane_seed_row()
    data = dict(row.get("seed_data") or {})
    data["variants"] = [
        {"variant_id": f"v{i}", "id": f"v{i}", "title": f"Shade {i}", "sku": f"S{i}",
         "price_amount": 45.0 + i, "price": 45.0 + i, "currency": "USD",
         "price_currency": "USD", "availability": "in_stock", "in_stock": True,
         "image_url": f"https://cdn.x/{i}.jpg"}
        for i in range(n)
    ]
    row["seed_data"] = data
    return row


def test_a_variant_fan_out_cannot_truncate_the_competing_retailer_away(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """THE BLOCKING CASE. With no sku_id the seed lane emits one offer PER VARIANT — all to the
    SAME host, all at the same confidence as a catalog retailer offer. Stable sort plus
    seeds-first meant a ten-shade lipstick shipped ten links to one seller and truncated the
    competing retailer away, while `metadata.sources` still said `catalog_offers: ok`.

    Measured against the real route before the fix: 10 variants at limit=10 shipped 0 catalog
    offers; 3 variants at limit=3 the same. In prod that is 6 products at limit=10 but 50 at
    limit=3 and 98 at limit=2 — and the caller picks the limit."""
    import routes.agent_shop_gateway as gateway

    async def fake_fetch_all(query: str, values=None):
        q = str(query)
        if "FROM catalog_products" in q and "JOIN catalog_offers" in q:
            return [_CATALOG_OFFER_ROW]
        if "FROM catalog_products" in q and "pivota_signature_id = ANY" in q:
            return [{"source_ref": "eps_sig_1"}]
        if "FROM external_product_seeds" in q and "id = ANY(:mapped_seed_ids)" in q:
            return [_many_variant_seed_row(12)]
        return []

    async def fake_gate(*args, **kwargs):
        return False, type("GateStatus", (), {"blocker_anomaly_types": []})()

    monkeypatch.setenv("SHOP_INVOKE_ANON_RPM", "0")
    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(gateway, "should_block_external_referral_runtime", fake_gate)
    monkeypatch.setattr(
        gateway, "_make_external_redirect_url",
        AsyncMock(return_value="https://example.com/r?token=x"))

    for limit in (10, 3, 2):
        res = client.post(
            "/agent/shop/v1/invoke",
            json={"operation": "offers.resolve",
                  "payload": {"product": {"product_id": "sig_test_mirror_1"}, "limit": limit,
                              "market": "US", "tool": "*", "commerce_surface": "agent_api"},
                  "metadata": {"source": "creator-agent-ui"}},
        )
        assert res.status_code == 200
        offers = res.json().get("offers") or []
        ids = [str(o.get("offer_id") or "") for o in offers]
        assert len(ids) <= limit, f"limit={limit} must still be honoured: {ids}"
        # ONE OFFER PER SELLER LISTING: the 12-shade seed is one offer (its shades ride in
        # `variants`), so seed + retailer is 2 offers at any limit >= 2. It used to fan out one
        # offer per shade and fill the head with them.
        assert len(ids) == min(limit, 2), f"limit={limit}: one offer per seller: {ids}"
        (seed_offer,) = [o for o in offers if str(o.get("offer_id") or "").startswith("of:external_seed:")]
        assert seed_offer["variant_count"] == 12
        assert len(seed_offer["variants"]) == 12
        assert any(i.startswith("of:catalog_offer:") for i in ids), (
            f"limit={limit}: the competing retailer must survive a variant fan-out — {ids}"
        )
        assert any(i.startswith("of:external_seed:") for i in ids), (
            f"limit={limit}: the seed must still be represented — {ids}"
        )


def test_host_diverse_head_treats_hostless_offers_as_distinct() -> None:
    """Internal (buy-here) offers name no destination host at all. Keying them all on the empty
    string would collapse every one of them into a single slot and hand back one offer where the
    caller asked for five — the opposite of the starvation this function exists to prevent."""
    from routes.agent_shop_gateway import _host_diverse_head

    hostless = [{"offer_id": f"of:internal:{i}", "source": {}} for i in range(5)]
    assert len(_host_diverse_head(hostless, 5)) == 5
    assert [o["offer_id"] for o in _host_diverse_head(hostless, 3)] == [
        "of:internal:0", "of:internal:1", "of:internal:2"
    ]

    # THE CASE THAT DISTINGUISHES THE SENTINEL. Two hostless offers must BOTH reach the head in
    # rank order; keying them on the empty string collapses them to one and lets a lower-ranked
    # real host take the freed slot. The fill pass hides this whenever there is room, so the
    # fixture must carry more offers than `limit`.
    mixed = [
        {"offer_id": "of:a", "url": "https://one.example/p"},
        {"offer_id": "of:b", "source": {}},
        {"offer_id": "of:c", "source": {}},
        {"offer_id": "of:d", "url": "https://two.example/p"},
        {"offer_id": "of:e", "url": "https://three.example/p"},
    ]
    assert [o["offer_id"] for o in _host_diverse_head(mixed, 3)] == ["of:a", "of:b", "of:c"]


def test_enforced_preflight_degrades_the_cart_handoff_in_the_resolve_lane(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """The CALL SITE, on the population the gate actually applies to.

    Two things this pins that unit tests on the helper cannot:

    1. A mutation deleting the `continue` that consumes the verdict survives every helper test
       — the decision computed and thrown away, which is the shape of every gate-that-does-not-
       gate bug in this repo.
    2. The gate only runs where a PRE-FILLED CART is handed over. The stock harness seed is
       referral-only (`cart_prefilled: False`, `rail: 'referral'`), so an earlier version of
       this test drove a population the gate is deliberately blind to and would have passed
       with the wiring removed entirely. The seed here is stamped so `sole_stamped_variant_id`
       answers and `cart_variant_id` is set.
    """
    import copy

    import routes.agent_shop_gateway as gateway
    from services import checkout_preflight as cp

    CART_VID = "43062643884185"

    def _stamped(rows):
        """One snapshot variant carrying a NUMERIC shopify_variant_id — the only shape that
        makes storefront_is_shopify true AND sole_stamped_variant_id answer."""
        out = []
        for r in rows or []:
            if isinstance(r, dict) and isinstance(r.get("seed_data"), dict):
                r = copy.deepcopy(r)
                snap = r["seed_data"].setdefault("snapshot", {})
                snap["storefront_platform"] = "shopify"
                snap["variants"] = [{
                    "shopify_variant_id": CART_VID,
                    "variant_id": "SKU_SIG_1",
                    "title": "Sig Brand Treatment 50ml",
                    "price_amount": 45.0,
                    "price_currency": "USD",
                    "availability": "in_stock",
                }]
            out.append(r)
        return out

    async def fake_fetch_all(query: str, values=None):
        q = str(query)
        if "FROM catalog_products" in q and "JOIN catalog_offers" in q:
            return [_CATALOG_OFFER_ROW]
        return _stamped(_sig_lane_fetch_all(query, values))

    async def fake_gate(*args, **kwargs):
        return False, type("GateStatus", (), {"blocker_anomaly_types": []})()

    monkeypatch.setenv("SHOP_INVOKE_ANON_RPM", "0")
    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(gateway, "should_block_external_referral_runtime", fake_gate)
    monkeypatch.setattr(
        gateway, "_make_external_redirect_url",
        AsyncMock(return_value="https://example.com/r?token=x"))

    asked = []

    async def refusing_preflight(offer):
        asked.append(offer)
        return cp.PreflightVerdict(
            outcome=cp.BLOCK, reason=cp.R_GONE, would_block=True, mode=cp.mode())

    monkeypatch.setattr(cp, "preflight_and_record", refusing_preflight)

    def _seed_offers():
        res = client.post(
            "/agent/shop/v1/invoke",
            json={"operation": "offers.resolve",
                  "payload": {"product": {"product_id": "sig_test_mirror_1"}, "limit": 10,
                              "market": "US", "tool": "*", "commerce_surface": "agent_api"},
                  "metadata": {"source": "creator-agent-ui"}},
        )
        assert res.status_code == 200
        return [o for o in (res.json().get("offers") or [])
                if str(o.get("offer_id") or "").startswith("of:external_seed:")]

    # NORMALISE, do not exclude. A first cut subtracted every field that differed between two
    # identical calls, which swept up `execution_spec` wholesale — and cart_url/pdp_url live
    # INSIDE it, so a mutant rewriting cart_url in shadow passed. Only the click id and the
    # expiry legitimately vary per call.
    _VOLATILE = re.compile(r"clk_[0-9a-f]+")

    def _stable(obj):
        if isinstance(obj, str):
            return _VOLATILE.sub("clk_X", obj)
        if isinstance(obj, dict):
            return {k: _stable(v) for k, v in obj.items()
                    if k not in {"click_id", "expires_at"}}
        if isinstance(obj, list):
            return [_stable(v) for v in obj]
        return obj

    # OFF: the baseline. No call at all, so no HTTP and no observation row.
    monkeypatch.delenv("CHECKOUT_PREFLIGHT_MODE", raising=False)
    baseline = _seed_offers()
    assert baseline, "off must leave the lane untouched"
    assert asked == [], "off must not spend a request"
    assert _stable(baseline) == _stable(_seed_offers()), (
        "two identical OFF calls differ after normalisation — the shadow comparison below "
        "cannot be evidence")

    # The gate must be asking about the CART variant, not the seed's SKU. Asking about
    # `vid` (a plain SKU) is the round-5 fallback this file forbids and would refuse live
    # referral links while poisoning the shadow number.
    monkeypatch.setenv("CHECKOUT_PREFLIGHT_MODE", "shadow")
    shadow = _seed_offers()
    assert asked, "shadow must ASK on a cart-prefilled handoff — otherwise it measures nothing"
    assert asked[0]["execution_spec"]["variant_id"] == CART_VID, (
        f"preflight asked about {asked[0]['execution_spec']['variant_id']!r}, not the cart "
        "variant the redirect will use")
    assert _stable(shadow) == _stable(baseline), (
        "shadow changed the buyer-facing payload — including anything nested in "
        "execution_spec, where cart_url and pdp_url live")

    # ENFORCE: the same verdict now takes the CART away — and only the cart. Deleting the
    # offer would hide a still-reachable PDP; the refusal is evidence about the variant, not
    # about the product page.
    monkeypatch.setenv("CHECKOUT_PREFLIGHT_MODE", "enforce")
    enforced = _seed_offers()
    assert enforced, "an enforced refusal must not delete the offer"
    assert all(o.get("cart_prefilled") is False for o in enforced), (
        "the refused handoff must degrade to a referral")
    assert any(o.get("cart_prefilled") for o in baseline), (
        "the baseline must actually have been cart-prefilled, or this proves nothing")


def test_a_referral_only_offer_is_not_gated(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """The population the gate is deliberately blind to.

    `cart_variant_id` is None whenever we cannot name the variant with evidence, and the
    redirect degrades to an honest referral. Asking the merchant about the seed's `vid` there
    means asking about a plain SKU — `variant_absent` — which would refuse live referral links
    and fill the shadow report with refusals that are artifacts of the question. The stock
    harness seed is exactly that shape, so this uses it unmodified.
    """
    import routes.agent_shop_gateway as gateway
    from services import checkout_preflight as cp

    async def fake_fetch_all(query: str, values=None):
        q = str(query)
        if "FROM catalog_products" in q and "JOIN catalog_offers" in q:
            return [_CATALOG_OFFER_ROW]
        return _sig_lane_fetch_all(query, values)

    async def fake_gate(*args, **kwargs):
        return False, type("GateStatus", (), {"blocker_anomaly_types": []})()

    monkeypatch.setenv("SHOP_INVOKE_ANON_RPM", "0")
    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(gateway, "should_block_external_referral_runtime", fake_gate)
    monkeypatch.setattr(
        gateway, "_make_external_redirect_url",
        AsyncMock(return_value="https://example.com/r?token=x"))

    asked = []

    async def refusing_preflight(offer):
        asked.append(offer)
        return cp.PreflightVerdict(
            outcome=cp.BLOCK, reason=cp.R_GONE, would_block=True, mode=cp.mode())

    monkeypatch.setattr(cp, "preflight_and_record", refusing_preflight)
    monkeypatch.setenv("CHECKOUT_PREFLIGHT_MODE", "enforce")

    res = client.post(
        "/agent/shop/v1/invoke",
        json={"operation": "offers.resolve",
              "payload": {"product": {"product_id": "sig_test_mirror_1"}, "limit": 10,
                          "market": "US", "tool": "*", "commerce_surface": "agent_api"},
              "metadata": {"source": "creator-agent-ui"}},
    )
    assert res.status_code == 200
    offers = [o for o in (res.json().get("offers") or [])
              if str(o.get("offer_id") or "").startswith("of:external_seed:")]
    assert offers, "a referral-only offer must survive even a REFUSING preflight under enforce"
    assert all(o.get("cart_prefilled") is False for o in offers), "fixture is referral-only"
    assert asked == [], "the gate must not ask about a variant the redirect declined to use"


def _preflight_harness(monkeypatch, *, rows, stamped=True, stamped_indices=None):
    """offers.resolve with N seed rows and a counting preflight. Returns the ask log.

    `stamped=False` builds referral-only rows (no cart variant) -- the population the gate is
    blind to by design; `stamped_indices` stamps only those row indices, for a MIXED request."""
    import copy

    import routes.agent_shop_gateway as gateway
    from services import checkout_preflight as cp

    CART_VID = "43062643884185"

    def _prep(fetched):
        out = []
        for i, r in enumerate(fetched or []):
            if isinstance(r, dict) and isinstance(r.get("seed_data"), dict):
                r = copy.deepcopy(r)
                # DISTINCT question per row. Every row being a copy of one seed made the memo
                # dedup them to a single ask, which MASKED the budget: dropping `available()`
                # at the call site still produced one ask and the test passed. The budget and
                # the memo must be separable, so each row gets its own pdp_url and its own
                # cart variant.
                r["id"] = f"{r.get('id')}_{i}"
                r["external_product_id"] = f"{r.get('external_product_id')}_{i}"
                for _k in ("destination_url", "canonical_url"):
                    r[_k] = f"{r[_k]}-{i}"
                if stamped and (stamped_indices is None or i in stamped_indices):
                    snap = r["seed_data"].setdefault("snapshot", {})
                    snap["storefront_platform"] = "shopify"
                    snap["variants"] = [{
                        "shopify_variant_id": f"{CART_VID}{i}", "variant_id": "SKU_SIG_1",
                        "title": "T", "price_amount": 45.0, "price_currency": "USD",
                        "availability": "in_stock"}]
                # the CANDIDATE list the loop iterates is seed_data["variants"], which is a
                # different key from snapshot.variants that cart_variant_id comes from
                r["seed_data"]["variants"] = [
                    {"variant_id": f"SKU_{n}", "title": f"V{n}", "price_amount": 45.0,
                     "price_currency": "USD", "availability": "in_stock"}
                    for n in range(rows["variants_per_row"])
                ]
            out.append(r)
        return out

    async def fake_fetch_all(query: str, values=None):
        q = str(query)
        if "FROM catalog_products" in q and "JOIN catalog_offers" in q:
            return [_CATALOG_OFFER_ROW]
        fetched = _sig_lane_fetch_all(query, values)
        if fetched and isinstance(fetched[0], dict) and "seed_data" in fetched[0]:
            fetched = fetched * rows["n_rows"]
        return _prep(fetched)

    async def fake_gate(*args, **kwargs):
        return False, type("GateStatus", (), {"blocker_anomaly_types": []})()

    monkeypatch.setenv("SHOP_INVOKE_ANON_RPM", "0")
    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(gateway, "should_block_external_referral_runtime", fake_gate)
    monkeypatch.setattr(
        gateway, "_make_external_redirect_url",
        AsyncMock(return_value="https://example.com/r?token=x"))

    asked = []

    async def counting(offer):
        asked.append(offer)
        return cp.PreflightVerdict(outcome=cp.OK, reason=cp.R_OK, would_block=False,
                                   mode=cp.mode())

    monkeypatch.setattr(cp, "preflight_and_record", counting)
    return asked


def test_the_budget_is_one_per_request_not_one_per_seed_row(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """`_PreflightBudget()` was constructed inside `for row in seed_rows`, so it reset on every
    row: six rows under a cap of two ran six preflights, and 240 rows x 8 is 1,920 asks. One
    budget for the whole request is the only thing that bounds a resolve."""
    asked = _preflight_harness(monkeypatch, rows={"n_rows": 4, "variants_per_row": 1})
    monkeypatch.setenv("CHECKOUT_PREFLIGHT_MODE", "shadow")
    monkeypatch.setenv("CHECKOUT_PREFLIGHT_MAX_PER_REQUEST", "1")

    res = client.post(
        "/agent/shop/v1/invoke",
        json={"operation": "offers.resolve",
              "payload": {"product": {"product_id": "sig_test_mirror_1"}, "limit": 20,
                          "market": "US", "tool": "*", "commerce_surface": "agent_api"},
              "metadata": {"source": "creator-agent-ui"}},
    )
    assert res.status_code == 200
    # Each row carries a DISTINCT question, so the memo cannot account for the limit — only
    # the budget can. Without that, dropping `available()` at the call site still produced a
    # single ask and this test passed.
    assert len(asked) == 1, (
        f"cap of 1 across the whole request, but the preflight was asked {len(asked)} times — "
        "the budget is resetting per seed row, or is not consulted at all")


def test_one_row_asks_once_however_many_variants_it_has(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """`cart_variant_id` comes from snapshot.variants (a ROW property) while the gate sits
    inside `for v in matched_variants` — so every candidate asks the merchant the IDENTICAL
    question. Twelve variants burned the cap on eight duplicates and multiplied that row's
    contribution to the shadow denominator eightfold."""
    asked = _preflight_harness(monkeypatch, rows={"n_rows": 1, "variants_per_row": 6})
    monkeypatch.setenv("CHECKOUT_PREFLIGHT_MODE", "shadow")
    monkeypatch.setenv("CHECKOUT_PREFLIGHT_MAX_PER_REQUEST", "50")

    res = client.post(
        "/agent/shop/v1/invoke",
        json={"operation": "offers.resolve",
              "payload": {"product": {"product_id": "sig_test_mirror_1"}, "limit": 20,
                          "market": "US", "tool": "*", "commerce_surface": "agent_api"},
              "metadata": {"source": "creator-agent-ui"}},
    )
    assert res.status_code == 200
    assert len(asked) <= 1, (
        f"one distinct question, asked {len(asked)} times — the verdict is not memoised")


def test_a_refused_cart_prefill_degrades_to_a_referral_rather_than_deleting_the_offer(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """The merchant saying this VARIANT is gone is evidence about the cart prefill, not about
    the product page. Deleting the offer would hide a still-reachable PDP and silently shrink
    results — the gate-that-deletes-supply shape. It ships as an honest referral instead."""
    import routes.agent_shop_gateway as gateway
    from services import checkout_preflight as cp

    _preflight_harness(monkeypatch, rows={"n_rows": 1, "variants_per_row": 1})

    async def refusing(offer):
        return cp.PreflightVerdict(outcome=cp.BLOCK, reason=cp.R_GONE, would_block=True,
                                   mode=cp.mode())

    monkeypatch.setattr(cp, "preflight_and_record", refusing)
    monkeypatch.setenv("CHECKOUT_PREFLIGHT_MODE", "enforce")

    res = client.post(
        "/agent/shop/v1/invoke",
        json={"operation": "offers.resolve",
              "payload": {"product": {"product_id": "sig_test_mirror_1"}, "limit": 20,
                          "market": "US", "tool": "*", "commerce_surface": "agent_api"},
              "metadata": {"source": "creator-agent-ui"}},
    )
    assert res.status_code == 200
    offers = [o for o in (res.json().get("offers") or [])
              if str(o.get("offer_id") or "").startswith("of:external_seed:")]
    assert offers, "a refused cart prefill must not delete the offer"
    assert all(o.get("cart_prefilled") is False for o in offers), (
        "the refused offer must ship as a referral, not a cart")


def test_the_resolve_emits_its_preflight_coverage(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, caplog
) -> None:
    """The CALL, not the emitter.

    `_emit_preflight_coverage` has its own unit test, and that test passes with the call site
    deleted — the third time in this PR that a helper was covered while nothing pinned that it
    is invoked. The counters are useless unless the request actually reads them, so this drives
    the real loop and asserts the line appears.
    """
    import logging

    asked = _preflight_harness(monkeypatch, rows={"n_rows": 2, "variants_per_row": 3})
    monkeypatch.setenv("CHECKOUT_PREFLIGHT_MODE", "shadow")
    monkeypatch.setenv("CHECKOUT_PREFLIGHT_MAX_PER_REQUEST", "50")

    with caplog.at_level(logging.INFO):
        res = client.post(
            "/agent/shop/v1/invoke",
            json={"operation": "offers.resolve",
                  "payload": {"product": {"product_id": "sig_test_mirror_1"}, "limit": 20,
                              "market": "US", "tool": "*", "commerce_surface": "agent_api"},
                  "metadata": {"source": "creator-agent-ui"}},
        )
    assert res.status_code == 200
    assert asked, "the harness must have produced at least one ask"
    rec = next((r for r in caplog.records
                if getattr(r, "event", None) == "offers.resolve.summary"), None)
    assert rec is not None, "the summary record is the carrier for coverage"
    assert getattr(rec, "preflight_gated", 0) > 0, (
        "the request ended without reading its own counters — the coverage denominator does "
        "not exist")
    assert hasattr(rec, "preflight_answered_fraction")
    assert getattr(rec, "preflight_mode") == "shadow"


def _summary_record(caplog):
    return next((r for r in caplog.records
                 if getattr(r, "event", None) == "offers.resolve.summary"), None)


def _resolve(client):
    return client.post(
        "/agent/shop/v1/invoke",
        json={"operation": "offers.resolve",
              "payload": {"product": {"product_id": "sig_test_mirror_1"}, "limit": 20,
                          "market": "US", "tool": "*", "commerce_surface": "agent_api"},
              "metadata": {"source": "creator-agent-ui"}},
    )


def test_a_referral_only_request_attaches_no_coverage(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, caplog
) -> None:
    """The POPULATION pin. `cart_prefilled` must be counted inside `if _cart_vid:`; hoisting it
    out made every referral-only resolve (the majority, blind by design) report
    answered_fraction=0.000 -- the round-1 defect -- and passed 140/140 because no test ever
    built referral-only rows. `_preflight_harness(stamped=False)` existed for this and was
    never used."""
    import logging

    asked = _preflight_harness(monkeypatch, rows={"n_rows": 3, "variants_per_row": 4}, stamped=False)
    monkeypatch.setenv("CHECKOUT_PREFLIGHT_MODE", "shadow")
    with caplog.at_level(logging.INFO):
        assert _resolve(client).status_code == 200
    assert asked == [], "a referral-only row must never be asked about"
    rec = _summary_record(caplog)
    assert rec is not None
    assert not any(k.startswith("preflight_") for k in vars(rec)), (
        "the gate applied to nothing on this request; a coverage field here is a 0.000 that "
        "someone will read as 'the gate covers nothing'")
    assert " preflight " not in rec.getMessage(), (
        "the preflight half of the message must be absent for the same reason the fields are")
    # #2151: the HAND-OVER half is present, and deliberately so. It is the answer to "why did
    # the gate apply to nothing", and suppressing it on exactly the requests where everything
    # was refused would hide the only population worth reading. It carries no preflight_ field
    # and no fraction anyone can mistake for gate coverage.
    # One offer per seller listing: 3 rows of 4 variants are 3 hand-overs (were 12, one per shade).
    assert "handover considered=3" in rec.getMessage()
    assert "resolved=0" in rec.getMessage()


def test_a_mixed_request_counts_only_gated_rows_in_the_denominator(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, caplog
) -> None:
    """candidates counts every seed offer; `gated` only the ones the gate applies to."""
    import logging

    asked = _preflight_harness(monkeypatch, rows={"n_rows": 4, "variants_per_row": 3},
                               stamped_indices={0, 2})
    monkeypatch.setenv("CHECKOUT_PREFLIGHT_MODE", "shadow")
    monkeypatch.setenv("CHECKOUT_PREFLIGHT_MAX_PER_REQUEST", "50")
    with caplog.at_level(logging.INFO):
        assert _resolve(client).status_code == 200
    rec = _summary_record(caplog)
    assert rec is not None and asked
    # One offer per seller listing: 4 rows are 4 candidates, the 2 stamped rows are gated and
    # build a cart each (were 12 / 6 / 6, one per shade).
    assert rec.preflight_candidates == 4
    assert rec.preflight_gated == 2
    assert rec.preflight_carts_built == 2
    assert rec.preflight_candidates > rec.preflight_gated
    assert rec.preflight_answered_fraction == 1.0
    # and the values are in the MESSAGE, not only in `extra`, which no formatter here renders
    msg = rec.getMessage()
    assert "gated=2" in msg and "carts_built=2" in msg
    assert "answered_fraction=1.000" in msg and "mode=shadow" in msg


def test_no_coverage_line_when_the_preflight_is_off(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, caplog
) -> None:
    """Off must not put a line in every resolve."""
    import logging

    _preflight_harness(monkeypatch, rows={"n_rows": 1, "variants_per_row": 2})
    monkeypatch.delenv("CHECKOUT_PREFLIGHT_MODE", raising=False)

    with caplog.at_level(logging.INFO):
        res = client.post(
            "/agent/shop/v1/invoke",
            json={"operation": "offers.resolve",
                  "payload": {"product": {"product_id": "sig_test_mirror_1"}, "limit": 20,
                              "market": "US", "tool": "*", "commerce_surface": "agent_api"},
                  "metadata": {"source": "creator-agent-ui"}},
        )
    assert res.status_code == 200
    rec = next((r for r in caplog.records
                if getattr(r, "event", None) == "offers.resolve.summary"), None)
    assert rec is None or not hasattr(rec, "preflight_answered_fraction"), (
        "off must not attach coverage fields")


# ---------------------------------------------------------------------------
# MERCHANT PURCHASABILITY at the mint (offers.resolve)
#
# A `cart_permalink` /r link hands the buyer a PREFILLED CART, and the warm-handoff lane skips
# the gateway's gate for a cart join — so the cart was served even for a merchant whose
# purchasability fact is `browse_only`. Under MERCHANT_PURCHASABILITY_ENFORCE the mint now asks
# the fact first and, on a decline, mints the PDP referral instead. Every test below drives the
# real route with the real `_make_external_redirect_url`, and reads the answer off the offer and
# the signed token the route actually emitted — never off a hand-built offer.
# ---------------------------------------------------------------------------


def _purchasability_fake(monkeypatch: pytest.MonkeyPatch, *, purchasable: bool) -> list:
    """Replace ONLY the fact read (`human_handoff_allowed`) with a recording answer. The gate, the
    route and the mint around it are the real ones."""
    import db.merchant_purchasability as mp

    calls: list = []

    async def fake_human_handoff_allowed(domain, market):
        calls.append((domain, market))
        return purchasable

    monkeypatch.setattr(mp, "human_handoff_allowed", fake_human_handoff_allowed)
    return calls


def _resolve_seed_offers(
    monkeypatch: pytest.MonkeyPatch,
    client: TestClient,
    *,
    rows: list,
    market=None,
) -> list:
    import routes.agent_shop_gateway as gateway

    async def fake_fetch_all(query: str, values=None):
        if "FROM external_product_seeds" in str(query):
            return rows
        return []

    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(gateway, "get_allowed_domains_for_market",
                        AsyncMock(return_value=["brand.com"]))
    payload = {"product": {"sku_id": "SKU-1"}, "limit": 10, "tool": "*"}
    if market is not None:
        payload["market"] = market
    res = client.post(
        "/agent/shop/v1/invoke",
        json={"operation": "offers.resolve", "payload": payload,
              "metadata": {"source": "creator-agent-ui"}},
    )
    assert res.status_code == 200, res.text
    offers = [o for o in (res.json().get("offers") or [])
              if o.get("purchase_route") == "affiliate_outbound"]
    assert offers, "the external offer must be returned for this to prove anything"
    return offers


def _assert_referral_only(offer: dict) -> None:
    spec = offer["execution_spec"]
    assert spec["cart_url"] is None, spec
    assert spec["variant_id"] is None, spec
    assert spec["tracking"]["join_mode"] == "referral_only", spec
    assert "/cart/" not in _dest_of(offer), "the signed /r destination must be the PDP"
    assert _ctx_of(offer)["join_mode"] == "referral_only"
    assert _ctx_of(offer)["purchasability_tier"] == "browse_only"


def _assert_cart(offer: dict) -> None:
    assert offer["cart_prefilled"] is True
    assert offer["execution_spec"]["cart_url"], offer["execution_spec"]
    assert "/cart/" in _dest_of(offer)
    assert _ctx_of(offer)["join_mode"] == "cart_permalink"
    assert "purchasability_tier" not in _ctx_of(offer), (
        "an undeclined token must be byte-identical to a pre-gate one")
    assert "stock_declined" not in _ctx_of(offer), (
        "an undeclined token must be byte-identical to a pre-gate one")


def test_a_browse_only_merchant_is_minted_a_referral_not_a_prefilled_cart(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, warm_lane
) -> None:
    """The defect, end to end, in PROD POSTURE: enforcement armed and the warm lane allowlisting
    this very host. Before the gate this offer was `cart_prefilled: true` with a /cart/ dest.

    `cart_prefilled` must be `False`, not `None`: `None` is what the warm-eligible PDP population
    gets, because the click lane could still build a cart. The decline is signed into the token
    and the lane knocks it out, so here `False` is provable."""
    monkeypatch.setenv("MERCHANT_PURCHASABILITY_ENFORCE", "1")
    calls = _purchasability_fake(monkeypatch, purchasable=False)

    offer = _resolve_seed_offers(
        monkeypatch, client, rows=[_seed_row_for_exec_spec(evidence=True)], market="US")[0]

    assert calls == [("brand.com", "US")], "keyed on the cart's host x the REQUEST market"
    _assert_referral_only(offer)
    assert offer["cart_prefilled"] is False
    assert offer["execution_spec"]["rail"] == "referral"
    assert offer["execution_spec"]["pdp_url"], "a decline removes the cart, never the product page"
    assert offer["affiliate_url"], "and never the offer"


def test_the_declined_link_really_does_land_on_the_pdp_when_followed(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, warm_lane
) -> None:
    """Follow the minted link through the real `GET /r`. Without the knockout the warm lane
    upgrades this cold PDP into the prefilled cart the mint just refused — the decline would
    last exactly until the click."""
    import routes.outbound_links as outbound_routes
    import services.outbound_warm_handoff as warm

    monkeypatch.setenv("MERCHANT_PURCHASABILITY_ENFORCE", "1")
    _purchasability_fake(monkeypatch, purchasable=False)
    offer = _resolve_seed_offers(
        monkeypatch, client, rows=[_seed_row_for_exec_spec(evidence=True)], market="US")[0]

    eligible, reason = warm.evaluate_warm_eligibility(
        dest=_dest_of(offer), user_agent=_WARM_HUMAN_UA, token=_token_of(offer),
        ctx=_ctx_of(offer), settings=warm_lane,
    )
    assert (eligible, reason) == (False, "purchase_declined")

    asked: list = []

    async def _fake_resolve(**kwargs):
        asked.append(kwargs)
        return {"continue_url": "https://brand.myshopify.com/cart/c/abc123?key=k", "cart_id": "c_1"}

    async def _fake_log(**kwargs):
        return None

    warm.memo_clear()
    monkeypatch.setattr(outbound_routes, "resolve_warm_handoff", _fake_resolve)
    monkeypatch.setattr(outbound_routes, "log_outbound_click", _fake_log)
    try:
        res = client.get("/r", params={"token": _token_of(offer)},
                         headers={"user-agent": _WARM_HUMAN_UA}, follow_redirects=False)
    finally:
        warm.memo_clear()
    assert res.status_code == 302, res.text
    assert res.headers["location"] == _dest_of(offer)
    assert "/cart/" not in res.headers["location"]
    assert asked == [], "the warm lane must not even ask the gateway for a declined merchant"


def test_a_purchasable_merchant_keeps_its_prefilled_cart(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    monkeypatch.setenv("MERCHANT_PURCHASABILITY_ENFORCE", "1")
    calls = _purchasability_fake(monkeypatch, purchasable=True)
    offer = _resolve_seed_offers(
        monkeypatch, client, rows=[_seed_row_for_exec_spec(evidence=True)], market="us")[0]
    assert calls == [("brand.com", "US")]
    _assert_cart(offer)
    assert offer["execution_spec"]["rail"] == "shopify_cart"


def test_the_dial_off_mints_exactly_what_it_minted_before(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """MERCHANT_PURCHASABILITY_ENFORCE unset: the ops route says `enforced: false` and its
    consumers keep their previous behaviour. So does the mint — and it asks nothing."""
    monkeypatch.delenv("MERCHANT_PURCHASABILITY_ENFORCE", raising=False)
    calls = _purchasability_fake(monkeypatch, purchasable=False)
    offer = _resolve_seed_offers(
        monkeypatch, client, rows=[_seed_row_for_exec_spec(evidence=True)], market="US")[0]
    assert calls == []
    _assert_cart(offer)


@pytest.mark.parametrize("market", [None, "", "  "])
def test_no_usable_market_is_no_fact_and_declines_without_asking(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, market
) -> None:
    """The ops route's `reason: market_unknown`, `tier: browse_only`. The seed row is LISTED in
    US and is served under `used_market` "US" — neither is the buyer's market, and gating on
    either would answer a non-US buyer with the US fact."""
    monkeypatch.setenv("MERCHANT_PURCHASABILITY_ENFORCE", "1")
    calls = _purchasability_fake(monkeypatch, purchasable=True)
    offer = _resolve_seed_offers(
        monkeypatch, client, rows=[_seed_row_for_exec_spec(evidence=True)], market=market)[0]
    assert calls == [], "no market is answered without a database read"
    _assert_referral_only(offer)
    assert offer["cart_prefilled"] is False


def test_a_referral_only_offer_never_asks_the_fact(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """No storefront evidence -> no cart would be built -> nothing to gate. The majority of
    seeds; they must not cost a query each."""
    monkeypatch.setenv("MERCHANT_PURCHASABILITY_ENFORCE", "1")
    calls = _purchasability_fake(monkeypatch, purchasable=False)
    offer = _resolve_seed_offers(
        monkeypatch, client, rows=[_seed_row_for_exec_spec(evidence=False)], market="US")[0]
    assert calls == []
    assert offer["execution_spec"]["cart_url"] is None
    assert "purchasability_tier" not in _ctx_of(offer), "only a DECLINE is signed"


def test_one_request_asks_once_per_merchant(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    monkeypatch.setenv("MERCHANT_PURCHASABILITY_ENFORCE", "1")
    calls = _purchasability_fake(monkeypatch, purchasable=False)
    second = _seed_row_for_exec_spec(evidence=True)
    second.update({"id": "eps_spec_2", "external_product_id": "ext_spec_2",
                   "destination_url": "https://brand.com/products/toner",
                   "canonical_url": "https://brand.com/products/toner"})
    offers = _resolve_seed_offers(
        monkeypatch, client, rows=[_seed_row_for_exec_spec(evidence=True), second], market="US")
    assert len(offers) == 2
    assert calls == [("brand.com", "US")]
    for offer in offers:
        _assert_referral_only(offer)


@pytest.fixture
async def purchasability_table():
    """The REAL fact table, built the way production does (the schema guard's own DDL), empty,
    with enforcement armed and the buyer vantage at its default. Dropped afterwards."""
    import os

    from db.database import database
    from db.schema_guard import ensure_required_schema_light

    was_connected = database.is_connected
    if not was_connected:
        await database.connect()
    saved = {k: os.environ.get(k) for k in ("MERCHANT_PURCHASABILITY_ENFORCE",
                                            "MERCHANT_PURCHASABILITY_BUYER_VANTAGE")}
    try:
        await database.execute("DROP TABLE IF EXISTS merchant_purchasability")
        await ensure_required_schema_light()
        os.environ["MERCHANT_PURCHASABILITY_ENFORCE"] = "1"
        os.environ.pop("MERCHANT_PURCHASABILITY_BUYER_VANTAGE", None)
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        await database.execute("DROP TABLE IF EXISTS merchant_purchasability")
        await ensure_required_schema_light()
        if not was_connected and database.is_connected:
            await database.disconnect()


def _fact(verdict, card):
    from services.shopify_cart_link_preflight import PreflightResult, Verdict

    return PreflightResult(host="x", verdict=Verdict(verdict), market="US", variant_id="1",
                           card_available=card)


async def test_the_gate_answers_what_the_ops_route_answers_for_the_same_fact(purchasability_table) -> None:
    """ONE contract: for every (merchant, market) the mint allows a cart exactly when
    `GET /ops/merchant-purchasability` would say `human_handoff_tier: purchase` under
    enforcement — the HUMAN cart's field, not the Reap rail's `tier`. Real fact table, real
    `record_check` writes, the ops handler called directly.

    THE TWO FIELDS PART ON NO_CARD_PAYMENT (the owner, 2026-10-09): a checkout read with no on-site
    card line refuses the headless card rail and KEEPS the human cart. Pinned here as the one
    case where `tier` and `human_handoff_tier` disagree, in that direction and no other."""
    import db.merchant_purchasability as mp
    from routes.agent_shop_gateway import _CartPurchasabilityGate
    from routes.merchant_purchasability_ops import merchant_purchasability as ops_read

    await mp.record_check("good.com", "US", _fact("ELIGIBLE", True))
    await mp.record_check("nocard.com", "US", _fact("ELIGIBLE", None))
    await mp.record_check("paypal-only.com", "US", _fact("NO_CARD_PAYMENT", False))
    await mp.record_check("drift.com", "US", _fact("PRICE_DRIFT", True))
    await mp.record_check("login.com", "US", _fact("LOGIN_REQUIRED", None))
    await mp.record_check("password.com", "US", _fact("PASSWORD_PAGE", None))
    await mp.record_check("closed.com", "US", _fact("NOT_ACCEPTING_ORDERS", None))
    await mp.record_check("gone.com", "US", _fact("VARIANT_GONE", None))
    await mp.record_check("blocked.com", "US", _fact("BLOCKED_UNKNOWN", None))
    await mp.record_check("proxyonly.com", "US", _fact("ELIGIBLE", True), vantage="proxy")

    cases = [
        ("https://good.com/cart/1:1", "good.com", "US"),
        ("https://www.good.com/cart/1:1", "good.com", "US"),
        ("https://good.com/cart/1:1", "good.com", "SG"),
        ("https://good.com/cart/1:1", "good.com", None),
        ("https://nocard.com/cart/1:1", "nocard.com", "US"),
        ("https://paypal-only.com/cart/1:1", "paypal-only.com", "US"),
        ("https://drift.com/cart/1:1", "drift.com", "US"),
        ("https://login.com/cart/1:1", "login.com", "US"),
        ("https://password.com/cart/1:1", "password.com", "US"),
        ("https://closed.com/cart/1:1", "closed.com", "US"),
        ("https://gone.com/cart/1:1", "gone.com", "US"),
        ("https://blocked.com/cart/1:1", "blocked.com", "US"),
        ("https://proxyonly.com/cart/1:1", "proxyonly.com", "US"),
        ("https://never-checked.com/cart/1:1", "never-checked.com", "US"),
    ]
    seen = {}
    for cart, domain, market in cases:
        route = await ops_read(domain=domain, market=market, _principal={})
        assert route.enforced is True
        allowed = await _CartPurchasabilityGate(market).allows_cart(cart)
        assert allowed is (route.human_handoff_tier == "purchase"), (cart, market, route.human_handoff_tier)
        seen[(domain, market)] = (route.tier, route.human_handoff_tier, allowed)
    assert seen[("good.com", "US")] == ("purchase", "purchase", True)
    assert seen[("paypal-only.com", "US")] == ("browse_only", "purchase", True), (
        "NO_CARD_PAYMENT: the rail refuses, the human keeps the cart")
    assert seen[("nocard.com", "US")] == ("browse_only", "purchase", True), (
        "ELIGIBLE with an unread card line: a checkout with our line on it")
    assert seen[("drift.com", "US")] == ("browse_only", "purchase", True)
    for domain in ("login.com", "password.com", "closed.com", "gone.com", "blocked.com",
                   "proxyonly.com", "never-checked.com"):
        assert seen[(domain, "US")] == ("browse_only", "browse_only", False), domain
    assert seen[("good.com", None)] == ("browse_only", "browse_only", False)
    assert seen[("good.com", "SG")] == ("browse_only", "browse_only", False)
    assert not any(t == "purchase" and h == "browse_only" for t, h, _a in seen.values()), (
        "the human tier is never STRICTER than the rail's")


async def test_a_no_card_payment_merchant_keeps_its_cart_and_a_login_wall_loses_it(
    purchasability_table, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Through the real route, on real fact rows. The NO_CARD_PAYMENT offer's token must be
    byte-identical to an ungated one (no `purchasability_tier` key); the LOGIN_REQUIRED offer
    is the referral the first cut would have given both."""
    import db.merchant_purchasability as mp

    await mp.record_check("brand.com", "US", _fact("NO_CARD_PAYMENT", False))
    offer = _resolve_seed_offers(
        monkeypatch, client, rows=[_seed_row_for_exec_spec(evidence=True)], market="US")[0]
    _assert_cart(offer)
    assert offer["execution_spec"]["rail"] == "shopify_cart"

    await mp.record_check("brand.com", "US", _fact("LOGIN_REQUIRED", None))
    offer = _resolve_seed_offers(
        monkeypatch, client, rows=[_seed_row_for_exec_spec(evidence=True)], market="US")[0]
    _assert_referral_only(offer)
    assert offer["cart_prefilled"] is False


# ---------------------------------------------------------------------------
# THE OFFER'S OWN STOCK at the mint (offers.resolve)
#
# Prod 2026-10-14, get_offers(tangleangel_gb_6826386948176, market=GB): one offer,
# `in_stock: false`, beside `cart_prefilled: true`, rail `shopify_cart`, join_mode
# `cart_permalink`. The seed's fresh column said out_of_stock; the preflight is shadow-only and the
# purchasability gate asks about the merchant x market, so nothing on the mint path read the item's
# stock. The row below is that seed's shape: column + top-level variant out of stock (the nightly
# refresh's fresh read), and a single July `snapshot.variants` entry still "in_stock" carrying the
# stamped Shopify id the cart is built from.
# ---------------------------------------------------------------------------


def _sold_out_seed_row(*, column: str = "out_of_stock", variant: str = "out_of_stock") -> dict:
    row = _seed_row_for_exec_spec(evidence=True)
    row["availability"] = column
    row["seed_data"] = {
        **row["seed_data"],
        "availability": column,
        "variants": [{"variant_id": "32318", "title": "Serum", "price_amount": 19.0,
                      "availability": variant}],
    }
    return row


def test_an_offer_served_out_of_stock_is_not_handed_a_prefilled_cart(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, warm_lane
) -> None:
    """The defect, in prod posture: enforcement armed, the merchant purchasable in this market,
    the warm lane allowlisting this host. Before the fix: `in_stock: False` AND a /cart/ dest."""
    monkeypatch.setenv("MERCHANT_PURCHASABILITY_ENFORCE", "1")
    calls = _purchasability_fake(monkeypatch, purchasable=True)

    offer = _resolve_seed_offers(monkeypatch, client, rows=[_sold_out_seed_row()], market="US")[0]

    assert offer["in_stock"] is False, "the precondition: the offer itself says sold out"
    spec = offer["execution_spec"]
    assert spec["cart_url"] is None, spec
    assert spec["tracking"]["join_mode"] == "referral_only", spec
    assert "/cart/" not in _dest_of(offer), "the signed /r destination must be the PDP"
    assert _ctx_of(offer)["join_mode"] == "referral_only"
    assert _ctx_of(offer)["stock_declined"] == "out_of_stock"
    assert "purchasability_tier" not in _ctx_of(offer), "a stock decline is not a merchant fact"
    assert offer["cart_prefilled"] is False, "provable: the warm lane knocks the token out"
    assert spec["rail"] == "referral"
    assert spec["pdp_url"], "a decline removes the cart, never the product page"
    assert offer["affiliate_url"], "and never the offer"
    assert calls == [], "a cart that will not be built never asks the purchasability fact"


def test_the_out_of_stock_link_really_does_land_on_the_pdp_when_followed(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, warm_lane
) -> None:
    """Through the real `GET /r`. Without the knockout the warm lane would upgrade the cold PDP
    into the cart the mint just withheld."""
    import routes.outbound_links as outbound_routes
    import services.outbound_warm_handoff as warm

    offer = _resolve_seed_offers(monkeypatch, client, rows=[_sold_out_seed_row()], market="US")[0]

    eligible, reason = warm.evaluate_warm_eligibility(
        dest=_dest_of(offer), user_agent=_WARM_HUMAN_UA, token=_token_of(offer),
        ctx=_ctx_of(offer), settings=warm_lane,
    )
    assert (eligible, reason) == (False, "stock_declined")

    asked: list = []

    async def _fake_resolve(**kwargs):
        asked.append(kwargs)
        return {"continue_url": "https://brand.myshopify.com/cart/c/abc123?key=k", "cart_id": "c_1"}

    async def _fake_log(**kwargs):
        return None

    warm.memo_clear()
    monkeypatch.setattr(outbound_routes, "resolve_warm_handoff", _fake_resolve)
    monkeypatch.setattr(outbound_routes, "log_outbound_click", _fake_log)
    try:
        res = client.get("/r", params={"token": _token_of(offer)},
                         headers={"user-agent": _WARM_HUMAN_UA}, follow_redirects=False)
    finally:
        warm.memo_clear()
    assert res.status_code == 302, res.text
    assert res.headers["location"] == _dest_of(offer)
    assert "/cart/" not in res.headers["location"]
    assert asked == [], "the warm lane must not even ask the gateway for a sold-out offer"


def test_unknown_stock_keeps_its_cart(monkeypatch: pytest.MonkeyPatch, client: TestClient) -> None:
    """Only an explicit False declines. A column the stored variant contradicts makes the offer
    unknown, and unknown is servable everywhere in this repo — a decline here would delete carts
    on no evidence."""
    monkeypatch.delenv("MERCHANT_PURCHASABILITY_ENFORCE", raising=False)
    offer = _resolve_seed_offers(
        monkeypatch, client, rows=[_sold_out_seed_row(variant="in_stock")], market="US")[0]
    assert "in_stock" not in offer and offer.get("availability") == "unknown", offer
    _assert_cart(offer)


def test_an_in_stock_offer_keeps_its_cart_byte_identical(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    monkeypatch.delenv("MERCHANT_PURCHASABILITY_ENFORCE", raising=False)
    offer = _resolve_seed_offers(
        monkeypatch, client,
        rows=[_sold_out_seed_row(column="in_stock", variant="in_stock")], market="US")[0]
    assert offer["in_stock"] is True
    _assert_cart(offer)
    assert offer["execution_spec"]["rail"] == "shopify_cart"



# ---------------------------------------------------------------------------
# A SEED-WIDE ATTACHED VARIANT ID NAMES ONE VARIANT'S CART, NOT EVERY OFFER'S
#
# The attached-Shopify branch of `_external_seed_redirect_identity` shipped the operator-typed
# `attached_variant_id` as `cart_variant_id` for EVERY per-variant offer of the seed. Review of
# #2620 (2026-10-14): an in-stock $19 offer shipped `cart_prefilled: true` with a cart for the
# sold-out $29 sibling. A price belongs to the exact variant it was quoted for. These drive the
# real route and the real mint with no catalog_skus rows (the operator id is the only identity),
# and read each offer's own price and cart off the response.
# ---------------------------------------------------------------------------

_ATTACHED_B_VID = "43062643884185"


def _attached_two_variant_row(*, b_availability: str = "in_stock", attached: str = _ATTACHED_B_VID,
                              b_ids: dict = None) -> dict:
    row = _seed_row_for_exec_spec(evidence=False)
    row["attached_product_key"] = "prod::m_brand::shopify::serum"
    row["attached_variant_id"] = attached
    row["seed_data"] = {
        **row["seed_data"],
        "variants": [
            {"variant_id": "SKU-30ML", "title": "30ml", "price_amount": 19.0,
             "price_currency": "USD", "availability": "in_stock"},
            {"variant_id": "SKU-50ML", "title": "50ml", "price_amount": 29.0,
             "price_currency": "USD", "availability": b_availability,
             **(b_ids if b_ids is not None else {"shopify_variant_id": _ATTACHED_B_VID})},
        ],
    }
    return row


def _resolve_every_variant(monkeypatch: pytest.MonkeyPatch, client: TestClient, row: dict) -> dict:
    """Every stored variant's OWN offer, keyed by price. offers.resolve answers one offer per seller
    listing unless the caller names a variant (pivota-backend #2622), so each stored variant is
    named in turn (`product.sku_id`) and its offer read with the real mint."""
    by_price = {}
    for v in row["seed_data"]["variants"]:
        for o in _resolve_by_product(monkeypatch, client, row, sku_id=v["variant_id"]):
            by_price[float(o["price"])] = o
    assert set(by_price) == {19.0, 29.0}, f"one offer per stored variant: {sorted(by_price)}"
    return by_price


def _resolve_by_product(monkeypatch: pytest.MonkeyPatch, client: TestClient, row: dict,
                        sku_id: str = None) -> list:
    import routes.agent_shop_gateway as gateway

    async def fake_fetch_all(query: str, values=None):
        if "FROM external_product_seeds" in str(query):
            return [row]
        return []

    monkeypatch.delenv("MERCHANT_PURCHASABILITY_ENFORCE", raising=False)
    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(gateway, "get_allowed_domains_for_market",
                        AsyncMock(return_value=["brand.com"]))
    res = client.post(
        "/agent/shop/v1/invoke",
        json={"operation": "offers.resolve",
              "payload": {"product": {"product_id": "ext_spec", **({"sku_id": sku_id} if sku_id else {})},
                          "limit": 10, "market": "US", "tool": "*"},
              "metadata": {"source": "creator-agent-ui"}},
    )
    assert res.status_code == 200, res.text
    offers = [o for o in (res.json().get("offers") or [])
              if o.get("purchase_route") == "affiliate_outbound"]
    assert offers, "the external offer must be returned for this to prove anything"
    return offers


# The ONE offer a listing answers when no variant is named (#2622) is subject to the same rule: it
# stands for one stored variant, and carries the attached cart only when it IS the attached one.


def test_the_listing_offer_is_the_attached_variant_with_its_own_cart_while_in_stock(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    [offer] = _resolve_by_product(monkeypatch, client, _attached_two_variant_row())
    assert float(offer["price"]) == 29.0
    assert f"/cart/{_ATTACHED_B_VID}:1" in offer["execution_spec"]["cart_url"]
    assert offer["variant_count"] == 2


def test_a_sold_out_attached_variant_does_not_make_the_listing_sold_out_or_lend_its_cart(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    [offer] = _resolve_by_product(monkeypatch, client, _attached_two_variant_row(b_availability="out_of_stock"))
    assert float(offer["price"]) == 19.0, "the listing stands for its in-stock variant"
    assert offer["in_stock"] is True
    assert offer["execution_spec"]["cart_url"] is None, "the $19 variant is not the attached one"
    assert _ATTACHED_B_VID not in _dest_of(offer)


def test_a_gid_attachment_still_picks_the_attached_variant_for_the_listing(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    [offer] = _resolve_by_product(monkeypatch, client, _attached_two_variant_row(
        attached=f"gid://shopify/ProductVariant/{_ATTACHED_B_VID}"))
    assert float(offer["price"]) == 29.0
    assert f"/cart/{_ATTACHED_B_VID}:1" in offer["execution_spec"]["cart_url"]


def test_an_attached_id_two_stored_variants_answer_to_picks_neither_for_the_listing(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """Two entries claim the attached id (#2624's duplicate rule): the attachment names neither, so
    the listing stands for its first in-stock variant, not for whichever claimant comes first."""
    row = _attached_two_variant_row()
    a, b = row["seed_data"]["variants"]
    a["shopify_variant_id"] = _ATTACHED_B_VID
    first = {"variant_id": "SKU-15ML", "title": "15ml", "price_amount": 15.0,
             "price_currency": "USD", "availability": "in_stock"}
    row["seed_data"]["variants"] = [first, a, b]
    [offer] = _resolve_by_product(monkeypatch, client, row)
    assert float(offer["price"]) == 15.0
    assert offer["execution_spec"]["cart_url"] is None, offer["execution_spec"]


def test_an_attached_id_no_stored_variant_answers_to_gives_the_listing_no_cart(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    [offer] = _resolve_by_product(monkeypatch, client, _attached_two_variant_row(b_ids={}))
    assert offer["execution_spec"]["cart_url"] is None, offer["execution_spec"]


def test_a_sibling_offer_is_not_handed_the_attached_variants_cart(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """The review's probe: $19 offer A in stock, the attached $29 variant B sold out. Before the
    fix A shipped `cart_prefilled: true` with a cart for B."""
    offers = _resolve_every_variant(
        monkeypatch, client, _attached_two_variant_row(b_availability="out_of_stock"))
    a = offers[19.0]
    assert a["in_stock"] is True
    assert a["execution_spec"]["cart_url"] is None, a["execution_spec"]
    assert _ATTACHED_B_VID not in _dest_of(a), "A's link must not carry B's variant"
    assert "/cart/" not in _dest_of(a)
    assert a["execution_spec"]["tracking"]["join_mode"] == "referral_only"
    assert offers[29.0]["execution_spec"]["cart_url"] is None, "B is sold out (#2620)"


def test_the_attached_variant_keeps_its_own_cart_and_only_it(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    offers = _resolve_every_variant(monkeypatch, client, _attached_two_variant_row())
    b = offers[29.0]
    assert b["cart_prefilled"] is True
    assert f"/cart/{_ATTACHED_B_VID}:1" in b["execution_spec"]["cart_url"]
    assert b["execution_spec"]["variant_id"] == _ATTACHED_B_VID
    a = offers[19.0]
    assert a["execution_spec"]["cart_url"] is None, "the $19 offer is not the attached variant"


def test_a_gid_attached_id_still_finds_its_variant(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """Compared canonically: a gid attachment and the variant's bare numeric id are one variant."""
    offers = _resolve_every_variant(monkeypatch, client, _attached_two_variant_row(
        attached=f"gid://shopify/ProductVariant/{_ATTACHED_B_VID}"))
    assert f"/cart/{_ATTACHED_B_VID}:1" in offers[29.0]["execution_spec"]["cart_url"]
    assert offers[19.0]["execution_spec"]["cart_url"] is None


def test_an_attached_id_no_stored_variant_answers_to_names_no_offer(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """Two variants, and neither carries the attached id: we cannot say which one the operator
    meant, so neither offer is handed a cart built from it."""
    offers = _resolve_every_variant(monkeypatch, client, _attached_two_variant_row(b_ids={}))
    for offer in offers.values():
        assert offer["execution_spec"]["cart_url"] is None, offer["execution_spec"]


def test_a_single_variant_seed_keeps_the_operator_cart(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """Nothing to choose between: the pre-existing behaviour, byte for byte."""
    import routes.agent_shop_gateway as gateway

    row = _attached_two_variant_row()
    row["seed_data"]["variants"] = row["seed_data"]["variants"][:1]
    async def fake_fetch_all(query: str, values=None):
        if "FROM external_product_seeds" in str(query):
            return [row]
        return []

    monkeypatch.delenv("MERCHANT_PURCHASABILITY_ENFORCE", raising=False)
    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(gateway, "get_allowed_domains_for_market",
                        AsyncMock(return_value=["brand.com"]))
    res = client.post(
        "/agent/shop/v1/invoke",
        json={"operation": "offers.resolve",
              "payload": {"product": {"product_id": "ext_spec"}, "limit": 10, "market": "US",
                          "tool": "*"},
              "metadata": {"source": "creator-agent-ui"}},
    )
    assert res.status_code == 200, res.text
    (offer,) = [o for o in res.json()["offers"] if o.get("purchase_route") == "affiliate_outbound"]
    assert f"/cart/{_ATTACHED_B_VID}:1" in offer["execution_spec"]["cart_url"]


# Review of #2623, round 1: the "nothing to choose" shortcuts were reachable with a choice.


def test_an_id_less_two_variant_seed_hands_its_one_offer_no_attached_cart(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """P1 probe. Neither stored variant has an id, so both offers dedupe to the first ($19) one,
    which used to look product-grain and took the $29 variant's cart."""
    row = _attached_two_variant_row(b_ids={})
    for v in row["seed_data"]["variants"]:
        v.pop("variant_id")
    (offer,) = _resolve_by_product(monkeypatch, client, row)
    assert float(offer["price"]) == 19.0
    assert offer["execution_spec"]["cart_url"] is None, offer["execution_spec"]
    assert "/cart/" not in _dest_of(offer)


def test_a_lone_variant_naming_another_merchant_id_takes_no_attached_cart(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """P2 probe. One stored variant whose own id is a DIFFERENT merchant-issued variant: there is
    a choice, and the entry has already made it."""
    row = _attached_two_variant_row()
    row["seed_data"]["variants"] = [{"variant_id": "43062643884100", "title": "30ml",
                                     "price_amount": 19.0, "price_currency": "USD",
                                     "availability": "in_stock"}]
    (offer,) = _resolve_by_product(monkeypatch, client, row)
    assert offer["execution_spec"]["cart_url"] is None, offer["execution_spec"]


def test_two_entries_sharing_one_id_do_not_lend_each_other_a_cart(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """P4 probe. Both entries are `sku: X`; only the second carries the attached id.

    Named by the shared id, the offers dedupe to the first ($19) entry, which must not take the
    second's cart. Unnamed, the listing's one offer (#2622) stands for the only entry that answers
    to the attached id, the $29 one, with exactly its own cart."""
    row = _attached_two_variant_row()
    a, b = row["seed_data"]["variants"]
    for v in (a, b):
        v.pop("variant_id")
        v["sku"] = "X"
    (named,) = _resolve_by_product(monkeypatch, client, row, sku_id="X")
    assert float(named["price"]) == 19.0
    assert named["execution_spec"]["cart_url"] is None, named["execution_spec"]
    (listing,) = _resolve_by_product(monkeypatch, client, row)
    assert float(listing["price"]) == 29.0
    assert f"/cart/{_ATTACHED_B_VID}:1" in listing["execution_spec"]["cart_url"]


def test_an_explicit_other_gid_on_an_empty_seed_takes_no_attached_cart() -> None:
    """P2 probe, product-grain caller: no stored variants, and the offer names a different
    variant as a Shopify gid, which is unambiguously a variant claim."""
    import routes.agent_shop_gateway as gateway

    kw = dict(product_key="prod::m_brand::shopify::serum", product_id="serum")
    assert gateway._attached_variant_is_this_offer(
        {}, offer_variant_id="gid://shopify/ProductVariant/43062643884100",
        attached_variant_id=_ATTACHED_B_VID, **kw,
    ) is False
    assert gateway._attached_variant_is_this_offer(
        {}, offer_variant_id=f"gid://shopify/ProductVariant/{_ATTACHED_B_VID}",
        attached_variant_id=_ATTACHED_B_VID, **kw,
    ) is True, "the attached variant itself, in either spelling, still takes it"


def test_a_bare_number_offer_string_may_not_refuse_the_attached_cart() -> None:
    """The deliberate limit of the P2 fix. A product-grain caller's offer string comes from
    `_seed_offer_variant_id`, whose chain includes `sku`; a bare number there may be a barcode,
    which may match but never refuse (pinned by
    test_shopify_variant_identity::test_an_attached_shopify_seed_uses_catalog_identity_not_the_sku_chain).
    A stored entry's CLAIM keys still contradict — see the lone-variant probe above."""
    import routes.agent_shop_gateway as gateway

    assert gateway._attached_variant_is_this_offer(
        {}, offer_variant_id="43062643884100", attached_variant_id=_ATTACHED_B_VID,
        product_key="prod::m_brand::shopify::serum", product_id="serum",
    ) is True


def test_a_product_grain_offer_shared_by_two_entries_takes_no_attached_cart() -> None:
    """P4, product-grain path: two entries answer to the offer's id `X`, only the second carries
    the attached id. Which entry the offer is cannot be said, so it takes no cart."""
    import routes.agent_shop_gateway as gateway

    seed = {"variants": [{"sku": "X", "price_amount": 19.0},
                         {"sku": "X", "shopify_variant_id": _ATTACHED_B_VID, "price_amount": 29.0}]}
    assert gateway._attached_variant_is_this_offer(
        seed, offer_variant_id="X", attached_variant_id=_ATTACHED_B_VID,
        product_key="prod::m_brand::shopify::serum", product_id="serum",
    ) is False


def test_an_attached_id_finds_its_entry_through_the_jsonld_offer_id(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """The operator path reads stored entries through the SAME shared reader: an entry whose
    variant_id is the JSON-LD `@id` URL naming the attached variant is that variant."""
    row = _attached_two_variant_row(b_ids={})
    row["seed_data"]["variants"][1]["variant_id"] = (
        "/products/serum?variant=" + _ATTACHED_B_VID + "#offer")
    offers = _resolve_every_variant(monkeypatch, client, row)
    assert f"/cart/{_ATTACHED_B_VID}:1" in offers[29.0]["execution_spec"]["cart_url"]
    assert offers[19.0]["execution_spec"]["cart_url"] is None


def test_two_entries_naming_the_attached_variant_at_two_prices_take_no_cart(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """Review of #2627: the operator path's namer check is price-aware too. Both entries name B
    (one by its @id URL, one by shopify_variant_id) at $19 and $29: no cart for either."""
    row = _attached_two_variant_row()
    row["seed_data"]["variants"][0]["variant_id"] = (
        "/products/serum?variant=" + _ATTACHED_B_VID + "#offer")
    offers = _resolve_every_variant(monkeypatch, client, row)
    for offer in offers.values():
        assert offer["execution_spec"]["cart_url"] is None, offer["execution_spec"]



# ---------------------------------------------------------------- live-verification opt-in
# A seed gated ONLY for freshness (7-day content/link clocks) is dropped from offers.resolve, so a
# product search shows in stock got 0 offers (Laneige Lip Sleeping Mask, 2026-10-15; ~45% of active
# US seeds). A caller that re-reads offers live (the gateway's get_offers under enforce) may opt in
# and get them back flagged, with nothing the stale read says claimed.


def _resolve_gated(monkeypatch, client, row, reasons, *, opt_in, sku_id=None):
    import routes.agent_shop_gateway as gateway

    async def fake_fetch_all(query: str, values=None):
        if "FROM external_product_seeds" in str(query):
            return [row]
        return []

    async def fake_gate(*args, **kwargs):
        return False, type("GateStatus", (), {"blocker_anomaly_types": list(reasons)})()

    monkeypatch.delenv("MERCHANT_PURCHASABILITY_ENFORCE", raising=False)
    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(gateway, "should_block_external_referral_runtime", fake_gate)
    monkeypatch.setattr(gateway, "get_allowed_domains_for_market", AsyncMock(return_value=["brand.com"]))
    payload = {"product": {"product_id": "ext_spec", **({"sku_id": sku_id} if sku_id else {})},
               "limit": 10, "market": "US", "tool": "*"}
    if opt_in:
        payload["includeLiveVerificationOffers"] = True
    res = client.post("/agent/shop/v1/invoke", json={"operation": "offers.resolve", "payload": payload,
                                                     "metadata": {"source": "creator-agent-ui"}})
    assert res.status_code == 200, res.text
    body = res.json()
    return [o for o in (body.get("offers") or []) if o.get("purchase_route") == "affiliate_outbound"], body


def test_a_freshness_gated_seed_is_still_dropped_for_a_caller_that_does_not_opt_in(monkeypatch, client):
    offers, body = _resolve_gated(monkeypatch, client, _attached_two_variant_row(), ["stale_snapshot"], opt_in=False)
    assert offers == []
    assert "live_verification_returned" not in (body.get("metadata") or {})


@pytest.mark.parametrize("reasons", [["stale_snapshot"], ["destination_stale"], ["destination_never_verified"],
                                     ["destination_never_verified", "stale_snapshot"]])
def test_an_opted_in_caller_gets_the_freshness_gated_offer_flagged_with_nothing_claimed(monkeypatch, client, reasons):
    offers, body = _resolve_gated(monkeypatch, client, _attached_two_variant_row(), reasons, opt_in=True)
    [offer] = offers
    flag = offer["requires_live_verification"]
    assert flag["reasons"] == sorted(reasons)
    assert flag["price_stale"] is True
    assert flag["lookup_variant_id"] == _ATTACHED_B_VID, "the attached in-stock variant the listing stands for"
    assert offer["execution_spec"]["cart_url"] is None, "no cart: a cart claims buyable at this price now"
    assert offer["cart_prefilled"] is not True
    assert "in_stock" not in offer and offer["availability"] == "unknown"
    assert body["metadata"]["live_verification_returned"] == {"seeds": 1, "offers": 1}


@pytest.mark.parametrize("reasons", [["locale_market_mismatch"], ["price_currency_mismatch"], ["zero_variants"],
                                     ["stale_snapshot", "price_currency_mismatch"]])
def test_a_seed_gated_for_anything_but_freshness_is_dropped_even_when_opted_in(monkeypatch, client, reasons):
    offers, body = _resolve_gated(monkeypatch, client, _attached_two_variant_row(), reasons, opt_in=True)
    assert offers == []
    assert body["metadata"]["live_verification_returned"] == {"seeds": 0, "offers": 0}


def test_a_fresh_seed_is_unchanged_by_the_opt_in(monkeypatch, client):
    [offer], _ = _resolve_gated(monkeypatch, client, _attached_two_variant_row(), [], opt_in=True)
    assert "requires_live_verification" not in offer
    assert f"/cart/{_ATTACHED_B_VID}:1" in offer["execution_spec"]["cart_url"]


def test_a_named_entry_with_a_json_ld_offer_id_is_looked_up_by_its_variant():
    import routes.agent_shop_gateway as gateway

    assert gateway._live_lookup_variant_id({"variant_id": f"/products/x?variant={_ATTACHED_B_VID}#offer"}) == _ATTACHED_B_VID
    assert gateway._live_lookup_variant_id({"variant_id": "SKU-30ML"}) is None
    assert gateway._live_lookup_variant_id({}) is None
    # An entry naming TWO variants (variant_id one, shopify_variant_id another) names none.
    assert gateway._live_lookup_variant_id({"variant_id": "45253610242298", "shopify_variant_id": _ATTACHED_B_VID}) is None


def test_a_flagged_offers_link_is_never_warmed_into_the_cart_the_mint_withheld(monkeypatch, client, warm_lane):
    """Product grain (no sku_id): nothing else knocks the token out. Without its own signed key the
    click-time warm lane would build a cart for an offer the answer said needs a live check."""
    import services.outbound_warm_handoff as warm

    [offer], _ = _resolve_gated(monkeypatch, client, _attached_two_variant_row(), ["stale_snapshot"], opt_in=True)
    ctx = _ctx_of(offer)
    assert ctx["live_verification_required"] == "freshness"
    eligible, reason = warm.evaluate_warm_eligibility(
        dest=_dest_of(offer), user_agent=_WARM_HUMAN_UA, token=_token_of(offer), ctx=ctx, settings=warm_lane,
    )
    assert (eligible, reason) == (False, "live_verification_required")
    assert offer["cart_prefilled"] is False, "provable: the warm lane knocks the token out"


def test_a_fresh_offers_token_carries_no_live_verification_key(monkeypatch, client):
    [offer], _ = _resolve_gated(monkeypatch, client, _attached_two_variant_row(), [], opt_in=True)
    assert "live_verification_required" not in _ctx_of(offer)


# Review of #2629: yield, stale variant options, barcode-safe lookup id, no preflight for flagged.


def _resolve_two(monkeypatch, client, rows_and_reasons, *, limit, opt_in=True):
    import routes.agent_shop_gateway as gateway

    rows = [r for r, _ in rows_and_reasons]
    by_id = {r["id"]: reasons for r, reasons in rows_and_reasons}

    async def fake_fetch_all(query: str, values=None):
        if "FROM external_product_seeds" in str(query):
            return rows
        return []

    async def fake_gate(row, *args, **kwargs):
        return False, type("GateStatus", (), {"blocker_anomaly_types": list(by_id.get(row.get("id"), []))})()

    monkeypatch.delenv("MERCHANT_PURCHASABILITY_ENFORCE", raising=False)
    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(gateway, "should_block_external_referral_runtime", fake_gate)
    monkeypatch.setattr(gateway, "get_allowed_domains_for_market", AsyncMock(return_value=["brand.com", "other.com"]))
    payload = {"product": {"product_id": "ext_spec"}, "limit": limit, "market": "US", "tool": "*",
               **({"includeLiveVerificationOffers": True} if opt_in else {})}
    res = client.post("/agent/shop/v1/invoke", json={"operation": "offers.resolve", "payload": payload,
                                                     "metadata": {"source": "creator-agent-ui"}})
    assert res.status_code == 200, res.text
    return [o for o in (res.json().get("offers") or []) if o.get("purchase_route") == "affiliate_outbound"]


def _other_store_row():
    import copy

    row = copy.deepcopy(_seed_row_for_exec_spec(evidence=False))
    row.update({"id": "eps_other", "external_product_id": "ext_spec", "domain": "other.com",
                "destination_url": "https://other.com/products/serum", "canonical_url": "https://other.com/products/serum"})
    row["seed_data"] = {**row["seed_data"], "destination_url": "https://other.com/products/serum",
                        "canonical_url": "https://other.com/products/serum", "domain": "other.com"}
    return row


def test_a_flagged_offer_never_takes_a_fresh_offers_slot(monkeypatch, client):
    """Opting in must never cost the caller an offer it gets today: with limit=1, a stale seed ranked
    first by merit still yields to the fresh one (the flagged one may not be verifiable)."""
    stale = _seed_row_for_exec_spec(evidence=False)
    fresh = _other_store_row()
    today = _resolve_two(monkeypatch, client, [(stale, ["stale_snapshot"]), (fresh, [])], limit=1, opt_in=False)
    opted = _resolve_two(monkeypatch, client, [(stale, ["stale_snapshot"]), (fresh, [])], limit=1, opt_in=True)
    assert [o["source"]["seed_id"] for o in today] == ["eps_other"]
    assert [o["source"]["seed_id"] for o in opted] == ["eps_other"]
    both = _resolve_two(monkeypatch, client, [(stale, ["stale_snapshot"]), (fresh, [])], limit=2, opt_in=True)
    assert [bool(o.get("requires_live_verification")) for o in both] == [False, True], "flagged ones last"


def test_a_flagged_offers_variant_options_claim_no_stock_and_mark_prices_stale(monkeypatch, client):
    [offer], _ = _resolve_gated(monkeypatch, client, _attached_two_variant_row(), ["stale_snapshot"], opt_in=True)
    assert offer["variants"], "the fixture lists two options"
    for opt in offer["variants"]:
        assert "in_stock" not in opt, opt
        assert opt.get("price_stale") is True, opt
    fresh, _ = _resolve_gated(monkeypatch, client, _attached_two_variant_row(), [], opt_in=True)
    assert all("price_stale" not in opt for opt in fresh[0]["variants"])


def test_the_lookup_id_ignores_a_barcode_sku_and_reads_the_entry_url():
    import routes.agent_shop_gateway as gateway

    assert gateway._live_lookup_variant_id({"variant_id": _ATTACHED_B_VID, "sku": "8809598451234"}) == _ATTACHED_B_VID
    assert gateway._live_lookup_variant_id({"sku": "8809598451234"}) is None
    assert gateway._live_lookup_variant_id({"title": "50ml", "url": f"https://brand.com/products/serum?variant={_ATTACHED_B_VID}"}) == _ATTACHED_B_VID


def test_a_flagged_offer_is_never_preflighted(monkeypatch, client):
    from services import checkout_preflight as cp

    asked = []

    async def counting_preflight(offer):
        asked.append(offer)
        return cp.PreflightVerdict(outcome=cp.ALLOW, reason="ok", would_block=False, mode=cp.mode())

    monkeypatch.setattr(cp, "preflight_and_record", counting_preflight)
    monkeypatch.setenv("CHECKOUT_PREFLIGHT_MODE", "enforce")
    _resolve_gated(monkeypatch, client, _attached_two_variant_row(), ["stale_snapshot"], opt_in=True)
    assert asked == [], "a flagged offer has no cart to hand over, so it spends no preflight"
    _resolve_gated(monkeypatch, client, _attached_two_variant_row(), [], opt_in=True)
    assert len(asked) == 1, "the fresh offer's cart is still preflighted"


def test_host_diversity_never_lets_a_flagged_offer_take_a_second_fresh_offers_slot(monkeypatch, client):
    """Seeds [stale on other.com, two fresh on brand.com] at limit=2: the one-per-host head used to pick
    the flagged other.com offer over the second fresh brand.com one (review round 2 of #2629)."""
    import copy

    stale = _other_store_row()
    a1 = copy.deepcopy(_seed_row_for_exec_spec(evidence=False))
    a2 = copy.deepcopy(a1)
    a2["id"] = "eps_spec_2"
    a2["destination_url"] = a2["canonical_url"] = "https://brand.com/products/serum-2"
    a2["seed_data"] = {**a2["seed_data"], "destination_url": "https://brand.com/products/serum-2",
                       "canonical_url": "https://brand.com/products/serum-2"}
    rows = [(stale, ["stale_snapshot"]), (a1, []), (a2, [])]
    today = _resolve_two(monkeypatch, client, rows, limit=2, opt_in=False)
    opted = _resolve_two(monkeypatch, client, rows, limit=2, opt_in=True)
    assert sorted(o["source"]["seed_id"] for o in today) == ["eps_spec", "eps_spec_2"]
    assert sorted(o["source"]["seed_id"] for o in opted) == ["eps_spec", "eps_spec_2"]
    roomy = _resolve_two(monkeypatch, client, rows, limit=3, opt_in=True)
    assert [bool(o.get("requires_live_verification")) for o in roomy] == [False, False, True]


# ---------------------------------------------------------------------------
# FACT-DRIVEN WARM ELIGIBILITY at the mint (OUTBOUND_WARM_HANDOFF_FACT_ELIGIBLE)
#
# A cold seed link (no cart) whose store holds a fresh human-handoff fact is signed
# `warm_fact: human_handoff`, so the click lane may upgrade it although the brand is not on the
# hand allowlist; `cart_prefilled` then answers null (unknown) instead of a `false` the lane
# would contradict. Real route, real mint, real claim; only the fact read is faked.
# ---------------------------------------------------------------------------


@pytest.fixture
def fact_lane(monkeypatch: pytest.MonkeyPatch, warm_lane):
    monkeypatch.setenv("MERCHANT_PURCHASABILITY_ENFORCE", "1")
    monkeypatch.setattr(warm_lane, "outbound_warm_handoff_brands_raw", "someone-else.com")
    monkeypatch.setattr(warm_lane, "outbound_warm_handoff_fact_eligible", True)
    return warm_lane


def test_a_cold_link_on_a_store_with_a_fresh_fact_is_stamped_and_claims_unknown(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, fact_lane
) -> None:
    """Product grain (no variant named): the buyer has not chosen, which is the population the
    warm lane was built for. A named variant is pinned by the next test."""
    calls = _purchasability_fake(monkeypatch, purchasable=True)
    offer = _resolve_exec_spec_offer(monkeypatch, client, evidence=False, product=_PRODUCT_GRAIN)
    assert calls == [("brand.com", "US")]
    assert _ctx_of(offer)["warm_fact"] == "human_handoff"
    assert offer["execution_spec"]["cart_url"] is None
    assert offer["cart_prefilled"] is None, (
        "the click lane may build a cart for this link, so `false` would be a claim it contradicts")


def test_a_cold_link_without_a_fact_keeps_its_false(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, fact_lane
) -> None:
    calls = _purchasability_fake(monkeypatch, purchasable=False)
    offer = _resolve_exec_spec_offer(monkeypatch, client, evidence=False, product=_PRODUCT_GRAIN)
    assert calls == [("brand.com", "US")]
    assert "warm_fact" not in _ctx_of(offer)
    assert offer["cart_prefilled"] is False


def test_the_flag_off_mints_exactly_what_it_minted_before(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, fact_lane
) -> None:
    monkeypatch.setattr(fact_lane, "outbound_warm_handoff_fact_eligible", False)
    calls = _purchasability_fake(monkeypatch, purchasable=True)
    offer = _resolve_exec_spec_offer(monkeypatch, client, evidence=False, product=_PRODUCT_GRAIN)
    assert calls == [], "a referral-only offer must not cost a query while the flag is off"
    assert "warm_fact" not in _ctx_of(offer)
    assert offer["cart_prefilled"] is False


def test_a_cart_link_is_never_stamped_and_asks_once(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, fact_lane
) -> None:
    """A cart already IS the upgrade: no stamp, and the cart gate's one read is reused."""
    calls = _purchasability_fake(monkeypatch, purchasable=True)
    offer = _resolve_seed_offers(
        monkeypatch, client, rows=[_seed_row_for_exec_spec(evidence=True)], market="US")[0]
    assert offer["cart_prefilled"] is True
    assert "warm_fact" not in _ctx_of(offer)
    assert len(calls) == 1


def test_a_named_variant_without_a_cart_is_never_stamped_or_asked(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, fact_lane
) -> None:
    """The variant knockout already decides the click (the lane's rebuild carries no variant),
    so the stamp could change nothing and must not cost a read."""
    calls = _purchasability_fake(monkeypatch, purchasable=True)
    offer = _resolve_seed_offers(
        monkeypatch, client, rows=[_seed_row_for_exec_spec(evidence=False)], market="US")[0]
    assert calls == []
    assert "warm_fact" not in _ctx_of(offer)
    assert offer["cart_prefilled"] is False


def test_a_cold_out_of_stock_offer_is_never_stamped_or_asked(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, fact_lane
) -> None:
    """A cold offer carries no `stock_declined` stamp (that needs a cart id), so the knockout
    cannot see the decline; the stamp must not be asked for an item this answer calls sold out."""
    import copy

    calls = _purchasability_fake(monkeypatch, purchasable=True)
    row = _seed_row_for_exec_spec(evidence=False)
    seed_data = copy.deepcopy(row["seed_data"])
    for v in seed_data["snapshot"]["variants"]:
        v["availability"] = "out_of_stock"
    offer = _resolve_exec_spec_offer(
        monkeypatch, client, evidence=False, product=_PRODUCT_GRAIN,
        row_overrides={"seed_data": seed_data, "availability": "out_of_stock"})
    assert offer.get("in_stock") is False, offer.get("in_stock")
    assert calls == []
    assert "warm_fact" not in _ctx_of(offer)
    assert offer["cart_prefilled"] is False


def test_a_cart_the_enforced_preflight_refused_is_never_stamped_or_asked(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, fact_lane
) -> None:
    """An enforced preflight withdraws the cart and signs nothing, so no knockout can see the
    refusal at click time; a `warm_fact` stamp would hand the lane back the very cart the
    preflight refused (be#2729 review P3-2)."""
    import services.checkout_preflight as cp

    async def refusing_preflight(offer):
        return cp.PreflightVerdict(outcome=cp.BLOCK, reason=cp.R_GONE, would_block=True, mode=cp.mode())

    monkeypatch.setattr(cp, "preflight_and_record", refusing_preflight)
    monkeypatch.setenv("CHECKOUT_PREFLIGHT_MODE", "enforce")
    calls = _purchasability_fake(monkeypatch, purchasable=True)
    offer = _resolve_exec_spec_offer(monkeypatch, client, evidence=True, product=_PRODUCT_GRAIN)
    assert offer["execution_spec"]["cart_url"] is None, "the refused cart must be withdrawn for this to prove anything"
    assert "warm_fact" not in _ctx_of(offer)
    assert calls == []
    assert offer["cart_prefilled"] is False


def test_the_fact_is_asked_for_the_destination_host_not_the_seed_domain(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, fact_lane
) -> None:
    """be#2729 review P1 / delta P3-C (MF): the seed's `domain` column can name another store.
    The click lane builds its cart on the DESTINATION host, so the mint must read that host's
    fact; the fixture's default domain equals the dest host and could not tell them apart."""
    calls = _purchasability_fake(monkeypatch, purchasable=True)
    offer = _resolve_exec_spec_offer(
        monkeypatch, client, evidence=False, product=_PRODUCT_GRAIN,
        row_overrides={"domain": "another-store.com"})
    assert calls == [("brand.com", "US")], calls
    assert _ctx_of(offer)["warm_fact"] == "human_handoff"


@pytest.mark.parametrize("listing_market", ["CA", "*"])
def test_a_row_listed_in_another_market_is_never_stamped_or_asked(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, fact_lane, listing_market: str
) -> None:
    """be#2729 delta P3-A: the token is signed with the row's LISTING market and the click
    re-checks that one, but the mint asks the request market. A CA-listed USD row served on a US
    request (the attached-ref, fuzzy and group-sibling queries filter on currency only) would be
    stamped off the US fact and re-checked against CA; a `'*'` row could never re-check at all."""
    calls = _purchasability_fake(monkeypatch, purchasable=True)
    offer = _resolve_exec_spec_offer(
        monkeypatch, client, evidence=False, product=_PRODUCT_GRAIN,
        row_overrides={"market": listing_market})
    assert calls == []
    assert "warm_fact" not in _ctx_of(offer)
    assert offer["cart_prefilled"] is False


def test_an_affiliate_destination_is_never_stamped_or_asked(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, fact_lane
) -> None:
    """be#2729 delta P3-C (MK): the route hands the skip rule the offer's real destination.
    The affiliate classifier is narrowed to this fixture's dest, so a caller that passed any
    other string would read the fact."""
    import routes.agent_shop_gateway as gateway

    monkeypatch.setattr(gateway, "is_affiliate_destination", lambda dest: "brand.com/products/serum" in str(dest))
    calls = _purchasability_fake(monkeypatch, purchasable=True)
    offer = _resolve_exec_spec_offer(monkeypatch, client, evidence=False, product=_PRODUCT_GRAIN)
    assert calls == []
    assert "warm_fact" not in _ctx_of(offer)


# ---- decision D-10: a market the gateway ASSUMED is not a market the buyer named -------------------------------


@pytest.mark.parametrize("flag", ["marketAssumed", "market_assumed"])
def test_an_assumed_market_is_served_but_never_stamped_observed(monkeypatch, client: TestClient, flag: str) -> None:
    """The gateway's get_offers sends `market: "US"` for a call that named no market, with `marketAssumed`. The
    offer is the US one (the served market is US), but its `/r` token must not say the buyer named US: the
    warm-handoff sink keys its gate only on an observed market."""
    declared, declared_payload = _resolve_offer_with_spec(monkeypatch, client, evidence=True)
    assumed, assumed_payload = _resolve_offer_with_spec(monkeypatch, client, evidence=True, payload_extra={flag: True})
    assert declared_payload["market_observed"] is True, "the premise: a named US is observed"
    assert "market_observed" not in assumed_payload
    assert assumed_payload["market"] == declared_payload["market"] == "US"
    assert assumed["purchase_route"] == declared["purchase_route"]


def _cart_country(url):
    from urllib.parse import parse_qs, urlparse

    return (parse_qs(urlparse(url).query).get("country") or [None])[0]


def test_p2_n1_the_flag_never_downgrades_a_declared_market(monkeypatch, client: TestClient) -> None:
    """P2-N1: `marketAssumed` beside a declared SG is IGNORED: the token stays observed and the SG cart pin stays.
    The answer is the declared-SG answer, whatever the flag says."""
    sg, sg_payload = _resolve_offer_with_spec(monkeypatch, client, evidence=True, currency="SGD", payload_extra={"market": "SG"})
    forged, forged_payload = _resolve_offer_with_spec(
        monkeypatch, client, evidence=True, currency="SGD", payload_extra={"market": "SG", "marketAssumed": True})
    assert sg_payload["market_observed"] is True
    assert forged_payload["market_observed"] is True, "beside SG the flag is ignored"
    assert _cart_country(sg["execution_spec"]["cart_url"]) == "SG"
    assert _cart_country(forged["execution_spec"]["cart_url"]) == "SG", "the SG pin is kept"


@pytest.mark.parametrize("value", ["true", 1, "yes"])
def test_p2_n1_only_a_literal_true_assumes(monkeypatch, client: TestClient, value) -> None:
    _, payload = _resolve_offer_with_spec(monkeypatch, client, evidence=True, payload_extra={"marketAssumed": value})
    assert payload["market_observed"] is True, f"{value!r} is not a literal True: the declared US is kept"


@pytest.mark.parametrize("value", [None, "maybe", {"x": 1}, [], "false", 0, False])
def test_p3_n5_a_junk_flag_is_ignored_never_an_error(monkeypatch, client: TestClient, value) -> None:
    """P3-N5: any value but a literal True is "not assumed" -- a 200 with the declared answer, never a 500."""
    _, payload = _resolve_offer_with_spec(monkeypatch, client, evidence=True, payload_extra={"marketAssumed": value})
    assert payload["market_observed"] is True


def test_p3_n3_an_assumed_us_cart_url_is_still_byte_identical_to_what_the_redirect_signs(monkeypatch, client: TestClient) -> None:
    """The anti-drift assertion, for the assumed case: the published cart_url and the signed destination agree
    (neither carries the pin a declared US would)."""
    offer, payload = _resolve_offer_with_spec(monkeypatch, client, evidence=True, payload_extra={"marketAssumed": True})
    spec = offer["execution_spec"]
    assert spec["cart_url"], "evidence-stamped seed must produce a cart"
    assert spec["cart_url"] == payload["dest"]
    assert "market_observed" not in payload


def test_p3_n2_an_assumed_us_is_never_asked_a_warm_fact(monkeypatch, client: TestClient, fact_lane) -> None:
    """P3-N2: the assumed-US token is unobserved, so its click could never redeem a warm fact (`fact_no_market`):
    none is asked or stamped, and the answer claims `cart_prefilled: false`, what a no-market answer claimed. The
    cart GATE still runs on US (the fact read for it is the purchasability one)."""
    calls = _purchasability_fake(monkeypatch, purchasable=True)
    declared = _resolve_exec_spec_offer(monkeypatch, client, evidence=False, product=_PRODUCT_GRAIN)
    assert _ctx_of(declared)["warm_fact"] == "human_handoff", "the premise: a declared US is stamped"
    assert declared["cart_prefilled"] is None
    calls.clear()
    assumed = _resolve_exec_spec_offer(monkeypatch, client, evidence=False, product=_PRODUCT_GRAIN, payload_extra={"marketAssumed": True})
    assert "warm_fact" not in _ctx_of(assumed)
    assert assumed["cart_prefilled"] is False
    assert "market_observed" not in _payload_of(assumed)
    assert _payload_of(declared)["market_observed"] is True


def test_the_assumed_flag_is_kept_by_the_normaliser_and_defaults_off() -> None:
    import routes.agent_shop_gateway as gw

    norm = gw._normalize_offers_resolve_payload({"product_id": "p", "market": "US", "marketAssumed": True})
    assert gw.OffersResolvePayload(**norm).market_assumed is True
    assert gw.OffersResolvePayload(**gw._normalize_offers_resolve_payload({"product_id": "p", "market": "US"})).market_assumed is False


@pytest.mark.parametrize("row_overrides", [
    {},
    # The seed's `domain` names another store: the stamp asks the destination host.
    {"domain": "another-store.com"},
    # The production `www.` + mixed-case spelling on both URLs.
    {"destination_url": "https://www.Brand.com/products/serum",
     "canonical_url": "https://www.Brand.com/products/serum"},
    # The canonical URL wins in the mint (`canonical_url or destination_url`).
    {"canonical_url": "https://canonical-store.com/products/serum"},
    # No canonical URL: the mint falls back to the destination.
    {"canonical_url": None},
    # Listed in another market: never asked, and the sweep keys that market, not the request's.
    {"market": "CA"},
], ids=["plain", "seed-domain-elsewhere", "www-mixed-case", "canonical-differs", "no-canonical",
        "listed-ca"])
def test_the_sweep_population_holds_every_fact_the_warm_stamp_asks(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, fact_lane, row_overrides: dict
) -> None:
    """THE SAME PRODUCER: the real offers.resolve mint asks `human_handoff_allowed` for its warm
    stamp, and every (host, market) it asks must be a key the purchasability sweep's warm-click
    lane derives from the SAME row (jobs/merchant_purchasability_sweep._seed_warm_hosts). A fact
    the stamp asks for and the sweep never gathers is a link that can never warm."""
    import db.merchant_purchasability as mp
    import jobs.merchant_purchasability_sweep as sweep
    import routes.agent_shop_gateway as gateway

    row = _seed_row_for_exec_spec(evidence=False)
    row.update(row_overrides)
    calls = _purchasability_fake(monkeypatch, purchasable=True)
    allowed = sorted({"brand.com", "canonical-store.com", "another-store.com"})
    _resolve_exec_spec_offer(monkeypatch, client, evidence=False, product=_PRODUCT_GRAIN,
                             row_overrides=row_overrides, allowed_domains=allowed)
    swept = {(host, mp.normalize_market(row["market"])) for host in sweep._seed_warm_hosts(gateway, row)}
    if row_overrides.get("market") == "CA":
        assert calls == [], "a CA-listed row is never asked on a US request"
        assert swept == {("brand.com", "CA")}
        return
    assert calls, "the stamp must be asked for this to prove anything"
    assert set(calls) <= swept, sorted(set(calls) - swept)


# --- the buyer market: refused by name unless the registry lists it ------------------------------------
#
# offers.resolve answered an unregistered market (DE, ZZ) with no currency rule at all, and a lower-case
# market ('us') matched no `o.market` row, so the catalog arm answered empty. A market is now read as the
# gateway's get_offers door reads it (trimmed, upper-cased) and refused by name, before any read, when the
# market registry does not list it. Absent, null or blank still names no market. Made-up hosts throughout.

def _market_offer_row(offer_id, market, currency, host):
    return {**_CATALOG_OFFER_ROW, "offer_id": offer_id, "merchant_id": f"merch_obs_{offer_id[-1] * 16}",
            "merchant_name": host, "currency": currency, "market": market,
            "destination_url": f"https://{host}/products/item"}


_MARKET_ROWS = [
    _market_offer_row("of_mkt_1", "US", "USD", "us-shop.example.test"),
    _market_offer_row("of_mkt_2", "SG", "SGD", "sg-shop.example.test"),
    _market_offer_row("of_mkt_3", "GB", "GBP", "gb-shop.example.test"),
]


def _market_resolve(monkeypatch, client, market, *, send_market=True):
    import routes.agent_shop_gateway as gateway

    reads: list = []

    async def fake_fetch_all(query: str, values=None):
        values = dict(values or {})
        reads.append((str(query), values))
        q = str(query)
        if "FROM catalog_products" in q and "JOIN catalog_offers" in q:
            # The statement's own market conjunct, as Postgres applies it.
            return [r for r in _MARKET_ROWS if values.get("market") is None or r["market"] == values["market"]]
        return []

    monkeypatch.setenv("SHOP_INVOKE_ANON_RPM", "0")
    monkeypatch.setattr(gateway.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(gateway, "_make_external_redirect_url",
                        AsyncMock(return_value="https://example.com/r?token=market"))
    payload = {"product": {"product_id": "sig_" + "e4" * 16}, "limit": 10, "tool": "*",
               "commerce_surface": "agent_api", **({"market": market} if send_market else {})}
    res = client.post("/agent/shop/v1/invoke", json={
        "operation": "offers.resolve", "payload": payload, "metadata": {"source": "creator-agent-ui"}})
    return res, reads


@pytest.mark.parametrize("market", [
    "USA", "EU-DE", "en-US", "U S", 123, ["US"], {"code": "US"}, True,
    # Unicode look-alikes: case mapping reads 'ſg' as SG, 'uſ' as US, 'ﬁ' as FI. Two ASCII letters or nothing.
    "ſg", "uſ", "ﬁ", "ＵＳ", "ｓｇ", "УС", "ıt",
])
def test_a_market_that_is_not_a_country_code_is_refused_by_name_before_any_read(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, market
) -> None:
    res, reads = _market_resolve(monkeypatch, client, market)
    assert res.status_code == 200, res.text
    body = res.json()
    assert reads == [], "nothing is read for a market that cannot be answered"
    assert body["status"] == "error"
    assert body["error"]["code"] == "MARKET_INVALID" and body["error"]["reason"] == "market_invalid"
    assert body["offers"] == [] and body["offers_count"] == 0
    assert "market" not in body, "an unreadable value is never echoed"
    if isinstance(market, str):
        assert market not in res.text


@pytest.mark.parametrize("market, code", [("DE", "DE"), ("ZZ", "ZZ"), ("de", "DE"), (" zz ", "ZZ"),
                                          ("NZ", "NZ"), ("nz", "NZ")])
def test_a_country_code_the_registry_does_not_list_is_refused_by_name_before_any_read(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, market, code
) -> None:
    res, reads = _market_resolve(monkeypatch, client, market)
    assert res.status_code == 200, res.text
    body = res.json()
    assert reads == []
    assert body["status"] == "error"
    assert body["error"]["code"] == "MARKET_NOT_PRICED" and body["error"]["reason"] == "market_not_priced"
    assert body["market"] == code
    assert body["offers"] == [] and body["offers_count"] == 0


@pytest.mark.parametrize("market, code, currency, offer_id", [
    ("US", "US", "USD", "of_mkt_1"), ("us", "US", "USD", "of_mkt_1"), (" us ", "US", "USD", "of_mkt_1"),
    ("SG", "SG", "SGD", "of_mkt_2"), ("sg", "SG", "SGD", "of_mkt_2"), ("GB", "GB", "GBP", "of_mkt_3"),
])
def test_a_listed_market_is_read_upper_cased_and_served_in_its_own_currency(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, market, code, currency, offer_id
) -> None:
    res, reads = _market_resolve(monkeypatch, client, market)
    assert res.status_code == 200, res.text
    body = res.json()
    [binds] = [v for q, v in reads if "FROM catalog_products" in q and "JOIN catalog_offers" in q]
    assert binds["market"] == code and binds["buyer_currency"] == currency
    assert [o["source"]["offer_id"] for o in body["offers"]] == [offer_id]
    assert {o["currency"] for o in body["offers"]} == {currency}


@pytest.mark.parametrize("market", [None, "", "   ", "absent"])
def test_a_request_that_names_no_market_is_answered_as_before(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, market
) -> None:
    res, reads = _market_resolve(monkeypatch, client, None if market == "absent" else market,
                                 send_market=market != "absent")
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["status"] != "error"
    [binds] = [v for q, v in reads if "FROM catalog_products" in q and "JOIN catalog_offers" in q]
    assert binds["market"] is None and binds["buyer_currency"] is None, "never defaulted"
    assert len(body["offers"]) == 3


def test_offers_resolve_prices_exactly_the_registry_pricing_regions_and_nz_is_not_one(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    """The markets this door answers are the registry's pricing regions -- the gateway's own priced map -- not
    every listed market: NZ is listed with pricing_region false and is refused as the gateway refuses it."""
    from services import market_registry

    assert market_registry.market_or_none("NZ") is not None and "NZ" not in market_registry.pricing_region_currency()
    for code in sorted(market_registry.MARKETS):
        res, reads = _market_resolve(monkeypatch, client, code)
        body = res.json()
        if code in market_registry.pricing_region_currency():
            assert body["status"] != "error", code
            assert reads, code
        else:
            assert (body["status"], body["error"]["reason"], body["market"], reads) == ("error", "market_not_priced", code, []), code



# The markets the gateway prices (PIVOTA-Agent src/auroraBff/buyerRegion.js BUYER_REGION_CURRENCY), written out: a
# registry change that unprices one of them must fail here, not quietly turn its buyers into market_not_priced.
_GATEWAY_PRICED_MARKETS = frozenset({"US", "SG", "GB", "JP", "FR", "HR", "FI", "AU", "SE", "KR", "HK", "CA"})


def test_offers_resolve_answers_every_market_the_gateway_prices_and_the_registry_prices_exactly_those(
    monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    from services import market_registry

    assert set(market_registry.pricing_region_currency()) == _GATEWAY_PRICED_MARKETS
    for code in sorted(_GATEWAY_PRICED_MARKETS):
        res, reads = _market_resolve(monkeypatch, client, code)
        body = res.json()
        assert res.status_code == 200, code
        assert body["status"] != "error" and "error" not in body, (code, body.get("error"))
        assert reads, f"{code}: answered, so the catalog was read"


@pytest.mark.parametrize("named", [True, False])
def test_fresh_referral_can_name_a_read_without_a_cart(monkeypatch, client, named):
    row = _seed_row_for_exec_spec(evidence=False)
    row["seed_data"]["variants"] = [{**row["seed_data"]["snapshot"]["variants"][0], "variant_id": _ATTACHED_B_VID}]
    for opt_in in (False, True):
        [offer], _ = _resolve_gated(monkeypatch, client, row, [], opt_in=opt_in,
                                    sku_id=_ATTACHED_B_VID if named else None)
        assert not offer.get("requires_live_verification")
        assert not offer["execution_spec"]["cart_url"]
        assert not offer["execution_spec"]["variant_id"]
        assert offer["source"].get("live_lookup_variant_id") == (_ATTACHED_B_VID if opt_in else None)


def test_referral_lookup_skips_unselected_shades_fallback_and_snapshot_only(monkeypatch, client):
    row = _seed_row_for_exec_spec(evidence=False)
    options = row["seed_data"]["variants"] = [
        {**row["seed_data"]["snapshot"]["variants"][0], "variant_id": vid}
        for vid in (_ATTACHED_B_VID, "43062643884186")
    ]
    for named in (None, "43062643884187", _ATTACHED_B_VID):
        [offer], _ = _resolve_gated(monkeypatch, client, row, [], opt_in=True, sku_id=named)
        expected = _ATTACHED_B_VID if named == _ATTACHED_B_VID else None
        assert offer["source"].get("live_lookup_variant_id") == expected
    row["seed_data"]["snapshot"]["variants"] = options[:1]
    del row["seed_data"]["variants"]
    [fallback], _ = _resolve_gated(monkeypatch, client, row, [], opt_in=True, sku_id=_ATTACHED_B_VID)
    assert fallback["source"]["variant_match"] == "fallback"
    assert "live_lookup_variant_id" not in fallback["source"]


@pytest.mark.parametrize("edit", [
    {"sku": _ATTACHED_B_VID, "variant_id": None},
    {"shopify_variant_id": "43062643884186"},
    {"url": "https://different.example/products/serum"},
    {"url": "/products/other"},
    {"url": "/products/serum?selling_plan=123"},
    {"url": "/products/serum?variant=wrong"},
])
def test_read_only_lookup_rejects_ambiguous_identity(edit):
    from services.seed_live_lookup import referral_lookup_variant_id

    entry = {"variant_id": _ATTACHED_B_VID, **edit}
    assert referral_lookup_variant_id(
        entry, [entry], source_id=_ATTACHED_B_VID, requested=_ATTACHED_B_VID,
        page="https://brand.com/products/serum", merchant_domain="brand.com",
    ) is None


def test_read_only_lookup_accepts_same_page_jsonld_and_rejects_duplicate_claim():
    from services.seed_live_lookup import referral_lookup_variant_id

    entry = {"variant_id": f"/products/serum?variant={_ATTACHED_B_VID}#offer"}
    args = dict(source_id=entry["variant_id"], requested=_ATTACHED_B_VID,
                page="https://brand.com/products/serum", merchant_domain="brand.com")
    assert referral_lookup_variant_id(entry, [entry], **args) == _ATTACHED_B_VID
    assert referral_lookup_variant_id(entry, [entry, dict(entry)], **args) is None


@pytest.mark.parametrize("case", [
    "destination_country", "canonical_currency", "mixed_country", "duplicate_currency",
    "conflicting_ids", "sole_other", "non_unique", "unnamed_multiple", "same", "named",
])
def test_fresh_referral_respects_all_pages_and_snapshot(monkeypatch, client, case):
    row = _seed_row_for_exec_spec(evidence=False)
    seed = row["seed_data"]
    one = dict(seed["snapshot"]["variants"][0], variant_id=_ATTACHED_B_VID)
    two = dict(one, variant_id="43062643884186")
    seed["variants"] = [one]
    seed["snapshot"]["variants"] = {
        "conflicting_ids": [dict(one, shopify_variant_id=two["variant_id"])],
        "sole_other": [two],
        "non_unique": [one, dict(one)],
        "unnamed_multiple": [one, two],
        "named": [one, two],
    }.get(case, [one])
    row["destination_url"] += {
        "destination_country": "?country=CA",
        "mixed_country": "?country=US&Country=CA",
        "duplicate_currency": "?currency=USD&currency=EUR",
        "same": "?currency=USD&country=US",
    }.get(case, "")
    if case == "canonical_currency":
        row["canonical_url"] += "?currency=EUR"
    sku = None if case == "unnamed_multiple" else _ATTACHED_B_VID
    [offer], _ = _resolve_gated(monkeypatch, client, row, [], opt_in=True, sku_id=sku)
    assert not offer["execution_spec"]["cart_url"]
    expected = _ATTACHED_B_VID if case in ("named", "same") else None
    assert offer["source"].get("live_lookup_variant_id") == expected


@pytest.mark.parametrize("case,expected_present", [
    ("www_pdp_bare_domain", True),
    ("collection_dest_canonical_pdp", True),
    ("matching_us_locale_prefix", True),
    ("other_subdomain", False),
    ("double_www", False),
    ("foreign_locale_prefix", False),
    ("unsupported_handle_symbol", False),
    ("explicit_port", False),
    ("userinfo_in_url", False),
])
def test_fresh_referral_aligns_www_and_collection_paths_while_rejecting_mismatches(
    monkeypatch, client, case, expected_present
):
    row = _seed_row_for_exec_spec(evidence=False)
    row["seed_data"]["variants"] = [{**row["seed_data"]["snapshot"]["variants"][0], "variant_id": _ATTACHED_B_VID}]
    if case == "www_pdp_bare_domain":
        row["domain"] = "brand.com"
        row["canonical_url"] = "https://www.brand.com/products/serum"
        row["destination_url"] = "https://www.brand.com/products/serum"
    elif case == "collection_dest_canonical_pdp":
        row["domain"] = "brand.com"
        row["canonical_url"] = "https://www.brand.com/products/serum"
        row["destination_url"] = "https://brand.com/collections/all/products/serum"
    elif case == "matching_us_locale_prefix":
        row["canonical_url"] = "https://www.brand.com/products/serum"
        row["destination_url"] = "https://brand.com/en-us/products/serum"
    elif case == "other_subdomain":
        row["canonical_url"] = "https://www.brand.com/products/serum"
        row["destination_url"] = "https://shop.brand.com/products/serum"
    elif case == "double_www":
        row["canonical_url"] = "https://brand.com/products/serum"
        row["destination_url"] = "https://www.www.brand.com/products/serum"
    elif case == "foreign_locale_prefix":
        row["canonical_url"] = "https://brand.com/products/serum"
        row["destination_url"] = "https://brand.com/en-ca/products/serum"
    elif case == "unsupported_handle_symbol":
        row["canonical_url"] = "https://brand.com/products/item™"
        row["destination_url"] = "https://brand.com/products/item™"
    elif case == "explicit_port":
        row["canonical_url"] = "https://brand.com/products/serum"
        row["destination_url"] = "https://brand.com:8443/products/serum"
    elif case == "userinfo_in_url":
        row["canonical_url"] = "https://brand.com/products/serum"
        row["destination_url"] = "https://user:pass@brand.com/products/serum"
    [offer], _ = _resolve_gated(monkeypatch, client, row, [], opt_in=True, sku_id=None)
    assert not offer["execution_spec"]["cart_url"]
    expected = _ATTACHED_B_VID if expected_present else None
    assert offer["source"].get("live_lookup_variant_id") == expected


@pytest.mark.parametrize("case", [
    "dest_sku_param",
    "dest_uppercase_sku_param",
    "dest_blank_sku_param",
    "dest_percent_encoded_sku_param",
    "dest_variant_plus_sku_param",
    "dest_sku_id_param",
    "dest_variant_id_param",
    "dest_uppercase_variant_param",
    "dest_mixed_case_variant_conflict",
    "dest_uppercase_selling_plan",
    "dest_fragment_sku",
    "dest_fragment_variant",
    "canonical_sku_param",
    "seed_data_dest_contradicts",
    "entry_url_sku_param",
    "entry_jsonld_with_sku_param",
    "entry_non_digit_shopify_variant_id",
    "entry_non_digit_source_variant_id",
    "entry_conflicting_sku_and_sku_id",
    "entry_url_shaped_sku",
    "snapshot_empty_claims_url_sku",
    "snapshot_empty_claims_url_selling_plan",
    "snapshot_empty_claims_url_other_product",
    "snapshot_conflicting_sku",
    "snapshot_top_level_url_variant",
    "snapshot_top_level_selected_variant",
    "seed_selected_variant_conflict",
    "seed_default_variant_conflict",
    "row_attached_variant_conflict",
    "restated_external_product_id",
])
def test_fresh_referral_rejects_contradictory_variant_and_sku_selectors(
    monkeypatch, client, case
):
    other = "43062643884186"
    row = _seed_row_for_exec_spec(evidence=False)
    seed = row["seed_data"]
    entry = {**seed["snapshot"]["variants"][0], "variant_id": _ATTACHED_B_VID}
    seed["variants"] = [entry]
    if case == "dest_sku_param":
        row["destination_url"] += "?sku=SHADE-2"
    elif case == "dest_uppercase_sku_param":
        row["destination_url"] += "?SKU=SHADE-2"
    elif case == "dest_blank_sku_param":
        row["destination_url"] += "?sku="
    elif case == "dest_percent_encoded_sku_param":
        row["destination_url"] += "?%73ku=SHADE-2"
    elif case == "dest_variant_plus_sku_param":
        row["destination_url"] += f"?variant={_ATTACHED_B_VID}&sku=SHADE-2"
    elif case == "dest_sku_id_param":
        row["destination_url"] += "?sku_id=SHADE-2"
    elif case == "dest_variant_id_param":
        row["destination_url"] += f"?variant_id={other}"
    elif case == "dest_uppercase_variant_param":
        row["destination_url"] += f"?Variant={_ATTACHED_B_VID}"
    elif case == "dest_mixed_case_variant_conflict":
        row["destination_url"] += f"?variant={_ATTACHED_B_VID}&Variant={other}"
    elif case == "dest_uppercase_selling_plan":
        row["destination_url"] += "?Selling_Plan=123"
    elif case == "dest_fragment_sku":
        row["destination_url"] += "#sku=SHADE-2"
    elif case == "dest_fragment_variant":
        row["destination_url"] += f"#variant={other}"
    elif case == "canonical_sku_param":
        row["canonical_url"] += "?sku=SHADE-2"
    elif case == "seed_data_dest_contradicts":
        seed["destination_url"] = f"https://brand.com/products/serum?variant={other}"
    elif case == "entry_url_sku_param":
        entry["url"] = f"https://brand.com/products/serum?variant={_ATTACHED_B_VID}&sku=SHADE-2"
    elif case == "entry_jsonld_with_sku_param":
        entry["variant_id"] = f"/products/serum?variant={_ATTACHED_B_VID}&sku=SHADE-2#offer"
    elif case == "entry_non_digit_shopify_variant_id":
        entry["shopify_variant_id"] = "OTHER-SKU-99"
    elif case == "entry_non_digit_source_variant_id":
        entry["source_variant_id"] = "var_other"
    elif case == "entry_conflicting_sku_and_sku_id":
        entry["sku"] = "SKU-A"
        entry["sku_id"] = "SKU-B"
    elif case == "entry_url_shaped_sku":
        entry["sku"] = f"https://brand.com/products/serum?variant={other}"
    elif case == "snapshot_empty_claims_url_sku":
        seed["snapshot"]["variants"][0]["url"] = "https://brand.com/products/serum?sku=SHADE-2"
    elif case == "snapshot_empty_claims_url_selling_plan":
        seed["snapshot"]["variants"][0]["url"] = f"https://brand.com/products/serum?variant={other}&selling_plan=123"
    elif case == "snapshot_empty_claims_url_other_product":
        seed["snapshot"]["variants"][0]["url"] = "https://brand.com/products/other-product"
    elif case == "snapshot_conflicting_sku":
        entry["sku"] = "SKU-A"
        seed["snapshot"]["variants"][0]["sku"] = "SKU-B"
    elif case == "snapshot_top_level_url_variant":
        seed["snapshot"]["url"] = f"https://brand.com/products/serum?variant={other}"
    elif case == "snapshot_top_level_selected_variant":
        seed["snapshot"]["selected_variant_id"] = other
    elif case == "seed_selected_variant_conflict":
        seed["selected_variant_id"] = other
    elif case == "seed_default_variant_conflict":
        seed["default_variant_id"] = other
    elif case == "row_attached_variant_conflict":
        row["attached_variant_id"] = other
    elif case == "restated_external_product_id":
        row["external_product_id"] = _ATTACHED_B_VID
    [offer], _ = _resolve_gated(monkeypatch, client, row, [], opt_in=True, sku_id=None)
    assert not offer["execution_spec"]["cart_url"]
    assert offer["source"].get("live_lookup_variant_id") is None


def test_url_named_variant_id_and_referral_lookup_reject_relative_pages_and_named_sku_conflicts():
    from services.handover_variant_identity import url_named_variant_id
    from services.seed_live_lookup import referral_lookup_variant_id

    other = "43062643884186"
    for bad_url in (
        f"/products/serum?variant={_ATTACHED_B_VID}&sku=SHADE-2",
        f"/products/serum?variant={_ATTACHED_B_VID}&SKU=SHADE-2",
        f"/products/serum?variant={_ATTACHED_B_VID}&sku_id=SHADE-2",
        f"/products/serum?variant={_ATTACHED_B_VID}&variant_id={other}",
        f"/products/serum?variant={_ATTACHED_B_VID}&Variant={other}",
        f"/products/serum?Variant={_ATTACHED_B_VID}",
        f"/products/serum?variant={_ATTACHED_B_VID}&Selling_Plan=123",
        f"/products/serum?variant={_ATTACHED_B_VID}#sku=SHADE-2",
        f"/products/serum?variant={_ATTACHED_B_VID}#variant={other}",
        f"/products/serum?variant=43062\n643884185",
    ):
        assert url_named_variant_id(bad_url) == "", bad_url

    entry = {"variant_id": _ATTACHED_B_VID, "sku": "SKU-A"}
    # Matching SKU across entry and snapshot succeeds; relative listing_pages or requested ?sku= fails.
    assert referral_lookup_variant_id(
        entry, [entry], source_id=_ATTACHED_B_VID, requested=_ATTACHED_B_VID,
        page="https://brand.com/products/serum", merchant_domain="brand.com",
        listing_pages=("https://brand.com/products/serum",),
        snapshot={"variants": [{"variant_id": _ATTACHED_B_VID, "sku": "SKU-A"}]},
    ) == _ATTACHED_B_VID
    assert referral_lookup_variant_id(
        entry, [entry], source_id=_ATTACHED_B_VID, requested=_ATTACHED_B_VID,
        page="https://brand.com/products/serum", merchant_domain="brand.com",
        listing_pages=("/products/serum",),
    ) is None
    assert referral_lookup_variant_id(
        entry, [entry], source_id=_ATTACHED_B_VID,
        requested=f"/products/serum?variant={_ATTACHED_B_VID}&sku=SHADE-2",
        page="https://brand.com/products/serum", merchant_domain="brand.com",
    ) is None


