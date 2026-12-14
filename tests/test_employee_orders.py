"""services/employee_orders.py and routes/employee_orders.py without a database: the rules this module restates
are held equal to their owners, what every statement reads and every answer carries (allowlists), the cursor,
each rail's row shape, refused text, and the route's flag, staff check, filters, days and rate limit. The SQL
itself runs in tests/test_employee_orders_postgres.py.
"""

from __future__ import annotations

import ast
import json
import os
import re
import sys
from pathlib import Path
from datetime import date, datetime, timezone

import httpx
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from services import agent_activity_report as report  # noqa: E402
from services import employee_orders as orders  # noqa: E402


def _flat(sql: str) -> str:
    return " ".join(sql.split())


def _statements():
    return {name: value for name, value in vars(orders).items()
            if name.endswith("_SQL") and isinstance(value, str)}


# ── restated rules equal their owners ────────────────────────────────────────────────────────


def _held_case(sql: str) -> str:
    flat = _flat(sql)
    return flat[flat.index("CASE WHEN (state IN"):flat.index(" THEN 1 ELSE 0 END AS held")]


@pytest.mark.parametrize("sql", [orders._REAP_LIST_SQL, orders._REAP_ONE_SQL], ids=["list", "one"])
def test_the_reap_held_rule_is_the_reports_and_so_the_ledgers(sql):
    assert _held_case(sql) == _held_case(report._REAP_ROWS_SQL)


def test_the_handoff_join_is_the_reports_own():
    def join(sql):
        flat = _flat(sql)
        return flat[flat.index("LEFT JOIN surface_click_events c"):flat.index(") e ON TRUE")]

    # Ours adds the edge's order id, and answers only whether the metadata names a partner provenance where
    # the report reads the metadata whole (the report's outer `edge_rail_sourced` CASE moves inside).
    ours = join(orders._UCP_LIST_SQL).replace("x.order_id, ", "").replace(
        "x.refund_amount_cents, CASE WHEN x.metadata->'partner_provenance' IS NOT NULL THEN 1 ELSE 0 END AS rail_sourced",
        "x.refund_amount_cents, x.metadata")
    assert ours == join(report._HANDOFF_ROWS_SQL)
    assert "CASE WHEN e.metadata->'partner_provenance' IS NOT NULL THEN 1 ELSE 0 END AS edge_rail_sourced" in (
        _flat(report._HANDOFF_ROWS_SQL)), "the rule moved inside the lateral is the report's"
    assert "AND h.created_at >= :since" in orders._UCP_LIST_SQL
    assert "h.click_id = :id" in orders._UCP_ONE_SQL and ":since" not in orders._UCP_ONE_SQL


def test_the_handoff_kind_and_surface_are_the_writers_own():
    from services import storefront_handoff_record as handoffs

    for sql in (orders._UCP_LIST_SQL, orders._UCP_ONE_SQL):
        assert f"surface = '{handoffs.HANDOFF_SURFACE}'" in sql
        assert f"context->>'kind' = '{handoffs.HANDOFF_SURFACE}'" in sql


# ── what is read: an allowlist per statement ────────────────────────────────────────────────
#
# Every `alias.column` a statement names, and every JSON key it reads (`alias.column->'key'`), pinned exactly.
# A new column, a JSON column read whole, or a column named without its alias (caught by _SQL_WORDS: every
# other word must be a keyword, a function, a table, an alias or an output name) fails here, where a person
# sees it. Two payment ids are named: card_method_id and payment_method_id, COMPARED in SQL to answer 0/1
# (card_is_current), never selected. pending_write is only tested for NULL.

_A2A_ROW = {"r.id", "r.agent_id", "r.state", "r.merchant_domain", "r.product_name", "r.currency",
            "r.final_total_minor", "r.quoted_total_minor", "r.merchant_order_id", "r.last_error_code",
            "r.pending_write", "r.card_network", "r.card_method_id", "r.payment_method_id", "r.created_at",
            "r.terminal_at", "p.id", "p.rail", "p.rail_purchase_id", "a.operator_ref", "a.purchase_id"}
_REAP_ROW = {"r.id", "r.agent_id", "r.state", "r.merchant_domain", "r.product_name", "r.currency",
             "r.final_total_minor", "r.quoted_total_minor", "r.reap_order_id", "r.last_error_code",
             "r.refusal_reason", "r.created_at", "r.terminal_at", "p.id", "p.rail", "p.rail_purchase_id",
             "a.operator_ref", "a.purchase_id"}
_ONE_EXTRA = {"r.variant_title", "r.quantity", "r.our_price_minor", "r.shipping_minor", "r.tax_minor",
              "r.consented_at", "r.state_entered_at"}
_UCP = {"h.click_id", "h.agent_id", "h.created_at", "h.issued_at", "h.dest_domain", "h.merchant_id", "h.surface",
        "c.click_id", "c.agent_id", "c.click_count", "c.last_click_at", "c.surface",
        "x.edge_id", "x.order_id", "x.converted_at", "x.created_at", "x.currency", "x.gross_attributed_gmv_cents",
        "x.refund_amount_cents", "x.click_id", "x.state", "x.agent_id",
        "e.edge_id", "e.order_id", "e.converted_at", "e.created_at", "e.currency", "e.gross_attributed_gmv_cents",
        "e.refund_amount_cents", "e.rail_sourced"}
_UCP_KEYS = {"h.context->referral_click_id", "h.context->quoted_total_minor", "h.context->currency",
             "h.context->test_traffic", "h.context->kind", "c.context->test_traffic",
             "x.metadata->test_traffic", "x.metadata->partner_provenance"}
_PSP = {"o.order_id", "o.merchant_id", "o.store_id", "o.psp_used", "o.psp_id", "o.agent_id", "o.status",
        "o.payment_status", "o.fulfillment_status", "o.total", "o.total_refunded", "o.currency",
        "o.shopify_order_id", "o.created_at", "o.paid_at", "o.shipped_at", "o.delivered_at", "o.cancelled_at",
        "o.is_deleted"}
