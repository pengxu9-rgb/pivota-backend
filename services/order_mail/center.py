"""Private, human-only projections. No provider calls or checkout writes."""
from __future__ import annotations

import re
from dataclasses import dataclass
from email import policy
from email.parser import BytesParser

from db.buyer_vault import buyer_audit_logs
from db.database import database
from .checkout import _marker
from .store import Blocked, DAY, check, digest, now, retire


@dataclass(frozen=True, repr=False)
class Owner:
    account: str
    email: str
    app: str
    owner: str


@dataclass(frozen=True, repr=False)
class Order:
    key: str
    merchant: str
    placed: str
    store_link: str | None


async def orders(vault, owner):
    # Email is an additional check. A current account, an existing pairwise buyer
    # link and both ledgers must all agree independently. No identity is minted.
    rows = await database.fetch_all("""
        SELECT r.id,r.merchant_domain,r.order_mail_choice,r.agenpaz_seller_id,
               r.currency,r.quantity,r.our_price_minor,r.product_key,r.checkout_url,
               r.merchant_order_status_url,r.created_at
          FROM a2a_rail_purchases r
          JOIN agent_purchases p ON p.rail='a2a' AND p.rail_purchase_id=r.id
            AND p.agent_id=r.agent_id AND p.agent_user_ref_hash=r.agent_user_ref_hash
          JOIN buyer_identity_links b ON b.agent_id=r.agent_id AND b.agent_user_ref_hash=r.agent_user_ref_hash
          JOIN shop_users u ON b.buyer_id=u.id
         WHERE u.id=:account AND u.email_normalized=:email AND u.is_guest IS FALSE
           AND u.primary_role='customer' AND r.agent_id=:app AND r.agent_user_ref_hash=:owner
           AND b.created_at<=r.created_at AND r.state='completed' AND r.order_mail_choice IS NOT NULL
         ORDER BY r.created_at DESC, r.id LIMIT 50
    """, {"account": owner.account, "email": owner.email, "app": owner.app, "owner": owner.owner})
    result = []
    for row in rows:
        key = digest("purchase", row["id"])
        try:
            grant, alias = await vault.route(key)
        except Blocked:
            continue
        if (grant.app != owner.app or grant.owner != owner.owner or grant.merchant != row["merchant_domain"]
                or grant.destination.lower() != owner.email or grant.purchase != row["id"]
                or grant.version != "notice-v1" or _marker(row, grant, alias) != row["order_mail_choice"]):
            continue
        # Never build a URL from an order number or copy an arbitrary email link.
        link = row["merchant_order_status_url"] or ""
        if not re.fullmatch(r"https://" + re.escape(grant.merchant) + r"/orders/[a-zA-Z0-9_-]{8,160}", link):
            link = None
        result.append(Order(key, grant.merchant, str(row["created_at"])[:16], link))
    return result


async def messages(order):
    rows = await database.fetch_all("""
        SELECT event_key,expires FROM order_mail_queue
        WHERE route_key=:key AND reply_key IS NOT NULL AND expires>:at
        ORDER BY expires DESC,event_key LIMIT 50
    """, {"key": order.key, "at": now()})
    return [(row["event_key"], row["expires"] - 30 * DAY) for row in rows]


def safe_fields(raw):
    """Strict preview of a narrow plain text template, never general MIME or HTML."""
    if len(raw) > 65536 or raw.lower().count(b"content-type") > 8:
        return ()
    try:
        msg = BytesParser(policy=policy.strict).parsebytes(raw)
        if ("In-Reply-To" in msg or "References" in msg or msg.is_multipart()
                or msg.get_content_type() != "text/plain" or msg.get_filename()
                or msg.get_content_disposition() not in (None, "inline")
                or any(len(msg.get_all(h, [])) > 1 for h in ("Content-Type", "Content-Transfer-Encoding",
                                                              "Content-Disposition", "Subject"))):
            return ()
        fields = {"Order number": r"#[0-9]{4,10}", "Tracking number": r"[A-Z]{2,5}[0-9]{6,18}",
                  "Shipment status": r"Label created|Dispatched|In transit|Delivered"}
        supported = {"Your order is confirmed": ("Order number",),
                     "Your shipment update": tuple(fields)}
        allowed = supported.get(str(msg["Subject"]), ())
        lines = msg.get_content().strip().splitlines()
        if msg.defects or not 1 <= len(lines) <= 8:
            return ()
        parsed = {}
        for line in lines:
            name, sep, value = line.partition(": ")
            if not sep or name not in allowed or name in parsed or not re.fullmatch(fields[name], value):
                return ()
            parsed[name] = value
        return tuple(parsed.items())
    except Exception:
        return ()


async def record(owner, order, action):
    # Mandatory audit; errors roll back a change and withhold private reads.
    await database.execute(buyer_audit_logs.insert().values(
        buyer_id=owner.account, agent_id=owner.app, action="order_mail_" + action,
        details={"route": order.key}))


async def inspect(vault, owner, order, action, event):
    """Only called after reloading orders for this same authenticated request."""
    grant, alias = await vault.route(order.key)
    check(grant.app == owner.app and grant.owner == owner.owner and grant.destination.lower() == owner.email)
    async with database.transaction():
        await record(owner, order, action)
        if action == "read":
            _, raw = await vault.recover(grant, event)
            return safe_fields(raw)
        if action in ("stop", "stop_and_request_deletion"):
            await retire(order.key)
            await database.execute("""
                UPDATE order_mail_queue SET state='recovery'
                WHERE route_key=:key AND state='queued'
            """, {"key": order.key})
        if action == "contact":
            return alias
        return None
