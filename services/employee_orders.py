"""Every order, on every rail, in one list for staff: the employee portal's Orders page.

Plan: reports/employee_portal_phase3_plan_2026_12_10.md (rev 2, Peng's four decisions taken). Read-only,
behind the staff route's own flag (routes/employee_orders.py). Postgres only; on another dialect every source
answers `unavailable` (prod and staging are Postgres).

THE SOURCES, one reader each, merged newest first:

  a2a             `a2a_rail_purchases`: a card-network token through the A2A provider. Its rail is VIC or
                  Agent Pay by the paying card's network (services/agent_activity_report.card_network_bucket,
                  the same guard), else `a2a_other` / `a2a_not_recorded`.
  reap            `reap_agentic_purchases`, the Reap rail.
  ucp             UCP hand-offs to a store that is its own order of record (surface_click_events,
                  `context.kind = 'ucp_storefront_handoff'`). Every hand-off is a row (decision 2): "handed to
                  store" until the store reports a sale, by the hand-off module's own later-state rule
                  (agent_activity_report.handoff_status).
  integrated_psp  the legacy `orders` table (decision 1): marked legacy, read-only, no customer fields.

THE RULES ARE REUSED, NOT COPIED: the A2A held rule, the card-network split, the hand-off status, the
test-purchase id list, the currency code and the edge-cents conversion all come from
services/agent_activity_report. The Reap held predicate is SQL, so it is written out again here, and
tests/test_employee_orders.py holds the text equal to the report's.

WHO CLOSED IT (decision 4). A person's close is named only where an append-only audit row exists
(`a2a_rail_manual_resolution_audit` for declined A2A closes, `reap_checkout_manual_resolution_audit` for
Reap). A completed A2A row a person finished carries `last_error_code = operator_confirmed_paid`, and answers `person`,
`audited: false`, no operator: a hand close has no record at all (gap F1), and the record of `finish-paid` is in
`a2a_rail_held_order_finish_audit` (migration 340), which this module does not read: a deploy must not need a hand-applied
table that may not be there yet.

NO BUYER DATA, BY ALLOWLIST. Every statement names its columns, and tests/test_employee_orders.py pins the
exact set each one reads (READ_COLUMNS there) and the exact keys each answer carries (ROW_KEYS, FACT_KEYS,
STEP_KEYS here): a new column or key fails until a person adds it in the test, where it is seen. No statement
reads a JSON column whole; only named keys of it (pinned too). Two payment ids are COMPARED in SQL and never
returned: `card_method_id = payment_method_id` on an A2A row answers only 0/1 (is the recorded card network the
paying card's, the report's guard).

HELD ORDERS are read across ALL time, not the page's window: a row held 35 days ago is still a person's job.
Their own statements (_A2A_HELD_SQL, _REAP_HELD_SQL) name the OPEN states positively, so the ledgers'
(state, next_poll_at) index serves them. They read the newest HELD_CAP OPEN rows per rail (held is a rule on an
open row, applied in Python for A2A), and `held_sources[rail]` says, per rail, whether that read worked and
whether there were more open rows than it read. A held read that fails never marks the rail's orders
unavailable, and never hides the rail's windowed rows.

TEXT IN. A search, a cursor id or an order id with a NUL, a control character or a lone surrogate is refused
(ValueError, the route's 400) before any read: Postgres refuses NUL in text, which would otherwise read as
every source being unavailable.

PAGING. Rows sort by (created_at, source rank, id) descending; the cursor is the last row's key. Each source
reads the rows after the cursor (its own LIMIT), the merge keeps the first `limit`, and `next_cursor` is set
while any source may have more. A status filter that only Python can apply (a hand-off's later state) may
leave a page short of `limit`; "Load more" still continues from the right place.
"""

from __future__ import annotations

import base64
import json
import logging
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from services import agent_activity_report as report

logger = logging.getLogger(__name__)

DEFAULT_LIMIT = 50
MAX_LIMIT = 100
#: Open rail rows read per rail for the "held first" block (all time); more is answered `held_truncated`.
HELD_CAP = 200
MAX_QUERY_LENGTH = 100
MAX_ID_LENGTH = 128

SOURCES = ("a2a", "reap", "ucp", "integrated_psp")
#: Tie-break between rows created in the same microsecond: higher first.
_RANK = {"integrated_psp": 0, "ucp": 1, "reap": 2, "a2a": 3}

RAIL_FILTERS = ("all", "vic", "agent_pay", "ucp", "reap", "integrated_psp")
STATUS_FILTERS = ("any", "paid", "held", "handed_to_store", "refunded")

SOURCE_LABELS = {
    "a2a": "Card-network token via the A2A provider (VIC = Visa, Agent Pay = Mastercard)",
    "reap": "Reap rail",
    "ucp": "UCP store hand-offs (the store is the order of record)",
    "integrated_psp": "Integrated payment provider orders (legacy)",
}

#: The A2A rail by the paying card's network bucket.
_A2A_RAIL = {
    report.NETWORK_VIC: "vic",
    report.NETWORK_AGENT_PAY: "agent_pay",
    report.NETWORK_OTHER: "a2a_other",
    report.NETWORK_NOT_RECORDED: "a2a_not_recorded",
}
_NETWORK_FILTER = {"vic": "visa", "agent_pay": "mastercard"}

PSP_PAID = "paid"
#: The cursor bound of a one-order read (no window, no cursor).
_FAR_FUTURE = datetime(3000, 1, 1, tzinfo=timezone.utc)
#: Exactly what str.strip() takes off an agent id (utils.agent_identity.caller_identity), as btrim's characters.
_WS = "".join(chr(code) for code in range(0x110000) if chr(code).isspace())
#: The open (non-terminal) states of each ledger, by its CHECK constraint (migrations 268 and 224; tests hold
#: them equal to the constraint minus report.TERMINAL_STATES).
A2A_OPEN_STATES = ("opened", "needs_payment_method", "quoting", "awaiting_authorization", "paying")
REAP_OPEN_STATES = ("resolving", "needs_enrollment", "quoting", "awaiting_approval", "processing")


def _agent_match(alias: str) -> str:
    """The name search, on the same form as utils.agent_identity.caller_identity: the id trimmed, and every
    internal trusted key as the shared prefix. `q_agents` holds caller_identity keys."""
    trimmed = f"btrim({alias}.agent_id, CAST(:ws AS TEXT))"
    return (f"(CASE WHEN starts_with({trimmed}, CAST(:agent_prefix AS TEXT)) THEN CAST(:agent_prefix AS TEXT) "
            f"ELSE {trimmed} END) = ANY(CAST(:q_agents AS TEXT[]))")

