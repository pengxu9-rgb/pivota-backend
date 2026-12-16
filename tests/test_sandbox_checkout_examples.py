"""Sandbox identity, credential boundary, fallback and response handling without a DB."""
import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import asyncpg.exceptions as asyncpg_errors
import httpx
import pytest
from fastapi import FastAPI, HTTPException

from routes import sandbox_checkout_examples as examples
from routes.agent_auth import get_agent_context
from db.database import database

URL = "/agent/v2/commerce/purchases/sandbox/examples"
KEY = "ak_test_" + "a" * 64


@pytest.fixture
async def api(monkeypatch):
    monkeypatch.setenv("PIVOTA_ENV", "sandbox")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "pivota-sandbox")
    monkeypatch.setenv("REAP_AGENTIC_SIMULATE_CHECKOUT", "COMPLETED")
    app = FastAPI()
    app.include_router(examples.router)
    calls = []

    async def fake_auth():
        calls.append("auth")
        raise HTTPException(401)

    app.dependency_overrides[get_agent_context] = fake_auth
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield client, app, calls


@pytest.mark.parametrize("name,value", [
    ("PIVOTA_ENV", "production"), ("PIVOTA_ENV", "staging"), ("PIVOTA_ENV", ""),
    ("GOOGLE_CLOUD_PROJECT", "other"), ("REAP_AGENTIC_SIMULATE_CHECKOUT", ""),
])
async def test_dark_before_auth(api, monkeypatch, name, value):
    client, _, calls = api
    monkeypatch.setenv(name, value)
    assert (await client.get(URL, headers={"X-API-Key": KEY})).status_code == 404
    assert not calls


async def test_test_key_format_alone_never_authenticates(api):
    client, _, calls = api
    for headers in [{}, {"X-API-Key": "ak_live_" + "a" * 64},
                    {"X-API-Key": KEY, "X-Checkout-Token": "test"},
                    {"X-API-Key": KEY, "X-Agent-User-JWT": "test"},
                    {"X-API-Key": KEY, "Authorization": "Bearer other"},
                    [("X-API-Key", KEY), ("X-API-Key", KEY)]]:
        assert (await client.get(URL, headers=headers)).status_code == 401
    assert not calls
    assert (await client.get(URL, headers={"X-API-Key": KEY})).status_code == 401
    assert calls == ["auth"]


async def test_safe_failure(api, monkeypatch):
    client, app, _ = api
    app.dependency_overrides[get_agent_context] = lambda: SimpleNamespace()

    async def broken(context):
        raise RuntimeError("db detail")

    monkeypatch.setattr(examples, "_examples", broken)
    res = await client.get(URL, headers={"X-API-Key": KEY})
    assert res.status_code == 503 and "db detail" not in res.text


async def test_skip_refused_then_return_two_inside_read_only_snapshot(monkeypatch):
    monkeypatch.setattr(examples, "IS_POSTGRES", True)
    monkeypatch.setattr(examples.cart, "_create_off_reason", lambda: None)
    monkeypatch.setenv("AGENT_PURCHASE_LEDGER_ENABLED", "1")
    monkeypatch.setenv("PAYMENT_ORCHESTRATOR_ENABLED", "1")
    monkeypatch.setenv("REAP_AGENTIC_CART_LINK_ENABLED", "1")
    monkeypatch.delenv("PARTNER_AGENT_RUN_CONDITION_RAILS", raising=False)
    monkeypatch.delenv("REAP_AGENTIC_CART_LINK_ENRICHMENT_ENABLED", raising=False)
    log = []

    @asynccontextmanager
    async def transaction():
        log.append("begin")
        yield
        log.append("end")

    async def execute(sql):
        log.append(sql)

    async def fetch_all(sql, params):
        return [0, 1, 2, 3, 4]

    async def example(candidate, context):
        log.append(candidate)
        if candidate == 0:
            raise examples.rail.PurchaseRefused("row_variant_unverified")
        return {"number": candidate} if candidate != 1 else None

    monkeypatch.setattr(database, "transaction", transaction)
    monkeypatch.setattr(database, "execute", execute)
    monkeypatch.setattr(database, "fetch_all", fetch_all)
    monkeypatch.setattr(examples, "_example", example)
    assert await examples._examples(SimpleNamespace(allowed_merchants=[])) == []
    assert not log
    assert await examples._examples(SimpleNamespace(allowed_merchants=None)) == [{"number": 2}, {"number": 3}]
    assert log[0] == "begin" and log[1].endswith("READ ONLY")
    assert log[3:] == [0, 1, 2, 3, "end"]


# ── the store page handed out for the product-URL lane ─────────────────────────────────────────

SHOP = "shop.example"


@pytest.mark.parametrize("row,page", [
    ({"destination_url": f"https://{SHOP}/products/lip-ink"}, f"https://{SHOP}/products/lip-ink"),
    ({"canonical_url": f"https://www.{SHOP}/products/lip-ink/", "destination_url": f"https://{SHOP}/products/x"},
     f"https://www.{SHOP}/products/lip-ink"),
    ({"canonical_url": "", "destination_url": f"https://{SHOP}/products/lip-ink?variant=1#reviews"},
     f"https://{SHOP}/products/lip-ink"),
    ({"canonical_url": f"HTTPS://{SHOP.upper()}:443/products/Lip-Ink"}, f"https://{SHOP}/products/Lip-Ink"),
    ({"canonical_url": f" https://{SHOP}/products/lip_ink-2 "}, f"https://{SHOP}/products/lip_ink-2"),
    ({"canonical_url": f"https://{SHOP}/products/-x"}, f"https://{SHOP}/products/-x"),
])
def test_store_page_is_the_seed_page_without_query_or_fragment(row, page):
    assert examples._store_page(row, SHOP) == page