READ_COLUMNS = {
    "_A2A_LIST_SQL": (_A2A_ROW, set()),
    "_A2A_ONE_SQL": (_A2A_ROW | _ONE_EXTRA | {"r.refusal_reason"}, set()),
    "_A2A_AUDIT_SQL": ({"a.from_state", "a.from_code", "a.resolved_state", "a.resolution_code", "a.operator_ref",
                        "a.recorded_at", "a.purchase_id"}, set()),
    "_REAP_LIST_SQL": (_REAP_ROW, set()),
    "_A2A_HELD_SQL": (_A2A_ROW, set()),
    "_REAP_HELD_SQL": (_REAP_ROW, set()),
    "_REAP_ONE_SQL": (_REAP_ROW | _ONE_EXTRA, set()),
    "_REAP_AUDIT_SQL": ({"a.from_state", "a.resolved_state", "a.provider_status", "a.operator_ref", "a.recorded_at",
                         "a.purchase_id"}, set()),
    "_REAP_DISPATCH_EVENTS_SQL": ({"e.event_type", "e.provider_code", "e.recorded_at", "e.purchase_id"}, set()),
    "_PURCHASE_EVENTS_SQL": ({"e.event_type", "e.rail_state", "e.created_at", "e.purchase_id"}, set()),
    "_UCP_LIST_SQL": (_UCP, _UCP_KEYS),
    "_UCP_ONE_SQL": (_UCP, _UCP_KEYS),
    "_PSP_LIST_SQL": (_PSP, set()),
    "_PSP_ONE_SQL": (_PSP | {"o.subtotal", "o.shipping_fee", "o.tax"}, set()),
    "_AGENT_NAMES_SQL": ({"g.agent_id", "g.agent_name"}, set()),
    "_AGENT_NAME_SQL": ({"g.agent_id", "g.agent_name"}, set()),
}
#: The Reap held predicate names its columns bare (it is the ledger's text, held equal above).
_HELD_WORDS = {"state", "reap_checkout_id", "last_error_code", "checkout_dispatch_key", "dispatch_tracking_version"}
_SQL_WORDS = {
    "select", "from", "where", "and", "or", "not", "in", "is", "null", "as", "case", "when", "then", "else", "end",
    "on", "join", "left", "lateral", "order", "by", "desc", "limit", "any", "cast", "text", "integer", "collate",
    "escape", "ilike", "true", "false", "coalesce", "lower", "trim", "btrim", "starts_with",
    "a", "c", "e", "g", "h", "o", "p", "r", "x",
    "a2a_rail_purchases", "a2a_rail_manual_resolution_audit", "agent_purchases", "agent_purchase_events", "agents",
    "reap_agentic_purchases", "reap_checkout_manual_resolution_audit", "reap_checkout_dispatch_events",
    "surface_click_events", "commerce_attribution_edges", "orders",
    "id", "parent_id", "audit_operator_ref", "write_pending", "card_is_current", "held", "handoff_id",
    "referral_click_id", "quoted_total_minor", "quoted_currency", "is_test", "referral_click_count",
    "referral_last_click_at", "referral_surface", "edge_order_id", "edge_converted_at", "edge_created_at",
    "edge_currency", "edge_gross_cents", "edge_refund_cents", "edge_rail_sourced", "rail_sourced",
}
#: Belt and braces: none of these may ever be named, whatever a future pin says.
_BUYER_COLUMNS = {"buyer_email", "shipping_address", "customer_name", "customer_email", "client_secret",
                  "payment_intent_id", "agent_user_ref", "buyer_ref", "buyer_id", "contact", "member_id",
                  "payment_token_id", "buyer_action_url", "checkout_url", "merchant_order_status_url", "ip",
                  "user_agent", "session_id", "destination_url", "items", "metadata", "tracking_number",
                  "intent_id", "agent_session_id", "payment_method", "context", "pending_write_payload"}
_IDENT = r"[a-z_][a-z0-9_]*"
_JSON_READ = re.compile(rf"\b({_IDENT})\.({_IDENT})->>?'({_IDENT})'")
_REF = re.compile(rf"\b({_IDENT})\.({_IDENT})\b")
_DEFINES = re.compile(rf"\b(?:from|join) ({_IDENT}) ({_IDENT})\b")
_LATERAL_ALIAS = re.compile(rf"\) ({_IDENT}) on\b")
#: `FROM table alias` or `JOIN table alias`, and the word after the alias: always the start of a clause.
_DEFINES_FOLLOWED = re.compile(rf"\b(?:from|join) ({_IDENT}) ({_IDENT})(?: ?(\)|[^\s)]+)|\s*$)")
_AFTER_ALIAS = {"on", "where", "join", "left", "order", "limit", ")", "", "lit"}
_TABLES = {"a2a_rail_purchases", "a2a_rail_manual_resolution_audit", "agent_purchases", "agent_purchase_events",
           "agents", "reap_agentic_purchases", "reap_checkout_manual_resolution_audit",
           "reap_checkout_dispatch_events", "surface_click_events", "commerce_attribution_edges", "orders"}


class Refused(AssertionError):
    pass


def _reads(sql: str):
    """(columns, json keys, other words, alias -> table) of one statement, or Refused for any text this parser
    cannot vouch for. It works on a small, strict subset of SQL on purpose: anything outside it fails rather
    than being guessed at (a quoted name, a cast by `::`, an E'' or dollar-quoted string, a comment, a dot with
    space round it, a bare alias or table name used as a value)."""
    flat = _flat(sql)
    if "CASE WHEN (state IN" in flat:
        flat = flat.replace(_held_case(sql), " held_predicate ")
    if flat.count('"') != 2 * flat.count('COLLATE "C"'):
        raise Refused("a double quote other than COLLATE \"C\"")
    flat = flat.replace('COLLATE "C"', "collate_c")
    for token in ("::", "$", "--", "/*", "*/", ";", "&", "\\"):
        if token in flat:
            raise Refused(f"{token!r} is not allowed")
    if re.search(r"(?i)\b[eub]'|\bu&", flat):
        raise Refused("an escape, unicode or bit string")
    flat = re.sub(r"\s*(->>?)\s*", r"\1", flat.lower())
    keys = {f"{a}.{c}->{k}" for a, c, k in _JSON_READ.findall(flat)}
    rest = re.sub(r"'[^']*'", " lit ", _JSON_READ.sub(" ", flat))
    if "->" in rest or "#>" in rest or "?" in rest or "@" in rest:
        raise Refused("a JSON read or operator this parser does not know")
    if re.search(r"\s\.|\.\s", rest):
        raise Refused("a dot with space round it")
    if re.search(r"\)\s*\.", rest):
        raise Refused("a bracketed name read as a row, `(ident).`")
    aliases: dict = {}
    for table, alias, after in _DEFINES_FOLLOWED.findall(rest + " "):
        if table not in _TABLES:
            raise Refused(f"an unknown table {table}")
        if alias in _KEYWORDS or after not in _AFTER_ALIAS:
            raise Refused(f"{table} must be followed by its alias and then a clause, not {alias!r} {after!r}")
        aliases.setdefault(alias, set()).add(table)
    if len(_DEFINES_FOLLOWED.findall(rest + " ")) != len(re.findall(r"\b(?:from|join) (?!lateral \()", rest)):
        raise Refused("a FROM or JOIN that is not `table alias`")
    for alias in _LATERAL_ALIAS.findall(rest):
        aliases.setdefault(alias, set()).add("(lateral)")
    columns = {f"{a}.{c}" for a, c in _REF.findall(rest)}
    for a, _c in _REF.findall(rest):
        if a not in aliases:
            raise Refused(f"{a}. is not an alias this statement defines")
    no_refs = _REF.sub(" ", rest)
    defined = len(_DEFINES.findall(no_refs)) + len(_LATERAL_ALIAS.findall(no_refs))
    bare = [w for w in re.findall(rf"\b{_IDENT}\b", no_refs) if w in aliases or w in _TABLES]
    # Each alias and table name may appear bare only where it is defined (FROM/JOIN table alias, `) e ON TRUE`).
    if len(bare) != 2 * (defined - len(_LATERAL_ALIAS.findall(no_refs))) + len(_LATERAL_ALIAS.findall(no_refs)):
        raise Refused(f"a bare alias or table used as a value: {bare}")
    words = re.sub(r":\w+", " ", no_refs)
    found = {w for w in re.findall(rf"\b{_IDENT}\b", words)} - {"held_predicate", "lit", "collate_c"}
    return columns, keys, found, aliases


_KEYWORDS = {"select", "from", "where", "and", "or", "not", "in", "is", "null", "as", "case", "when", "then", "else",
             "end", "on", "join", "left", "lateral", "order", "by", "desc", "limit", "any", "cast", "collate",
             "escape", "ilike", "true", "false", "inner", "outer", "right", "full", "cross", "using", "group",
             "having", "union", "with", "asc", "offset", "distinct", "exists", "between", "like"}
_TOKEN = re.compile(r"[a-z_][a-z0-9_.]*|json__[a-z0-9_]+|[0-9]+|:[a-z_]+|[(),]|[^\sa-z0-9_(),]+")


