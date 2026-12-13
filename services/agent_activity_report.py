"""Per-agent activity for staff: what each partner agent's buyers bought, and through which path.

Design: reports/per_agent_activity_dashboard_design_2026_12_09.md (rev 4). This module is the first
backend piece (§17 build step 1): the agentic purchase paths, read-only, behind the staff route's own
flag (routes/employee_agent_activity.py). Postgres only; on another dialect every source answers
`unavailable` (prod and staging are Postgres).

THE SOURCES IN THIS BUILD, and what their money is. Each source keeps its own money, per currency, in
integer minor units. Money is NEVER added across sources: a rail charge, a store's own sales report and
a payment-provider capture are three different kinds of money (§17 item 3).

  card_token_a2a   `a2a_rail_purchases`. The merchant charged a card-network token minted through the
                   A2A provider. Split by the paying card's network (§17 item 4): `visa` = VIC,
                   `mastercard` = Agent Pay, any other recorded value = `other` (by its raw code), and
                   `not_recorded` when the row has no network or the one recorded belongs to an earlier
                   card (`card_method_id <> payment_method_id`, the buyer page's own guard,
                   db/a2a_rail_ledger.get_payment_card_for_owner).
  reap             `reap_agentic_purchases`, the Reap rail.
  store_handoffs   UCP hand-offs to a store that is its own order of record (surface_click_events,
                   `context.kind = 'ucp_storefront_handoff'`). We never complete that checkout, so a sale
                   is known ONLY when the store reports it: `store_confirmed`, never a conversion rate.
  cart_referrals   UCP cart referrals (`context.kind = 'ucp_storefront_cart_referral'`), counted apart.
  other_rails      `agent_purchases` parents on a rail this module does not read yet: shown as started,
                   status not read. Never dropped.

NOT IN THIS BUILD (listed in every answer under `not_in_this_build`): integrated payment provider
orders and in-chat checkout sessions (`orders`, `acp_checkout_sessions`), direct /agent/v1 requests,
agent-reported outcomes (`card_rail_outcomes`).

RULES REUSED, NOT COPIED. The A2A held rule is jobs/purchase_rail_scorecard._a2a_held with the worker's
own hold codes; the Reap held rule is the ledger's needs-a-human predicate (a test holds the two texts
equal); a hand-off's sale is found by services/storefront_handoff_record's own later-state rule (a
Postgres test holds this module's answer equal to `_later_state` on the same rows); test traffic is
services/test_traffic.not_test_traffic_sql; currency codes go through services/order_money when it is on
main, else the local normaliser below.

COUNTS ONLY. No email, address, name, raw buyer ref or hash leaves this module: buyer hashes are used
for distinct counts and dropped.
"""

from __future__ import annotations

import logging
import os
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

logger = logging.getLogger(__name__)

#: Comma-separated purchase ids (parent `agent_purchases.id` or the rail row's own id) of test purchases.
#: The rails carry no test stamp; prod ids are never written into this public repo (§3.4).
TEST_PURCHASE_IDS_ENV = "AGENT_ACTIVITY_TEST_PURCHASE_IDS"

MAX_WINDOW_DAYS = 92
DEFAULT_WINDOW_DAYS = 30
#: Rows read per source before the source answers `truncated` instead of a partial count.
ROW_CAP = 20000
STATEMENT_TIMEOUT_MS = 5000

TERMINAL_STATES = frozenset({"completed", "failed", "refused", "expired"})
FAILED_STATES = frozenset({"failed", "refused", "expired"})
#: The marker a hand-closed completed A2A row carries (the 12-09 gated close).
A2A_OPERATOR_CLOSED_CODE = "operator_confirmed_paid"
READ_RAILS = ("a2a", "reap")

NETWORK_VIC = "vic"
NETWORK_AGENT_PAY = "agent_pay"
NETWORK_OTHER = "other"
NETWORK_NOT_RECORDED = "not_recorded"
_NETWORK_BY_CODE = {"visa": NETWORK_VIC, "mastercard": NETWORK_AGENT_PAY}
_RAW_CODE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9 _-]{0,31}\Z")

