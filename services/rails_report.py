"""The last 24 h on each rail, for the staff Rails page (routes/employee_rails.py).

Design: the portal's Rails board (one tab per protocol: UCP, VIC, Agent Pay, MCP door). This module only
COUNTS; how each rail works and its rules are static text in the portal.

THE WINDOW is rolling: the 24 h before `now`, not whole UTC days (the agent activity report's window).
The MCP door is read by the UTC hour, so it covers the hour `now` falls in and the 24 before it.

WHAT EACH RAIL READS, and the rules it reuses rather than copies:

  vic / agent_pay   `a2a_rail_purchases`, split by the paying card's network with
                    services/agent_activity_report.card_network_bucket (visa = VIC, mastercard = Agent Pay;
                    `other` and `not_recorded` are counted apart, never folded into either rail).
                    * started, tokens_made, reached_payment: purchases CREATED in the window. The ledger
                      records no mint or charge time, so a token is counted on the purchase that holds it,
                      and `reached_payment` is the step the worker hands the payment to the provider
                      (`checkout_task_id` set, or the purchase is `paying`/`completed`). It is NOT a
                      settled charge, and the page says so.
                    * completed (with its money: `final_total_minor` per currency, as the activity report
                      counts it) and ended (failed / refused / expired) with their reason codes: purchases
                      that ENDED in the window. Reason = jobs/purchase_rail_scorecard._end_code.
                    * held: purchases waiting for a person NOW, whatever their age (a held purchase is work
                      to do, not window traffic), by jobs/purchase_rail_scorecard._a2a_held with the
                      worker's own hold codes (services/agent_activity_report._a2a_held), each with its
                      hold code.
                    * test purchases: AGENT_ACTIVITY_TEST_PURCHASE_IDS, counted apart (the rails carry no
                      test stamp).
  ucp               UCP hand-offs and cart referrals (surface_click_events), with the activity report's own
                    statements and services/storefront_handoff_record's later-state rule
                    (agent_activity_report.handoff_status): handed to the store, buyer followed the link,
                    and the sales the store itself reported (a rail-sourced sale is counted in its rail,
                    not here). Store-reported money is per currency, as the store reported it.
                    NOT RECORDED anywhere today, and answered as such, never as 0: stores that answered a
                    search, checkouts actually created at the store, and any UCP failure code.
  mcp               The gateway's hourly tool-call rollup (`commerce_kv`, ns `mcp_tool_call_rollup`,
                    schema 1), written by the gateway when MCP_TOOL_CALL_ROLLUP_ENABLED is on. No rows =
                    `recorded: false`, never zeros. Calls, partners, errors, failures by reason, and the
                    slowest tool's p95 from the per-tool latency histogram (an upper bound: the histogram
                    edge the 95th call falls under).

Postgres only (prod and staging are Postgres); on another dialect every read answers `unavailable`. Each
statement is a module-level literal run in its own READ ONLY transaction with a statement timeout
(agent_activity_report._read). Counts only: no buyer data leaves this module.
"""

from __future__ import annotations

import json
import logging
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

logger = logging.getLogger(__name__)

WINDOW_HOURS = 24
TERMINAL_STATES = frozenset({"completed", "failed", "refused", "expired"})
ENDED_STATES = frozenset({"failed", "refused", "expired"})
OPERATOR_CLOSED_CODE = "operator_confirmed_paid"

MCP_ROLLUP_NS = "mcp_tool_call_rollup"
MCP_ROLLUP_SCHEMA = 1
#: The gateway's latency edges in ms (its rollup's `l|<tool>|le_<n>` keys); `inf` is above the last one.
MCP_LATENCY_EDGES = (25, 50, 100, 200, 400, 800, 1600, 3200, 6400, 12800, 25600)
MCP_ERROR_OUTCOMES = frozenset({"tool_error", "rpc_error", "internal_error", "shed"})
#: A tool's p95 is shown only from this many calls up: below it one slow call IS the p95.
MCP_P95_MIN_CALLS = 20
# The gateway's caller-cap labels (PIVOTA-Agent src/services/mcpToolCallRollup.js OVERFLOW_*).
MCP_OVERFLOW_AGENT = "overflow_agent"
MCP_OVERFLOW_OTHER = "overflow"
MCP_TOP_PARTNERS = 20
MCP_TOP_CODES = 10

