"""Direct CPS deals: a merchant's agreement to pay us a share of each sale we send to its stores (employee portal
Phase 4a, reports/employee_portal_phase4_plan_2026_12_10.md). Tables: db/migrations/311_cps_deals.sql.

The rules, each kept by the database as well as here:
- A deal is keyed by STORE DOMAINS (plan decision 5). A domain is held by at most one deal at a time, whatever that
  deal's status, until it is released; ending a deal releases its domains.
- Terms are never edited: a change is a new proposal. A proposal takes effect when a SECOND person approves it
  (plan decision 4); its decided_at is when it comes into force, so a sale keeps the terms in force when it was sent.
  Only the proposer may withdraw it. One proposal at a time per deal.
- Status: draft -> live (needs approved terms and a held domain) <-> paused; any -> ended, which is final.
- Every write leaves an append-only event naming the staff user id that made it, in the same transaction.

No money moves here and nothing is accrued: the ledger is Phase 4b. No buyer data is read or stored.
"""

from __future__ import annotations

import json
import re
import secrets
from datetime import date
from typing import Any, Dict, List, Mapping, Optional

from db.database import database

TABLES = ("cps_deals", "cps_deal_domains", "cps_deal_terms", "cps_deal_terms_decisions", "cps_deal_events")
#: The triggers the tables cannot be trusted without (311): the append-only and row guards.
TRIGGERS = {
    "cps_deals": ("cps_deals_guarded", "cps_deals_no_truncate", "cps_deals_status_checked"),
    "cps_deal_domains": ("cps_deal_domains_guarded", "cps_deal_domains_no_truncate", "cps_deal_domains_dated"),
    "cps_deal_terms": ("cps_deal_terms_immutable", "cps_deal_terms_insert_checked"),
    "cps_deal_terms_decisions": ("cps_deal_terms_decisions_immutable", "cps_deal_terms_decisions_insert_checked",
                                 "cps_deal_terms_decisions_dated"),
    "cps_deal_events": ("cps_deal_events_immutable", "cps_deal_events_insert_checked", "cps_deal_events_dated"),
}

STATUSES = ("draft", "live", "paused", "ended")
BASIS = "item_price_before_tax_and_shipping"
MAX_DOMAINS = 20
MAX_CATEGORY_RATES = 50
MAX_DEALS_LISTED = 500

#: action -> (the statuses it may start from, the status it leaves, the event it records)
TRANSITIONS = {
    "go_live": (("draft",), "live", "went_live"),
    "pause": (("live",), "paused", "paused"),
    "resume": (("paused",), "live", "resumed"),
    "end": (("draft", "live", "paused"), "ended", "ended"),
}
DECISIONS = {"approve": ("approved", "terms_approved"), "reject": ("rejected", "terms_rejected"),
             "withdraw": ("withdrawn", "terms_withdrawn")}


class DealError(Exception):
    """A refusal with an HTTP status and a fixed code. The code never carries a caller's value."""

    def __init__(self, status: int, code: str):
        super().__init__(code)
        self.status = status
        self.code = code


# ── checks on what a caller sends ───────────────────────────────────────────────────────────────────────────────

_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_DOMAIN = re.compile(rf"{_LABEL}(?:\.{_LABEL})+")
_MERCHANT_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_CATEGORY = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_CURRENCY = re.compile(r"[A-Z]{3}")
_ID = {"deal": re.compile(r"cpsd_[0-9a-f]{24}"), "terms": re.compile(r"cpst_[0-9a-f]{24}")}


def normalize_domain(raw: Any) -> str:
    """A store's host as the deal holds it: lower case, no trailing dot, no leading "www.". A URL, a port, a path,
    a user or anything not plain ASCII is refused (a non-ASCII name is sent as its punycode)."""
    if not isinstance(raw, str):
        raise DealError(400, "domain_invalid")
    host = raw.strip().lower().rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    if len(host) > 253 or not host.isascii() or not _DOMAIN.fullmatch(host):
        raise DealError(400, "domain_invalid")
    return host


