"""Read-only operator report for US A2A attempts. See docs/PURCHASE_ITEM_EVIDENCE.md."""
import argparse
import asyncio
import json
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

from db.database import database
from services import test_traffic
from services.agent_activity_report import test_purchase_ids
from services.purchase_item_evidence import enabled_for
from services.reap_cart_link import cart_link_click_id, cart_link_line, validate_cart_link

# Bound the cohort before joining. One snapshot. Preserve missing and duplicate
# receipts so the reader cannot mistake a missing join for a failed payment.
_REPORT_SQL = """
WITH attempts AS (
    SELECT r.id, r.agent_id, r.state, r.merchant_domain, r.checkout_url, r.product_key,
           r.quantity, r.currency, r.our_price_minor, r.quoted_total_minor, r.final_total_minor,
           r.merchant_order_id, r.pending_write, r.last_error_code,
           (SELECT p.id FROM agent_purchases p
            WHERE p.rail = 'a2a' AND p.rail_purchase_id = r.id AND p.agent_id = r.agent_id) AS parent_id
    FROM a2a_rail_purchases r
    WHERE r.agent_id = :agent AND r.created_at >= :since AND r.created_at < :until
    ORDER BY r.created_at DESC, r.id
    LIMIT 501
)
SELECT a.*, c.click_id, c.merchant_id, c.context, c.dest_domain, m.is_test,
       e.agent_id AS edge_agent, e.merchant_id AS edge_seller, e.state AS edge_state,
       e.source AS edge_source, e.surface AS edge_surface, e.currency AS edge_currency,
       e.gross_attributed_gmv_cents AS gross, e.metadata AS evidence,
       e.refund_count, e.refunded_amount
FROM attempts a
LEFT JOIN surface_click_events c ON c.agent_id = a.agent_id AND c.destination_url = a.checkout_url
  AND c.surface = 'a2a_cart_link' AND c.issued_at IS NOT NULL
LEFT JOIN merchant_onboarding m ON m.merchant_id = c.merchant_id
LEFT JOIN commerce_attribution_edges e ON e.click_id = c.click_id
LIMIT 1001
"""


def _mapping(obj):
    if isinstance(obj, str):
        try:
            obj = json.loads(obj)
        except (ValueError, RecursionError):
            return {}
    return obj if isinstance(obj, dict) else {}


def _digits(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[1-9][0-9]{0,18}", value))


def _match(row, context, meta):
    shop = meta.get("converting_shop_domain")
    seller = row["merchant_id"]
    if (not isinstance(shop, str) or not enabled_for(seller, shop)
            or row["edge_agent"] != row["agent_id"] or row["edge_seller"] != seller
            or row["edge_surface"] != "a2a_cart_link" or row["edge_source"] != "external_redirect"
            or row["edge_state"] != "converted" or row["edge_currency"] != "USD"
            or row["refund_count"] != 0 or row["refunded_amount"] != 0
            or meta.get("seller_mismatch") or meta.get("seller_domain_unverified")
            or meta.get("click_matched") is not True or meta.get("click_id") != row["click_id"]
            or context.get("seller_ref") != seller or context.get("rail") != "a2a"
            or context.get("item_source") != "cart_link" or not row["product_key"]
            or context.get("product_key") != row["product_key"]):
        return None
    item = _mapping(meta.get("shopify_paid_item_v1"))
    number = item.get("order_number")
    if (item.get("source") not in ("webhook", "poller") or not _digits(number)
            or row["merchant_order_id"] not in (number, "#" + number)
            or not _digits(item.get("product_id")) or not _digits(item.get("variant_id"))):
        return None
    # A cold Shopify selection carries a native product ID as well as the variant in the cart.
    key = row["product_key"]
    if isinstance(key, str) and key.startswith("shopify_live:v1:") and key.split(":")[-1] != item["product_id"]:
        return None
    url = row["checkout_url"]
    if (not row["click_id"] or row["dest_domain"] != row["merchant_domain"]
            or cart_link_click_id(url) != row["click_id"]
            or validate_cart_link(url, click_id=row["click_id"], shop_domain=row["merchant_domain"],
                                  market="US") != url
            or cart_link_line(url) != (item["variant_id"], row["quantity"])):
        return None
    total = row["final_total_minor"]
    # `operator_confirmed_paid`: a held order a person completed on the store's confirmation (a2a_rail_operator finish-paid).
    if (row["currency"] != "USD" or row["pending_write"] or row["last_error_code"] not in (None, "", "operator_confirmed_paid")
            or any(type(item.get(k)) is not int or item[k] <= 0
                   for k in ("quantity", "unit_minor", "total_minor"))
            or item["quantity"] != row["quantity"] or item["unit_minor"] != row["our_price_minor"]
            or item["total_minor"] != total or total != row["gross"]
            or not row["quoted_total_minor"] or total > row["quoted_total_minor"]):
        return None
    return seller, item["product_id"], item["variant_id"]


def summarize(rows):
    if len(rows) > 1000:
        raise ValueError("too many joined rows, shorten the interval")
    attempts = defaultdict(list)
    for row in rows:
        attempts[row["id"]].append(row)
    if len(attempts) > 500:
        raise ValueError("too many attempts, shorten the interval")
    counts, items = Counter(), defaultdict(Counter)
    excluded = test_purchase_ids()
    clicks = Counter(r["click_id"] for r in rows)
    for group in attempts.values():
        row = group[0]
        context, meta = _mapping(row["context"]), _mapping(row["evidence"])
        if (row["id"] in excluded or row["parent_id"] in excluded
                or test_traffic.is_test_traffic(merchant_ids=[r["merchant_id"] for r in group])
                or any(r["is_test"] or test_traffic.is_stamped_test(r["context"])
                       or test_traffic.is_stamped_test(r["evidence"]) for r in group)):
            counts["test_excluded"] += 1
            continue
        counts["attempts"] += 1
        if row["state"] != "completed":
            counts["not_completed"] += 1
            continue
        counts["provider_completed"] += 1
        if (not row["parent_id"] or row["is_test"] is None or len(group) != 1
                or clicks[row["click_id"]] != 1):
            counts["missing_or_ambiguous"] += 1
            continue
        key = _match(row, context, meta)
        if not key:
            counts["no_matching_receipt"] += 1
            continue
        counts["receipt_matched"] += 1
        items[key].update(orders=1, units=row["quantity"], gross_paid_minor=row["final_total_minor"])
    return {"counts": dict(counts), "items": [
        dict(seller=s, product_id=p, variant_id=v, currency="USD", **aggregate)
        for (s, p, v), aggregate in sorted(items.items())
    ]}


async def report(db, agent, since, until):
    if (not agent.strip() or since.tzinfo is None or until.tzinfo is None
            or not timedelta() < until - since <= timedelta(days=7)):
        raise ValueError("one agent and an interval of at most seven days required")
    # One read-only transaction: BEGIN READ ONLY on Postgres, so the report cannot write even on a
    # read-write connection. The SQLite backend takes no transaction options, so there it is a plain BEGIN.
    async with db.transaction(readonly=True):
        rows = await db.fetch_all(_REPORT_SQL, {
            "agent": agent, "since": since.astimezone(timezone.utc), "until": until.astimezone(timezone.utc),
        })
    result = summarize(rows)
    return dict(since=since.isoformat(), until=until.isoformat(), **result)


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent", required=True)
    for name in ("since", "until"):
        parser.add_argument("--" + name, required=True, type=datetime.fromisoformat)
    args = parser.parse_args()
    await database.connect()
    try:
        print(json.dumps(await report(database, args.agent, args.since, args.until), sort_keys=True))
    finally:
        await database.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
