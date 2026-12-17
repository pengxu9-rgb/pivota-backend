"""A checkout example's `merchant_domain` + `product_url` round-trip through the product-URL lane.

Shared by the real SQLite and PostgreSQL collectors (test_sandbox_checkout_examples_url*.py). The seed,
catalog, proof and eligibility reads are real; only auth is fixture-controlled and the route suites'
network ban stays in force. The fixture is the selection-prepare suite's (one seed, one mirror product,
one variant, on `store.example`).
"""
from __future__ import annotations

import pytest

from db.database import database
from routes import sandbox_checkout_examples as examples
import services.merchant_item_resolver as merchant_item
from reap_selection_prepare_cases import (  # noqa: F401  (prepare_seed_cleanup is an autouse fixture)
    BASE, DOMAIN, PRODUCT, SEED, VARIANT, body, prepare_seed_cleanup, seed, unchanged_state,
)

PAGE = f"https://{DOMAIN}/products/lip-ink"


async def fields_for_seed():
    """What the examples route hands out for the fixture's seed row, read as the route reads it."""
    row = await database.fetch_one(
        "SELECT canonical_url, destination_url FROM external_product_seeds WHERE id=:id", {"id": SEED},
    )
    return await examples._store_page_fields(
        {"canonical_url": row["canonical_url"], "destination_url": row["destination_url"]},
        merchant_domain=DOMAIN, product_key=PRODUCT, variant_id=VARIANT,
    )


def url_body(fields):
    request = body(merchant_domain=fields["merchant_domain"], product_url=fields["product_url"])
    request.pop("product_key")
    return request


async def test_example_page_round_trips_through_prepare_to_the_same_product(client, monkeypatch):
    await seed(monkeypatch)
    fields = await fields_for_seed()
    assert fields == {"merchant_domain": DOMAIN, "product_url": PAGE}
    before = await unchanged_state()
    by_url = await client.post(BASE, json=url_body(fields))
    by_key = await client.post(BASE, json=body())
    assert by_url.status_code == 200, by_url.text
    assert by_url.json() == by_key.json()
    assert by_url.json()["selection"]["product_key"] == PRODUCT
    assert await unchanged_state() == before


async def test_canonical_page_wins_and_round_trips_through_prepare(client, monkeypatch):
    """The seed's `canonical_url` is its page, even beside a `destination_url` that is no product page;
    its query (here naming another variant), fragment and trailing slash are not handed out."""
    await seed(monkeypatch)
    await database.execute(
        "UPDATE external_product_seeds SET canonical_url=:canonical, destination_url=:destination WHERE id=:id",
        {"canonical": PAGE + "/?ref=feed&variant=1#reviews", "destination": f"https://{DOMAIN}/collections/x?utm=1",
         "id": SEED})
    fields = await fields_for_seed()
    assert fields == {"merchant_domain": DOMAIN, "product_url": PAGE}
    response = await client.post(BASE, json=url_body(fields))
    assert response.status_code == 200, response.text
    assert response.json()["selection"]["product_key"] == PRODUCT


@pytest.mark.parametrize("canonical,page", [
    (f"https://www.{DOMAIN}/products/lip-ink-canonical/", f"https://www.{DOMAIN}/products/lip-ink-canonical"),
    (f"https://{DOMAIN}:443/products/Lip-Ink-Canonical#x", f"https://{DOMAIN}/products/Lip-Ink-Canonical"),
])
async def test_another_canonical_spelling_resolves_to_the_same_product(client, monkeypatch, canonical, page):
    """The lane's resolver (what `prepare_purchase` runs first) maps the page handed out back to the product."""
    await seed(monkeypatch)
    await database.execute("UPDATE external_product_seeds SET canonical_url=:url WHERE id=:id",
                           {"url": canonical, "id": SEED})
    fields = await fields_for_seed()
    assert fields == {"merchant_domain": DOMAIN, "product_url": page}
    normalized = merchant_item.normalize_product_url(fields["product_url"], fields["merchant_domain"])
    merchant_item.check_url_variant(fields["product_url"], VARIANT)
    assert await merchant_item.resolve_product_key(normalized_url=normalized, market_country="US") == PRODUCT


async def add_live_product(product_key):
    await database.execute(
        "INSERT INTO catalog_products (product_key,merchant_id,platform,source_product_id,title,brand,source_domain,"
        "source_system,seed_kind) VALUES (:pk,'merch_other','shopify',:pk,'Other','Brand A',:domain,"
        "'shopify_ingest','self')",
        {"pk": product_key, "domain": DOMAIN},
    )


async def add_seed(seed_id, *, url=PAGE, attached=None, market="US"):
    await database.execute(
        "INSERT INTO external_product_seeds (id,status,domain,market,destination_url,attached_product_key,seed_data) "
        "VALUES (:id,'active',:domain,:market,:url,:pk,'{}')",
        {"id": seed_id, "domain": DOMAIN, "market": market, "url": url, "pk": attached},
    )


async def test_a_page_naming_two_records_is_not_handed_out(client, monkeypatch):
    await seed(monkeypatch)
    await add_live_product(PRODUCT + "-other")
    await add_seed("second-seed-same-page", attached=PRODUCT + "-other")
    assert await fields_for_seed() == {}
    response = await client.post(BASE, json=url_body({"merchant_domain": DOMAIN, "product_url": PAGE}))
    assert response.status_code != 200  # the lane refuses it too: never a pick


@pytest.mark.parametrize("change", [
    "UPDATE external_product_seeds SET market='SG'",            # the lane reads US seeds only
    "UPDATE external_product_seeds SET domain=NULL",            # placed by URL alone: not URL-reachable
    "UPDATE external_product_seeds SET domain='Store.Example'",  # writers lowercase; the lane fails closed
])
async def test_a_page_the_lane_cannot_resolve_is_not_handed_out(client, monkeypatch, change):
    await seed(monkeypatch)
    await database.execute(change)
    assert await fields_for_seed() == {}


@pytest.mark.parametrize("stored", [
    f"http://{DOMAIN}/products/lip-ink",
    f"https://{DOMAIN}:8443/products/lip-ink",
    f"https://uk.{DOMAIN}/products/lip-ink",
    f"https://{DOMAIN}/collections/all/products/lip-ink",
    f"https://{DOMAIN}/en-us/products/lip-ink",
    f"https://{DOMAIN}/",
    "https://buyer:pw" + chr(64) + f"{DOMAIN}/products/lip-ink",
])
async def test_another_page_shape_is_not_handed_out_and_reads_nothing(client, monkeypatch, stored):
    await seed(monkeypatch)
    await database.execute("UPDATE external_product_seeds SET destination_url=:url WHERE id=:id",
                           {"url": stored, "id": SEED})
    row = {"canonical_url": None, "destination_url": stored}

    async def forbidden(*args, **kwargs):
        raise AssertionError("an unusable page reached the resolver")

    monkeypatch.setattr(examples.merchant_item, "resolve_product_key", forbidden)
    assert await examples._store_page_fields(
        row, merchant_domain=DOMAIN, product_key=PRODUCT, variant_id=VARIANT) == {}
