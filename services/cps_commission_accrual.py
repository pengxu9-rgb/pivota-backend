"""The CPS commission ledger's accrual (employee portal Phase 4b):
one row in public.cps_commission_entries (migration 314) per sale we sent to a store under a live direct CPS deal.

WHICH SALES. A sale counts when, at the moment it was made (`sold_at`), its store's domain was held by a deal, that
deal was live, and terms were in force (approved). It is priced under THOSE terms, once.
    a2a           a2a_rail_purchases, state completed; sold_at = terminal_at. Our rail: we placed it.
    reap          reap_agentic_purchases, state completed; sold_at = terminal_at. Our rail.
    ucp_handoff   a UCP storefront hand-off whose referral click has a converted edge the store reported (not a
                  rail-written edge, which would count an A2A or Reap sale twice); sold_at = the edge's
                  converted_at. The store's report.
Link-out clicks (no hand-off) are not accrued yet: the deal terms carry no click window (plan 4b, named in the
PR). Category rates are stored with the terms but not applied: no rail records a sale's category yet, so every
sale is priced at the base rate (the entry's rate_bp says which rate it got).

THE BASIS is the item price before tax and shipping (plan decision 3), in the sale's own currency:
    a2a, reap   final_total_minor - shipping_minor - tax_minor, when all three are recorded: the items after any
                discount and before tax, whether the store's prices include tax or not (Reap's tax_included, mig
                247: the total then holds the tax once, inside the prices). Reap's live_items_subtotal_minor is not
                used: it is written only when a live quote differed from ours, and it holds the tax when prices do.
    ucp    never known: an edge holds the store's order total, tax and shipping included
When it cannot be told the entry is written with basis_status 'unknown' and no money: shown, never invoiced.
Commission = floor(basis x rate / 10000); the agent's share = floor(commission x share / 10000).

STAGES. A new entry is pending until its return window passes, then approved. Reversed: a refund was reported
(today only the store's report on a hand-off's edge carries one: the protocol rails record no refund yet, said on
the Orders page too), or the sale is a test order (AGENT_ACTIVITY_TEST_PURCHASE_IDS, the list the activity report and the
Orders page use; a sale named there later is reversed then). Invoiced and paid are Phase 4c's.

THE CLOCKS AND THE LOCK, and why each:
    a sale's sold_at          the rail's own stamp (terminal_at, clock_timestamp() when it completed), or the
                              store's report (converted_at) for a hand-off.
    311's dates               held_from, released_at, decided_at, proposed_at and the history's `at`: each is
                              clock_timestamp() read by 311's trigger AFTER its writer locked the deal's row (and,
                              for a hold or a release, the domain), never the writer's and never its transaction's
                              start.
    the run's cutoff          clock_timestamp() read ONCE when the run starts, BEFORE it takes FOR SHARE on every
                              deal row (_HOLD_DEALS_SQL); only sales at or before it are read. A deal date at or
                              before the cutoff was read by a writer that held that deal's row lock before the run
                              asked for it, so the run waited for that writer to finish and its rows are seen. A
                              deal the run could not lock (created by a transaction still open) cannot have gone
                              live before it committed (311: a deal goes live after the transaction that created
                              it), so it earns nothing up to the cutoff. While the run holds the deals nothing about
                              them changes, so 314's INSERT check reads the same deals the run loaded. A deal held
                              longer than RUN_LOCK_TIMEOUT by a writer skips the run (deals_busy); the next run reads
                              every sale with no entry yet, and so does a run after a sale whose own transaction
                              committed late.
    314's "not from the future"  clock_timestamp() at the INSERT (the cutoff keeps a store's report dated ahead out).
    `now` (the run's argument)   the app's clock, for approvals (window_ends_at <= now) and reversal stamps only: it
                              moves an entry's stage, never which terms or deals apply.

DARK: the job (audit_scheduler cps_commission_accrual_daily) is registered paused and also needs
CPS_COMMISSION_ACCRUAL_ENABLED. One run at a time (a transaction-scoped advisory lock); each run is one
transaction, so a failed run leaves nothing half-written. No buyer data is read: tests/test_cps_commission_accrual
pins every column each statement names.
"""

from __future__ import annotations

import logging
import os
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from db.database import database
from services import cps_deals

logger = logging.getLogger(__name__)

