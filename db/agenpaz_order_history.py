"""Read-only A2A receipts for one agent and buyer. No parent healing or rail calls."""

from __future__ import annotations

import re
import unicodedata
from datetime import datetime, timezone

from db.a2a_rail_ledger import _CURRENCY_RE, _DOMAIN_RE
from db.database import database
from db.reap_agentic_ledger import _decode_dt

_ORDER_ID = re.compile(r"pp_[0-9a-f]{24}")


class InvalidHistoryQuery(ValueError):
    """Also used for an absent, ineligible or foreign pagination cursor."""


def page_params(query):
    """Parse only after access checks. No implicit conversions or ownership overrides."""
    if set(query) - {"limit", "before"} or any(len(query.getlist(k)) != 1 for k in query):
        raise InvalidHistoryQuery
    limit = query.get("limit", "5")
    before = query.get("before")
    if not re.fullmatch(r"[1-9]|10", limit) or (before is not None and not _ORDER_ID.fullmatch(before)):
        raise InvalidHistoryQuery
    return int(limit), before


# Both halves of ownership are checked on BOTH tables. Keep the first CTE
# narrow. The cursor row itself is returned first to distinguish an invalid
# cursor from a valid last page without a second query or a second snapshot.
# A missing parent is a temporary inconsistency, not evidence of no orders.
_RECENT = """
    WITH placed AS (
        SELECT p.id AS order_id, a.id AS child_id, a.terminal_at
          FROM a2a_rail_purchases a
          LEFT JOIN agent_purchases p
            ON p.rail = 'a2a' AND p.rail_purchase_id = a.id
           AND p.agent_id = :agent AND p.agent_user_ref_hash = :owner
         WHERE a.agent_id = :agent AND a.agent_user_ref_hash = :owner
           AND a.state = 'completed' AND a.pending_write IS NULL
    ), page AS (
        SELECT order_id, child_id, terminal_at
          FROM placed
         WHERE order_id IS NULL OR terminal_at IS NULL OR CAST(:before AS TEXT) IS NULL
            OR (terminal_at, order_id) <= (
                SELECT terminal_at, order_id FROM placed WHERE order_id = :before
            )
         ORDER BY (order_id IS NULL OR terminal_at IS NULL) DESC, terminal_at DESC, order_id DESC
         LIMIT :take
    )
    SELECT page.order_id, page.terminal_at, a.merchant_domain,
           substr(a.product_name, 1, 161) AS product_name, substr(a.variant_title, 1, 161) AS variant_title,
           a.quantity, a.currency, a.final_total_minor
      FROM page JOIN a2a_rail_purchases a ON a.id = page.child_id
     ORDER BY (page.order_id IS NULL OR page.terminal_at IS NULL) DESC, page.terminal_at DESC, page.order_id DESC
"""


def _label(raw):
    """Optional merchant text is data only. Omit links, identifiers and sensitive-looking values."""
    if not isinstance(raw, str) or len(raw) > 160:
        return None
    text = unicodedata.normalize("NFKC", raw)
    if (not text.isprintable() or len(text) > 160 or
            re.search(r"[@<>:/\\=?]|[\w-]+\.[a-z]{2,}|(?:\d[ .-]*){10}|[a-z0-9_-]{24,}", text, re.I)):
        return None
    return text.strip() or None


def _receipt(row):
    at = _decode_dt(row["terminal_at"])
    # A completed VIC order can cost zero. Preserve it exactly through JSON.
    total = row["final_total_minor"]
    if (not isinstance(at, datetime) or not _ORDER_ID.fullmatch(row["order_id"])
            or not _DOMAIN_RE.fullmatch(row["merchant_domain"]) or not _CURRENCY_RE.fullmatch(row["currency"])
            or type(row["quantity"]) is not int or not 1 <= row["quantity"] <= 99
            or type(total) is not int or not 0 <= total < 2**53):
        raise ValueError("Invalid receipt")
    return {
        "order_id": row["order_id"],
        "status": "completed",
        "merchant_domain": row["merchant_domain"],
        "product_name": _label(row["product_name"]),
        "variant_title": _label(row["variant_title"]),
        "quantity": row["quantity"],
        "currency": row["currency"],
        "final_total_minor": total,
        "placed_at": at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
    }


async def recent_orders(*, agent: str, owner: str, limit: int, before: str | None) -> dict:
    rows = await database.fetch_all(
        _RECENT, {"agent": agent, "owner": owner, "before": before, "take": limit + 1 + int(before is not None)}
    )
    if rows and (rows[0]["order_id"] is None or rows[0]["terminal_at"] is None):
        raise ValueError("Incomplete purchase history")
    if before is not None:
        if not rows or rows[0]["order_id"] != before:
            raise InvalidHistoryQuery
        rows = rows[1:]
    orders = [_receipt(row) for row in rows[:limit]]
    return {"orders": orders, "next_before": orders[-1]["order_id"] if len(rows) > limit else None}