def normalize_domains(raw: Any) -> List[str]:
    if not isinstance(raw, list) or not raw:
        raise DealError(400, "domains_required")
    if len(raw) > MAX_DOMAINS:
        raise DealError(400, "too_many_domains")
    hosts = [normalize_domain(item) for item in raw]
    if len(set(hosts)) != len(hosts):
        raise DealError(400, "domain_repeated")
    return hosts


def check_display_name(raw: Any) -> str:
    if not isinstance(raw, str):
        raise DealError(400, "display_name_invalid")
    name = raw.strip()
    if not 1 <= len(name) <= 120 or any(not ch.isprintable() for ch in name):
        raise DealError(400, "display_name_invalid")
    return name


def check_id(kind: str, raw: Any) -> str:
    if not isinstance(raw, str) or not _ID[kind].fullmatch(raw):
        raise DealError(404, f"{kind}_not_found")
    return raw


def _bp(raw: Any, code: str) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int) or not 0 <= raw <= 10000:
        raise DealError(400, code)
    return raw


def _days(raw: Any, top: int, code: str) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int) or not 0 <= raw <= top:
        raise DealError(400, code)
    return raw


def validate_terms(body: Mapping[str, Any]) -> Dict[str, Any]:
    """The terms a proposal may carry, checked one by one. Rates are basis points of the basis (10000 = all of
    it); the agent share is basis points of OUR commission."""
    rates = body.get("category_rates") or {}
    if not isinstance(rates, dict) or len(rates) > MAX_CATEGORY_RATES:
        raise DealError(400, "category_rates_invalid")
    for key, value in rates.items():
        if not isinstance(key, str) or not _CATEGORY.fullmatch(key):
            raise DealError(400, "category_rates_invalid")
        _bp(value, "category_rates_invalid")
    basis = body.get("basis", BASIS)
    if basis != BASIS:
        raise DealError(400, "basis_invalid")
    currency = body.get("invoice_currency")
    if not isinstance(currency, str) or not _CURRENCY.fullmatch(currency):
        raise DealError(400, "invoice_currency_invalid")
    return {
        "base_rate_bp": _bp(body.get("base_rate_bp"), "base_rate_bp_invalid"),
        "category_rates": dict(sorted(rates.items())),
        "basis": BASIS,
        "return_window_days": _days(body.get("return_window_days"), 365, "return_window_days_invalid"),
        "invoice_currency": currency,
        "payment_due_days": _days(body.get("payment_due_days"), 180, "payment_due_days_invalid"),
        "agent_share_bp": _bp(body.get("agent_share_bp"), "agent_share_bp_invalid"),
    }


def check_actor(raw: Any) -> str:
    """The staff user id a write is recorded under: never an email (311's CHECKs refuse one too)."""
    actor = str(raw or "").strip()
    if not actor or "@" in actor or len(actor) > 128:
        raise DealError(403, "actor_unrecorded")
    return actor


# ── readiness ───────────────────────────────────────────────────────────────────────────────────────────────────

_READY_SQL = """
SELECT (SELECT COUNT(*) FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
         WHERE n.nspname = 'public' AND c.relkind = 'r' AND c.relname = ANY(CAST(:tables AS TEXT[]))) AS tables,
       (SELECT COUNT(*) FROM pg_catalog.pg_trigger t JOIN pg_catalog.pg_class c ON c.oid = t.tgrelid
         JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
         WHERE n.nspname = 'public' AND NOT t.tgisinternal AND t.tgenabled <> 'D'
           AND c.relname || '.' || t.tgname = ANY(CAST(:triggers AS TEXT[]))) AS triggers
"""


async def deals_ready() -> bool:
    """True only when all five tables exist with every guard trigger enabled (migration 311 applied whole)."""
    wanted = [f"{table}.{name}" for table, names in TRIGGERS.items() for name in names]
    row = await database.fetch_one(_READY_SQL, {"tables": list(TABLES), "triggers": wanted})
    return bool(row) and row["tables"] == len(TABLES) and row["triggers"] == len(wanted)


# ── reads ───────────────────────────────────────────────────────────────────────────────────────────────────────

_DEAL_COLUMNS = ("deal_id, display_name, merchant_id, status, contract_signed_on, created_by, created_at, "
                 "updated_at")