ENABLED_ENV = "CPS_COMMISSION_ACCRUAL_ENABLED"
_TRUTHY = frozenset({"1", "true", "yes", "on"})
TABLE = "cps_commission_entries"
#: 314's triggers: {trigger: (its function, its pg_trigger.tgtype)}, each firing always or on origin.
TRIGGERS = {
    "cps_commission_entries_guarded": ("cps_commission_entries_guard", 27),
    "cps_commission_entries_no_truncate": ("cps_commission_entries_guard", 34),
    "cps_commission_entries_insert_checked": ("cps_commission_entries_insert_guard", 7),
}
#: 314's functions and the md5 of each body (tests/test_cps_commission_accrual.py recomputes them from the file).
FUNCTIONS = {
    "cps_commission_entries_guard": "2593a2704d1425ef21ff215a77267fbb",
    "cps_commission_entries_insert_guard": "88578ac036b560837464c6d29201f2d1",
}
#: Every named constraint of 314, as table.name:contype.
CONSTRAINTS = (
    "cps_commission_entries.pk_cps_commission_entries:p",
    "cps_commission_entries.ck_cps_commission_entries_id:c",
    "cps_commission_entries.ck_cps_commission_entries_source_kind:c",
    "cps_commission_entries.ck_cps_commission_entries_source_ref:c",
    "cps_commission_entries.ck_cps_commission_entries_confirmed_by:c",
    "cps_commission_entries.fk_cps_commission_entries_deal:f",
    "cps_commission_entries.ck_cps_commission_entries_agent_id:c",
    "cps_commission_entries.ck_cps_commission_entries_currency:c",
    "cps_commission_entries.ck_cps_commission_entries_basis_status:c",
    "cps_commission_entries.ck_cps_commission_entries_basis_bounds:c",
    "cps_commission_entries.ck_cps_commission_entries_rate:c",
    "cps_commission_entries.ck_cps_commission_entries_commission:c",
    "cps_commission_entries.ck_cps_commission_entries_agent_share_bp:c",
    "cps_commission_entries.ck_cps_commission_entries_agent_share:c",
    "cps_commission_entries.ck_cps_commission_entries_stage:c",
    "cps_commission_entries.ck_cps_commission_entries_reversed_reason:c",
    "cps_commission_entries.uq_cps_commission_entries_sale:u",
    "cps_commission_entries.fk_cps_commission_entries_terms:f",
    "cps_commission_entries.ck_cps_commission_entries_basis:c",
    "cps_commission_entries.ck_cps_commission_entries_arithmetic:c",
    "cps_commission_entries.ck_cps_commission_entries_stage_times:c",
    "cps_commission_entries.ck_cps_commission_entries_unknown_never_billed:c",
    "cps_commission_entries.ck_cps_commission_entries_window:c",
)
BATCH = 500
#: A run WRITES at most this many entries per source per interval, so one run is bounded; the rest wait a day. Only
#: writes count: a sale skipped (a test order, one not counted, one the ledger refused) gets no entry and is read
#: again every run, so a cap on rows READ would let skipped sales crowd out every later sale for good. A written
#: sale is never read again (NOT EXISTS), so each run moves forward.
MAX_WRITTEN_PER_INTERVAL = 5000
#: And at most this many in one run, all sources and deals together. Each entry has its own savepoint in the run's one
#: transaction; past 64 written savepoints the transaction's subtransactions overflow PostgreSQL's per-backend cache,
#: so other sessions read pg_subtrans and deal writers wait (then 409) until the run commits. The cap bounds how long
#: that lasts; written sales are never read again, so the rest are written by the next run.
MAX_WRITTEN_PER_RUN = 5000
#: Only these refusals of ONE row skip that sale (counted "refused"): integrity (23xxx: a check, the foreign key, a
#: duplicate), data (22xxx: a value out of range) and 314's own checks (P0001, RAISE EXCEPTION). Anything else (a lost
#: grant 42501, a missing table, a full disk 53xxx, a cancel 57xxx, a deadlock 40xxx, an internal error XX000, no
#: sqlstate at all) fails the run, so it is seen instead of hiding as "refused" every day. 22000 is not one: asyncpg
#: raises it client-side for an argument it cannot encode, a bug in this module, and its message carries the value.
_REFUSAL_CLASSES = ("23", "22")
_REFUSAL_STATES = ("P0001",)
_NOT_REFUSALS = ("22000",)
_LOCK_KEY = "cps_commission_accrual"
RUN_LOCK_TIMEOUT = "60s"
_RUN_LOCK_TIMEOUT_SQL = f"SET LOCAL lock_timeout = '{RUN_LOCK_TIMEOUT}'"
_LOCK_TIMEOUT_SQL = "SELECT current_setting('lock_timeout') AS timeout"
#: After the hold, lock waits are bounded by the session's lock_timeout but never longer than RUN_LOCK_TIMEOUT: the
#: app sets none (0, wait for ever), and every deal stays held FOR SHARE until the run commits.
_SET_LOCK_TIMEOUT_SQL = (
    "SELECT set_config('lock_timeout', CASE WHEN CAST(CAST(:timeout AS text) AS interval) = interval '0' "
    "OR CAST(CAST(:timeout AS text) AS interval) > CAST(CAST(:cap AS text) AS interval) "
    "THEN CAST(:cap AS text) ELSE CAST(:timeout AS text) END, true) AS timeout"
)
#: Rules or row security on the ledger could drop or hide an INSERT without an error (a DO INSTEAD NOTHING rule).
_LEDGER_REWRITES_SQL = """
SELECT (SELECT COUNT(*) FROM pg_catalog.pg_rewrite r WHERE r.ev_class = c.oid AND r.rulename <> '_RETURN') AS rules,
       (c.relrowsecurity OR c.relforcerowsecurity) AS row_security
FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'public' AND c.relname = 'cps_commission_entries'
"""
_CUTOFF_SQL = "SELECT clock_timestamp() AS cutoff"
_STATEMENT_TIMEOUT_SQL = "SELECT current_setting('statement_timeout') AS timeout"
_NO_STATEMENT_TIMEOUT_SQL = "SET LOCAL statement_timeout = 0"
_SET_STATEMENT_TIMEOUT_SQL = "SELECT set_config('statement_timeout', :timeout, true) AS timeout"
#: Every deal row, held until the run commits: deal writers wait (services/cps_deals.LOCK_TIMEOUT, then 409).
_HOLD_DEALS_SQL = "SELECT deal_id FROM public.cps_deals ORDER BY deal_id FOR SHARE"
_FAR_FUTURE = datetime(9000, 1, 1, tzinfo=timezone.utc)
#: A basis above this (10^12 minor units) is not believed: it is written as unknown, and basis x rate can never
#: overflow 314's BIGINT arithmetic check and fail the whole run.
MAX_BASIS_MINOR = 10 ** 12