def _tokens(sql: str):
    """The statement as tokens: lower case, literals as `lit`, each JSON read as one `json__alias__column__key`
    token, a column as one `alias.column` token. The same refusals as _reads run first."""
    _reads(sql)
    flat = _flat(sql)
    if "CASE WHEN (state IN" in flat:
        flat = flat.replace(_held_case(sql), " CASE WHEN held_predicate ")
    flat = re.sub(r"\s*(->>?)\s*", r"\1", flat.replace('COLLATE "C"', "collate_c").lower())
    flat = _JSON_READ.sub(lambda m: f" json__{m.group(1)}__{m.group(2)}__{m.group(3)} ", flat)
    flat = re.sub(r"'[^']*'", " lit ", flat)
    return _TOKEN.findall(flat)


def _source(token: str):
    if token.startswith("json__"):
        alias, column, key = token[len("json__"):].split("__", 2)
        return f"{alias}.{column}->{key}"
    if re.fullmatch(rf"{_IDENT}\.{_IDENT}", token):
        return token
    return None


def _closing(tokens, start):
    depth = 0
    for i in range(start, len(tokens)):
        depth += tokens[i] == "("
        depth -= tokens[i] == ")"
        if depth == 0:
            return i
    raise Refused("an unbalanced bracket")


def _outputs(sql: str):
    """Every select item of every SELECT in the statement, as `name<-source[+source]`, or `name<-flag` for a CASE
    whose every result is a number (its columns are then only tested, never answered); and the set of every
    column or JSON key the statement names. Any other select item is refused: an output is a column, a JSON
    key, a one-column subquery, or such a flag, and it carries its own name."""
    tokens = _tokens(sql)
    outputs, every, inner_selects = [], {s for s in map(_source, tokens) if s}, set()
    for i, token in enumerate(tokens):
        if token != "select" or i in inner_selects:
            continue
        depth, j = 0, i + 1
        while j < len(tokens) and not (depth == 0 and tokens[j] == "from"):
            depth += tokens[j] == "("
            depth -= tokens[j] == ")"
            if depth < 0:
                raise Refused("a select list without its FROM")
            j += 1
        items, item, depth = [], [], 0
        for k in range(i + 1, j):
            tok = tokens[k]
            if tok == "," and depth == 0:
                items.append(item)
                item = []
                continue
            depth += tok == "("
            depth -= tok == ")"
            item.append((k, tok))
        items.append(item)
        for positioned in items:
            item = [tok for _k, tok in positioned]
            if len(item) >= 2 and item[-2] == "as":
                name, expr = item[-1], item[:-2]
            elif len(item) == 1 and _source(item[0]) and not item[0].startswith("json__"):
                name, expr = item[0].split(".", 1)[1], item
            else:
                raise Refused(f"a select item without a name of its own: {' '.join(item)}")
            if name in _KEYWORDS or not re.fullmatch(_IDENT, name):
                raise Refused(f"an output named {name!r}")
            if len(expr) == 1 and _source(expr[0]):
                outputs.append(f"{name}<-{_source(expr[0])}")
            elif expr and expr[0] == "(" and expr[1:2] == ["select"] and _closing(expr, 0) == len(expr) - 1:
                inner = expr[2:expr.index("from")] if "from" in expr else []
                if len(inner) != 1 or not _source(inner[0]):
                    raise Refused(f"a subquery that answers more than one column: {' '.join(expr)}")
                outputs.append(f"{name}<-{_source(inner[0])}")
                inner_selects.add(positioned[1][0])
            elif expr[:2] == ["case", "when"] and expr[-1] == "end":
                results = [expr[k + 1:k + 2] for k, t in enumerate(expr) if t in ("then", "else")]
                depth_ok = all(t not in ("then", "else") or expr[k + 2] in ("when", "else", "end")
                               for k, t in enumerate(expr))
                if not depth_ok or not results or any(not (r and r[0].isdigit()) for r in results):
                    raise Refused(f"a CASE that answers something other than a number: {' '.join(expr)}")
                outputs.append(f"{name}<-flag")
            else:
                raise Refused(f"a select item this parser does not know: {' '.join(expr)}")
    return outputs, every


#: OUTPUT pins: every select item of every SELECT, as `answer name<-the one column or JSON key it carries`, or
#: `name<-flag` for a CASE whose every result is a number. A column pinned for a comparison cannot be renamed
#: into an answered slot: the output set would change (review r3: `r.card_method_id AS audit_operator_ref`).
_A2A_OUT = {"agent_id<-r.agent_id", "audit_operator_ref<-a.operator_ref", "card_is_current<-flag",
            "card_network<-r.card_network", "created_at<-r.created_at", "currency<-r.currency",
            "final_total_minor<-r.final_total_minor", "id<-r.id", "last_error_code<-r.last_error_code",
            "merchant_domain<-r.merchant_domain", "merchant_order_id<-r.merchant_order_id", "parent_id<-p.id",
            "product_name<-r.product_name", "quoted_total_minor<-r.quoted_total_minor", "state<-r.state",
            "terminal_at<-r.terminal_at", "write_pending<-flag"}
_ONE_OUT = {"consented_at<-r.consented_at", "our_price_minor<-r.our_price_minor", "quantity<-r.quantity",
            "shipping_minor<-r.shipping_minor", "state_entered_at<-r.state_entered_at", "tax_minor<-r.tax_minor",
            "variant_title<-r.variant_title"}
_REAP_OUT = {"agent_id<-r.agent_id", "audit_operator_ref<-a.operator_ref", "created_at<-r.created_at",
             "currency<-r.currency", "final_total_minor<-r.final_total_minor", "held<-flag", "id<-r.id",
             "last_error_code<-r.last_error_code", "merchant_domain<-r.merchant_domain", "parent_id<-p.id",
             "product_name<-r.product_name", "quoted_total_minor<-r.quoted_total_minor",
             "reap_order_id<-r.reap_order_id", "refusal_reason<-r.refusal_reason", "state<-r.state",
             "terminal_at<-r.terminal_at"}
_UCP_OUT = {"agent_id<-h.agent_id", "converted_at<-x.converted_at", "created_at<-h.created_at",
            "created_at<-x.created_at", "currency<-x.currency", "dest_domain<-h.dest_domain",
            "edge_converted_at<-e.converted_at", "edge_created_at<-e.created_at", "edge_currency<-e.currency",
            "edge_gross_cents<-e.gross_attributed_gmv_cents", "edge_id<-e.edge_id", "edge_id<-x.edge_id",
            "edge_order_id<-e.order_id", "edge_rail_sourced<-e.rail_sourced",
            "edge_refund_cents<-e.refund_amount_cents", "gross_attributed_gmv_cents<-x.gross_attributed_gmv_cents",
            "handoff_id<-h.click_id", "is_test<-flag", "issued_at<-h.issued_at", "merchant_id<-h.merchant_id",
            "order_id<-x.order_id", "quoted_currency<-h.context->currency",
            "quoted_total_minor<-h.context->quoted_total_minor", "rail_sourced<-flag",
            "referral_click_count<-c.click_count", "referral_click_id<-h.context->referral_click_id",
            "referral_last_click_at<-c.last_click_at", "referral_surface<-c.surface",
            "refund_amount_cents<-x.refund_amount_cents"}
_PSP_OUT = {"agent_id<-o.agent_id", "cancelled_at<-o.cancelled_at", "created_at<-o.created_at",
            "currency<-o.currency", "delivered_at<-o.delivered_at", "fulfillment_status<-o.fulfillment_status",
            "id<-o.order_id", "merchant_id<-o.merchant_id", "paid_at<-o.paid_at",
            "payment_status<-o.payment_status", "psp_id<-o.psp_id", "psp_used<-o.psp_used",
            "shipped_at<-o.shipped_at", "shopify_order_id<-o.shopify_order_id", "status<-o.status",
            "store_id<-o.store_id", "total<-o.total", "total_refunded<-o.total_refunded"}
