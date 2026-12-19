"""The one-line Shop Pay promotion proof. No checkout calls or buyer sessions."""

from copy import deepcopy
from datetime import datetime, timezone

import pytest

from services.payment_orchestration import promotion_ucp as ucp


NOW = 1780000000
ROW = {"agent_id": "agent.1", "agent_user_ref_hash": "buyer.1", "merchant_domain": "test.example",
       "market": "US", "currency": "USD", "store_checkout_id": "cart", "quantity": 1,
       "our_price_minor": 2500}


@pytest.fixture(autouse=True)
def _enable(monkeypatch):
    monkeypatch.setenv(ucp.FLAG, "1")
    monkeypatch.setattr(ucp, "time", type("Clock", (), {"time": lambda: NOW}))


def _stamp(delta):
    return datetime.fromtimestamp(NOW + delta, tz=timezone.utc).isoformat()


def _receipt(**parts):
    return [{"type": k, "amount": v} for k, v in parts.items()]


def _cart():
    return {
        "status": "ready_for_complete", "id": "cart", "currency": "USD", "expires_at": _stamp(200),
        "totals": _receipt(subtotal=2500, items_discount=-250, fulfillment=600, discount=-600,
                           tax=100, fee=5, total=2355),
        "line_items": [{"id": "unit", "item": {"id": "variant", "price": 2500}, "quantity": 1,
                        "totals": _receipt(subtotal=2500, discount=-250, total=2250)}],
        "fulfillment": {"methods": [{
            "id": "ship", "type": "shipping", "line_item_ids": ["unit"],
            "destinations": [{"id": "one", "type": "shipping_address", "street_address": "1 Example",
                              "address_country": "US"}], "selected_destination_id": "one",
            "groups": [{"id": "box", "line_item_ids": ["unit"], "selected_option_id": "standard",
                        "options": [{"id": "express"}, {"id": "standard", "selected": True,
                                                       "totals": _receipt(subtotal=600, discount=-600, total=0)}]}],
        }]},
        "discounts": {"codes": ["testcode"], "applied": [
            {"code": "TESTCODE", "title": "Private code", "priority": 1, "method": "each",
             "provisional": False, "allocations": [{"path": "$.line_items[0]", "amount": 250}], "amount": 250},
            {"title": "Shipping benefit", "automatic": True, "priority": 2, "method": "across", "amount": 600,
             "allocations": [{"path": '$.totals[?@.type == "fulfillment"]', "amount": 600}]}]},
    }


def _review(doc):
    return ucp.review(doc, ROW, 3205)


def _option(doc):
    return doc["fulfillment"]["methods"][0]["groups"][0]["options"][1]


def test_only_final_amounts_leave_the_service_earliest_deadline_binds():
    doc = _cart()
    doc["discounts"]["applied"][0]["expires_at"] = _stamp(60)
    _option(doc)["expires_at"] = _stamp(90)
    saved = deepcopy(doc)
    review = _review(doc)
    assert not review.refused and review.expires == NOW + 60
    assert review.breakdown == {"items_minor": 2500, "item_discount_minor": 250, "shipping_minor": 0,
                                "shipping_discount_minor": 600, "tax_minor": 100, "fees_minor": 5,
                                "total_minor": 2355}
    assert doc == saved and _review(saved) == review
    assert not any(s in repr(review) for s in ("Private code", "TESTCODE", "1 Example", "buyer.1"))
    assert ucp.review(doc, ROW, 3204).refused
    _option(doc)["id"] = "different"
    assert _review(doc).refused


def test_session_slide_does_not_hide_a_changed_offer_or_service_deadline():
    doc = _cart()
    doc["expires_at"] = _stamp(50)
    doc["discounts"]["applied"][0]["expires_at"] = _stamp(70)
    _option(doc)["expires_at"] = _stamp(90)
    original = _review(doc)
    assert not original.refused and original.expires == NOW + 50
    doc["expires_at"] = _stamp(150)
    fresh = _review(doc)
    assert fresh.evidence == original.evidence and fresh.expires == NOW + 70
    doc["expires_at"] = _stamp(30)
    assert _review(doc).evidence == original.evidence and _review(doc).expires == NOW + 30
    _option(doc)["expires_at"] = _stamp(100)
    assert _review(doc).evidence != original.evidence
    _option(doc)["expires_at"] = _stamp(90)
    doc["discounts"]["applied"][0]["expires_at"] = _stamp(100)
    assert _review(doc).evidence != original.evidence
    doc["expires_at"] = _stamp(0)
    assert _review(doc).refused


def test_an_incomplete_checkout_is_never_an_initial_review():
    doc = _cart()
    doc["status"] = "incomplete"
    assert _review(doc).refused


@pytest.mark.parametrize("target", [
    "$.totals.shipping", "$.totals.fulfillment", "$.totals[0]", "$.totals[*]",
    '$.totals[?@.type == "shipping"]', '$.totals[?@.type == "tax"]',
    '$.totals[?@.type == "fulfillment" || true]', "$.line_items[1]", "$.line_items[0]", None, 1,
])
def test_only_literal_paths_matching_the_specific_receipt_are_supported(target):
    doc = _cart()
    doc["discounts"]["applied"][1]["allocations"][0]["path"] = target
    assert _review(doc).refused