def is_enabled() -> bool:
    return str(os.getenv(ENABLED_ENV) or "").strip().lower() in _TRUTHY


# ── readiness ───────────────────────────────────────────────────────────────────────────────────────────────────

async def ledger_ready() -> bool:
    """311 whole (services/cps_deals.deals_ready) AND 314 whole and unweakened, read the way deals_ready reads 311:
    the table; each trigger on its function with its events, firing always or on origin, and no other trigger on it;
    each function's body with its search_path pinned; every named constraint, validated; and no rule or row security
    on the ledger (either could drop or hide an entry without an error)."""
    if not await cps_deals.deals_ready():
        return False
    values = {
        "tables": ["cps_commission_entries"],
        "triggers": [f"cps_commission_entries.{name}={fn}:{tgtype}" for name, (fn, tgtype) in TRIGGERS.items()],
        "functions": [f"{name}={digest}" for name, digest in FUNCTIONS.items()],
        "constraints": list(CONSTRAINTS),
        "held_index": cps_deals.HELD_INDEX_DEF,
    }
    row = await database.fetch_one(cps_deals._READY_SQL, values)
    if not (bool(row) and (row["tables"], row["triggers"], row["all_triggers"], row["functions"], row["constraints"],
                           row["held_index"]) == (1, len(TRIGGERS), len(TRIGGERS), len(FUNCTIONS), len(CONSTRAINTS), 1)):
        return False
    rewrites = await database.fetch_one(_LEDGER_REWRITES_SQL)
    return bool(rewrites) and rewrites["rules"] == 0 and not rewrites["row_security"]


# ── pricing ─────────────────────────────────────────────────────────────────────────────────────────────────────

def item_basis(source_kind: str, row: Mapping[str, Any]) -> Optional[int]:
    """The item price before tax and shipping in minor units, or None when it cannot be told."""
    if source_kind == "ucp_handoff":
        return None
    parts = [row.get(k) for k in ("final_total_minor", "shipping_minor", "tax_minor")]
    if any(not isinstance(p, int) or isinstance(p, bool) for p in parts):
        return None
    final, shipping, tax = parts
    basis = final - shipping - tax
    if final < 0 or shipping < 0 or tax < 0 or basis < 0 or basis > MAX_BASIS_MINOR:
        return None
    return basis


def price(basis: Optional[int], rate_bp: int, share_bp: int) -> Tuple[Optional[int], Optional[int]]:
    """(commission, agent share), each floored to a whole minor unit; (None, None) for an unknown basis. 314's
    ck_cps_commission_entries_arithmetic holds the same two lines."""
    if basis is None:
        return None, None
    commission = (basis * rate_bp) // 10000
    return commission, (commission * share_bp) // 10000


# ── what the deals said, and when ───────────────────────────────────────────────────────────────────────────────

@dataclass
class _Terms:
    terms_id: str
    approved_at: datetime
    base_rate_bp: int
    return_window_days: int
    agent_share_bp: int


@dataclass
class _Deal:
    deal_id: str
    holds: List[Tuple[str, datetime, datetime]] = field(default_factory=list)  # (domain, from, until)
    live: List[Tuple[datetime, datetime]] = field(default_factory=list)
    terms: List[_Terms] = field(default_factory=list)  # oldest approval first

    def terms_at(self, moment: datetime) -> Optional[_Terms]:
        best = None
        for terms in self.terms:
            if terms.approved_at <= moment:
                best = terms
        return best

    def live_at(self, moment: datetime) -> bool:
        return any(start <= moment < end for start, end in self.live)


