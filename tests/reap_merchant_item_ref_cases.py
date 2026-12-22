"""A purchase that names the product by the MERCHANT's product URL instead of our `product_key`.

Shared by the real SQLite and PostgreSQL collectors (test_reap_merchant_item_ref*.py). The catalog, seed,
proof and eligibility reads are real; only auth is fixture-controlled and the route suites' network ban
stays in force. The fixture is the selection-prepare suite's (one seed, one mirror product, one variant).
"""
from __future__ import annotations

import json

import pytest

from db.database import IS_POSTGRES, database
from db import reap_agentic_ledger as ledger
import routes.agent_commerce_reap as reap
import services.merchant_item_resolver as merchant_item
import services.reap_agentic_purchase as svc
from reap_selection_prepare_cases import (  # noqa: F401  (prepare_seed_cleanup is an autouse fixture)
    BASE, DOMAIN, PRODUCT, SEED, SKU, VARIANT, body, create_body, error, prepare_seed_cleanup, seed,
    unchanged_state,
)

URL = f"https://{DOMAIN}/products/lip-ink"
#: The fixture's store host spelled in mixed case (the shared fixture owns the host; nothing here spells it).
MIXED = DOMAIN.title()
CREATE = "/agent/v2/commerce/reap/purchases"
DOOR = "/agent/v2/commerce/purchases"


def url_body(url=URL, **changes):
    request = body(**changes)
    request.pop("product_key")
    request["product_url"] = url
    return request


def url_create_body(witness, key, url=URL):
    request = create_body(witness, key, by="variant_id")
    request.pop("product_key")
    request["product_url"] = url
    return request


async def add_product(product_key, *, suppressed=False, source_system="shopify_ingest", source_ref=None):
    await database.execute(
        "INSERT INTO catalog_products (product_key,merchant_id,platform,source_product_id,title,brand,source_domain,"
        "source_system,source_ref,seed_kind,suppression_reason) VALUES (:pk,'merch_other','shopify',:pk,'Other',"
        "'Brand A',:domain,:source,:ref,'self',:reason)",
        {"pk": product_key, "domain": DOMAIN, "source": source_system, "ref": source_ref,
         "reason": "test_suppressed" if suppressed else None},
    )


async def add_seed(seed_id, *, url=URL, attached=None, market="US", domain=DOMAIN):
    await database.execute(
        "INSERT INTO external_product_seeds (id,status,domain,market,destination_url,attached_product_key,seed_data) "
        "VALUES (:id,'active',:domain,:market,:url,:pk,'{}')",
        {"id": seed_id, "domain": domain, "market": market, "url": url, "pk": attached},
    )


def pilot_scope(agent_id, product_key):
    """A complete pilot scope (every key the scope reader requires) for this fixture's store."""
    return json.dumps({"agent_ids": [agent_id], "merchant_domains": [DOMAIN], "markets": ["US"],
                       "product_keys": [product_key], "quantities": [1], "variant_keys": ["shopify:" + VARIANT],
                       "currency": "USD", "max_total_minor": 100000})


def forbid_sql(patches):
    async def forbidden(*args, **kwargs):
        raise AssertionError("an invalid product_url reached SQL")
    for name in ("fetch_one", "fetch_all", "fetch_val", "execute"):
        patches.setattr(database, name, forbidden)


# ── prepare ──────────────────────────────────────────────────────────────────────────────────────


async def test_prepare_by_product_url_is_exactly_the_product_key_witness(client, monkeypatch):
    await seed(monkeypatch)
    before = await unchanged_state()
    by_key = await client.post(BASE, json=body())
    by_url = await client.post(BASE, json=url_body())
    assert by_key.status_code == 200 and by_url.status_code == 200, by_url.text
    assert by_url.json() == by_key.json()
    assert by_url.json()["selection"]["product_key"] == PRODUCT
    assert await unchanged_state() == before


@pytest.mark.parametrize("spelling", [
    f"https://www.{DOMAIN}/products/lip-ink",
    f"https://{DOMAIN}/products/lip-ink/",
    f"HTTPS://{MIXED}/products/Lip-Ink?variant={VARIANT}#reviews",
    f"http://{DOMAIN}/products/lip-ink",
    f"https://{DOMAIN}:443/products/lip-ink",
])
async def test_prepare_resolves_every_spelling_of_the_same_page(client, monkeypatch, spelling):
    await seed(monkeypatch)
    response = await client.post(BASE, json=url_body(spelling))
    assert response.status_code == 200, response.text
    assert response.json()["selection"]["product_key"] == PRODUCT


@pytest.mark.parametrize("bad", [
    "https://other-store.example/products/lip-ink",       # another store
    f"https://uk.{DOMAIN}/products/lip-ink",           # a subdomain is another store
    f"https://{DOMAIN}.evil.example/products/lip-ink",  # a lookalike
    "https://127.0.0.1/products/lip-ink",                  # an IP literal
    f"https://{DOMAIN}/",                               # no product page
    f"https://{DOMAIN}",
    f"ftp://{DOMAIN}/products/lip-ink",
    f"{DOMAIN}/products/lip-ink",
    "https://buyer:pw" + chr(64) + f"{DOMAIN}/products/lip-ink",  # userinfo
    f"https://{DOMAIN}:8443/products/lip-ink",          # a non-default port
    f"https://{DOMAIN}/products/lip ink",               # whitespace inside
    f"https://{DOMAIN}/products/lip-ink\u0000",         # NUL
    f"https://{DOMAIN}/products/lip\u200b-ink",         # zero-width space (a format character)
    f"\u00a0https://{DOMAIN}/products/lip-ink",         # NBSP, never silently trimmed
    f" https://{DOMAIN}/products/lip-ink",              # leading space, never silently trimmed
    f"https://{DOMAIN}/products/lip-ink\u00e9",         # raw non-ASCII (Python and SQL fold it apart)
    f"https://{DOMAIN}/" + "a" * 2100,                  # longer than the cap
])
async def test_prepare_refuses_an_unusable_product_url_before_any_sql(client, monkeypatch, bad):
    monkeypatch.setenv("REAP_AGENTIC_CART_LINK_ENABLED", "1")
    with monkeypatch.context() as patches:
        forbid_sql(patches)
        response = await client.post(BASE, json=url_body(bad))
    assert response.status_code == 400, response.text
    assert error(response) == "invalid_request"


@pytest.mark.parametrize("shape", ["both", "neither", "not_a_string"])
async def test_prepare_needs_exactly_one_product_selector(client, monkeypatch, shape):
    monkeypatch.setenv("REAP_AGENTIC_CART_LINK_ENABLED", "1")
    request = url_body()
    if shape == "both":
        request["product_key"] = PRODUCT
    elif shape == "neither":
        request.pop("product_url")
    else:
        request["product_url"] = 12345
    with monkeypatch.context() as patches:
        forbid_sql(patches)
        response = await client.post(BASE, json=request)
    assert response.status_code == 400 and error(response) == "invalid_request", response.text


async def test_a_page_with_no_seed_is_row_not_found(client, monkeypatch):
    await seed(monkeypatch)
    response = await client.post(BASE, json=url_body(f"https://{DOMAIN}/products/another-thing"))
    assert response.status_code == 409 and error(response) == "row_not_found", response.text


async def test_a_seed_of_another_market_is_not_this_buyers_product(client, monkeypatch):
    await seed(monkeypatch)
    # Eligible in SG too, so the request passes the merchant gates and reaches resolution.
    await database.execute("INSERT INTO tierb_cart_link_eligibility (shop_domain,market,verdict,checked_at) "
                           "VALUES (:d,'SG','ELIGIBLE',CURRENT_TIMESTAMP)", {"d": DOMAIN})
    response = await client.post(BASE, json=url_body(market_country="SG"))
    assert response.status_code == 409 and error(response) == "row_not_found", response.text


@pytest.mark.parametrize("wildcard_path", ["/products/lip_ink", "/products/lip%ink", "/products/lip!ink"])
async def test_like_wildcards_in_the_path_are_literal(client, monkeypatch, wildcard_path):
    """`_` and `%` are SQL LIKE wildcards: unescaped, `lip_ink` would match the stored `lip-ink`."""
    await seed(monkeypatch)
    response = await client.post(BASE, json=url_body(f"https://{DOMAIN}" + wildcard_path))
    assert response.status_code == 409 and error(response) == "row_not_found", response.text


async def test_a_page_whose_seeds_name_two_products_is_ambiguous_never_a_pick(client, monkeypatch):
    await seed(monkeypatch)
    await add_product(PRODUCT + "-twin")
    await add_seed("twin-seed", attached=PRODUCT + "-twin")
    response = await client.post(BASE, json=url_body())
    assert response.status_code == 409 and error(response) == "product_ambiguous", response.text


async def test_two_seeds_of_one_page_naming_one_product_resolve(client, monkeypatch):
    await seed(monkeypatch)
    await add_seed("second-seed-same-product", attached=PRODUCT)
    response = await client.post(BASE, json=url_body())
    assert response.status_code == 200, response.text
    assert response.json()["selection"]["product_key"] == PRODUCT


async def test_a_suppressed_attachment_names_nothing_and_never_falls_back_to_the_mirror(client, monkeypatch):
    """The catalog withdrew the attached product; the seed's mirror (PRODUCT) must not bring it back."""
    await seed(monkeypatch)  # PRODUCT is SEED's mirror (source_ref = SEED)
    await add_product("prod::suppressed", suppressed=True)
    await database.execute(
        "UPDATE external_product_seeds SET attached_product_key='prod::suppressed' WHERE id=:id", {"id": SEED})
    response = await client.post(BASE, json=url_body())
    assert response.status_code == 409 and error(response) == "row_not_found", response.text
    # At the resolver itself too (the catalog load downstream would also refuse a suppressed product).
    normalized = merchant_item.normalize_product_url(URL, DOMAIN)
    with pytest.raises(svc.PurchaseRefused) as refused:
        await merchant_item.resolve_product_key(normalized_url=normalized, market_country="US")
    assert refused.value.reason == "row_not_found"


async def test_an_unattached_seed_names_nothing_even_with_a_live_mirror(monkeypatch):
    """The lane buys a mirror only when its seed is attached to it, so an unattached seed's mirror is not
    an answer (the reviewer's probe: prepare by URL then refused `row_variant_unverified`)."""
    await seed(monkeypatch)  # PRODUCT is SEED's mirror (source_ref = SEED)
    await database.execute(
        "UPDATE external_product_seeds SET attached_product_key=NULL WHERE id=:id", {"id": SEED})
    normalized = merchant_item.normalize_product_url(URL, DOMAIN)
    with pytest.raises(svc.PurchaseRefused) as refused:
        await merchant_item.resolve_product_key(normalized_url=normalized, market_country="US")
    assert refused.value.reason == "row_not_found"