UNKNOWN_CURRENCY = "UNKNOWN"
_CURRENCY_RE = re.compile(r"^[A-Z]{3}\Z")

NO_AGENT = "(no agent)"
INTERNAL_AGENT_LABEL = "Pivota gateway (internal)"

SOURCE_LABELS = {
    "card_token_a2a": "Card-network token via the A2A provider (VIC = Visa, Agent Pay = Mastercard)",
    "reap": "Reap rail",
    "store_handoffs": "UCP store hand-offs (store is the order of record; sales only as the store reports them)",
    "cart_referrals": "UCP cart referrals",
    "other_rails": "Other purchase rails (started only; status not read)",
}
MONEY_KIND = {
    "card_token_a2a": "final_total_charged_by_merchant",
    "reap": "final_total_charged_by_merchant",
    "store_handoffs": "store_reported_gross",
    "cart_referrals": None,
    "other_rails": None,
}
NOT_IN_THIS_BUILD = (
    "integrated_payment_provider_orders",
    "in_chat_checkout_sessions",
    "direct_agent_v1_requests",
    "agent_reported_outcomes",
)

# ── the reads ────────────────────────────────────────────────────────────────────────────────
#
# One module-level literal per statement, so the PREPARE gate (tests/test_repo_sql_prepare_postgres.py)
# plans each one. Each runs in its own READ ONLY transaction under SET LOCAL statement_timeout, and reads
# at most ROW_CAP + 1 rows (the extra row says `truncated`).

#: A row counts when it was created in the window (started, held, in progress) OR ended in it (completed,
#: failed): a purchase that started before the window and completed inside it is never lost.
_A2A_ROWS_SQL = """
    SELECT r.id, r.agent_id, r.agent_user_ref_hash, r.state, r.currency, r.final_total_minor,
           r.last_error_code,
           CASE WHEN r.pending_write IS NOT NULL THEN 1 ELSE 0 END AS write_pending,
           r.card_network,
           CASE WHEN r.card_method_id IS NOT NULL AND r.card_method_id = r.payment_method_id
                THEN 1 ELSE 0 END AS card_is_current,
           r.created_at, r.terminal_at,
           (SELECT p.id FROM agent_purchases p
             WHERE p.rail = 'a2a' AND p.rail_purchase_id = r.id) AS parent_id
      FROM a2a_rail_purchases r
     WHERE (r.created_at >= :since AND r.created_at < :until)
        OR (r.terminal_at >= :since AND r.terminal_at < :until)
     ORDER BY r.created_at DESC
     LIMIT :max_rows
"""

#: `held` is the ledger's needs-a-human predicate (db/reap_agentic_ledger._COUNT_CHECKOUT_NEEDS_HUMAN_SQL),
#: written out again because the PREPARE gate cannot follow a built string;
#: tests/test_agent_activity_report.py holds the two texts equal. A refusal for a reused idempotency key
#: is no purchase (the scorecard leaves it out too).
_REAP_ROWS_SQL = """
    SELECT r.id, r.agent_id, r.agent_user_ref_hash, r.state, r.currency, r.final_total_minor,
           r.created_at, r.terminal_at,
           CASE WHEN (state IN ('awaiting_approval','processing') AND reap_checkout_id IS NOT NULL
       AND substr(COALESCE(last_error_code,''),1,21)='checkout_unresolvable'
       AND substr(last_error_code,22,1)=chr(58))
       OR (state='quoting' AND (checkout_dispatch_key IS NOT NULL OR COALESCE(dispatch_tracking_version,0) <> 1))
       OR (state='awaiting_approval' AND reap_checkout_id IS NULL AND COALESCE(dispatch_tracking_version,0) <> 1)
                THEN 1 ELSE 0 END AS held,
           CASE WHEN EXISTS (
                    SELECT 1 FROM reap_checkout_manual_resolution_audit a
                     WHERE a.purchase_id = r.id AND a.resolved_state = 'completed')
                THEN 1 ELSE 0 END AS operator_closed,
           (SELECT p.id FROM agent_purchases p
             WHERE p.rail = 'reap' AND p.rail_purchase_id = r.id) AS parent_id
      FROM reap_agentic_purchases r
     WHERE ((r.created_at >= :since AND r.created_at < :until)
            OR (r.terminal_at >= :since AND r.terminal_at < :until))
       AND NOT (r.state = 'refused' AND COALESCE(r.refusal_reason, '') = 'duplicate_idempotency_key')
     ORDER BY r.created_at DESC
     LIMIT :max_rows
"""