_TERMS_COLUMNS = ("t.terms_id, t.deal_id, t.base_rate_bp, t.category_rates, t.basis, t.return_window_days, "
                  "t.invoice_currency, t.payment_due_days, t.agent_share_bp, t.proposed_by, t.proposed_at, "
                  "d.decision, d.decided_by, d.decided_at")

_LIST_SQL = f"""
SELECT {_DEAL_COLUMNS} FROM public.cps_deals
WHERE (CAST(:status AS TEXT) IS NULL OR status = CAST(:status AS TEXT))
ORDER BY created_at DESC, deal_id DESC
LIMIT :limit
"""
_HELD_DOMAINS_SQL = """
SELECT deal_id, domain FROM public.cps_deal_domains
WHERE released_at IS NULL AND deal_id = ANY(CAST(:ids AS TEXT[]))
ORDER BY deal_id, domain
"""
_ALL_TERMS_SQL = f"""
SELECT {_TERMS_COLUMNS}
FROM public.cps_deal_terms t LEFT JOIN public.cps_deal_terms_decisions d ON d.terms_id = t.terms_id
WHERE t.deal_id = ANY(CAST(:ids AS TEXT[]))
ORDER BY t.deal_id, t.proposed_at, t.terms_id
"""
_ONE_DEAL_SQL = f"SELECT {_DEAL_COLUMNS} FROM public.cps_deals WHERE deal_id = :deal_id"
_DOMAINS_SQL = """
SELECT domain, held_from, released_at FROM public.cps_deal_domains
WHERE deal_id = :deal_id ORDER BY held_from, domain
"""
_EVENTS_SQL = """
SELECT event_id, kind, actor, at, terms_id, domain FROM public.cps_deal_events
WHERE deal_id = :deal_id ORDER BY event_id
"""


def _iso(value: Any) -> Optional[str]:
    return value.isoformat() if value is not None else None


def _terms(row: Mapping[str, Any], in_force: Optional[str]) -> Dict[str, Any]:
    rates = row["category_rates"]
    if isinstance(rates, str):
        rates = json.loads(rates)
    decision = None
    if row["decision"] is not None:
        decision = {"decision": row["decision"], "decided_by": row["decided_by"], "decided_at": _iso(row["decided_at"])}
    return {
        "terms_id": row["terms_id"],
        "base_rate_bp": row["base_rate_bp"],
        "category_rates": rates,
        "basis": row["basis"],
        "return_window_days": row["return_window_days"],
        "invoice_currency": row["invoice_currency"],
        "payment_due_days": row["payment_due_days"],
        "agent_share_bp": row["agent_share_bp"],
        "proposed_by": row["proposed_by"],
        "proposed_at": _iso(row["proposed_at"]),
        "decision": decision,
        "in_force": row["terms_id"] == in_force,
    }


def _in_force(rows: List[Mapping[str, Any]]) -> Optional[str]:
    """The terms in force now: the latest APPROVED proposal, by when it was approved."""
    approved = [r for r in rows if r["decision"] == "approved"]
    if not approved:
        return None
    return max(approved, key=lambda r: (r["decided_at"], r["terms_id"]))["terms_id"]


def _deal(row: Mapping[str, Any]) -> Dict[str, Any]:
    signed = row["contract_signed_on"]
    return {
        "deal_id": row["deal_id"],
        "display_name": row["display_name"],
        "merchant_id": row["merchant_id"],
        "status": row["status"],
        "contract_signed_on": signed.isoformat() if signed is not None else None,
        "created_by": row["created_by"],
        "created_at": _iso(row["created_at"]),
        "updated_at": _iso(row["updated_at"]),
    }


async def list_deals(status: Optional[str] = None) -> Dict[str, Any]:
    if status is not None and status not in STATUSES:
        raise DealError(400, "status_invalid")
    rows = await database.fetch_all(_LIST_SQL, {"status": status, "limit": MAX_DEALS_LISTED + 1})
    truncated = len(rows) > MAX_DEALS_LISTED
    rows = rows[:MAX_DEALS_LISTED]
    ids = [r["deal_id"] for r in rows]
    domains: Dict[str, List[str]] = {i: [] for i in ids}
    terms: Dict[str, List[Mapping[str, Any]]] = {i: [] for i in ids}
    if ids:
        for r in await database.fetch_all(_HELD_DOMAINS_SQL, {"ids": ids}):
            domains[r["deal_id"]].append(r["domain"])
        for r in await database.fetch_all(_ALL_TERMS_SQL, {"ids": ids}):
            terms[r["deal_id"]].append(r)
    deals = []
    for row in rows:
        mine = terms[row["deal_id"]]
        current = _in_force(mine)
        in_force = next((_terms(r, current) for r in mine if r["terms_id"] == current), None)
        deals.append({
            **_deal(row),
            "domains": domains[row["deal_id"]],
            "terms_in_force": in_force,
            "terms_pending": any(r["decision"] is None for r in mine),
        })
    return {"deals": deals, "truncated": truncated}


