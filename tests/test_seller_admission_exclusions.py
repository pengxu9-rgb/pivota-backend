"""routes/admin_seller_exclusions.py over services/seller_admission/exclusions.py, on the test database (SQLite).

  * the dial: off by default, and off means the app's own 404 for an admin and an anonymous caller alike;
  * the guard: an admin sign-in JWT gets in; the admin key, no token, and non-admin roles do not;
  * each refusal, one bad field per test, against an otherwise valid request;
  * the dry run's counts, over rows the real writers produce: seed rows from the enrichment agent's
    builder (services.catalog_enrichment_agent.ingestion._build_seed_inserts), catalog products and offers
    from services.catalog_sync_service.ingest_standard_products, issued links from
    services.commerce_attribution_service.issue_clicks, a checkout from db.reap_agentic_ledger.create_purchase;
  * the write, then the lift; nothing is deleted.

Migration 303's own table, CHECKs, trigger and SQL functions are Postgres's: tests/test_seller_admission_m1_postgres.py.
This suite uses a SQLite copy of the table with the same columns (303's, and 304's `origin` without a default) and the
live-key unique index, so the route's own logic runs here.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sys
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List

import httpx
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from db.database import IS_POSTGRES, database  # noqa: E402
from services.seller_admission import exclusions  # noqa: E402

pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="the SQLite arm; migration 303 on Postgres is the _m1_postgres file")

RUN = uuid.uuid4().hex[:8]
DOMAIN = f"examplestore-{RUN}.test"
OTHER_DOMAIN = f"otherstore-{RUN}.test"
RETAILER = f"bigretailer-{RUN}.test"
BRAND = "Brand Alpha"
OTHER_BRAND = "Brand Beta"
FLAG = "SELLER_EXCLUSION_WRITE"
EVIDENCE = [{"source": "https://www.example.com/notice", "read_at": "2026-11-28"}]

_SQLITE_ADMISSIONS = """
CREATE TABLE seller_admissions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    selling_domain TEXT NOT NULL,
    brand_key TEXT NOT NULL CHECK (brand_key <> ''),
    market TEXT NOT NULL,
    tier TEXT NOT NULL CHECK (tier IN (
        'brand_own', 'authorised', 'verified_retailer', 'established', 'unverified', 'excluded')),
    -- migration 304: named by every writer, no default.
    origin TEXT NOT NULL CHECK (origin IN ('person', 'lane_request', 'coverage_gap_check')),
    covered_merchant_ids TEXT NOT NULL DEFAULT '{}',
    evidence TEXT NOT NULL DEFAULT '[]',
    reviewer TEXT,
    owner_go_ref TEXT,
    decided_at TIMESTAMP,
    expires_at TIMESTAMP,
    withdrawn_at TIMESTAMP,
    withdrawn_by TEXT,
    withdraw_reason TEXT,
    withdraw_owner_go_ref TEXT,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK (tier <> 'excluded' OR market = '*')
)
"""
_SQLITE_LIVE_KEY = (
    "CREATE UNIQUE INDEX ux_seller_admissions_live_key ON seller_admissions (selling_domain, brand_key, market) "
    "WHERE withdrawn_at IS NULL"
)
_SQLITE_SETTINGS = (
    "CREATE TABLE seller_admission_settings (id BOOLEAN PRIMARY KEY DEFAULT 1, admission_mode TEXT NOT NULL "
    "DEFAULT 'off', cutoff_at TIMESTAMP, marking BOOLEAN NOT NULL DEFAULT 0, updated_by TEXT, updated_at TIMESTAMP)"
)
_SQLITE_NEVER_DELETED = (
    "CREATE TRIGGER seller_admissions_never_deleted BEFORE DELETE ON seller_admissions "
    "BEGIN SELECT RAISE(ABORT, 'seller_admissions rows are never deleted'); END"
)

#: The seed columns migration 044 (and later ones) give external_product_seeds that the enrichment builder fills.
_SEED_COLUMNS = (
    ("external_product_id", "TEXT"), ("market", "TEXT"), ("tool", "TEXT"), ("title", "TEXT"),
    ("image_url", "TEXT"), ("price_amount", "REAL"), ("price_currency", "TEXT"), ("destination_url", "TEXT"),
    ("canonical_url", "TEXT"), ("domain", "TEXT"), ("attached_product_key", "TEXT"), ("status", "TEXT"),
    ("availability", "TEXT"), ("seed_data", "TEXT"),
)


async def _columns(table: str) -> set:
    return {str(dict(r)["name"]) for r in await database.fetch_all(f"PRAGMA table_info({table})")}


async def _table_exists(name: str) -> bool:
    row = await database.fetch_one("SELECT 1 AS x FROM sqlite_master WHERE type = 'table' AND name = :n", {"n": name})
    return row is not None


@pytest.fixture
async def db(monkeypatch):
    async with admission_tables(monkeypatch):
        yield


@contextlib.asynccontextmanager
async def admission_tables(monkeypatch):
    """The admission table (this suite's own, dropped after), and the tables the dry run reads: built when
    missing and dropped after, patched (never dropped) when another file built them, our rows removed.
    tests/test_seller_admission_backmark.py builds on it."""
    from db.catalog import catalog_offers, catalog_products
    from db.commerce_attribution import surface_click_events
    from tests.model_schema import ensure_model_tables
    from tests.schema_guard_tables import schema_guard_tables

    monkeypatch.setenv(FLAG, "true")
    monkeypatch.setenv("KNOWN_RETAILER_DOMAINS", RETAILER)
    was_connected = database.is_connected
    if not was_connected:
        await database.connect()
    async with schema_guard_tables(required=["a2a_rail_purchases", "reap_agentic_purchases"]):
        if not database.is_connected:
            await database.connect()
        created = [t for t in ("external_product_seeds", "catalog_products", "catalog_offers", "surface_click_events")
                   if not await _table_exists(t)]
        await ensure_model_tables([catalog_products, catalog_offers, surface_click_events])
        await database.execute("CREATE TABLE IF NOT EXISTS external_product_seeds (id TEXT PRIMARY KEY)")
        present = await _columns("external_product_seeds")
        for column, kind in _SEED_COLUMNS:
            if column not in present:
                await database.execute(f"ALTER TABLE external_product_seeds ADD COLUMN {column} {kind}")
        await database.execute("DROP TABLE IF EXISTS seller_admissions")
        await database.execute("DROP TABLE IF EXISTS seller_admission_settings")
        await database.execute(_SQLITE_ADMISSIONS)
        await database.execute(_SQLITE_SETTINGS)
        await database.execute("INSERT INTO seller_admission_settings (id) VALUES (1)")
        await database.execute(_SQLITE_LIVE_KEY)
        await database.execute(_SQLITE_NEVER_DELETED)
        try:
            yield
        finally:
            like = {"a": f"%{RUN}%"}
            await database.execute("DROP TABLE IF EXISTS seller_admissions")
            await database.execute("DROP TABLE IF EXISTS seller_admission_settings")
            await database.execute("DELETE FROM external_product_seeds WHERE id LIKE :a", like)
            await database.execute("DELETE FROM catalog_offers WHERE merchant_id LIKE :a", like)
            await database.execute("DELETE FROM catalog_products WHERE merchant_id LIKE :a", like)
            await database.execute("DELETE FROM surface_click_events WHERE click_id LIKE :a", like)
            await database.execute("DELETE FROM reap_agentic_purchases WHERE merchant_domain LIKE :a", like)
            await database.execute("DELETE FROM a2a_rail_purchases WHERE merchant_domain LIKE :a", like)
            for table in reversed(created):
                await database.execute(f"DROP TABLE IF EXISTS {table}")
    if not was_connected and database.is_connected:
        await database.disconnect()


# ── rows, from the real writers ──────────────────────────────────────────────────────────────────────────


async def plant_seeds(domain: str, brand: str, n: int, *, status: str = "active") -> None:
    """Seed rows exactly as the enrichment agent's builder makes them, inserted with its columns."""
    from services.catalog_enrichment_agent.ingestion import _build_seed_inserts

    tag = uuid.uuid4().hex[:6]
    for i in range(n):
        product_key = f"pk_{RUN}_{tag}_{i}"
        rows = _build_seed_inserts(
            product_key=product_key,
            pdp_payload={"product_name": f"Product {i}", "brand": brand, "currency": "USD", "source_role": "retailer"},
            offers=[{
                "canonical_url": f"https://www.{domain}/products/item-{tag}-{i}",
                "destination_url": f"https://www.{domain}/products/item-{tag}-{i}",
                "seller_domain": domain,
                "price": 12.5,
                "in_stock": True,
            }],
        )
        for row in rows:
            row = dict(row, id=f"{row['id']}-{RUN}", status=status)
            await database.execute(
                "INSERT INTO external_product_seeds (id, external_product_id, market, tool, title, image_url, "
                "price_amount, price_currency, destination_url, canonical_url, domain, attached_product_key, status, "
                "availability, seed_data) VALUES (:id, :external_product_id, :market, :tool, :title, :image_url, "
                ":price_amount, :price_currency, :destination_url, :canonical_url, :domain, :attached_product_key, "
                ":status, :availability, :seed_data)",
                {k: row[k] for k in ("id", "external_product_id", "market", "tool", "title", "image_url",
                                     "price_amount", "price_currency", "destination_url", "canonical_url",
                                     "domain", "attached_product_key", "status", "availability", "seed_data")},
            )


async def plant_catalog(monkeypatch, domain: str, brand: str, n: int) -> None:
    """Catalog products and offers as ingest_standard_products writes them: its rows are captured at its
    upsert seam, then inserted into the real tables."""
    import services.catalog_sync_service as sync
    from db.catalog import catalog_offers, catalog_products

    captured: List[tuple] = []

    class _Tx:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    async def _capture(table, _pk, values):
        captured.append((table.name, dict(values)))

    async def _none(*_a, **_k):
        return None

    async def _zero(*_a, **_k):
        return 0

    async def _sku_key(**kwargs):
        return sync.make_catalog_sku_key(kwargs["product_key"], kwargs["source_variant_id"])

    merchant = f"merch_{RUN}_{domain.split('.')[0]}"
    with monkeypatch.context() as m:
        m.setattr(sync.database, "transaction", lambda: _Tx())
        m.setattr(sync.database, "execute", _none)
        m.setattr(sync, "upsert_catalog_merchant", _none)
        m.setattr(sync, "_upsert_by_pk", _capture)
        m.setattr(sync, "_upsert_field_fact", _none)
        m.setattr(sync, "_append_snapshot", _none)
        m.setattr(sync, "_replace_child_rows_multi", _zero)
        m.setattr(sync, "_resolve_catalog_sku_key", _sku_key)
        m.setattr(sync, "_schedule_fashion_enrichment", lambda **_k: None)
        await sync.ingest_standard_products(
            merchant_id=merchant,
            platform="shopify",
            product_payloads=[{
                "id": f"p{i}", "product_id": f"p{i}", "merchant_id": merchant, "platform": "shopify",
                "title": f"Item {i}", "brand": brand, "vendor": brand, "price": 10.0, "currency": "USD",
                "variants": [{"id": f"v{i}", "title": "Default", "price": 10.0, "inventory_quantity": 3}],
            } for i in range(n)],
            source_system="shopify_products_sync",
            source_ref=f"batch_{RUN}",
            source_domain=domain,
        )
    tables = {"catalog_products": catalog_products, "catalog_offers": catalog_offers}
    for name, values in captured:
        if name in tables:
            known = {c.name for c in tables[name].columns}
            await database.execute(tables[name].insert().values({k: v for k, v in values.items() if k in known}))
    assert {name for name, _ in captured} >= {"catalog_products", "catalog_offers"}


async def plant_links(domain: str, n: int) -> None:
    from services.commerce_attribution_service import IssuedClick, issue_clicks

    await issue_clicks([
        IssuedClick(click_id=f"clk_{RUN}_{domain}_{i}", surface="offers_resolve", dest_domain=domain,
                    destination_url=f"https://{domain}/products/item-{i}")
        for i in range(n)
    ])


async def plant_checkout(domain: str) -> None:
    from db import reap_agentic_ledger as ledger

    await ledger.create_purchase(
        buyer_ref=f"bref_{RUN}", agent_id=f"agent_{RUN}", agent_user_ref_hash=f"hash_{RUN}",
        merchant_domain=domain, currency="USD", our_price_minor=1250,
    )


# ── calling the route ────────────────────────────────────────────────────────────────────────────────────


def _token(role: str = "admin", email: str = "reviewer-a@example.com") -> str:
    from utils.auth import create_access_token

    return create_access_token({"sub": f"u_{role}", "email": email, "role": role})


def _app():
    from fastapi import FastAPI

    from routes.admin_seller_exclusions import router

    app = FastAPI()
    app.include_router(router)
    return app


async def _call(path: str, body: Dict[str, Any], *, token: Any = "admin", headers: Dict[str, str] = None):
    sent = dict(headers or {})
    if token == "admin":
        sent["Authorization"] = f"Bearer {_token()}"
    elif token:
        sent["Authorization"] = f"Bearer {token}"
    transport = httpx.ASGITransport(app=_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        return await client.post(path, json=body, headers=sent)


async def _dry(domain: str = DOMAIN, brand: str = BRAND, **kw):
    return await _call("/admin/seller-exclusions/dry-run", {"domain": domain, "brand": brand, "evidence": EVIDENCE}, **kw)


async def _valid_body(domain: str = DOMAIN, brand: str = BRAND) -> Dict[str, Any]:
    resp = await _dry(domain, brand)
    assert resp.status_code == 200, resp.text
    return {
        "domain": domain, "brand": brand, "evidence": EVIDENCE, "owner_go_ref": "owner-go-2026-11-29-a",
        "confirm_counts": resp.json()["counts"], "as_of": resp.json()["as_of"], "requested_by_brand": False,
    }


async def _write(body: Dict[str, Any], **kw):
    return await _call("/admin/seller-exclusions", body, **kw)


async def _records() -> List[Dict[str, Any]]:
    return [dict(r) for r in await database.fetch_all("SELECT * FROM seller_admissions ORDER BY id")]


# ── the dial ─────────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("path", ["/admin/seller-exclusions/dry-run", "/admin/seller-exclusions",
                                  "/admin/seller-exclusions/1/lift"])
