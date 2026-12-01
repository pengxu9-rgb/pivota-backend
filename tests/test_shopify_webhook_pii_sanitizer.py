"""Only listed fields of a Shopify webhook are stored (services/shopify_webhook_payload_rule.py).

Expectations come from Shopify's documented shapes (tests/shopify_webhook_documented_payloads.py)
and from DROPPED below, which is written out by hand rather than derived from the rule.
"""

from __future__ import annotations

import copy
import json
import re
import tomllib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Tuple

import pytest

import services.shopify_webhook_ingest as ingest
import services.shopify_webhook_payload_rule as rule
from services.pcs_fact_ingest import _extract_order_id_from_shopify_payload, _topic_to_fact_type
from services.pcs_reducer import reduce_order_facts
from tests.shopify_webhook_documented_payloads import DOCUMENTED, build, expand, leaf_paths, marker, put

ROOT = Path(__file__).resolve().parents[1]
MARKS = {"pii_stripped", "pii_rule"}
CATALOG = {"products/create", "products/update", "products/delete", "inventory_levels/update"}

# Every field name that must never be stored, wherever it appears in a payload.
DROPPED_NAMES = set(
    """
    browser_ip buyer_accepts_marketing cart_token checkout_token checkout_id confirmation_number contact_email
    customer_locale customer_url device_id email landing_site landing_site_ref location_id note order_status_url
    phone po_number reference referring_site source_identifier source_url tags tax_exempt token user_id
    tracking_number tracking_numbers tracking_url tracking_urls message authorization payment_id
    remote_reference customer_note return_reason_note shop_owner customer_email address1 address2 city zip
    province province_code latitude longitude country_name primary_locale timezone iana_timezone
    google_apps_domain source_identifier primary_location_id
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
    "order_adjustments[].reason",
}
DROPPED_BY_TOPIC = {
    "app/uninstalled": {
        "name", "source", "country", "money_format", "weight_unit", "plan_display_name", "finances",
    },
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


def _problems(topic: str) -> List[str]:
    """Documented fields stored that must not be, and fields lost that must be kept."""
    documented = set(expand(DOCUMENTED[topic]))
    expected = documented if topic in CATALOG else {p for p in documented if not _is_dropped(topic, p)}
    kept = _kept_paths(topic, build(DOCUMENTED[topic]))
    return sorted(f"stored {p}" for p in kept - expected) + sorted(f"lost {p}" for p in expected - kept)


@pytest.mark.parametrize("topic", sorted(DOCUMENTED))
def test_documented_payload_keeps_exactly_the_safe_fields(topic):
    assert _problems(topic) == []


@pytest.mark.parametrize("topic", sorted(DOCUMENTED))
def test_stored_values_are_unchanged_and_the_input_is_not_mutated(topic):
    payload = build(DOCUMENTED[topic])
    before = copy.deepcopy(payload)
    stored = rule.minimize_webhook_payload(topic, payload)
    assert payload == before
    for path in _kept_paths(topic, payload):
        assert marker(path) in json.dumps(stored)
    if topic in CATALOG:
        assert stored == payload
    else:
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


@pytest.mark.parametrize("topic", sorted(set(DOCUMENTED) - CATALOG))
@pytest.mark.parametrize("shape", sorted(PLANTED_SHAPES))
def test_sensitive_keys_are_dropped_at_every_depth(topic, shape):
    """Every sensitive key planted in every object of the payload, each with its own value."""
    payload = build(DOCUMENTED[topic])
    planted = 0
    for container in list(_containers(payload)):
        for key in sorted(DROPPED_NAMES | DROPPED_OBJECTS) + ["a_field_added_next_year"]:
            put(payload, f"{container}{key}", PLANTED_SHAPES[shape](f"SECRET {container}{key} "))
            planted += 1
    assert planted >= 60
    leaked = sorted(set(re.findall(r"SECRET [^ ]*", json.dumps(_stored(topic, payload)))))
    assert leaked == []


@pytest.mark.parametrize("topic", sorted(set(DOCUMENTED) - CATALOG))
def test_an_object_where_a_value_belongs_is_dropped(topic):
    """Shopify turning a plain field into an object must not open a new way in."""
    for path in sorted(_kept_paths(topic, build(DOCUMENTED[topic]))):
        payload = build(DOCUMENTED[topic])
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
    for topic in sorted(set(DOCUMENTED) - CATALOG):
        for path in sorted(p for p in expand(DOCUMENTED[topic]) if _is_dropped(topic, p)):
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
    "unknown.id", "unknown.order_id", "unknown.shopify_order_id", "unknown.status",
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


@pytest.mark.parametrize("topic", ["orders/create", "orders/paid"])
def test_only_pivota_note_attributes_are_stored(topic):
    payload = {
        "id": 1,
        "note_attributes": [
            {"name": "pivota_click_id", "value": "clk_abc123"},
            {"name": " pivota_order_id ", "value": "ord_1"},
            {"name": "gift message", "value": "SECRET"},
            {"name": "birthday", "value": "SECRET"},
            {"name": "not_pivota_click_id", "value": "SECRET"},
            {"name": "pivota_click_id", "value": {"nested": "SECRET"}},
            {"name": "pivota_click_id", "value": "clk_2", "extra": "SECRET"},
            {"name": None, "value": "SECRET"},
            "SECRET",
        ],
    }
    assert _stored(topic, payload)["note_attributes"] == [
        {"name": "pivota_click_id", "value": "clk_abc123"},
        {"name": "pivota_order_id", "value": "ord_1"},
        {"name": "pivota_click_id", "value": "clk_2"},
    ]
    flat = {"id": 1, "note_attributes": {"pivota_click_id": "clk_1", "gift message": "SECRET"}}
    assert _stored(topic, flat)["note_attributes"] == [{"name": "pivota_click_id", "value": "clk_1"}]
    assert "note_attributes" not in _stored(topic, {"id": 1, "note_attributes": "SECRET"})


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
    for topic in topics - CATALOG:
        assert rule.rule_for_topic(topic) is not rule._UNKNOWN, topic
    assert rule.CATALOG_TOPICS == CATALOG


def test_catalog_payloads_carry_no_buyer_field():
    for topic in CATALOG:
        names = {p.split(".")[-1].replace("[]", "") for p in DOCUMENTED[topic]}
        # A product has its own `tags`; an inventory level is a location's stock.
        assert names & DROPPED_NAMES <= {"tags", "location_id"}


@pytest.mark.parametrize("topic", ["customers/create", "draft_orders/create", "checkouts/update", "unknown", "", None])
def test_a_topic_nobody_listed_keeps_only_the_lookup_keys(topic):
    payload = {"id": 1, "order_id": 2, "shopify_order_id": 3, "status": "x", "email": "SECRET", "name": "SECRET"}
    assert _stored(topic, payload) == {
        "id": 1, "order_id": 2, "shopify_order_id": 3, "status": "x", "pii_stripped": True, "pii_rule": 2,
    }


def test_topic_case_and_spaces_do_not_change_the_rule():
    payload = build(DOCUMENTED["fulfillments/create"])
    assert _stored("  Fulfillments/Create ", payload) == _stored("fulfillments/create", payload)


@pytest.mark.parametrize("body", [["a"], "text", 5, None, True])
@pytest.mark.parametrize("topic", ["orders/paid", "products/update", "unknown"])
def test_a_body_that_is_not_an_object_is_not_stored(topic, body):
    assert _stored(topic, body) == {"body_dropped": "not_a_json_object", "pii_stripped": True, "pii_rule": 2}


# ---- the readers of the stored copy --------------------------------------------------


def _reader_payload(topic: str) -> Dict[str, Any]:
    payload = build(DOCUMENTED[topic])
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
        return None


async def _ingest(monkeypatch, topic: str, body: bytes) -> Dict[str, Any]:
    db = _CapturingDB()
    monkeypatch.setattr(ingest, "database", db)
    await ingest.ingest_shopify_webhook(
        merchant_id="merch_1", topic=topic, payload=body, shop_domain="teststore.myshopify.com",
        webhook_id="wh_1", occurred_at=None, signature_verified=True,
    )
    return db.inserts[0]


@pytest.mark.parametrize("topic", sorted(DOCUMENTED))
async def test_ingest_writes_the_reduced_copy_and_the_hash_of_the_raw_body(monkeypatch, topic):
    payload = build(DOCUMENTED[topic])
    body = json.dumps(payload).encode()
    row = await _ingest(monkeypatch, topic, body)
    assert json.loads(row["payload_json"]) == _stored(topic, payload)
    assert row["payload_sha256"] == ingest.sha256_hex(body)


@pytest.mark.parametrize("body", [b"not json jane@example.com", b"\xff\xfe", b'["jane@example.com"]'])
async def test_ingest_never_stores_a_body_it_cannot_read(monkeypatch, body):
    row = await _ingest(monkeypatch, "orders/paid", body)
    assert "jane" not in row["payload_json"] and "_raw" not in row["payload_json"]