# ── the reads ────────────────────────────────────────────────────────────────────────────────
#
# One module-level literal per statement. Each runs in its own READ ONLY transaction under SET LOCAL
# statement_timeout (services/agent_activity_report._read). Every id comparison is COLLATE "C" so Postgres
# orders ids the way the Python merge does.
#
# Shared parameters: since/until (the window), ts/tie_mode/tie_id (the cursor: tie_mode 1 keeps every row at
# `ts`, 0 keeps those with a smaller id, 2 keeps none), q/q_like/q_agents/ws/agent_prefix (the search),
# max_rows.

_A2A_LIST_SQL = """
    SELECT r.id, r.agent_id, r.state, r.merchant_domain, r.product_name, r.currency,
           r.final_total_minor, r.quoted_total_minor, r.merchant_order_id, r.last_error_code,
           CASE WHEN r.pending_write IS NOT NULL THEN 1 ELSE 0 END AS write_pending,
           r.card_network,
           CASE WHEN r.card_method_id IS NOT NULL AND r.card_method_id = r.payment_method_id
                THEN 1 ELSE 0 END AS card_is_current,
           r.created_at, r.terminal_at,
           (SELECT p.id FROM agent_purchases p
             WHERE p.rail = 'a2a' AND p.rail_purchase_id = r.id) AS parent_id,
           (SELECT a.operator_ref FROM a2a_rail_manual_resolution_audit a
             WHERE a.purchase_id = r.id) AS audit_operator_ref
      FROM a2a_rail_purchases r
     WHERE r.created_at >= :since AND r.created_at < :until
       AND (r.created_at < :ts
            OR (r.created_at = :ts AND CAST(:tie_mode AS INTEGER) = 1)
            OR (r.created_at = :ts AND CAST(:tie_mode AS INTEGER) = 0 AND r.id COLLATE "C" < :tie_id))
       AND (CAST(:network AS TEXT) = ''
            OR (lower(trim(COALESCE(r.card_network, ''))) = CAST(:network AS TEXT)
                AND r.card_method_id IS NOT NULL AND r.card_method_id = r.payment_method_id))
       AND (CAST(:only_completed AS INTEGER) = 0 OR r.state = 'completed')
       AND (CAST(:q AS TEXT) = ''
            OR r.id ILIKE :q_like ESCAPE '!' OR r.merchant_domain ILIKE :q_like ESCAPE '!'
            OR r.agent_id ILIKE :q_like ESCAPE '!' OR r.merchant_order_id ILIKE :q_like ESCAPE '!'
            OR {AGENT_MATCH_R})
     ORDER BY r.created_at DESC, r.id COLLATE "C" DESC
     LIMIT :max_rows
""".replace("{AGENT_MATCH_R}", _agent_match("r"))

#: `held` is the ledger's needs-a-human predicate, the same text as services/agent_activity_report's Reap
#: read (tests/test_employee_orders.py holds the two equal). A refusal for a reused idempotency key is no
#: purchase (the report and the scorecard leave it out too).
_REAP_LIST_SQL = """
    SELECT r.id, r.agent_id, r.state, r.merchant_domain, r.product_name, r.currency,
           r.final_total_minor, r.quoted_total_minor, r.reap_order_id, r.last_error_code, r.refusal_reason,
           r.created_at, r.terminal_at,
           CASE WHEN (state IN ('awaiting_approval','processing') AND reap_checkout_id IS NOT NULL
       AND substr(COALESCE(last_error_code,''),1,21)='checkout_unresolvable'
       AND substr(last_error_code,22,1)=chr(58))
       OR (state='quoting' AND (checkout_dispatch_key IS NOT NULL OR COALESCE(dispatch_tracking_version,0) <> 1))
       OR (state='awaiting_approval' AND reap_checkout_id IS NULL AND COALESCE(dispatch_tracking_version,0) <> 1)
                THEN 1 ELSE 0 END AS held,
           (SELECT a.operator_ref FROM reap_checkout_manual_resolution_audit a
             WHERE a.purchase_id = r.id) AS audit_operator_ref,
           (SELECT p.id FROM agent_purchases p
             WHERE p.rail = 'reap' AND p.rail_purchase_id = r.id) AS parent_id
      FROM reap_agentic_purchases r
     WHERE r.created_at >= :since AND r.created_at < :until
       AND NOT (r.state = 'refused' AND COALESCE(r.refusal_reason, '') = 'duplicate_idempotency_key')
       AND (r.created_at < :ts
            OR (r.created_at = :ts AND CAST(:tie_mode AS INTEGER) = 1)
            OR (r.created_at = :ts AND CAST(:tie_mode AS INTEGER) = 0 AND r.id COLLATE "C" < :tie_id))
       AND (CAST(:only_completed AS INTEGER) = 0 OR r.state = 'completed')
       AND (CAST(:q AS TEXT) = ''
            OR r.id ILIKE :q_like ESCAPE '!' OR r.merchant_domain ILIKE :q_like ESCAPE '!'
            OR r.agent_id ILIKE :q_like ESCAPE '!' OR r.reap_order_id ILIKE :q_like ESCAPE '!'
            OR {AGENT_MATCH_R})
     ORDER BY r.created_at DESC, r.id COLLATE "C" DESC
     LIMIT :max_rows
""".replace("{AGENT_MATCH_R}", _agent_match("r"))

def _derive(sql: str, cuts: Iterable[Tuple[str, str]]) -> str:
    """`sql` with each `old` (present exactly once) replaced by `new`: one statement's text made from another's,
    so the two cannot drift. Fails at import if the text moved."""
    for old, new in cuts:
        if sql.count(old) != 1:
            raise RuntimeError(f"employee_orders: cannot derive a statement, {old[:40]!r} moved")
        sql = sql.replace(old, new)
    return sql


_WINDOW_LINE = "     WHERE r.created_at >= :since AND r.created_at < :until\n"
_CURSOR_LINES = """       AND (r.created_at < :ts
            OR (r.created_at = :ts AND CAST(:tie_mode AS INTEGER) = 1)
            OR (r.created_at = :ts AND CAST(:tie_mode AS INTEGER) = 0 AND r.id COLLATE "C" < :tie_id))
"""
_ONLY_COMPLETED_LINE = "       AND (CAST(:only_completed AS INTEGER) = 0 OR r.state = 'completed')\n"


def _open_states(states: Tuple[str, ...]) -> str:
    return "     WHERE r.state IN (" + ", ".join(f"'{state}'" for state in states) + ")\n"


#: The held block's reads: every OPEN row of the rail, any age, newest first, with the page's search and (A2A)
#: network filter. No window, no cursor.
_A2A_HELD_SQL = _derive(_A2A_LIST_SQL, [(_WINDOW_LINE, _open_states(A2A_OPEN_STATES)), (_CURSOR_LINES, ""),
                                        (_ONLY_COMPLETED_LINE, "")])
_REAP_HELD_SQL = _derive(_REAP_LIST_SQL, [(_WINDOW_LINE, _open_states(REAP_OPEN_STATES)), (_CURSOR_LINES, ""),
                                          (_ONLY_COMPLETED_LINE, "")])