@pytest.mark.parametrize("token", ["admin", None])
async def test_off_by_default_every_route_is_not_found_and_nothing_is_written(db, monkeypatch, path, token):
    monkeypatch.delenv(FLAG, raising=False)
    resp = await _call(path, {"domain": DOMAIN, "brand": BRAND}, token=token)
    assert resp.status_code == 404
    assert resp.json() == {"detail": "Not Found"}
    assert await _records() == []


@pytest.mark.parametrize("value", ["", "0", "false", "off", "no"])
async def test_a_falsy_dial_is_off(db, monkeypatch, value):
    monkeypatch.setenv(FLAG, value)
    assert (await _dry()).status_code == 404


# ── the guard ────────────────────────────────────────────────────────────────────────────────────────────


async def test_an_admin_sign_in_jwt_is_accepted(db):
    assert (await _dry()).status_code == 200


async def test_the_admin_key_is_refused(db, monkeypatch):
    monkeypatch.setenv("ADMIN_API_KEY", f"test-admin-key-{RUN}")
    resp = await _dry(token=None, headers={"X-ADMIN-KEY": f"test-admin-key-{RUN}"})
    assert resp.status_code in (401, 403)
    body = await _valid_body()
    resp = await _write(body, token=None, headers={"X-ADMIN-KEY": f"test-admin-key-{RUN}"})
    assert resp.status_code in (401, 403)
    assert await _records() == []