_DEALS_SQL = "SELECT deal_id FROM public.cps_deals"
_HOLDS_SQL = "SELECT d.deal_id, d.domain, d.held_from, d.released_at FROM public.cps_deal_domains d"
_LIVE_EVENTS_SQL = """
SELECT e.deal_id, e.kind, e.at, e.event_id FROM public.cps_deal_events e
WHERE e.kind IN ('went_live', 'resumed', 'paused', 'ended')
ORDER BY e.deal_id, e.event_id
"""
_APPROVED_SQL = """
SELECT t.deal_id, t.terms_id, t.base_rate_bp, t.return_window_days, t.agent_share_bp, x.decided_at
FROM public.cps_deal_terms t JOIN public.cps_deal_terms_decisions x ON x.terms_id = t.terms_id
WHERE x.decision = 'approved'
ORDER BY t.deal_id, x.decided_at, t.terms_id
"""


def _aware(value: Any) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


async def _load_deals() -> Dict[str, _Deal]:
    deals = {r["deal_id"]: _Deal(r["deal_id"]) for r in await database.fetch_all(_DEALS_SQL)}
    for r in await database.fetch_all(_HOLDS_SQL):
        until = _aware(r["released_at"]) if r["released_at"] is not None else _FAR_FUTURE
        deals[r["deal_id"]].holds.append((r["domain"], _aware(r["held_from"]), until))
    started: Dict[str, Optional[datetime]] = {}
    for r in await database.fetch_all(_LIVE_EVENTS_SQL):
        deal, at = r["deal_id"], _aware(r["at"])
        if r["kind"] in ("went_live", "resumed"):
            started[deal] = at
        elif started.get(deal) is not None:
            deals[deal].live.append((started[deal], at))
            started[deal] = None
    for deal, at in started.items():
        if at is not None:
            deals[deal].live.append((at, _FAR_FUTURE))
    for r in await database.fetch_all(_APPROVED_SQL):
        deals[r["deal_id"]].terms.append(_Terms(r["terms_id"], _aware(r["decided_at"]), r["base_rate_bp"],
                                                r["return_window_days"], r["agent_share_bp"]))
    return deals


def _overlap(spans: Iterable[Tuple[datetime, datetime]], start: datetime, end: datetime):
    for a, b in spans:
        lo, hi = max(a, start), min(b, end)
        if lo < hi:
            yield lo, hi


def intervals(deals: Mapping[str, _Deal]) -> List[Tuple[str, str, datetime, datetime]]:
    """(deal, domain, from, until): when a sale on that domain counts for that deal. A hold, while the deal was
    live, from its first approved terms on. Holds of one domain never overlap (311's index), so neither do these."""
    out = []
    for deal in deals.values():
        if not deal.terms:
            continue
        first_terms = deal.terms[0].approved_at
        for domain, held_from, held_until in deal.holds:
            for lo, hi in _overlap(deal.live, max(held_from, first_terms), held_until):
                out.append((deal.deal_id, domain, lo, hi))
    return sorted(out, key=lambda item: (item[1], item[2]))


# ── the sales: every column each statement names is pinned in the tests ───────────────────────────────────────

#: A store's domain as a deal holds it (services/cps_deals.normalize_domain), in SQL: lower case, trimmed, no
#: trailing dot, no leading "www.". Each row is checked again in Python before it is priced.
_DOMAIN_SQL = "regexp_replace(rtrim(lower(btrim({col})), '.'), '^www[.]', '')"