_NAMES_OUT = {"agent_id<-g.agent_id", "agent_name<-g.agent_name"}
#: PREDICATE-ONLY pins: what a statement names but never answers (compared, joined on, or tested inside a flag).
#: None of these may sit in a select item other than such a flag. (The Reap held rule's own bare columns are the
#: ledger's text, held equal to it above.)
_A2A_PRED = {"a.purchase_id", "p.rail", "p.rail_purchase_id", "r.card_method_id", "r.payment_method_id",
             "r.pending_write"}
_REAP_PRED = {"a.purchase_id", "p.rail", "p.rail_purchase_id"}
_UCP_PRED = {"c.agent_id", "c.click_id", "c.context->test_traffic", "h.context->kind", "h.context->test_traffic",
             "h.surface", "x.agent_id", "x.click_id", "x.metadata->partner_provenance", "x.metadata->test_traffic",
             "x.state"}
OUTPUTS = {
    "_A2A_LIST_SQL": (_A2A_OUT, _A2A_PRED),
    "_A2A_HELD_SQL": (_A2A_OUT, _A2A_PRED),
    "_A2A_ONE_SQL": (_A2A_OUT | _ONE_OUT | {"refusal_reason<-r.refusal_reason"}, _A2A_PRED),
    "_A2A_AUDIT_SQL": ({"from_code<-a.from_code", "from_state<-a.from_state", "operator_ref<-a.operator_ref",
                        "recorded_at<-a.recorded_at", "resolution_code<-a.resolution_code",
                        "resolved_state<-a.resolved_state"}, {"a.purchase_id"}),
    "_REAP_LIST_SQL": (_REAP_OUT, _REAP_PRED),
    "_REAP_HELD_SQL": (_REAP_OUT, _REAP_PRED),
    "_REAP_ONE_SQL": (_REAP_OUT | _ONE_OUT, _REAP_PRED),
    "_REAP_AUDIT_SQL": ({"from_state<-a.from_state", "operator_ref<-a.operator_ref",
                         "provider_status<-a.provider_status", "recorded_at<-a.recorded_at",
                         "resolved_state<-a.resolved_state"}, {"a.purchase_id"}),
    "_REAP_DISPATCH_EVENTS_SQL": ({"event_type<-e.event_type", "provider_code<-e.provider_code",
                                   "recorded_at<-e.recorded_at"}, {"e.purchase_id"}),
    "_PURCHASE_EVENTS_SQL": ({"created_at<-e.created_at", "event_type<-e.event_type", "rail_state<-e.rail_state"},
                             {"e.purchase_id"}),
    "_UCP_LIST_SQL": (_UCP_OUT, _UCP_PRED),
    "_UCP_ONE_SQL": (_UCP_OUT, _UCP_PRED),
    "_PSP_LIST_SQL": (_PSP_OUT, {"o.is_deleted"}),
    "_PSP_ONE_SQL": (_PSP_OUT | {"shipping_fee<-o.shipping_fee", "subtotal<-o.subtotal", "tax<-o.tax"},
                     {"o.is_deleted"}),
    "_AGENT_NAMES_SQL": (_NAMES_OUT, set()),
    "_AGENT_NAME_SQL": (_NAMES_OUT, set()),
}


def _check_outputs(name: str, sql: str) -> None:
    """AssertionError (Refused is one) unless `sql` answers exactly its pinned outputs and names nothing else
    but its pinned predicate-only columns."""
    outputs, every = _outputs(sql)
    want_out, want_pred = OUTPUTS[name]
    assert len(outputs) == len(set(outputs)), (name, "an output named twice")
    assert set(outputs) == want_out, (name, sorted(set(outputs) ^ want_out))
    answered = {src for o in outputs if not o.endswith("<-flag") for src in o.split("<-", 1)[1].split("+")}
    assert every - answered == want_pred, (name, sorted((every - answered) ^ want_pred))
    assert not answered & want_pred, (name, "a predicate-only column is answered")


def test_every_statement_answers_exactly_its_pinned_outputs_and_tests_only_its_pinned_predicates():
    statements = _statements()
    assert set(statements) == set(OUTPUTS)
    for name, sql in statements.items():
        _check_outputs(name, sql)


def _swap(name: str, old: str, new: str) -> str:
    flat = _flat(getattr(orders, name))
    assert flat.count(old) == 1, (name, old)
    return flat.replace(old, new)


@pytest.mark.parametrize("name, old, new", [
    ("_A2A_LIST_SQL", "(SELECT a.operator_ref FROM a2a_rail_manual_resolution_audit a WHERE a.purchase_id = r.id) "
     "AS audit_operator_ref", "r.card_method_id AS audit_operator_ref"),
    ("_A2A_HELD_SQL", "SELECT r.id, ", "SELECT r.pending_write AS id, "),
    ("_A2A_ONE_SQL", "r.card_network,", "r.payment_method_id AS card_network,"),
    ("_REAP_LIST_SQL", "r.reap_order_id,", "p.rail_purchase_id AS reap_order_id,"),
    ("_UCP_LIST_SQL", "h.click_id AS handoff_id", "h.context->>'kind' AS handoff_id"),
    ("_UCP_LIST_SQL", "SELECT x.edge_id, x.order_id,", "SELECT x.edge_id, x.metadata->>'partner_provenance' AS order_id,"),
    ("_UCP_ONE_SQL", "c.surface AS referral_surface", "c.context->>'test_traffic' AS referral_surface"),
    ("_PSP_LIST_SQL", "o.status,", "o.is_deleted AS status,"),
    ("_A2A_LIST_SQL", "r.card_network,", "COALESCE(r.card_network, r.card_method_id) AS card_network,"),
    ("_A2A_LIST_SQL", "THEN 1 ELSE 0 END AS card_is_current",
     "THEN r.card_method_id ELSE 0 END AS card_is_current"),
], ids=["card_method_as_operator", "pending_write_as_id", "payment_method_as_network", "join_key_as_order",
        "kind_as_handoff", "provenance_as_order", "test_traffic_as_surface", "deleted_as_status",
        "coalesced_card_method", "card_method_in_a_flag"])
def test_a_predicate_column_moved_into_an_answer_fails_its_pins(name, old, new):
    with pytest.raises(AssertionError):
        _check_outputs(name, _swap(name, old, new))


def test_every_statement_reads_exactly_its_pinned_columns_and_json_keys():
    statements = _statements()
    assert set(statements) == set(READ_COLUMNS), "a new statement needs its pin"
    for name, sql in statements.items():
        columns, keys, words, _aliases = _reads(sql)
        want_columns, want_keys = READ_COLUMNS[name]
        assert columns == want_columns, (name, sorted(columns ^ want_columns))
        assert keys == want_keys, (name, sorted(keys ^ want_keys))
        assert words <= _SQL_WORDS, (name, sorted(words - _SQL_WORDS), "a bare column or a new function")
        named = {c.split(".", 1)[1] for c in columns} | {k.split(".", 1)[1].split("->")[0] for k in keys}
        assert not (named - {"context", "metadata"}) & _BUYER_COLUMNS, name
        lowered = sql.lower()
        assert "*" not in lowered, name
        for whole in ("row_to_json", "to_json", "to_jsonb", "json_agg", "jsonb_agg", "json_build", "array_agg"):
            assert whole not in lowered, (name, whole)