async def test_no_token_is_refused(db):
    assert (await _dry(token=None)).status_code in (401, 403)


@pytest.mark.parametrize("role", ["merchant", "agent", "employee"])
async def test_non_admin_roles_are_refused(db, role):
    assert (await _dry(token=_token(role))).status_code == 403


async def test_the_router_carries_the_dial_then_the_admin_guard():
    from routes import admin_seller_exclusions as module
    from utils.auth import require_admin, require_admin_or_key

    calls = [d.dependency for d in module.router.dependencies]
    assert calls == [module._require_enabled, require_admin]
    assert require_admin_or_key not in calls


# ── the dry run ──────────────────────────────────────────────────────────────────────────────────────────


async def test_dry_run_counts_what_the_exclusion_would_touch(db, monkeypatch):
    await plant_seeds(DOMAIN, BRAND, 3)
    await plant_seeds(DOMAIN, BRAND, 1, status="disabled")  # not active: not counted
    await plant_seeds(DOMAIN, OTHER_BRAND, 2)  # another brand on the same store
    await plant_seeds(OTHER_DOMAIN, BRAND, 4)  # the same brand elsewhere
    await plant_catalog(monkeypatch, DOMAIN, BRAND, 2)
    await plant_catalog(monkeypatch, f"shop.{DOMAIN}", OTHER_BRAND, 1)  # a subdomain is the same seller
    await plant_catalog(monkeypatch, OTHER_DOMAIN, BRAND, 5)
    await plant_links(DOMAIN, 2)
    await plant_links(OTHER_DOMAIN, 3)
    await plant_checkout(DOMAIN)
    await plant_checkout(OTHER_DOMAIN)
    # A lookalike whose name ENDS with the key but is another registrable domain: never counted. A pattern of
    # '%' + key instead of '%.' + key would take it.
    lookalike = f"bad{DOMAIN}"
    await plant_seeds(lookalike, BRAND, 2)
    await plant_catalog(monkeypatch, lookalike, BRAND, 1)
    await plant_links(lookalike, 1)
    await plant_checkout(lookalike)

    one_brand = (await _dry(f"https://www.{DOMAIN}/collections/all", "BRAND ALPHA Inc.")).json()
    assert one_brand["key"] == {"selling_domain": DOMAIN, "brand_key": "brand alpha", "market": "*"}
    assert one_brand["counts"] == {
        "active_seed_rows": 3, "unsuppressed_offers": 2, "catalog_products": 2,
        # links and checkouts carry no brand: the whole domain's, an upper bound
        "issued_links_7d": 2, "open_checkouts": 1,
    }
    assert one_brand["unavailable"] == []
    # The mark covers every status: the disabled seed is marked too, so it stays excluded if re-activated.
    assert one_brand["marked_rows"] == {"external_product_seeds": 4, "catalog_offers": 2, "catalog_products": 2}
    assert one_brand["rows_to_mark"] == 8
    assert one_brand["over_backmark_cap"] is False
    assert one_brand["as_of"].endswith("Z")

    every_brand = (await _dry(DOMAIN, "*")).json()
    assert every_brand["key"]["brand_key"] == "*"
    assert every_brand["counts"] == {
        "active_seed_rows": 5, "unsuppressed_offers": 3, "catalog_products": 3,
        "issued_links_7d": 2, "open_checkouts": 1,
    }
    assert await _records() == [], "the dry run writes nothing"


