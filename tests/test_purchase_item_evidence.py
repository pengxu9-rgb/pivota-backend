"""Exercise the real conversion close, report query and negative evidence boundaries."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from jobs.purchase_item_evidence import report, summarize
from services import commerce_attribution_service as svc, external_conversion_poller as poller
from services.purchase_item_evidence import enabled_for, project
from tests.test_t2_2b_read_orders_poller import (
    CREDS, FakeDB, _click_row, _install_fetch, _order,
)

SHOP = CREDS["shop_domain"]
#: Another shop. Fake, but it must still be a *.myshopify.com admin host: the allowlist accepts only those.
OTHER_SHOP = "example-b.myshopify.com"
SELLER = "m_item_123"
URL = "https://store.example/cart/40000000000001:2?attributes[pivota_click_id]=clk_known&country=US"
CONTEXT = {"seller_ref": SELLER, "rail": "a2a", "product_key": "opaque-key", "item_source": "cart_link"}
ITEM = {"source": "poller", "order_number": "1001", "product_id": "22", "variant_id": "40000000000001",
        "quantity": 2, "unit_minor": 2100, "total_minor": 4999}


@pytest.fixture(autouse=True)
def config(monkeypatch):
    monkeypatch.setenv("PURCHASE_ITEM_EVIDENCE_ENABLED", "1")
    monkeypatch.setenv("PURCHASE_ITEM_EVIDENCE_STORES", SELLER + "=" + SHOP)


def click():
    return _click_row(merchant_id=SELLER, surface="a2a_cart_link", issued_at=True, context=CONTEXT)


def receipt():
    return _order(test=False, cancelled_at=None, order_number=1001, current_total_price="49.99",
                  line_items=[{"product_id": 22, "variant_id": 40000000000001, "quantity": 2,
                               "current_quantity": 2, "price": "21.00", "properties": ["private"]}])


def data():
    return dict(id="attempt", parent_id="parent", state="completed", agent_id="agent_x", currency="USD",
                merchant_id=SELLER, merchant_domain="store.example", dest_domain="store.example",
                product_key="opaque-key", quantity=2, our_price_minor=2100, quoted_total_minor=5200,
                final_total_minor=4999, merchant_order_id="#1001", pending_write=None, last_error_code=None,
                checkout_url=URL, click_id="clk_known", context=CONTEXT, is_test=False,
                edge_agent="agent_x", edge_seller=SELLER, edge_currency="USD", edge_surface="a2a_cart_link",
                edge_source="external_redirect", edge_state="converted", gross=4999, refund_count=0,
                refunded_amount=0, evidence=dict(shopify_paid_item_v1=ITEM, click_id="clk_known",
                                                click_matched=True, converting_shop_domain=SHOP))


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["poller", "webhook", "disabled", "wrong_store", "self", "partner"])
async def test_actual_close_and_replay(monkeypatch, source):
    from services import conversion_click_claims

    async def noop(*args, **kwargs):
        return False

    monkeypatch.setattr(conversion_click_claims, "is_reap_cart_link_click", noop)
    monkeypatch.setattr(svc, "record_commerce_event_best_effort", noop)
    fake = FakeDB(click_row=click())
    monkeypatch.setattr(poller, "database", fake)
    monkeypatch.setattr(svc, "database", fake)
    if source == "disabled":
        monkeypatch.delenv("PURCHASE_ITEM_EVIDENCE_ENABLED")
    if source == "wrong_store":
        monkeypatch.setenv("PURCHASE_ITEM_EVIDENCE_STORES", SELLER + "=" + OTHER_SHOP)
    if source in ("webhook", "self", "partner"):
        await svc.close_external_order_conversion(
            merchant_id=SELLER, click_id="clk_known", gross_amount_cents=4999, currency="USD",
            note_attrs_or_payload=receipt(), external_order_id="7001", converting_shop_domain=SHOP,
            shopify_receipt_source="webhook", is_self_report=source == "self",
            trusted_partner_provenance={"partner_reported": True} if source == "partner" else None)
    params = _install_fetch(monkeypatch, [[receipt()]])
    for _ in range(2):
        await poller.poll_external_conversions_for_merchant(merchant_id=SELLER, credentials=CREDS)
    assert len(fake.edges) == 1
    assert ("line_items" in params[0]["fields"]) == (source not in ("disabled", "wrong_store"))
    metadata = json.loads(next(iter(fake.edges.values()))["metadata"])
    assert "private" not in json.dumps(metadata)
    if source in ("poller", "webhook"):
        assert metadata["shopify_paid_item_v1"] == dict(ITEM, source=source)
        assert summarize([dict(data(), evidence=metadata)])["counts"]["receipt_matched"] == 1
    else:
        assert "shopify_paid_item_v1" not in metadata


@pytest.mark.parametrize("change", [
    dict(test=True), dict(test=None), dict(cancelled_at="date"), dict(financial_status="pending"),
    dict(order_number=True), dict(current_total_price="48.99"), dict(total_price="4.999e1"),
    dict(id="7001"), dict(currency="CAD"), dict(line_items=[]), dict(line_items=[{}, {}]),
    dict(note_attributes=receipt()["note_attributes"] * 2), dict(note_attributes="clk_known"),
    dict(line_items=[dict(receipt()["line_items"][0], current_quantity=1)]),
    dict(line_items=[dict(receipt()["line_items"][0], variant_id=True)]),
])
def test_unusable_order(change):
    assert not project(source="webhook", merchant_id=SELLER, shop=SHOP, click=click(),
                       order=dict(receipt(), **change), external_id="7001", gross=4999, currency="USD")


@pytest.mark.parametrize("change", [
    dict(state="paying"), dict(pending_write="checkout"), dict(last_error_code="hold"),
    dict(merchant_order_id="7001"), dict(merchant_order_id=None), dict(parent_id=None),
    dict(edge_agent="other"), dict(edge_seller="other"), dict(is_test=True), dict(is_test=None),
    dict(edge_currency="CAD"), dict(merchant_domain="other.example"), dict(product_key="other"),
    dict(quantity=1), dict(our_price_minor=2000), dict(quoted_total_minor=4998), dict(gross=5000),
    dict(final_total_minor=None), dict(refund_count=1), dict(refunded_amount=1),
    dict(checkout_url=URL.replace("40000000000001", "40000000000002")),
    dict(checkout_url=URL.replace("US", "CA")), dict(click_id="other"), dict(context={}),
    dict(evidence={}), dict(evidence=dict(data()["evidence"], test_traffic=True)),
])
def test_no_false_sale(change):
    assert summarize([dict(data(), **change)])["items"] == []


def test_a_held_order_a_person_completed_is_a_sale_like_any_other():
    assert summarize([dict(data(), last_error_code="operator_confirmed_paid")]) == summarize([data()])
    for code in ("operator_confirmed_refunded", "checkout_item_price_mismatch", "outcome_unknown:operator_confirmed_paid"):
        assert summarize([dict(data(), last_error_code=code)])["items"] == [], code


def test_duplicate_or_test_attempts(monkeypatch):
    assert not summarize([data(), data()])["items"]
    assert not summarize([data(), dict(data(), id="other")])["items"]
    mixed = [data(), dict(data(), evidence=dict(data()["evidence"], test_traffic=True))]
    assert summarize(mixed) == summarize(mixed[::-1]) == {"counts": {"test_excluded": 1}, "items": []}
    monkeypatch.setenv("AGENT_ACTIVITY_TEST_PURCHASE_IDS", "parent")
    assert not summarize([data()])["items"]
    with pytest.raises(ValueError):
        summarize([dict(data(), id=i) for i in range(501)])


@pytest.mark.asyncio
async def test_read_only_query_on_temporary_tables():
    # The temporary tables exist only on this connection and roll back together.
    from db.database import database

    connected = database.is_connected
    if not connected:
        await database.connect()
    try:
        async with database.transaction(force_rollback=True):
            tables = {
                "a2a_rail_purchases": "id text, agent_id text, state text, merchant_domain text, checkout_url text, "
                "product_key text, quantity int, currency text, our_price_minor int, quoted_total_minor int, "
                "final_total_minor int, merchant_order_id text, pending_write text, last_error_code text, created_at timestamptz",
                "agent_purchases": "id text, agent_id text, rail text, rail_purchase_id text",
                "surface_click_events": "click_id text, merchant_id text, context text, dest_domain text, "
                "agent_id text, destination_url text, surface text, issued_at timestamptz",
                "merchant_onboarding": "merchant_id text, is_test boolean",
                "commerce_attribution_edges": "click_id text, agent_id text, merchant_id text, state text, "
                "source text, surface text, currency text, gross_attributed_gmv_cents int, metadata text, "
                "refund_count int, refunded_amount int",
            }
            for name, cols in tables.items():
                await database.execute(f"CREATE TEMP TABLE {name} ({cols})")
            now = datetime.now(timezone.utc)
            await database.execute("""INSERT INTO a2a_rail_purchases VALUES ('attempt','agent_x','completed',
                'store.example', :url, 'opaque-key', 2, 'USD',2100,5200,4999,'#1001',NULL,NULL,:at)""",
                {"url": URL, "at": now})
            await database.execute("INSERT INTO agent_purchases VALUES ('parent','agent_x','a2a','attempt')")
            await database.execute("""INSERT INTO surface_click_events VALUES ('clk_known',:seller,:ctx,
                'store.example','agent_x',:url,'a2a_cart_link',:at)""",
                {"seller": SELLER, "ctx": json.dumps(CONTEXT), "url": URL, "at": now})
            await database.execute("INSERT INTO merchant_onboarding VALUES (:seller,FALSE)", {"seller": SELLER})
            await database.execute("""INSERT INTO commerce_attribution_edges VALUES ('clk_known','agent_x',:seller,
                'converted','external_redirect','a2a_cart_link','USD',4999,:meta,0,0)""",
                {"seller": SELLER, "meta": json.dumps(data()["evidence"])})
            interval = (now - timedelta(hours=1), now + timedelta(hours=1))
            assert not (await report(database, "other", *interval))["items"]
            result = await report(database, "agent_x", *interval)
            assert result["items"] == [dict(seller=SELLER, product_id="22", variant_id="40000000000001",
                                            currency="USD", orders=1, units=2, gross_paid_minor=4999)]
            assert "clk_known" not in json.dumps(result)
    finally:
        if not connected:
            await database.disconnect()


@pytest.mark.parametrize("product,matched", [("22", True), ("23", False)])
def test_live_selection_product_identity(product, matched):
    key = "shopify_live:v1:s_1:" + product
    row = dict(data(), product_key=key, context=dict(CONTEXT, product_key=key))
    assert bool(summarize([row])["items"]) == matched


def _projected(order, **kwargs):
    return project(**dict(dict(source="webhook", merchant_id=SELLER, shop=SHOP, click=click(), order=order,
                               external_id="7001", gross=4999, currency="USD"), **kwargs))


@pytest.mark.parametrize("stores", [f"{SELLER}={SHOP},{SELLER}={OTHER_SHOP}", f"{SELLER}={OTHER_SHOP},{SELLER}={SHOP}"])
def test_a_merchant_with_two_allowlisted_shops_collects_from_neither(monkeypatch, stores):
    # docs/PURCHASE_ITEM_EVIDENCE.md: multiple shops for one merchant disable collection for that merchant.
    monkeypatch.setenv("PURCHASE_ITEM_EVIDENCE_STORES", stores)
    assert not enabled_for(SELLER, SHOP) and not enabled_for(SELLER, OTHER_SHOP)
    assert _projected(receipt()) is None
    # The control: another merchant's pair for the second shop leaves this seller's one shop enrolled.
    monkeypatch.setenv("PURCHASE_ITEM_EVIDENCE_STORES", f"{SELLER}={SHOP},m_item_other={OTHER_SHOP}")
    assert enabled_for(SELLER, SHOP) and _projected(receipt()) == dict(ITEM, source="webhook")


def test_an_order_with_more_than_one_line_is_not_accepted():
    line = receipt()["line_items"][0]
    assert _projected(receipt()) == dict(ITEM, source="webhook")  # the single-line control
    # Each line here is valid on its own, so only the line count can refuse the order.
    for lines in ([line, line], [line, dict(line, product_id=23, variant_id=40000000000002)]):
        assert _projected(dict(receipt(), line_items=lines)) is None


class _ReadOnlySpy:
    """Records the report's transaction options and whether its read ran inside that transaction."""

    def __init__(self):
        self.options, self.open, self.reads = [], False, []

    def transaction(self, **options):
        spy = self

        class _Transaction:
            async def __aenter__(self):
                spy.options.append(options)
                spy.open = True

            async def __aexit__(self, *exc):
                spy.open = False

        return _Transaction()

    async def fetch_all(self, query, values=None):
        self.reads.append(self.open)
        return []