_A2A_SALES_SQL = f"""
SELECT r.id, r.agent_id, r.merchant_domain, r.currency, r.final_total_minor, r.shipping_minor, r.tax_minor,
       r.terminal_at,
       (SELECT p.id FROM public.agent_purchases p WHERE p.rail = 'a2a' AND p.rail_purchase_id = r.id) AS parent_id
FROM public.a2a_rail_purchases r
WHERE r.state = 'completed' AND r.terminal_at IS NOT NULL
  AND r.terminal_at >= :since AND r.terminal_at < :until
  AND {_DOMAIN_SQL.format(col="r.merchant_domain")} = :domain
  AND (r.terminal_at > :after_at OR (r.terminal_at = :after_at AND r.id COLLATE "C" > :after_id))
  AND NOT EXISTS (SELECT 1 FROM public.cps_commission_entries x WHERE x.source_kind = 'a2a' AND x.source_ref = r.id)
ORDER BY r.terminal_at, r.id COLLATE "C"
LIMIT :batch
"""
_REAP_SALES_SQL = f"""
SELECT r.id, r.agent_id, r.merchant_domain, r.currency, r.final_total_minor, r.shipping_minor, r.tax_minor,
       r.terminal_at,
       (SELECT p.id FROM public.agent_purchases p WHERE p.rail = 'reap' AND p.rail_purchase_id = r.id) AS parent_id
FROM public.reap_agentic_purchases r
WHERE r.state = 'completed' AND r.terminal_at IS NOT NULL
  AND r.terminal_at >= :since AND r.terminal_at < :until
  AND {_DOMAIN_SQL.format(col="r.merchant_domain")} = :domain
  AND (r.terminal_at > :after_at OR (r.terminal_at = :after_at AND r.id COLLATE "C" > :after_id))
  AND NOT EXISTS (SELECT 1 FROM public.cps_commission_entries x WHERE x.source_kind = 'reap' AND x.source_ref = r.id)
ORDER BY r.terminal_at, r.id COLLATE "C"
LIMIT :batch
"""
#: `until` is never past the run's cutoff (the database's clock when the run began), so no statement reads a sale
#: dated after the database's clock (a store's report can be ahead of it): 314 refuses one, and one refused row
#: would stop the whole run.
#: The hand-off's referral click and that click's newest converted edge, by the Orders page's own join, minus
#: test traffic and minus rail-written edges (partner_provenance: an A2A or Reap sale, counted on its rail).
_UCP_EDGE_LATERAL = """
LEFT JOIN public.surface_click_events c
  ON c.click_id = h.context->>'referral_click_id' AND c.agent_id = h.agent_id
 AND COALESCE(CAST(c.context->>'test_traffic' AS TEXT), '') NOT IN ('true', '1')
JOIN LATERAL (
      SELECT e.edge_id, e.converted_at, e.currency, e.refund_amount_cents
        FROM public.commerce_attribution_edges e
       WHERE c.click_id IS NOT NULL AND e.click_id = c.click_id AND e.state = 'converted'
         AND e.converted_at IS NOT NULL
         AND (e.agent_id IS NULL OR e.agent_id = '' OR e.agent_id = h.agent_id)
         AND COALESCE(CAST(e.metadata->>'test_traffic' AS TEXT), '') NOT IN ('true', '1')
         AND e.metadata->'partner_provenance' IS NULL
       ORDER BY e.created_at DESC
       LIMIT 1
) s ON TRUE
"""
_UCP_SALES_SQL = f"""
SELECT h.click_id AS id, h.agent_id, h.dest_domain AS merchant_domain, s.currency, s.converted_at AS terminal_at
FROM public.surface_click_events h
{_UCP_EDGE_LATERAL}
WHERE h.surface = 'ucp_storefront_handoff' AND h.context->>'kind' = 'ucp_storefront_handoff'
  AND COALESCE(CAST(h.context->>'test_traffic' AS TEXT), '') NOT IN ('true', '1')
  AND s.converted_at >= :since AND s.converted_at < :until
  AND {_DOMAIN_SQL.format(col="h.dest_domain")} = :domain
  AND (s.converted_at > :after_at OR (s.converted_at = :after_at AND h.click_id COLLATE "C" > :after_id))
  AND NOT EXISTS (SELECT 1 FROM public.cps_commission_entries x
                   WHERE x.source_kind = 'ucp_handoff' AND x.source_ref = h.click_id)
ORDER BY s.converted_at, h.click_id COLLATE "C"
LIMIT :batch
"""
#: The open hand-off entries whose store has since reported a refund on the same edge (refund_amount_cents: the
#: column the refund writers set, as the activity report and the GMV invoice credits read it).
_UCP_REFUNDED_SQL = f"""
SELECT x.entry_id
FROM public.cps_commission_entries x
JOIN public.surface_click_events h ON h.click_id = x.source_ref
{_UCP_EDGE_LATERAL}
WHERE x.source_kind = 'ucp_handoff' AND x.stage IN ('pending', 'approved')
  AND COALESCE(s.refund_amount_cents, 0) > 0
"""
SALES_SQL = {"a2a": _A2A_SALES_SQL, "reap": _REAP_SALES_SQL, "ucp_handoff": _UCP_SALES_SQL}
CONFIRMED_BY = {"a2a": "our_rail", "reap": "our_rail", "ucp_handoff": "store_report"}

_INSERT_SQL = """
INSERT INTO public.cps_commission_entries (entry_id, source_kind, source_ref, confirmed_by, deal_id, terms_id,
    store_domain, agent_id, sold_at, currency, basis_status, basis_minor, rate_bp, commission_minor,
    agent_share_bp, agent_share_minor, window_ends_at)
VALUES (:entry_id, :source_kind, :source_ref, :confirmed_by, :deal_id, :terms_id, :store_domain, :agent_id,
    :sold_at, :currency, :basis_status, :basis_minor, :rate_bp, :commission_minor, :agent_share_bp,
    :agent_share_minor, :window_ends_at)
ON CONFLICT (source_kind, source_ref) DO NOTHING
RETURNING entry_id
"""
_REVERSE_SQL = """
UPDATE public.cps_commission_entries
SET stage = 'reversed', reversed_at = CAST(:now AS TIMESTAMPTZ), reversed_reason = :reason
WHERE entry_id = ANY(CAST(:ids AS TEXT[])) AND stage IN ('pending', 'approved')
RETURNING entry_id
"""
_TEST_ENTRIES_SQL = """
SELECT x.entry_id FROM public.cps_commission_entries x
WHERE x.stage IN ('pending', 'approved') AND x.source_kind IN ('a2a', 'reap')
  AND (x.source_ref = ANY(CAST(:ids AS TEXT[]))
       OR EXISTS (SELECT 1 FROM public.agent_purchases p
                   WHERE p.rail = x.source_kind AND p.rail_purchase_id = x.source_ref
                     AND p.id = ANY(CAST(:ids AS TEXT[]))))
"""
_APPROVE_SQL = """
UPDATE public.cps_commission_entries SET stage = 'approved', approved_at = CAST(:now AS TIMESTAMPTZ)
WHERE stage = 'pending' AND window_ends_at <= CAST(:now AS TIMESTAMPTZ)
RETURNING entry_id
"""
_LOCK_SQL = "SELECT pg_try_advisory_xact_lock(hashtext(:key)) AS got"


