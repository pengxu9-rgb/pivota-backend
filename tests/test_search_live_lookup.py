"""A search tells the gateway which store page and which options to read, so an overdue listing can be checked live.

The seed comes from the real import and passes the real age check, the real v1 builder and the real v2 projection.
Hosts, names and ids are made up.
"""
import json
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from routes import agent_api, agent_v2
from routes.agent_shop_gateway import _live_lookup_variant_id
from services.seed_live_lookup import LIVE_LOOKUP_FLAG, LIVE_LOOKUP_KEY, live_lookup_for_search, live_lookup_variant_id
from services.seller_admission import exclusion_check
from tests.test_agent_search_seed_data_egress import _CASES as V1_EXITS
from tests.test_search_listed_options import BASE, HOST, seed_row, stable

PAGE = f"https://{HOST}/products/harbor-tee"


@pytest.fixture(autouse=True)
def switches(monkeypatch):
    monkeypatch.setenv(LIVE_LOOKUP_FLAG, "1")
    monkeypatch.setenv("SELLER_EXCLUSION", "off")


def listing(sizes=("S", "M"), *, days=20, **changes):
    """One stored listing whose page and content a refresh last read `days` ago (None: imported, never refreshed)."""
    at = datetime.now(timezone.utc) - timedelta(days=days or 0)
    row = seed_row([("Size", list(sizes))], [(s,) for s in sizes])
    if days is not None:
        row["seed_data"]["snapshot"] = {"extracted_at": at.isoformat()}
    return {"id": "seed-1", "status": "active", "market": "US", "domain": HOST, **row, "updated_at": at,
            "destination_checked_at": at, "destination_http_status": 200, "destination_verdict": "alive",
            "destination_failure_streak": 0, **changes}


async def v1(row, for_search=True):
    req = type("FakeRequest", (), {"base_url": "https://api.example/"})()
    return await agent_api._build_external_seed_product(req=req, seed_row=row, allowed_domains=[HOST], for_search=for_search)


def v2(product, asked=True, records=()):
    snapshot = exclusion_check.ExclusionSnapshot(tuple(records), {}, time.monotonic())
    return agent_v2._canonicalize_search_product(product, live_snapshot=snapshot if asked else None)


def options(*sizes):
    return [{"lookup_variant_id": str(BASE + n), "title": s} for n, s in enumerate(sizes, 1)]


@pytest.mark.asyncio
@pytest.mark.parametrize("days,reasons", [
    (1, []), (20, ["destination_stale", "stale_snapshot"]), (None, ["stale_snapshot"]),
], ids=["fresh", "overdue", "just imported"])
async def test_search_sends_the_page_and_every_option_with_no_stored_price(days, reasons):
    product = await v1(listing(days=days))
    out = v2(product)
    overdue = bool(reasons)
    assert out["commerce_verification"]["required"] is overdue
    assert product["commerce_verification"]["reasons"] == reasons
    assert out[LIVE_LOOKUP_KEY] == {"currency": "USD", "options": options("S", "M"), "url": PAGE}
    assert [o["price"] for o in out["offers"]] == ([None] if overdue else ["24.0", "24.0"])


@pytest.mark.asyncio
async def test_nothing_moves_unless_it_is_asked_for_and_switched_on(monkeypatch):
    row = listing()
    on = await v1(row)
    assert {**v2(on, asked=False), LIVE_LOOKUP_KEY: v2(on)[LIVE_LOOKUP_KEY]} == v2(on)
    assert LIVE_LOOKUP_KEY not in v2(on, asked=False)
    assert LIVE_LOOKUP_KEY not in await v1(row, for_search=False)
    monkeypatch.delenv(LIVE_LOOKUP_FLAG)
    off = await v1(row)
    assert LIVE_LOOKUP_KEY not in off
    assert {**stable(off), LIVE_LOOKUP_KEY: on[LIVE_LOOKUP_KEY]} == stable(on)
    # A product cached while the switch was on.
    agent_api._put_cached_external_seed_products("live-lookup-test", [on])
    assert LIVE_LOOKUP_KEY not in agent_api._get_cached_external_seed_products("live-lookup-test")[0]
    monkeypatch.setenv(LIVE_LOOKUP_FLAG, "1")
    assert LIVE_LOOKUP_KEY in agent_api._get_cached_external_seed_products("live-lookup-test")[0]


def _variant(row, n=0):
    return row["seed_data"]["variants"][n]


@pytest.mark.asyncio
@pytest.mark.parametrize("spoil", [
    lambda row: _variant(row).update(variant_id="SKU-1", id=None, url=None),          # one option has no number
    lambda row: _variant(row).update(url=f"{PAGE}?variant={BASE + 9}"),              # or two
    lambda row: _variant(row, 1).update(variant_id=str(BASE + 1), id=str(BASE + 1), url=None),  # or its sibling's
], ids=["no number", "two numbers", "same number"])
async def test_every_option_or_none(spoil):
    row = listing()
    spoil(row)
    assert LIVE_LOOKUP_KEY not in await v1(row)


