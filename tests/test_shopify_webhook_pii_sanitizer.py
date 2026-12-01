"""Only listed fields of a Shopify webhook are stored (services/shopify_webhook_payload_rule.py).

Expectations come from Shopify's documented shapes (tests/shopify_webhook_documented_payloads.py)
and from DROPPED below, which is written out by hand rather than derived from the rule.
"""

from __future__ import annotations

import base64
import copy
import hmac
import json
import logging
import re
import tomllib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Tuple

import httpx
import pytest
from fastapi import FastAPI

import services.shopify_webhook_ingest as ingest
import services.shopify_webhook_payload_rule as rule
from services.pcs_fact_ingest import _extract_order_id_from_shopify_payload, _topic_to_fact_type
from services.pcs_reducer import reduce_order_facts
from tests.shopify_webhook_documented_payloads import DOCUMENTED, ID_NAMES, UNINSTALLED, build, expand, leaf_paths, marker, put

ROOT = Path(__file__).resolve().parents[1]
MARKS = {"pii_stripped", "pii_rule"}
CATALOG = {"products/create", "products/update", "products/delete", "inventory_levels/update"}
# Kept fields that must have a fixed shape, with one value of it (a path marker has none).
PRODUCT_VALUES = {
    "id": 788032119674292922,
    "admin_graphql_api_id": "gid://shopify/Product/788032119674292922",
    "status": "active",
    "created_at": "2026-01-15T07:00:00-05:00",
    "updated_at": "2026-01-15T07:00:00.123Z",
    "published_at": "2026-01-15T07:00:00-05:00",
}
INVENTORY_VALUES = {
    "inventory_item_id": 271878346596884015,
    "location_id": "24826418",
    "available": -3,
    "updated_at": "2026-01-15T07:00:00-05:00",
    "admin_graphql_api_id": "gid://shopify/InventoryLevel/24826418?inventory_item_id=271878346596884015",
}
COMPLIANCE_VALUES = {"shop_id": 954889, "data_request.id": 9999, "orders_requested[]": 299938, "orders_to_redact[]": "280263"}
SHAPED = {
    **{t: PRODUCT_VALUES for t in CATALOG},
    "inventory_levels/update": INVENTORY_VALUES,
    **{t: COMPLIANCE_VALUES for t in ("customers/data_request", "customers/redact", "shop/redact")},
}

# Every field name that must never be stored, wherever it appears in a payload.
DROPPED_NAMES = set(
    """
    title variant_title vendor body_html handle product_type merchant_business_entity_id
    browser_ip buyer_accepts_marketing cart_token checkout_token checkout_id confirmation_number contact_email
    customer_locale customer_url device_id email landing_site landing_site_ref location_id note order_status_url
    phone po_number reference referring_site source_identifier source_url tags tax_exempt token user_id
    tracking_number tracking_numbers tracking_url tracking_urls message authorization payment_id
    remote_reference customer_note return_reason_note shop_owner customer_email address1 address2 city zip
    province province_code latitude longitude country_name primary_locale timezone iana_timezone
    google_apps_domain primary_location_id
    """.split()
)
# Objects of which nothing may be stored.
DROPPED_OBJECTS = set(
    """
    client_details payment_details customer billing_address shipping_address destination origin_address
    origin_location destination_location receipt company payment_terms properties attributed_staffs returns
    line_item_groups
    """.split()
)
# Dropped only under one parent, because the same name is safe elsewhere.
DROPPED_PATHS = {
    "note_attributes[].name", "note_attributes[].value",
    "discount_codes[].code",
    "discount_applications[].code", "discount_applications[].title", "discount_applications[].description",
    "order_adjustments[].reason", "line_items[].name", "line_item.name", "exchange_line_items[].line_item",
    "shipping_lines[].code", "shipping_lines[].source", "shipping_line.code", "shipping_line.source",
}
DROPPED_BY_TOPIC = {
    "app/uninstalled": set(UNINSTALLED)
    - set("id domain myshopify_domain created_at updated_at currency country_code plan_name".split()),
}


def _is_dropped(topic: str, path: str) -> bool:
    names = [p.replace("[]", "") for p in path.split(".")]
    if names[-1] in DROPPED_NAMES or set(names) & DROPPED_OBJECTS:
        return True
    if any(path == p or path.endswith("." + p) for p in DROPPED_PATHS):
        return True
    return path in DROPPED_BY_TOPIC.get(topic, set())


def _stored(topic: str, payload: Any) -> Dict[str, Any]:
    return rule.minimize_webhook_payload(topic, copy.deepcopy(payload))