_OTHER_RAILS_SQL = """
    SELECT p.id, p.rail, p.rail_purchase_id, p.agent_id, p.created_at
      FROM agent_purchases p
     WHERE p.rail NOT IN ('a2a', 'reap')
       AND p.created_at >= :since AND p.created_at < :until
     ORDER BY p.created_at DESC
     LIMIT :max_rows
"""

#: One row per hand-off issued in the window, with what services/storefront_handoff_record._later_state
#: reads for it: the referral click ONLY when it was issued to the same partner and is not test traffic,
#: and the NEWEST converted, not-test edge on that referral id credited to this partner or to no agent.
#: The time checks (at or after the hand-off) are applied in Python, exactly as `_later_state` applies
#: them. The edge's provenance and its click's surface are read too: a rail-sourced sale is counted once,
#: in its rail, never here (§3.3).
_HANDOFF_ROWS_SQL = """
    SELECT h.click_id AS handoff_id, h.agent_id, h.created_at, h.issued_at,
           h.context->>'referral_click_id' AS referral_click_id,
           CASE WHEN h.context->>'catalog_attributed' = 'true' THEN 1 ELSE 0 END AS catalog_attributed,
           c.click_count AS referral_click_count, c.last_click_at AS referral_last_click_at,
           c.surface AS referral_surface,
           e.edge_id, e.converted_at AS edge_converted_at, e.created_at AS edge_created_at,
           e.currency AS edge_currency, e.gross_attributed_gmv_cents AS edge_gross_cents,
           e.refund_amount_cents AS edge_refund_cents,
           CASE WHEN e.metadata->'partner_provenance' IS NOT NULL THEN 1 ELSE 0 END AS edge_rail_sourced,
           -- For the Rails report only (services/rails_report.tally_ucp): what the store advertised at hand-off,
           -- and what the shopper paid with as the store reported the sale. Text; the reader parses and checks it.
           h.context->>'payment_handlers' AS payment_handlers_json,
           h.context->>'payment_handlers_source' AS payment_handlers_source,
           e.metadata->>'payment_methods' AS edge_payment_methods_json
      FROM surface_click_events h
      LEFT JOIN surface_click_events c
        ON c.click_id = h.context->>'referral_click_id'
       AND c.agent_id = h.agent_id
       AND COALESCE(CAST(c.context->>'test_traffic' AS TEXT), '') NOT IN ('true', '1')
      LEFT JOIN LATERAL (
            SELECT x.edge_id, x.converted_at, x.created_at, x.currency, x.gross_attributed_gmv_cents,
                   x.refund_amount_cents, x.metadata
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
       AND COALESCE(CAST(h.context->>'test_traffic' AS TEXT), '') NOT IN ('true', '1')
     ORDER BY h.created_at DESC
     LIMIT :max_rows
"""

_CART_REFERRAL_ROWS_SQL = """
    SELECT r.click_id, r.agent_id, r.created_at, r.click_count
      FROM surface_click_events r
     WHERE r.surface = 'ucp_storefront_handoff'
       AND r.context->>'kind' = 'ucp_storefront_cart_referral'
       AND r.created_at >= :since AND r.created_at < :until
       AND COALESCE(CAST(r.context->>'test_traffic' AS TEXT), '') NOT IN ('true', '1')
     ORDER BY r.created_at DESC
     LIMIT :max_rows
"""