async def test_a_suppressed_offer_is_not_counted(db, monkeypatch):
    await plant_catalog(monkeypatch, DOMAIN, BRAND, 2)
    await database.execute(
        "UPDATE catalog_offers SET suppression_reason = 'quarantined' WHERE merchant_id LIKE :a AND offer_id IN "
        "(SELECT offer_id FROM catalog_offers WHERE merchant_id LIKE :a LIMIT 1)", {"a": f"%{RUN}%"})
    counts = (await _dry()).json()["counts"]
    assert counts["unsuppressed_offers"] == 1
    assert counts["catalog_products"] == 2


async def test_over_the_backmark_cap_is_reported(db, monkeypatch):
    await plant_seeds(DOMAIN, BRAND, 3)
    monkeypatch.setattr(exclusions, "BACKMARK_CAP_ROWS", 2)
    result = (await _dry()).json()
    assert result["rows_to_mark"] == 3 and result["backmark_cap_rows"] == 2
    assert result["over_backmark_cap"] is True


@pytest.mark.parametrize("rows, over", [(10_000, False), (10_001, True)])
async def test_the_write_refuses_more_rows_to_mark_than_the_cap_and_allows_exactly_the_cap(db, monkeypatch, rows, over):
    """Amendment 3 item 2 at the real constant: exactly BACKMARK_CAP_ROWS rows to mark is written, one more is the
    named 409. Once live the record would be marked by the database on every covered write, past any cap."""
    assert exclusions.BACKMARK_CAP_ROWS == 10_000

    async def seeds(_key, _as_of):
        return 0, rows  # no active seed, `rows` seeds of any status to mark

    monkeypatch.setitem(exclusions._COUNTERS, "active_seed_rows", seeds)
    dry = (await _dry()).json()
    assert dry["rows_to_mark"] == rows and dry["over_backmark_cap"] is over
    resp = await _write(await _valid_body())
    if over:
        assert resp.status_code == 409, resp.text
        assert resp.json()["detail"]["refused"] == "over_backmark_cap"
        assert resp.json()["detail"]["rows_to_mark"] == rows
        assert await _records() == []
    else:
        assert resp.status_code == 200, resp.text
        assert len(await _records()) == 1


async def _boom(_key, _as_of):
    raise RuntimeError("no such table")


async def test_a_table_that_cannot_be_read_is_unavailable_not_zero(db, monkeypatch):
    monkeypatch.setitem(exclusions._COUNTERS, "open_checkouts", _boom)
    result = (await _dry()).json()
    assert result["counts"]["open_checkouts"] is None
    assert result["unavailable"] == ["open_checkouts"]
    assert result["rows_to_mark"] == 0, "checkouts are not marked rows"


@pytest.mark.parametrize("counter", ["active_seed_rows", "unsuppressed_offers", "catalog_products"])
async def test_an_unreadable_marked_count_makes_the_cap_unknown_not_false(db, monkeypatch, counter):
    await plant_seeds(DOMAIN, BRAND, 2)
    monkeypatch.setitem(exclusions._COUNTERS, counter, _boom)
    result = (await _dry()).json()
    assert result["counts"][counter] is None
    assert result["rows_to_mark"] is None
    assert result["over_backmark_cap"] is None


async def _refuses_before_counting(monkeypatch, domain: str, brand: str, code: str, status: int = 422):
    """The dry run and the write both refuse with `code`, and nothing was counted."""
    calls = []

    async def no_count(*a, **_k):
        calls.append(a)  # recorded, not raised: a raise could be swallowed by the code under test
        return {"counts": {}, "unavailable": [], "rows_to_mark": 0, "backmark_cap_rows": 0, "over_backmark_cap": False}

    body = await _valid_body() if code != "live_record_exists" else None
    with monkeypatch.context() as m:
        m.setattr(exclusions, "count_touched", no_count)
        resp = await _dry(domain=domain, brand=brand)
        assert resp.status_code == status and resp.json()["detail"]["refused"] == code, resp.text
        if body is not None:
            await _refusal(dict(body, domain=domain, brand=brand), code, status)
            assert await _records() == []
    assert calls == [], "counted before refusing"


async def test_dry_run_refuses_a_known_retailer_before_counting(db, monkeypatch):
    await _refuses_before_counting(monkeypatch, f"shop.{RETAILER}", BRAND, "known_retailer_host")


async def test_dry_run_refuses_an_international_domain_before_counting(db, monkeypatch):
    await _refuses_before_counting(monkeypatch, "b\u00fccher-alpha.test", BRAND, "international_domain")


@pytest.mark.parametrize("domain", ["%.%", "_._", "./", "ex ample.com", "a.%", "examplestore._test",
                                    "-examplestore.test", "examplestore-.test", "examplestore.t3st",
                                    "192.0.2.10", "http://192.0.2.10:8080/", "[2001:db8::1]",
                                    "https://[2001:db8::1]/", "2001:db8::1", "examplestore", ""])
async def test_an_invalid_host_is_refused_before_counting(db, monkeypatch, domain):
    if domain == "":
        # The body schema refuses an empty domain before the service sees it.
        assert (await _dry(domain=domain)).status_code == 422
        return
    await _refuses_before_counting(monkeypatch, domain, BRAND, "invalid_host")


@pytest.mark.parametrize("domain", ["myshopify.com", "https://www.co.uk/", "mybigcommerce.com",
                                    "https://www.github.io/", "com.vn"])
async def test_a_public_suffix_or_shared_platform_alone_is_refused(db, monkeypatch, domain):
    await _refuses_before_counting(monkeypatch, domain, BRAND, "shared_platform_host")


async def test_a_shared_platform_tenant_keys_to_its_own_host(db, monkeypatch):
    tenant = f"examplestore-{RUN}.mybigcommerce.com"
    await plant_seeds(tenant, BRAND, 2)
    await plant_seeds(f"otherstore-{RUN}.mybigcommerce.com", BRAND, 3)  # another tenant: never covered
    result = (await _dry(f"https://www.{tenant}/", "*")).json()
    assert result["key"]["selling_domain"] == tenant
    assert result["counts"]["active_seed_rows"] == 2