async def get_deal(deal_id: str) -> Dict[str, Any]:
    deal_id = check_id("deal", deal_id)
    row = await database.fetch_one(_ONE_DEAL_SQL, {"deal_id": deal_id})
    if row is None:
        raise DealError(404, "deal_not_found")
    terms_rows = await database.fetch_all(_ALL_TERMS_SQL, {"ids": [deal_id]})
    current = _in_force(terms_rows)
    return {
        "deal": _deal(row),
        "domains": [{"domain": r["domain"], "held_from": _iso(r["held_from"]), "released_at": _iso(r["released_at"])}
                    for r in await database.fetch_all(_DOMAINS_SQL, {"deal_id": deal_id})],
        "terms": [_terms(r, current) for r in terms_rows],
        "history": [{"kind": r["kind"], "actor": r["actor"], "at": _iso(r["at"]), "terms_id": r["terms_id"],
                     "domain": r["domain"]} for r in await database.fetch_all(_EVENTS_SQL, {"deal_id": deal_id})],
    }


# ── writes: each in one transaction, the deal's row locked, its event written with it ──────────────────────────

_LOCK_SQL = "SELECT deal_id, status FROM public.cps_deals WHERE deal_id = :deal_id FOR UPDATE"
_EVENT_SQL = """
INSERT INTO public.cps_deal_events (deal_id, kind, actor, terms_id, domain)
VALUES (:deal_id, :kind, :actor, :terms_id, :domain)
"""
_INSERT_DEAL_SQL = """
INSERT INTO public.cps_deals (deal_id, display_name, merchant_id, status, contract_signed_on, created_by)
VALUES (:deal_id, :display_name, :merchant_id, 'draft', :contract_signed_on, :actor)
"""
_MERCHANT_SQL = "SELECT 1 AS found FROM public.merchant_onboarding WHERE merchant_id = :merchant_id"
#: Who holds a domain now (any deal, any status but released), read under the deal's lock before inserting; the
#: partial unique index is what makes two racing writers safe.
_HOLDER_SQL = "SELECT deal_id FROM public.cps_deal_domains WHERE domain = :domain AND released_at IS NULL"
_HOLD_SQL = "INSERT INTO public.cps_deal_domains (deal_id, domain) VALUES (:deal_id, :domain)"
_RELEASE_SQL = """
UPDATE public.cps_deal_domains SET released_at = CURRENT_TIMESTAMP
WHERE deal_id = :deal_id AND domain = :domain AND released_at IS NULL
RETURNING domain
"""
_RELEASE_ALL_SQL = """
UPDATE public.cps_deal_domains SET released_at = CURRENT_TIMESTAMP
WHERE deal_id = :deal_id AND released_at IS NULL
RETURNING domain
"""
_PENDING_SQL = """
SELECT t.terms_id FROM public.cps_deal_terms t
WHERE t.deal_id = :deal_id
  AND NOT EXISTS (SELECT 1 FROM public.cps_deal_terms_decisions d WHERE d.terms_id = t.terms_id)
"""
_INSERT_TERMS_SQL = """
INSERT INTO public.cps_deal_terms (terms_id, deal_id, base_rate_bp, category_rates, basis, return_window_days,
    invoice_currency, payment_due_days, agent_share_bp, proposed_by)
VALUES (:terms_id, :deal_id, :base_rate_bp, CAST(:category_rates AS JSONB), :basis, :return_window_days,
    :invoice_currency, :payment_due_days, :agent_share_bp, :actor)
"""
_TERMS_OF_DEAL_SQL = """
SELECT t.terms_id, t.proposed_by, d.decision
FROM public.cps_deal_terms t LEFT JOIN public.cps_deal_terms_decisions d ON d.terms_id = t.terms_id
WHERE t.terms_id = :terms_id AND t.deal_id = :deal_id
"""
_DECIDE_SQL = """
INSERT INTO public.cps_deal_terms_decisions (terms_id, proposed_by, decision, decided_by)
VALUES (:terms_id, :proposed_by, :decision, :actor)
"""
_APPROVED_COUNT_SQL = """
SELECT COUNT(*) AS n FROM public.cps_deal_terms t
JOIN public.cps_deal_terms_decisions d ON d.terms_id = t.terms_id AND d.decision = 'approved'
WHERE t.deal_id = :deal_id
"""
_HELD_COUNT_SQL = """
SELECT COUNT(*) AS n FROM public.cps_deal_domains WHERE deal_id = :deal_id AND released_at IS NULL
"""
_STATUS_SQL = """
UPDATE public.cps_deals SET status = :status, updated_at = CURRENT_TIMESTAMP WHERE deal_id = :deal_id
"""


