"""The `door_live` variant proof on the A2A cart-link create (services/a2a_door_live_proof.py).

Shared by the real SQLite and PostgreSQL collectors (test_a2a_door_live_proof*.py). The catalog, seed, proof and
eligibility reads are real; only auth is fixture-controlled and the route suites' network ban stays in force. The
fixture is the selection-prepare suite's: one seed, one mirror product, one named variant, $13.99.

THE CONTRACT. tests/fixtures/a2a_door_read/*.json are the gateway's own `door_read` blocks, byte for byte: PIVOTA-Agent
tests/start_purchase_door_read.node.test.cjs proves its REAL reader produces exactly these bytes from a store's
lookup_catalog answer, and pins the same sha256s. Here the same bytes go through the REAL A2A create. Only `read_at`
is moved to now (a read is minutes old at most); every other field is posted as the gateway produced it.

The A2A door is stopped by a 1-cent cap AFTER its catalog load (`amount_over_limit`), so reaching that answer is the
proof the load accepted the variant; every refusal here is decided at the load, before anything opens.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
from datetime import datetime, timedelta, timezone

import pytest

from db.database import database
import routes.agent_commerce_reap as reap
import services.a2a_door_live_proof as door_live
import services.reap_agentic_purchase as svc
from reap_merchant_item_ref_cases import DOOR, a2a_door, door_mounted  # noqa: F401  (door_mounted is a fixture)
from reap_selection_prepare_cases import (  # noqa: F401  (prepare_seed_cleanup is an autouse fixture)
    BASE, DOMAIN, PRODUCT, SEED, SKU, VARIANT, body, create_body, error, prepare_seed_cleanup, seed,
)

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "a2a_door_read")
#: The gateway's pins (PIVOTA-Agent tests/start_purchase_door_read.node.test.cjs): the same bytes on both sides.
GOLDEN_SHA256 = {
    "found.json": "916580e17985de48841c2b1be53d325993454714c613ece5a38e5d99b175b09b",
    "not_found.json": "a62f7d73814ae349aa9a2be88108d8a9d84055f87ad9ea89495268111092f79b",
}
FLAG = door_live.A2A_DOOR_LIVE_PROOF_ENABLED_ENV
STALE = 8  # days: the stored proof has aged out (its limit is 7), the world the door read exists for


def golden(name):
    with open(os.path.join(FIXTURES, name), "rb") as fh:
        raw = fh.read()
    assert hashlib.sha256(raw).hexdigest() == GOLDEN_SHA256[name], f"{name} drifted from the gateway's bytes"
    read = json.loads(raw)
    read["read_at"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    return read


def found(**changes):
    read = golden("found.json")
    read.update(changes)
    return read


def without(read, key):
    read = copy.deepcopy(read)
    read.pop(key)
    return read


async def witness(client):
    """The prepare witness of the fixture's selection, as a door holds it. Built from the fixture, not prepared: prepare
    reads the stored proof, and these cases age it out on purpose."""
    return {"merchant_domain": DOMAIN, "product_key": PRODUCT, "variant_id": VARIANT, "variant_key": SKU,
            "quantity": 1, "unit_price_minor": 1399, "currency": "USD"}


async def test_the_witness_is_what_prepare_gives_while_the_stored_proof_is_fresh(client, monkeypatch):
    await seed(monkeypatch)
    prepared = await client.post(BASE, json=body())
    assert prepared.status_code == 200, prepared.text
    selection = prepared.json()["selection"]
    assert {k: selection[k] for k in await witness(client)} == await witness(client)


async def create(client, monkeypatch, *, door_read=None, key="door-live", by="variant_id"):
    request = create_body(await witness(client), key, by=by)
    if door_read is not None:
        request["door_read"] = door_read
    return await a2a_door(client, monkeypatch, request)


def test_the_fixtures_are_the_gateways_bytes():
    for name in GOLDEN_SHA256:
        golden(name)


# ── off: exactly as before ───────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("value", [None, "", "0", "off", "no"])
async def test_off_a_door_read_is_ignored_and_the_stored_proof_decides(client, monkeypatch, door_mounted, value):
    if value is None:
        monkeypatch.delenv(FLAG, raising=False)
    else:
        monkeypatch.setenv(FLAG, value)
    await seed(monkeypatch, proof_age_days=STALE)
    called = []
    monkeypatch.setattr(door_live, "prove", lambda *a, **k: called.append(1))
    baseline = await create(client, monkeypatch, key="off-none")
    assert error(baseline) == "row_variant_unverified", baseline.text
    for i, read in enumerate([found(), golden("not_found.json"), "not an object", {"source": "x"}]):
        r = await create(client, monkeypatch, door_read=read, key=f"off-{i}")
        assert error(r) == "row_variant_unverified", r.text
    assert called == []


async def test_off_a_live_negative_is_ignored_too(client, monkeypatch, door_mounted):
    monkeypatch.delenv(FLAG, raising=False)
    await seed(monkeypatch)
    r = await create(client, monkeypatch, door_read=golden("not_found.json"))
    assert error(r) == "amount_over_limit", r.text


# ── on: the store's answer decides ───────────────────────────────────────────────────────────────────────

async def test_on_a_found_read_proves_the_variant_the_stored_proof_could_not(client, monkeypatch, door_mounted):
    monkeypatch.setenv(FLAG, "1")
    await seed(monkeypatch, proof_age_days=STALE)
    assert error(await create(client, monkeypatch, key="on-silent")) == "row_variant_unverified"
    r = await create(client, monkeypatch, door_read=found(), key="on-found")
    assert error(r) == "amount_over_limit", r.text


@pytest.mark.parametrize("age", [0, STALE], ids=["fresh-stored-proof", "stale-stored-proof"])
async def test_on_a_live_negative_wins_over_any_stored_proof(client, monkeypatch, door_mounted, age):
    monkeypatch.setenv(FLAG, "1")
    await seed(monkeypatch, proof_age_days=age)
    for i, read in enumerate([golden("not_found.json"), found(available=False)]):
        r = await create(client, monkeypatch, door_read=read, key=f"neg-{age}-{i}")
        assert error(r) == "row_variant_unverified", r.text


async def test_on_silence_leaves_the_stored_proof_in_charge(client, monkeypatch, door_mounted):
    monkeypatch.setenv(FLAG, "1")
    await seed(monkeypatch)
    r = await create(client, monkeypatch)
    assert error(r) == "amount_over_limit", r.text


async def test_on_the_store_host_folds_one_www_only(client, monkeypatch, door_mounted):
    monkeypatch.setenv(FLAG, "1")
    await seed(monkeypatch, proof_age_days=STALE)
    r = await create(client, monkeypatch, door_read=found(host="www." + DOMAIN))
    assert error(r) == "amount_over_limit", r.text


# One bad field per case: each is refused at the load, before anything opens.
BAD = [
    ("host-subdomain", {"host": "uk." + DOMAIN}, "row_variant_unverified"),
    ("host-lookalike", {"host": "not" + DOMAIN}, "row_variant_unverified"),
    ("host-longer", {"host": DOMAIN + ".invalid"}, "row_variant_unverified"),
    ("host-two-www", {"host": "www.www." + DOMAIN}, "row_variant_unverified"),
    ("host-upper", {"host": DOMAIN.upper()}, "row_variant_unverified"),
    ("host-url", {"host": "https://" + DOMAIN}, "row_variant_unverified"),
    ("market", {"market": "SG"}, "row_variant_unverified"),
    ("market-lower", {"market": "us"}, "row_variant_unverified"),
    ("variant-other", {"variant_id": "40000000000002"}, "row_variant_unverified"),
    ("variant-gid", {"variant_id": "gid://shopify/ProductVariant/" + VARIANT}, "row_variant_unverified"),
    ("variant-int", {"variant_id": int(VARIANT)}, "row_variant_unverified"),
    ("source", {"source": "products_js_v1"}, "row_variant_unverified"),
    ("outcome", {"outcome": "maybe"}, "row_variant_unverified"),
    ("handle-other", {"product_handle": "other-product"}, "row_variant_unverified"),
    ("handle-unnormalized", {"product_handle": "Lip-Ink"}, "row_variant_unverified"),
    ("handle-none", {"product_handle": None}, "row_variant_unverified"),
    ("available-string", {"available": "true"}, "row_variant_unverified"),
    ("available-one", {"available": 1}, "row_variant_unverified"),
    ("price-string", {"price_minor": "1399"}, "row_variant_unverified"),
    ("price-float", {"price_minor": 1399.0}, "row_variant_unverified"),
    ("price-bool", {"price_minor": True}, "row_variant_unverified"),
    ("price-zero", {"price_minor": 0}, "row_variant_unverified"),
    ("currency-lower", {"currency": "usd"}, "row_variant_unverified"),
    ("currency-other", {"currency": "SGD"}, "row_currency_mismatch"),
    ("price-higher", {"price_minor": 1400}, "row_price_stale"),
    ("price-lower", {"price_minor": 1398}, "row_price_stale"),
]


@pytest.mark.parametrize("change,code", [(c, code) for _id, c, code in BAD], ids=[i for i, _c, _code in BAD])
async def test_on_a_read_that_is_not_about_this_purchase_is_refused(client, monkeypatch, door_mounted, change, code):
    monkeypatch.setenv(FLAG, "1")
    await seed(monkeypatch, proof_age_days=STALE)
    r = await create(client, monkeypatch, door_read=found(**change))
    assert error(r) == code, r.text
    assert await database.fetch_val("SELECT COUNT(*) FROM surface_click_events") == 0


@pytest.mark.parametrize("key", ["source", "host", "market", "variant_id", "outcome", "read_at", "product_handle",
                                 "available", "price_minor", "currency"])
async def test_on_a_read_missing_any_field_is_refused(client, monkeypatch, door_mounted, key):
    monkeypatch.setenv(FLAG, "1")
    await seed(monkeypatch, proof_age_days=STALE)
    r = await create(client, monkeypatch, door_read=without(found(), key))
    assert error(r) == "row_variant_unverified", r.text


def _at(delta):
    return (datetime.now(timezone.utc) + delta).isoformat().replace("+00:00", "Z")


@pytest.mark.parametrize("read_at", [
    # Callables: computed when the case RUNS (collection can be minutes earlier on a full sweep).
    lambda: _at(-timedelta(seconds=door_live.DOOR_READ_MAX_AGE_S + 30)),
    lambda: _at(timedelta(seconds=door_live.DOOR_READ_FUTURE_SKEW_S + 30)),
    lambda: datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),  # no zone
    lambda: "2026-12-11 15:00:00Z",  # not ISO-8601's T
    lambda: "yesterday",
    lambda: 1796995523,
], ids=["too-old", "future", "naive", "space", "word", "epoch-int"])
async def test_on_a_read_that_is_not_fresh_is_refused(client, monkeypatch, door_mounted, read_at):
    read_at = read_at()
    monkeypatch.setenv(FLAG, "1")
    await seed(monkeypatch, proof_age_days=STALE)
    r = await create(client, monkeypatch, door_read=found(read_at=read_at))
    assert error(r) == "row_variant_unverified", r.text


@pytest.mark.parametrize("read", [[], "found", 1, True])
async def test_on_a_read_that_is_not_an_object_is_refused(client, monkeypatch, door_mounted, read):
    monkeypatch.setenv(FLAG, "1")
    await seed(monkeypatch, proof_age_days=STALE)
    r = await create(client, monkeypatch, door_read=read)
    assert error(r) == "row_variant_unverified", r.text


async def test_on_a_seed_page_naming_no_product_cannot_bind_the_read(client, monkeypatch, door_mounted):
    monkeypatch.setenv(FLAG, "1")
    await seed(monkeypatch, proof_age_days=STALE)
    await database.execute("UPDATE external_product_seeds SET destination_url = :u WHERE id = :id",
                           {"u": f"https://{DOMAIN}/pages/lip-ink", "id": SEED})
    r = await create(client, monkeypatch, door_read=found())
    assert error(r) in {"row_variant_unverified", "row_not_found"}, r.text
    assert error(r) != "amount_over_limit"


async def test_on_a_create_that_names_no_variant_id_reads_no_door(client, monkeypatch, door_mounted):
    monkeypatch.setenv(FLAG, "1")
    await seed(monkeypatch, proof_age_days=STALE)
    called = []
    monkeypatch.setattr(door_live, "prove", lambda *a, **k: called.append(1))
    r = await create(client, monkeypatch, door_read=found(), by="variant_key")
    assert error(r) == "row_variant_unverified", r.text
    assert called == []


async def test_the_reap_route_never_reads_a_door_read(client, monkeypatch):
    monkeypatch.setenv(FLAG, "1")
    await seed(monkeypatch, proof_age_days=STALE)
    called = []
    monkeypatch.setattr(door_live, "prove", lambda *a, **k: called.append(1))
    request = create_body(await witness(client), "reap-route", by="variant_id")
    request["door_read"] = found()
    r = await client.post("/agent/v2/commerce/reap/purchases", json=request)
    assert error(r) == "row_variant_unverified", r.text
    assert called == []


async def test_a_door_read_is_not_part_of_the_idempotency_fingerprint(client, monkeypatch, door_mounted):
    """A retry of an unknown outcome carries a NEWER read: it must hash as the same request and replay."""
    monkeypatch.setenv(FLAG, "1")
    await seed(monkeypatch)
    seen = []

    async def capture(**kwargs):
        seen.append(kwargs["request_hash"])
        raise svc.PurchaseRefused("idempotency_conflict")
    monkeypatch.setattr(reap, "_replayed_purchase_id", capture)
    base = create_body(await witness(client), "same-key", by="variant_id")
    for read in (None, found(), found(read_at=_at(timedelta(seconds=-5))), golden("not_found.json")):
        request = dict(base)
        if read is not None:
            request["door_read"] = read
        await a2a_door(client, monkeypatch, request)
    assert len(seen) == 4 and len(set(seen)) == 1


# ── the rule itself, without a route ─────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("raw,want", [
    ("lip-ink", "lip-ink"), ("Lip-Ink", "lip-ink"), ("%ED%95%9C%EA%B8%80", "한글"), ("a_b-1", "a_b-1"),
    ("", None), ("-lead", None), ("_lead", None), ("sp ace", None), ("a/b", None), ("a.js", None), ("%ZZ", None),
    ("%FF", None), (None, None), (7, None),
])
def test_handles_compare_in_the_gateways_one_form(raw, want):
    assert door_live.normalize_handle(raw) == want


@pytest.mark.parametrize("url,want", [
    (f"https://{DOMAIN}/products/lip-ink", "lip-ink"),
    (f"https://{DOMAIN}/products/Lip-Ink?variant={VARIANT}#x", "lip-ink"),
    (f"https://{DOMAIN}/collections/all/products/lip-ink", "lip-ink"),
    (f"https://{DOMAIN}/pages/lip-ink", None),
    ("not a url", None),
])
def test_the_seeds_own_page_names_the_product(url, want):
    assert door_live.seed_product_handle({"destination_url": url}) == want
    other = f"https://{DOMAIN}/products/x"
    assert door_live.seed_product_handle({"canonical_url": url, "destination_url": other}) == want


def test_prove_reads_nothing_but_its_arguments():
    now = datetime(2026, 12, 11, 15, 1, tzinfo=timezone.utc)
    read = json.loads(open(os.path.join(FIXTURES, "found.json"), "rb").read())
    proof = door_live.prove(read, merchant_host=DOMAIN, seed={"destination_url": f"https://{DOMAIN}/products/lip-ink"},
                            seed_host=DOMAIN, variant_id=VARIANT, market_country="US", market_currency="USD", now=now)
    assert proof == door_live.DoorLiveProof(VARIANT, 1399, "USD")
    with pytest.raises(svc.PurchaseRefused) as refused:
        door_live.prove(read, merchant_host=DOMAIN, seed={"destination_url": f"https://{DOMAIN}/products/lip-ink"},
                        seed_host=None, variant_id=VARIANT, market_country="US", market_currency="USD", now=now)
    assert refused.value.reason == "row_variant_unverified"


# ── a product whose only sku is the placeholder: the stored proof names the variant, the door must agree ──

async def placeholder_only():
    """The fixture's one sku turned into the `::canonical` placeholder (it names no variant): only the stored proof
    can say which variant the cart buys. Its offer stays, now the product-level price."""
    await database.execute("UPDATE catalog_skus SET sku_key = :new, source_variant_id = :pk WHERE sku_key = :old",
                           {"new": PRODUCT + reap._CANONICAL_SKU_SUFFIX, "pk": PRODUCT, "old": SKU})
    await database.execute("UPDATE catalog_offers SET sku_key = :new WHERE sku_key = :old",
                           {"new": PRODUCT + reap._CANONICAL_SKU_SUFFIX, "old": SKU})


async def test_placeholder_only_silence_and_agreement_buy_as_before(client, monkeypatch, door_mounted):
    monkeypatch.setenv(FLAG, "1")
    await seed(monkeypatch)
    await placeholder_only()
    assert error(await create(client, monkeypatch, key="ph-silent")) == "amount_over_limit"
    r = await create(client, monkeypatch, door_read=found(), key="ph-found")
    assert error(r) == "amount_over_limit", r.text


@pytest.mark.parametrize("read,code", [
    (lambda: golden("not_found.json"), "row_variant_unverified"),
    (lambda: found(available=False), "row_variant_unverified"),
    (lambda: found(variant_id="40000000000002"), "row_variant_unverified"),
    (lambda: found(product_handle="other-product"), "row_variant_unverified"),
    (lambda: found(price_minor=1400), "row_price_stale"),
], ids=["not-found", "unavailable", "other-variant", "other-product", "other-price"])
async def test_placeholder_only_a_read_that_disagrees_with_the_stored_proof_refuses(client, monkeypatch, door_mounted,
                                                                                    read, code):
    monkeypatch.setenv(FLAG, "1")
    await seed(monkeypatch)
    await placeholder_only()
    r = await create(client, monkeypatch, door_read=read())
    assert error(r) == code, r.text


async def test_placeholder_only_a_door_read_never_stands_in_for_a_stale_stored_proof(client, monkeypatch,
                                                                                    door_mounted):
    monkeypatch.setenv(FLAG, "1")
    await seed(monkeypatch, proof_age_days=STALE)
    await placeholder_only()
    r = await create(client, monkeypatch, door_read=found())
    assert error(r) == "row_variant_unverified", r.text


# ── a variant whose own sku has no offer: the placeholder's price, under the existing sole gate, must be the store's ──

async def offer_on_the_placeholder_only(price="13.99"):
    """The mirror's usual shape: the real variant sku carries no offer; the `::canonical` placeholder carries it."""
    placeholder = PRODUCT + reap._CANONICAL_SKU_SUFFIX
    seller = await database.fetch_val("SELECT merchant_id FROM catalog_products WHERE product_key = :pk",
                                      {"pk": PRODUCT})
    await database.execute(
        "INSERT INTO catalog_skus (sku_key,product_key,merchant_id,platform,source_product_id,source_variant_id,title,"
        "currency) VALUES (:sku,:pk,:seller,'external_seed','x',:pk,'Default','USD')",
        {"sku": placeholder, "pk": PRODUCT, "seller": seller})
    await database.execute(
        "UPDATE catalog_offers SET sku_key = :ph, merchant_effective_price = :price WHERE sku_key = :sku",
        {"ph": placeholder, "price": price, "sku": SKU})


