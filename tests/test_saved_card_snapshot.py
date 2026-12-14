"""The saved-card review describes exactly one worker-quoted purchase."""

from dataclasses import asdict
from datetime import datetime, timezone
import json

import pytest

from db import a2a_rail_ledger as ledger
from services.payment_orchestration.saved_card_review import review_digest
from services.payment_orchestration.saved_card_snapshot import build_snapshot


def snapshot_args():
    owner = "a" * 64
    agent = "psa"
    rail_id = "ap_" + "b" * 24
    handle_key = "test-" * 8
    parent = dict(id="pp_" + "c" * 24, agent_id=agent, rail="a2a", rail_purchase_id=rail_id,
                  executor="rail_managed", agent_user_ref_hash=owner)
    rail = dict(
        id=rail_id, agent_id=agent, member_id="pvm_" + "d" * 24, agent_user_ref_hash=owner,
        state="quoting", merchant_domain="brand.example",
        checkout_url="https://brand.example/cart/1:2?click=private",
        currency="USD", product_key="sku-1", product_name="Tee", variant_title="S",
        our_price_minor=4500, quantity=2, quote_id="q_1", shipping_minor=500, tax_minor=100,
        quoted_total_minor=9600, buyer_email="buyer@example.test",
        shipping_address=dict(firstName="Ana", lastName="Brown", addressLine1="1 Main St",
                              city="Austin", region="TX", postalCode="78701", country="US",
                              phone="+1 555 010 7731"),
        payment_method_id="pm_1", card_options=ledger.card_options_text([
            dict(id="pm_1", network="VISA", last4="4242"),
            dict(id="pm_2", network="MASTERCARD", last4="4242")]),
        last_error_code="card_choice_required",
        buyer_action_expires_at=datetime.fromtimestamp(2000000900, tz=timezone.utc),
        ceiling_source=None, claimed_by=None, claimed_at=None, pending_write=None,
        pending_write_at=None, terminal_at=None, contact_purged_at=None, refusal_reason=None,
        payment_token_id=None, buyer_action_kind=None, buyer_action_url=None,
        order_id=None, merchant_order_id=None, merchant_order_status_url=None,
        final_total_minor=None, checkout_task_id=None, checkout_lookups=None,
        card_confirmed_at=None, card_new_requested_at=None, card_method_id=None,
        card_network=None, card_last4=None,
    )
    return dict(parent=parent, rail=rail, owner_hash=owner, handle_key=handle_key,
                card_handle=ledger.card_handle(rail_id, "pm_2", handle_key),
                secret=b"snapshot-test-" * 3, expires_at=2000000300)


def test_choice_is_the_opaque_handle_even_when_both_cards_have_the_same_digits():
    args = snapshot_args()
    row = args["rail"]
    before = dict(row)
    facts = build_snapshot(**args)
    assert facts.network == "Mastercard" and facts.last4 == "4242"
    assert facts.total_minor == 9600 and facts.price_source == "merchant_quote"
    assert facts.ship_to == "Ana Brown, 1 Main St, Austin, TX 78701, US"
    assert row == before
    encoded = json.dumps(asdict(facts))
    for field in ("buyer_email", "checkout_url", "member_id", "id", "payment_method_id", "agent_user_ref_hash"):
        assert row[field] not in encoded
    assert row["shipping_address"]["phone"] not in encoded
    assert "Ana" not in repr(facts)
    args["card_handle"] = ledger.card_handle(row["id"], "pm_1", args["handle_key"])
    other = build_snapshot(**args)
    assert other.network == "Visa" and other.card_handle != facts.card_handle


def test_reject_distinct_handles_with_the_same_visible_brand_and_digits():
    args = snapshot_args()
    args["rail"]["card_options"] = ledger.card_options_text([
        dict(id="pm_1", network="Mastercard", last4="4242"),
        dict(id="pm_2", network="MASTERCARD", last4="4242"),
    ])
    with pytest.raises(ValueError):
        build_snapshot(**args)


def test_owner_scoped_parent_projection():
    args = snapshot_args()
    expected = build_snapshot(**args)
    # agent_purchase_ledger.get_for_owner filters on identity but omits it from SELECT.
    del args["parent"]["agent_id"]
    del args["parent"]["agent_user_ref_hash"]
    assert build_snapshot(**args) == expected