#: STATEMENT_TIMEOUT_MS, as a literal (a test holds the two equal).
_STATEMENT_TIMEOUT_SQL = "SET LOCAL statement_timeout = 5000"

_AGENT_NAMES_SQL = """
    SELECT agent_id, agent_name FROM agents ORDER BY agent_id LIMIT :max_rows
"""


# ── small rules ──────────────────────────────────────────────────────────────────────────────


def card_network_bucket(network: Any, card_is_current: Any) -> Tuple[str, Optional[str]]:
    """(bucket, raw code for `other`). Trimmed and case-insensitive: visa → VIC, mastercard → Agent Pay;
    any other plain code → other (by its code, lowercased); NULL, blank, a non-name, or a record left from
    an earlier card → not_recorded."""
    if not bool(card_is_current):
        return NETWORK_NOT_RECORDED, None
    text = network.strip() if isinstance(network, str) else ""
    if not text or not _RAW_CODE_RE.match(text):
        return NETWORK_NOT_RECORDED, None
    code = text.lower()
    bucket = _NETWORK_BY_CODE.get(code)
    if bucket:
        return bucket, None
    return NETWORK_OTHER, code


def edge_cents_to_minor(cents: Any, currency: Any) -> Optional[int]:
    """An edge's `gross_attributed_gmv_cents` / `refund_amount_cents` in the currency's real minor units.

    The edge columns hold the store total x 100 whatever the currency: the Shopify and WooCommerce writers
    multiply by 100 (commerce_attribution_service.shopify_order_total_to_cents,
    woocommerce_conversion_poller), and every reader divides by 100 (outcome_aggregation_service). For a
    two-decimal currency that IS minor units; for a zero-decimal one (JPY, KRW) it is 100x the minor
    amount, so it goes through utils.money. (Rail-written edges, which store real minor units, are not read
    as hand-off money here: they are rail_sale_excluded.)"""
    if cents is None or isinstance(cents, bool):
        return None
    try:
        major = Decimal(int(cents)) / Decimal(100)
    except (TypeError, ValueError):
        return None
    from utils.money import to_minor_units

    return to_minor_units(major, currency)


def currency_code(value: Any) -> str:
    text = value.strip().upper() if isinstance(value, str) else ""
    return text if _CURRENCY_RE.match(text) else UNKNOWN_CURRENCY


def agent_key(agent_id: Any) -> str:
    """The row a purchase is grouped under: every internal trusted key is one caller (utils.agent_identity)."""
    from utils.agent_identity import caller_identity

    identity = caller_identity(agent_id)
    return identity or NO_AGENT


def test_purchase_ids() -> frozenset:
    raw = os.getenv(TEST_PURCHASE_IDS_ENV) or ""
    return frozenset(part.strip() for part in raw.split(",") if part.strip())


