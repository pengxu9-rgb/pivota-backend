"""Close US offer observations from signed Shopify item projections, never from client events.

Run as python -m jobs.offer_receipts --agent ... --since ... --until ...
Only reads evidence and appends facts. No calls to a merchant or payment partner.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

from db.database import IS_POSTGRES, database
from services import offer_payments, offer_trace, test_traffic
from services.agent_activity_report import test_purchase_ids
from services.reap_cart_link import cart_link_click_id, cart_link_line, validate_cart_link

# Reconciliation needs the unique, authenticated child and its parent. Never join on a click alone.
# Keep missing evidence in the population, and reject ambiguous duplicate clicks or edges.
_SQL = """
WITH cohort AS (
 SELECT b.rail_purchase_id AS id,b.agent_id,b.merchant_domain,b.product_key,b.quantity,b.variant_id,
        b.unit_minor,r.checkout_url,r.merchant_order_id,r.final_total_minor,p.id AS parent_id,
        d.submission_key,d.occurred_at AS dispatched_at
 FROM offer_checkout_bindings b
 JOIN offer_intents i ON i.channel=b.channel AND i.agent_id=b.agent_id AND i.owner_hash=b.owner_hash
     AND i.request_id=b.request_id AND i.is_test=FALSE
 JOIN a2a_rail_purchases r ON r.id=b.rail_purchase_id AND r.agent_id=b.agent_id
     AND r.agent_user_ref_hash=b.owner_hash AND r.product_key=b.product_key
     AND r.merchant_domain=b.merchant_domain AND r.quantity=b.quantity
     AND r.currency=b.currency AND r.our_price_minor=b.unit_minor
 JOIN agent_purchases p ON p.rail=b.rail AND p.rail_purchase_id=r.id
     AND p.agent_id=b.agent_id AND p.agent_user_ref_hash=b.owner_hash
 JOIN offer_payment_facts d ON d.rail=b.rail AND d.rail_purchase_id=r.id AND d.fact='dispatched'
 WHERE b.agent_id=:agent AND b.channel='agent' AND b.rail='a2a' AND b.market='US' AND b.currency='USD'
     AND b.created_at>=:since AND b.created_at<:until AND r.state='completed'
     AND r.pending_write IS NULL AND COALESCE(r.last_error_code,'operator_confirmed_paid')='operator_confirmed_paid'
     AND r.final_total_minor>0 AND r.final_total_minor<=r.quoted_total_minor
 ORDER BY b.created_at,r.id LIMIT 501
)
SELECT a.*,c.click_id,c.context,c.merchant_id,m.is_test,e.metadata AS evidence,
       e.external_order_id,e.converted_at,e.gross_attributed_gmv_cents AS gross,
       e.refund_count,e.refunded_amount,e.refund_amount_cents,e.dispute_amount_cents,e.state AS edge_state
FROM cohort a
LEFT JOIN surface_click_events c ON c.destination_url=a.checkout_url AND c.agent_id=a.agent_id
    AND c.surface='a2a_cart_link' AND c.issued_at IS NOT NULL AND c.dest_domain=a.merchant_domain
LEFT JOIN merchant_onboarding m ON m.merchant_id=c.merchant_id
LEFT JOIN commerce_attribution_edges e ON e.click_id=c.click_id AND e.agent_id=a.agent_id
    AND e.merchant_id=c.merchant_id AND e.source='external_redirect' AND e.surface='a2a_cart_link'
    AND e.currency='USD'