@pytest.mark.parametrize("crafted", [
    'SELECT r."buyer_email" AS id FROM a2a_rail_purchases r',
    "SELECT CAST(r AS TEXT) AS audit_operator_ref FROM a2a_rail_purchases r",
    "SELECT r::text AS id FROM a2a_rail_purchases r",
    "SELECT r AS parent_id FROM a2a_rail_purchases r",
    "SELECT h AS id FROM surface_click_events h",
    "SELECT o.order_id, orders AS id FROM orders o",
    "SELECT E'\\'', buyer_email AS id, '' FROM orders o",
    "SELECT $q$x$q$ AS id FROM orders o",
    "SELECT r.id /* r.member_id */ FROM a2a_rail_purchases r",
    "SELECT r . member_id FROM a2a_rail_purchases r",
    "SELECT R.MEMBER_ID AS id FROM a2a_rail_purchases r",
    "SELECT rr.member_id FROM a2a_rail_purchases rr",
    "SELECT r.id FROM a2a_rail_purchases r JOIN orders",
    "SELECT h.context #>> '{ip}' AS id FROM surface_click_events h",
    "SELECT row_to_json(h) AS id FROM surface_click_events h",
    "SELECT COALESCE(held) id FROM a2a_rail_purchases r JOIN a2a_rail_purchases AS held ON (held).id = r.id",
    "SELECT r.id FROM a2a_rail_purchases r JOIN a2a_rail_purchases AS held ON held.id = r.id",
    "SELECT (held).member_id AS id FROM a2a_rail_purchases held",
    "SELECT COALESCE(held) AS id FROM surface_click_events h LEFT JOIN LATERAL (SELECT o.order_id FROM orders o) "
    "held ON (TRUE)",
    "SELECT COALESCE(held) AS id FROM surface_click_events h LEFT JOIN LATERAL (SELECT o.order_id FROM orders o "
    "WHERE o.is_deleted = FALSE LIMIT 1) held ON (TRUE)",
    "SELECT r.id FROM a2a_rail_purchases r x",
    "SELECT r.id FROM a2a_rail_purchases where",
    "SELECT r.id, held.member_id AS id FROM a2a_rail_purchases r, a2a_rail_purchases held",
], ids=["quoted_name", "cast_row", "colon_cast_row", "bare_row", "bare_click_row", "bare_table", "e_string",
        "dollar_string", "comment", "spaced_dot", "upper_case", "long_alias", "unaliased_join", "json_path_op",
        "row_to_json", "as_alias_whole_row", "as_alias", "bracketed_row_dot", "lateral_on_bracket", "lateral_where",
        "second_word_after_alias", "keyword_alias", "comma_join"])
def test_the_allowlist_parser_refuses_or_catches_each_known_trick(crafted):
    """Each trick a review found (or that the same review would): the parser refuses it, or the pin check of
    test_every_statement_reads_exactly_its_pinned_columns_and_json_keys would fail on it."""
    try:
        columns, keys, words, _aliases = _reads(crafted)
    except Refused:
        return
    named = {c.split(".", 1)[1] for c in columns}
    caught = bool(named & _BUYER_COLUMNS) or not words <= _SQL_WORDS or "row_to_json" in crafted.lower()
    assert caught, (crafted, columns, keys, words)


_MODULE = Path(orders.__file__)
_PINNED_MAPS = {"_ONE_SQL", "_AUDIT_SQL"}


def test_every_read_runs_a_pinned_statement_and_only_read_touches_the_database():
    """By the syntax tree of services/employee_orders.py: every _read / _one call's first argument is a pinned
    statement (by name, or a lookup in a map whose every value is one), and the database is called only inside
    _read, with the statement timeout and the statement it was given."""
    tree = ast.parse(_MODULE.read_text())
    for name in _PINNED_MAPS:
        assert all(v.__class__ is str for v in getattr(orders, name).values())
        values = {id(v) for v in getattr(orders, name).values()}
        assert values <= {id(getattr(orders, n)) for n in READ_COLUMNS}, name
    one_wrapper = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "_one")
    wrapper_nodes = {id(n) for n in ast.walk(one_wrapper)}
    # _one is the one-row wrapper of _read: its own `_read(sql, values)` passes on what its caller gave it.
    assert ast.unparse(one_wrapper).count("_read(") == 1
    calls = 0
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or id(node) in wrapper_nodes:
            continue
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr in ("_read", "_one"):
            pytest.fail(f"_read/_one reached through an attribute: {ast.unparse(node)}")
        if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str) and (
                isinstance(func, ast.Name) and func.id in ("_read", "_one")):
            pytest.fail(f"a statement written inline: {ast.unparse(node)}")
        if isinstance(func, ast.Name) and func.id in ("_read", "_one"):
            calls += 1
            first = node.args[0]
            if isinstance(first, ast.Name) and first.id == "sql" and func.id == "_one":
                pytest.fail("_one called with a variable")
            ok = (isinstance(first, ast.Name) and first.id in READ_COLUMNS) or (
                isinstance(first, ast.Subscript) and isinstance(first.value, ast.Name)
                and first.value.id in _PINNED_MAPS)
            assert ok, ast.unparse(node)
    assert calls >= 10
    read_fn = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "_read")
    one_fn = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "_one")
    inside = {id(n) for n in ast.walk(read_fn)}
    db_calls = [n for n in ast.walk(tree) if isinstance(n, ast.Attribute) and n.attr in (
        "fetch_all", "fetch_one", "fetch_val", "execute", "execute_many", "iterate", "transaction")]
    assert db_calls and all(id(n) in inside for n in db_calls), [ast.unparse(n) for n in db_calls]
    assert "database" in ast.unparse(read_fn) and "database" not in ast.unparse(one_fn)
    assert ast.unparse(read_fn).count("database.execute(report._STATEMENT_TIMEOUT_SQL)") == 1
    assert "fetch_all(sql, dict(values))" in ast.unparse(read_fn)


def test_the_open_states_are_each_ledgers_constraint_minus_the_terminal_states():
    root = _MODULE.parent.parent

    def constraint(path, marker):
        text = (root / path).read_text()
        start = text.index(marker)
        body = text[text.index("CHECK (state IN (", start) + len("CHECK (state IN ("):]
        return set(re.findall(r"'([a-z_]+)'", body[: body.index(")")]))

    a2a = constraint("db/migrations/268_a2a_rail_ledger.sql", "CREATE TABLE IF NOT EXISTS a2a_rail_purchases")
    reap = constraint("db/migrations/224_reap_agentic_ledger.sql", "reap_agentic_purchases")
    # No other migration (or a disabled one waiting) changes either ledger's state CHECK.
    for path in sorted((root / "db/migrations").glob("*.sql*")):
        if path.name.startswith(("268_a2a_rail_ledger.", "224_reap_agentic_ledger.")):
            continue
        text = path.read_text().lower()
        for table, constraint_name in (("a2a_rail_purchases", "ck_a2a_rail_purchases_state"),
                                       ("reap_agentic_purchases", "reap_agentic_purchases_state")):
            assert constraint_name not in text, (path.name, constraint_name)
            if table in text:
                assert not re.search(r"check\s*\(\s*state\s+in\b", text), (path.name, table)
    assert set(orders.A2A_OPEN_STATES) == a2a - report.TERMINAL_STATES
    assert set(orders.REAP_OPEN_STATES) == reap - report.TERMINAL_STATES
    for sql, states in ((orders._A2A_HELD_SQL, orders.A2A_OPEN_STATES), (orders._REAP_HELD_SQL, orders.REAP_OPEN_STATES)):
        flat = _flat(sql)
        assert "WHERE r.state IN (" + ", ".join(f"'{s}'" for s in states) + ")" in flat
        assert ":since" not in flat and ":ts" not in flat and "NOT IN" not in flat