#: The rows this page reads from the gateway's hourly rollup: the 25 hours of the window (the key range
#: bounds it; the LIMIT is the shared reader's row cap).
_MCP_ROLLUP_SQL = """
    SELECT k, v FROM commerce_kv
     WHERE ns = 'mcp_tool_call_rollup' AND k >= :first_hour AND k <= :last_hour
     ORDER BY k
     LIMIT :max_rows
"""

#: Purchases created or ended in the window: started, token, payment step, completed, ended + reason.
_A2A_WINDOW_SQL = """
    SELECT r.id, r.state, r.last_error_code, r.refusal_reason, r.currency, r.final_total_minor,
           CASE WHEN r.pending_write IS NOT NULL THEN 1 ELSE 0 END AS write_pending,
           r.card_network,
           CASE WHEN r.card_method_id IS NOT NULL AND r.card_method_id = r.payment_method_id
                THEN 1 ELSE 0 END AS card_is_current,
           CASE WHEN r.payment_token_id IS NOT NULL THEN 1 ELSE 0 END AS has_token,
           CASE WHEN r.checkout_task_id IS NOT NULL THEN 1 ELSE 0 END AS has_task,
           r.created_at, r.terminal_at,
           (SELECT p.id FROM agent_purchases p
             WHERE p.rail = 'a2a' AND p.rail_purchase_id = r.id) AS parent_id
      FROM a2a_rail_purchases r
     WHERE (r.created_at >= :since AND r.created_at < :until)
        OR (r.terminal_at >= :since AND r.terminal_at < :until)
     ORDER BY r.created_at DESC
     LIMIT :max_rows
"""

#: Every purchase not yet ended, whatever its age: the held ones are found among them in Python.
_A2A_OPEN_SQL = """
    SELECT r.id, r.state, r.last_error_code,
           CASE WHEN r.pending_write IS NOT NULL THEN 1 ELSE 0 END AS write_pending,
           r.card_network,
           CASE WHEN r.card_method_id IS NOT NULL AND r.card_method_id = r.payment_method_id
                THEN 1 ELSE 0 END AS card_is_current,
           r.created_at,
           (SELECT p.id FROM agent_purchases p
             WHERE p.rail = 'a2a' AND p.rail_purchase_id = r.id) AS parent_id
      FROM a2a_rail_purchases r
     WHERE r.state NOT IN ('completed', 'failed', 'refused', 'expired')
     ORDER BY r.created_at DESC
     LIMIT :max_rows
"""

_CODE_RE = re.compile(r"^[a-z0-9_]{1,64}\Z")
_MCP_CODE_RE = re.compile(r"^[A-Z0-9_]{1,48}\Z")


# ── the window ───────────────────────────────────────────────────────────────────────────────


def window_bounds(now: datetime) -> Tuple[datetime, datetime]:
    until = now.astimezone(timezone.utc)
    return until - timedelta(hours=WINDOW_HOURS), until


def hour_key(moment: datetime) -> str:
    """The gateway rollup's row key: the UTC hour, 'YYYY-MM-DDTHH'."""
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H")


# ── A2A: VIC and Agent Pay ───────────────────────────────────────────────────────────────────


def _network_bucket() -> Dict[str, Any]:
    return {"started": 0, "tokens_made": 0, "reached_payment": 0, "completed": 0, "operator_closed": 0,
            "money": {}, "ended": 0, "ended_reasons": {}, "held": 0, "held_codes": {}}


def _code(value: Any) -> str:
    text = str(value or "")
    return text if _CODE_RE.fullmatch(text) else "other"


def _is_test(row: Mapping[str, Any], test_ids: frozenset) -> bool:
    return bool(test_ids) and (str(row.get("id") or "") in test_ids or str(row.get("parent_id") or "") in test_ids)