#: The hand-off, its referral click and its newest converted edge, by the report's own join (the column names
#: are the ones agent_activity_report.handoff_status reads). Unlike the report, test hand-offs are READ, and
#: marked: the Orders page shows test orders. Unlike the report, the edge's metadata is never read whole: the
#: lateral answers only whether it names a partner provenance (the report's `edge_rail_sourced` rule).
_UCP_LIST_SQL = """
    SELECT h.click_id AS handoff_id, h.agent_id, h.created_at, h.issued_at, h.dest_domain, h.merchant_id,
           h.context->>'referral_click_id' AS referral_click_id,
           h.context->>'quoted_total_minor' AS quoted_total_minor,
           h.context->>'currency' AS quoted_currency,
           CASE WHEN COALESCE(CAST(h.context->>'test_traffic' AS TEXT), '') IN ('true', '1')
                THEN 1 ELSE 0 END AS is_test,
           c.click_count AS referral_click_count, c.last_click_at AS referral_last_click_at,
           c.surface AS referral_surface,
           e.edge_id, e.order_id AS edge_order_id, e.converted_at AS edge_converted_at,
           e.created_at AS edge_created_at, e.currency AS edge_currency,
           e.gross_attributed_gmv_cents AS edge_gross_cents, e.refund_amount_cents AS edge_refund_cents,
           e.rail_sourced AS edge_rail_sourced
      FROM surface_click_events h
      LEFT JOIN surface_click_events c
        ON c.click_id = h.context->>'referral_click_id'
       AND c.agent_id = h.agent_id
       AND COALESCE(CAST(c.context->>'test_traffic' AS TEXT), '') NOT IN ('true', '1')
      LEFT JOIN LATERAL (
            SELECT x.edge_id, x.order_id, x.converted_at, x.created_at, x.currency,
                   x.gross_attributed_gmv_cents, x.refund_amount_cents,
                   CASE WHEN x.metadata->'partner_provenance' IS NOT NULL THEN 1 ELSE 0 END AS rail_sourced
              FROM commerce_attribution_edges x
             WHERE c.click_id IS NOT NULL
               AND x.click_id = c.click_id AND x.state = 'converted'
               AND (x.agent_id IS NULL OR x.agent_id = '' OR x.agent_id = h.agent_id)
               AND COALESCE(CAST(x.metadata->>'test_traffic' AS TEXT), '') NOT IN ('true', '1')
             ORDER BY x.created_at DESC
             LIMIT 1
      ) e ON TRUE
     WHERE h.surface = 'ucp_storefront_handoff'
       AND h.context->>'kind' = 'ucp_storefront_handoff'
       AND h.created_at >= :since AND h.created_at < :until
       AND (h.created_at < :ts
            OR (h.created_at = :ts AND CAST(:tie_mode AS INTEGER) = 1)
            OR (h.created_at = :ts AND CAST(:tie_mode AS INTEGER) = 0 AND h.click_id COLLATE "C" < :tie_id))
       AND (CAST(:only_reported AS INTEGER) = 0 OR e.edge_id IS NOT NULL)
       AND (CAST(:only_refunded AS INTEGER) = 0 OR COALESCE(e.refund_amount_cents, 0) > 0)
       AND (CAST(:q AS TEXT) = ''
            OR h.click_id ILIKE :q_like ESCAPE '!' OR h.dest_domain ILIKE :q_like ESCAPE '!'
            OR h.agent_id ILIKE :q_like ESCAPE '!' OR e.order_id ILIKE :q_like ESCAPE '!'
            OR {AGENT_MATCH_H})
     ORDER BY h.created_at DESC, h.click_id COLLATE "C" DESC
     LIMIT :max_rows
""".replace("{AGENT_MATCH_H}", _agent_match("h"))

#: Legacy orders: no customer column (name, email, address), no client secret, no payment intent or method.
_PSP_LIST_SQL = """
    SELECT o.order_id AS id, o.merchant_id, o.store_id, o.psp_used, o.psp_id, o.agent_id, o.status,
           o.payment_status, o.fulfillment_status, o.total, o.total_refunded, o.currency,
           o.shopify_order_id, o.created_at, o.paid_at, o.shipped_at, o.delivered_at, o.cancelled_at
      FROM orders o
     WHERE COALESCE(o.is_deleted, FALSE) = FALSE
       AND o.created_at >= :since AND o.created_at < :until
       AND (o.created_at < :ts
            OR (o.created_at = :ts AND CAST(:tie_mode AS INTEGER) = 1)
            OR (o.created_at = :ts AND CAST(:tie_mode AS INTEGER) = 0 AND o.order_id COLLATE "C" < :tie_id))
       AND (CAST(:only_paid AS INTEGER) = 0 OR o.payment_status = 'paid')
       AND (CAST(:only_refunded AS INTEGER) = 0 OR COALESCE(o.total_refunded, 0) > 0
            OR o.status = 'refunded' OR o.payment_status = 'refunded')
       AND (CAST(:q AS TEXT) = ''
            OR o.order_id ILIKE :q_like ESCAPE '!' OR o.merchant_id ILIKE :q_like ESCAPE '!'
            OR o.agent_id ILIKE :q_like ESCAPE '!' OR o.shopify_order_id ILIKE :q_like ESCAPE '!'
            OR {AGENT_MATCH_O})
     ORDER BY o.created_at DESC, o.order_id COLLATE "C" DESC
     LIMIT :max_rows
""".replace("{AGENT_MATCH_O}", _agent_match("o"))

# ── one order, for the detail panel ──────────────────────────────────────────────────────────

_A2A_ONE_SQL = """
    SELECT r.id, r.agent_id, r.state, r.merchant_domain, r.product_name, r.variant_title, r.quantity,
           r.currency, r.our_price_minor, r.quoted_total_minor, r.final_total_minor, r.shipping_minor,
           r.tax_minor, r.merchant_order_id, r.last_error_code, r.refusal_reason,
           CASE WHEN r.pending_write IS NOT NULL THEN 1 ELSE 0 END AS write_pending,
           r.card_network,
           CASE WHEN r.card_method_id IS NOT NULL AND r.card_method_id = r.payment_method_id
                THEN 1 ELSE 0 END AS card_is_current,
           r.created_at, r.consented_at, r.state_entered_at, r.terminal_at,
           (SELECT p.id FROM agent_purchases p
             WHERE p.rail = 'a2a' AND p.rail_purchase_id = r.id) AS parent_id,
           (SELECT a.operator_ref FROM a2a_rail_manual_resolution_audit a
             WHERE a.purchase_id = r.id) AS audit_operator_ref
      FROM a2a_rail_purchases r
     WHERE r.id = :id
"""

_A2A_AUDIT_SQL = """
    SELECT a.from_state, a.from_code, a.resolved_state, a.resolution_code, a.operator_ref, a.recorded_at
      FROM a2a_rail_manual_resolution_audit a
     WHERE a.purchase_id = :id
"""