async def test_a_seed_matched_by_its_canonical_url_resolves(monkeypatch):
    await seed(monkeypatch)
    await database.execute(
        f"UPDATE external_product_seeds SET canonical_url='https://{DOMAIN}/products/lip-ink-canonical', "
        f"destination_url='https://{DOMAIN}/collections/x?utm=1' WHERE id=:id", {"id": SEED})
    normalized = merchant_item.normalize_product_url(f"https://{DOMAIN}/products/lip-ink-canonical", DOMAIN)
    assert await merchant_item.resolve_product_key(normalized_url=normalized, market_country="US") == PRODUCT


async def test_a_seed_that_spells_its_store_www_is_found(monkeypatch):
    await seed(monkeypatch)
    await database.execute(
        "UPDATE external_product_seeds SET domain=:d WHERE id=:id", {"d": "www." + DOMAIN, "id": SEED})
    normalized = merchant_item.normalize_product_url(URL, DOMAIN)
    assert await merchant_item.resolve_product_key(normalized_url=normalized, market_country="US") == PRODUCT


async def test_the_path_match_is_anchored_so_a_longer_page_never_crowds_the_cap(monkeypatch):
    """`/products/lip-ink` must not read `/products/lip-ink-mini`: unanchored, that second seed would fill
    a cap of one and answer `product_ambiguous` for a page with exactly one seed."""
    await seed(monkeypatch)
    await add_product(PRODUCT + "-mini")
    await add_seed("mini-seed", url=f"https://{DOMAIN}/products/lip-ink-mini", attached=PRODUCT + "-mini")
    monkeypatch.setattr(merchant_item, "MAX_SEED_CANDIDATES", 1)
    normalized = merchant_item.normalize_product_url(URL, DOMAIN)
    assert await merchant_item.resolve_product_key(normalized_url=normalized, market_country="US") == PRODUCT


async def test_inactive_seeds_and_seeds_of_another_store_are_not_read(client, monkeypatch):
    await seed(monkeypatch)
    await add_product(PRODUCT + "-other-store")
    await add_seed("other-store-seed", attached=PRODUCT + "-other-store", domain="other-store.example",
                   url="https://other-store.example/products/lip-ink")
    await add_product(PRODUCT + "-retired")
    await add_seed("retired-seed", attached=PRODUCT + "-retired")
    await database.execute("UPDATE external_product_seeds SET status='inactive' WHERE id='retired-seed'")
    response = await client.post(BASE, json=url_body())
    assert response.status_code == 200, response.text
    assert response.json()["selection"]["product_key"] == PRODUCT


# ── the resolver itself ─────────────────────────────────────────────────────────────────────────


async def test_a_live_attachment_wins_over_the_mirror(monkeypatch):
    await seed(monkeypatch)
    await add_product("prod::enriched")
    await database.execute(
        "UPDATE external_product_seeds SET attached_product_key='prod::enriched' WHERE id=:id", {"id": SEED})
    normalized = merchant_item.normalize_product_url(URL, DOMAIN)
    assert await merchant_item.resolve_product_key(normalized_url=normalized, market_country="US") == "prod::enriched"


async def test_a_read_that_fills_the_candidate_cap_is_refused_not_trusted(monkeypatch):
    await seed(monkeypatch)
    await add_seed("cap-seed", attached=PRODUCT)
    monkeypatch.setattr(merchant_item, "MAX_SEED_CANDIDATES", 1)
    normalized = merchant_item.normalize_product_url(URL, DOMAIN)
    with pytest.raises(svc.PurchaseRefused) as refused:
        await merchant_item.resolve_product_key(normalized_url=normalized, market_country="US")
    assert refused.value.reason == "product_ambiguous"


# ── create, replay, recovery ────────────────────────────────────────────────────────────────────


async def test_create_by_product_url_buys_our_record_and_replays_without_resolving(client, monkeypatch):
    await seed(monkeypatch)
    witness = (await client.post(BASE, json=url_body())).json()["selection"]
    original = url_create_body(witness, "by-url-original")
    created = await client.post(CREATE, json=original)
    assert created.status_code == 202, created.text
    row = dict(await database.fetch_one("SELECT * FROM reap_agentic_purchases"))
    assert row["product_key"] == PRODUCT and row["variant_key"] == "shopify:" + VARIANT
    assert "lip-ink" not in str(row.get("cart_url") or "").split("/cart/")[-1]

    # KEY FIRST: a retry replays the original even when today's catalog could no longer resolve the URL.
    async def unresolvable(**kwargs):
        raise AssertionError("a replay resolved the product URL")
    monkeypatch.setattr(merchant_item, "resolve_product_key", unresolvable)
    again = await client.post(CREATE, json=original)
    assert again.status_code == 202 and again.json()["purchase_id"] == created.json()["purchase_id"], again.text

    # The same key with the product named by its catalog key is a DIFFERENT request.
    by_key = create_body(witness, "by-url-original", by="variant_id")
    conflict = await client.post(CREATE, json=by_key)
    assert conflict.status_code == 409 and error(conflict) == "idempotency_conflict", conflict.text

    # Recovery is read-only and never resolves; it finds the attempt by the URL fingerprint.
    monkeypatch.setenv("REAP_AGENTIC_CREATE_ENABLED", "0")
    recovered = await client.post(CREATE + "/recover", json=original)
    assert recovered.status_code == 200, recovered.text
    assert recovered.json()["id"] == created.json()["purchase_id"]
    assert await database.fetch_val("SELECT COUNT(*) FROM reap_agentic_purchases") == 1


async def test_create_refuses_a_product_url_on_the_variant_lane_before_any_sql(client, monkeypatch):
    await seed(monkeypatch)
    witness = (await client.post(BASE, json=body())).json()["selection"]
    request = url_create_body(witness, "variant-lane-url")
    request["item_source"] = "reap_variant"
    request.pop("variant_id")
    with monkeypatch.context() as patches:
        forbid_sql(patches)
        response = await client.post(CREATE, json=request)
    assert response.status_code == 400 and error(response) == "invalid_request", response.text


@pytest.fixture
def door_mounted(prepare_auth_app):
    """The rail-neutral door on this collector's app: the SQLite arm's is the real app (mounted already);
    the PostgreSQL arm's is the Reap router alone, so the door is added for this test and removed after."""
    import routes.agent_commerce_purchases as unified
    paths = {getattr(r, "path", None) for r in prepare_auth_app.router.routes}
    added = []
    if DOOR not in paths:
        before = list(prepare_auth_app.router.routes)
        prepare_auth_app.include_router(unified.router)
        added = [r for r in prepare_auth_app.router.routes if r not in before]
    yield
    for r in added:
        prepare_auth_app.router.routes.remove(r)


async def test_both_doors_fingerprint_a_product_url_request_identically(client, monkeypatch, door_mounted):
    """One key is one attempt on either rail: the rail-neutral door and the Reap route must hash a URL
    request byte-for-byte alike, or a retry through the other door would be an `idempotency_conflict`."""
    await seed(monkeypatch)
    witness = (await client.post(BASE, json=url_body())).json()["selection"]
    request = url_create_body(witness, "both-doors")
    seen = []

    async def capture(**kwargs):
        seen.append(kwargs["request_hash"])
        raise svc.PurchaseRefused("idempotency_conflict")
    monkeypatch.setattr(reap, "_replayed_purchase_id", capture)
    monkeypatch.setenv("PAYMENT_ORCHESTRATOR_ENABLED", "1")
    monkeypatch.setenv("AGENT_PURCHASE_LEDGER_ENABLED", "1")
    door = await client.post(DOOR, json=request)
    assert error(door) == "idempotency_conflict" and len(seen) == 1, door.text
    route = await client.post(CREATE, json=request)
    assert error(route) == "idempotency_conflict", route.text
    assert len(seen) == 2 and seen[0] == seen[1]
    by_key = create_body(witness, "both-doors", by="variant_id")
    await client.post(CREATE, json=by_key)
    assert seen[2] != seen[0]


async def test_the_door_resolves_a_product_url_before_opening_on_the_a2a_rail(client, monkeypatch, door_mounted):
    """The A2A rail opens in the door itself (Reap re-reads the raw body): its catalog load must be handed
    OUR record's key, resolved after the replay lookup and the merchant gates, never the URL and never None."""
    from services.payment_orchestration import router as rail_router

    await seed(monkeypatch)
    witness = (await client.post(BASE, json=url_body())).json()["selection"]
    monkeypatch.setenv("PAYMENT_ORCHESTRATOR_ENABLED", "1")
    monkeypatch.setenv("AGENT_PURCHASE_LEDGER_ENABLED", "1")
    monkeypatch.setattr(rail_router, "choose_rail", lambda **kwargs: rail_router.RailChoice(
        rail="a2a", basis="orchestrator_selected_rail"))
    loaded = {}

    async def stop_at_the_load(**kwargs):
        loaded.update(kwargs)
        raise svc.PurchaseRefused("row_unpriced")
    monkeypatch.setattr(reap, "_load_cart_link_item", stop_at_the_load)
    response = await client.post(DOOR, json=url_create_body(witness, "door-a2a"))
    assert error(response) == "row_unpriced", response.text
    assert loaded["product_key"] == PRODUCT


async def test_an_unescaped_wildcard_never_widens_the_candidate_read(monkeypatch):
    """`%` in the caller's path must be literal in SQL too, not only in the exact comparison: a wildcard
    that widened the read past the cap would answer `product_ambiguous` for a page with no seed at all."""
    await seed(monkeypatch)
    await add_seed("wild-a", url=f"https://{DOMAIN}/products/aaa-1", attached=PRODUCT)
    await add_seed("wild-b", url=f"https://{DOMAIN}/products/aaa-2", attached=PRODUCT)
    monkeypatch.setattr(merchant_item, "MAX_SEED_CANDIDATES", 1)
    normalized = merchant_item.normalize_product_url(f"https://{DOMAIN}/products/aaa%", DOMAIN)
    with pytest.raises(svc.PurchaseRefused) as refused:
        await merchant_item.resolve_product_key(normalized_url=normalized, market_country="US")
    assert refused.value.reason == "row_not_found"


def test_a_url_fingerprint_differs_from_the_same_string_sent_as_a_product_key(monkeypatch):
    """The versioned prefix keeps a URL request apart from a `product_key` equal to its normalised URL, and a
    key (or a sku key) spelled with a fingerprint prefix is refused, so no key request hashes like a URL or
    `variant_id` one."""
    from types import SimpleNamespace
    monkeypatch.setenv("REAP_AGENTIC_CART_LINK_ENABLED", "1")
    cart = dict(item_source="cart_link")
    normalized = merchant_item.normalize_product_url(URL, DOMAIN)
    by_url = reap._product_selector(SimpleNamespace(product_url=URL, product_key=None, variant_id=VARIANT, **cart), DOMAIN)
    by_key = reap._product_selector(SimpleNamespace(product_url=None, product_key=normalized, **cart), DOMAIN)
    assert by_url[1] == "product_url:v1:" + normalized and by_url[1] != by_key[1]
    assert (by_url[0], by_url[2]) == (None, normalized) and by_key[0] == normalized
    for spelled in (by_url[1], "product_url:" + normalized):
        with pytest.raises(svc.PurchaseRefused) as refused:
            reap._product_selector(SimpleNamespace(product_url=None, product_key=spelled, **cart), DOMAIN)
        assert refused.value.reason == "invalid_request"
    with pytest.raises(svc.PurchaseRefused) as refused:
        reap._variant_selector(SimpleNamespace(variant_id=None, variant_key="variant_id:" + VARIANT, **cart))
    assert refused.value.reason == "invalid_request"