def tally_a2a(window_rows: Iterable[Mapping[str, Any]], open_rows: Iterable[Mapping[str, Any]],
              since: datetime, until: datetime, test_ids: frozenset) -> Dict[str, Any]:
    """network bucket (vic / agent_pay / other / not_recorded) → counts; test purchases counted apart."""
    from jobs.purchase_rail_scorecard import _end_code, _last_segment
    from services import agent_activity_report as report

    by_network: Dict[str, Dict[str, Any]] = {}
    other_codes: Counter = Counter()
    test = {"window": 0, "held": 0}
    ended_reasons: Dict[str, Counter] = defaultdict(Counter)
    held_codes: Dict[str, Counter] = defaultdict(Counter)

    def bucket(row: Mapping[str, Any]) -> Tuple[str, Dict[str, Any]]:
        network, raw = report.card_network_bucket(row.get("card_network"), row.get("card_is_current"))
        if raw:
            other_codes[raw] += 1
        return network, by_network.setdefault(network, _network_bucket())

    for row in window_rows:
        if _is_test(row, test_ids):
            test["window"] += 1
            continue
        state = str(row.get("state") or "")
        created = report._aware(row.get("created_at"))
        ended = report._aware(row.get("terminal_at"))
        network, slot = bucket(row)
        if report._in(created, since, until):
            slot["started"] += 1
            if row.get("has_token"):
                slot["tokens_made"] += 1
            if row.get("has_task") or state in ("paying", "completed"):
                slot["reached_payment"] += 1
        if state in TERMINAL_STATES and report._in(ended, since, until):
            if state == "completed":
                slot["completed"] += 1
                if _last_segment(row) == OPERATOR_CLOSED_CODE:
                    slot["operator_closed"] += 1
                report._add(slot["money"], row.get("currency"), row.get("final_total_minor"))
            else:
                slot["ended"] += 1
                ended_reasons[network][_code(_end_code(row))] += 1

    for row in open_rows:
        if str(row.get("state") or "") in TERMINAL_STATES or not report._a2a_held(row):
            continue
        if _is_test(row, test_ids):
            test["held"] += 1
            continue
        network, slot = bucket(row)
        slot["held"] += 1
        held_codes[network][_code(_last_segment(row))] += 1

    for network, slot in by_network.items():
        slot["ended_reasons"] = dict(ended_reasons[network].most_common())
        slot["held_codes"] = dict(held_codes[network].most_common())
    for network in (report.NETWORK_VIC, report.NETWORK_AGENT_PAY):
        by_network.setdefault(network, _network_bucket())
    return {"networks": by_network, "other_network_codes": dict(other_codes.most_common()),
            "test_rows_excluded": test}


# ── UCP ──────────────────────────────────────────────────────────────────────────────────────


# What the store advertised (namespaces, services/storefront_handoff_record.PAYMENT_HANDLER_RE) and what the shopper
# paid with (names, services/payment_method_names.METHODS), re-checked on read: a row is data, not a promise.
_HANDLER_RE = re.compile(r"^[a-z0-9-]+(?:\.[a-z0-9_-]+)+$")
_METHOD_RE = re.compile(r"^[a-z0-9_]{1,32}$")
_LIST_MAX = 10


def _json_list(raw: Any, pattern: "re.Pattern[str]") -> List[str]:
    """A JSON list of short names from a text column: the names that match, deduped, at most 10."""
    if isinstance(raw, str):
        if len(raw) > 4096:
            return []
        try:
            raw = json.loads(raw)
        except ValueError:
            return []
    if not isinstance(raw, list):
        return []
    out: List[str] = []
    for item in raw[:_LIST_MAX]:
        if isinstance(item, str) and len(item) <= 64 and pattern.match(item) and item not in out:
            out.append(item)
    return out


def tally_ucp(handoff_rows: Iterable[Mapping[str, Any]], cart_rows: Iterable[Mapping[str, Any]]) -> Dict[str, Any]:
    """The activity report's hand-off and cart-referral rules, summed over every agent."""
    from services import agent_activity_report as report
    from services import storefront_handoff_record as handoff

    out = {"handed_off": 0, "buyer_followed_link": 0, "store_reported": 0, "rail_sale_excluded": 0,
           "money": {}, "cart_referred": 0, "cart_followed": 0,
           "paid_with": {"methods": {}, "not_reported": 0},
           "advertised": {"handlers": {}, "handoffs_with_handlers": 0, "sources": {}}}
    seen_edges: set = set()
    earliest = datetime.min.replace(tzinfo=timezone.utc)
    for row in sorted(handoff_rows, key=lambda r: report._aware(r.get("created_at")) or earliest):
        out["handed_off"] += 1
        handlers = _json_list(row.get("payment_handlers_json"), _HANDLER_RE)
        source = row.get("payment_handlers_source")
        if handlers and source in ("cart", "profile"):
            out["advertised"]["handoffs_with_handlers"] += 1
            out["advertised"]["sources"][source] = out["advertised"]["sources"].get(source, 0) + 1
            for name in handlers:
                out["advertised"]["handlers"][name] = out["advertised"]["handlers"].get(name, 0) + 1
        status, followed, rail_sourced = report.handoff_status(row)
        if followed:
            out["buyer_followed_link"] += 1
        if status != handoff.STATUS_ORDER_OBSERVED:
            continue
        if rail_sourced:
            out["rail_sale_excluded"] += 1
            continue
        edge_id = str(row.get("edge_id"))
        if edge_id in seen_edges:
            continue
        seen_edges.add(edge_id)
        out["store_reported"] += 1
        methods = _json_list(row.get("edge_payment_methods_json"), _METHOD_RE)
        if not methods:
            out["paid_with"]["not_reported"] += 1
        for name in methods:
            out["paid_with"]["methods"][name] = out["paid_with"]["methods"].get(name, 0) + 1
        report._add(out["money"], row.get("edge_currency"),
                    report.edge_cents_to_minor(row.get("edge_gross_cents"), row.get("edge_currency")))
    for row in cart_rows:
        out["cart_referred"] += 1
        if int(row.get("click_count") or 0) > 0:
            out["cart_followed"] += 1
    return out