async def _event(deal_id: str, kind: str, actor: str, terms_id: Optional[str] = None,
                 domain: Optional[str] = None) -> None:
    await database.execute(_EVENT_SQL, {"deal_id": deal_id, "kind": kind, "actor": actor, "terms_id": terms_id,
                                        "domain": domain})


async def _locked(deal_id: str) -> Mapping[str, Any]:
    row = await database.fetch_one(_LOCK_SQL, {"deal_id": deal_id})
    if row is None:
        raise DealError(404, "deal_not_found")
    if row["status"] == "ended":
        raise DealError(409, "deal_ended")
    return row


async def _hold(deal_id: str, domain: str) -> None:
    holder = await database.fetch_one(_HOLDER_SQL, {"domain": domain})
    if holder is not None:
        raise DealError(409, "domain_held_by_another_deal" if holder["deal_id"] != deal_id else "domain_already_held")
    try:
        await database.execute(_HOLD_SQL, {"deal_id": deal_id, "domain": domain})
    except Exception as exc:  # a writer that raced us past the read: the partial unique index refused it
        if exc.__class__.__name__ == "UniqueViolationError":
            raise DealError(409, "domain_held_by_another_deal") from exc
        raise


async def create_deal(actor: Any, body: Mapping[str, Any]) -> Dict[str, Any]:
    actor = check_actor(actor)
    name = check_display_name(body.get("display_name"))
    domains = normalize_domains(body.get("domains"))
    merchant_id = body.get("merchant_id")
    if merchant_id is not None and (not isinstance(merchant_id, str) or not _MERCHANT_ID.fullmatch(merchant_id)):
        raise DealError(400, "merchant_id_invalid")
    signed = body.get("contract_signed_on")
    if signed is not None:
        try:
            signed = date.fromisoformat(signed) if isinstance(signed, str) and len(signed) == 10 else None
        except ValueError:
            signed = None
        if signed is None:
            raise DealError(400, "contract_signed_on_invalid")
    deal_id = "cpsd_" + secrets.token_hex(12)
    async with database.transaction():
        if merchant_id is not None and await database.fetch_one(_MERCHANT_SQL, {"merchant_id": merchant_id}) is None:
            raise DealError(400, "merchant_not_found")
        await database.execute(_INSERT_DEAL_SQL, {"deal_id": deal_id, "display_name": name, "merchant_id": merchant_id,
                                                  "contract_signed_on": signed, "actor": actor})
        await _event(deal_id, "created", actor)
        for domain in domains:
            await _hold(deal_id, domain)
            await _event(deal_id, "domain_added", actor, domain=domain)
    return await get_deal(deal_id)


async def add_domain(actor: Any, deal_id: str, raw_domain: Any) -> Dict[str, Any]:
    actor, deal_id, domain = check_actor(actor), check_id("deal", deal_id), normalize_domain(raw_domain)
    async with database.transaction():
        await _locked(deal_id)
        await _hold(deal_id, domain)
        await _event(deal_id, "domain_added", actor, domain=domain)
    return await get_deal(deal_id)