async def test_dry_run_refuses_a_key_it_cannot_form(db, monkeypatch):
    await _refuses_before_counting(monkeypatch, DOMAIN, "Inc.", "empty_brand_key")
    await _refuses_before_counting(monkeypatch, "examplestore.com.pe", BRAND, "unregistrable_domain")


@pytest.mark.parametrize("host", ["linksynergy.com", "https://click.linksynergy.com/deeplink?id=1", "prf.hn"])
def test_an_affiliate_tracking_host_is_refused_by_name(host):
    """The exclusion mark never takes an affiliate network's tracking host as a row's domain, so a record on one would
    cover nothing and its dry run would say 0: refused instead (307 review LOW 3)."""
    with pytest.raises(exclusions.ExclusionRefused) as refused:
        exclusions.exclusion_key(host, "Brand Alpha")
    assert refused.value.code == "affiliate_tracking_host"


def test_a_bad_domain_is_refused_before_a_version_dependent_brand():
    """The domain refusals come first, whatever the brand holds."""
    for domain, code in (("b\u00fccher-alpha.test", "international_domain"), ("examplestore.com.pe", "unregistrable_domain"),
                         ("myshopify.com", "shared_platform_host"), ("exa mple.test", "invalid_host")):
        with pytest.raises(exclusions.ExclusionRefused) as refused:
            exclusions.exclusion_key(domain, "Brand\U0001e030")
        assert refused.value.code == code, domain


@pytest.mark.parametrize("brand", ["Brand\U0001e030Alpha", "\U0001ccd6RAND", "Brand\u0295", "Brand\U00031350"])
async def test_a_brand_holding_a_version_dependent_code_point_is_refused_by_name(db, monkeypatch, brand):
    """Not "empty_brand_key": the brand is there, and its key is one the copies may read differently."""
    await _refuses_before_counting(monkeypatch, DOMAIN, brand, "version_dependent_brand")


@pytest.mark.parametrize("brand", ["* Inc", "\uff0a", "*\u2122", " * ", "* Co."])
async def test_a_brand_that_keys_to_the_wildcard_is_refused(db, monkeypatch, brand):
    await _refuses_before_counting(monkeypatch, DOMAIN, brand, "brand_normalises_to_wildcard")


async def test_only_a_literal_asterisk_means_every_brand(db):
    assert (await _dry(DOMAIN, "*")).json()["key"]["brand_key"] == "*"


async def test_dry_run_refuses_a_live_key_before_counting(db, monkeypatch):
    body = await _valid_body()
    assert (await _write(body)).status_code == 200
    await _refuses_before_counting(monkeypatch, DOMAIN, BRAND, "live_record_exists", 409)
    calls = []

    async def no_count(*a, **_k):
        calls.append(a)

    monkeypatch.setattr(exclusions, "count_touched", no_count)
    await _refusal(dict(body, owner_go_ref="owner-go-b"), "live_record_exists", 409)
    assert calls == []


def test_every_like_is_escaped():
    assert exclusions.like_escape("a_b%c\\d") == "a\\_b\\%c\\\\d"
    statements = {name: sql for name, sql in vars(exclusions).items() if name.endswith(("_SQL", "_SQL_POSTGRES",
                                                                                         "_SQL_SQLITE"))}
    likes = 0
    for name, sql in statements.items():
        for match in re.finditer(r"LIKE\s+:\w+(\s+ESCAPE\s+'\\')?", sql):
            likes += 1
            assert match.group(1), f"{name}: a LIKE without ESCAPE"
    assert likes >= 7


# ── the write: each refusal, one bad field each ──────────────────────────────────────────────────────────


async def test_a_valid_write_stores_one_live_exclusion_for_every_market(db):
    await plant_seeds(DOMAIN, BRAND, 2)
    body = await _valid_body()
    resp = await _write(body)
    assert resp.status_code == 200, resp.text
    result = resp.json()
    assert result["key"] == {"selling_domain": DOMAIN, "brand_key": "brand alpha", "market": "*"}
    # Nothing is marked from here: the back-mark is its own gated one-off, named with its exact command.
    assert "rows_marked" not in result
    assert result["backmark"] == "pending" and result["backmark_record_id"] == result["record_id"]
    assert result["backmark_dry_run_command"] == (
        f"scripts/ops/run_oneoff_job.sh -m jobs.seller_exclusion_backmark --admission-id {result['record_id']}")
    assert result["backmark_apply_command"] == result["backmark_dry_run_command"] + " --apply"
    assert result["marking"] is False and "marking is off" in result["marking_note"]
    [record] = await _records()
    assert record["id"] == result["record_id"]
    assert (record["selling_domain"], record["brand_key"], record["market"], record["tier"]) == (
        DOMAIN, "brand alpha", "*", "excluded")
    assert record["reviewer"] == "reviewer-a@example.com"
    assert record["origin"] == "person", "a person's exclusion says so (migration 304 has no default)"
    assert record["owner_go_ref"] == "owner-go-2026-11-29-a"
    assert json.loads(record["evidence"]) == EVIDENCE
    assert record["decided_at"] is not None and record["withdrawn_at"] is None


async def test_with_marking_on_the_write_says_so_and_still_starts_nothing(db, monkeypatch):
    await database.execute("UPDATE seller_admission_settings SET marking = 1")
    started = []
    import services.seller_admission.backmark as backmark

    async def no_run(*a, **k):
        started.append((a, k))

    monkeypatch.setattr(backmark, "run_backmark", no_run)
    result = (await _write(await _valid_body())).json()
    assert result["backmark"] == "pending" and result["marking"] is True and "marking_note" not in result
    assert started == [], "the route never starts the back-mark"


async def test_an_unreadable_marking_setting_is_unknown_not_on(db):
    await database.execute("DROP TABLE seller_admission_settings")
    result = (await _write(await _valid_body())).json()
    assert result["record_id"] and result["backmark"] == "pending"
    assert result["marking"] is None and result["marking_note"] == "the marking setting could not be read"