async def test_a_product_key_spelled_as_a_url_fingerprint_never_replays_the_url_purchase(client, monkeypatch):
    """The reviewer's repro: under one idempotency key, a URL create then a key create spelled
    `product_url:<normalised>` replayed the URL purchase. It is refused before any lookup."""
    await seed(monkeypatch)
    witness = (await client.post(BASE, json=url_body())).json()["selection"]
    created = await client.post(CREATE, json=url_create_body(witness, "spelled-as-url"))
    assert created.status_code == 202, created.text
    spelled = create_body(witness, "spelled-as-url", by="variant_id")
    spelled["product_key"] = merchant_item.PRODUCT_URL_HASH_PREFIX + merchant_item.normalize_product_url(URL, DOMAIN)
    with monkeypatch.context() as patches:
        forbid_sql(patches)
        response = await client.post(CREATE, json=spelled)
    assert response.status_code == 400 and error(response) == "invalid_request", response.text



# ── the merchant gates come before any resolution (review P2) ───────────────────────────────────


def forbid_resolution(monkeypatch):
    async def forbidden(**kwargs):
        raise AssertionError("the product URL was resolved before the merchant gates")
    monkeypatch.setattr(merchant_item, "resolve_product_key", forbidden)


async def test_prepare_for_a_merchant_we_never_enabled_is_refused_like_a_key_request(client, monkeypatch):
    await seed(monkeypatch)
    await database.execute("DELETE FROM tierb_cart_link_eligibility")
    by_key = await client.post(BASE, json=body())
    forbid_resolution(monkeypatch)
    by_url = await client.post(BASE, json=url_body())
    assert by_key.status_code == by_url.status_code == 409
    assert error(by_key) == error(by_url) == "merchant_not_eligible", by_url.text


async def test_create_for_a_merchant_we_never_enabled_is_refused_like_a_key_request(client, monkeypatch):
    await seed(monkeypatch)
    witness = (await client.post(BASE, json=url_body())).json()["selection"]
    await database.execute("DELETE FROM tierb_cart_link_eligibility")
    forbid_resolution(monkeypatch)
    response = await client.post(CREATE, json=url_create_body(witness, "never-enabled"))
    assert response.status_code == 409 and error(response) == "merchant_not_eligible", response.text


async def test_a_pilot_that_excludes_the_agent_refuses_before_any_resolution(client, monkeypatch):
    await seed(monkeypatch)
    witness = (await client.post(BASE, json=url_body())).json()["selection"]
    monkeypatch.setenv("REAP_AGENTIC_PILOT_SCOPE", pilot_scope("agent_not_this_one", PRODUCT))
    forbid_resolution(monkeypatch)
    for path, request in ((BASE, url_body()), (CREATE, url_create_body(witness, "pilot-agent"))):
        response = await client.post(path, json=request)
        # A pilot refusal answers as the dark rail does (the route never tells a prober who is enrolled).
        assert response.status_code == 404 and error(response) == "not_available_on_this_rail", response.text


async def test_a_pilot_that_lists_another_product_refuses_the_resolved_one(client, monkeypatch, prepare_auth_agent):
    await seed(monkeypatch)
    witness = (await client.post(BASE, json=url_body())).json()["selection"]
    monkeypatch.setenv("REAP_AGENTIC_PILOT_SCOPE", pilot_scope(prepare_auth_agent, "prod::some-other-product"))
    real = merchant_item.resolve_product_key
    calls = []

    async def spy(**kwargs):
        calls.append(kwargs)
        return await real(**kwargs)
    monkeypatch.setattr(merchant_item, "resolve_product_key", spy)

    async def no_load(**kwargs):
        raise AssertionError("an out-of-pilot product reached the catalog load")
    monkeypatch.setattr(reap, "_load_cart_link_item", no_load)
    for path, request in ((BASE, url_body()), (CREATE, url_create_body(witness, "pilot-product"))):
        before = len(calls)
        response = await client.post(path, json=request)
        assert response.status_code == 404 and error(response) == "not_available_on_this_rail", response.text
        assert len(calls) == before + 1  # refused on the RESOLVED key, after the pre-check passed
    assert await database.fetch_val("SELECT COUNT(*) FROM reap_agentic_purchases") == 0


def test_a_pilot_pre_check_that_names_a_product_is_refused():
    with pytest.raises(svc.PurchaseRefused) as refused:
        svc.enforce_pilot_scope(agent_id="a", merchant_domain=DOMAIN, market_country="US",
                                product_key=PRODUCT, quantity=1, resolved=False, product_pending=True)
    assert refused.value.reason == "invalid_request"


# ── resume (review P2: untested) ────────────────────────────────────────────────────────────────


async def test_a_purchase_made_by_product_url_resumes_by_resolving_the_url_again(client, monkeypatch):
    await seed(monkeypatch)
    witness = (await client.post(BASE, json=url_body())).json()["selection"]
    original = url_create_body(witness, "by-url-resume")
    created = await client.post(CREATE, json=original)
    assert created.status_code == 202, created.text
    pid = created.json()["purchase_id"]
    aged = ("clock_timestamp()-INTERVAL '1000 seconds'" if IS_POSTGRES else "datetime('now','-1000 seconds')")
    await database.execute(f"UPDATE reap_agentic_purchases SET created_at={aged} WHERE id=:id", {"id": pid})
    assert await ledger.scrub_reconciling_purchase_pii() == [pid]
    resumed = await client.post(CREATE + f"/{pid}/resume", json=original)
    assert resumed.status_code == 200, resumed.text
    assert (await ledger.get_purchase_internal(pid))["contact_revision"] == 1


async def test_a_url_resume_whose_page_now_names_another_record_is_a_changed_selection(client, monkeypatch):
    await seed(monkeypatch)
    witness = (await client.post(BASE, json=url_body())).json()["selection"]
    original = url_create_body(witness, "by-url-resume-moved")
    created = await client.post(CREATE, json=original)
    assert created.status_code == 202, created.text
    pid = created.json()["purchase_id"]
    aged = ("clock_timestamp()-INTERVAL '1000 seconds'" if IS_POSTGRES else "datetime('now','-1000 seconds')")
    await database.execute(f"UPDATE reap_agentic_purchases SET created_at={aged} WHERE id=:id", {"id": pid})
    assert await ledger.scrub_reconciling_purchase_pii() == [pid]
    before = dict(await ledger.get_purchase_internal(pid))
    moved = PRODUCT + "-moved"
    # The page now names another record (the resolver's answer), and that record WOULD load as the same
    # variant at the same price (its reads are answered from the original's, whose seed proof still holds),
    # so the only thing that stands between it and a resumed purchase is the row compare.
    resolved = []

    async def resolves_to_the_moved_record(**kwargs):
        resolved.append(kwargs["normalized_url"])
        return moved
    monkeypatch.setattr(merchant_item, "resolve_product_key", resolves_to_the_moved_record)
    real_load, real_variant = reap._load_cart_link_item, reap._resolve_selected_variant_key
    seen = []

    async def load_as_original(**kwargs):
        seen.append(kwargs["product_key"])
        return await real_load(**{**kwargs, "product_key": PRODUCT})

    async def variant_as_original(**kwargs):
        return await real_variant(**{**kwargs, "product_key": PRODUCT})
    monkeypatch.setattr(reap, "_load_cart_link_item", load_as_original)
    monkeypatch.setattr(reap, "_resolve_selected_variant_key", variant_as_original)
    resumed = await client.post(CREATE + f"/{pid}/resume", json=original)
    assert resumed.status_code == 409 and error(resumed) == "resume_selection_changed", resumed.text
    assert seen == [moved] and resolved == [merchant_item.normalize_product_url(URL, DOMAIN)]
    after = dict(await ledger.get_purchase_internal(pid))
    assert after["contact_revision"] == before["contact_revision"]
    assert after["product_key"] == PRODUCT and after["state"] == before["state"]


# ── review 2: the URL's variant, the seed's page, the left side of the match, retries ───────────


async def test_a_url_create_must_name_its_variant_and_the_urls_variant_must_be_it(client, monkeypatch):
    """The reviewer's P2 repro: a variant-grain seed (`?variant=A`) and a caller's `?variant=999` with no
    `variant_id` bought A. Every such body is now refused before any SQL; the agreeing one buys exactly it."""
    await seed(monkeypatch)
    await database.execute("UPDATE external_product_seeds SET destination_url=:u WHERE id=:id",
                           {"u": URL + "?variant=" + VARIANT, "id": SEED})
    await add_seed("variant-999-seed", url=URL + "?variant=999")
    witness = (await client.post(BASE, json=url_body())).json()["selection"]

    no_variant = url_create_body(witness, "url-no-variant", url=URL + "?variant=999")
    no_variant.pop("variant_id")
    disagreeing = url_create_body(witness, "url-disagrees", url=URL + "?variant=111")
    repeated = url_create_body(witness, "url-repeated", url=URL + "?variant=" + VARIANT + "&variant=111")
    cased = url_create_body(witness, "url-cased", url=URL + "?Variant=111")
    bare = url_create_body(witness, "url-bare", url=URL)
    bare.pop("variant_id")
    for request in (no_variant, disagreeing, repeated, cased, bare):
        with monkeypatch.context() as patches:
            forbid_sql(patches)
            response = await client.post(CREATE, json=request)
        assert response.status_code == 400 and error(response) == "invalid_request", (request["product_url"], response.text)
    with monkeypatch.context() as patches:
        forbid_sql(patches)
        prepared = await client.post(BASE, json=url_body(URL + "?variant=111"))
    assert prepared.status_code == 400 and error(prepared) == "invalid_request", prepared.text
    assert await database.fetch_val("SELECT COUNT(*) FROM reap_agentic_purchases") == 0

    agreeing = await client.post(CREATE, json=url_create_body(witness, "url-agrees", url=URL + "?variant=" + VARIANT))
    assert agreeing.status_code == 202, agreeing.text
    row = dict(await database.fetch_one("SELECT * FROM reap_agentic_purchases"))
    assert row["product_key"] == PRODUCT and row["variant_key"] == "shopify:" + VARIANT


async def test_a_destination_beside_a_different_canonical_page_is_not_the_seeds_page(client, monkeypatch):
    """The lane's page of a seed is `canonical_url` else `destination_url`; a destination that sits beside
    another canonical page names nothing."""
    await seed(monkeypatch)
    await database.execute(
        "UPDATE external_product_seeds SET canonical_url=:c, destination_url=:d WHERE id=:id",
        {"c": URL, "d": f"https://{DOMAIN}/products/a-different-page", "id": SEED})
    response = await client.post(BASE, json=url_body(f"https://{DOMAIN}/products/a-different-page"))
    assert response.status_code == 409 and error(response) == "row_not_found", response.text
    assert (await client.post(BASE, json=url_body())).json()["selection"]["product_key"] == PRODUCT