@pytest.mark.parametrize("patch", [
    {"state": "awaiting_authorization"}, {"last_error_code": "money_result_seen"},
    {"last_error_code": None}, {"claimed_by": "worker"}, {"pending_write": "token"},
    {"payment_token_id": "token"}, {"card_confirmed_at": 1}, {"card_new_requested_at": 1},
    {"contact_purged_at": 1}, {"buyer_action_kind": "approval"}, {"order_id": "vic:123"},
    {"terminal_at": 1}, {"checkout_task_id": "checkout"}, {"member_id": None},
    {"payment_method_id": "missing"}, {"card_options": "[]"}, {"card_options": "broken"},
    {"card_options": ledger.card_options_text([dict(id="pm_1"), dict(id="pm_2", network="Amex", last4="4242")])},
    {"quote_id": None}, {"ceiling_source": "allowance_v1"}, {"ceiling_source": ""},
    {"quoted_total_minor": 9601}, {"shipping_minor": None}, {"tax_minor": None},
    {"shipping_minor": -1, "tax_minor": 601}, {"tax_minor": 100.0}, {"quantity": True},
    {"currency": "CAD"}, {"shipping_address": None}, {"buyer_email": None},
    {"buyer_action_expires_at": None}, {"buyer_action_expires_at": datetime(2040, 1, 1)},
    {"buyer_action_expires_at": datetime.fromtimestamp(2000000299, tz=timezone.utc)},
    {"checkout_url": "https://brand.example@other.example/cart/1:2"},
    {"checkout_url": "http://brand.example/cart/1:2"}, {"variant_title": None},
    {"product_name": "\u2800"}, {"product_key": None}, {"agent_id": "different"},
    {"agent_user_ref_hash": "b" * 64},
])
def test_ineligible_or_unpriced_wait_never_yields_facts(patch):
    args = snapshot_args()
    args["rail"].update(patch)
    with pytest.raises(ValueError, match="^saved card review unavailable$"):
        build_snapshot(**args)


@pytest.mark.parametrize("field", ["ceiling_source", "card_new_requested_at", "pending_write", "claimed_by"])
def test_incomplete_schema_cannot_prove_an_eligible_card_wait(field):
    args = snapshot_args()
    del args["rail"][field]
    with pytest.raises(ValueError):
        build_snapshot(**args)


@pytest.mark.parametrize("patch", [
    {"country": "CA"}, {"region": ""}, {"postalCode": ""}, {"firstName": "-"}, {"phone": ""},
])
def test_destination_must_be_reviewable_and_in_the_us(patch):
    args = snapshot_args()
    args["rail"]["shipping_address"].update(patch)
    with pytest.raises(ValueError):
        build_snapshot(**args)


@pytest.mark.parametrize("patch", [
    {"agent_id": "different"}, {"agent_user_ref_hash": "d" * 64},
    {"rail": "shop_pay"}, {"rail_purchase_id": "ap_" + "d" * 24}, {"executor": "ucp_complete"},
])
def test_parent_binding(patch):
    args = snapshot_args()
    args["parent"].update(patch)
    with pytest.raises(ValueError):
        build_snapshot(**args)


@pytest.mark.parametrize("patch", [
    {"handle_key": "rotated"}, {"card_handle": "4242"}, {"card_handle": "pm_2"},
    {"owner_hash": "d" * 64}, {"secret": b"short"}, {"expires_at": 2000000901},
])
def test_invalid_review_inputs(patch):
    args = snapshot_args()
    args.update(patch)
    with pytest.raises(ValueError):
        build_snapshot(**args)


@pytest.mark.parametrize("field,value", [
    ("buyer_email", "next@example.test"), ("member_id", "pvm_" + "e" * 24),
    ("phone", "+1 555 010 8888"), ("checkout_url", "https://brand.example/cart/2:2?click=private"),
    ("payment_method_id", "pm_2"), ("card_options", ledger.card_options_text([
        dict(id="pm_1", network="VISA", last4="0000"), dict(id="pm_2", network="MASTERCARD", last4="4242")])),
    ("buyer_action_expires_at", datetime.fromtimestamp(2000000800, tz=timezone.utc)),
])
def test_non_displayed_facts_are_bound_even_when_the_view_is_unchanged(field, value):
    args = snapshot_args()
    initial = build_snapshot(**args)
    row = args["rail"]
    if field == "phone":
        row["shipping_address"]["phone"] = value
    else:
        row[field] = value
    current = build_snapshot(**args)
    assert current.ship_to == initial.ship_to and current.card_handle == initial.card_handle
    assert review_digest(initial, secret=args["secret"]) != review_digest(current, secret=args["secret"])
