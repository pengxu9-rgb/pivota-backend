"""POST /agent/v2/commerce/purchases on a WooCommerce store: the A2A create's WooCommerce branch.

Runs over the SAME harness as tests/test_agent_commerce_purchase_create.py (its fixtures, imported by name:
the real router in a minimal app, the real ledgers on SQLite, the Shopify loader / Tier B / click / Reap
stubs). Here the WooCommerce loader is stubbed too (tests/test_agent_commerce_woo_cart.py owns it), so these
tests pin only the route: which branch a request takes, what each branch reads, and the link it stores.
"""

from __future__ import annotations

import os
import sys
from urllib.parse import parse_qs, urlsplit

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import db.a2a_rail_ledger as a2a_ledger  # noqa: E402
import db.tierb_cart_link_eligibility as tierb_eligibility  # noqa: E402
import routes.agent_commerce_reap as reap_routes  # noqa: E402
import routes.agent_commerce_woo_cart as woo_cart  # noqa: E402
import services.reap_agentic_purchase as reap_svc  # noqa: E402
from services.payment_orchestration import router as rail_router  # noqa: E402
from tests.test_agent_commerce_purchase_create import (  # noqa: E402,F401 - fixtures are found by name
    BASE, FACTS, SHOP, VARIANT, _db, _env, _no_network, _nothing_written, body, client, stubs,
)

from db.database import IS_POSTGRES  # noqa: E402

# The SQLite arm; tests/test_agent_commerce_purchase_create_woo_postgres.py runs these same tests on Postgres.
pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="the SQLite arm; Postgres runs them from the _postgres file")

WOO = "shop.example"
WOO_ID = "4711"
WOO_SKU = "ext:wcl-linen-tote::0a1b2c3d::canonical"
WOO_FACTS = {**FACTS, "shop_domain": WOO, "our_price_minor": 2198, "product_name": "Linen Tote", "variant_title": None,
             "sku_key": WOO_SKU}


class WooStub:
    def __init__(self):
        self.calls = []
        self.tierb = []
        self.resolved = []
        self.refusal = None
        self.woo_id = WOO_ID
        self.selected = []


@pytest.fixture
def woo(monkeypatch, stubs):
    w = WooStub()
    monkeypatch.setenv(rail_router.A2A_RAIL_MERCHANTS_ENV, f"{SHOP}:US, {WOO}:US")
    monkeypatch.setenv(woo_cart.ENABLED_ENV, "1")
    monkeypatch.setenv(woo_cart.MERCHANTS_ENV, WOO)

    async def _load(*, merchant_host, product_key, variant_key, market_country, market_currency,
                    selected_product_id=None):
        w.calls.append((merchant_host, product_key, variant_key, market_country, market_currency))
        w.selected.append(selected_product_id)
        if w.refusal:
            raise reap_svc.PurchaseRefused(w.refusal)
        return dict(WOO_FACTS), "merch_obs_woo", w.woo_id, "brand_official"

    async def _tierb(domain, market):
        w.tierb.append(domain)
        return True

    async def _resolve(**kw):
        w.resolved.append(kw)
        return "resolved_sku"

    monkeypatch.setattr(woo_cart, "load_woo_cart_link_item", _load)
    monkeypatch.setattr(tierb_eligibility, "is_cart_link_eligible", _tierb)
    monkeypatch.setattr(reap_routes, "_resolve_selected_variant_key", _resolve)
    return w


def woo_body(**over):
    return body(**{"merchant_domain": WOO, "expected_unit_price_minor": 2198, **over})


def error_of(resp) -> str:
    """The refusal's reason, whichever envelope the app's error middleware put it in."""
    doc = resp.json()
    detail = doc.get("detail")
    return detail.get("error") if isinstance(detail, dict) else doc.get("error")


async def test_a_listed_woo_store_opens_with_a_woocommerce_checkout_link(client, stubs, woo):
    resp = await client.post(BASE, woo_body())
    assert resp.status_code == 202, resp.text
    row = await a2a_ledger.get_purchase_internal(resp.json()["purchase_id"])
    assert (row["merchant_domain"], row["our_price_minor"], row["currency"], row["quantity"]) == (WOO, 2198, "USD", 1)
    url = urlsplit(row["checkout_url"])
    query = parse_qs(url.query)
    [click] = stubs.clicks
    assert (url.scheme, url.hostname, url.path) == ("https", WOO, "/checkout-link/")
    assert query["products"] == [f"{WOO_ID}:1"] and query["utm_source"] == ["pivota"]
    assert query["utm_content"] == [click.click_id] and click.destination_url == row["checkout_url"]
    assert click.context["platform"] == "woocommerce" and click.merchant_id == "merch_obs_woo"
    assert click.context["variant_key"] == WOO_SKU and woo.selected == [None]
    # The WooCommerce loader, in the market's currency; neither Shopify read.
    assert woo.calls == [(WOO, "pk_1", None, "US", "USD")]
    assert stubs.catalog == [] and woo.tierb == []