async def test_a_placeholder_priced_variant_buys_on_a_door_read_at_the_same_price(client, monkeypatch, door_mounted):
    monkeypatch.setenv(FLAG, "1")
    await seed(monkeypatch, proof_age_days=STALE)
    await offer_on_the_placeholder_only()
    r = await create(client, monkeypatch, door_read=found())
    assert error(r) == "amount_over_limit", r.text


async def test_a_placeholder_priced_variant_at_another_price_than_the_store_is_refused(client, monkeypatch,
                                                                                     door_mounted):
    monkeypatch.setenv(FLAG, "1")
    await seed(monkeypatch, proof_age_days=STALE)
    await offer_on_the_placeholder_only()
    r = await create(client, monkeypatch, door_read=found(price_minor=1299))
    assert error(r) == "row_price_stale", r.text


async def test_a_placeholder_never_prices_a_variant_of_a_product_the_stored_proof_says_has_several(client, monkeypatch,
                                                                                                door_mounted):
    monkeypatch.setenv(FLAG, "1")
    await seed(monkeypatch, proof_age_days=STALE)
    await offer_on_the_placeholder_only()
    await database.execute("UPDATE external_product_seeds SET seed_data = replace(seed_data, :a, :b) WHERE id = :id",
                           {"a": '"live_variant_count": 1', "b": '"live_variant_count": 2', "id": SEED})
    r = await create(client, monkeypatch, door_read=found())
    assert error(r) == "row_unpriced", r.text