def test_the_payment_ids_are_only_compared_never_selected():
    for name in ("_A2A_LIST_SQL", "_A2A_ONE_SQL", "_A2A_HELD_SQL"):
        flat = _flat(getattr(orders, name))
        assert flat.count("payment_method_id") == flat.count("r.card_method_id = r.payment_method_id"), name
        assert "THEN 1 ELSE 0 END AS card_is_current" in flat, name


def test_the_reap_held_predicate_names_only_its_known_columns():
    words = set(re.findall(r"[a-z_]+", re.sub(r"'[^']*'", " ", _held_case(orders._REAP_LIST_SQL))))
    words -= {"case", "when", "state", "in", "and", "is", "not", "null", "substr", "coalesce", "chr", "or"}
    assert words <= _HELD_WORDS, sorted(words - _HELD_WORDS)


def test_the_a2a_operator_close_code_is_the_reports():
    assert orders.report.A2A_OPERATOR_CLOSED_CODE == "operator_confirmed_paid"


# ── the cursor and the search ────────────────────────────────────────────────────────────────


def test_a_cursor_round_trips_and_a_made_up_one_is_refused():
    made = orders.encode_cursor("2026-12-10T01:02:03.000004+00:00", "reap", "rp_1")
    moment, source, row_id = orders.decode_cursor(made)
    assert (moment, source, row_id) == (datetime(2026, 12, 10, 1, 2, 3, 4, tzinfo=timezone.utc), "reap", "rp_1")
    assert orders.decode_cursor(None) is None and orders.decode_cursor("") is None
    for bad in ("junk", orders.encode_cursor("2026-12-10T00:00:00+00:00", "nowhere", "x"),
                orders.encode_cursor("not a time", "a2a", "x"), orders.encode_cursor("2026-12-10T00:00:00Z", "a2a", "")):
        with pytest.raises(ValueError):
            orders.decode_cursor(bad)


def test_each_source_reads_the_rows_that_sort_after_the_cursor():
    window = report.Window(date(2026, 12, 1), date(2026, 12, 10))
    first = orders._cursor_values("a2a", None, window)
    assert first == {"ts": window.until, "tie_mode": 2, "tie_id": ""}
    at = datetime(2026, 12, 5, tzinfo=timezone.utc)
    cursor = (at, "reap", "rp_5")
    # Rows sort by (created_at, rank, id) descending; reap ranks below a2a, above ucp and the legacy table.
    assert orders._cursor_values("a2a", cursor, window) == {"ts": at, "tie_mode": 2, "tie_id": ""}
    assert orders._cursor_values("reap", cursor, window) == {"ts": at, "tie_mode": 0, "tie_id": "rp_5"}
    assert orders._cursor_values("ucp", cursor, window) == {"ts": at, "tie_mode": 1, "tie_id": ""}
    assert orders._cursor_values("integrated_psp", cursor, window) == {"ts": at, "tie_mode": 1, "tie_id": ""}


def test_a_typed_wildcard_is_matched_as_itself():
    assert orders.like_pattern("pp_e9") == "%pp!_e9%"
    assert orders.like_pattern("50%!") == "%50!%!!%"


def test_the_filters_pick_their_sources():
    assert orders._sources_for("all", "any") == orders.SOURCES
    assert orders._sources_for("vic", "any") == ("a2a",)
    assert orders._sources_for("all", "held") == ("a2a", "reap")
    assert orders._sources_for("ucp", "held") == ()
    assert orders._sources_for("all", "handed_to_store") == ("ucp",)
    assert orders._sources_for("all", "refunded") == ("ucp", "integrated_psp"), "rail refunds are not shown yet"


# ── one row per rail ─────────────────────────────────────────────────────────────────────────

_NAMES = {"agent_p": "Partner one"}
_AT = datetime(2026, 12, 9, 6, 0, tzinfo=timezone.utc)


def _a2a(**overrides):
    row = {"id": "pp_1", "agent_id": "agent_p", "state": "completed", "merchant_domain": "brand.example",
           "product_name": "Lip tint", "currency": "usd", "final_total_minor": 2198, "quoted_total_minor": 2100,
           "merchant_order_id": "1001", "last_error_code": None, "write_pending": 0, "card_network": "Visa",
           "card_is_current": 1, "created_at": _AT, "terminal_at": _AT, "parent_id": "ap_1",
           "audit_operator_ref": None}
    row.update(overrides)
    return row


def test_an_a2a_row_takes_its_rail_from_the_paying_cards_network():
    row = orders.a2a_row(_a2a(), _NAMES, frozenset())
    assert (row["rail"], row["state"], row["amount_minor"], row["amount_kind"], row["currency"]) == (
        "vic", "paid", 2198, "final_total", "USD")
    assert row["confirmed_by"] == {"kind": "our_rail", "audited": None, "operator": None}
    assert row["agent"] == {"id": "agent_p", "name": "Partner one", "internal": False}
    assert orders.a2a_row(_a2a(card_network="mastercard"), _NAMES, frozenset())["rail"] == "agent_pay"
    assert orders.a2a_row(_a2a(card_network="amex"), _NAMES, frozenset())["rail"] == "a2a_other"
    assert orders.a2a_row(_a2a(card_is_current=0), _NAMES, frozenset())["rail"] == "a2a_not_recorded"


def test_a_paid_close_by_hand_is_a_person_not_audited_and_a_declined_close_names_the_operator():
    hand = orders.a2a_row(_a2a(last_error_code="operator_confirmed_paid"), _NAMES, frozenset())
    assert hand["confirmed_by"] == {"kind": "person", "audited": False, "operator": None}
    declined = orders.a2a_row(_a2a(state="failed", audit_operator_ref="ops_1"), _NAMES, frozenset())
    assert (declined["state"], declined["confirmed_by"]) == (
        "failed", {"kind": "person", "audited": True, "operator": "ops_1"})


def test_an_open_a2a_row_is_held_by_the_scorecards_rule_or_in_progress():
    from services.payment_orchestration import a2a_rail_worker as worker

    hold = sorted(worker.held_checkout_codes())[0]
    held = orders.a2a_row(_a2a(state="paying", last_error_code=f"checkout:{hold}", final_total_minor=None,
                               terminal_at=None), _NAMES, frozenset())
    assert (held["state"], held["confirmed_by"], held["amount_kind"]) == ("held", None, "quoted_total")
    moving = orders.a2a_row(_a2a(state="quoting", final_total_minor=None, terminal_at=None), _NAMES, frozenset())
    assert moving["state"] == "in_progress"


def test_a_test_purchase_is_marked_by_its_own_id_or_its_parents():
    assert orders.a2a_row(_a2a(), _NAMES, frozenset({"ap_1"}))["is_test"] is True
    assert orders.a2a_row(_a2a(), _NAMES, frozenset({"pp_1"}))["is_test"] is True
    assert orders.a2a_row(_a2a(), _NAMES, frozenset({"other"}))["is_test"] is False


def _handoff(**overrides):
    row = {"handoff_id": "esh_1", "agent_id": "agent_p", "created_at": _AT, "issued_at": _AT,
           "dest_domain": "shop.example.com", "merchant_id": "merch_1", "referral_click_id": "clk_1",
           "quoted_total_minor": "2500", "quoted_currency": "USD", "is_test": 0,
           "referral_click_count": 0, "referral_last_click_at": None, "referral_surface": "find_products_multi",
           "edge_id": None, "edge_order_id": None, "edge_converted_at": None, "edge_created_at": None,
           "edge_currency": None, "edge_gross_cents": None, "edge_refund_cents": None, "edge_rail_sourced": 0}
    row.update(overrides)
    return row