async def test_the_counts_reduce_a_row_as_the_mark_does(db, monkeypatch):
    """The dry run counts with the exclusion mark's reduction (row_keys): a URL, a port, a trailing dot and 'www.'
    reduced away; a seed's domain taken from its address when the column is empty; an affiliate tracking host
    never the seller; a seed's brand from its vendor when it states no brand."""
    from services.catalog_enrichment_agent.ingestion import _build_seed_inserts  # noqa: F401 -- shape reference

    async def seed(sid, *, domain, canonical, destination, seed_data, status="active"):
        await database.execute(
            "INSERT INTO external_product_seeds (id, market, tool, destination_url, canonical_url, domain, status, "
            "seed_data, price_currency) VALUES (:id, 'US', '*', :dest, :canon, :domain, :status, :sd, 'USD')",
            {"id": f"{sid}-{RUN}", "dest": destination, "canon": canonical, "domain": domain, "status": status,
             "sd": json.dumps(seed_data)})

    brand = {"brand": BRAND}
    await seed("port", domain=f"{DOMAIN}:443", canonical=None, destination=f"https://{DOMAIN}/p/1", seed_data=brand)
    await seed("dot", domain=f"www.{DOMAIN}.", canonical=None, destination=f"https://{DOMAIN}/p/2", seed_data=brand)
    await seed("url", domain=f"https://Shop.{DOMAIN}/products/x", canonical=None, destination="https://x.test/",
               seed_data=brand)
    await seed("nodomain", domain="", canonical=f"https://www.{DOMAIN}/p/3", destination=f"https://{DOMAIN}/p/3",
               seed_data=brand)
    await seed("vendor", domain=DOMAIN, canonical=None, destination=f"https://{DOMAIN}/p/4",
               seed_data={"vendor": BRAND})
    await seed("snapvendor", domain=DOMAIN, canonical=None, destination=f"https://{DOMAIN}/p/5",
               seed_data={"brand": "", "snapshot": {"brand": BRAND}})
    # Not this seller: the affiliate network's host is skipped, and the next address names another store.
    await seed("affiliate", domain="", canonical=f"https://{OTHER_DOMAIN}/p/6",
               destination=f"https://click.linksynergy.com/deeplink?murl=https://{DOMAIN}/p/6", seed_data=brand)
    # Not this brand: a brand of another seller (and product.brand, which serving never reads, does not count).
    await seed("otherbrand", domain=DOMAIN, canonical=None, destination=f"https://{DOMAIN}/p/7",
               seed_data={"brand": OTHER_BRAND, "product": {"brand": BRAND}})
    counts = (await _dry()).json()["counts"]
    assert counts["active_seed_rows"] == 6


async def test_an_offer_without_its_own_domain_counts_by_its_payload_address(db, monkeypatch):
    await plant_catalog(monkeypatch, DOMAIN, BRAND, 2)
    like = {"a": f"%{RUN}%"}
    rows = await database.fetch_all("SELECT offer_id FROM catalog_offers WHERE merchant_id LIKE :a ORDER BY offer_id",
                                    like)
    first, second = rows[0]["offer_id"], rows[1]["offer_id"]
    await database.execute(
        "UPDATE catalog_offers SET source_domain = NULL, offer_payload = :p WHERE offer_id = :o",
        {"p": json.dumps({"destination_url": f"https://www.{DOMAIN}/products/a"}), "o": first})
    # An affiliate link in the payload is not the seller's address: with no source_domain, not counted.
    await database.execute(
        "UPDATE catalog_offers SET source_domain = NULL, offer_payload = :p WHERE offer_id = :o",
        {"p": json.dumps({"destination_url": f"https://www.awin1.com/cread.php?p=https://{DOMAIN}/b"}), "o": second})
    counts = (await _dry()).json()["counts"]
    assert counts["unsuppressed_offers"] == 1


async def test_refused_when_owner_go_ref_is_missing(db):
    body = await _valid_body()
    body.pop("owner_go_ref")
    resp = await _write(body)
    assert resp.status_code == 422 and "owner_go_ref" in resp.text
    assert await _records() == []


async def test_refused_when_owner_go_ref_is_blank(db):
    body = await _valid_body()
    body["owner_go_ref"] = "   "
    resp = await _write(body)
    assert resp.status_code == 422 and "owner_go_ref" in resp.text
    assert await _records() == []


async def test_refused_without_evidence(db):
    body = await _valid_body()
    body["evidence"] = []
    resp = await _write(body)
    assert resp.status_code == 422 and "evidence" in resp.text
    assert await _records() == []


async def test_refused_when_evidence_has_no_read_date(db):
    body = await _valid_body()
    body["evidence"] = [{"source": "https://www.example.com/notice"}]
    resp = await _write(body)
    assert resp.status_code == 422 and "read_at" in resp.text
    assert await _records() == []


async def _refusal(body: Dict[str, Any], code: str, status: int = 422) -> Dict[str, Any]:
    resp = await _write(body)
    assert resp.status_code == status, resp.text
    detail = resp.json()["detail"]
    assert detail["refused"] == code
    return detail


async def test_refused_on_an_empty_brand_key(db):
    body = await _valid_body()
    body["brand"] = "Co., Ltd."
    await _refusal(body, "empty_brand_key")
    assert await _records() == []


async def test_refused_on_an_unregistrable_domain(db):
    body = await _valid_body()
    body["domain"] = "examplestore.com.pe"
    await _refusal(body, "unregistrable_domain")
    assert await _records() == []


async def test_refused_on_an_international_domain(db):
    body = await _valid_body()
    body["domain"] = "bücher-alpha.test"
    await _refusal(body, "international_domain")
    body["domain"] = "xn--bcher-alpha-9ya.test"
    await _refusal(body, "international_domain")
    assert await _records() == []


async def test_refused_on_a_known_retailer_host(db):
    body = await _valid_body()
    body["domain"] = f"https://shop.{RETAILER}/"
    await _refusal(body, "known_retailer_host")
    assert await _records() == []


async def test_refused_when_the_brand_requested_it(db):
    body = await _valid_body()
    body["requested_by_brand"] = True
    await _refusal(body, "brand_request_waits_for_counsel")
    assert await _records() == []


async def test_refused_when_a_live_record_holds_the_key(db):
    body = await _valid_body()
    assert (await _write(body)).status_code == 200
    detail = await _refusal(dict(body, owner_go_ref="owner-go-2026-11-29-b"), "live_record_exists", 409)
    assert detail["record_id"] == (await _records())[0]["id"]
    assert len(await _records()) == 1