def _kept_paths(topic: str, payload: Any) -> set:
    return {p for p in leaf_paths(_stored(topic, payload)) if p not in MARKS}


def _payload(topic: str) -> Dict[str, Any]:
    """The documented payload: path markers, and a well-shaped value where a shape is required."""
    payload = build(DOCUMENTED[topic])
    for path, value in SHAPED.get(topic, {}).items():
        if path in DOCUMENTED[topic]:
            put(payload, path, value)
    return payload


def _expected(topic: str) -> set:
    documented = set(expand(DOCUMENTED[topic]))
    if topic in CATALOG:
        return documented & set(SHAPED[topic])
    return {p for p in documented if not _is_dropped(topic, p)}


def _problems(topic: str) -> List[str]:
    """Documented fields stored that must not be, and fields lost that must be kept."""
    expected = _expected(topic)
    kept = _kept_paths(topic, _payload(topic))
    return sorted(f"stored {p}" for p in kept - expected) + sorted(f"lost {p}" for p in expected - kept)


@pytest.mark.parametrize("topic", sorted(DOCUMENTED))
def test_documented_payload_keeps_exactly_the_safe_fields(topic):
    assert _problems(topic) == []


@pytest.mark.parametrize("topic", sorted(DOCUMENTED))
def test_stored_values_are_unchanged_and_the_input_is_not_mutated(topic):
    payload = _payload(topic)
    before = copy.deepcopy(payload)
    stored = rule.minimize_webhook_payload(topic, payload)
    assert payload == before
    shaped = SHAPED.get(topic, {})
    for path in _kept_paths(topic, payload):
        assert json.dumps(shaped.get(path, marker(path))) in json.dumps(stored), path
    assert stored["pii_stripped"] is True and stored["pii_rule"] == rule.RULE_VERSION


# ---- fault checks: one per key -------------------------------------------------------


def _containers(payload: Any, prefix: str = "") -> Iterator[str]:
    """Every object the rule could store something from (a dropped object is planted whole)."""
    yield prefix
    for key, value in payload.items():
        if key in DROPPED_OBJECTS or key in DROPPED_NAMES:
            continue
        if isinstance(value, list) and value and isinstance(value[0], dict):
            yield from _containers(value[0], f"{prefix}{key}[].")
        elif isinstance(value, dict):
            yield from _containers(value, f"{prefix}{key}.")


PLANTED_SHAPES = {
    "value": lambda v: v,
    "object": lambda v: {"inner": v},
    "list of values": lambda v: [v],
    "list of objects": lambda v: [{"id": v}],
}


@pytest.mark.parametrize("topic", sorted(DOCUMENTED))
@pytest.mark.parametrize("shape", sorted(PLANTED_SHAPES))
def test_sensitive_keys_are_dropped_at_every_depth(topic, shape):
    """Every sensitive key planted in every object of the payload, each with its own value."""
    payload = _payload(topic)
    planted = 0
    for container in list(_containers(payload)):
        for key in sorted(DROPPED_NAMES | DROPPED_OBJECTS) + ["a_field_added_next_year"]:
            put(payload, f"{container}{key}", PLANTED_SHAPES[shape](f"SECRET {container}{key} "))
            planted += 1
    assert planted >= 60
    leaked = sorted(set(re.findall(r"SECRET [^ ]*", json.dumps(_stored(topic, payload)))))
    assert leaked == []


@pytest.mark.parametrize("topic", sorted(DOCUMENTED))
def test_an_object_where_a_value_belongs_is_dropped(topic):
    """Shopify turning a plain field into an object must not open a new way in."""
    for path in sorted(_kept_paths(topic, _payload(topic))):
        payload = _payload(topic)
        put(payload, path, {"email": "SECRET-VALUE", "first_name": "SECRET-VALUE"})
        assert "SECRET-VALUE" not in json.dumps(_stored(topic, payload)), path


def _spec_slots() -> List[Tuple[str, Dict[str, Any], str]]:
    """Every (label, rule object, key) of the live rule, each shared object once."""
    seen: set = set()
    slots: List[Tuple[str, Dict[str, Any], str]] = []

    def walk(spec: Any, label: str) -> None:
        if not isinstance(spec, dict) or id(spec) in seen:
            return
        seen.add(id(spec))
        for key, sub in spec.items():
            slots.append((f"{label}.{key}", spec, key))
            walk(sub, f"{label}.{key}")

    for prefix, spec in rule._RULES_BY_PREFIX:
        walk(spec, prefix)
    for topic, spec in rule._RULES_BY_TOPIC.items():
        walk(spec, topic)
    walk(rule._UNKNOWN, "unknown")
    return slots