def _currency(raw: Any) -> Optional[str]:
    text = str(raw or "").strip().upper()
    return text if len(text) == 3 and text.isascii() and text.isalpha() else None


def _test_ids() -> frozenset:
    from services.agent_activity_report import test_purchase_ids

    return test_purchase_ids()


def entry_for(source_kind: str, row: Mapping[str, Any], deal: _Deal, domain: str) -> Optional[Dict[str, Any]]:
    """The entry a sale writes, or None when it does not count (no terms or no live deal at its moment, its
    domain is not the deal's, or its currency cannot be read)."""
    try:
        if cps_deals.normalize_domain(row.get("merchant_domain")) != domain:
            return None
    except cps_deals.DealError:
        return None
    sold_at = row.get("terminal_at")
    currency = _currency(row.get("currency"))
    if sold_at is None or currency is None:
        return None
    sold_at = _aware(sold_at)
    terms = deal.terms_at(sold_at)
    if terms is None or not deal.live_at(sold_at):
        return None
    basis = item_basis(source_kind, row)
    commission, share = price(basis, terms.base_rate_bp, terms.agent_share_bp)
    agent = str(row.get("agent_id") or "").strip() or None
    if agent is not None and ("@" in agent or len(agent) > 128):
        agent = None
    return {
        "entry_id": "cpse_" + secrets.token_hex(12),
        "source_kind": source_kind,
        "source_ref": str(row["id"]),
        "confirmed_by": CONFIRMED_BY[source_kind],
        "deal_id": deal.deal_id,
        "terms_id": terms.terms_id,
        "store_domain": domain,
        "agent_id": agent,
        "sold_at": sold_at,
        "currency": currency,
        "basis_status": "known" if basis is not None else "unknown",
        "basis_minor": basis,
        "rate_bp": terms.base_rate_bp,
        "commission_minor": commission,
        "agent_share_bp": terms.agent_share_bp,
        "agent_share_minor": share,
        "window_ends_at": sold_at + timedelta(days=terms.return_window_days),
    }


async def _sales(source_kind: str, domain: str, since: datetime, until: datetime):
    """Every sale in the interval with no entry yet, BATCH at a time by keyset; the caller stops it (it caps writes,
    not reads: see MAX_WRITTEN_PER_INTERVAL)."""
    after_at, after_id = datetime(1970, 1, 1, tzinfo=timezone.utc), ""
    while True:
        rows = await database.fetch_all(SALES_SQL[source_kind], {
            "since": since, "until": until, "domain": domain, "after_at": after_at, "after_id": after_id,
            "batch": BATCH})
        for row in rows:
            yield dict(row)
        if len(rows) < BATCH:
            return
        after_at, after_id = rows[-1]["terminal_at"], str(rows[-1]["id"])


async def run_once(now: Optional[datetime] = None) -> Dict[str, Any]:
    """One accrual run: new sales written pending, test orders and reported refunds reversed, pending entries past
    their window approved. Answers counts only."""
    now = now or datetime.now(timezone.utc)
    summary: Dict[str, Any] = {"written": {k: 0 for k in SALES_SQL}, "unknown_basis": 0, "not_counted": 0,
                               "test_orders_skipped": 0, "refused": 0, "reversed_test_order": 0,
                               "reversed_refund": 0, "approved": 0}
    if not await ledger_ready():
        summary["skipped"] = "ledger_not_set_up"
        return summary
    test_ids = _test_ids()
    phase = {"holding": True}
    try:
        await _run(now, summary, test_ids, phase)
    except Exception as exc:
        if getattr(exc, "sqlstate", None) != "55P03" and exc.__class__.__name__ != "LockNotAvailableError":
            raise
        # deals_busy: a deal writer held a deal past RUN_LOCK_TIMEOUT. lock_busy: a later lock wait ran past the
        # session's own lock_timeout (the run's applies to the hold only).
        summary = {**{k: (0 if not isinstance(v, dict) else {kk: 0 for kk in v}) for k, v in summary.items()},
                   "skipped": "deals_busy" if phase["holding"] else "lock_busy"}
    logger.info("cps_commission_accrual: %s", summary)
    return summary