async def test_an_empty_canonical_url_falls_back_to_the_destination(monkeypatch):
    await seed(monkeypatch)
    await database.execute("UPDATE external_product_seeds SET canonical_url='' WHERE id=:id", {"id": SEED})
    normalized = merchant_item.normalize_product_url(URL, DOMAIN)
    assert await merchant_item.resolve_product_key(normalized_url=normalized, market_country="US") == PRODUCT


async def test_the_left_side_of_the_match_is_the_whole_host_and_path(client, monkeypatch):
    """SQL anchors the path on its right only; the exact compare carries the left. A seed one folder deeper
    (`/en-gb/products/lip-ink`) under the same store, attached to another product, is not this page."""
    await seed(monkeypatch)
    await add_product(PRODUCT + "-gb")
    await add_seed("gb-seed", url=f"https://{DOMAIN}/en-gb/products/lip-ink", attached=PRODUCT + "-gb")
    response = await client.post(BASE, json=url_body())
    assert response.status_code == 200, response.text
    assert response.json()["selection"]["product_key"] == PRODUCT


async def test_a_seed_with_no_or_an_unlowered_domain_is_not_read(client, monkeypatch):
    """Documented fail-closed rule: the storefront filter is the indexed `domain`, so a seed placed by its URL
    alone (NULL domain) or with an upper-case one is not a candidate, even at this exact page."""
    await seed(monkeypatch)
    await add_product(PRODUCT + "-nodomain")
    await add_seed("nodomain-seed", attached=PRODUCT + "-nodomain", domain=None)
    await add_product(PRODUCT + "-upper")
    await add_seed("upper-seed", attached=PRODUCT + "-upper", domain=DOMAIN.upper())
    response = await client.post(BASE, json=url_body())
    assert response.status_code == 200, response.text
    assert response.json()["selection"]["product_key"] == PRODUCT


async def test_a_retry_with_another_spelling_of_the_same_page_replays(client, monkeypatch):
    """The fingerprint holds the NORMALISED URL: a retry that spells the page another way (case, `www.`, a
    trailing slash, the agreeing `variant=`, a fragment) is the same purchase, replayed without resolving."""
    await seed(monkeypatch)
    witness = (await client.post(BASE, json=url_body())).json()["selection"]
    created = await client.post(CREATE, json=url_create_body(witness, "two-spellings"))
    assert created.status_code == 202, created.text

    async def unresolvable(**kwargs):
        raise AssertionError("a replay resolved the product URL")
    monkeypatch.setattr(merchant_item, "resolve_product_key", unresolvable)
    respelled = url_create_body(
        witness, "two-spellings", url=f"HTTPS://WWW.{MIXED}/products/Lip-Ink/?variant=" + VARIANT + "#reviews")
    again = await client.post(CREATE, json=respelled)
    assert again.status_code == 202 and again.json()["purchase_id"] == created.json()["purchase_id"], again.text
    assert await database.fetch_val("SELECT COUNT(*) FROM reap_agentic_purchases") == 1


# ── follow-up (delta review N1-N4) ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("tail", [
    "?variant[]=111", "?a=1;variant=111", "?a=1&amp;variant=111", "#variant=111", "#a=1;variant=111",
    "?%76ariant=111", "?VARIANT=111", "?variant=0" + VARIANT, "?variant=", "?variant",
    "?variant=+" + VARIANT, "?variant=" + VARIANT + "&variant=111", "?variant=%2531%2531%2531",
    "?variant=" + VARIANT + "x", "?variant=" + VARIANT + "1",
    "?variant=" + VARIANT + "%3Bx", "?variant=" + VARIANT + "%23x", "?variant=" + VARIANT + "%26x=1",
    "?%2576ariant=111",              # D1: a key that needs a SECOND decoding round to read `variant`
    "?%26%23118%3Bariant=111",       # an HTML entity behind percent-encoding
    # P3-A: a store reads the value up to the next `&`, so a `;` after the id is part of it
    "?variant=" + VARIANT + ";utm=1", "?variant=" + VARIANT + ";x", "#variant=" + VARIANT + ";x",
    "?variant=" + VARIANT + ";", "?x=1;variant=" + VARIANT + ";y", "?variant=" + VARIANT + ";variant=" + VARIANT,
    # P3-B: the value is decoded ONCE, as a store decodes it
    "?variant=" + "".join("%25" + format(ord(c), "x") for c in VARIANT),        # `%34%30…`, not `40…`
    "?variant=%26%23" + str(ord(VARIANT[0])) + "%3B" + VARIANT[1:],           # `&#52;…`, not `4…`
    "?variant=%2B" + VARIANT,                                                  # `+<id>`, not ` <id>`
])
def test_every_spelling_of_another_variant_in_the_url_is_refused(tail):
    """N1: every key that DECODES to `variant` (any case, either section, found after `;` or `&`) must have
    exactly `variant_id` as its value as a store reads it: up to the next `&`, decoded once. The value is
    split off before decoding, so an encoded separator stays inside it."""
    with pytest.raises(svc.PurchaseRefused) as refused:
        merchant_item.check_url_variant(URL + tail, VARIANT)
    assert refused.value.reason == "invalid_request"
    assert "does not match variant_id" in str(refused.value)


@pytest.mark.parametrize("tail", ["?variant%3D111", "?variant%3D" + VARIANT, "?VARIANT%3d111"])
def test_a_variant_key_hiding_its_value_behind_an_encoded_equals_is_refused_as_unreadable(tail):
    with pytest.raises(svc.PurchaseRefused) as refused:
        merchant_item.check_url_variant(URL + tail, VARIANT)
    assert refused.value.reason == "invalid_request" and "cannot read" in str(refused.value)


def test_an_encoding_deeper_than_the_lane_reads_is_refused_not_half_decoded():
    """P3-1: five levels of `%25` still change after the last round; refused, never matched half-decoded."""
    with pytest.raises(svc.PurchaseRefused) as refused:
        merchant_item.check_url_variant(URL + "?%2525252576ariant=111", VARIANT)
    assert refused.value.reason == "invalid_request" and "deeper" in str(refused.value)
    merchant_item.check_url_variant(URL + "?%25252576ariant=" + VARIANT, VARIANT)  # four levels: read


@pytest.mark.parametrize("tail", [
    "", "?variant=" + VARIANT, "?variant[]=" + VARIANT, "#variant=" + VARIANT, "?a=1;variant=" + VARIANT,
    "?Variant=" + VARIANT, "?variant=" + VARIANT + "&utm_source=x#reviews", "?utm_source=x",
    "?variant=" + VARIANT + "&amp;utm=1",          # an HTML-escaped `&` before another key
    "?x=1;variant=" + VARIANT + "&y=2",            # a key after `;` is found; its value ends at `&`
    "?%2576ariant=" + VARIANT,                     # D1: two rounds, agreeing
    "?variant=%3" + VARIANT[0] + VARIANT[1:],      # the VALUE is decoded once: `%34…` is `4…`
    # P3-4: `variant` that is not a variant KEY, as a store reads it
    "?utm_content=variant_test", "#variant-picker", "?variant=" + VARIANT + "&utm_content=variant_a",
    "?sections=product-variant-picker", "?variant_title=red", "?x=variant%3D111", "?a=1&#118;ariant=111",
])
def test_the_agreeing_variant_and_other_parameters_are_accepted(tail):
    merchant_item.check_url_variant(URL + tail, VARIANT)


async def test_a_card_url_with_a_variant_word_in_another_parameter_is_bought(client, monkeypatch):
    """P3-4 at the route: an A/B `utm_content=variant_a` on the card's URL is not a variant; the purchase
    buys exactly `variant_id`."""
    await seed(monkeypatch)
    witness = (await client.post(BASE, json=url_body(URL + "?utm_content=variant_a#variant-picker"))).json()["selection"]
    created = await client.post(CREATE, json=url_create_body(witness, "utm-variant-word",
                                                             url=URL + "?utm_content=variant_a#variant-picker"))
    assert created.status_code == 202, created.text
    row = dict(await database.fetch_one("SELECT * FROM reap_agentic_purchases"))
    assert row["variant_key"] == "shopify:" + VARIANT


async def test_prepare_refuses_a_hidden_disagreeing_variant_before_any_sql(client, monkeypatch):
    monkeypatch.setenv("REAP_AGENTIC_CART_LINK_ENABLED", "1")
    with monkeypatch.context() as patches:
        forbid_sql(patches)
        response = await client.post(BASE, json=url_body(URL + "?a=1;variant=111"))
    assert response.status_code == 400 and error(response) == "invalid_request", response.text


def test_the_prefix_refusals_are_dark_off_the_cart_link_lane_or_with_its_dial_off(monkeypatch):
    """N2: a fingerprint-prefixed key is refused only where a URL or `variant_id` request can exist (the hash
    holds `item_source`); everywhere else such a key answers exactly as before these selectors."""
    from types import SimpleNamespace
    spelled_product, spelled_variant = "product_url:abc", "variant_id:" + VARIANT
    for item_source, dial in (("cart_link", "0"), ("reap_variant", "1"), ("reap_variant", "0")):
        monkeypatch.setenv("REAP_AGENTIC_CART_LINK_ENABLED", dial)
        request = SimpleNamespace(product_url=None, product_key=spelled_product, variant_id=None,
                                  variant_key=spelled_variant, item_source=item_source)
        assert reap._product_selector(request, DOMAIN) == (spelled_product, spelled_product, None)
        assert reap._variant_selector(request) == (spelled_variant, spelled_variant)


async def test_a_variant_lane_create_with_a_prefixed_key_answers_as_any_unknown_key(client, monkeypatch):
    """N2, at the route: with the cart-link dial off, a `reap_variant` create naming `product_url:…` gets the
    same answer as one naming any other key we do not have, not a new 400."""
    await seed(monkeypatch)
    monkeypatch.setenv("REAP_AGENTIC_CART_LINK_ENABLED", "0")
    witness = (await client.post(BASE, json=body())).json().get("selection") or {
        "merchant_domain": DOMAIN, "product_key": PRODUCT, "variant_id": VARIANT, "variant_key": SKU,
        "quantity": 1, "unit_price_minor": 1000, "currency": "USD"}
    answers = []
    for n, key in enumerate(("product_url:abc", "prod::not-in-the-catalog")):
        request = create_body(witness, f"prefixed-dark-{n}", by="variant_key")
        request.update(item_source="reap_variant", product_key=key)
        request.pop("variant_key")
        response = await client.post(CREATE, json=request)
        answers.append((response.status_code, error(response)))
    assert answers[0] == answers[1] and answers[0] != (400, "invalid_request"), answers