_REAP_ONE_SQL = """
    SELECT r.id, r.agent_id, r.state, r.merchant_domain, r.product_name, r.variant_title, r.quantity,
           r.currency, r.our_price_minor, r.quoted_total_minor, r.final_total_minor, r.shipping_minor,
           r.tax_minor, r.reap_order_id, r.last_error_code, r.refusal_reason,
           r.created_at, r.consented_at, r.state_entered_at, r.terminal_at,
           CASE WHEN (state IN ('awaiting_approval','processing') AND reap_checkout_id IS NOT NULL
       AND substr(COALESCE(last_error_code,''),1,21)='checkout_unresolvable'
       AND substr(last_error_code,22,1)=chr(58))
       OR (state='quoting' AND (checkout_dispatch_key IS NOT NULL OR COALESCE(dispatch_tracking_version,0) <> 1))
       OR (state='awaiting_approval' AND reap_checkout_id IS NULL AND COALESCE(dispatch_tracking_version,0) <> 1)
                THEN 1 ELSE 0 END AS held,
           (SELECT a.operator_ref FROM reap_checkout_manual_resolution_audit a
             WHERE a.purchase_id = r.id) AS audit_operator_ref,
           (SELECT p.id FROM agent_purchases p
             WHERE p.rail = 'reap' AND p.rail_purchase_id = r.id) AS parent_id
      FROM reap_agentic_purchases r
     WHERE r.id = :id
"""

_REAP_AUDIT_SQL = """
    SELECT a.from_state, a.resolved_state, a.provider_status, a.operator_ref, a.recorded_at
      FROM reap_checkout_manual_resolution_audit a
     WHERE a.purchase_id = :id
"""

_REAP_DISPATCH_EVENTS_SQL = """
    SELECT e.event_type, e.provider_code, e.recorded_at
      FROM reap_checkout_dispatch_events e
     WHERE e.purchase_id = :id
     ORDER BY e.recorded_at, e.event_type
     LIMIT 100
"""

_PURCHASE_EVENTS_SQL = """
    SELECT e.event_type, e.rail_state, e.created_at
      FROM agent_purchase_events e
     WHERE e.purchase_id = :id
     ORDER BY e.created_at, e.event_type
     LIMIT 100
"""

_UCP_ONE_SQL = _UCP_LIST_SQL.replace(
    "       AND h.created_at >= :since AND h.created_at < :until\n", "       AND h.click_id = :id\n", 1)

_PSP_ONE_SQL = """
    SELECT o.order_id AS id, o.merchant_id, o.store_id, o.psp_used, o.psp_id, o.agent_id, o.status,
           o.payment_status, o.fulfillment_status, o.subtotal, o.shipping_fee, o.tax, o.total,
           o.total_refunded, o.currency, o.shopify_order_id, o.created_at, o.paid_at, o.shipped_at,
           o.delivered_at, o.cancelled_at
      FROM orders o
     WHERE o.order_id = :id AND COALESCE(o.is_deleted, FALSE) = FALSE
"""

#: Every agent's public name, for the list and its name search (at most report.ROW_CAP; more is `truncated`).
_AGENT_NAMES_SQL = """
    SELECT g.agent_id, g.agent_name FROM agents g ORDER BY g.agent_id LIMIT :max_rows
"""

#: One agent's public name, for the detail panel: by the same trimmed form caller_identity uses.
_AGENT_NAME_SQL = """
    SELECT g.agent_id, g.agent_name FROM agents g
     WHERE btrim(g.agent_id, CAST(:ws AS TEXT)) = :agent
     ORDER BY g.agent_id
     LIMIT 2
"""

#: The one-order read and the audit read of each source: the only statements build_detail passes to _one.
_ONE_SQL = {"a2a": _A2A_ONE_SQL, "reap": _REAP_ONE_SQL, "ucp": _UCP_ONE_SQL, "integrated_psp": _PSP_ONE_SQL}
_AUDIT_SQL = {"a2a": _A2A_AUDIT_SQL, "reap": _REAP_AUDIT_SQL}

# ── the answer's keys: an allowlist (tests hold every builder's output to exactly these) ─────────

_ROW_COMMON = ("id", "source", "rail", "state", "state_detail", "store", "store_order_id", "product", "agent",
               "amount_minor", "amount_kind", "currency", "confirmed_by", "is_test", "created_at", "ended_at")
ROW_KEYS = {
    "a2a": frozenset(_ROW_COMMON),
    "reap": frozenset(_ROW_COMMON),
    "ucp": frozenset(_ROW_COMMON + ("refunded_minor",)),
    "integrated_psp": frozenset(_ROW_COMMON + ("refunded_minor", "legacy")),
}
AGENT_KEYS = frozenset({"id", "name", "internal"})
_RAIL_FACTS = ("variant", "quantity", "our_price_minor", "quoted_total_minor", "final_total_minor",
               "shipping_minor", "tax_minor", "error_code", "refusal_reason")
FACT_KEYS = {
    "a2a": frozenset(_RAIL_FACTS + ("card_network",)),
    "reap": frozenset(_RAIL_FACTS),
    "ucp": frozenset({"merchant_id", "quoted_total_minor", "quoted_currency"}),
    "integrated_psp": frozenset({"psp", "store_id", "status", "payment_status", "fulfillment_status",
                                 "subtotal_minor", "shipping_minor", "tax_minor"}),
}
STEP_KEYS = frozenset({"at", "text", "source", "tone"})
CONFIRMED_BY_KEYS = {"psp": frozenset({"kind", "audited", "operator", "psp"})}
CONFIRMED_BY_DEFAULT_KEYS = frozenset({"kind", "audited", "operator"})
LIST_KEYS = frozenset({"window", "generated_at", "filters", "sources", "sources_unavailable", "names",
                       "rail_refunds", "held", "held_scope", "held_truncated", "held_sources", "rows",
                       "next_cursor"})
WINDOW_KEYS = frozenset({"from", "to", "days"})
FILTER_KEYS = frozenset({"rail", "status", "q"})
SOURCE_META_KEYS = frozenset({"status", "label"})
HELD_SOURCE_KEYS = frozenset({"status", "truncated"})
DETAIL_KEYS = frozenset({"order", "facts", "timeline", "timeline_unavailable", "names"})

# ── small rules ──────────────────────────────────────────────────────────────────────────────


def _iso(value: Any) -> Optional[str]:
    moment = report._aware(value)
    return moment.astimezone(timezone.utc).isoformat() if moment else None