def is_refusal(exc: BaseException) -> bool:
    """True only for a refusal of this one row (see _REFUSAL_CLASSES); anything else must fail the run."""
    state = getattr(exc, "sqlstate", None)
    return isinstance(state, str) and state not in _NOT_REFUSALS and (
        state in _REFUSAL_STATES or state[:2] in _REFUSAL_CLASSES)


async def _write_entry(entry: Mapping[str, Any], summary: Dict[str, Any]) -> bool:
    """One entry in its own savepoint. A row the ledger refuses (is_refusal: a check, 314's trigger, a bad value)
    skips that sale and the run goes on, logged by the sale's source and ref, the error's class and sqlstate, its
    constraint (None for 314's trigger) and, for 314's own checks (P0001) only, the first line of the message, which
    names the check. Other messages and every DETAIL can carry row values and are not logged. Any other error fails
    the run."""
    try:
        async with database.transaction():
            return await database.fetch_one(_INSERT_SQL, entry) is not None
    except Exception as exc:
        if not is_refusal(exc):
            raise
        summary["refused"] += 1
        logger.warning("cps_commission_accrual: entry refused source=%s ref=%s error=%s sqlstate=%s constraint=%s "
                       "message=%s", entry["source_kind"], entry["source_ref"], exc.__class__.__name__,
                       getattr(exc, "sqlstate", None), getattr(exc, "constraint_name", None),
                       (str(exc).splitlines() or [""])[0][:200] if getattr(exc, "sqlstate", None) == "P0001" else "-")
        return False


async def _run(now: datetime, summary: Dict[str, Any], test_ids, phase: Dict[str, bool]) -> None:
    async with database.transaction():
        if not (await database.fetch_one(_LOCK_SQL, {"key": _LOCK_KEY}))["got"]:
            summary["skipped"] = "another_run"
            return
        # The cutoff, then every deal held, then the deals read (see THE CLOCKS AND THE LOCK above). The run's
        # lock_timeout bounds the hold only; the session's own is put back after it.
        previous_lock = (await database.fetch_one(_LOCK_TIMEOUT_SQL))["timeout"]
        await database.execute(_RUN_LOCK_TIMEOUT_SQL)
        cutoff = _aware((await database.fetch_one(_CUTOFF_SQL))["cutoff"])
        # Only lock_timeout bounds the wait for the deals: a session statement_timeout shorter than it would cancel
        # the wait (57014) and fail the job instead of skipping the run. Put back at once.
        previous = (await database.fetch_one(_STATEMENT_TIMEOUT_SQL))["timeout"]
        await database.execute(_NO_STATEMENT_TIMEOUT_SQL)
        await database.fetch_all(_HOLD_DEALS_SQL)
        await database.fetch_one(_SET_STATEMENT_TIMEOUT_SQL, {"timeout": previous})
        await database.fetch_one(_SET_LOCK_TIMEOUT_SQL, {"timeout": previous_lock, "cap": RUN_LOCK_TIMEOUT})
        phase["holding"] = False
        deals = await _load_deals()
        run_written = 0
        for deal_id, domain, since, until in intervals(deals):
            for source_kind in SALES_SQL:
                sales = _sales(source_kind, domain, since, min(until, now, cutoff))
                written = 0
                try:
                    async for row in sales:
                        if source_kind != "ucp_handoff" and test_ids and (
                                str(row["id"]) in test_ids or str(row.get("parent_id") or "") in test_ids):
                            summary["test_orders_skipped"] += 1
                            continue
                        entry = entry_for(source_kind, row, deals[deal_id], domain)
                        if entry is None:
                            summary["not_counted"] += 1
                            continue
                        if await _write_entry(entry, summary):
                            summary["written"][source_kind] += 1
                            summary["unknown_basis"] += entry["basis_status"] == "unknown"
                            written += 1
                            run_written += 1
                            if written >= MAX_WRITTEN_PER_INTERVAL or run_written >= MAX_WRITTEN_PER_RUN:
                                break
                finally:
                    await sales.aclose()
                if run_written >= MAX_WRITTEN_PER_RUN:
                    summary["capped"] = True
                    break
            if run_written >= MAX_WRITTEN_PER_RUN:
                break
        if test_ids:
            ids = [r["entry_id"] for r in await database.fetch_all(_TEST_ENTRIES_SQL, {"ids": sorted(test_ids)})]
            if ids:
                summary["reversed_test_order"] = len(await database.fetch_all(
                    _REVERSE_SQL, {"ids": ids, "now": now, "reason": "test_order"}))
        refunded = [r["entry_id"] for r in await database.fetch_all(_UCP_REFUNDED_SQL)]
        if refunded:
            summary["reversed_refund"] = len(await database.fetch_all(
                _REVERSE_SQL, {"ids": refunded, "now": now, "reason": "refund_reported"}))
        summary["approved"] = len(await database.fetch_all(_APPROVE_SQL, {"now": now}))