@pytest.mark.parametrize("url", [
    None, "", f"http://{SHOP}/products/lip-ink", f"ftp://{SHOP}/products/lip-ink",
    f"https://{SHOP}:8443/products/lip-ink", f"https://{SHOP}:bad/products/lip-ink",
    "https://buyer:pw" + chr(64) + f"{SHOP}/products/lip-ink", "https://buyer" + chr(64) + f"{SHOP}/products/lip-ink",
    f"https://uk.{SHOP}/products/lip-ink", f"https://{SHOP}.evil.example/products/lip-ink",
    f"https://www.www.{SHOP}/products/lip-ink", f"https://{SHOP}./products/lip-ink", "https://203.0.113.7/products/x",
    f"https://{SHOP}/", f"https://{SHOP}/products/", f"https://{SHOP}/products/a/b",
    f"https://{SHOP}/collections/all/products/lip-ink", f"https://{SHOP}/en-us/products/lip-ink",
    f"https://{SHOP}/products/lip ink", f"https://{SHOP}/products/lip-inké", f"https://{SHOP}/products/caf%C3%A9",
    f"https://{SHOP}/products/lip.ink", f"https://{SHOP}/products/lip~ink", f"https://{SHOP}/products/" + "a" * 256,
])
def test_store_page_refuses_every_other_shape(url):
    assert examples._store_page({"canonical_url": url}, SHOP) is None


@pytest.fixture
def savepoints(monkeypatch):
    """The store-page read's savepoint, without a database: records each one entered and how it ended."""
    log = []

    @asynccontextmanager
    async def transaction():
        log.append("savepoint")
        try:
            yield
        except BaseException as exc:
            log.append("rolled back: " + type(exc).__name__)
            raise
        log.append("released")

    monkeypatch.setattr(database, "transaction", transaction)
    return log


async def test_store_page_fields_only_when_the_lane_resolves_this_product(monkeypatch, savepoints):
    seen = []

    async def resolves(*, normalized_url, market_country):
        seen.append((normalized_url, market_country))
        return answer

    monkeypatch.setattr(examples.merchant_item, "resolve_product_key", resolves)
    row = {"destination_url": f"https://www.{SHOP}/products/Lip-Ink/"}
    answer = "prod::this"
    assert await examples._store_page_fields(row, merchant_domain=SHOP, product_key="prod::this", variant_id="7") == {
        "merchant_domain": SHOP, "product_url": f"https://www.{SHOP}/products/Lip-Ink"}
    assert seen == [(f"{SHOP}/products/lip-ink", "US")]
    answer = "prod::another"
    assert await examples._store_page_fields(row, merchant_domain=SHOP, product_key="prod::this", variant_id="7") == {}

    async def refuses(**kwargs):
        raise examples.rail.PurchaseRefused("product_ambiguous")

    monkeypatch.setattr(examples.merchant_item, "resolve_product_key", refuses)
    assert await examples._store_page_fields(row, merchant_domain=SHOP, product_key="prod::this", variant_id="7") == {}


@pytest.mark.parametrize("error", [
    asyncpg_errors.QueryCanceledError("canceling statement due to statement timeout"),
    asyncpg_errors.DivisionByZeroError("division by zero"),
    asyncpg_errors.InFailedSQLTransactionError("current transaction is aborted"),
    asyncio.TimeoutError(),
])
async def test_a_failed_store_page_read_leaves_the_pair_off_and_names_no_page(monkeypatch, savepoints, caplog, error):
    """Decided: a database error or timeout while checking the page omits the pair; the example stays
    (the route never answers 503 for it). The read ran in a savepoint, which is rolled back."""
    async def fails(**kwargs):
        raise error

    monkeypatch.setattr(examples.merchant_item, "resolve_product_key", fails)
    row = {"canonical_url": f"https://{SHOP}/products/lip-ink?email=buyer%40example.test"}
    with caplog.at_level("WARNING", logger=examples.logger.name):
        assert await examples._store_page_fields(row, merchant_domain=SHOP, product_key="prod::this", variant_id="7") == {}
    assert savepoints == ["savepoint", "rolled back: " + type(error).__name__]
    [record] = [r for r in caplog.records if r.name == examples.logger.name]
    assert record.getMessage() == "sandbox checkout example store page omitted (%s)" % type(error).__name__
    assert SHOP not in record.getMessage() and "lip-ink" not in record.getMessage()


async def test_only_database_errors_and_timeouts_are_absorbed(monkeypatch, savepoints):
    async def breaks(**kwargs):
        raise RuntimeError("a bug, not a failed read")

    monkeypatch.setattr(examples.merchant_item, "resolve_product_key", breaks)
    with pytest.raises(RuntimeError):
        await examples._store_page_fields({"canonical_url": f"https://{SHOP}/products/lip-ink"},
                                          merchant_domain=SHOP, product_key="prod::this", variant_id="7")
