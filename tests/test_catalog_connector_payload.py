"""POST /v1/catalog/connectors/shopify/webhooks stores the reduced body.

The real route, recorder and table. tests/test_catalog_connector_payload_postgres.py runs
every case on the production dialect too.

MUST NOT IMPORT `main` (the Postgres gate runs its files in one process).
"""

from __future__ import annotations

import base64
import copy
import hmac
import json
from datetime import datetime
from typing import Any, Dict, List, Optional

import httpx
import pytest
from fastapi import FastAPI

import routes.catalog_routes as catalog_routes
import services.shopify_webhook_payload_rule as rule
from db.catalog import catalog_sync_events
from db.database import database
from tests.model_schema import ensure_model_tables
from tests.shopify_webhook_documented_payloads import DOCUMENTED, build
from utils.auth import get_current_user

MERCHANT = "merch_catpayload_1"
URL = "/v1/catalog/connectors/shopify/webhooks"
STAMP = {"pii_stripped": True, "pii_rule": rule.RULE_VERSION}

# What the two catalog rules may keep, written out so that a wider rule fails here.
PRODUCT = {
    "id": 788032119674292922,
    "admin_graphql_api_id": "gid://shopify/Product/788032119674292922",
    "status": "active",
    "created_at": "2026-11-30T10:00:00-05:00",
    "updated_at": "2026-12-01T10:00:00-05:00",
    "published_at": None,
}
INVENTORY = {
    "inventory_item_id": 271878346596884015,
    "location_id": 24826418,
    "available": 6,
    "updated_at": "2026-12-01T10:00:00Z",
    "admin_graphql_api_id": "gid://shopify/InventoryLevel/24826418?inventory_item_id=271878346596884015",
}
# Every value here is personal or free text. Each carries the marker.
SECRET = "SECRET-jane"
PERSONAL: Dict[str, Any] = {
    "email": f"{SECRET}@example.com",
    "contact_email": f"{SECRET}@example.com",
    "phone": f"+1555{SECRET}",
    "name": f"#1001 {SECRET}",
    "source_name": SECRET,
    "reason": SECRET,
    "title": f"Custom listing for {SECRET}",
    "body_html": f"<p>{SECRET}</p>",
    "vendor": SECRET,
    "handle": SECRET,
    "tags": f"vip, {SECRET}",
    "note": f"leave it with {SECRET}",
    "shop_domain": SECRET,
    "note_attributes": [{"name": "pivota_order_id", "value": SECRET}],
    "shipping_address": {"first_name": SECRET, "address1": f"1 {SECRET} St", "zip": SECRET},
    "billing_address": {"address1": f"1 {SECRET} St"},
    "customer": {"id": 5, "email": f"{SECRET}@example.com"},
    "line_items": [{"id": 1, "sku": SECRET, "properties": [{"name": "To", "value": SECRET}]}],
    "variants": [{"id": 1, "title": SECRET, "option1": SECRET}],
    "images": [{"alt": SECRET}],
    "options": [{"name": "To", "values": [SECRET]}],
    "metafields": [{"value": SECRET}],
    SECRET: SECRET,
}
NOT_CATALOG = sorted(t for t in DOCUMENTED if not t.startswith(("products/", "inventory_levels/")))


@pytest.fixture(autouse=True)
async def _db():
    was_connected = database.is_connected
    if not was_connected:
        await database.connect()
    await ensure_model_tables((catalog_sync_events,))
    await _clean()
    try:
        yield
    finally:
        await _clean()
        if not was_connected:
            await database.disconnect()


async def _clean() -> None:
    await database.execute("DELETE FROM catalog_sync_events WHERE merchant_id = :m", {"m": MERCHANT})


async def _rows() -> List[Dict[str, Any]]:
    found = await database.fetch_all(
        "SELECT event_id, event_type, topic, status, source_ref, CAST(payload_json AS TEXT) AS body, "
        "CAST(created_at AS TEXT) AS created FROM catalog_sync_events WHERE merchant_id = :m",
        {"m": MERCHANT},
    )
    rows = [dict(row) for row in found]
    for row in rows:
        row["payload"] = json.loads(row["body"])
        # An object, not a JSON string holding one.
        assert isinstance(row["payload"], dict)
    return rows


async def _stored() -> Dict[str, Any]:
    (row,) = await _rows()
    return row