def test_fault_storing_any_dropped_documented_field_is_caught():
    """Add each dropped field back to the rule, one at a time: the check must fail each time."""
    missed = []
    tried = 0
    for topic in sorted(DOCUMENTED):
        for path in sorted(set(expand(DOCUMENTED[topic])) - _expected(topic)):
            if path.startswith("note_attributes"):
                continue  # not a field list; test_only_pivota_note_attributes_are_stored
            spec: Any = rule.rule_for_topic(topic)
            undo = None
            parts = [p.replace("[]", "") for p in path.split(".")]
            for part in parts[:-1]:
                if not isinstance(spec.get(part), dict):
                    undo = undo or (spec, part)
                    spec[part] = {}
                spec = spec[part]
            undo = undo or (spec, parts[-1])
            spec[parts[-1]] = rule._LEAF_LIST if path.endswith("[]") else rule._LEAF
            tried += 1
            try:
                if not _problems(topic):
                    missed.append(f"{topic} {path}")
            finally:
                undo[0].pop(undo[1])
    assert tried > 300 and missed == []
    assert all(_problems(t) == [] for t in DOCUMENTED)


# Kept without a documented sample: fallback spellings the readers look up, each pinned by a
# reader test below, and note_attributes (test_only_pivota_note_attributes_are_stored).
KEPT_WITHOUT_A_SAMPLE = {
    "orders/.shopify_order_id", "orders/.order_id", "orders/.status", "orders/.order_status",
    "orders/.note_attributes", "returns/.shopify_order_id", "disputes/.shopify_order_id", "disputes/.state",
    "unknown.id", "unknown.order_id", "unknown.shopify_order_id",
}


def test_fault_losing_any_kept_field_is_caught():
    """Remove each field from the rule, one at a time: a documented check must fail each time."""
    uncaught = set()
    slots = _spec_slots()
    for label, spec, key in slots:
        removed = spec.pop(key)
        try:
            if not any(_problems(t) for t in DOCUMENTED):
                uncaught.add(label)
        finally:
            spec[key] = removed
    assert len(slots) > 200
    assert uncaught == KEPT_WITHOUT_A_SAMPLE


# ---- note attributes -----------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(rule.NOTE_ATTRIBUTE_NAMES))
def test_each_attribute_pivota_writes_is_stored(name):
    entry = {"name": name, "value": "clk_abc-1.2"}
    assert _stored("orders/paid", {"note_attributes": [entry]})["note_attributes"] == [entry]
    flat = {"note_attributes": {name: "clk_1", "gift message": "SECRET"}}
    assert _stored("orders/paid", flat)["note_attributes"] == [{"name": name, "value": "clk_1"}]


def test_the_attribute_names_are_the_ones_our_code_writes():
    """The set above, read back from the three places that write attributes."""
    sources = "\n".join(
        (ROOT / name).read_text()
        for name in (
            "routes/order_routes.py", "services/shopify_transactions_service.py", "services/outbound_links_service.py",
        )
    )
    written = set(re.findall(r'["\[](pivota_[a-z_]+)["\]]', sources))
    assert rule.NOTE_ATTRIBUTE_NAMES <= written
    assert "pivota_orphan_reason" in written and "pivota_orphan_reason" not in rule.NOTE_ATTRIBUTE_NAMES


def test_the_attribute_value_shape_is_the_one_the_links_service_uses():
    from services import outbound_links_service as links

    for key in (links.SHOPIFY_CART_CLICK_ATTRIBUTE, links.SHOPIFY_CART_RECOVERY_ATTRIBUTE):
        assert links._REDACTION_KEEP_VALUES[key].pattern == rule.NOTE_ATTRIBUTE_VALUE.pattern


@pytest.mark.parametrize("name,value", [
    ("gift message", "SECRET"),
    ("not_pivota_click_id", "SECRET"),
    ("pivota_gift for SECRET", "x"),
    ("pivota_click_id SECRET", "x"),
    ("SECRET pivota_click_id", "x"),
    ("pivota_orphan_reason", "SECRET"),
    ("pivota_anything", "SECRET"),
    ("PIVOTA_CLICK_ID", "SECRET"),
    ("pivota_click_id", "SECRET@example.com"),
    ("pivota_click_id", "SECRET two words"),
    ("pivota_click_id", "SECRET\n"),
    ("pivota_click_id", "SECRET" * 20000),
    ("pivota_click_id", ""),
    ("pivota_click_id", None),
    ("pivota_click_id", 5),
    ("pivota_click_id", {"nested": "SECRET"}),
    ("pivota_click_id", ["SECRET"]),
    (None, "SECRET"),
    (["SECRET"], "x"),
])
def test_other_note_attributes_are_not_stored(name, value):
    payload = {"note_attributes": [{"name": name, "value": value}, {"name": "pivota_click_id", "value": "clk_1"}]}
    assert _stored("orders/paid", payload)["note_attributes"] == [{"name": "pivota_click_id", "value": "clk_1"}]