@pytest.mark.asyncio
async def test_no_more_options_than_one_lookup_answers():
    sizes = [f"Size {n}" for n in range(11)]
    assert len((await v1(listing(sizes[:10])))[LIVE_LOOKUP_KEY]["options"]) == 10
    assert LIVE_LOOKUP_KEY not in await v1(listing(sizes))
    bare = listing()
    bare["seed_data"]["variants"] = []
    assert LIVE_LOOKUP_KEY not in await v1(bare)


@pytest.mark.asyncio
async def test_only_age_can_be_answered_by_a_live_read(monkeypatch):
    """A listing also blocked for another reason is not one the store's price would settle."""
    real = agent_api.should_block_external_referral_runtime

    async def also_wrong_currency(row, **kwargs):
        blocked, status = await real(row, **kwargs)
        status.blocker_anomaly_types.append("currency_mismatch")
        return blocked, status

    product = await v1(listing())
    assert product["external_referral_status"]["status"] == "blocked"
    product["external_referral_status"]["blocker_anomaly_types"].append("currency_mismatch")
    assert LIVE_LOOKUP_KEY not in v2(product)
    del product["external_referral_status"]["blocker_anomaly_types"]
    assert LIVE_LOOKUP_KEY not in v2(product), "blocked, and it does not say why"
    monkeypatch.setattr(agent_api, "should_block_external_referral_runtime", also_wrong_currency)
    assert LIVE_LOOKUP_KEY not in await v1(listing())


@pytest.mark.asyncio
async def test_the_page_follows_the_public_link_rules(monkeypatch):
    product = await v1(listing())
    assert LIVE_LOOKUP_KEY not in v2({**product, "canonical_url": f"https://{HOST}/cart/1:1"})
    assert LIVE_LOOKUP_KEY not in v2({**product, "canonical_url": "https://other.example/products/harbor-tee"})
    monkeypatch.setattr(exclusion_check, "snapshot_record_for", lambda *a, **k: object())
    assert LIVE_LOOKUP_KEY not in v2(product), "an excluded seller"


@pytest.mark.asyncio
async def test_the_public_link_switch_still_refuses_an_overdue_listing():
    product = await v1(listing())
    snapshot = exclusion_check.ExclusionSnapshot((), {}, time.monotonic())
    assert "canonical_url" not in agent_v2._canonicalize_search_product(product, lookup_snapshot=snapshot)


@pytest.mark.asyncio
@pytest.mark.parametrize("days", [1, 20])
@pytest.mark.parametrize("public", ["0", "1"])
@pytest.mark.parametrize("switch,asked,sent", [("1", True, True), ("1", False, False), ("0", True, False), ("1", "true", False)])
async def test_the_search_route_sends_it_only_when_asked(monkeypatch, switch, asked, sent, public, days):
    """`public`: the older switch, which puts a fresh listing's address on the row itself. Neither turns on the other."""
    from fastapi import BackgroundTasks, Request
    from services import agent_decision_event_store

    product = await v1(listing(days=days))
    monkeypatch.setenv(LIVE_LOOKUP_FLAG, switch)
    monkeypatch.setenv("AGENT_V2_PUBLIC_SEED_LOOKUP_ENABLED", public)
    monkeypatch.setattr(agent_v2, "agent_v1_search_products", AsyncMock(return_value={"products": [product]}))
    refresh = AsyncMock(return_value=exclusion_check.ExclusionSnapshot((), {}, time.monotonic()))
    monkeypatch.setattr(exclusion_check, "current_snapshot", refresh)
    for name in ("record_decision_candidates", "record_decision_event", "record_exposure_events", "resolve_card_identities"):
        monkeypatch.setattr(agent_decision_event_store, name, AsyncMock())
    body = agent_v2.SearchProductsRequest(query="harbor tee", market="US", include_live_lookup=asked)
    answer = await agent_v2.search_products_v2(
        Request({"type": "http", "query_string": b"", "headers": []}), body, BackgroundTasks(), context=None)
    [row] = answer["products"]
    assert (LIVE_LOOKUP_KEY in row) is sent and refresh.await_count == int(sent or public == "1")
    assert ("canonical_url" in row) is (public == "1" and days == 1)
    assert not {"price", "in_stock", "availability"} & set(json.dumps(row.get(LIVE_LOOKUP_KEY, {})).split('"'))


