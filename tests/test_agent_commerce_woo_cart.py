"""routes/agent_commerce_woo_cart.py: the A2A rail's WooCommerce cart item (catalog row + stored proof).

The database is a fake that answers each of the loader's statements BY IDENTITY (the reap module's own SQL
constants), so a statement the loader did not mean to send fails the test. The seller rule
(`_mirror_seller_ref` -> `resolve_seed_seller_identity`), the storefront host rule and the reap ledger's
price converter are the real ones. The proof table itself is tested in tests/test_woo_checkout_link_proofs.py.
"""

from __future__ import annotations

import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import db.woo_checkout_link_proofs as woo_proofs  # noqa: E402
import routes.agent_commerce_reap as reap_routes  # noqa: E402
import routes.agent_commerce_woo_cart as woo_cart  # noqa: E402
import services.reap_agentic_purchase as svc  # noqa: E402
from services.seller_identity import resolve_seed_seller_identity  # noqa: E402

HOST = "shop.example"
PK = "ext:wcl-linen-tote::0a1b2c3d"
SKU = PK + "::canonical"
BRAND = "Linen Co"
SELLER = resolve_seed_seller_identity(brand=BRAND, domain=HOST)["merchant_id"]
NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)


def product(**over):
    row = {"product_key": PK, "merchant_id": SELLER, "seller_ref": None, "seed_kind": "brand_official",
           "platform": "external_seed", "source_ref": "seed_1", "source_system": woo_cart.MIRROR_SOURCE_SYSTEM,
           "product_title": "Linen Tote", "brand": BRAND}
    row.update(over)
    return row


def seed(**over):
    row = {"attached_variant_id": None, "seed_data": {"brand": BRAND},
           "destination_url": None, "canonical_url": f"https://{HOST}/product/linen-tote/", "domain": HOST}
    row.update(over)
    return row


def proof(**over):
    row = {"product_key": PK, "sku_key": SKU, "shop_host": HOST, "woo_product_id": "4711",
           "product_type": "simple", "verdict": "ELIGIBLE", "price_minor": 2075, "currency": "USD",
           "card_available": True, "checked_at": NOW - timedelta(hours=3)}
    row.update(over)
    return row


def offer(price="20.75", **over):
    row = {"currency": "USD", "price": price, "source_system": "merchant_feed"}
    row.update(over)
    return row


class FakeDB:
    def __init__(self):
        self.product: Optional[Dict[str, Any]] = product()
        self.seed: Optional[Dict[str, Any]] = seed()
        self.skus: Dict[str, Dict[str, Any]] = {SKU: {"sku_key": SKU, "source_variant_id": PK,
                                                     "variant_title": None, "currency": "USD"}}
        self.offers: List[Dict[str, Any]] = [offer()]
        self.calls: List[tuple] = []

    async def fetch_one(self, sql, params=None):
        self.calls.append((sql, dict(params or {})))
        if sql is reap_routes._CART_PRODUCT_SQL:
            assert params == {"product_key": PK, "merchant_domain": HOST}
            return self.product
        if sql is reap_routes._CART_SEED_VARIANT_SQL:
            assert params == {"seed_id": "seed_1", "product_key": PK, "market_country": "US"}
            return self.seed
        if sql is reap_routes._CART_SKU_BY_KEY_SQL:
            return self.skus.get(params["variant_key"])
        raise AssertionError(f"unexpected fetch_one: {sql[:80]}")

    async def fetch_all(self, sql, params=None):
        self.calls.append((sql, dict(params or {})))
        if sql is reap_routes._CART_OFFER_SQL:
            assert params["merchant_id"] == SELLER and params["market_currency"] == "USD"
            return list(self.offers)
        raise AssertionError(f"unexpected fetch_all: {sql[:80]}")