LIMIT 1001
"""


def _object(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            return {}
    return value if isinstance(value, dict) else {}


def _moment(value):
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if not IS_POSTGRES and isinstance(value, datetime) and not value.tzinfo:
        # The SQLite adapter strips the UTC suffix from bound timestamps.
        return value.replace(tzinfo=timezone.utc)
    return value if isinstance(value, datetime) and value.tzinfo else None


def _native_id(value):
    return isinstance(value, str) and re.fullmatch("[1-9][0-9]{0,18}", value)


def _proof(row, enabled_for):
    """Return a canonical paid order and whether its line also matches the selected offer."""
    meta, context = _object(row["evidence"]), _object(row["context"])
    seller, shop = row["merchant_id"], meta.get("converting_shop_domain")
    item = _object(meta.get("shopify_paid_item_v1"))
    number, url, click = item.get("order_number"), row["checkout_url"], row["click_id"]
    if (row["is_test"] not in (0, False) or not enabled_for(seller, shop)
            or test_traffic.is_test_traffic(merchant_ids=[seller])
            or test_traffic.is_stamped_test(meta) or test_traffic.is_stamped_test(context)
            or meta.get("seller_mismatch") or meta.get("seller_domain_unverified")
            or meta.get("click_matched") is not True or not click or meta.get("click_id") != click
            or context.get("seller_ref") != seller or context.get("rail") != "a2a"
            or context.get("item_source") != "cart_link" or not row["product_key"]
            or context.get("product_key") != row["product_key"]
            or cart_link_click_id(url) != click or cart_link_line(url) != (row["variant_id"], row["quantity"])
            or validate_cart_link(url, click_id=click, shop_domain=row["merchant_domain"], market="US") != url
            or row["edge_state"] != "converted"
            or item.get("source") not in ("webhook", "poller") or not _native_id(row["external_order_id"])
            or not _native_id(number) or row["merchant_order_id"] not in (number, "#" + number)
            or not _native_id(item.get("variant_id")) or not _native_id(item.get("product_id"))
            or any(type(item.get(k)) is not int or item[k] <= 0 for k in ("quantity", "unit_minor", "total_minor"))
            or item["total_minor"] != row["gross"] or row["gross"] != row["final_total_minor"]):
        return None
    paid_at, dispatched_at = _moment(row["converted_at"]), _moment(row["dispatched_at"])
    # Shopify order times can be truncated to seconds. Never age a matched payment before submission.
    if (not paid_at or not dispatched_at or paid_at < dispatched_at.replace(microsecond=0)
            or paid_at > datetime.now(timezone.utc)):
        return None
    key = row["product_key"]
    matched = (item["variant_id"] == row["variant_id"] and item["quantity"] == row["quantity"]
               and item["unit_minor"] == row["unit_minor"]
               and (not key.startswith("shopify_live:v1:") or key.split(":")[-1] == item["product_id"]))
    canonical = f"shopify/{shop.lower()}/{row['external_order_id']}"
    return hashlib.sha256(canonical.encode()).hexdigest(), max(paid_at, dispatched_at), matched


def _refund_snapshot(row):
    try:
        adjusted, disputed = row["refund_amount_cents"], row["dispute_amount_cents"]
        major = Decimal(str(row["refunded_amount"]))
        if (type(adjusted) is not int or type(disputed) is not int or not major.is_finite()
                or major * 100 != adjusted or not 0 <= adjusted - disputed <= row["gross"]
                or disputed < 0 or type(row["refund_count"]) is not int
                or row["refund_count"] < 0 or bool(row["refund_count"]) != bool(adjusted)):
            return None
    except InvalidOperation:
        return None
    return adjusted - disputed


async def _apply(db, row, proof):
    key, paid_at, matched = proof
    purchase, total = row["id"], row["final_total_minor"]
    async with db.transaction():
        await offer_payments._insert(db, "a2a", purchase, "paid", paid_at, total, "USD", key)
        # An insert can lose either unique constraint. Accept only an identical replay.
        owner = await db.fetch_one("""
            SELECT receipt_key, amount_minor, currency FROM offer_payment_facts
            WHERE rail='a2a' AND rail_purchase_id=:pid AND submission_key=:submission AND fact='paid'
        """, {"pid": purchase, "submission": row["submission_key"]})
        if (not owner or owner["receipt_key"] != key or owner["amount_minor"] != total
                or owner["currency"] != "USD"):
            await offer_payments._insert(db, "a2a", purchase, "conflict", paid_at)
            return "conflict"
        if matched:
            await offer_payments._insert(db, "a2a", purchase, "receipt_matched", paid_at, total, "USD", key)
            refunded = _refund_snapshot(row)
            if refunded is None or row["dispute_amount_cents"]:
                await offer_payments._insert(db, "a2a", purchase, "adjustment_conflict", datetime.now(timezone.utc))
            if refunded:
                # Cumulative snapshots, never deltas. Report MAX per receipt and exclude disputes.
                await db.execute("""
                    INSERT INTO offer_payment_adjustments (rail,rail_purchase_id,receipt_key,refunded_minor)
                    VALUES ('a2a',:pid,:key,:minor) ON CONFLICT DO NOTHING
                """, {"pid": purchase, "key": key, "minor": refunded})
            if refunded is None:
                return "invalid_adjustment"
            return "dispute_held" if row["dispute_amount_cents"] else "receipt_matched"
        return "paid_line_mismatch"


async def reconcile_receipts(agent_id: str, since: datetime, until: datetime, *, db=database):
    if not offer_trace.enabled():
        return {"skipped": "disabled"}
    if not agent_id.strip() or not since.tzinfo or not until.tzinfo or not timedelta() < until - since <= timedelta(days=7):
        raise ValueError("one scoped agent and a timezone-aware window up to seven days required")
    try:
        from services.purchase_item_evidence import enabled_for
    except ModuleNotFoundError as exc:
        if exc.name != "services.purchase_item_evidence":
            raise
        return {"skipped": "receipt_projection_unavailable"}
    rows = await db.fetch_all(_SQL, {"agent": agent_id, "since": since.astimezone(timezone.utc),
                                    "until": until.astimezone(timezone.utc)})
    ids, clicks = Counter(r["id"] for r in rows), Counter(r["click_id"] for r in rows)
    if len(rows) > 1000 or len(ids) > 500:
        raise ValueError("shorten the reconciliation window")
    excluded = test_purchase_ids()
    counts = Counter()
    for r in rows:
        if (ids[r["id"]] != 1 or not r["click_id"] or clicks[r["click_id"]] != 1
                or r["id"] in excluded or r["parent_id"] in excluded
                or r["submission_key"] != offer_payments.submission_key("a2a", r["id"])):
            counts["ineligible_rows"] += 1
            continue
        proof = _proof(r, enabled_for)
        counts[await _apply(db, r, proof) if proof else "unverified"] += 1
    return dict(counts)


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent", required=True)
    for flag in ("--since", "--until"):
        parser.add_argument(flag, type=datetime.fromisoformat, required=True)
    args = parser.parse_args()
    await database.connect()
    try:
        print(json.dumps(await reconcile_receipts(args.agent, args.since, args.until), sort_keys=True))
    finally:
        await database.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