def test_a_handoff_is_handed_to_store_until_the_store_reports_a_sale():
    waiting = orders.ucp_row(_handoff(), _NAMES)
    assert (waiting["state"], waiting["amount_minor"], waiting["amount_kind"], waiting["confirmed_by"]) == (
        "handed_to_store", 2500, "quoted_total", None)
    later = datetime(2026, 12, 9, 7, 0, tzinfo=timezone.utc)
    sold = orders.ucp_row(_handoff(referral_click_count=1, referral_last_click_at=later, edge_id="edge_1",
                                   edge_order_id="#5001", edge_converted_at=later, edge_currency="JPY",
                                   edge_gross_cents=300000), _NAMES)
    assert (sold["state"], sold["amount_minor"], sold["currency"], sold["store_order_id"]) == (
        "store_reported", 3000, "JPY", "#5001"), "the edge holds the total x 100 whatever the currency"
    assert sold["confirmed_by"]["kind"] == "store_report"
    refunded = orders.ucp_row(_handoff(referral_click_count=1, referral_last_click_at=later, edge_id="edge_1",
                                       edge_converted_at=later, edge_currency="USD", edge_gross_cents=2500,
                                       edge_refund_cents=2500), _NAMES)
    assert (refunded["state"], refunded["refunded_minor"]) == ("refunded", 2500)


def test_a_legacy_order_is_marked_and_its_money_is_in_minor_units():
    base = {"id": "ORD_1", "merchant_id": "merch_1", "store_id": None, "psp_used": "stripe", "psp_id": None,
            "agent_id": None, "status": "processing", "payment_status": "paid", "fulfillment_status": None,
            "total": "12.50", "total_refunded": "0", "currency": "USD", "shopify_order_id": None,
            "created_at": _AT, "paid_at": _AT, "shipped_at": None, "delivered_at": None, "cancelled_at": None}
    paid = orders.psp_row(base, _NAMES, frozenset())
    assert (paid["state"], paid["amount_minor"], paid["legacy"], paid["confirmed_by"]["kind"]) == (
        "paid", 1250, True, "psp")
    assert paid["agent"]["id"] == report.NO_AGENT
    yen = orders.psp_row({**base, "total": "1500", "currency": "JPY"}, _NAMES, frozenset())
    assert yen["amount_minor"] == 1500
    assert orders.psp_row({**base, "total_refunded": "12.50"}, _NAMES, frozenset())["state"] == "refunded"
    assert orders.psp_row({**base, "status": "cancelled", "payment_status": "unpaid"}, _NAMES, frozenset())["state"] == "cancelled"
    assert orders.psp_row({**base, "payment_status": "unpaid"}, _NAMES, frozenset())["state"] == "in_progress"


# ── what is answered: an allowlist per shape ────────────────────────────────────────────────

_POISON = "POISON-buyer@example.test"


def _poisoned(row):
    """The row with every buyer column a careless SELECT could bring along, each holding a marker."""
    return {**row, **{column: _POISON for column in _BUYER_COLUMNS}}


def _legacy(**overrides):
    row = {"id": "ORD_1", "merchant_id": "merch_1", "store_id": None, "psp_used": "stripe", "psp_id": None,
           "agent_id": None, "status": "processing", "payment_status": "paid", "fulfillment_status": None,
           "total": "12.50", "total_refunded": "0", "currency": "USD", "shopify_order_id": None,
           "created_at": _AT, "paid_at": _AT, "shipped_at": None, "delivered_at": None, "cancelled_at": None}
    row.update(overrides)
    return row


def _reap(**overrides):
    row = {"id": "rp_1", "agent_id": "agent_p", "state": "completed", "merchant_domain": "brand.example",
           "product_name": "Tint", "currency": "JPY", "final_total_minor": 3000, "quoted_total_minor": 3000,
           "reap_order_id": "r1", "last_error_code": None, "refusal_reason": None, "created_at": _AT,
           "terminal_at": _AT, "held": 0, "audit_operator_ref": None, "parent_id": None}
    row.update(overrides)
    return row


def test_every_row_builder_answers_exactly_its_allowed_keys_and_never_a_buyer_value():
    built = {
        "a2a": orders.a2a_row(_poisoned(_a2a()), _NAMES, frozenset()),
        "reap": orders.reap_row(_poisoned(_reap()), _NAMES, frozenset()),
        "ucp": orders.ucp_row(_poisoned(_handoff()), _NAMES),
        "integrated_psp": orders.psp_row(_poisoned(_legacy()), _NAMES, frozenset()),
    }
    for source, row in built.items():
        assert set(row) == orders.ROW_KEYS[source], (source, sorted(set(row) ^ orders.ROW_KEYS[source]))
        assert set(row["agent"]) == orders.AGENT_KEYS
        if row["confirmed_by"] is not None:
            want = orders.CONFIRMED_BY_KEYS.get(row["confirmed_by"]["kind"], orders.CONFIRMED_BY_DEFAULT_KEYS)
            assert set(row["confirmed_by"]) == want, source
        assert _POISON not in json.dumps(row, default=str), source


# ── text in ──────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("bad", ["a\x00b", "a\x1fb", "a\x7fb", "a\x85b", "a\ud800b"],
                         ids=["nul", "c0", "del", "c1", "lone_surrogate"])
def test_a_control_character_or_a_lone_surrogate_is_refused_without_echoing_it(bad):
    with pytest.raises(ValueError) as caught:
        orders.check_text(bad, "search", max_length=100)
    assert bad not in str(caught.value)
    assert orders.check_text("brand.example 50% ü 漢", "search", max_length=100) == "brand.example 50% ü 漢"
    with pytest.raises(ValueError):
        orders.check_text("x" * 101, "search", max_length=100)


def _reads_nothing(monkeypatch):
    seen = []

    async def fake_read(sql, values):
        seen.append(sql)
        return "ok", []

    monkeypatch.setattr(orders, "_read", fake_read)
    return seen


async def test_bad_text_is_refused_before_any_read(monkeypatch):
    seen = _reads_nothing(monkeypatch)
    window = report.Window(date(2026, 12, 1), date(2026, 12, 10))
    with pytest.raises(ValueError):
        await orders.build_list(window, q="pp\x00")
    with pytest.raises(ValueError):
        await orders.build_list(window, cursor=orders.encode_cursor("2026-12-10T00:00:00+00:00", "a2a", "pp\x00"))
    with pytest.raises(ValueError):
        await orders.build_detail("a2a", "pp\x00")
    with pytest.raises(ValueError):
        await orders.build_detail("a2a", "p" * (orders.MAX_ID_LENGTH + 1))
    assert seen == []


# ── names and the name search ────────────────────────────────────────────────────────────────


async def test_more_agents_than_the_cap_is_truncated_not_ok(monkeypatch):
    asked = {}

    async def fake_read(sql, values):
        asked.update(values)
        return "ok", [{"agent_id": f"agent_{i:05d}", "agent_name": f"N{i}"} for i in range(values["max_rows"])]

    monkeypatch.setattr(orders, "_read", fake_read)
    status, names = await orders._names()
    assert asked["max_rows"] == report.ROW_CAP + 1
    assert (status, len(names)) == ("truncated", report.ROW_CAP)