def _int(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _major_to_minor(value: Any, currency: Any) -> Optional[int]:
    if value is None:
        return None
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    from utils.money import to_minor_units

    return to_minor_units(amount, report.currency_code(currency))


def check_text(value: str, what: str, *, max_length: int) -> str:
    """`value` unchanged, or ValueError (a fixed message, never the value) when it is too long or holds a NUL,
    a control character (C0, DEL, C1) or a lone surrogate."""
    if len(value) > max_length:
        raise ValueError(f"{what} is too long")
    for ch in value:
        code = ord(ch)
        if code < 32 or 127 <= code <= 159 or 0xD800 <= code <= 0xDFFF:
            raise ValueError(f"{what} has a character that is not allowed")
    return value


def _last_code(row: Mapping[str, Any]) -> str:
    return str(row.get("last_error_code") or "")


def like_pattern(q: str) -> str:
    """`q` as an ILIKE pattern with `!` as the escape: a typed % or _ is matched as itself."""
    escaped = q.replace("!", "!!").replace("%", "!%").replace("_", "!_")
    return f"%{escaped}%"


def encode_cursor(created_at: str, source: str, row_id: str) -> str:
    raw = json.dumps({"t": created_at, "s": source, "i": row_id}, separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_cursor(cursor: Optional[str]) -> Optional[Tuple[datetime, str, str]]:
    """(created_at, source, id), or None for the first page. ValueError on a cursor this module did not make."""
    if not cursor:
        return None
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded.encode()).decode())
        moment = report._aware(data["t"])
        source, row_id = str(data["s"]), str(data["i"])
    except Exception as exc:  # noqa: BLE001
        raise ValueError("bad cursor") from exc
    if moment is None or source not in _RANK or not row_id:
        raise ValueError("bad cursor")
    try:
        check_text(row_id, "cursor", max_length=MAX_ID_LENGTH)
    except ValueError as exc:
        raise ValueError("bad cursor") from exc
    return moment, source, row_id


def _cursor_values(source: str, cursor: Optional[Tuple[datetime, str, str]], window: report.Window) -> Dict[str, Any]:
    """ts/tie_mode/tie_id for one source: the rows that sort after the cursor."""
    if cursor is None:
        return {"ts": window.until, "tie_mode": 2, "tie_id": ""}
    moment, cursor_source, cursor_id = cursor
    mine, theirs = _RANK[source], _RANK[cursor_source]
    if mine < theirs:
        return {"ts": moment, "tie_mode": 1, "tie_id": ""}
    if mine == theirs:
        return {"ts": moment, "tie_mode": 0, "tie_id": cursor_id}
    return {"ts": moment, "tie_mode": 2, "tie_id": ""}


def _agent(agent_id: Any, names: Mapping[str, Any]) -> Dict[str, Any]:
    from utils.agent_identity import is_internal_trusted_identity

    key = report.agent_key(agent_id)
    internal = is_internal_trusted_identity(key)
    return {"id": key, "name": report.INTERNAL_AGENT_LABEL if internal else names.get(key), "internal": internal}


def _is_test(row: Mapping[str, Any], test_ids: frozenset) -> bool:
    return bool(test_ids) and (str(row.get("id") or "") in test_ids or str(row.get("parent_id") or "") in test_ids)


#: A held order a person ended (jobs/a2a_rail_operator.py finish-paid, finish-refunded): paid, or refunded in full.
_A2A_OPERATOR_CLOSED_CODES = (report.A2A_OPERATOR_CLOSED_CODE, "operator_confirmed_refunded")


def _rail_state(row: Mapping[str, Any], held: bool) -> str:
    state = str(row.get("state") or "")
    if state == "completed":
        return "paid"
    if state in report.FAILED_STATES:
        return "failed"
    return "held" if held else "in_progress"


def _rail_confirmed_by(row: Mapping[str, Any], *, operator_closed_codes: Tuple[str, ...]) -> Optional[Dict[str, Any]]:
    """Who settled a rail row: a person (named only from an audit row), else our rail; None while open."""
    state = str(row.get("state") or "")
    if state not in report.TERMINAL_STATES:
        return None
    operator = row.get("audit_operator_ref")
    if operator:
        return {"kind": "person", "audited": True, "operator": str(operator)}
    if _last_code(row) in operator_closed_codes:
        return {"kind": "person", "audited": False, "operator": None}
    return {"kind": "our_rail", "audited": None, "operator": None}


def a2a_row(row: Mapping[str, Any], names: Mapping[str, Any], test_ids: frozenset) -> Dict[str, Any]:
    state = str(row.get("state") or "")
    held = state not in report.TERMINAL_STATES and report._a2a_held(row)
    network, _code = report.card_network_bucket(row.get("card_network"), row.get("card_is_current"))
    final = _int(row.get("final_total_minor"))
    quoted = _int(row.get("quoted_total_minor"))
    amount, kind = (final, "final_total") if final is not None else (quoted, "quoted_total" if quoted is not None else None)
    return {
        "id": str(row.get("id") or ""),
        "source": "a2a",
        "rail": _A2A_RAIL[network],
        "state": _rail_state(row, held),
        "state_detail": _last_code(row) or state,
        "store": row.get("merchant_domain"),
        "store_order_id": row.get("merchant_order_id"),
        "product": row.get("product_name"),
        "agent": _agent(row.get("agent_id"), names),
        "amount_minor": amount,
        "amount_kind": kind,
        "currency": report.currency_code(row.get("currency")),
        "confirmed_by": _rail_confirmed_by(row, operator_closed_codes=_A2A_OPERATOR_CLOSED_CODES),
        "is_test": _is_test(row, test_ids),
        "created_at": _iso(row.get("created_at")),
        "ended_at": _iso(row.get("terminal_at")),
    }


def reap_row(row: Mapping[str, Any], names: Mapping[str, Any], test_ids: frozenset) -> Dict[str, Any]:
    state = str(row.get("state") or "")
    held = state not in report.TERMINAL_STATES and bool(row.get("held"))
    final = _int(row.get("final_total_minor"))
    quoted = _int(row.get("quoted_total_minor"))
    amount, kind = (final, "final_total") if final is not None else (quoted, "quoted_total" if quoted is not None else None)
    return {
        "id": str(row.get("id") or ""),
        "source": "reap",
        "rail": "reap",
        "state": _rail_state(row, held),
        "state_detail": str(row.get("refusal_reason") or "") or _last_code(row) or state,
        "store": row.get("merchant_domain"),
        "store_order_id": row.get("reap_order_id"),
        "product": row.get("product_name"),
        "agent": _agent(row.get("agent_id"), names),
        "amount_minor": amount,
        "amount_kind": kind,
        "currency": report.currency_code(row.get("currency")),
        "confirmed_by": _rail_confirmed_by(row, operator_closed_codes=()),
        "is_test": _is_test(row, test_ids),
        "created_at": _iso(row.get("created_at")),
        "ended_at": _iso(row.get("terminal_at")),
    }