class World:
    def __init__(self, monkeypatch):
        self.db = FakeDB()
        self.proofs: List[Dict[str, Any]] = [proof()]
        self.proof_reads: List[str] = []
        self.seed_currency_reads = 0
        monkeypatch.setattr(woo_cart, "database", self.db)

        async def _fetch(product_key):
            self.proof_reads.append(product_key)
            return [dict(p) for p in self.proofs]

        async def _seed_currency(product_key, rows):
            self.seed_currency_reads += 1
            return [dict(r) for r in rows]

        monkeypatch.setattr(woo_proofs, "fetch_proofs", _fetch)
        monkeypatch.setattr(reap_routes, "_offers_priced_in_seed_currency", _seed_currency)

    def load(self, **over):
        kw = dict(merchant_host=HOST, product_key=PK, variant_key=None, market_country="US",
                  market_currency="USD", now=NOW)
        kw.update(over)
        return asyncio.run(woo_cart.load_woo_cart_link_item(**kw))

    def refused(self, **over) -> svc.PurchaseRefused:
        with pytest.raises(svc.PurchaseRefused) as info:
            self.load(**over)
        return info.value


@pytest.fixture
def world(monkeypatch):
    return World(monkeypatch)


# ── the happy path ───────────────────────────────────────────────────────────────────────────


def test_an_eligible_fresh_proof_at_our_price_loads_the_stores_product_id(world):
    facts, seller, woo_id, seed_kind = world.load()
    assert (seller, woo_id, seed_kind) == (SELLER, "4711", "brand_official")
    assert facts == {"shop_domain": HOST, "our_price_minor": 2075, "currency": "USD", "market_country": "US",
                     "product_name": "Linen Tote", "product_key": PK, "variant_title": None, "sku_key": SKU}
    assert world.proof_reads == [PK] and world.seed_currency_reads == 1


REAL = PK + "::v:4799"


def _variation_world(world):
    world.proofs = [proof(product_type="variation", woo_product_id="4799", sku_key=REAL)]
    world.db.skus[REAL] = {"sku_key": REAL, "source_variant_id": "4799", "variant_title": "Blue", "currency": "USD"}


def test_a_variation_proof_on_the_placeholder_is_never_bought(world):
    world.proofs = [proof(product_type="variation", woo_product_id="4799")]
    assert world.refused().reason == "row_variant_unverified"
    assert world.refused(variant_key=SKU).reason == "row_variant_unverified"
    assert world.refused(selected_product_id="4799").reason == "row_variant_unverified"


def test_a_variation_nobody_chose_is_not_bought(world):
    _variation_world(world)
    assert world.refused().reason == "row_variant_unverified"


def test_a_variation_the_buyer_named_by_sku_is_bought(world):
    _variation_world(world)
    facts, _, woo_id, _ = world.load(variant_key=REAL)
    assert (woo_id, facts["sku_key"]) == ("4799", REAL)


def test_a_variation_the_buyer_selected_by_store_id_is_bought(world):
    _variation_world(world)
    assert world.load(selected_product_id="4799")[2] == "4799"


def test_a_selection_of_another_store_id_is_refused(world):
    _variation_world(world)
    assert world.refused(selected_product_id="4800").reason == "row_variant_unverified"
    world.proofs = [proof()]
    assert world.refused(selected_product_id="4800").reason == "row_variant_unverified"
    assert world.load(selected_product_id="4711")[2] == "4711"


def test_a_named_sku_and_a_selection_must_agree(world):
    _variation_world(world)
    assert world.refused(variant_key=REAL, selected_product_id="4800").reason == "row_variant_unverified"


@pytest.mark.parametrize("pick", [{}, {"selected_product_id": "4711"}, {"variant_key": SKU},
                                  {"selected_product_id": "4799"}, {"variant_key": REAL}],
                         ids=["none", "simple-id", "simple-sku", "variation-id", "variation-sku"])
