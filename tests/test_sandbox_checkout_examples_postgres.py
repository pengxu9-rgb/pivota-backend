"""Read-only sandbox API against the checkout team's disposable PostgreSQL catalog."""
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi import FastAPI

from db.database import IS_POSTGRES, database
from routes.agent_auth import get_agent_context
from routes import sandbox_checkout_examples as examples
from tests.test_agent_commerce_reap_routes_postgres import (
    _env, _db, _no_network, _REAL_ASYNC_CLIENT, _Caller,  # noqa: F401
)
from tests.test_agent_commerce_reap_routes_postgres import client as prepare_client  # noqa: F401
from tests.reap_selection_prepare_cases import (
    seed, unchanged_state, edit_seed_snapshot, isolated_prepare_seed_table, respell_seed, SELLER, VARIANT,
    BASE as PREPARE, DOMAIN, PRODUCT,
)

pytestmark = pytest.mark.skipif(not IS_POSTGRES, reason="PostgreSQL sandbox only")
URL = "/agent/v2/commerce/purchases/sandbox/examples"
HEADERS = {"X-API-Key": "ak_test_" + "a" * 64}
SIGNATURE = "sig_" + "c" * 32


@pytest.fixture
async def client(monkeypatch, _db):
    monkeypatch.setenv("PIVOTA_ENV", "sandbox")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "pivota-sandbox")
    monkeypatch.setenv("REAP_AGENTIC_SIMULATE_CHECKOUT", "COMPLETED")
    monkeypatch.setenv("PAYMENT_ORCHESTRATOR_ENABLED", "1")
    monkeypatch.setenv("AGENT_PURCHASE_LEDGER_ENABLED", "1")
    monkeypatch.setenv("REAP_AGENTIC_CREATE_ENABLED", "1")
    app = FastAPI()
    app.include_router(examples.router)
    caller = _Caller()
    app.dependency_overrides[get_agent_context] = lambda: caller
    async with isolated_prepare_seed_table():
        await seed(monkeypatch)
        await database.execute("UPDATE catalog_products SET pivota_signature_id = :sig", {"sig": SIGNATURE})

        def proof(snapshot):
            observed = snapshot["shopify_cart_proof"]
            observed.update(scope="named_variant", currency="USD", live_variant_count=2, price_minor=1399,
                            price_source="products_js_v1", available=True, variant_title="Selected shade")
            snapshot["shopify_cart_variant_proofs"] = {VARIANT: dict(observed, scope="buyer_selected_variant")}

        await edit_seed_snapshot(proof)
        async with _REAL_ASYNC_CLIENT(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
            yield http, caller


async def test_exact_selected_price_proof_and_agent_scope_no_side_effects(client):
    http, caller = client
    before = await unchanged_state()
    reply = await http.get(URL, headers=HEADERS)
    assert reply.status_code == 200, reply.text
    assert reply.headers["Cache-Control"] == "no-store"
    assert reply.json() == {"sandbox": True, "examples": [{
        "merchant_id": SELLER, "product_id": SIGNATURE, "variant_id": VARIANT, "quantity": 1,
        "expected_unit_price_minor": 1399, "expected_currency": "USD", "title": "Lip Ink",
        "variant_title": "Selected shade",
        "merchant_domain": DOMAIN, "product_url": f"https://{DOMAIN}/products/lip-ink",
    }]}
    caller.can_access_merchant = lambda seller: False
    assert (await http.get(URL, headers=HEADERS)).json()["examples"] == []
    assert await unchanged_state() == before


@pytest.mark.parametrize("sql", [
    "UPDATE catalog_offers SET merchant_effective_price=13.98",
    "UPDATE catalog_offers SET availability='out_of_stock'",
    "UPDATE catalog_offers SET market='SG'",
    "UPDATE catalog_skus SET suppressed_at=now()",
    "UPDATE catalog_products SET suppressed_at=now()",
    "UPDATE catalog_products SET pivota_signature_id=NULL",
    "UPDATE tierb_cart_link_eligibility SET checked_at=now()-interval '90 days'",
    "UPDATE external_product_seeds SET status='inactive'",
])
async def test_unavailable_offer_omitted(client, sql):
    await database.execute(sql)
    reply = await client[0].get(URL, headers=HEADERS)
    assert reply.json() == {"sandbox": True, "examples": [], "reason": "no_verified_examples"}


@pytest.mark.parametrize("case", ["expired", "expiring", "future", "foreign", "moved", "unavailable", "mismatch"])
async def test_proof_refused(client, case):
    def change(snapshot):
        named = snapshot["shopify_cart_proof"]
        if case == "expired":
            named["checked_at"] = "2010-01-01T10:00:00+00:00"
        if case == "expiring":
            named["checked_at"] = (datetime.now(timezone.utc) - timedelta(days=7) + timedelta(minutes=5)).isoformat()
        if case == "future":
            named["checked_at"] = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        if case == "foreign":
            named["product_js_url"] = "https://another.example/products/lip-ink.js"
        if case == "moved":
            snapshot["variants"][0]["shopify_variant_id"] = "12345"
        if case == "unavailable":
            named["available"] = False
        selected = dict(named, scope="buyer_selected_variant")
        if case == "mismatch":
            selected["price_minor"] = 999
        snapshot["shopify_cart_variant_proofs"] = {VARIANT: selected}
    await edit_seed_snapshot(change)
    reply = await client[0].get(URL, headers=HEADERS)
    assert reply.status_code == 200
    assert reply.json()["examples"] == []


@pytest.mark.parametrize("pivota_env,hours,days,offered", [
    ("sandbox", None, 8, False),        # the 7-day default
    ("sandbox", "8760", 8, True),
    ("sandbox", "8760", 300, True),
    ("sandbox", "8760", 366, False),
    ("sandbox", "700", 40, False),      # the setting is a limit, not an off switch
])
async def test_an_older_proof_is_offered_and_prepared_only_inside_the_sandbox_window(
        client, prepare_client, monkeypatch, pivota_env, hours, days, offered):
    monkeypatch.setenv("PIVOTA_ENV", pivota_env)
    if hours is None:
        monkeypatch.delenv("SHOPIFY_CART_PROOF_MAX_AGE_HOURS", raising=False)
    else:
        monkeypatch.setenv("SHOPIFY_CART_PROOF_MAX_AGE_HOURS", hours)

    def age(snapshot):
        stamp = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        snapshot["shopify_cart_proof"]["checked_at"] = stamp
        snapshot["shopify_cart_variant_proofs"][VARIANT]["checked_at"] = stamp

    await edit_seed_snapshot(age)
    listed = (await client[0].get(URL, headers=HEADERS)).json()["examples"]
    assert bool(listed) is offered
    request = {"merchant_domain": DOMAIN, "product_url": f"https://{DOMAIN}/products/lip-ink", "variant_id": VARIANT,
               "quantity": 1, "market_country": "US", "item_source": "cart_link"}
    reply = await prepare_client.post(PREPARE, json=request)
    assert (reply.status_code == 200) is offered, reply.text
    # The same old proof and the same setting outside the sandbox: refused past 7 days.
    monkeypatch.setenv("PIVOTA_ENV", "staging")
    assert (await prepare_client.post(PREPARE, json=request)).status_code == 409


async def test_example_store_page_round_trips_through_prepare(client, prepare_client):
    """What a partner does with an example: prepare by `merchant_domain` + `product_url` + `variant_id`.
    The lane names this example's own product, variant and price."""
    http, _ = client
    example = (await http.get(URL, headers=HEADERS)).json()["examples"][0]
    request = {"merchant_domain": example["merchant_domain"], "product_url": example["product_url"],
               "variant_id": example["variant_id"], "quantity": example["quantity"],
               "market_country": "US", "item_source": "cart_link"}
    reply = await prepare_client.post(PREPARE, json=request)
    assert reply.status_code == 200, reply.text
    selection = reply.json()["selection"]
    assert selection["product_key"] == PRODUCT and selection["variant_id"] == example["variant_id"]
    assert selection["unit_price_minor"] == example["expected_unit_price_minor"]
    assert selection["currency"] == example["expected_currency"]
    signature = await database.fetch_val(
        "SELECT pivota_signature_id FROM catalog_products WHERE product_key=:pk", {"pk": selection["product_key"]})
    assert signature == example["product_id"]


async def test_example_kept_without_store_page_when_the_page_names_two_records(client):
    await database.execute(
        "INSERT INTO catalog_products (product_key,merchant_id,platform,source_product_id,title,brand,source_domain,"
        "source_system,seed_kind) VALUES (:pk,'merch_other','shopify',:pk,'Other','Brand A',:domain,"
        "'shopify_ingest','self')", {"pk": PRODUCT + "-other", "domain": DOMAIN})
    await database.execute(
        "INSERT INTO external_product_seeds (id,status,domain,market,destination_url,attached_product_key,seed_data) "
        "VALUES ('second-seed-same-page','active',:domain,'US',:url,:pk,'{}')",
        {"domain": DOMAIN, "url": f"https://{DOMAIN}/products/lip-ink", "pk": PRODUCT + "-other"})
    [example] = (await client[0].get(URL, headers=HEADERS)).json()["examples"]
    assert example["product_id"] == SIGNATURE
    assert "merchant_domain" not in example and "product_url" not in example


async def test_example_kept_without_store_page_for_another_page_shape(client):
    await database.execute(
        "UPDATE external_product_seeds SET canonical_url=:url", {"url": f"https://{DOMAIN}/collections/all/products/lip-ink"})
    [example] = (await client[0].get(URL, headers=HEADERS)).json()["examples"]
    assert example["variant_id"] == VARIANT
    assert "merchant_domain" not in example and "product_url" not in example


async def test_example_whose_host_is_not_its_merchant_key_is_kept_without_store_page(client):
    """The lane folds `www.` off the merchant_domain it is sent, so a store observed as `www.<domain>` is
    handed out without the pair, even with a store page on that very host. (The candidate read joins the
    product's host to an eligibility row as stored; the eligibility check itself reads the folded key, so
    both rows exist here.)"""
    www = "www." + DOMAIN
    await database.execute("UPDATE catalog_products SET source_domain=:www", {"www": www})
    await database.execute(
        "INSERT INTO tierb_cart_link_eligibility (shop_domain, market, verdict, retryable, checked_at)"
        " SELECT :www, market, verdict, retryable, checked_at FROM tierb_cart_link_eligibility WHERE shop_domain=:domain",
        {"www": www, "domain": DOMAIN})
    await respell_seed(domain=www, url_host=www)  # the seed's page and its proof on that very host

    def proofs_on_www(snapshot):
        for proof in [snapshot["shopify_cart_proof"], *snapshot["shopify_cart_variant_proofs"].values()]:
            proof["product_js_url"] = f"https://{www}/products/lip-ink.js"

    await edit_seed_snapshot(proofs_on_www)
    assert await database.fetch_val("SELECT destination_url FROM external_product_seeds") == f"https://{www}/products/lip-ink"
    [example] = (await client[0].get(URL, headers=HEADERS)).json()["examples"]
    assert (example["product_id"], example["variant_id"]) == (SIGNATURE, VARIANT)
    assert "merchant_domain" not in example and "product_url" not in example


@pytest.mark.parametrize("failure", [
    ("SELECT 1/0",),
    ("SET LOCAL statement_timeout = '20ms'", "SELECT pg_sleep(1)"),
], ids=["database_error", "statement_timeout"])
async def test_a_failed_store_page_read_keeps_the_example_and_the_snapshot(client, monkeypatch, caplog, failure):
    """Decided: a database error or timeout while checking the page omits the pair and keeps the example,
    never a 503. The failed read is rolled back to its savepoint: the snapshot answers the next read,
    with the route's own statement timeout."""
    async def fails(**kwargs):
        for sql in failure:
            await database.execute(sql)

    store_page_fields = examples._store_page_fields
    after = []

    async def then_read_on(*args, **kwargs):
        fields = await store_page_fields(*args, **kwargs)
        after.append(await database.fetch_val("SHOW statement_timeout"))
        return fields

    monkeypatch.setattr(examples.merchant_item, "resolve_product_key", fails)
    monkeypatch.setattr(examples, "_store_page_fields", then_read_on)
    with caplog.at_level("WARNING", logger=examples.logger.name):
        reply = await client[0].get(URL, headers=HEADERS)
    assert reply.status_code == 200, reply.text
    [example] = reply.json()["examples"]
    assert (example["product_id"], example["variant_id"]) == (SIGNATURE, VARIANT)
    assert "merchant_domain" not in example and "product_url" not in example
    assert after == ["3s"]
    messages = [r.getMessage() for r in caplog.records if r.name == examples.logger.name]
    assert len(messages) == 1 and messages[0].startswith("sandbox checkout example store page omitted (")
    assert DOMAIN not in messages[0] and "lip-ink" not in messages[0]