# ── staff reads ─────────────────────────────────────────────────────────────────────────────────────────────────

STAGES = ("pending", "approved", "reversed", "invoiced", "paid")
_SUMMARY_SQL = """
SELECT x.currency, x.stage, x.basis_status, COUNT(*) AS n,
       COALESCE(SUM(x.basis_minor), 0) AS basis_minor, COALESCE(SUM(x.commission_minor), 0) AS commission_minor,
       COALESCE(SUM(x.agent_share_minor), 0) AS agent_share_minor
FROM public.cps_commission_entries x
WHERE (CAST(:deal_id AS TEXT) IS NULL OR x.deal_id = CAST(:deal_id AS TEXT))
GROUP BY x.currency, x.stage, x.basis_status
ORDER BY x.currency, x.stage, x.basis_status
"""
_ENTRIES_SQL = """
SELECT x.entry_id, x.source_kind, x.source_ref, x.confirmed_by, x.terms_id, x.store_domain, x.agent_id, x.sold_at,
       x.currency, x.basis_status, x.basis_minor, x.rate_bp, x.commission_minor, x.agent_share_bp,
       x.agent_share_minor, x.window_ends_at, x.stage, x.approved_at, x.reversed_at, x.reversed_reason
FROM public.cps_commission_entries x
WHERE x.deal_id = :deal_id
  AND (CAST(:stage AS TEXT) IS NULL OR x.stage = CAST(:stage AS TEXT))
  AND (x.sold_at < :before_at OR (x.sold_at = :before_at AND x.entry_id COLLATE "C" < :before_id))
ORDER BY x.sold_at DESC, x.entry_id COLLATE "C" DESC
LIMIT :limit
"""


def _iso(value: Any) -> Optional[str]:
    return _aware(value).isoformat() if value is not None else None


async def summary(deal_id: Optional[str] = None) -> Dict[str, Any]:
    """Per currency, per stage: how many sales and how much money. Unknown-basis sales are counted apart, with
    no money. Never added across currencies."""
    if deal_id is not None:
        deal_id = cps_deals.check_id("deal", deal_id)
    out: Dict[str, Dict[str, Any]] = {}
    for r in await database.fetch_all(_SUMMARY_SQL, {"deal_id": deal_id}):
        cur = out.setdefault(r["currency"], {s: {"sales": 0, "basis_minor": 0, "commission_minor": 0,
                                                  "agent_share_minor": 0, "unknown_basis_sales": 0}
                                             for s in STAGES})
        cell = cur[r["stage"]]
        if r["basis_status"] == "unknown":
            cell["unknown_basis_sales"] += int(r["n"])
        else:
            cell["sales"] += int(r["n"])
            for key in ("basis_minor", "commission_minor", "agent_share_minor"):
                cell[key] += int(r[key])
    return {"deal_id": deal_id, "currencies": out}


def _cursor(raw: Optional[str]) -> Tuple[datetime, str]:
    if not raw:
        return _FAR_FUTURE, "~"
    at, _, entry = raw.partition("|")
    try:
        moment = _aware(datetime.fromisoformat(at))
        cps_deals.check_id("entry", entry)
    except (ValueError, cps_deals.DealError):
        raise cps_deals.DealError(400, "cursor_invalid")
    return moment, entry


async def entries(deal_id: str, stage: Optional[str] = None, cursor: Optional[str] = None,
                  limit: int = 50) -> Dict[str, Any]:
    deal_id = cps_deals.check_id("deal", deal_id)
    if stage is not None and stage not in STAGES:
        raise cps_deals.DealError(400, "stage_invalid")
    before_at, before_id = _cursor(cursor)
    rows = await database.fetch_all(_ENTRIES_SQL, {"deal_id": deal_id, "stage": stage, "before_at": before_at,
                                                   "before_id": before_id, "limit": limit + 1})
    more = len(rows) > limit
    rows = rows[:limit]
    items = [{
        "entry_id": r["entry_id"], "source_kind": r["source_kind"], "source_ref": r["source_ref"],
        "confirmed_by": r["confirmed_by"], "terms_id": r["terms_id"], "store_domain": r["store_domain"],
        "agent_id": r["agent_id"], "sold_at": _iso(r["sold_at"]), "currency": r["currency"],
        "basis_status": r["basis_status"], "basis_minor": r["basis_minor"], "rate_bp": r["rate_bp"],
        "commission_minor": r["commission_minor"], "agent_share_bp": r["agent_share_bp"],
        "agent_share_minor": r["agent_share_minor"], "window_ends_at": _iso(r["window_ends_at"]),
        "stage": r["stage"], "approved_at": _iso(r["approved_at"]), "reversed_at": _iso(r["reversed_at"]),
        "reversed_reason": r["reversed_reason"],
    } for r in rows]
    next_cursor = f"{items[-1]['sold_at']}|{items[-1]['entry_id']}" if more and items else None
    return {"entries": items, "next_cursor": next_cursor}