def test_a_simple_and_a_variation_proof_of_one_product_buy_nothing(world, pick):
    """L1 (review of 3d7a6014): the store changed the product's type under us; no selection resolves that."""
    _variation_world(world)
    world.proofs.append(proof())
    assert world.refused(**pick).reason == "row_variant_ambiguous"


@pytest.mark.parametrize("stale", [
    {"verdict": "PRICE_DRIFT"}, {"checked_at": NOW - timedelta(hours=49)}, {"shop_host": "other.example"},
], ids=["not-eligible", "stale", "another-store"])
def test_a_type_that_is_not_fresh_and_eligible_does_not_count(world, stale):
    _variation_world(world)
    world.proofs.append(proof(**stale))
    assert world.load(selected_product_id="4799")[2] == "4799"


def test_two_variation_proofs_are_one_type(world):
    _variation_world(world)
    other = PK + "::v:4800"
    world.proofs.append(proof(product_type="variation", woo_product_id="4800", sku_key=other))
    assert world.load(selected_product_id="4799")[2] == "4799"


def test_a_www_proof_host_is_the_same_storefront(world):
    world.proofs = [proof(shop_host=f"www.{HOST}")]
    assert world.load()[2] == "4711"


def test_a_jpy_market_compares_whole_yen(world):
    world.proofs = [proof(currency="JPY", price_minor=3300)]
    world.db.offers = [offer(price="3300", currency="JPY")]
    original = FakeDB.fetch_all

    async def fetch_all(self, sql, params=None):
        assert params["market_currency"] == "JPY"
        self.calls.append((sql, dict(params or {})))
        return list(self.offers)

    FakeDB.fetch_all = fetch_all
    try:
        assert world.load(market_currency="jpy")[0]["our_price_minor"] == 3300
    finally:
        FakeDB.fetch_all = original


# ── refusals, in the load's order ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("currency", ["KWD", "ISK", "TWD", "ZZZ", "", None])
def test_a_currency_outside_the_agreed_table_is_refused_before_any_read(world, currency):
    assert world.refused(market_currency=currency).reason == "row_currency_mismatch"
    assert world.db.calls == [] and world.proof_reads == []


def test_a_reviewed_retailer_listing_is_refused_before_any_read(world, monkeypatch):
    import services.exact_retailer_cohorts as cohorts

    monkeypatch.setattr(cohorts, "PROTECTED_RETAILER_LISTING_KEYS", frozenset({PK}))
    assert world.refused().reason == "row_not_shopify" and world.db.calls == []


def test_no_catalog_row_is_not_found(world):
    world.db.product = None
    assert world.refused().reason == "row_not_found" and world.proof_reads == []


@pytest.mark.parametrize("over", [{"platform": "shopify"}, {"platform": "woocommerce"},
                                  {"source_system": "catalog_enrichment_agent_v1"}, {"platform": None}],
                         ids=["shopify", "integrated-woo", "enrichment", "no-platform"])
def test_only_a_mirrored_seed_row_is_read(world, over):
    world.db.product = product(**over)
    assert world.refused().reason == "row_variant_unverified" and world.proof_reads == []


@pytest.mark.parametrize("seed_row", [
    None,
    seed(canonical_url="https://other.example/product/linen-tote/"),
    seed(domain="other.example"),
    seed(canonical_url=f"https://uk.{HOST}/product/linen-tote/"),
], ids=["no-seed", "another-store-url", "another-store-domain", "subdomain"])
def test_the_seed_must_be_on_this_storefront(world, seed_row):
    world.db.seed = seed_row
    assert world.refused().reason == "row_variant_unverified" and world.proof_reads == []


@pytest.mark.parametrize("over", [
    {"merchant_id": "merch_obs_someone_else"},
    {"seller_ref": "merch_obs_someone_else"},
    {"merchant_id": ""},
], ids=["other-merchant-id", "other-seller-ref", "no-merchant-id"])
def test_the_seller_must_re_derive(world, over):
    world.db.product = product(**over)
    assert world.refused().reason == "seller_identity_unverified" and world.proof_reads == []