async def test_with_the_flag_off_a_listed_woo_store_takes_the_shopify_path(client, stubs, woo, monkeypatch):
    monkeypatch.setenv(woo_cart.ENABLED_ENV, "0")
    stubs.facts = dict(WOO_FACTS)
    resp = await client.post(BASE, woo_body())
    assert resp.status_code == 202, resp.text
    row = await a2a_ledger.get_purchase_internal(resp.json()["purchase_id"])
    assert row["checkout_url"].startswith(f"https://{WOO}/cart/{VARIANT}:1")
    assert woo.calls == [] and woo.tierb == [WOO] and len(stubs.catalog) == 1
    assert "platform" not in stubs.clicks[0].context


async def test_with_the_flag_on_an_unlisted_store_is_unchanged(client, stubs, woo):
    resp = await client.post(BASE, body())
    assert resp.status_code == 202, resp.text
    row = await a2a_ledger.get_purchase_internal(resp.json()["purchase_id"])
    assert row["checkout_url"].startswith(f"https://{SHOP}/cart/{VARIANT}:1")
    assert woo.calls == [] and woo.tierb == [SHOP] and len(stubs.catalog) == 1


async def test_a_www_spelling_of_a_listed_store_is_the_same_merchant(client, stubs, woo, monkeypatch):
    monkeypatch.setenv(rail_router.A2A_RAIL_MERCHANTS_ENV, f"{WOO}:US")
    resp = await client.post(BASE, woo_body(merchant_domain=f"www.{WOO}"))
    assert resp.status_code == 202, resp.text
    assert woo.calls[0][0] == f"www.{WOO}" and woo.tierb == []


async def test_more_than_one_unit_is_refused_before_any_catalog_read(client, stubs, woo):
    resp = await client.post(BASE, woo_body(quantity=2))
    assert resp.status_code == 400 and error_of(resp) == "invalid_request"
    assert woo.calls == [] and stubs.catalog == [] and stubs.clicks == []
    await _nothing_written()


async def test_a_woo_variant_id_is_held_to_the_proven_product_id_without_the_shopify_resolver(client, stubs, woo):
    resp = await client.post(BASE, woo_body(variant_id=WOO_ID))
    assert resp.status_code == 202, resp.text
    assert woo.resolved == [] and woo.calls[0][2] is None and woo.selected == [WOO_ID]


async def test_a_woo_variant_id_that_is_not_the_proven_one_is_refused(client, stubs, woo):
    resp = await client.post(BASE, woo_body(variant_id="4712"))
    assert resp.status_code != 202 and error_of(resp) == "row_variant_unverified"
    assert woo.resolved == [] and stubs.clicks == []
    await _nothing_written()


@pytest.mark.parametrize("reason", ["row_variant_unverified", "row_price_ambiguous", "row_currency_mismatch"])
async def test_a_loader_refusal_writes_nothing(client, stubs, woo, reason):
    woo.refusal = reason
    resp = await client.post(BASE, woo_body())
    assert error_of(resp) == reason and stubs.clicks == []
    await _nothing_written()


async def test_our_price_still_binds_the_buyers_expected_price(client, stubs, woo):
    resp = await client.post(BASE, woo_body(expected_unit_price_minor=2199))
    assert error_of(resp) == "price_changed" and stubs.clicks == []
    await _nothing_written()


async def test_a_product_id_the_link_builder_refuses_writes_nothing(client, stubs, woo):
    woo.woo_id = "not-an-id"
    resp = await client.post(BASE, woo_body())
    assert error_of(resp) == "row_variant_unverified" and stubs.clicks == []
    await _nothing_written()


async def test_the_merchant_gates_before_the_branch_still_run(client, stubs, woo, monkeypatch):
    async def _disabled(**kw):
        raise reap_svc.PurchaseRefused("merchant_disabled")

    monkeypatch.setattr(reap_routes, "_refuse_if_merchant_disabled", _disabled)
    resp = await client.post(BASE, woo_body())
    assert error_of(resp) == "merchant_disabled" and woo.calls == []
    await _nothing_written()