def _aware(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return None


def _day(value: Any) -> Optional[str]:
    moment = _aware(value)
    return moment.astimezone(timezone.utc).date().isoformat() if moment else None


def _in(moment: Optional[datetime], since: datetime, until: datetime) -> bool:
    return moment is not None and since <= moment < until


def _add(money: Dict[str, int], currency: Any, minor: Any) -> None:
    if isinstance(minor, bool) or minor is None:
        return
    try:
        amount = int(minor)
    except (TypeError, ValueError):
        return
    key = currency_code(currency)
    money[key] = money.get(key, 0) + amount


# ── the window ───────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Window:
    start: date
    end: date  # inclusive

    @property
    def since(self) -> datetime:
        return datetime.combine(self.start, time.min, tzinfo=timezone.utc)

    @property
    def until(self) -> datetime:
        return datetime.combine(self.end + timedelta(days=1), time.min, tzinfo=timezone.utc)

    @property
    def days(self) -> int:
        return (self.end - self.start).days + 1


def resolve_window(start: Optional[str], end: Optional[str], *, today: Optional[date] = None) -> Window:
    """UTC days, both ends inclusive; default the last DEFAULT_WINDOW_DAYS. ValueError on a bad window."""
    today = today or datetime.now(timezone.utc).date()
    end_day = date.fromisoformat(end) if end else today
    start_day = date.fromisoformat(start) if start else end_day - timedelta(days=DEFAULT_WINDOW_DAYS - 1)
    if start_day > end_day:
        raise ValueError("from is after to")
    if (end_day - start_day).days + 1 > MAX_WINDOW_DAYS:
        raise ValueError(f"window is longer than {MAX_WINDOW_DAYS} days")
    return Window(start_day, end_day)


# ── the buckets ──────────────────────────────────────────────────────────────────────────────


def _rail_bucket() -> Dict[str, Any]:
    return {"started": 0, "completed": 0, "completed_total_unknown": 0, "failed": 0, "held": 0,
            "in_progress": 0, "operator_closed": 0, "money": {}}


def _a2a_bucket() -> Dict[str, Any]:
    out = _rail_bucket()
    out["completed_by_network"] = {
        NETWORK_VIC: {"completed": 0, "money": {}},
        NETWORK_AGENT_PAY: {"completed": 0, "money": {}},
        NETWORK_OTHER: {},
        NETWORK_NOT_RECORDED: {"completed": 0, "money": {}},
    }
    return out


def _handoff_bucket() -> Dict[str, Any]:
    return {"handed_off": 0, "buyer_followed_link": 0, "store_confirmed": 0, "catalog_attributed": 0,
            "rail_sale_excluded": 0, "money": {}, "refunded": {}}


def _cart_bucket() -> Dict[str, Any]:
    return {"referred": 0, "buyer_followed_link": 0}


def _other_rail_bucket() -> Dict[str, Any]:
    return {}


_BUCKETS = {
    "card_token_a2a": _a2a_bucket,
    "reap": _rail_bucket,
    "store_handoffs": _handoff_bucket,
    "cart_referrals": _cart_bucket,
    "other_rails": _other_rail_bucket,
}


class _Tally:
    """(day, agent) → source → bucket, plus the same per agent and in total; test rows apart."""

    def __init__(self) -> None:
        self.days: Dict[Tuple[str, str], Dict[str, Dict[str, Any]]] = defaultdict(dict)
        self.agents: Dict[str, Dict[str, Dict[str, Any]]] = defaultdict(dict)
        self.totals: Dict[str, Dict[str, Any]] = {}
        self.test: Dict[str, Dict[str, Any]] = {}
        #: agent → the test purchases seen for it (each counted once, however many buckets it touched).
        self.test_agents: Dict[str, set] = defaultdict(set)

    def buckets(self, source: str, day: str, agent: str, *, test: bool) -> List[Dict[str, Any]]:
        make = _BUCKETS[source]
        if test:
            return [self.test.setdefault(source, make())]
        return [self.days[(day, agent)].setdefault(source, make()),
                self.agents[agent].setdefault(source, make()),
                self.totals.setdefault(source, make())]


def _bump(buckets: Iterable[Dict[str, Any]], key: str, n: int = 1) -> None:
    for bucket in buckets:
        bucket[key] = bucket.get(key, 0) + n


def _bump_money(buckets: Iterable[Dict[str, Any]], currency: Any, minor: Any, key: str = "money") -> None:
    for bucket in buckets:
        _add(bucket.setdefault(key, {}), currency, minor)


def _a2a_held(row: Mapping[str, Any]) -> bool:
    from jobs.purchase_rail_scorecard import _a2a_held as scorecard_held
    from services.payment_orchestration import a2a_rail_worker as worker

    # The worker's order-step hold codes have no public accessor; the scorecard reads the same name.
    return scorecard_held(row, worker.held_checkout_codes(), worker._VIC_HOLD_CODES)


def tally_rail_rows(tally: _Tally, source: str, rows: Iterable[Mapping[str, Any]], window: Window,
                    test_ids: frozenset, users: Dict[str, set]) -> None:
    """S1/S2. Started, held and in progress on the day a row was created; completed and failed on the day
    it ended. Money is `final_total_minor` only; a completed row without one adds nothing to money."""
    since, until = window.since, window.until
    for row in rows:
        state = str(row.get("state") or "")
        agent = agent_key(row.get("agent_id"))
        test = bool(test_ids) and (str(row.get("id") or "") in test_ids or str(row.get("parent_id") or "") in test_ids)
        created = _aware(row.get("created_at"))
        ended = _aware(row.get("terminal_at"))
        user_hash = row.get("agent_user_ref_hash")
        if test:
            tally.test_agents[agent].add((source, str(row.get("id") or "")))
        if not test and user_hash:
            users[agent].add(str(user_hash))
        if _in(created, since, until):
            buckets = tally.buckets(source, _day(created), agent, test=test)
            _bump(buckets, "started")
            if state not in TERMINAL_STATES:
                held = bool(row.get("held")) if source == "reap" else _a2a_held(row)
                _bump(buckets, "held" if held else "in_progress")
        if state in TERMINAL_STATES and _in(ended, since, until):
            buckets = tally.buckets(source, _day(ended), agent, test=test)
            if state in FAILED_STATES:
                _bump(buckets, "failed")
                continue
            _bump(buckets, "completed")
            operator_closed = (bool(row.get("operator_closed")) if source == "reap"
                               else str(row.get("last_error_code") or "") == A2A_OPERATOR_CLOSED_CODE)
            if operator_closed:
                _bump(buckets, "operator_closed")
            final = row.get("final_total_minor")
            if final is None:
                _bump(buckets, "completed_total_unknown")
            else:
                _bump_money(buckets, row.get("currency"), final)
            if source == "card_token_a2a":
                network, code = card_network_bucket(row.get("card_network"), row.get("card_is_current"))
                for bucket in buckets:
                    by_network = bucket["completed_by_network"]
                    if network == NETWORK_OTHER:
                        slot = by_network[NETWORK_OTHER].setdefault(code, {"completed": 0, "money": {}})
                    else:
                        slot = by_network[network]
                    slot["completed"] += 1
                    if final is not None:
                        _add(slot["money"], row.get("currency"), final)


def handoff_status(row: Mapping[str, Any]) -> Tuple[str, bool, bool]:
    """(status, followed, rail_sourced) of one hand-off row, by services/storefront_handoff_record._later_state's
    rule: the follow and the order count only at or after the hand-off (issued_at, else created_at), and only
    on a referral click bound to the same partner (the SQL's join). `status` is what `_later_state` answers;
    `followed` is its link-followed test on its own (an observed order outranks it in `status`)."""
    from services import storefront_handoff_record as handoff

    since = _aware(row.get("issued_at")) or _aware(row.get("created_at"))
    referral = row.get("referral_click_id")
    if not isinstance(referral, str) or not handoff.REFERRAL_CLICK_ID_RE.fullmatch(referral):
        return handoff.STATUS_HANDED_OFF, False, False
    if not str(row.get("agent_id") or "") or row.get("referral_click_count") is None:
        return handoff.STATUS_HANDED_OFF, False, False
    last_click = _aware(row.get("referral_last_click_at"))
    followed = bool(int(row.get("referral_click_count") or 0) > 0 and last_click
                    and (since is None or last_click >= since))
    status = handoff.STATUS_LINK_FOLLOWED if followed else handoff.STATUS_HANDED_OFF
    if row.get("edge_id"):
        observed = _aware(row.get("edge_converted_at")) or _aware(row.get("edge_created_at"))
        if observed and (since is None or observed >= since):
            rail_sourced = bool(row.get("edge_rail_sourced")) or str(row.get("referral_surface") or "") in (
                "reap_cart_link", "a2a_cart_link", "shop_pay_cart_link")
            return handoff.STATUS_ORDER_OBSERVED, followed, rail_sourced
    return status, followed, False


def tally_handoff_rows(tally: _Tally, rows: Iterable[Mapping[str, Any]]) -> None:
    """S5. Each converted edge is counted once, on the earliest hand-off that found it."""
    from services import storefront_handoff_record as handoff

    seen_edges: set = set()
    earliest = datetime.min.replace(tzinfo=timezone.utc)
    for row in sorted(rows, key=lambda r: _aware(r.get("created_at")) or earliest):
        agent = agent_key(row.get("agent_id"))
        buckets = tally.buckets("store_handoffs", _day(row.get("created_at")), agent, test=False)
        _bump(buckets, "handed_off")
        if bool(row.get("catalog_attributed")):
            _bump(buckets, "catalog_attributed")
        status, followed, rail_sourced = handoff_status(row)
        if followed:
            _bump(buckets, "buyer_followed_link")
        if status != handoff.STATUS_ORDER_OBSERVED:
            continue
        if rail_sourced:
            _bump(buckets, "rail_sale_excluded")
            continue
        edge_id = str(row.get("edge_id"))
        if edge_id in seen_edges:
            continue
        seen_edges.add(edge_id)
        _bump(buckets, "store_confirmed")
        _bump_money(buckets, row.get("edge_currency"), edge_cents_to_minor(row.get("edge_gross_cents"),
                                                                        row.get("edge_currency")))
        refund = edge_cents_to_minor(row.get("edge_refund_cents"), row.get("edge_currency"))
        if refund:
            _bump_money(buckets, row.get("edge_currency"), refund, key="refunded")


def tally_cart_rows(tally: _Tally, rows: Iterable[Mapping[str, Any]]) -> None:
    for row in rows:
        agent = agent_key(row.get("agent_id"))
        buckets = tally.buckets("cart_referrals", _day(row.get("created_at")), agent, test=False)
        _bump(buckets, "referred")
        if int(row.get("click_count") or 0) > 0:
            _bump(buckets, "buyer_followed_link")


def tally_other_rail_rows(tally: _Tally, rows: Iterable[Mapping[str, Any]], test_ids: frozenset) -> None:
    for row in rows:
        agent = agent_key(row.get("agent_id"))
        test = bool(test_ids) and (str(row.get("id") or "") in test_ids
                                   or str(row.get("rail_purchase_id") or "") in test_ids)
        rail = str(row.get("rail") or "unknown")
        if test:
            tally.test_agents[agent].add(("other_rails", str(row.get("id") or "")))
        for bucket in tally.buckets("other_rails", _day(row.get("created_at")), agent, test=test):
            slot = bucket.setdefault(rail, {"started": 0, "status": "not_read"})
            slot["started"] += 1


# ── running it ───────────────────────────────────────────────────────────────────────────────


async def _read(sql: str, values: Mapping[str, Any]) -> Tuple[str, List[Dict[str, Any]]]:
    """(status, rows): ok | truncated | unavailable. Never raises; a failed read is never zeros."""
    from db.database import IS_POSTGRES, database

    if not IS_POSTGRES:
        return "unavailable", []
    try:
        async with database.transaction(force_rollback=True, readonly=True):
            await database.execute(_STATEMENT_TIMEOUT_SQL)
            rows = await database.fetch_all(sql, {**values, "max_rows": ROW_CAP + 1})
    except Exception as exc:  # noqa: BLE001 - one source failing must not hide the others
        logger.warning("agent_activity_report.read_failed error_type=%s", type(exc).__name__)
        return "unavailable", []
    out = [dict(r._mapping) if hasattr(r, "_mapping") else dict(r) for r in rows]
    if len(out) > ROW_CAP:
        return "truncated", []
    return "ok", out


def _flags() -> Dict[str, bool]:
    from routes.agent_forwarded_owner import partner_identity_forwarding_enabled
    from services.storefront_cart_referral import storefront_cart_referral_enabled
    from services.storefront_handoff_record import storefront_handoff_record_enabled

    return {
        "forwarding_enabled": bool(partner_identity_forwarding_enabled()),
        "handoff_recording_enabled": bool(storefront_handoff_record_enabled()),
        "cart_referral_enabled": bool(storefront_cart_referral_enabled()),
    }


async def build_report(window: Window, *, agent_id: Optional[str] = None,
                       now: Optional[datetime] = None) -> Dict[str, Any]:
    values = {"since": window.since, "until": window.until}
    test_ids = test_purchase_ids()
    tally = _Tally()
    users: Dict[str, set] = defaultdict(set)
    status: Dict[str, str] = {}

    status["card_token_a2a"], a2a_rows = await _read(_A2A_ROWS_SQL, values)
    status["reap"], reap_rows = await _read(_REAP_ROWS_SQL, values)
    status["other_rails"], other_rows = await _read(_OTHER_RAILS_SQL, values)
    status["store_handoffs"], handoff_rows = await _read(_HANDOFF_ROWS_SQL, values)
    status["cart_referrals"], cart_rows = await _read(_CART_REFERRAL_ROWS_SQL, values)

    tally_rail_rows(tally, "card_token_a2a", a2a_rows, window, test_ids, users)
    tally_rail_rows(tally, "reap", reap_rows, window, test_ids, users)
    tally_other_rail_rows(tally, other_rows, test_ids)
    tally_handoff_rows(tally, handoff_rows)
    tally_cart_rows(tally, cart_rows)

    names_status, name_rows = await _read(_AGENT_NAMES_SQL, {})
    names = {agent_key(r.get("agent_id")): r.get("agent_name") for r in name_rows if r.get("agent_id")}

    from utils.agent_identity import is_internal_trusted_identity

    wanted = agent_key(agent_id) if agent_id else None
    flags = _flags()

    def agent_entry(key: str) -> Dict[str, Any]:
        internal = is_internal_trusted_identity(key)
        return {"agent": key, "name": INTERNAL_AGENT_LABEL if internal else names.get(key),
                "internal": internal}

    agents = []
    for key in sorted(set(tally.agents) | set(users) | set(tally.test_agents)):
        if wanted and key != wanted:
            continue
        agents.append({**agent_entry(key), "sources": tally.agents.get(key, {}),
                       "rail_buyers": len(users.get(key, ())),
                       "test_rows": len(tally.test_agents.get(key, ()))})
    days = [{"day": day, "agent": key, "sources": sources}
            for (day, key), sources in sorted(tally.days.items()) if not wanted or key == wanted]

    sources_meta = {}
    for source, label in SOURCE_LABELS.items():
        meta = {"status": status[source], "label": label, "money_kind": MONEY_KIND[source]}
        if source == "store_handoffs" and not (flags["handoff_recording_enabled"] and flags["forwarding_enabled"]):
            meta["recording"] = "off"
        if source == "cart_referrals" and not flags["cart_referral_enabled"]:
            meta["recording"] = "off"
        if source in ("card_token_a2a", "reap"):
            meta["refunds"] = "not_shown"
        sources_meta[source] = meta

    all_users = set()
    for key, hashes in users.items():
        if not wanted or key == wanted:
            all_users |= {(key, h) for h in hashes}

    return {
        "window": {"from": window.start.isoformat(), "to": window.end.isoformat(), "days": window.days},
        "generated_at": (now or datetime.now(timezone.utc)).isoformat(),
        "agent_filter": wanted,
        "flags": flags,
        "sources": sources_meta,
        "sources_unavailable": sorted(s for s, v in status.items() if v != "ok"),
        "names": names_status,
        "not_in_this_build": list(NOT_IN_THIS_BUILD),
        "money_is_per_source": True,
        "totals": tally.totals if not wanted else _sum_agent(agents),
        "rail_buyers": len(all_users),
        "test_rows_excluded": tally.test,
        "agents": agents,
        "days": days,
    }


def _sum_agent(agents: List[Dict[str, Any]]) -> Dict[str, Any]:
    return agents[0]["sources"] if agents else {}