def test_a_seed_with_another_brand_does_not_derive_the_seller(world):
    world.db.seed = seed(seed_data={"brand": "Someone Else"})
    world.db.product = product(brand="Someone Else")
    assert world.refused().reason == "seller_identity_unverified"


def test_the_seed_data_may_be_stored_as_json_text(world):
    world.db.seed = seed(seed_data='{"brand": "Linen Co"}')
    assert world.load()[1] == SELLER


def test_no_proof_is_refused(world):
    world.proofs = []
    assert world.refused().reason == "row_variant_unverified"


@pytest.mark.parametrize("over", [
    {"verdict": "PRICE_DRIFT"}, {"verdict": "CHECKOUT_LINK_ABSENT"}, {"verdict": "eligible"},
    {"woo_product_id": "0"}, {"woo_product_id": "012"}, {"woo_product_id": "12a"}, {"woo_product_id": 4711},
    {"woo_product_id": "1" * 21}, {"product_type": "variable"}, {"product_type": None},
    {"card_available": False}, {"card_available": None}, {"card_available": 1},
    {"currency": "CAD"}, {"currency": None}, {"price_minor": 0}, {"price_minor": None}, {"price_minor": True},
    {"price_minor": 2075.0}, {"shop_host": "other.example"}, {"shop_host": f"uk.{HOST}"}, {"shop_host": None},
    {"checked_at": NOW - timedelta(hours=48, seconds=1)}, {"checked_at": NOW + timedelta(minutes=6)},
    {"checked_at": None}, {"checked_at": "not a time"},
], ids=lambda o: "-".join(f"{k}={v}" for k, v in o.items())[:60])
def test_a_proof_that_is_not_usable_now_is_refused(world, over):
    world.proofs = [proof(**over)]
    assert world.refused().reason == "row_variant_unverified"


@pytest.mark.parametrize("checked_at", [
    NOW - timedelta(hours=48), NOW + timedelta(minutes=5), (NOW - timedelta(hours=1)).isoformat(),
    (NOW - timedelta(hours=1)).replace(tzinfo=None).isoformat(sep=" "),
], ids=["edge-old", "edge-skew", "iso-text", "naive-text-is-utc"])
def test_the_freshness_edges_and_stored_text_times_are_read(world, checked_at):
    world.proofs = [proof(checked_at=checked_at)]
    assert world.load()[2] == "4711"


def test_two_usable_proofs_are_a_choice_nobody_made(world):
    world.proofs = [proof(), proof(sku_key=PK + "::v:2", woo_product_id="4712")]
    assert world.refused().reason == "row_variant_ambiguous"


def test_an_unusable_second_proof_does_not_make_it_ambiguous(world):
    world.proofs = [proof(), proof(sku_key=PK + "::v:2", woo_product_id="4712", verdict="PRICE_DRIFT")]
    assert world.load()[2] == "4711"


def test_a_named_sku_picks_its_proof(world):
    other = PK + "::v:2"
    _variation_world(world)  # two variations of one product (a simple proof beside them is L1's refusal)
    world.proofs.append(proof(sku_key=other, woo_product_id="4712", price_minor=2500, product_type="variation"))
    world.db.skus[other] = {"sku_key": other, "source_variant_id": "x", "variant_title": "Blue", "currency": "USD"}
    world.db.offers = [offer(price="25.00")]
    assert world.load(variant_key=other)[2] == "4712"


def test_a_named_sku_without_a_usable_proof_is_refused(world):
    assert world.refused(variant_key=PK + "::v:9").reason == "row_variant_unverified"


def test_more_proofs_than_the_cap_are_refused(world):
    world.proofs = [proof(sku_key=f"s{i}", verdict="PRICE_DRIFT")
                    for i in range(woo_proofs.MAX_PROOFS_PER_PRODUCT + 1)]
    assert world.refused().reason == "row_variant_ambiguous"