@pytest.mark.parametrize("whole", ["SECRET", 5, True])
def test_note_attributes_of_another_type_are_not_stored(whole):
    assert "note_attributes" not in _stored("orders/paid", {"id": 1, "note_attributes": whole})


def test_note_attribute_list_items_that_are_not_objects_are_not_stored():
    payload = {"note_attributes": ["SECRET", ["SECRET"], None, {"name": "pivota_click_id", "value": "c", "extra": "SECRET"}]}
    assert _stored("orders/paid", payload)["note_attributes"] == [{"name": "pivota_click_id", "value": "c"}]


# ---- topics --------------------------------------------------------------------------


def _subscribed_topics() -> set:
    """Every topic any of our registration lists asks Shopify for."""
    from routes.merchant_store_connections import _SHOPIFY_OAUTH_REQUIRED_WEBHOOK_TOPICS
    from routes.ops_shopify_integration_routes import _SWEEP_WEBHOOK_TOPICS

    topics = set(_SHOPIFY_OAUTH_REQUIRED_WEBHOOK_TOPICS) | set(_SWEEP_WEBHOOK_TOPICS)
    for sub in tomllib.loads((ROOT / "shopify.app.toml").read_text())["webhooks"]["subscriptions"]:
        topics |= set(sub.get("topics") or []) | set(sub.get("compliance_topics") or [])
    for name in ("routes/webhook_routes.py", "services/shopify_integration_verify.py"):
        blocks = re.findall(r"^ +topics = \[\n(.*?)^ +\]", (ROOT / name).read_text(), re.S | re.M)
        assert len(blocks) == 1, f"{name}: the registration list moved"
        topics |= set(re.findall(r'^ +"([a-z_]+/[a-z_]+)",', blocks[0], re.M))
    return topics


def test_every_subscribed_topic_has_a_documented_payload_and_its_own_rule():
    topics = _subscribed_topics()
    assert {"orders/paid", "fulfillments/update", "disputes/create", "customers/redact", "products/delete"} <= topics
    undocumented = topics - set(DOCUMENTED)
    assert undocumented == {"returns/create"}, f"no documented payload is tested for {sorted(undocumented)}"
    for topic in topics:
        assert rule.rule_for_topic(topic) is not rule._UNKNOWN, topic


@pytest.mark.parametrize("topic", sorted(CATALOG | {"products/anything", "inventory_levels/connect"}))
def test_a_body_sent_under_a_catalog_topic_stores_no_text(topic):
    """The topic is outside the signature: a signed order body can arrive as products/update."""
    body = {
        **_payload("orders/paid"), "email": "SECRET@example.com", "title": "SECRET", "tags": "SECRET",
        "status": "SECRET lives here", "created_at": "SECRET", "published_at": "SECRET", "id": "SECRET",
        "available": "SECRET", "location_id": "SECRET", "admin_graphql_api_id": "gid://shopify/SECRET/1",
    }
    stored = _stored(topic, body)
    assert "SECRET" not in json.dumps(stored) and "<" not in json.dumps(stored)
    assert stored["pii_stripped"] is True and stored["pii_rule"] == 2


@pytest.mark.parametrize("topic", ["carts/create", "carts/update", "checkouts/create", "checkouts/update",
                                   "customers/create", "customers/update", "customers/merge"])
def test_cart_checkout_and_customer_topics_keep_nothing(topic):
    payload = {"id": 1, "token": "t", "order_id": 2, "shopify_order_id": 3, "email": "e", "customer": {"id": 4}}
    assert _stored(topic, payload) == {"pii_stripped": True, "pii_rule": 2}


NOT_A_NUMBER = [
    "SECRET", "12a", "a12", "12 SECRET", "12\n", "", True, 1.5, {"id": 1}, [1], "1" * 33, 10**32,
    "\u0661\u0662\u0663",  # Arabic-Indic digits
    "\uff11\uff12",  # full-width digits
    "\u00b2",  # superscript two: str.isdigit() is true
]