async def test_the_python_compare_reads_the_seeds_page_not_either_column(client, monkeypatch):
    """N3 (C4): a seed whose PAGE is `/en-gb/products/lip-ink` and whose destination is this page, attached to
    another product. SQL reads it (the LIKE is anchored on the right only); only the Python compare of the
    seed's page, not of either column, keeps it out."""
    await seed(monkeypatch)
    await add_product(PRODUCT + "-gb-page")
    await add_seed("gb-page-seed", attached=PRODUCT + "-gb-page")
    await database.execute("UPDATE external_product_seeds SET canonical_url=:c WHERE id='gb-page-seed'",
                           {"c": f"https://{DOMAIN}/en-gb/products/lip-ink"})
    response = await client.post(BASE, json=url_body())
    assert response.status_code == 200, response.text
    assert response.json()["selection"]["product_key"] == PRODUCT


async def test_the_python_compare_holds_the_host(client, monkeypatch):
    """N3 (C7): a seed of this store's `domain` whose stored page is on ANOTHER host with the same path. The
    domain filter reads it; only the host in the exact compare keeps it out."""
    await seed(monkeypatch)
    await add_product(PRODUCT + "-other-host")
    await add_seed("other-host-seed", attached=PRODUCT + "-other-host",
                   url="https://other-store.example/products/lip-ink")
    response = await client.post(BASE, json=url_body())
    assert response.status_code == 200, response.text
    assert response.json()["selection"]["product_key"] == PRODUCT


async def test_a_twin_whose_stored_url_has_spaces_is_still_a_twin(client, monkeypatch):
    """N4: Python trims a stored URL's spaces, and so must the SQL read, or a twin seed of this page attached
    to another product would be missed and the ambiguity answered with a pick."""
    await seed(monkeypatch)
    await add_product(PRODUCT + "-spaced-twin")
    await add_seed("spaced-twin", url="  " + URL + "  ", attached=PRODUCT + "-spaced-twin")
    response = await client.post(BASE, json=url_body())
    assert response.status_code == 409 and error(response) == "product_ambiguous", response.text


@pytest.mark.parametrize("stored", [URL + "\t", "\n" + URL, URL + "\u00e9", URL.replace("lip-", "lip\u200b-")])
async def test_a_stored_url_that_is_not_printable_ascii_is_not_a_page(monkeypatch, stored):
    """N4: the other side of the one rule. A tab, a newline or a non-ASCII character in the part a stored URL is
    COMPARED by (scheme, host, path) makes it no page (no caller URL can equal it), whatever the SQL read finds."""
    assert merchant_item._normalized(stored) is None
    await seed(monkeypatch)
    await add_product(PRODUCT + "-dirty-twin")
    await add_seed("dirty-twin", url=stored, attached=PRODUCT + "-dirty-twin")
    normalized = merchant_item.normalize_product_url(URL, DOMAIN)
    assert await merchant_item.resolve_product_key(normalized_url=normalized, market_country="US") == PRODUCT


async def test_a_punycode_storefront_seed_resolves(monkeypatch):
    """N4 does not hide an IDN store: its host is stored and sent as punycode (ASCII), so both sides agree."""
    await seed(monkeypatch)
    host = "xn--shp-a-kua.example"  # a valid IDNA label (`shöp-a`)
    page = "https://" + host + "/products/lip-ink"
    await add_product(PRODUCT + "-puny")
    await add_seed("puny-seed", url=page, domain=host, attached=PRODUCT + "-puny")
    normalized = merchant_item.normalize_product_url("https://WWW." + host.upper() + "/products/lip-ink/", host)
    assert await merchant_item.resolve_product_key(normalized_url=normalized, market_country="US") == PRODUCT + "-puny"


@pytest.mark.parametrize("sent", [f"https://{DOMAIN}/products/l%C3%A9vre", f"https://{DOMAIN}/products/l%c3%a9vre"])
async def test_a_percent_encoded_page_resolves(monkeypatch, sent):
    """N4 does not hide a non-ASCII page stored percent-encoded (ASCII): the same encoding resolves it, hex case
    folded. (The same page stored RAW is no page: `test_a_stored_url_that_is_not_printable_ascii_is_not_a_page`.)"""
    await seed(monkeypatch)
    await add_product(PRODUCT + "-encoded")
    await add_seed("encoded-seed", url=f"https://{DOMAIN}/products/l%C3%A9vre", attached=PRODUCT + "-encoded")
    normalized = merchant_item.normalize_product_url(sent, DOMAIN)
    assert await merchant_item.resolve_product_key(normalized_url=normalized, market_country="US") == PRODUCT + "-encoded"


@pytest.mark.parametrize("dirty_query", ["?ref=caf\u00e9", "?a=1\tb", "#caf\u00e9"])
async def test_a_dirty_query_on_a_stored_url_is_dropped_unread(monkeypatch, dirty_query):
    """P3-3: the query and fragment are dropped by the compare, so a raw non-ASCII or tab there does not make a
    stored URL less of a page: the product's only seed still resolves, and such a twin is still a twin."""
    await seed(monkeypatch)
    await database.execute("UPDATE external_product_seeds SET destination_url=:u WHERE id=:id",
                           {"u": URL + dirty_query, "id": SEED})
    normalized = merchant_item.normalize_product_url(URL, DOMAIN)
    assert await merchant_item.resolve_product_key(normalized_url=normalized, market_country="US") == PRODUCT
    await add_product(PRODUCT + "-dirty-query-twin")
    await add_seed("dirty-query-twin", url=URL + dirty_query, attached=PRODUCT + "-dirty-query-twin")
    with pytest.raises(svc.PurchaseRefused) as refused:
        await merchant_item.resolve_product_key(normalized_url=normalized, market_country="US")
    assert refused.value.reason == "product_ambiguous"


def test_the_callers_whole_url_stays_printable_ascii():
    """The caller's URL is checked whole (its query included) before anything else; only the STORED side
    reads past a dirty query."""
    with pytest.raises(svc.PurchaseRefused) as refused:
        merchant_item.normalize_product_url(URL + "?ref=caf\u00e9", DOMAIN)
    assert refused.value.reason == "invalid_request"


# ── the store's host, spelled either way: the product read folds ONE `www.` ───────────────────────────
#
# The cart-link product read (`_CART_PRODUCT_SQL`) matched `lower(source_domain)` to the POSTed host EXACTLY, so a mirror
# row that keeps its seed's spelling (`<store>`) was `row_not_found` for a door that POSTs the storefront's (`www.<store>`),
# and the other way round, while every other read on the lane (Tier B, the seed, the seller id) already folded `www.`.
# Each case runs through the real reads on all three doors: prepare, the Reap create and the A2A door. The A2A door is
# stopped by a 1-cent cap AFTER its catalog load (`amount_over_limit`), so reaching that answer is the proof the load
# found the row; the refusals are `row_not_found` on every door.

WWW = "www." + DOMAIN


async def spell_store(*, product, door):
    """The fixture's store with the product row's `source_domain` spelled `product` and the seed (its domain, page and
    storefront proof) spelled `door`, the host the door POSTs, as the mirror and the door spell them in production."""
    await database.execute("UPDATE catalog_products SET source_domain = :d WHERE product_key = :pk",
                           {"d": product, "pk": PRODUCT})
    if door != DOMAIN:
        await database.execute(
            "UPDATE external_product_seeds SET domain = :door, destination_url = replace(destination_url, :old, :new), "
            "seed_data = replace(seed_data, :old, :new) WHERE id = :id",
            {"door": door, "old": f"https://{DOMAIN}/", "new": f"https://{door}/", "id": SEED})


async def a2a_door(client, monkeypatch, request):
    from services.payment_orchestration import router as rail_router

    monkeypatch.setenv("PAYMENT_ORCHESTRATOR_ENABLED", "1")
    monkeypatch.setenv("AGENT_PURCHASE_LEDGER_ENABLED", "1")
    monkeypatch.setenv(rail_router.A2A_RAIL_MAX_TOTAL_MINOR_ENV, "USD:1")  # refused only AFTER the catalog load
    monkeypatch.setattr(rail_router, "choose_rail", lambda **kwargs: rail_router.RailChoice(
        rail="a2a", basis="orchestrator_selected_rail"))
    return await client.post(DOOR, json=request)


@pytest.mark.parametrize("product,door", [(DOMAIN, WWW), (WWW, DOMAIN), (WWW.upper(), DOMAIN)],
                         ids=["bare-row-www-door", "www-row-bare-door", "upper-www-row-bare-door"])
async def test_a_row_spelled_the_other_way_from_the_door_is_the_same_store(client, monkeypatch, door_mounted,
                                                                           product, door):
    await seed(monkeypatch)
    await spell_store(product=product, door=door)
    prepared = await client.post(BASE, json=body(merchant_domain=door))
    assert prepared.status_code == 200, prepared.text
    witness = prepared.json()["selection"]
    assert witness["merchant_domain"] == door and witness["product_key"] == PRODUCT

    a2a = await a2a_door(client, monkeypatch, create_body(witness, "host-a2a", by="variant_id"))
    assert error(a2a) == "amount_over_limit", a2a.text

    created = await client.post(CREATE, json=create_body(witness, "host-reap", by="variant_id"))
    assert created.status_code == 202, created.text
    row = dict(await database.fetch_one("SELECT * FROM reap_agentic_purchases"))
    assert row["product_key"] == PRODUCT
    # The link and its proof keep the host the door OBSERVED: only the product match is folded.
    assert str(row["cart_url"]).startswith(f"https://{door}/cart/{VARIANT}:1?"), row["cart_url"]


@pytest.mark.parametrize("product", ["uk." + DOMAIN, "www2." + DOMAIN, "not" + DOMAIN, DOMAIN + ".invalid",
                                     "www." + WWW, None],
                         ids=["subdomain", "www2", "look-alike", "longer-host", "two-www", "null"])
async def test_another_host_on_the_row_is_still_row_not_found_on_every_door(client, monkeypatch, door_mounted, product):
    await seed(monkeypatch)
    await spell_store(product=product, door=WWW)
    request = body(merchant_domain=WWW)
    prepared = await client.post(BASE, json=request)
    assert prepared.status_code == 409 and error(prepared) == "row_not_found", prepared.text
    # The witness the same store gives once its row is spelled right: the creates are refused at the product read.
    await database.execute("UPDATE catalog_products SET source_domain = :d WHERE product_key = :pk",
                           {"d": DOMAIN, "pk": PRODUCT})
    witness = (await client.post(BASE, json=request)).json()["selection"]
    await database.execute("UPDATE catalog_products SET source_domain = :d WHERE product_key = :pk",
                           {"d": product, "pk": PRODUCT})
    a2a = await a2a_door(client, monkeypatch, create_body(witness, "other-host-a2a", by="variant_id"))
    assert error(a2a) == "row_not_found", a2a.text
    created = await client.post(CREATE, json=create_body(witness, "other-host-reap", by="variant_id"))
    assert error(created) == "row_not_found", created.text
    assert await database.fetch_val("SELECT COUNT(*) FROM reap_agentic_purchases") == 0