@pytest.mark.asyncio
async def test_the_report_reads_inside_one_read_only_transaction():
    spy = _ReadOnlySpy()
    now = datetime.now(timezone.utc)
    await report(spy, "agent_x", now - timedelta(hours=1), now)
    assert spy.options == [{"readonly": True}] and spy.reads == [True] and not spy.open


@pytest.mark.asyncio
async def test_on_postgres_the_reports_transaction_is_read_only():
    # The real driver at the root, as main() runs it: BEGIN READ ONLY, so any write would be refused.
    from db.database import IS_POSTGRES, database

    if not IS_POSTGRES:
        pytest.skip("Postgres only: the SQLite backend takes no transaction options")
    seen = []

    class _Probe:
        def transaction(self, **options):
            return database.transaction(**options)

        async def fetch_all(self, query, values=None):
            seen.append(await database.fetch_val("SELECT current_setting('transaction_read_only')"))
            return []

    connected = database.is_connected
    if not connected:
        await database.connect()
    try:
        now = datetime.now(timezone.utc)
        await report(_Probe(), "agent_x", now - timedelta(hours=1), now)
        assert seen == ["on"]
        assert await database.fetch_val("SELECT current_setting('transaction_read_only')") == "off"
    finally:
        if not connected:
            await database.disconnect()