@pytest.mark.parametrize("value", NOT_A_NUMBER + ["gid://shopify/Order/1"])
def test_an_id_slot_takes_whole_numbers_and_digits_only(value):
    assert "id" not in _stored("draft_orders/create", {"id": value})
    lists = _stored("customers/redact", {"orders_to_redact": [value, 7, "8"], "orders_requested": [value]})
    assert lists["orders_to_redact"] == [7, "8"] and lists["orders_requested"] == []
    for key in ("orders_to_redact", "orders_requested"):
        assert key not in _stored("customers/redact", {key: "SECRET"})
    redact = _stored("customers/data_request", {"shop_id": value, "data_request": {"id": value}})
    assert "shop_id" not in redact and redact["data_request"] == {}


@pytest.mark.parametrize("topic", ["draft_orders/create", "unknown", "orders", "customer/create", "", None])
def test_a_topic_nobody_listed_keeps_only_the_lookup_ids(topic):
    payload = {"id": 1, "order_id": "2", "shopify_order_id": 3, "status": "SECRET", "email": "SECRET", "name": "SECRET"}
    assert _stored(topic, payload) == {
        "id": 1, "order_id": "2", "shopify_order_id": 3, "pii_stripped": True, "pii_rule": 2,
    }


def test_topic_case_and_spaces_do_not_change_the_rule():
    payload = build(DOCUMENTED["fulfillments/create"])
    assert _stored("  Fulfillments/Create ", payload) == _stored("fulfillments/create", payload)


@pytest.mark.parametrize("body", [["a"], "text", 5, None, True])
@pytest.mark.parametrize("topic", ["orders/paid", "products/update", "unknown"])
def test_a_body_that_is_not_an_object_is_not_stored(topic, body):
    assert _stored(topic, body) == {"body_dropped": "not_a_json_object", "pii_stripped": True, "pii_rule": 2}


@pytest.mark.parametrize("key,value", [
    ("status", "active SECRET"),
    ("status", "SECRET active"),
    ("status", "active\n"),
    ("updated_at", "2026-01-15T07:00:00Z SECRET"),
    ("updated_at", "SECRET 2026-01-15T07:00:00Z"),
    ("created_at", "2026-01-15T07:00:00Z\nSECRET"),
    ("admin_graphql_api_id", "gid://shopify/Product/788032119674292922 SECRET"),
    ("admin_graphql_api_id", "gid://shopify/Product/788032119674292922?inventory_item_id=1SECRET"),
    ("admin_graphql_api_id", "SECRET gid://shopify/Product/788032119674292922"),
    ("id", "788032119674292922 SECRET"),
])
def test_a_shaped_catalog_value_must_match_to_its_last_character(key, value):
    assert _stored("products/update", {key: value}) == {"pii_stripped": True, "pii_rule": 2}


# Every id slot of every rule, by its documented path.
ID_SLOTS = [
    (topic, path)
    for topic in ("orders/paid", "fulfillments/create", "refunds/create", "returns/approve", "disputes/create",
                  "tender_transactions/create", "app/uninstalled")
    for path in expand(DOCUMENTED[topic])
    if path in _expected(topic) and path.split(".")[-1] in ID_NAMES | {"admin_graphql_api_id"}
] + [(t, k) for t, k in (("orders/paid", "order_id"), ("orders/paid", "shopify_order_id"),
                         ("returns/approve", "order_id"), ("returns/approve", "shopify_order_id"),
                         ("disputes/create", "shopify_order_id"))]


@pytest.mark.parametrize("topic,path", ID_SLOTS)
def test_an_id_slot_never_stores_a_token(topic, path):
    """A cart's id is its token, and a signed cart body can come under any topic."""
    is_gid = path.endswith("admin_graphql_api_id")
    for bad in [v for v in NOT_A_NUMBER if v != ""] + [
        "c1-7a37d5f4bd9c6a2e8f0011223344", "gid://shopify/Cart/7a37d5f4", "gid://shopify/SECRET/1",
        "gid://shopify/Order/1 SECRET", "gid://shopify/Order/SECRET", "gid://shopify/Order/\u0661",
    ]:
        payload: Dict[str, Any] = {}
        put(payload, path, bad)
        assert path not in leaf_paths(_stored(topic, payload)), bad
    good = ["gid://shopify/Order/1", None] + ([] if is_gid else [7, "8"])
    for value in good:
        payload = {}
        put(payload, path, value)
        assert path in leaf_paths(_stored(topic, payload)), value


def test_the_id_slots_cover_every_rule():
    assert len(ID_SLOTS) > 60 and {t.split("/")[0] for t, _ in ID_SLOTS} == {
        "orders", "fulfillments", "refunds", "returns", "disputes", "tender_transactions", "app"}
    assert rule._ID_NAMES == ID_NAMES