async def test_refused_when_confirm_counts_is_stale(db):
    body = await _valid_body()
    await plant_seeds(DOMAIN, BRAND, 1)  # the store changed after the dry run
    detail = await _refusal(body, "stale_confirm_counts", 409)
    assert detail["counts"]["active_seed_rows"] == body["confirm_counts"]["active_seed_rows"] + 1
    assert await _records() == []


async def test_refused_when_confirm_counts_leaves_a_count_out(db):
    body = await _valid_body()
    body["confirm_counts"].pop("open_checkouts")
    await _refusal(body, "stale_confirm_counts", 409)
    assert await _records() == []


async def test_the_live_key_race_is_a_refusal(db, monkeypatch):
    """Two writes past the read: the unique index answers, and the second is refused, not a 503."""
    body = await _valid_body()
    assert (await _write(body)).status_code == 200

    async def nobody_there(_key):
        return None

    monkeypatch.setattr(exclusions, "_live_record_id", nobody_there)
    await _refusal(dict(body, owner_go_ref="owner-go-2026-11-29-b"), "live_record_exists", 409)
    assert len(await _records()) == 1


async def test_the_database_key_check_runs_on_postgres_only(db, monkeypatch):
    """Amendment 3 item 7's check needs the SQL copies; SQLite has none, and the write never reaches for them."""
    called = []

    async def spy(*args, **kwargs):
        called.append(args)
        return None

    monkeypatch.setattr(exclusions, "_database_keys_agree", spy)
    assert (await _write(await _valid_body())).status_code == 200
    assert called == []


async def test_a_database_key_mismatch_is_refused(db, monkeypatch):
    import db.database as core

    async def disagree(_domain, _brand, key):
        return {"brand_key": {"code": key.brand_key, "database": "brand alpha "}}

    body = await _valid_body()
    monkeypatch.setattr(core, "IS_POSTGRES", True)
    monkeypatch.setattr(exclusions, "_database_keys_agree", disagree)
    detail = await _refusal(body, "key_mismatch_database")
    assert detail["mismatch"]["brand_key"]["code"] == "brand alpha"
    assert await _records() == []


# ── what the write is confirmed on ───────────────────────────────────────────────────────────────────────


async def test_refused_when_a_count_cannot_be_read_even_if_it_is_confirmed_as_unknown(db, monkeypatch):
    """The reviewed defect: with counters failing, a confirmed None matched and the record was written."""
    body = await _valid_body()
    for counter in ("unsuppressed_offers", "catalog_products"):
        monkeypatch.setitem(exclusions._COUNTERS, counter, _boom)
    body["confirm_counts"] = dict(body["confirm_counts"], unsuppressed_offers=None, catalog_products=None)
    detail = await _refusal(body, "counts_unavailable", 409)
    assert detail["unavailable"] == ["unsuppressed_offers", "catalog_products"]
    assert await _records() == []


async def test_refused_when_confirm_counts_is_empty(db):
    body = await _valid_body()
    body["confirm_counts"] = {}
    await _refusal(body, "stale_confirm_counts", 409)
    assert await _records() == []


@pytest.mark.parametrize("value", [None, True, "0", 0.0])
async def test_refused_when_a_confirmed_count_is_not_the_integer_counted(db, value):
    body = await _valid_body()
    assert body["confirm_counts"]["active_seed_rows"] == 0
    body["confirm_counts"]["active_seed_rows"] = value
    await _refusal(body, "stale_confirm_counts", 409)
    assert await _records() == []


async def test_refused_when_confirm_counts_carries_an_extra_count(db):
    body = await _valid_body()
    body["confirm_counts"]["something_else"] = 0
    await _refusal(body, "stale_confirm_counts", 409)


@pytest.mark.parametrize("shift", [timedelta(minutes=16), timedelta(minutes=-1)])
async def test_refused_when_as_of_is_too_old_or_in_the_future(db, shift):
    body = await _valid_body()
    as_of = datetime.fromisoformat(body["as_of"].replace("Z", "+00:00"))
    body["as_of"] = (as_of - shift).isoformat()
    await _refusal(body, "stale_as_of", 409)
    assert await _records() == []


async def test_refused_without_as_of(db):
    body = await _valid_body()
    body.pop("as_of")
    resp = await _write(body)
    assert resp.status_code == 422 and "as_of" in resp.text


async def test_links_issued_after_as_of_do_not_make_the_confirmation_stale(db):
    await plant_links(DOMAIN, 1)
    body = await _valid_body()
    assert body["confirm_counts"]["issued_links_7d"] == 1
    await plant_links(DOMAIN, 2)  # the seller's traffic goes on
    assert (await _write(body)).status_code == 200


async def test_a_checkout_that_ends_after_as_of_was_still_open_at_it(db):
    await plant_checkout(DOMAIN)
    body = await _valid_body()
    assert body["confirm_counts"]["open_checkouts"] == 1
    later = exclusions._db_time(datetime.now(timezone.utc) + timedelta(seconds=1))
    await database.execute(
        "UPDATE reap_agentic_purchases SET state = 'failed', terminal_at = :t WHERE merchant_domain = :d",
        {"t": later, "d": DOMAIN})
    assert (await _write(body)).status_code == 200


async def plant_a2a_checkout(domain: str) -> None:
    from db import a2a_rail_ledger as ledger

    await ledger.create_purchase(
        agent_id=f"agent_{RUN}", agent_user_ref_hash=f"hash_{RUN}", merchant_domain=domain,
        checkout_url=f"https://{domain}/cart/123:1", currency="USD", our_price_minor=1250, consent_version="v1",
    )


async def test_an_a2a_checkout_that_ends_after_as_of_was_still_open_at_it(db):
    """The Reap case above, for a2a_rail_purchases."""
    await plant_a2a_checkout(DOMAIN)
    body = await _valid_body()
    assert body["confirm_counts"]["open_checkouts"] == 1
    later = exclusions._db_time(datetime.now(timezone.utc) + timedelta(seconds=1))
    await database.execute(
        "UPDATE a2a_rail_purchases SET state = 'failed', terminal_at = :t WHERE merchant_domain = :d",
        {"t": later, "d": DOMAIN})
    assert (await _write(body)).status_code == 200