# The partner preview lives on the unified endpoint. Its first capability is a stored
# A2A cart selection. Only worker health and auth are fixtures. Both dialects run these.
LINK_PREPARE = DOOR + "/prepare"


@pytest.fixture
def link_pilot(monkeypatch, prepare_auth_agent, door_mounted):
    import routes.agent_commerce_purchases as unified
    from services.payment_orchestration import router as rails

    for flag in ("AGENT_PURCHASE_LINK_PREPARE_ENABLED", "AGENT_PURCHASE_LEDGER_ENABLED",
                 "PAYMENT_ORCHESTRATOR_ENABLED", "A2A_RAIL_ENABLED", rails.A2A_RAIL_CREATE_ENABLED_ENV):
        monkeypatch.setenv(flag, "1")
    monkeypatch.setenv(rails.A2A_RAIL_PILOT_AGENT_IDS_ENV, prepare_auth_agent)
    monkeypatch.setenv(rails.A2A_RAIL_MERCHANTS_ENV, f"{DOMAIN}:US")
    monkeypatch.setenv("A2A_RAIL_MARKETS", "US")
    monkeypatch.delenv(rails.A2A_RAIL_MAX_TOTAL_MINOR_ENV, raising=False)
    monkeypatch.delenv(rails.PARTNER_AGENT_RUN_CONDITION_RAILS_ENV, raising=False)
    monkeypatch.setenv("REAP_AGENTIC_ENABLED", "0")
    monkeypatch.setenv("REAP_AGENTIC_CREATE_ENABLED", "0")

    async def healthy():
        return True

    monkeypatch.setattr(unified, "_a2a_heartbeats_fresh", healthy)


async def test_link_prepare_without_reap_or_prior_search_is_read_only(client, monkeypatch, link_pilot):
    await seed(monkeypatch)
    monkeypatch.setenv("REAP_AGENTIC_CART_LINK_ENABLED", "0")
    before = await unchanged_state()
    execute = database.execute

    async def read_only(query, *args, **kwargs):
        assert IS_POSTGRES and query == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
        return await execute(query, *args, **kwargs)

    with monkeypatch.context() as patches:
        patches.setattr(database, "execute", read_only)
        response = await client.post(LINK_PREPARE, json=url_body(URL + "?variant=" + VARIANT))
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["execution_rail"] == "a2a"
    selected = response.json()["selection"]
    assert selected == {
        "item_source": "cart_link", "product_key": PRODUCT, "variant_id": VARIANT, "variant_key": SKU,
        "merchant_domain": DOMAIN, "market": "US", "quantity": 1, "unit_price_minor": 1399,
        "currency": "USD", "product_name": "Lip Ink", "variant_title": None,
    }
    assert await unchanged_state() == before

    # A preview never freezes price. A real create re-reads the original URL and refuses
    # changed money before it can issue the click, let alone open a purchase.
    await database.execute("UPDATE catalog_offers SET merchant_effective_price = 17")
    request = url_create_body(selected, "price-moved")
    request["payment_preference"] = {"rail": "a2a", "source": "link_policy"}
    response = await client.post(DOOR, json=request)
    assert response.status_code == 409 and error(response) == "price_changed", response.text
    assert await database.fetch_val("SELECT COUNT(*) FROM surface_click_events") == 0


@pytest.mark.parametrize("gate", [
    "AGENT_PURCHASE_LINK_PREPARE_ENABLED", "PAYMENT_ORCHESTRATOR_ENABLED", "AGENT_PURCHASE_LEDGER_ENABLED",
    "A2A_RAIL_ENABLED", "A2A_RAIL_CREATE_ENABLED", "A2A_RAIL_PILOT_AGENT_IDS",
])
async def test_link_prepare_dark_before_parsing_or_sql(client, monkeypatch, link_pilot, gate):
    monkeypatch.delenv(gate, raising=False)
    with monkeypatch.context() as patches:
        forbid_sql(patches)
        response = await client.post(LINK_PREPARE, content="not json")
    assert response.status_code == 404 and error(response) == "not_available"


async def test_link_prepare_never_looks_up_a_woo_seller_as_a_shopify_listing(client, monkeypatch, link_pilot):
    import routes.agent_commerce_woo_cart as woo_cart

    monkeypatch.setenv(woo_cart.ENABLED_ENV, "1")
    monkeypatch.setenv(woo_cart.MERCHANTS_ENV, DOMAIN)
    with monkeypatch.context() as patches:
        forbid_sql(patches)
        response = await client.post(LINK_PREPARE, json=url_body())
    assert response.status_code == 404 and error(response) == "not_available", response.text


@pytest.mark.parametrize("change", [
    {"quantity": True}, {"quantity": 0}, {"quantity": 11}, {"variant_id": 1}, {"variant_id": "0"},
    {"variant_id": None}, {"variant_id": VARIANT + " "}, {"product_url": URL + "?variant=42"},
    {"product_url": URL + "#%76ariant=42"}, {"product_url": "https://other.example/products/ink"},
    {"product_url": URL.replace("https:", "http:")}, {"product_url": URL.replace(DOMAIN, DOMAIN + ":80")},
    {"product_key": PRODUCT}, {"product_key": None}, {"unit_price_minor": 1}, {"buyer": {}},
    {"payment_preference": {"rail": "a2a"}}, {"market_country": "USA"},
])
async def test_link_prepare_selectors_only(client, monkeypatch, link_pilot, change):
    request = {**url_body(), **change}
    with monkeypatch.context() as patches:
        forbid_sql(patches)
        response = await client.post(LINK_PREPARE, json=request)
    assert response.status_code == 400 and error(response) == "invalid_request", response.text


async def test_link_prepare_needs_buyer_and_merchant_scope(client, monkeypatch, prepare_auth_app, link_pilot):
    from routes.agent_auth import get_agent_context
    from routes.agent_user_auth import get_agent_user_context

    await seed(monkeypatch)
    deps = prepare_auth_app.dependency_overrides
    with monkeypatch.context() as patches:
        patches.setitem(deps, get_agent_user_context, lambda: None)
        forbid_sql(patches)
        assert (await client.post(LINK_PREPARE, json=url_body())).status_code == 401
    caller = await deps[get_agent_context]()
    monkeypatch.setattr(caller, "can_access_merchant", lambda merchant: merchant in caller.allowed_merchants)
    for allowed in ([], ["somebody_else"]):
        monkeypatch.setattr(caller, "allowed_merchants", allowed)
        for url in (URL, URL + "-unknown"):
            r = await client.post(LINK_PREPARE, json=url_body(url))
            assert r.status_code == 404 and error(r) == "not_available", r.text


@pytest.mark.parametrize("failure,reason", [
    ("cold", "row_not_found"), ("proof", "row_variant_unverified"), ("merchant", "merchant_not_eligible"),
    ("sku", "row_currency_mismatch"), ("limit", "amount_over_limit"), ("price", "row_price_ambiguous"),
])
async def test_link_prepare_evidence_checks(client, monkeypatch, link_pilot, failure, reason):
    await seed(monkeypatch, proof=failure != "proof")
    if failure == "merchant":
        await database.execute("DELETE FROM tierb_cart_link_eligibility")
    elif failure == "sku":
        await database.execute("UPDATE catalog_skus SET currency='EUR'")
    elif failure == "limit":
        monkeypatch.setenv("A2A_RAIL_MAX_TOTAL_MINOR", "USD:2000")
    elif failure == "price":
        await database.execute(
            "INSERT INTO catalog_offers (offer_id,sku_key,product_key,merchant_id,currency,"
            "merchant_effective_price,availability) SELECT 'other',sku_key,product_key,merchant_id,"
            "currency,14.99,availability FROM catalog_offers WHERE offer_id='prepare-offer'"
        )
    before = await unchanged_state()
    request = url_body(URL + "-unknown" if failure == "cold" else URL, quantity=2)
    response = await client.post(LINK_PREPARE, json=request)
    assert response.status_code == 409 and error(response) == reason, response.text
    assert await unchanged_state() == before


@pytest.mark.parametrize("failure", ["worker", "merchant", "run_condition", "market"])
async def test_link_prepare_no_resolution_before_admission(client, monkeypatch, link_pilot, failure):
    import routes.agent_commerce_purchases as unified

    async def refused(*args, **kwargs):
        return False

    await seed(monkeypatch)
    forbid_resolution(monkeypatch)
    if failure == "worker":
        monkeypatch.setattr(unified, "_a2a_heartbeats_fresh", refused)
    elif failure == "merchant":
        monkeypatch.delenv("A2A_RAIL_MERCHANTS")
    elif failure == "run_condition":
        monkeypatch.setenv("PARTNER_AGENT_RUN_CONDITION_RAILS", "a2a")
        monkeypatch.setattr(unified.agent_run_condition, "agent_may_run", refused)
    else:
        monkeypatch.setenv("A2A_RAIL_MARKETS", "CA")
    response = await client.post(LINK_PREPARE, json=url_body())
    if failure == "market":
        # A market the rail does not serve is named (with the markets on), still before any resolution.
        assert response.status_code == 400 and error(response) == "market_not_supported", response.text
        assert response.json()["detail"] == {
            "error": "market_not_supported", "field": "market_country", "value": "US", "supported_markets": ["CA"]}
        return
    assert response.status_code == 404 and error(response) == "not_available", response.text


@pytest.mark.parametrize("markets, routed", [("US", False), ("US,CA", True)])
async def test_link_prepare_takes_canada_only_once_ca_is_switched_on(client, monkeypatch, link_pilot, markets, routed):
    # The link lane follows A2A_RAIL_MARKETS: a CA preview is dark until CA is on, and then reaches the router in
    # CAD, the registry's currency for CA (the router's own per-market checks decide from there).
    import routes.agent_commerce_purchases as unified

    await seed(monkeypatch)
    forbid_resolution(monkeypatch)
    monkeypatch.setenv("A2A_RAIL_MARKETS", markets)
    asked = []

    def choose_rail(**facts):
        asked.append((facts["market_country"], facts["currency"]))
        return unified.rail_router.RailChoice(rail=None, basis="test", refusal="test")

    monkeypatch.setattr(unified.rail_router, "choose_rail", choose_rail)
    response = await client.post(LINK_PREPARE, json=url_body(market_country="CA"))
    if routed:
        assert response.status_code == 404 and error(response) == "not_available", response.text
    else:
        # CA not switched on: named, never routed.
        assert response.status_code == 400 and error(response) == "market_not_supported", response.text
    assert asked == ([("CA", "CAD")] if routed else [])


# ── MARKET_NOT_SUPPORTED: a well-formed market the A2A rail does not serve (a2a_markets), named by its field ────────

def _record_wire(name, response):
    # The wire answers below, for the gateway's contract test (tests/market_not_supported_wire.py).
    from tests.market_not_supported_wire import record_wire

    record_wire(name, response)