@pytest.mark.parametrize("key,bad", [
    ("cancel_reason", ["SECRET"]),
    ("cancel_reason", [["SECRET"]]),
    ("cancel_reason", "SECRET" + "x" * rule.MAX_TEXT),
    ("payment_gateway_names", "SECRET"),
    ("payment_gateway_names", [{"a": "SECRET"}, ["SECRET"], "SECRET" + "x" * rule.MAX_TEXT]),
    ("line_items", "SECRET"),
    ("line_items", ["SECRET", ["SECRET"], 5, None]),
    ("total_price_set", "SECRET"),
    ("total_price_set", ["SECRET"]),
    ("discount_codes", 5),
])
def test_a_value_of_the_wrong_kind_is_dropped(key, bad):
    """A leaf given a list, a non-object in an object list, a plain value in an object slot."""
    stored = _stored("orders/paid", {"id": 1, key: bad})
    assert "SECRET" not in json.dumps(stored)
    assert stored.get(key) in (None, [])
    if not isinstance(bad, list) or key == "cancel_reason":
        assert key not in stored


def test_a_text_at_the_length_limit_is_kept():
    text = "x" * rule.MAX_TEXT
    assert _stored("orders/paid", {"cancel_reason": text})["cancel_reason"] == text


# ---- the readers of the stored copy --------------------------------------------------


def _reader_payload(topic: str) -> Dict[str, Any]:
    payload = _payload(topic)
    if topic.startswith("orders/"):
        for key in ("current_total_price", "total_price", "subtotal_price", "total_tax", "total_discounts"):
            payload[key] = "12.50"
            payload[f"{key}_set"] = {"shop_money": {"amount": "12.50", "currency_code": "USD"}}
        payload.update(currency="USD", cancelled_at=None, closed_at=None, status="open")
    return payload


READER_KEYS = {
    "id", "order_id", "shopify_order_id", "status", "state", "order_status", "shipment_status", "cancelled_at",
    "closed_at", "financial_status", "fulfillment_status", "currency", "presentment_currency",
    "current_total_price", "total_price", "subtotal_price", "total_tax", "total_discounts",
}


@pytest.mark.parametrize("topic", sorted(DOCUMENTED))
def test_readers_get_the_same_answer_from_the_stored_copy(topic):
    raw = _reader_payload(topic)
    at = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def facts(payload: Dict[str, Any]) -> list:
        return [{"fact_type": _topic_to_fact_type(topic), "dedupe_key": "k", "occurred_at": at, "payload_json": payload}]

    # Each reducer key is also tried alone, so a fallback cannot hide a lost key.
    candidates = [raw] + [{"id": raw.get("id"), k: raw[k]} for k in sorted(set(raw) & (READER_KEYS | {f"{r}_set" for r in READER_KEYS}))]
    for payload in candidates:
        stored = _stored(topic, payload)
        assert reduce_order_facts(facts(stored)) == reduce_order_facts(facts(payload)), payload.keys()
        assert _extract_order_id_from_shopify_payload(topic, stored) == _extract_order_id_from_shopify_payload(
            topic, payload
        )
    stored = _stored(topic, raw)
    for key in ("id", "order_id", "shopify_order_id"):  # readiness/sync_audit.py
        assert stored.get(key) == raw.get(key)


# The keys readiness/sync_audit.py looks rows up by, where the topic's body can carry them.
LOOKUP_KEYS = [
    (topic, key)
    for topic in sorted(DOCUMENTED)
    if topic.startswith(("orders/", "fulfillments/", "refunds/", "returns/", "disputes/", "tender_transactions/"))
    for key in ("id", "order_id", "shopify_order_id")
    if key != "shopify_order_id" or topic.startswith(("orders/", "returns/", "disputes/"))
]


@pytest.mark.parametrize("topic,key", LOOKUP_KEYS)
def test_lookup_keys_survive_for_every_order_topic(topic, key):
    assert _stored(topic, {key: 7})[key] == 7


@pytest.mark.parametrize("topic,key", [
    ("orders/paid", "order_status"), ("orders/paid", "status"),
    ("disputes/create", "state"), ("disputes/create", "status"),
    ("fulfillments/update", "status"), ("fulfillments/update", "shipment_status"),
])
def test_reducer_status_keys_survive(topic, key):
    assert _stored(topic, {"id": 1, key: "x"})[key] == "x"


# ---- the write itself ----------------------------------------------------------------

PREV_HASH = "c" * 64
AT = datetime(2026, 1, 1, tzinfo=timezone.utc)


