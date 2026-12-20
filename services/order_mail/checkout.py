"""Internal guest pilot. A purchase marker selects the route even when gates change.

Only the authenticated operator can record an existing, independently verified pilot
decision. Neither a checkout request nor an agent can choose or redirect a mailbox.
"""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass

from db.database import database
from db import a2a_rail_ledger as ledger
from services.payment_orchestration.guest_cart import SHOP_PREFIX

from .store import Grant, Vault, check, digest, now, require_ready

DISCLOSURE = (
    "Use a private Pivota address for this guest order? Pivota will store the store's "
    "messages securely and send notices from Pivota to your verified email. Original "
    "emails and links are not forwarded. Contact pilot support for originals, returns "
    "or lookup. You can choose direct store emails instead."
)


@dataclass(frozen=True, repr=False)
class Enrollment:
    purchase: str
    app: str
    owner: str
    merchant: str
    verified_destination: str
    verified_record: str
    consent_record: str
    consent_at: int
    choice: str


def _policy(row):
    check(os.getenv("ORDER_MAIL_CHECKOUT_ENABLED") == "1")
    policy = json.loads(os.environ["ORDER_MAIL_PILOT_POLICY"])
    check(policy["flow"] == "tested_shopify_guest_one_time" and policy["final_contact_checked"] is True)
    check(row.get("agent_id") == policy["app"] and row.get("agent_user_ref_hash") in policy["owners"]
          and type(policy["owners"]) is list)
    check(row.get("merchant_domain") == policy["merchant"] and row.get("agenpaz_seller_id")
          and row.get("agenpaz_seller_id") == policy["seller"])
    check(row.get("product_key") == policy["product"] and policy["product"].startswith(SHOP_PREFIX))
    check(not row.get("payment_mode") and not row.get("contact_purged_at") and row.get("buyer_email"))
    check(row.get("currency") == policy["currency"] and row.get("quantity") == 1)
    return policy


def _marker(row, grant, alias):
    return digest("notice-v1", asdict(grant), alias, row["product_key"], row["checkout_url"],
                  row["agenpaz_seller_id"], row["currency"], row["quantity"], row["our_price_minor"])


async def enroll(request: Enrollment):
    """One transaction for allocation and the sticky choice. No payment or contact edits."""
    check(os.getenv("ORDER_MAIL_ENROLL_ENABLED") == "1" and request.choice == "notice-v1")
    vault = Vault.configured()
    await require_ready(vault)
    async with database.transaction():
        # Compare-and-set before a worker can claim the purchase. A losing attempt
        # cannot leave a route for a purchase already heading down the direct path.
        row = await database.fetch_one("""
            UPDATE a2a_rail_purchases SET order_mail_choice=order_mail_choice
            WHERE id=:pid AND agent_id=:app AND agent_user_ref_hash=:owner
              AND state IN ('opened','needs_payment_method') AND claimed_by IS NULL
              AND pending_write IS NULL AND payment_token_id IS NULL AND order_id IS NULL
              AND checkout_task_id IS NULL AND terminal_at IS NULL RETURNING *
        """, {"pid": request.purchase, "app": request.app, "owner": request.owner})
        check(row, "mail_choice_closed")
        row = dict(row)
        policy = _policy(row)
        check(row["merchant_domain"] == request.merchant and row["buyer_email"] == request.verified_destination)
        created = ledger._decode_dt(row["created_at"])
        check(created and int(created.timestamp()) <= request.consent_at <= now())
        grant = Grant(request.purchase, request.app, request.owner, request.merchant, request.verified_destination,
                      policy["sender"], policy["support"], request.consent_record,
                      request.verified_record, request.consent_at)
        alias = await vault.allocate(grant)
        choice = _marker(row, grant, alias)
        check(row["order_mail_choice"] in (None, choice), "mail_conflict")
        await database.execute("""
            UPDATE a2a_rail_purchases SET order_mail_choice=:choice WHERE id=:pid
        """, {"choice": choice, "pid": request.purchase})


async def resolve(row):
    """A marked order must never silently fall back to the buyer's real email."""
    policy = _policy(row)
    vault = Vault.configured()
    await require_ready(vault)
    grant, alias = await vault.route(digest("purchase", row["id"]))
    check(grant.version == "notice-v1" and grant.destination == row["buyer_email"]
          and grant.app == row["agent_id"] and grant.owner == row["agent_user_ref_hash"]
          and grant.merchant == row["merchant_domain"] and grant.sender == policy["sender"]
          and grant.support == policy["support"] and grant.purchase == row["id"])
    check(row["order_mail_choice"] == _marker(row, grant, alias))
    return alias


async def matches(row, setup, expected):
    """Extra check only. Never accept an unverified card based on the email field."""
    try:
        cards = [c for c in setup.cards if c.component == "checkout.confirm"]
        if len(cards) != 1 or not expected or await resolve(row) != expected:
            return False
        data = cards[0].data
        return (data.get("shipping", {}).get("email") == expected
                and not any(data.get(key) for key in ("login_required", "subscription", "loyalty", "wallet"))
                and data.get("guest_checkout", True) is True)
    except Exception:
        return False