@pytest.mark.parametrize("sent, named", [("GB", "GB"), ("gb", "GB"), (" ca ", None), ("CA", "CA"), ("JP", "JP")])
async def test_link_prepare_names_a_market_the_rail_does_not_serve(client, monkeypatch, link_pilot, sent, named):
    await seed(monkeypatch)
    forbid_resolution(monkeypatch)
    before = await unchanged_state()
    response = await client.post(LINK_PREPARE, json=url_body(market_country=sent))
    if named is None:
        # Two letters means exactly two letters: a padded value is malformed, as before.
        assert response.status_code == 400 and error(response) == "invalid_request", response.text
    else:
        assert response.status_code == 400 and error(response) == "market_not_supported", response.text
        assert response.json()["detail"] == {
            "error": "market_not_supported", "field": "market_country", "value": named, "supported_markets": ["US"]}
        # The app envelope carries the same data for a reader of `error.details`.
        assert response.json()["error"]["details"] == response.json()["detail"]
        if sent == "GB":
            _record_wire("prepare_400_market_not_supported", response)
    assert await unchanged_state() == before


async def test_link_prepare_market_refusal_lists_the_markets_served(client, monkeypatch, link_pilot):
    await seed(monkeypatch)
    forbid_resolution(monkeypatch)
    # On: US, TW, CA. Served (a2a_markets.served_markets): the US (USD) and CA (CAD, measured); TW's dollar is not.
    monkeypatch.setenv("A2A_RAIL_MARKETS", "US,TW,CA")
    response = await client.post(LINK_PREPARE, json=url_body(market_country="GB"))
    assert response.status_code == 400 and response.json()["detail"]["supported_markets"] == ["CA", "US"]


@pytest.mark.parametrize("url, bad", [(URL, {"market_country": "G1"}), (URL, {"market_country": "GBR"}),
                                      (URL, {"market_country": ""}),
                                      (URL.replace("https:", "http:"), {"market_country": "GB"}),
                                      (URL, {"variant_id": "x", "market_country": "GB"})])
async def test_link_prepare_malformed_beside_an_unsupported_market_is_invalid_request(
        client, monkeypatch, link_pilot, url, bad):
    # A malformed or missing field never becomes market_not_supported, whatever else the request says.
    await seed(monkeypatch)
    forbid_resolution(monkeypatch)
    response = await client.post(LINK_PREPARE, json=url_body(url, **bad))
    assert response.status_code == 400 and error(response) == "invalid_request", response.text


@pytest.mark.parametrize("grant,enabled,expected", [
    (False, True, "invalid_request"), (True, False, "invalid_request"), (True, True, "market_not_supported"),
])
async def test_shared_sku_scope_before_market(client, monkeypatch, link_pilot, prepare_auth_agent,
                                              grant, enabled, expected):
    from services.payment_orchestration import agenpaz_eligibility as policy, shopify_link_evidence as live

    await seed(monkeypatch)
    forbid_resolution(monkeypatch)
    monkeypatch.setenv(live.ANY_ITEM, "1" if enabled else "0")
    monkeypatch.setenv(policy.AGENTS, prepare_auth_agent if grant else "agent_elsewhere")
    response = await client.post(LINK_PREPARE, json=url_body(variant_id="SKU-X", market_country="GB"))
    assert response.status_code == 400 and error(response) == expected, response.text


@pytest.mark.parametrize("gate", ["AGENT_PURCHASE_LINK_PREPARE_ENABLED", "A2A_RAIL_PILOT_AGENT_IDS"])
async def test_link_prepare_hidden_gates_answer_before_the_market(client, monkeypatch, link_pilot, gate):
    # The dark door hides whether this caller may use the lane at all: it answers first, market or not.
    await seed(monkeypatch)
    monkeypatch.delenv(gate, raising=False)
    response = await client.post(LINK_PREPARE, json=url_body(market_country="GB"))
    assert response.status_code == 404 and error(response) == "not_available", response.text


async def test_link_prepare_woo_seller_is_refused_by_market_like_any_seller(client, monkeypatch, link_pilot):
    # Since #3164 a WooCommerce seller is a store fact (its live page is read on the dynamic path), not a lane gate:
    # an unserved market is refused by name before it, exactly as for any seller, and that refusal reads only the
    # request, so it reveals nothing about the store. A served market still answers dark for it here.
    import routes.agent_commerce_woo_cart as woo_cart

    await seed(monkeypatch)
    monkeypatch.setenv(woo_cart.ENABLED_ENV, "1")
    monkeypatch.setenv(woo_cart.MERCHANTS_ENV, DOMAIN)
    response = await client.post(LINK_PREPARE, json=url_body(market_country="GB"))
    assert response.status_code == 400 and error(response) == "market_not_supported", response.text
    response = await client.post(LINK_PREPARE, json=url_body(market_country="US"))
    assert response.status_code == 404 and error(response) == "not_available", response.text


async def test_link_create_woo_seller_is_refused_by_market_like_any_seller(client, monkeypatch, link_pilot):
    # The create's twin of the prepare test above: an unserved shipping country at a WooCommerce seller is refused by
    # name before any store read, as at every seller; a served one answers dark, and nothing is read or written.
    import routes.agent_commerce_woo_cart as woo_cart

    await seed(monkeypatch)
    selected = (await client.post(LINK_PREPARE, json=url_body())).json()["selection"]
    monkeypatch.setenv(woo_cart.ENABLED_ENV, "1")
    monkeypatch.setenv(woo_cart.MERCHANTS_ENV, DOMAIN)
    forbid_resolution(monkeypatch)
    before = await unchanged_state()
    answers = {}
    for market in ("GB", "US"):
        request = url_create_body(selected, f"woo-market-{market}")
        request["payment_preference"] = {"rail": "a2a", "source": "link_policy"}
        request["buyer"]["shipping_address"]["country"] = market
        response = await client.post(DOOR, json=request)
        answers[market] = (response.status_code, error(response))
    assert answers == {"GB": (400, "market_not_supported"), "US": (404, "not_available")}, answers
    assert await unchanged_state() == before
    assert await database.fetch_val("SELECT COUNT(*) FROM surface_click_events") == 0


@pytest.mark.parametrize("gate, expected", [
    ("not_pilot", (404, "not_available")), ("lane_off", (404, "not_available")),
    ("wrong_rail", (404, "not_available")), ("not_cart_link", (404, "not_available")),
    # A lane item named by URL is malformed (the URL is the cart-link lane's selector): refused as malformed first.
    ("not_cart_link_by_url", (400, "invalid_request")),
])
async def test_link_create_hidden_gates_answer_before_the_market(client, monkeypatch, link_pilot, gate, expected):
    # The create's dark gates hide whether this caller may use the lane, on which rail, for which item, at which
    # seller: each answers first, exactly as it does for a served market, and never `market_not_supported`.
    from services.payment_orchestration import router as rails

    await seed(monkeypatch)
    selected = (await client.post(LINK_PREPARE, json=url_body())).json()["selection"]
    if gate == "not_pilot":
        monkeypatch.setenv(rails.A2A_RAIL_PILOT_AGENT_IDS_ENV, "agent_other")
    elif gate == "lane_off":
        monkeypatch.delenv("AGENT_PURCHASE_LINK_PREPARE_ENABLED")
    forbid_resolution(monkeypatch)
    before = await unchanged_state()
    answers = {}
    for market in ("GB", "US"):
        request = url_create_body(selected, f"hidden-{gate}-{market}")
        request["payment_preference"] = {"rail": "reap" if gate == "wrong_rail" else "a2a", "source": "link_policy"}
        if gate.startswith("not_cart_link"):
            request["item_source"] = "reap_variant"
        if gate == "not_cart_link":
            # The same item by its catalog key: a link-policy create that is not the lane's.
            request.pop("product_url")
            request.pop("variant_id")
            request["product_key"] = selected["product_key"]
            request["variant_key"] = selected["variant_key"]
        request["buyer"]["shipping_address"]["country"] = market
        response = await client.post(DOOR, json=request)
        answers[market] = (response.status_code, error(response))
    assert answers["GB"] == answers["US"] == expected, answers
    assert await unchanged_state() == before
    assert await database.fetch_val("SELECT COUNT(*) FROM surface_click_events") == 0


async def test_link_create_names_a_shipping_country_the_rail_does_not_serve(client, monkeypatch, link_pilot):
    await seed(monkeypatch)
    selected = (await client.post(LINK_PREPARE, json=url_body())).json()["selection"]
    request = url_create_body(selected, "market-not-served")
    request["payment_preference"] = {"rail": "a2a", "source": "link_policy"}
    request["buyer"]["shipping_address"]["country"] = "gb"
    forbid_resolution(monkeypatch)
    before = await unchanged_state()
    response = await client.post(DOOR, json=request)
    assert response.status_code == 400 and error(response) == "market_not_supported", response.text
    assert response.json()["detail"] == {
        "error": "market_not_supported", "field": "buyer.shipping_address.country", "value": "GB",
        "supported_markets": ["US"]}
    _record_wire("create_400_market_not_supported", response)
    assert await unchanged_state() == before
    assert await database.fetch_val("SELECT COUNT(*) FROM surface_click_events") == 0


async def test_link_create_names_a_currency_whose_market_is_not_served(client, monkeypatch, link_pilot):
    # No address (the buyer page collects it): the market is the currency's own. CAD names CA, which is not on.
    import routes.agent_commerce_purchases as unified

    await seed(monkeypatch)
    monkeypatch.setattr(unified.shipping_capture, "capture_enabled", lambda: True)
    selected = (await client.post(LINK_PREPARE, json=url_body())).json()["selection"]
    request = url_create_body(selected, "currency-not-served")
    request["payment_preference"] = {"rail": "a2a", "source": "link_policy"}
    request["expected_currency"] = "CAD"
    del request["buyer"]["shipping_address"]
    forbid_resolution(monkeypatch)
    response = await client.post(DOOR, json=request)
    assert response.status_code == 400 and error(response) == "market_not_supported", response.text
    assert response.json()["detail"] == {
        "error": "market_not_supported", "field": "expected_currency", "value": "CAD",
        "supported_markets": ["US"], "supported_currencies": ["USD"]}
    _record_wire("create_400_market_not_supported_currency", response)


async def test_link_create_a_served_market_in_another_currency_stays_dark(client, monkeypatch, link_pilot):
    # Not a market question: the US in CAD is the existing dark answer, unchanged.
    await seed(monkeypatch)
    selected = (await client.post(LINK_PREPARE, json=url_body())).json()["selection"]
    request = url_create_body(selected, "us-in-cad")
    request["payment_preference"] = {"rail": "a2a", "source": "link_policy"}
    request["expected_currency"] = "CAD"
    response = await client.post(DOOR, json=request)
    assert response.status_code == 404 and error(response) == "not_available", response.text


async def test_link_create_malformed_selector_beside_an_unsupported_country_is_invalid_request(
        client, monkeypatch, link_pilot):
    await seed(monkeypatch)
    selected = (await client.post(LINK_PREPARE, json=url_body())).json()["selection"]
    request = url_create_body(selected, "malformed-and-not-served", url=URL.replace("https:", "http:"))
    request["payment_preference"] = {"rail": "a2a", "source": "link_policy"}
    request["buyer"]["shipping_address"]["country"] = "GB"
    response = await client.post(DOOR, json=request)
    assert response.status_code == 400 and error(response) == "invalid_request", response.text