async def test_a_detail_reads_only_its_own_agent_and_none_for_the_internal_key(monkeypatch):
    from utils.agent_identity import INTERNAL_TRUSTED_AGENT_PREFIX

    asked = []

    async def fake_read(sql, values):
        asked.append((sql, dict(values)))
        return "ok", [{"agent_id": "agent_p ", "agent_name": "Partner one"}]

    monkeypatch.setattr(orders, "_read", fake_read)
    assert await orders._name_of(" agent_p") == ("ok", {"agent_p": "Partner one"})
    assert asked == [(orders._AGENT_NAME_SQL, {"ws": orders._WS, "agent": "agent_p"})]
    asked.clear()
    assert await orders._name_of(INTERNAL_TRUSTED_AGENT_PREFIX + "abc") == ("not_needed", {})
    assert await orders._name_of(None) == ("not_needed", {})
    assert asked == []


def test_the_name_search_sends_caller_identity_keys_and_the_internal_label_finds_the_internal_key():
    from utils.agent_identity import INTERNAL_TRUSTED_AGENT_PREFIX, caller_identity

    names = {"agent_p": "Partner one", INTERNAL_TRUSTED_AGENT_PREFIX: report.INTERNAL_AGENT_LABEL}
    got = orders._search_values("partner", names)
    assert got["q_agents"] == ["agent_p"] and got["agent_prefix"] == INTERNAL_TRUSTED_AGENT_PREFIX
    label = orders._search_values(report.INTERNAL_AGENT_LABEL[:6], {})
    assert label["q_agents"] == [INTERNAL_TRUSTED_AGENT_PREFIX]
    # The SQL side trims with exactly what str.strip() takes off an id.
    stripped = {chr(c) for c in range(0x110000) if f"{chr(c)}x{chr(c)}".strip() == "x"}
    assert set(orders._WS) == stripped
    assert all(caller_identity(f"{ch}agent_p{ch}") == "agent_p" for ch in orders._WS)


# ── the route ────────────────────────────────────────────────────────────────────────────────


@pytest.fixture
def client(monkeypatch):
    from fastapi import FastAPI

    from routes import employee_orders as route
    from utils.auth import get_current_user

    app = FastAPI()
    app.include_router(route.router)
    user = {"sub": "staff_1", "email": "staff@example.test", "role": "admin"}
    app.dependency_overrides[get_current_user] = lambda: dict(user)
    calls = []

    async def fake_list(window, **kwargs):
        calls.append(("list", window, kwargs))
        if kwargs.get("rail") not in orders.RAIL_FILTERS:
            raise ValueError("unknown rail")
        orders.decode_cursor(kwargs.get("cursor"))
        return {"rows": [], "filters": kwargs}

    async def fake_detail(source, order_id):
        calls.append(("detail", source, order_id))
        if order_id == "gone":
            return None
        if order_id == "broken":
            raise LookupError(source)
        return {"order": {"id": order_id, "source": source}}

    monkeypatch.setattr(orders, "build_list", fake_list)
    monkeypatch.setattr(orders, "build_detail", fake_detail)
    monkeypatch.setenv(route.ENABLED_ENV, "true")
    route._reset_for_tests()
    transport = httpx.ASGITransport(app=app)
    yield httpx.AsyncClient(transport=transport, base_url="http://test"), user, calls, monkeypatch, route
    route._reset_for_tests()


async def test_the_routes_are_404_before_any_auth_while_the_flag_is_off(monkeypatch):
    from fastapi import FastAPI

    from routes import employee_orders as route

    app = FastAPI()
    app.include_router(route.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        monkeypatch.setenv(route.ENABLED_ENV, "")
        for path in ("/employee/orders", "/employee/orders/a2a/pp_1"):
            assert (await http.get(path)).status_code == 404
            assert (await http.get(path, headers={"Authorization": "Bearer junk"})).status_code == 404
        monkeypatch.setenv(route.ENABLED_ENV, "true")
        assert (await http.get("/employee/orders")).status_code in (401, 403), "on: auth answers"


async def test_the_routes_are_staff_only_and_need_an_identity(client):
    http, user, calls, _, _ = client
    for role in ("merchant", "agent", "outsourced_support", ""):
        user["role"] = role
        assert (await http.get("/employee/orders")).status_code == 403, role
        assert (await http.get("/employee/orders/a2a/pp_1")).status_code == 403, role
    user["role"] = "admin"
    user.pop("sub")
    user.pop("email")
    assert (await http.get("/employee/orders")).status_code == 403
    assert calls == []


async def test_the_list_passes_its_filters_and_refuses_bad_ones(client):
    http, _, calls, _, _ = client
    got = await http.get("/employee/orders", params={"rail": "vic", "status": "paid", "q": "brand", "limit": 10})
    assert got.status_code == 200
    [(_, window, kwargs)] = calls
    assert kwargs == {"rail": "vic", "status": "paid", "q": "brand", "cursor": None, "limit": 10}
    assert window.days == report.DEFAULT_WINDOW_DAYS
    assert (await http.get("/employee/orders", params={"rail": "paypal"})).status_code == 400
    assert (await http.get("/employee/orders", params={"cursor": "junk"})).status_code == 400
    assert (await http.get("/employee/orders", params={"from": "2026-01-01", "to": "2026-12-01"})).status_code == 400
    assert (await http.get("/employee/orders", params={"limit": 101})).status_code == 422
    assert (await http.get("/employee/orders", params={"q": "x" * 101})).status_code == 422


@pytest.mark.parametrize("params", [{"to": "9999-12-31"}, {"from": "0001-01-01", "to": "0001-01-02"},
                                    {"to": "2026-13-01"}, {"from": "26-1-1"}, {"to": "2026-12-10T00"}],
                         ids=["far_future", "far_past", "no_such_month", "not_a_day", "too_long"])
async def test_a_day_outside_the_years_or_not_a_day_is_refused_and_a_400_does_not_echo_it(client, params):
    """A value past max_length is the framework's 422 (which, like every 422 here, carries the input); every
    400 this route writes has a fixed message."""
    http, _, calls, _, _ = client
    got = await http.get("/employee/orders", params=params)
    assert got.status_code in (400, 422), got.text
    if got.status_code == 400:
        for value in params.values():
            assert value not in got.text
    assert calls == []


async def test_a_nul_in_the_search_or_the_order_id_is_a_400_not_an_outage(monkeypatch):
    from fastapi import FastAPI

    from routes import employee_orders as route
    from utils.auth import get_current_user

    seen = _reads_nothing(monkeypatch)
    app = FastAPI()
    app.include_router(route.router)
    app.dependency_overrides[get_current_user] = lambda: {"sub": "staff_1", "role": "admin"}
    monkeypatch.setenv(route.ENABLED_ENV, "true")
    route._reset_for_tests()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        listed = await http.get("/employee/orders?q=pp%00")
        one = await http.get("/employee/orders/a2a/pp%00")
    route._reset_for_tests()
    assert (listed.status_code, one.status_code) == (400, 400), (listed.text, one.text)
    assert seen == []


async def test_one_order_answers_404_when_missing_and_503_when_its_source_cannot_be_read(client):
    http, _, _, _, _ = client
    assert (await http.get("/employee/orders/reap/rp_1")).json()["order"] == {"id": "rp_1", "source": "reap"}
    assert (await http.get("/employee/orders/nowhere/rp_1")).status_code == 404
    assert (await http.get("/employee/orders/reap/gone")).status_code == 404
    assert (await http.get("/employee/orders/reap/broken")).status_code == 503


async def test_staff_are_limited_per_minute_across_list_and_detail(client):
    http, _, _, _, route = client
    for i in range(route.RATE_LIMIT_PER_MINUTE):
        path = "/employee/orders" if i % 2 else "/employee/orders/a2a/pp_1"
        assert (await http.get(path)).status_code == 200
    assert (await http.get("/employee/orders")).status_code == 429