def test_a_proven_sku_missing_from_the_catalog_is_not_found(world):
    world.db.skus = {}
    assert world.refused().reason == "row_not_found"


def test_no_offer_of_ours_is_unpriced(world):
    world.db.offers = []
    assert world.refused().reason == "row_unpriced"


def test_the_seed_currency_rule_is_applied_to_our_offers(world, monkeypatch):
    async def _drop_all(product_key, rows):
        return []

    monkeypatch.setattr(reap_routes, "_offers_priced_in_seed_currency", _drop_all)
    assert world.refused().reason == "row_unpriced"


@pytest.mark.parametrize("offers", [
    [offer("20.75"), offer("22.50")], [offer("20.755")], [offer("abc")], [offer("-20.75")],
], ids=["two-prices", "sub-cent", "junk", "negative"])
def test_our_offers_must_carry_one_readable_price(world, offers):
    world.db.offers = offers
    assert world.refused().reason == "row_price_ambiguous"


def test_several_offers_at_one_price_agree(world):
    world.db.offers = [offer("20.75"), offer("20.750")]
    assert world.load()[0]["our_price_minor"] == 2075


@pytest.mark.parametrize("price", ["20.74", "207.50", "2075"], ids=["a-cent-off", "10x", "100x"])
def test_the_stores_price_must_be_our_offers(world, price):
    world.db.offers = [offer(price)]
    assert world.refused().reason == "row_price_ambiguous"


# ── the switches ─────────────────────────────────────────────────────────────────────────────


def test_off_by_default_and_off_names_no_merchant(monkeypatch):
    monkeypatch.delenv(woo_cart.ENABLED_ENV, raising=False)
    monkeypatch.setenv(woo_cart.MERCHANTS_ENV, HOST)
    assert woo_cart.is_enabled() is False and woo_cart.is_woo_merchant(HOST) is False


def test_off_reads_no_merchant_list(monkeypatch):
    monkeypatch.setenv(woo_cart.ENABLED_ENV, "off")
    monkeypatch.setattr(woo_cart, "woo_merchants", lambda: (_ for _ in ()).throw(AssertionError("read")))
    assert woo_cart.is_woo_merchant(HOST) is False


@pytest.mark.parametrize("value", ["1", "true", "on", "yes", " ON "])
def test_on_names_only_listed_merchants_folded_like_the_route(monkeypatch, value):
    monkeypatch.setenv(woo_cart.ENABLED_ENV, value)
    monkeypatch.setenv(woo_cart.MERCHANTS_ENV, f" www.Shop.Example , bad..host., , other.example ")
    assert woo_cart.woo_merchants() == frozenset({HOST, "other.example"})
    assert woo_cart.is_woo_merchant(HOST) and not woo_cart.is_woo_merchant("unlisted.example")
    assert not woo_cart.is_woo_merchant(f"www.{HOST}")  # the route passes the folded key


def test_the_route_folds_the_host_the_same_way():
    assert reap_routes._merchant_domain_key("www.Shop.Example") == HOST


def test_the_rule_itself_buys_a_variation_only_by_its_own_store_id():
    """`proof_usable` alone (not only the loader's later filter): a variation is chosen by ITS id, not by any
    selection at all."""
    from routes.agent_commerce_woo_cart import proof_usable

    var = proof(product_type="variation", woo_product_id="4799", sku_key=REAL)
    kw = {"merchant_host": HOST, "currency": "USD", "now": NOW, "product_key": PK}
    assert proof_usable(var, **kw, selected_product_id="4799")
    assert not proof_usable(var, **kw, selected_product_id="4800")
    assert proof_usable(var, **kw, variant_key=REAL)
    assert not proof_usable(var, **kw, variant_key=PK + "::v:1")
    assert not proof_usable(var, **kw)
