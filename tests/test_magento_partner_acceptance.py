"""Exercise merchant/partner/program isolation against the actual evidence-reader SQL."""
import json
import sqlite3

import pytest

from services.payment_orchestration import magento_acceptance as acceptance

SCOPE = dict(merchant_id="merchant-a", domain="a.example", store_id="store-a", view="us",
             market="US", currency="USD", method="merchant_card")
FACT = dict(store_id="store-a", store_view_code="us", market="US", currency="USD",
            method="merchant_card", rail="a2a", program="vic", environment="sandbox",
            outcome="passed", verification_mode="partner_sandbox", merchant_authorized=True,
            partner_program_confirmed=True, exact_variant=True, approved_total_matches_charge=True,
            merchant_order_reconciled=True, merchant_is_payee=True, partner_handled_payment=True)


@pytest.fixture
def ledger(monkeypatch):
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE execution_routes(execution_route_id, merchant_id, normalized_domain,
          route_kind, is_active, expires_at);
        INSERT INTO execution_routes VALUES(1,'merchant-a','a.example','magento_partner_checkout',1,NULL);
        CREATE TABLE evidence_items(evidence_id INTEGER PRIMARY KEY, execution_route_id, merchant_id,
          evidence_type, evidence_level, payload_jsonb, created_at, expires_at);
    """)

    async def read(sql, params):
        return db.execute(sql, params).fetchall()

    monkeypatch.setattr(acceptance.database, "fetch_all", read)

    def insert(*, level="tested", expiry="2099-01-01", owner="merchant-a", **over):
        db.execute("""INSERT INTO evidence_items VALUES
                   (NULL,1,?,'acceptance_signal',?,?,'2020-01-01',?)""",
                   (owner, level, json.dumps({**FACT, **over}), expiry))
    yield insert
    db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("rail", ["reap", "a2a"])
@pytest.mark.parametrize("program", acceptance.PROGRAMS)
async def test_acceptance_receipt_is_specific_and_cannot_activate_transport(ledger, rail, program):
    ledger(rail=rail, program=program)
    actual = await acceptance.acceptance_matrix(**SCOPE)
    assert [(r["rail"], r["program"]) for r in actual if r["sandbox"] == "verified"] == [(rail, program)]
    assert all(r["production"] == "unverified" and not r["dispatch_enabled"] for r in actual)
    assert all(r["transport_blocker"] for r in actual)


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [
    {"store_id": "store-b"}, {"view": "other"}, {"market": "CA"}, {"method": "other"},
    {"merchant_id": "merchant-b"}, {"domain": "sub.a.example"}, {"currency": "CAD"},
])
async def test_no_acceptance_transfer_between_scopes(ledger, changed):
    ledger()
    assert all(r["sandbox"] == "unverified" for r in await acceptance.acceptance_matrix(**{**SCOPE, **changed}))


@pytest.mark.asyncio
@pytest.mark.parametrize(("changed", "state"), [
    ({"outcome": "revoked"}, "not_accepted"), ({"expiry": "2020-02-01"}, "not_current"),
    ({"level": "detected"}, "unverified"), ({"partner_program_confirmed": "true"}, "unverified"),
    ({"verification_mode": "fixture"}, "unverified"), ({"approved_total_matches_charge": False}, "unverified"),
])
async def test_newest_scoped_receipt_controls_even_after_an_earlier_success(ledger, changed, state):
    ledger()
    ledger(**changed)
    rows = await acceptance.acceptance_matrix(**SCOPE)
    assert next(r for r in rows if (r["rail"], r["program"]) == ("a2a", "vic"))["sandbox"] == state


@pytest.mark.asyncio
async def test_other_merchant_evidence_and_generic_network_token_never_prove_agentic_acceptance(ledger):
    ledger(owner="someone_else")
    ledger(program="network_token")
    ledger(environment="production", verification_mode="partner_sandbox")
    rows = await acceptance.acceptance_matrix(**SCOPE)
    assert all(r["sandbox"] == r["production"] == "unverified" for r in rows)


@pytest.mark.parametrize("program", acceptance.PROGRAMS)
def test_compare_partner_to_buyer_and_magento_records(program):
    from scripts.check_magento_partner_acceptance import AcceptanceRun

    terms = dict(store_id="store-a", store_view_code="default", market="US", currency="USD",
                 variant_sku="shirt-red-m", quantity=2, total_minor=3500)
    inputs = dict(
        verification_mode="fixture",
        approval=dict(terms=terms, merchant_authorized=True, buyer_approved=True),
        partner=dict(terms=terms, rail="a2a", program=program, program_confirmed=True,
                     order_reference_digest="a" * 64, checkout_completed=True),
        merchant=dict(terms=terms, order_reference_digest="a" * 64, method="card",
                      merchant_is_payee=True, partner_handled_payment=True, charge_confirmed=True),
    )
    receipt = AcceptanceRun.model_validate(inputs).receipt()
    assert receipt["outcome"] == "passed" and receipt["environment"] == "fixture"
    assert "order_reference_digest" not in receipt
    for key, value in [("total_minor", 3600), ("variant_sku", "shirt-blue-m"), ("currency", "CAD")]:
        inputs["merchant"]["terms"] = {**terms, key: value}
        assert AcceptanceRun.model_validate(inputs).receipt()["outcome"] == "failed"
    inputs["merchant"]["terms"] = terms
    inputs["partner"]["program_confirmed"] = False
    assert AcceptanceRun.model_validate(inputs).receipt()["outcome"] == "failed"


@pytest.mark.asyncio
async def test_proposed_vic_transport_uses_partner_hosted_approval_and_reports_merchant_order():
    from services.payment_orchestration import vic_order
    from tests.fake_provider_vic import FakeProviderVic

    # A hypothetical merchant-provided continuation in a wire fixture only.
    # Core Magento cannot mint this URL from its guest mask.
    row = dict(id="ap_magento_test", merchant_domain="shop.example", checkout_url="https://shop.example/test-handoff",
               currency="USD", product_key="fixture:shirt", product_name="Shirt", variant_title="Red M",
               quantity=2, our_price_minor=1100, member_id="test-member", payment_method_id="test-method")
    fake = FakeProviderVic()
    client = vic_order.VicOrderClient(fake)
    quote = await client.quote_order(vic_order.build_quote_request(row))
    assert quote.ok and quote.items_minor == 2200 and quote.total_minor == 3040
    order = vic_order.build_order({**row, "quote_id": quote.quote_id, "quoted_total_minor": quote.total_minor})
    opened = await client.submit_order(order)
    assert opened.approval_status == "pending" and opened.hosted_url
    fake.buyer(row["id"], "approved")
    fake.checkout(row["id"], "completed", order_number="TEST-10", currency="USD", total_minor=3040)
    final = await client.order_status(row["id"])
    assert final.approval_status == "approved" and final.merchant_order_number == "TEST-10"
    assert final.total_minor == quote.total_minor and final.currency == quote.currency


@pytest.mark.asyncio
async def test_postgres_jsonb_evidence_reader():
    from db.database import IS_POSTGRES, database
    if not IS_POSTGRES:
        pytest.skip("PostgreSQL JSONB reader")
    # TEMP rows shadow the real tables for this connection only.
    await database.connect()
    async with database.transaction(force_rollback=True):
        await database.execute("""CREATE TEMP TABLE execution_routes(
            execution_route_id integer, merchant_id text, normalized_domain text,
            route_kind text, is_active boolean, expires_at timestamptz) ON COMMIT DROP""")
        await database.execute("""CREATE TEMP TABLE evidence_items(
            evidence_id int, execution_route_id int, merchant_id text, evidence_type text,
            evidence_level text, payload_jsonb jsonb, created_at timestamptz, expires_at timestamptz) ON COMMIT DROP""")
        await database.execute("""INSERT INTO execution_routes VALUES
            (7, 'merchant-a', 'a.example', 'magento_partner_checkout', TRUE, NULL)""")
        await database.execute("""INSERT INTO evidence_items VALUES
            (1, 7, 'merchant-a', 'acceptance_signal', 'tested', CAST(:payload AS jsonb),
             NOW(), NOW() + INTERVAL '1 hour')""", {"payload": json.dumps(FACT)})
        rows = await acceptance.acceptance_matrix(**SCOPE)
        assert [(r["rail"], r["program"]) for r in rows if r["sandbox"] == "verified"] == [("a2a", "vic")]
        assert all(r["production"] == "unverified" for r in rows)


@pytest.mark.asyncio
async def test_merchant_matrix_requires_grant_to_read(monkeypatch):
    from fastapi import HTTPException
    from routes import magento_payment_acceptance as route

    async def store(_):
        return {"merchant_id": "merchant-a", "domain": "a.example"}

    async def forbidden(**_):
        pytest.fail("ineligible caller read merchant evidence")

    monkeypatch.setattr(route, "active_store", store)
    monkeypatch.setattr(route, "acceptance_matrix", forbidden)
    monkeypatch.delenv("MAGENTO_PARTNER_PREFLIGHT_ENABLED", raising=False)
    caller = {"role": "merchant", "merchant_id": "merchant-b"}
    with pytest.raises(HTTPException) as disabled:
        await route.magento_payment_acceptance("store-a", "us", "US", "USD", "card", caller)
    assert disabled.value.status_code == 404
    monkeypatch.setenv("MAGENTO_PARTNER_PREFLIGHT_ENABLED", "1")
    with pytest.raises(HTTPException) as cross_tenant:
        await route.magento_payment_acceptance("store-a", "us", "US", "USD", "card", caller)
    assert cross_tenant.value.status_code == 403