class _CapturingDB:
    def __init__(self) -> None:
        self.inserts: List[Dict[str, Any]] = []

    def transaction(self):
        class _Tx:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

        return _Tx()

    async def execute(self, query, values=None):
        return None

    async def fetch_one(self, query, values=None):
        if "INSERT INTO pcs_shopify_webhook_events" in query:
            self.inserts.append(values)
            return {"id": 1}
        return {"chain_hash": PREV_HASH}


async def _ingest(monkeypatch, topic: str, body: bytes) -> Dict[str, Any]:
    db = _CapturingDB()
    monkeypatch.setattr(ingest, "database", db)
    await ingest.ingest_shopify_webhook(
        merchant_id="merch_1", topic=topic, payload=body, shop_domain="teststore.myshopify.com",
        webhook_id="wh_1", occurred_at=AT, signature_verified=True,
    )
    return db.inserts[0]


@pytest.mark.parametrize("topic", sorted(DOCUMENTED))
async def test_ingest_writes_the_reduced_copy_and_the_hash_of_the_raw_body(monkeypatch, topic):
    payload = _payload(topic)
    body = json.dumps(payload).encode()
    row = await _ingest(monkeypatch, topic, body)
    assert json.loads(row["payload_json"]) == _stored(topic, payload)
    assert row["payload_sha256"] == ingest.sha256_hex(body)


@pytest.mark.parametrize("topic", ["Orders/Paid", "ORDERS/PAID", " orders/paid "])
async def test_ingest_reduces_a_mixed_case_topic_by_its_own_rule(monkeypatch, topic):
    payload = _payload("orders/paid")
    row = await _ingest(monkeypatch, topic, json.dumps(payload).encode())
    assert json.loads(row["payload_json"]) == _stored("orders/paid", payload)
    assert row["topic"] == topic


async def test_two_bodies_without_a_webhook_id_are_two_rows_even_if_reduced_alike(monkeypatch):
    """The key is the hash of the RAW body: the same reduced copy must not merge two deliveries."""
    db = _CapturingDB()
    monkeypatch.setattr(ingest, "database", db)
    for note in ("first", "second"):
        await ingest.ingest_shopify_webhook(
            merchant_id="m", topic="orders/paid", payload=json.dumps({"id": 1, "note": note}).encode(),
            shop_domain="s", webhook_id=None, occurred_at=AT, signature_verified=True,
        )
    first, second = db.inserts
    assert first["payload_json"] == second["payload_json"]
    assert first["idempotency_key"] != second["idempotency_key"]


async def test_the_chain_hash_covers_the_previous_row_and_the_raw_body(monkeypatch):
    body = json.dumps(_payload("orders/paid")).encode()
    row = await _ingest(monkeypatch, "orders/paid", body)
    link = (ingest.sha256_hex(body), "teststore.myshopify.com:orders/paid:wh_1", AT.isoformat())
    assert row["prev_chain_hash"] == PREV_HASH
    assert row["chain_hash"] == ingest.chain_hash(PREV_HASH, *link)
    assert row["chain_hash"] != ingest.chain_hash(None, *link)


@pytest.mark.parametrize("body", [b"not json jane@example.com", b"\xff\xfe", b'["jane@example.com"]'])
async def test_ingest_never_stores_a_body_it_cannot_read(monkeypatch, body):
    row = await _ingest(monkeypatch, "orders/paid", body)
    assert "jane" not in row["payload_json"] and "_raw" not in row["payload_json"]


@pytest.mark.parametrize("topic", ["orders/paid", "products/update"])
async def test_a_failing_strip_stores_nothing(monkeypatch, topic):
    def broken(*_args):
        raise RuntimeError("strip failed")

    monkeypatch.setattr(ingest, "minimize_webhook_payload", broken)
    db = _CapturingDB()
    monkeypatch.setattr(ingest, "database", db)
    with pytest.raises(RuntimeError):
        await ingest.ingest_shopify_webhook(
            merchant_id="m", topic=topic, payload=b'{"email":"jane@example.com"}', shop_domain="s",
            webhook_id="w", occurred_at=AT, signature_verified=True,
        )
    assert db.inserts == []


# ---- through the route ---------------------------------------------------------------


SECRET = "test-webhook-secret-for-this-file"
SHOP = "teststore.myshopify.com"