def ucp_row(row: Mapping[str, Any], names: Mapping[str, Any]) -> Dict[str, Any]:
    from services import storefront_handoff_record as handoff

    status, followed, rail_sourced = report.handoff_status(row)
    reported = status == handoff.STATUS_ORDER_OBSERVED
    refund = report.edge_cents_to_minor(row.get("edge_refund_cents"), row.get("edge_currency")) if reported else None
    if reported:
        amount = report.edge_cents_to_minor(row.get("edge_gross_cents"), row.get("edge_currency"))
        currency, kind = report.currency_code(row.get("edge_currency")), "store_reported"
    else:
        amount = _int(row.get("quoted_total_minor"))
        currency, kind = report.currency_code(row.get("quoted_currency")), "quoted_total" if amount is not None else None
    if reported:
        state = "refunded" if refund else "store_reported"
    else:
        state = "handed_to_store"
    return {
        "id": str(row.get("handoff_id") or ""),
        "source": "ucp",
        "rail": "ucp",
        "state": state,
        "state_detail": "counted_in_its_rail" if reported and rail_sourced else (
            "buyer_followed_link" if followed else status),
        "store": row.get("dest_domain"),
        "store_order_id": row.get("edge_order_id") if reported else None,
        "product": None,
        "agent": _agent(row.get("agent_id"), names),
        "amount_minor": amount,
        "amount_kind": kind,
        "currency": currency,
        "refunded_minor": refund or None,
        "confirmed_by": {"kind": "store_report", "audited": None, "operator": None} if reported else None,
        "is_test": bool(row.get("is_test")),
        "created_at": _iso(row.get("created_at")),
        "ended_at": _iso(row.get("edge_converted_at") or row.get("edge_created_at")) if reported else None,
    }


def psp_row(row: Mapping[str, Any], names: Mapping[str, Any], test_ids: frozenset) -> Dict[str, Any]:
    status = str(row.get("status") or "")
    payment = str(row.get("payment_status") or "")
    refunded = _major_to_minor(row.get("total_refunded"), row.get("currency")) or 0
    if status == "cancelled" or row.get("cancelled_at"):
        state = "cancelled"
    elif refunded > 0 or status == "refunded" or payment == "refunded":
        state = "refunded"
    elif payment == PSP_PAID:
        state = "paid"
    elif payment in ("payment_failed", "failed"):
        state = "failed"
    else:
        state = "in_progress"
    paid = payment == PSP_PAID or state == "refunded"
    return {
        "id": str(row.get("id") or ""),
        "source": "integrated_psp",
        "rail": "integrated_psp",
        "state": state,
        "state_detail": "/".join(part for part in (status, payment) if part),
        "store": row.get("merchant_id"),
        "store_order_id": row.get("shopify_order_id"),
        "product": None,
        "agent": _agent(row.get("agent_id"), names),
        "amount_minor": _major_to_minor(row.get("total"), row.get("currency")),
        "amount_kind": "psp_total",
        "currency": report.currency_code(row.get("currency")),
        "refunded_minor": refunded or None,
        "confirmed_by": {"kind": "psp", "audited": None, "operator": None, "psp": row.get("psp_used")} if paid else None,
        "is_test": bool(test_ids) and str(row.get("id") or "") in test_ids,
        "legacy": True,
        "created_at": _iso(row.get("created_at")),
        "ended_at": _iso(row.get("cancelled_at") or row.get("paid_at")),
    }


# ── reading ──────────────────────────────────────────────────────────────────────────────────


async def _read(sql: str, values: Mapping[str, Any]) -> Tuple[str, List[Dict[str, Any]]]:
    """(status, rows): ok | unavailable. The report's read, with the caller's own `max_rows` (the report's
    sets its ROW_CAP, which a page must not read). Never raises; a failed read is never an empty list."""
    from db.database import IS_POSTGRES, database

    if not IS_POSTGRES:
        return "unavailable", []
    try:
        async with database.transaction(force_rollback=True, readonly=True):
            await database.execute(report._STATEMENT_TIMEOUT_SQL)
            rows = await database.fetch_all(sql, dict(values))
    except Exception as exc:  # noqa: BLE001 - one source failing must not hide the others
        logger.warning("employee_orders.read_failed error_type=%s", type(exc).__name__)
        return "unavailable", []
    return "ok", [dict(r._mapping) if hasattr(r, "_mapping") else dict(r) for r in rows]


# ── the list ─────────────────────────────────────────────────────────────────────────────────


def _sources_for(rail: str, status: str) -> Tuple[str, ...]:
    by_rail = {"all": SOURCES, "vic": ("a2a",), "agent_pay": ("a2a",), "ucp": ("ucp",), "reap": ("reap",),
               "integrated_psp": ("integrated_psp",)}[rail]
    if status == "held":
        allowed = ("a2a", "reap")
    elif status == "handed_to_store":
        allowed = ("ucp",)
    elif status == "refunded":
        # The rails do not show refunds yet (the report's `refunds: not_shown`).
        allowed = ("ucp", "integrated_psp")
    else:
        allowed = SOURCES
    return tuple(s for s in by_rail if s in allowed)


def _row_key(row: Mapping[str, Any]) -> Tuple[datetime, int, str]:
    moment = report._aware(row.get("created_at")) or datetime.min.replace(tzinfo=timezone.utc)
    return moment, _RANK[row["source"]], row["id"]


def _keeps(row: Mapping[str, Any], status: str) -> bool:
    if status == "any":
        return True
    if status == "paid":
        return row["state"] in ("paid", "store_reported")
    if status == "held":
        return row["state"] == "held"
    if status == "handed_to_store":
        return row["state"] == "handed_to_store"
    if status == "refunded":
        return row["state"] == "refunded"
    return False


def _name_map(rows: Iterable[Mapping[str, Any]]) -> Dict[str, Any]:
    return {report.agent_key(r.get("agent_id")): r.get("agent_name") for r in rows if r.get("agent_id")}


async def _names() -> Tuple[str, Dict[str, Any]]:
    """ok | truncated (more agents than report.ROW_CAP: some names, and the name search, are missing) |
    unavailable."""
    status, rows = await _read(_AGENT_NAMES_SQL, {"max_rows": report.ROW_CAP + 1})
    if status == "ok" and len(rows) > report.ROW_CAP:
        status, rows = "truncated", rows[: report.ROW_CAP]
    return status, _name_map(rows)


async def _name_of(agent_id: Any) -> Tuple[str, Dict[str, Any]]:
    """(ok | unavailable | not_needed, names): the one agent of a detail panel, by its caller_identity key; no
    agent and the internal key need no read."""
    from utils.agent_identity import is_internal_trusted_identity

    key = report.agent_key(agent_id)
    if key == report.NO_AGENT or is_internal_trusted_identity(key):
        return "not_needed", {}
    status, rows = await _read(_AGENT_NAME_SQL, {"ws": _WS, "agent": key})
    return status, _name_map(rows)