async def _post(
    body: Any = None,
    *,
    topic: Optional[str] = "products/update",
    event_type: str = "product_webhook",
    source_ref: Optional[str] = "wh_1",
    content: Optional[bytes] = None,
    merchant_id: str = MERCHANT,
    expect: int = 200,
) -> Dict[str, Any]:
    app = FastAPI()
    app.include_router(catalog_routes.router)
    app.dependency_overrides[get_current_user] = lambda: {"role": "merchant", "merchant_id": MERCHANT}
    params = {"merchant_id": merchant_id, "event_type": event_type, "topic": topic, "source_ref": source_ref}
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            URL,
            params={k: v for k, v in params.items() if v is not None},
            content=json.dumps(body).encode() if content is None else content,
            headers={"content-type": "application/json"},
        )
    assert resp.status_code == expect, resp.text
    return resp.json()


# ---- what is stored ------------------------------------------------------------------


@pytest.mark.parametrize("topic", ["products/create", "products/update", "products/delete", " Products/Update "])
async def test_a_product_body_keeps_only_the_product_fields(topic):
    await _post({**PERSONAL, **PRODUCT}, topic=topic)
    row = await _stored()
    assert row["payload"] == {**PRODUCT, **STAMP}
    assert SECRET not in row["body"]


@pytest.mark.parametrize("topic", ["inventory_levels/update", "inventory_levels/connect"])
async def test_an_inventory_body_keeps_only_the_inventory_fields(topic):
    await _post({**PERSONAL, **INVENTORY}, topic=topic, event_type="inventory_webhook")
    row = await _stored()
    assert row["payload"] == {**INVENTORY, **STAMP}
    assert SECRET not in row["body"]


@pytest.mark.parametrize("topic", [None, "", "product", "products", "xproducts/update", "inventory_items/update", *NOT_CATALOG])
async def test_any_other_topic_keeps_no_field(topic):
    """The caller types the topic, and the order rule alone would keep `name` as written."""
    body = {**build(DOCUMENTED.get(topic or "", [])), **PERSONAL, "id": 15551234567, "order_id": 15551234567}
    await _post(body, topic=topic)
    row = await _stored()
    assert row["payload"] == STAMP
    assert row["topic"] == topic  # the row still says which topic was sent


@pytest.mark.parametrize("field", sorted(PERSONAL))
@pytest.mark.parametrize("topic", ["products/update", "inventory_levels/update", "orders/create", None])
async def test_no_single_personal_field_is_stored(topic, field):
    await _post({field: PERSONAL[field]}, topic=topic)
    assert (await _stored())["payload"] == STAMP


@pytest.mark.parametrize("field", sorted(set(PRODUCT) | set(INVENTORY)))
@pytest.mark.parametrize("value", [f"{SECRET}@example.com", {"email": SECRET}, [SECRET], f"1 {SECRET} St"])
@pytest.mark.parametrize("topic", ["products/update", "inventory_levels/update"])
async def test_a_listed_field_holding_text_or_an_object_is_dropped(topic, field, value):
    await _post({field: value}, topic=topic)
    assert (await _stored())["payload"] == STAMP


async def test_the_body_sent_is_not_changed_by_the_reduction():
    body = {**PERSONAL, **PRODUCT}
    before = copy.deepcopy(body)
    rule.minimize_catalog_payload("products/update", body)
    rule.minimize_catalog_payload("orders/create", body)
    assert body == before


@pytest.mark.parametrize("body", [["x"], "x", 1, None])
def test_a_body_that_is_not_an_object_keeps_nothing(body):
    assert rule.minimize_catalog_payload("products/update", body) == {"body_dropped": "not_a_json_object", **STAMP}


# ---- the same row as the webhook's ---------------------------------------------------