@pytest.mark.parametrize("failure, status, reason", [
    ("price", 409, "row_price_ambiguous"), ("sku", 409, "row_currency_mismatch"),
    ("http", 400, "invalid_request"),
])
async def test_link_policy_new_start_rechecks_preview_evidence(
    client, monkeypatch, link_pilot, failure, status, reason,
):
    await seed(monkeypatch)
    selected = (await client.post(LINK_PREPARE, json=url_body())).json()["selection"]
    request = url_create_body(selected, "link-policy-changed")
    request["payment_preference"] = {"rail": "a2a", "source": "link_policy"}
    if failure == "price":
        # The cheapest offer is unchanged, but the same seller now quotes two prices.
        await database.execute(
            "INSERT INTO catalog_offers (offer_id,sku_key,product_key,merchant_id,currency,"
            "merchant_effective_price,availability) SELECT 'other',sku_key,product_key,merchant_id,"
            "currency,14.99,availability FROM catalog_offers WHERE offer_id='prepare-offer'"
        )
    elif failure == "sku":
        await database.execute("UPDATE catalog_skus SET currency='EUR'")
    else:
        request["product_url"] = URL.replace("https:", "http:")
    before = await unchanged_state()
    response = await client.post(DOOR, json=request)
    assert response.status_code == status and error(response) == reason, response.text
    assert await unchanged_state() == before


@pytest.mark.parametrize("rail", ["a2a", "reap"])
@pytest.mark.parametrize("scope", ["empty", "other", "revoked"])
async def test_link_prepare_cannot_bypass_scope_by_creating_directly(
    client, monkeypatch, link_pilot, prepare_auth_app, rail, scope,
):
    from routes.agent_auth import get_agent_context
    from reap_selection_prepare_cases import SELLER

    await seed(monkeypatch)
    selected = (await client.post(LINK_PREPARE, json=url_body())).json()["selection"]
    monkeypatch.setenv("REAP_AGENTIC_ENABLED", "1")
    monkeypatch.setenv("REAP_AGENTIC_CREATE_ENABLED", "1")
    caller = await prepare_auth_app.dependency_overrides[get_agent_context]()
    allowed = {"empty": [], "other": ["other"], "revoked": [SELLER]}[scope]
    monkeypatch.setattr(caller, "allowed_merchants", allowed)
    if scope == "revoked":
        # Rights can change after the preliminary lookup. Check the actual priced seller too.
        answers = iter((True, False))
        monkeypatch.setattr(caller, "can_access_merchant", lambda _: next(answers))
    before = await unchanged_state()
    request = url_create_body(selected, "scope-check")
    request["payment_preference"] = {"rail": rail}
    response = await client.post(DOOR, json=request)
    assert response.status_code == 404 and error(response) == "not_available_on_this_rail", response.text
    assert await unchanged_state() == before


async def test_link_prepare_scope_change_allows_same_owner_replay_but_no_new_purchase(
    client, monkeypatch, link_pilot, prepare_auth_app,
):
    from routes.agent_auth import get_agent_context
    from reap_selection_prepare_cases import SELLER

    await seed(monkeypatch)
    caller = await prepare_auth_app.dependency_overrides[get_agent_context]()
    monkeypatch.setattr(caller, "allowed_merchants", [SELLER])
    selected = (await client.post(LINK_PREPARE, json=url_body())).json()["selection"]
    monkeypatch.setenv("REAP_AGENTIC_ENABLED", "1")
    monkeypatch.setenv("REAP_AGENTIC_CREATE_ENABLED", "1")
    request = url_create_body(selected, "prior-owner")
    request["payment_preference"] = {"rail": "reap"}
    opened = await client.post(DOOR, json=request)
    assert opened.status_code == 202, opened.text
    monkeypatch.setattr(caller, "allowed_merchants", [])
    retry = await client.post(DOOR, json=request)
    assert retry.status_code == 202 and retry.json()["purchase_id"] == opened.json()["purchase_id"], retry.text
    request["idempotency_key"] = "new-attempt"
    denied = await client.post(CREATE, json=request)
    assert denied.status_code == 404, denied.text
    assert await database.fetch_val("SELECT COUNT(*) FROM reap_agentic_purchases") == 1
    assert await database.fetch_val("SELECT COUNT(*) FROM surface_click_events") == 1


# THE SANDBOX RUNS THE LINK LANE ON THE SIMULATED REAP RAIL (routes/agent_commerce_purchases.py `_link_rail`): only in
# the sandbox project with the Reap rail simulated to COMPLETED, for the agents on its own pilot list. Every A2A
# setting is unset there, as the sandbox guard requires. The same catalog checks pick the same selection.
@pytest.fixture
def sandbox_link(monkeypatch, link_pilot, prepare_auth_agent):
    import routes.agent_commerce_purchases as unified

    monkeypatch.setattr(unified, "is_sandbox", lambda: True)
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "pivota-sandbox")
    monkeypatch.setenv("REAP_AGENTIC_SIMULATE_CHECKOUT", "COMPLETED")
    monkeypatch.setenv("REAP_AGENTIC_ENABLED", "1")
    for name in ("A2A_RAIL_ENABLED", "A2A_RAIL_CREATE_ENABLED", "A2A_RAIL_PILOT_AGENT_IDS", "A2A_RAIL_MERCHANTS",
                 "A2A_RAIL_MARKETS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AGENT_PURCHASE_LINK_PILOT_AGENT_IDS", prepare_auth_agent)

    async def no_a2a_read():
        raise AssertionError("the sandbox link lane read the A2A worker's heartbeat")

    monkeypatch.setattr(unified, "_a2a_heartbeats_fresh", no_a2a_read)


async def test_sandbox_link_prepare_answers_the_reap_rail_with_the_same_selection(client, monkeypatch, sandbox_link):
    from services.payment_orchestration import promotion_preview

    async def no_promotion_probe(*args):
        pytest.fail("simulated checkout must not probe merchant pages")

    monkeypatch.setenv(promotion_preview.FLAG, "1")
    monkeypatch.setattr(promotion_preview, "enrich", no_promotion_probe)
    await seed(monkeypatch)
    response = await client.post(LINK_PREPARE, json=url_body(URL + "?variant=" + VARIANT))
    assert response.status_code == 200, response.text
    assert response.json()["execution_rail"] == "reap"
    assert response.json()["selection"] == {
        "item_source": "cart_link", "product_key": PRODUCT, "variant_id": VARIANT, "variant_key": SKU,
        "merchant_domain": DOMAIN, "market": "US", "quantity": 1, "unit_price_minor": 1399,
        "currency": "USD", "product_name": "Lip Ink", "variant_title": None,
    }


@pytest.mark.parametrize("gate", [
    "not_sandbox", "other_project", "not_simulated", "reap_off", "not_on_sandbox_pilot", "prepare_off",
])
async def test_sandbox_link_prepare_is_dark_unless_every_sandbox_condition_holds(
        client, monkeypatch, sandbox_link, gate):
    import routes.agent_commerce_purchases as unified

    await seed(monkeypatch)
    if gate == "not_sandbox":
        monkeypatch.setattr(unified, "is_sandbox", lambda: False)
    elif gate == "other_project":
        monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "pivota-prod")
    elif gate == "not_simulated":
        monkeypatch.setenv("REAP_AGENTIC_SIMULATE_CHECKOUT", "")
    elif gate == "reap_off":
        monkeypatch.setenv("REAP_AGENTIC_ENABLED", "0")
    elif gate == "not_on_sandbox_pilot":
        monkeypatch.setenv("AGENT_PURCHASE_LINK_PILOT_AGENT_IDS", "agent_someone_else")
    else:
        monkeypatch.delenv("AGENT_PURCHASE_LINK_PREPARE_ENABLED")
    response = await client.post(LINK_PREPARE, json=url_body(URL + "?variant=" + VARIANT))
    assert response.status_code == 404, response.text
    assert "selection" not in response.text


async def test_a_new_sandbox_agent_prepares_a_url_only_while_its_checks_pass(client, monkeypatch, sandbox_link,
                                                                             prepare_auth_agent):
    """No id list: the sandbox job's approval in migration 333's table opens prepare, and a failing check closes it."""
    from db import agent_purchase_access as access
    from services.payment_orchestration import purchase_access
    from tests.agent_purchase_access_fixtures import reset_333

    await reset_333()
    await seed(monkeypatch)
    monkeypatch.setenv("PIVOTA_ENV", "sandbox")
    monkeypatch.delenv("AGENT_PURCHASE_LINK_PILOT_AGENT_IDS")
    monkeypatch.setenv(purchase_access.READ_ENABLED_ENV, "1")
    try:
        for issuer, status in ((None, 404), ("no_issuer", 404), ("ok", 200), ("jwks_unreachable", 404)):
            if issuer is not None:
                await access.record_checks(prepare_auth_agent, access.SANDBOX, [
                    access.CheckResult(access.AGENT_ACTIVE_KEY, "ok"),
                    access.CheckResult(access.ISSUER_REGISTERED, issuer)])
            purchase_access.reset_for_tests()  # the next refresh, without waiting 30 s
            response = await client.post(LINK_PREPARE, json=url_body(URL + "?variant=" + VARIANT))
            assert response.status_code == status, (issuer, response.text)
            assert ("selection" in response.text) is (status == 200)
    finally:
        purchase_access.reset_for_tests()


async def test_outside_the_sandbox_the_sandbox_pilot_list_opens_nothing(client, monkeypatch, link_pilot):
    # Production: the A2A pilot list is the only one read; naming an agent on the sandbox's list changes nothing.
    await seed(monkeypatch)
    monkeypatch.delenv("A2A_RAIL_PILOT_AGENT_IDS")
    monkeypatch.setenv("AGENT_PURCHASE_LINK_PILOT_AGENT_IDS", "agent_anyone")
    response = await client.post(LINK_PREPARE, json=url_body(URL + "?variant=" + VARIANT))
    assert response.status_code == 404, response.text


async def test_legacy_key_only_does_not_invoke_an_opaque_sku_probe(client, monkeypatch, link_pilot):
    import routes.agent_commerce_purchases as unified
    from types import SimpleNamespace

    await seed(monkeypatch)
    req = SimpleNamespace(product_url=URL, variant_key=SKU, variant_id=None, quantity=1)
    assert await unified._unseen_link(req, SimpleNamespace(), DOMAIN, DOMAIN, "US") is None
    # The public link-policy route already requires a variant ID on main.
    selected = (await client.post(LINK_PREPARE, json=url_body())).json()["selection"]
    request = url_create_body(selected, "legacy-indexed-sku")
    request.pop("variant_id")
    request["variant_key"] = selected["variant_key"]
    request["payment_preference"] = {"rail": "a2a", "source": "link_policy"}
    response = await client.post(DOOR, json=request)
    assert response.status_code == 400 and error(response) == "invalid_request", response.text