def _search_values(q: str, names: Mapping[str, Any]) -> Dict[str, Any]:
    from utils.agent_identity import INTERNAL_TRUSTED_AGENT_PREFIX

    common = {"ws": _WS, "agent_prefix": INTERNAL_TRUSTED_AGENT_PREFIX}
    if not q:
        return {**common, "q": "", "q_like": "", "q_agents": []}
    lowered = q.lower()
    agents = {key for key, name in names.items() if isinstance(name, str) and lowered in name.lower()}
    if lowered in report.INTERNAL_AGENT_LABEL.lower():
        agents.add(INTERNAL_TRUSTED_AGENT_PREFIX)
    return {**common, "q": q, "q_like": like_pattern(q), "q_agents": sorted(agents)}


async def _read_source(source: str, values: Dict[str, Any], rail: str, status: str) -> Tuple[str, List[Dict[str, Any]]]:
    flags = {
        "network": _NETWORK_FILTER.get(rail, ""),
        "only_completed": 1 if status == "paid" else 0,
        "only_paid": 1 if status == "paid" else 0,
        "only_reported": 1 if status in ("paid", "refunded") else 0,
        "only_refunded": 1 if status == "refunded" else 0,
    }
    if source == "a2a":
        return await _read(_A2A_LIST_SQL, {**values, "network": flags["network"],
                                                  "only_completed": flags["only_completed"]})
    if source == "reap":
        return await _read(_REAP_LIST_SQL, {**values, "only_completed": flags["only_completed"]})
    if source == "ucp":
        return await _read(_UCP_LIST_SQL, {**values, "only_reported": flags["only_reported"],
                                           "only_refunded": flags["only_refunded"]})
    return await _read(_PSP_LIST_SQL, {**values, "only_paid": flags["only_paid"],
                                       "only_refunded": flags["only_refunded"]})


async def _read_held(source: str, values: Dict[str, Any], rail: str) -> Tuple[str, List[Dict[str, Any]]]:
    search = {k: values[k] for k in ("q", "q_like", "q_agents", "ws", "agent_prefix", "max_rows")}
    if source == "a2a":
        return await _read(_A2A_HELD_SQL, {**search, "network": _NETWORK_FILTER.get(rail, "")})
    return await _read(_REAP_HELD_SQL, search)


def _to_row(source: str, raw: Mapping[str, Any], names: Mapping[str, Any], test_ids: frozenset) -> Dict[str, Any]:
    if source == "a2a":
        return a2a_row(raw, names, test_ids)
    if source == "reap":
        return reap_row(raw, names, test_ids)
    if source == "ucp":
        return ucp_row(raw, names)
    return psp_row(raw, names, test_ids)


async def build_list(window: report.Window, *, rail: str = "all", status: str = "any", q: str = "",
                     cursor: Optional[str] = None, limit: int = DEFAULT_LIMIT,
                     now: Optional[datetime] = None) -> Dict[str, Any]:
    """One page of orders, newest first, plus (first page, any or held status) the held block."""
    if rail not in RAIL_FILTERS:
        raise ValueError("unknown rail")
    if status not in STATUS_FILTERS:
        raise ValueError("unknown status")
    q = check_text((q or "").strip(), "search", max_length=MAX_QUERY_LENGTH)
    limit = max(1, min(int(limit), MAX_LIMIT))
    position = decode_cursor(cursor)
    test_ids = report.test_purchase_ids()
    names_status, names = await _names()
    search = _search_values(q, names)
    base = {"since": window.since, "until": window.until, **search}
    sources = _sources_for(rail, status)
    source_status: Dict[str, str] = {s: "not_read" for s in SOURCES}

    held: List[Dict[str, Any]] = []
    held_sources: Dict[str, Dict[str, Any]] = {s: {"status": "not_read", "truncated": False} for s in ("a2a", "reap")}
    if position is None and status in ("any", "held"):
        # All time, not the window: an order held before the window is still a person's job. Its own status:
        # a failed held read never marks the rail's orders unavailable.
        for source in (s for s in sources if s in ("a2a", "reap")):
            got, raws = await _read_held(source, {**base, "max_rows": HELD_CAP + 1}, rail)
            cut = len(raws) > HELD_CAP
            held_sources[source] = {"status": got, "truncated": cut}
            if status == "held":
                # The page is the held block: the rail answers for it.
                source_status[source] = got
            held.extend(r for r in (_to_row(source, raw, names, test_ids) for raw in raws[:HELD_CAP])
                        if r["state"] == "held")
        held.sort(key=_row_key, reverse=True)

    rows: List[Dict[str, Any]] = []
    more = False
    if status != "held":
        merged: List[Dict[str, Any]] = []
        for source in sources:
            values = {**base, **_cursor_values(source, position, window), "max_rows": limit + 1}
            got, raws = await _read_source(source, values, rail, status)
            source_status[source] = got
            if len(raws) > limit:
                more = True
            merged.extend(_to_row(source, raw, names, test_ids) for raw in raws)
        merged.sort(key=_row_key, reverse=True)
        page = merged[:limit]
        more = more or len(merged) > limit
        rows = [r for r in page if _keeps(r, status)]
        last = page[-1] if page else None
        next_cursor = encode_cursor(last["created_at"], last["source"], last["id"]) if more and last else None
    else:
        next_cursor = None

    sources_meta = {s: {"status": source_status[s], "label": SOURCE_LABELS[s]} for s in SOURCES}
    return {
        "window": {"from": window.start.isoformat(), "to": window.end.isoformat(), "days": window.days},
        "generated_at": (now or datetime.now(timezone.utc)).isoformat(),
        "filters": {"rail": rail, "status": status, "q": q},
        "sources": sources_meta,
        "sources_unavailable": sorted(s for s in sources if source_status[s] not in ("ok", "not_read")),
        "names": names_status,
        "rail_refunds": "not_shown",
        "held": held,
        "held_scope": "all_time",
        "held_truncated": any(h["truncated"] for h in held_sources.values()),
        "held_sources": held_sources,
        "rows": rows,
        "next_cursor": next_cursor,
    }


# ── one order ────────────────────────────────────────────────────────────────────────────────


def _step(at: Any, text: str, source: str, tone: str = "info") -> Optional[Dict[str, Any]]:
    moment = _iso(at)
    return {"at": moment, "text": text, "source": source, "tone": tone} if moment else None


_STATE_WORDS = {"completed": "Paid", "failed": "Failed", "refused": "Refused", "expired": "Expired"}