def test_matching_shipping_alias_and_code_identity():
    doc = _cart()
    doc["totals"][2]["type"] = "shipping"
    doc["discounts"]["applied"][1]["allocations"][0]["path"] = "$.totals[?@.type=='shipping']"
    original = _review(doc)
    assert not original.refused
    doc["discounts"]["applied"][0]["code"] = "new"
    assert _review(doc).refused
    doc["discounts"]["codes"] = ["new"]
    assert not _review(doc).refused and _review(doc).evidence != original.evidence


@pytest.mark.parametrize("value", [
    {"provisional": True}, {"provisional": 0}, {"estimated": True}, {"is_estimate": True},
    {"eligibility": "com.example.card"}, {"priority": True}, {"method": "invalid"}, {"automatic": True},
    {"starts_at": _stamp(2)}, {"expires_at": _stamp(0)}, {"expires_at": _stamp(-1)},
    {"expires_at": "2030-01-01"}, {"expires_at": "2030-01-01T00:00:00+00:60"},
    {"requires_verification": True}, {"amount": 250.0}, {"allocations": []}, {"title": " "},
])
def test_unconfirmed_or_conflicting_promotion_cannot_authorize_a_charge(value):
    doc = _cart()
    doc["discounts"]["applied"][0].update(value)
    assert _review(doc).refused


@pytest.mark.parametrize("path,value", [
    ((), {"currency_code": "CAD"}), ((), {"messages": [{"code": "promo_ineligible"}]}),
    ((), {"expires_at": _stamp(0)}), ((), {"tax_inclusive": True}), ((), {"estimated": True}),
    (("totals", 4), {"provisional": True}), (("totals", 4), {"currency": "GBP"}),
    (("line_items", 0), {"is_gift": True}), (("line_items", 0, "item"), {"price": True}),
    (("line_items", 0, "totals", 1), {"amount": -100}), (("discounts",), {"provisional": True}),
    (("discounts",), {"codes": ["testcode", "TESTCODE"]}), (("discounts", "applied", 1), {"code": "code"}),
    (("fulfillment", "methods", 0), {"id": ""}), (("fulfillment", "methods", 0), {"line_item_ids": ["other"]}),
    (("fulfillment", "methods", 0), {"selected_destination_id": "two"}),
    (("fulfillment", "methods", 0), {"selected_option_id": "express"}),
    (("fulfillment", "methods", 0, "groups", 0), {"method_id": "pickup"}),
    (("fulfillment", "methods", 0, "groups", 0), {"line_item_ids": ["other"]}),
    (("fulfillment", "methods", 0, "groups", 0, "options", 0), {"selected": True}),
    (("fulfillment", "methods", 0, "groups", 0, "options", 0), {"id": "standard"}),
])
def test_unbound_checkout_evidence(path, value):
    doc = _cart()
    item = doc
    for key in path:
        item = item[key]
    item.update(value)
    assert _review(doc).refused


@pytest.mark.parametrize("bad", [
    {"selected": False}, {"estimated": True}, {"currency": "GBP"}, {"destination_id": "other"},
    {"method_id": "delivery"}, {"price": 500}, {"totals": _receipt(total=1)},
    {"totals": _receipt(subtotal=600, discount=-500, total=0)}, {"totals": []},
])
def test_changed_or_missing_rate_cannot_be_treated_as_free(bad):
    doc = _cart()
    _option(doc).update(bad)
    assert _review(doc).refused


def test_selected_zero_rate_is_bound_even_without_discount_codes(monkeypatch):
    doc = _cart()
    doc.pop("discounts")
    doc["totals"] = _receipt(subtotal=2500, fulfillment=0, tax=100, total=2600)
    doc["line_items"][0].pop("totals")
    _option(doc)["totals"] = _receipt(total=0)
    original = _review(doc)
    assert original.breakdown["shipping_minor"] == 0 and original.breakdown["shipping_discount_minor"] == 0
    _option(doc)["description"] = "Changed delivery promise"
    assert _review(doc).evidence != original.evidence
    _option(doc)["estimated"] = True
    assert _review(doc).refused
    doc["fulfillment"]["methods"][0].pop("groups")
    assert _review(doc) is None
    monkeypatch.delenv(ucp.FLAG)
    assert _review(_cart()) is None


def test_review_envelope_checks_duplicate_keys_in_structured_and_text_responses():
    import json
    from services.payment_orchestration.promotion_ucp import decode_review

    for body in ('{"ucp":{"status":"success"},"discounts":{},"discounts":{}}',
                 '{"ucp":{"status":"error"}}', '{"ucp":{"status":"success"},"total":NaN}'):
        for raw in ('{"result":{"structuredContent":' + body + '}}',
                    json.dumps({"result": {"content": [{"type": "text", "text": body}]}})):
            with pytest.raises(ValueError):
                decode_review(raw.encode())
    valid = {"ucp": {"status": "success"}, "totals": []}
    for obj in ({"structuredContent": valid}, {"content": [{"type": "text", "text": json.dumps(valid)}]}):
        assert decode_review(json.dumps({"result": obj}).encode())["result"]["structuredContent"] == valid