async def release_domain(actor: Any, deal_id: str, raw_domain: Any) -> Dict[str, Any]:
    actor, deal_id, domain = check_actor(actor), check_id("deal", deal_id), normalize_domain(raw_domain)
    async with database.transaction():
        row = await _locked(deal_id)
        if row["status"] == "live" and (await database.fetch_one(_HELD_COUNT_SQL, {"deal_id": deal_id}))["n"] <= 1:
            # A live deal with no store would accrue nothing while looking live: pause or end it instead.
            raise DealError(409, "live_deal_needs_a_domain")
        if await database.fetch_one(_RELEASE_SQL, {"deal_id": deal_id, "domain": domain}) is None:
            raise DealError(404, "domain_not_held")
        await _event(deal_id, "domain_released", actor, domain=domain)
    return await get_deal(deal_id)


async def propose_terms(actor: Any, deal_id: str, body: Mapping[str, Any]) -> Dict[str, Any]:
    actor, deal_id, terms = check_actor(actor), check_id("deal", deal_id), validate_terms(body)
    terms_id = "cpst_" + secrets.token_hex(12)
    async with database.transaction():
        await _locked(deal_id)
        if await database.fetch_one(_PENDING_SQL, {"deal_id": deal_id}) is not None:
            raise DealError(409, "terms_pending")
        await database.execute(_INSERT_TERMS_SQL, {**terms, "category_rates": json.dumps(terms["category_rates"]),
                                                   "terms_id": terms_id, "deal_id": deal_id, "actor": actor})
        await _event(deal_id, "terms_proposed", actor, terms_id=terms_id)
    return await get_deal(deal_id)


async def decide_terms(actor: Any, deal_id: str, terms_id: str, action: str) -> Dict[str, Any]:
    if action not in DECISIONS:
        raise DealError(400, "decision_invalid")
    actor, deal_id, terms_id = check_actor(actor), check_id("deal", deal_id), check_id("terms", terms_id)
    decision, kind = DECISIONS[action]
    async with database.transaction():
        await _locked(deal_id)
        row = await database.fetch_one(_TERMS_OF_DEAL_SQL, {"terms_id": terms_id, "deal_id": deal_id})
        if row is None:
            raise DealError(404, "terms_not_found")
        if row["decision"] is not None:
            raise DealError(409, "terms_already_decided")
        if decision == "approved" and row["proposed_by"] == actor:
            raise DealError(403, "second_person_required")
        if decision == "withdrawn" and row["proposed_by"] != actor:
            raise DealError(403, "only_the_proposer_withdraws")
        if decision == "rejected" and row["proposed_by"] == actor:
            raise DealError(403, "proposer_withdraws_instead")
        await database.execute(_DECIDE_SQL, {"terms_id": terms_id, "proposed_by": row["proposed_by"],
                                             "decision": decision, "actor": actor})
        await _event(deal_id, kind, actor, terms_id=terms_id)
    return await get_deal(deal_id)


async def change_status(actor: Any, deal_id: str, action: str) -> Dict[str, Any]:
    if action not in TRANSITIONS:
        raise DealError(400, "action_invalid")
    actor, deal_id = check_actor(actor), check_id("deal", deal_id)
    starts, to, kind = TRANSITIONS[action]
    async with database.transaction():
        row = await _locked(deal_id)
        if row["status"] not in starts:
            raise DealError(409, "status_does_not_allow_this")
        if to == "live" and (await database.fetch_one(_APPROVED_COUNT_SQL, {"deal_id": deal_id}))["n"] == 0:
            raise DealError(409, "approved_terms_required")
        if to == "live" and (await database.fetch_one(_HELD_COUNT_SQL, {"deal_id": deal_id}))["n"] == 0:
            raise DealError(409, "domain_required")
        # The status first, then its history entry (311 checks each against the other), then, for an end, the
        # domains it held: a live deal must keep one, an ended deal keeps none.
        await database.execute(_STATUS_SQL, {"deal_id": deal_id, "status": to})
        await _event(deal_id, kind, actor)
        if to == "ended":
            for released in await database.fetch_all(_RELEASE_ALL_SQL, {"deal_id": deal_id}):
                await _event(deal_id, "domain_released", actor, domain=released["domain"])
    return await get_deal(deal_id)