async def test_a_row_the_database_refuses_is_a_named_422_not_a_retry(db, monkeypatch):
    body = await _valid_body()

    async def empty_key(*_a, **_k):
        return exclusions.ExclusionKey(DOMAIN, "")  # the SQLite table's CHECK refuses an empty brand key

    monkeypatch.setattr(exclusions, "check_refusals", empty_key)
    detail = await _refusal(body, "record_refused_by_database")
    assert "CHECK" in detail["rule"].upper()
    assert await _records() == []


# ── through the live app ─────────────────────────────────────────────────────────────────────────────────


async def _main_call(method: str, path: str, *, token: Any = None, content: Any = None, json_body: Any = None):
    import main

    headers = {"Authorization": f"Bearer {token}"} if token else {}
    if content is not None:
        headers["Content-Type"] = "application/json"
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        return await client.request(method, path, headers=headers, content=content, json=json_body)


@pytest.mark.parametrize("path", ["/admin/seller-exclusions", "/admin/seller-exclusions/dry-run",
                                  "/admin/seller-exclusions/1/lift", "/admin/seller-exclusions/anything/else"])
@pytest.mark.parametrize("method, content", [
    ("GET", None), ("PUT", b"{}"), ("DELETE", None), ("POST", b"{not json"), ("POST", b""), ("PATCH", b"[]"),
])
async def test_off_every_method_and_body_gets_the_apps_own_404(db, monkeypatch, path, method, content):
    monkeypatch.delenv(FLAG, raising=False)
    absent = await _main_call(method, f"/no-such-path-{RUN}", content=content)
    resp = await _main_call(method, path, token=_token(), content=content)
    assert absent.status_code == 404

    def same_parts(response):  # the app's error envelope stamps a time and a request id on every answer
        body = dict(response.json())
        body.pop("metadata", None)
        return response.status_code, body

    assert same_parts(resp) == same_parts(absent)
    assert await _records() == []


async def test_on_the_live_app_serves_the_dry_run_and_the_write_to_an_admin(db):
    resp = await _main_call("POST", "/admin/seller-exclusions/dry-run", token=_token(),
                            json_body={"domain": DOMAIN, "brand": BRAND, "evidence": EVIDENCE})
    assert resp.status_code == 200, resp.text
    dry = resp.json()
    resp = await _main_call("POST", "/admin/seller-exclusions", token=_token(), json_body={
        "domain": DOMAIN, "brand": BRAND, "evidence": EVIDENCE, "owner_go_ref": "owner-go-2026-11-29-a",
        "confirm_counts": dry["counts"], "as_of": dry["as_of"]})
    assert resp.status_code == 200, resp.text
    assert len(await _records()) == 1
    anonymous = await _main_call("POST", "/admin/seller-exclusions/dry-run",
                                 json_body={"domain": DOMAIN, "brand": BRAND})
    assert anonymous.status_code in (401, 403)


# ── write, then lift ─────────────────────────────────────────────────────────────────────────────────────


async def test_write_then_lift_withdraws_and_frees_the_key(db):
    body = await _valid_body()
    record_id = (await _write(body)).json()["record_id"]
    resp = await _call(f"/admin/seller-exclusions/{record_id}/lift",
                       {"owner_go_ref": "owner-go-2026-11-30-lift", "reason": "the notice was withdrawn"})
    assert resp.status_code == 200, resp.text
    lifted = resp.json()
    assert lifted["backmark"] == "pending" and lifted["backmark_record_id"] == record_id
    assert lifted["backmark_apply_command"].endswith(f"--admission-id {record_id} --apply")
    [record] = await _records()
    assert record["withdrawn_at"] is not None
    assert record["withdrawn_by"] == "reviewer-a@example.com"
    assert record["withdraw_reason"] == "the notice was withdrawn"
    assert record["withdraw_owner_go_ref"] == "owner-go-2026-11-30-lift"

    again = await _call(f"/admin/seller-exclusions/{record_id}/lift",
                        {"owner_go_ref": "owner-go-2026-11-30-lift", "reason": "again"})
    assert again.status_code == 409 and again.json()["detail"]["refused"] == "not_a_live_exclusion"

    # The key is free again; the withdrawn record stays.
    assert (await _write(await _valid_body())).status_code == 200
    assert [r["withdrawn_at"] is None for r in await _records()] == [False, True]


async def test_lift_of_an_unknown_record_is_not_found(db):
    resp = await _call("/admin/seller-exclusions/999999/lift", {"owner_go_ref": "owner-go-x", "reason": "none"})
    assert resp.status_code == 404


async def test_lift_needs_the_owners_go(db):
    record_id = (await _write(await _valid_body())).json()["record_id"]
    resp = await _call(f"/admin/seller-exclusions/{record_id}/lift", {"owner_go_ref": " ", "reason": "lifted"})
    assert resp.status_code == 422
    assert (await _records())[0]["withdrawn_at"] is None


# ── constants that must agree with other modules ─────────────────────────────────────────────────────────


def test_terminal_states_agree_with_both_ledgers():
    from db import a2a_rail_ledger, reap_agentic_ledger

    assert exclusions.TERMINAL_PURCHASE_STATES == a2a_rail_ledger.TERMINAL_STATES == reap_agentic_ledger.TERMINAL_STATES
    for sql in (exclusions._A2A_OPEN_COUNT_SQL, exclusions._REAP_OPEN_COUNT_SQL):
        for state in exclusions.TERMINAL_PURCHASE_STATES:
            assert f"'{state}'" in sql


def test_the_issued_link_window_is_the_redirect_links_lifetime():
    import inspect

    from services.outbound_links_service import make_redirect_token

    ttl = inspect.signature(make_redirect_token).parameters["ttl_seconds"].default
    assert exclusions.ISSUED_LINK_WINDOW_DAYS * 24 * 3600 == ttl


def test_every_count_has_a_counter_and_the_refusals_are_distinct():
    assert set(exclusions._COUNTERS) == set(exclusions.COUNT_KEYS)
    assert len(set(exclusions.EXCLUSION_REFUSALS)) == len(exclusions.EXCLUSION_REFUSALS)
    assert date(2026, 11, 28).isoformat() == EVIDENCE[0]["read_at"]