async def _signed_webhook(monkeypatch, body: Dict[str, Any], webhook_id: str) -> None:
    import routes.webhook_routes as wr

    key, shop = "test-webhook-secret-for-this-file", "teststore.myshopify.com"

    async def merchant(_id):
        return {"merchant_id": MERCHANT}

    async def stores(_id):
        return [{"platform": "shopify", "domain": shop, "api_credentials": {"webhook_secret": key}}]

    async def ingest(**_kw):
        return False, {"event_id": "evt"}

    async def nothing(**_kw):
        return {"job_id": "job"}

    # Everything but record_catalog_sync_event, the write under test.
    for name, fake in (
        ("get_merchant_onboarding", merchant), ("get_merchant_active_stores", stores),
        ("ingest_shopify_webhook", ingest), ("ingest_shopify_commerce_event_best_effort", nothing),
        ("create_catalog_sync_job", nothing), ("log_order_event", nothing),
    ):
        monkeypatch.setattr(wr, name, fake)
    content = json.dumps(body).encode()
    app = FastAPI()
    app.include_router(wr.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"{wr.router.prefix}/shopify/{MERCHANT}", content=content,
            headers={
                "x-shopify-topic": "products/update", "x-shopify-shop-domain": shop,
                "x-shopify-webhook-id": webhook_id,
                "x-shopify-hmac-sha256": base64.b64encode(
                    hmac.new(key.encode(), content, "sha256").digest()
                ).decode(),
            },
        )
    assert resp.status_code == 200, resp.text


async def test_overwriting_the_webhook_row_does_not_reinstate_a_body(monkeypatch):
    body = {**PERSONAL, **PRODUCT}
    await _signed_webhook(monkeypatch, body, "wh_1")
    first = await _stored()
    assert first["payload"] == {**PRODUCT, **STAMP}

    answer = await _post(body)
    second = await _stored()  # one row: the same id, so this call replaced the webhook's
    assert answer["event_id"] == first["event_id"] == second["event_id"]
    assert second["payload"] == first["payload"]

    await _post(body, topic="orders/create")
    third = await _stored()
    assert third["event_id"] == first["event_id"]
    assert third["payload"] == STAMP


# ---- what did not change: these pass on the code before the reduction too ------------


async def test_the_row_id_is_the_one_written_before():
    # Literal, from the code before the change: rows already stored must keep matching.
    answer = await _post({**PERSONAL, **PRODUCT})
    assert answer["event_id"] == "catalog_event_80fd8a98ea83d191a049"
    assert (await _stored())["event_id"] == answer["event_id"]


async def test_the_row_id_ignores_body_and_topic_and_the_last_call_wins():
    one = await _post({"id": 1})
    two = await _post({"id": 2, **PERSONAL}, topic="products/create")
    assert one["event_id"] == two["event_id"]
    row = await _stored()
    assert row["topic"] == "products/create"
    assert row["payload"]["id"] == 2


@pytest.mark.parametrize("changed", [{"event_type": "other"}, {"source_ref": "wh_2"}])
async def test_another_event_type_or_source_ref_is_another_row(changed):
    one = await _post({"id": 1})
    two = await _post({"id": 1}, **changed)
    assert one["event_id"] != two["event_id"]
    assert len(await _rows()) == 2


@pytest.mark.parametrize("source_ref", [None, ""])
async def test_without_a_source_ref_every_call_is_a_new_row(source_ref):
    one = await _post({"id": 1}, source_ref=source_ref)
    two = await _post({"id": 1}, source_ref=source_ref)
    assert one["event_id"] != two["event_id"]
    assert len(await _rows()) == 2


@pytest.mark.parametrize("topic", ["products/update", "orders/create", None])
async def test_the_caller_gets_the_same_response(topic):
    answer = await _post({**PERSONAL, **PRODUCT}, topic=topic)
    row = await _stored()
    created = answer.pop("created_at")
    assert datetime.fromisoformat(created) == datetime.fromisoformat(row["created"])
    assert answer == {
        "event_id": row["event_id"],
        "merchant_id": MERCHANT,
        "connector": "shopify",
        "event_type": "product_webhook",
        "topic": topic,
        "status": "pending",
    }
    assert row["source_ref"] == "wh_1" and row["status"] == "pending"


async def test_a_repeat_call_gets_the_same_response():
    assert await _post({"id": 1}) == await _post({**PERSONAL, "id": 2})


async def test_an_empty_body_is_accepted():
    await _post(content=b"")
    assert (await _stored())["source_ref"] == "wh_1"


async def test_a_body_that_is_not_an_object_is_refused_and_stores_nothing():
    await _post([PERSONAL], expect=422)
    assert await _rows() == []


async def test_another_merchant_is_refused_and_stores_nothing():
    await _post({"id": 1}, merchant_id="merch_catpayload_other", expect=403)
    found = await database.fetch_all("SELECT event_id FROM catalog_sync_events WHERE merchant_id LIKE 'merch_catpayload%'")
    assert found == []
