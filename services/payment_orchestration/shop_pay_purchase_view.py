"""The owner-facing view of a Shop Pay purchase (ADR-036): what `detail` holds in the unified purchase body.

Built from the owner-scoped row (db/shop_pay_rail_ledger.get_purchase_for_owner) by an ALLOWLIST of columns, like
services/payment_orchestration/a2a_purchase_view. Never in it: the buyer-linked token or its expiry, the store's
checkout id, the Pay tap's fingerprint and instrument label, the dispatch journal stamp, the claim. The rail keeps no
buyer email, phone or address, so there is none to leak.

  page_step                  a step the buyer takes on the AgenPaz page, with no URL for an agent (ADR-036 D1):
                             `wallet_sign_in` while the purchase waits for the Shop sign-in, `pay_confirm` while it
                             waits for the buyer's Pay tap (and the tap is not yet recorded); each only while its
                             deadline is ahead. purchase_view.unified_body turns it into `next_action` with no url;
                             the gateway puts the buyer's AgenPaz link in it, as for `card_choice`.
  hosted_url                 only `authenticate`: the store's escalation page while the complete waits on the buyer,
                             re-vetted at read time by the sender's own rule (https, the store, its www sibling, or
                             shop.app). It carries no deadline of ours: the store's page keeps its own.
  merchant_order_status_url  on a completed purchase, by the same rule.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, Mapping, Optional

import db.shop_pay_rail_ledger as ledger

#: The buyer's step on OUR page, by rail state.
_PAGE_STEP_FOR_STATE = {"awaiting_shop_login": "wallet_sign_in", "awaiting_pay": "pay_confirm"}

#: How soon an agent polling should ask again, by state. None once terminal.
_POLL_AFTER = {"opened": 5, "building_checkout": 5, "completing": 5, "awaiting_shop_login": 15, "awaiting_pay": 15}

_PUBLIC_COLUMNS = (
    "id", "state", "merchant_domain", "product_key", "product_name", "variant_title", "quantity", "market",
    "currency", "refusal_reason", "last_error_code", "consent_version", "created_at", "updated_at", "terminal_at",
)


def _aware(value: Any) -> Optional[datetime]:
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _vetted(url: Any, merchant_domain: str) -> Optional[str]:
    # The sender's own rule, read at the same place it was applied on the write (one rule, two reads).
    from services.payment_orchestration.shop_pay_complete import _buyer_step_url

    return _buyer_step_url(url if isinstance(url, str) else None, merchant_domain)


def build_view(row: Mapping[str, Any], *, now: Optional[datetime] = None) -> Dict[str, Any]:
    """The `detail` body for one owner-scoped row. Pure but for the import above."""
    now = now or datetime.now(timezone.utc)
    view: Dict[str, Any] = {key: row.get(key) for key in _PUBLIC_COLUMNS}
    state = str(row.get("state") or "")
    domain = str(row.get("merchant_domain") or "")
    view["totals"] = {
        "currency": row.get("currency"),
        "our_price_minor": row.get("our_price_minor"),
        # The store's own total for the checkout it built (nothing charged yet), and what the buyer tapped Pay for.
        "quoted_total_minor": row.get("store_total_minor"),
        "shipping_minor": row.get("store_shipping_minor"),
        "tax_minor": row.get("store_tax_minor"),
        "final_total_minor": row.get("pay_total_minor") if state == "completed" else None,
    }
    expires = _aware(row.get("buyer_action_expires_at"))
    ahead = expires is not None and expires > now
    step = _PAGE_STEP_FOR_STATE.get(state)
    if (step is not None and row.get("buyer_action_kind") == step and ahead
            and not (step == "pay_confirm" and row.get("pay_confirmed_at") is not None)):
        view["page_step"] = {"kind": step, "expires_at": row.get("buyer_action_expires_at")}
    if state == "completing" and row.get("buyer_action_kind") == "authenticate":
        # No deadline of ours: the store's page keeps its own (the row's expiry is the Pay step's, not this page's).
        url = _vetted(row.get("buyer_action_url"), domain)
        if url is not None:
            view["hosted_url"] = url
    if state == "completed" and row.get("merchant_order_id"):
        view["order_reference"] = row["merchant_order_id"]
        order_url = _vetted(row.get("merchant_order_status_url"), domain)
        if order_url is not None:
            view["merchant_order_status_url"] = order_url
    view["poll_after_seconds"] = None if state in ledger.TERMINAL_STATES else _POLL_AFTER.get(state, 10)
    return view


async def owner_view(*, purchase_id: str, agent_id: str, agent_user_ref_hash: str) -> Optional[Dict[str, Any]]:
    """None when the purchase is not this owner's or does not exist (the same answer), or while the rail's table is
    not built (SHOP_PAY_RAIL_SCHEMA off: no such purchase can exist). No consent gate here: the rail has no hosted
    page an agent could open before a consent (its steps are on our page, where the page asks)."""
    if not ledger.shop_pay_rail_schema_enabled():
        return None
    row = await ledger.get_purchase_for_owner(purchase_id, agent_id, agent_user_ref_hash)
    if row is None:
        return None
    return build_view(row)