def _rail_timeline(raw: Mapping[str, Any], row: Mapping[str, Any], events: List[Mapping[str, Any]],
                   audit: Optional[Mapping[str, Any]], dispatch: List[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    steps = [
        _step(raw.get("created_at"), "Purchase opened", "row_times"),
        _step(raw.get("consented_at"), "Shopper consented", "row_times"),
    ]
    for event in dispatch:
        code = f" ({event.get('provider_code')})" if event.get("provider_code") else ""
        steps.append(_step(event.get("recorded_at"), f"Checkout step: {event.get('event_type')}{code}", "rail_events"))
    for event in events:
        steps.append(_step(event.get("created_at"), f"Agent told: {event.get('event_type')} ({str(event.get('rail_state')).split(':')[0]})",
                           "purchase_events"))
    state = str(raw.get("state") or "")
    if state in report.TERMINAL_STATES:
        confirmed = row.get("confirmed_by") or {}
        if audit:
            steps.append(_step(audit.get("recorded_at"),
                               f"Closed by a person ({audit.get('operator_ref')}) as {audit.get('resolved_state')}",
                               "audit", "ok" if audit.get("resolved_state") == "completed" else "warn"))
        elif confirmed.get("kind") == "person":
            steps.append(_step(raw.get("terminal_at"), "Closed by a person as paid, not audited", "row_times", "warn"))
        else:
            word = _STATE_WORDS.get(state, state)
            code = _last_code(raw) or str(raw.get("refusal_reason") or "")
            detail = f" ({code})" if code and state != "completed" else ""
            steps.append(_step(raw.get("terminal_at"), f"{word}{detail}", "row_times",
                               "ok" if state == "completed" else "warn"))
    else:
        held = row.get("state") == "held"
        steps.append(_step(raw.get("state_entered_at"),
                           f"Now {state}" + (f": held for a person ({_last_code(raw)})" if held else ""),
                           "row_times", "warn" if held else "info"))
    return sorted((s for s in steps if s), key=lambda s: s["at"])


def _ucp_timeline(raw: Mapping[str, Any], row: Mapping[str, Any]) -> List[Dict[str, Any]]:
    from services import storefront_handoff_record as handoff

    status, followed, rail_sourced = report.handoff_status(raw)
    steps = [_step(raw.get("issued_at") or raw.get("created_at"), f"Handed to the store ({raw.get('dest_domain')})",
                   "handoff_record")]
    if followed:
        steps.append(_step(raw.get("referral_last_click_at"), "Buyer followed the link", "referral_click"))
    if status == handoff.STATUS_ORDER_OBSERVED:
        text = "Store reported the sale" + (", counted in its rail" if rail_sourced else "")
        steps.append(_step(raw.get("edge_converted_at") or raw.get("edge_created_at"), text, "store_report", "ok"))
        if row.get("refunded_minor"):
            steps.append(_step(raw.get("edge_converted_at") or raw.get("edge_created_at"),
                               "Store reported a refund", "store_report", "warn"))
    return sorted((s for s in steps if s), key=lambda s: s["at"])


def _psp_timeline(raw: Mapping[str, Any]) -> List[Dict[str, Any]]:
    steps = [
        _step(raw.get("created_at"), "Order created", "row_times"),
        _step(raw.get("paid_at"), f"Paid through {raw.get('psp_used') or 'the payment provider'}", "row_times", "ok"),
        _step(raw.get("shipped_at"), "Shipped", "row_times"),
        _step(raw.get("delivered_at"), "Delivered", "row_times", "ok"),
        _step(raw.get("cancelled_at"), "Cancelled", "row_times", "warn"),
    ]
    return sorted((s for s in steps if s), key=lambda s: s["at"])


async def _one(sql: str, values: Mapping[str, Any]) -> Tuple[str, Optional[Dict[str, Any]]]:
    got, rows = await _read(sql, values)
    return got, (rows[0] if rows else None)


async def build_detail(source: str, order_id: str) -> Optional[Dict[str, Any]]:
    """One order with its facts and "what happened"; None when there is no such order. A sub-read that fails
    is named in `timeline_unavailable`, never dropped silently. Raises LookupError when the order's own read
    fails (the route answers 503)."""
    if source not in SOURCES:
        raise ValueError("unknown source")
    check_text(order_id, "order id", max_length=MAX_ID_LENGTH)
    test_ids = report.test_purchase_ids()
    missing: List[str] = []

    if source == "ucp":
        values = {"id": order_id, "ts": _FAR_FUTURE, "tie_mode": 2, "tie_id": "", "only_reported": 0,
                  "only_refunded": 0, **_search_values("", {}), "max_rows": 1}
    else:
        values = {"id": order_id}
    got, raw = await _one(_ONE_SQL[source], values)
    if got != "ok":
        raise LookupError(source)
    if raw is None:
        return None
    names_status, names = await _name_of(raw.get("agent_id"))
    row = _to_row(source, raw, names, test_ids)
    facts: Dict[str, Any] = {}

    if source in ("a2a", "reap"):
        events: List[Mapping[str, Any]] = []
        if raw.get("parent_id"):
            ev_status, events = await _read(_PURCHASE_EVENTS_SQL, {"id": raw["parent_id"]})
            if ev_status != "ok":
                missing.append("purchase_events")
                events = []
        audit = None
        if raw.get("audit_operator_ref"):
            audit_status, audit = await _one(_AUDIT_SQL[source], {"id": order_id})
            if audit_status != "ok":
                missing.append("audit")
                audit = None
        dispatch: List[Mapping[str, Any]] = []
        if source == "reap":
            d_status, dispatch = await _read(_REAP_DISPATCH_EVENTS_SQL, {"id": order_id})
            if d_status != "ok":
                missing.append("rail_events")
                dispatch = []
        else:
            missing.append("rail_events_not_recorded")
        timeline = _rail_timeline(raw, row, events, audit, dispatch)
        facts = {
            "variant": raw.get("variant_title"),
            "quantity": _int(raw.get("quantity")),
            "our_price_minor": _int(raw.get("our_price_minor")),
            "quoted_total_minor": _int(raw.get("quoted_total_minor")),
            "final_total_minor": _int(raw.get("final_total_minor")),
            "shipping_minor": _int(raw.get("shipping_minor")),
            "tax_minor": _int(raw.get("tax_minor")),
            "error_code": _last_code(raw) or None,
            "refusal_reason": raw.get("refusal_reason"),
        }
        if source == "a2a":
            network, code = report.card_network_bucket(raw.get("card_network"), raw.get("card_is_current"))
            facts["card_network"] = code or {"vic": "visa", "agent_pay": "mastercard"}.get(network) or None
    elif source == "ucp":
        timeline = _ucp_timeline(raw, row)
        facts = {"merchant_id": raw.get("merchant_id"),
                 "quoted_total_minor": _int(raw.get("quoted_total_minor")),
                 "quoted_currency": report.currency_code(raw.get("quoted_currency"))}
    else:
        timeline = _psp_timeline(raw)
        facts = {
            "psp": raw.get("psp_used") or raw.get("psp_id"),
            "store_id": raw.get("store_id"),
            "status": raw.get("status"),
            "payment_status": raw.get("payment_status"),
            "fulfillment_status": raw.get("fulfillment_status"),
            "subtotal_minor": _major_to_minor(raw.get("subtotal"), raw.get("currency")),
            "shipping_minor": _major_to_minor(raw.get("shipping_fee"), raw.get("currency")),
            "tax_minor": _major_to_minor(raw.get("tax"), raw.get("currency")),
        }
    return {"order": row, "facts": facts, "timeline": timeline, "timeline_unavailable": missing,
            "names": names_status}