@pytest.fixture
def real_search(monkeypatch):
    """The real app over one overdue listing: (GET, POST v2, what the builder handed the search, which return answered)."""
    from fastapi.testclient import TestClient

    from main import app
    from services import agent_search_gateway_proxy
    from tests.test_agent_search_seed_data_egress import _patch_search

    real_block = agent_api.should_block_external_referral_runtime
    row = listing()
    row["seed_data"].update(category="Skincare", category_path="beauty/skincare/treat/serum", product_type="Serum")
    calls = _patch_search(monkeypatch, [row])  # a beauty item, so the beauty route answers with it too
    monkeypatch.setattr(agent_api, "should_block_external_referral_runtime", real_block)
    monkeypatch.setattr(agent_api, "EXTERNAL_REFERRAL_ALLOWED_DOMAINS", [HOST], raising=False)
    monkeypatch.delenv(agent_search_gateway_proxy.FLAG, raising=False)
    monkeypatch.setattr(exclusion_check, "current_snapshot",
                        AsyncMock(return_value=exclusion_check.ExclusionSnapshot((), {}, time.monotonic())))
    built, build = [], agent_api._build_external_seed_product

    async def spy(**kwargs):
        built.append(await build(**kwargs))
        return built[-1]

    monkeypatch.setattr(agent_api, "_build_external_seed_product", spy)
    client, key = TestClient(app), {"X-API-Key": "test-api-key"}

    def rows(res):
        assert res.status_code == 200, res.text[:300]
        assert built and all(LIVE_LOOKUP_KEY in p for p in built), "the builder made no block: nothing to leak"
        return res, res.json()["products"]

    return (lambda url: rows(client.get(url, headers=key)),
            lambda **body: rows(client.post("/agent/v2/products/search", headers=key, json=body)), calls)


@pytest.mark.parametrize("url,path", V1_EXITS)
def test_the_older_search_never_returns_it(real_search, url, path):
    """Those callers have no way to ask for it. Every return of agent_search_products, over HTTP."""
    get, _, calls = real_search
    res, rows = get(url)
    assert rows and calls["paths"][-1] == path
    assert LIVE_LOOKUP_KEY not in res.text


@pytest.mark.parametrize("asked", [True, False])
@pytest.mark.parametrize("body,path", [
    ({"query": "", "search_all_merchants": True, "fast_mode": True}, "cross_merchant_search_fast_mode"),
    ({"query": "", "merchant_id": "external_seed"}, "cross_merchant_browse_standard"),
    ({"query": "harbor tee"}, "cross_merchant_search_standard"),
], ids=["fast", "browse", "search"])
def test_the_v2_search_still_gets_it_from_every_return(real_search, body, path, asked):
    _, post, calls = real_search
    res, rows = post(**body, in_stock_only=False, limit=20, **({"include_live_lookup": True} if asked else {}))
    assert rows and calls["paths"][-1] == path
    if asked:
        assert [r[LIVE_LOOKUP_KEY] for r in rows] == [{"currency": "USD", "options": options("S", "M"), "url": PAGE}]
    else:
        assert LIVE_LOOKUP_KEY not in res.text


def test_one_cached_product_answers_both_searches_each_its_own_way(real_search, monkeypatch):
    """The two searches share the cached product: neither may leak the block to the other, nor strip it from the cache."""
    get, post, calls = real_search
    monkeypatch.setattr(agent_api, "AGENT_EXTERNAL_SEED_CACHE_ENABLED", True)
    monkeypatch.setenv("EXTERNAL_SEED_THIN_CACHE_REFRESH_FLOOR", "0")
    monkeypatch.setattr(agent_api, "_EXTERNAL_SEED_SEARCH_CACHE", type(agent_api._EXTERNAL_SEED_SEARCH_CACHE)())
    monkeypatch.setattr(agent_api, "_EXTERNAL_SEED_SEARCH_CACHE_INFLIGHT", {})
    old = lambda: get("/agent/v1/products/search?query=harbor%20tee&serving_market=US&limit=20&in_stock_only=false")
    new = lambda: post(query="harbor tee", in_stock_only=False, limit=20, include_live_lookup=True)
    fetches = []
    for search, sent in ((new, True), (old, False), (new, True)):
        res, rows = search()
        assert rows and (LIVE_LOOKUP_KEY in res.text) is sent
        fetches.append(calls["seed_fetches"])
    assert fetches[0] > 0 and len(set(fetches)) == 1, "the later two were not answered from the cache"


def test_a_route_that_says_nothing_drops_it():
    """The gateway proxy's answer (and any route added later) names no choice, so its products go without the block."""
    from services.agent_search_gateway_proxy import to_backend_envelope

    product = {"product_id": "p1", LIVE_LOOKUP_KEY: {"currency": "USD", "options": options("S")}}
    answer = to_backend_envelope(
        {"products": [product]}, limit=20, offset=0, query="q", category=None, min_price=None, max_price=None,
        in_stock_only=False, merchant_id=None, merchant_ids=None)
    assert answer["products"] == [{"product_id": "p1"}] and LIVE_LOOKUP_KEY in product


def test_offers_and_search_read_the_variant_number_the_same_way():
    assert _live_lookup_variant_id is live_lookup_variant_id
    assert live_lookup_for_search([], currency="USD", reasons=[]) is None, "nothing to ask about"
    # A long numeric sku is routinely a barcode: never the store's number, and never a second one.
    assert live_lookup_variant_id({"variant_id": str(BASE), "sku": "8809598451234"}) == str(BASE)
    assert live_lookup_variant_id({"sku": "8809598451234"}) is None