async def _post(monkeypatch, topic: str, body: Any, *, strip: Any = None, production: bool = False) -> Tuple[Any, _CapturingDB, List[Dict[str, Any]]]:
    import routes.webhook_routes as wr

    db, catalog = _CapturingDB(), []

    async def merchant(_id):
        return {"merchant_id": "merch_1"}

    async def stores(_id):
        return [{"platform": "shopify", "domain": SHOP, "api_credentials": {"webhook_secret": SECRET}}]

    async def canonical(**_kw):
        return None

    async def catalog_event(**kw):
        catalog.append(kw)
        return {"event_id": "evt"}

    async def job(**_kw):
        return {"job_id": "job"}

    async def log_event(**_kw):
        return None

    monkeypatch.setattr(ingest, "database", db)
    for name, fake in (
        ("get_merchant_onboarding", merchant), ("get_merchant_active_stores", stores),
        ("ingest_shopify_commerce_event_best_effort", canonical), ("record_catalog_sync_event", catalog_event),
        ("create_catalog_sync_job", job), ("log_order_event", log_event),
    ):
        monkeypatch.setattr(wr, name, fake)
    if strip is not None:
        monkeypatch.setattr(ingest, "minimize_webhook_payload", strip)
        monkeypatch.setattr(wr, "minimize_webhook_payload", strip)
    monkeypatch.setattr(wr, "_shopify_prod_runtime", lambda: production)
    content = body if isinstance(body, bytes) else json.dumps(body).encode()
    signature = base64.b64encode(hmac.new(SECRET.encode(), content, "sha256").digest()).decode()
    app = FastAPI()
    app.include_router(wr.router)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            f"{wr.router.prefix}/shopify/merch_1", content=content,
            headers={"x-shopify-topic": topic, "x-shopify-shop-domain": SHOP, "x-shopify-webhook-id": "w",
                     "x-shopify-hmac-sha256": signature},
        )
    return resp, db, catalog


@pytest.mark.parametrize("topic", ["products/create", "products/update", "products/delete", "products/anything",
                                   "inventory_levels/update"])
async def test_both_copies_of_a_catalog_body_are_reduced(monkeypatch, topic):
    body = {**_payload("orders/paid"), **PRODUCT_VALUES, "email": "jane@example.com"}
    resp, db, catalog = await _post(monkeypatch, topic, body)
    assert resp.status_code == 200
    expected = _stored(topic, body)
    assert json.loads(db.inserts[0]["payload_json"]) == expected
    assert [c["payload_json"] for c in catalog] == [expected]
    assert "jane" not in json.dumps(catalog[0]["payload_json"])


async def test_a_catalog_body_that_is_not_an_object_is_in_neither_copy(monkeypatch):
    resp, db, catalog = await _post(monkeypatch, "products/update", ["jane@example.com"])
    assert resp.status_code == 200
    assert "jane" not in db.inserts[0]["payload_json"] and "jane" not in json.dumps(catalog[0]["payload_json"])


def _broken(*_args):
    raise RuntimeError("strip failed")


@pytest.mark.parametrize("topic,body,strip,written,logged", [
    ("products/update", {**_payload("orders/paid"), "email": "jane@example.com"}, None, 1, "Received Shopify webhook"),
    ("app/unlisted", {"email": "jane@example.com"}, None, 1, "Received Shopify webhook"),
    ("app/unlisted", {"email": "jane@example.com"}, _broken, 0, "persistence failed"),
    ("products/update", {"email": "jane@example.com"}, _broken, 0, "persistence failed"),
    ("app/unlisted", b"not json jane@example.com", None, 0, "Error handling Shopify webhook"),
    ("app/unlisted", b'{"email": "jane@example.com", "cut off', None, 0, "Error handling Shopify webhook"),
])
@pytest.mark.parametrize("production", [False, True])
async def test_the_body_is_never_logged(monkeypatch, topic, body, strip, written, logged, production):
    """Correctly signed, in and out of production, on the good path and on each failure."""
    import routes.webhook_routes as wr

    seen: List[str] = []

    class _Tap(logging.Handler):
        def emit(self, record):
            seen.append(logging.Formatter("%(message)s").format(record))

    tap = _Tap(level=logging.DEBUG)
    loggers = {logging.getLogger(), wr.logger, ingest.logger}
    levels = {lg: lg.level for lg in loggers}
    for lg in loggers:
        lg.addHandler(tap)
        lg.setLevel(logging.DEBUG)
    try:
        resp, db, _ = await _post(monkeypatch, topic, body, strip=strip, production=production)
    finally:
        for lg in loggers:
            lg.removeHandler(tap)
            lg.setLevel(levels[lg])
    assert len(db.inserts) == written
    assert [line for line in seen if logged in line], (resp.status_code, seen)
    assert not [line for line in seen if "jane" in line]
    assert "jane" not in resp.text
    if strip and production:
        assert resp.status_code == 500