UCP_NOT_RECORDED = ("stores_answered_search", "checkouts_created_at_store", "failure_codes")


# ── MCP door ─────────────────────────────────────────────────────────────────────────────────


def _rollup_value(value: Any) -> Optional[Dict[str, Any]]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    if not isinstance(value, Mapping) or value.get("schema") != MCP_ROLLUP_SCHEMA:
        return None
    if not isinstance(value.get("buckets"), Mapping):
        return None
    return dict(value)


def _count(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    try:
        n = int(value)
    except (TypeError, ValueError):
        return 0
    return n if n > 0 else 0


def mcp_reason(outcome: str, code: str) -> Optional[str]:
    """The page's failure reason for one bucket, or None for a call that did not fail.

    The gateway's line carries an outcome and an error code (HTTP_<status> for a refusal before dispatch),
    not these words, so they are read off it: a 429 refusal = over quota (`rate_limited`), a 401/403
    refusal = the key (`invalid_key`: unknown, revoked, wrong environment or none), any other refusal =
    `refused_other`; `shed` = the door shed load; tool, RPC and internal errors by their own outcome."""
    if outcome == "ok":
        return None
    if outcome == "refused":
        if code == "HTTP_429":
            return "rate_limited"
        if code in ("HTTP_401", "HTTP_403"):
            return "invalid_key"
        return "refused_other"
    if outcome in MCP_ERROR_OUTCOMES:
        return outcome
    return "unknown"


def _p95_edge(histogram: Mapping[str, int]) -> Tuple[int, Optional[str]]:
    """(calls, the edge the 95th percentile falls under: 'le_<n>' or 'inf')."""
    total = sum(histogram.values())
    if total <= 0:
        return 0, None
    target = 0.95 * total
    running = 0
    for edge in [f"le_{n}" for n in MCP_LATENCY_EDGES] + ["inf"]:
        running += histogram.get(edge, 0)
        if running >= target:
            return total, edge
    return total, "inf"


def tally_mcp(rows: Iterable[Mapping[str, Any]], names: Mapping[str, Any]) -> Dict[str, Any]:
    hours: List[str] = []
    total = synthetic = errors = 0
    first_seen: Optional[str] = None
    last_seen: Optional[str] = None
    reasons: Counter = Counter()
    tool_error_codes: Counter = Counter()
    by_caller: Counter = Counter()
    by_tool: Counter = Counter()
    latency: Dict[str, Counter] = defaultdict(Counter)
    for row in rows:
        value = _rollup_value(row.get("v"))
        if value is None:
            continue
        hours.append(str(row.get("k")))
        total += _count(value.get("total"))
        synthetic += _count(value.get("synthetic"))
        for stamp, keep in (("first_seen", min), ("last_seen", max)):
            seen = value.get(stamp)
            if isinstance(seen, str) and seen:
                current = first_seen if stamp == "first_seen" else last_seen
                chosen = keep(current, seen) if current else seen
                if stamp == "first_seen":
                    first_seen = chosen
                else:
                    last_seen = chosen
        for key, raw in value["buckets"].items():
            n = _count(raw)
            parts = str(key).split("|")
            if not n:
                continue
            if parts[0] == "c" and len(parts) == 6:
                _, tool, _door, outcome, code, caller = parts
                by_tool[tool] += n
                by_caller[caller] += n
                reason = mcp_reason(outcome, code)
                if reason:
                    reasons[reason] += n
                    if reason in MCP_ERROR_OUTCOMES:
                        errors += n
                    if reason == "tool_error" and _MCP_CODE_RE.fullmatch(code):
                        tool_error_codes[code] += n
            elif parts[0] == "l" and len(parts) == 3:
                latency[parts[1]][parts[2]] += n
    if not hours:
        return {"recorded": False}

    slowest = None
    for tool, histogram in latency.items():
        calls, edge = _p95_edge(histogram)
        if calls < MCP_P95_MIN_CALLS or edge is None:
            continue
        rank = len(MCP_LATENCY_EDGES) if edge == "inf" else MCP_LATENCY_EDGES.index(int(edge[3:]))
        if slowest is None or rank > slowest[0] or (rank == slowest[0] and calls > slowest[2]["calls"]):
            slowest = (rank, tool, {"tool": tool, "calls": calls, "p95_edge": edge,
                                    "p95_le_ms": None if edge == "inf" else int(edge[3:]),
                                    "above_ms": MCP_LATENCY_EDGES[-1] if edge == "inf" else None})

    partners = []
    for caller, n in by_caller.most_common():
        kind, _, ident = caller.partition(":")
        if kind not in ("agent", "oauth"):
            continue
        partners.append({"caller": caller, "kind": kind,
                         "name": names.get(ident) if kind == "agent" else None, "calls": n})
    return {
        "recorded": True,
        "hours_read": len(hours),
        "first_seen": first_seen,
        "last_seen": last_seen,
        "calls": total,
        "synthetic_calls_excluded": synthetic,
        "partners": len(partners),
        "top_partners": partners[:MCP_TOP_PARTNERS],
        # No key: the gateway labels a call with neither an agent nor an OAuth client by its tier.
        "unidentified_calls": sum(n for c, n in by_caller.items() if c.startswith("tier:")),
        # Over the gateway's per-process, per-hour caller caps: these calls HAD a caller, counted without its
        # name ('overflow_agent' past 1000 agents, 'overflow' past 200 OAuth or tier callers). Never "no key".
        "over_cap_calls": {"agent": by_caller.get(MCP_OVERFLOW_AGENT, 0), "other": by_caller.get(MCP_OVERFLOW_OTHER, 0)},
        "errors": errors,
        "failures": dict(reasons.most_common()),
        "tool_error_codes": dict(tool_error_codes.most_common(MCP_TOP_CODES)),
        "calls_by_tool": dict(by_tool.most_common()),
        "slowest_tool_p95": slowest[2] if slowest else None,
        "p95_min_calls": MCP_P95_MIN_CALLS,
    }


# ── running it ───────────────────────────────────────────────────────────────────────────────


async def build_rails(now: Optional[datetime] = None) -> Dict[str, Any]:
    from services import agent_activity_report as report

    now = now or datetime.now(timezone.utc)
    since, until = window_bounds(now)
    values = {"since": since, "until": until}
    status: Dict[str, str] = {}

    status["a2a"], window_rows = await report._read(_A2A_WINDOW_SQL, values)
    status["a2a_held"], open_rows = await report._read(_A2A_OPEN_SQL, {})
    status["ucp_handoffs"], handoff_rows = await report._read(report._HANDOFF_ROWS_SQL, values)
    status["ucp_cart_referrals"], cart_rows = await report._read(report._CART_REFERRAL_ROWS_SQL, values)
    status["mcp"], mcp_rows = await report._read(
        _MCP_ROLLUP_SQL, {"first_hour": hour_key(since), "last_hour": hour_key(until)})
    _, name_rows = await report._read(report._AGENT_NAMES_SQL, {})
    names = {str(r.get("agent_id")): r.get("agent_name") for r in name_rows if r.get("agent_id")}

    flags = report._flags()
    a2a = tally_a2a(window_rows, open_rows, since, until, report.test_purchase_ids())
    ucp = tally_ucp(handoff_rows, cart_rows)
    ucp["not_recorded"] = list(UCP_NOT_RECORDED)
    ucp["recording"] = {
        "handoffs": "on" if flags["handoff_recording_enabled"] and flags["forwarding_enabled"] else "off",
        "cart_referrals": "on" if flags["cart_referral_enabled"] else "off",
    }
    return {
        "window": {"since": since.isoformat(), "until": until.isoformat(), "hours": WINDOW_HOURS},
        "generated_at": now.isoformat(),
        "sources_unavailable": sorted(s for s, v in status.items() if v != "ok"),
        "a2a": a2a,
        "ucp": ucp,
        "mcp": tally_mcp(mcp_rows, names) if status["mcp"] == "ok" else {"recorded": False},
        "counts_only": True,
    }
