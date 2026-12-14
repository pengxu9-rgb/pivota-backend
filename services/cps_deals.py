"""Direct CPS deals: a merchant's agreement to pay us a share of each sale we send to its stores (employee portal
Phase 4a). Tables: db/migrations/311_cps_deals.sql.

The rules, each kept by the database as well as here:
- A deal is keyed by STORE DOMAINS (plan decision 5). A domain is held by at most one deal at a time, whatever that
  deal's status, until it is released; ending a deal releases its domains.
- Terms are never edited: a change is a new proposal. A proposal takes effect when a SECOND person approves it
  (plan decision 4); its decided_at is when it comes into force, so a sale keeps the terms in force when it was sent.
  Only the proposer may withdraw it. One proposal at a time per deal.
- Status: draft -> live (needs approved terms and a held domain) <-> paused; any -> ended, which is final.
- Every write leaves an append-only event naming the staff user id that made it, in the same transaction.
- WHO: every write is recorded under ONE id per person, employees.employee_id. A caller is a Staff: the employee_id
  and membership_id claims of an employee-membership token (routes/employee_cps_deals). Each write proves them in its
  transaction: an active employee membership with that id and an admin role, and an active employees row (311's
  foreign keys and triggers hold the database to the same).
- LOCKS: each write waits at most LOCK_TIMEOUT for its deal (the ledger's run holds every deal while it reads them),
  then answers 409 deal_busy.

No money moves here and nothing is accrued: the ledger is Phase 4b. No buyer data is read or stored.
"""

from __future__ import annotations

import contextlib
import json
import re
import secrets
from datetime import date
from typing import Any, Dict, List, Mapping, Optional

from db.database import database

TABLES = ("cps_deals", "cps_deal_domains", "cps_deal_terms", "cps_deal_terms_decisions", "cps_deal_events")
#: The triggers the tables cannot be trusted without (311): table -> {trigger: (its function, its pg_trigger.tgtype)}.
#: Each must fire always or on origin (tgenabled O or A: not disabled, not replica-only).
TRIGGERS = {
    "cps_deals": {"cps_deals_guarded": ("cps_deals_guard", 31), "cps_deals_no_truncate": ("cps_refuse_mutation", 34),
                  "cps_deals_status_checked": ("cps_deals_status_matches_history", 21)},
    "cps_deal_domains": {"cps_deal_domains_guarded": ("cps_deal_domains_guard", 31),
                         "cps_deal_domains_no_truncate": ("cps_refuse_mutation", 34)},
    "cps_deal_terms": {"cps_deal_terms_immutable": ("cps_refuse_mutation", 58),
                       "cps_deal_terms_insert_checked": ("cps_deal_terms_insert_guard", 7)},
    "cps_deal_terms_decisions": {"cps_deal_terms_decisions_immutable": ("cps_refuse_mutation", 58),
                                 "cps_deal_terms_decisions_insert_checked": ("cps_deal_terms_insert_guard", 7)},
    "cps_deal_events": {"cps_deal_events_immutable": ("cps_refuse_mutation", 58),
                        "cps_deal_events_insert_checked": ("cps_deal_events_insert_guard", 7)},
}
#: 311's functions and the md5 of each body (pg_proc.prosrc: the text between $fn$ and $fn$, the same on every
#: Postgres version). tests/test_cps_deals.py recomputes these from the file.
FUNCTIONS = {
    "cps_refuse_mutation": "6738d523481ae9fa0efd0792f3c45fa8",
    "cps_deals_guard": "6662ef94282f0367e0529bd27ef5b621",
    "cps_deal_domains_guard": "40eab8354eb2c44df97a9d7c7e59a5e6",
    "cps_deal_terms_insert_guard": "5d8f06e02c79231e3c5e047bba69e78e",
    "cps_deal_events_insert_guard": "fa025aba3b8c30a6f451316111f53a73",
    "cps_deals_status_matches_history": "563ff0ad5dbbfc884b64eb808b046e71",
}
#: Every named constraint of 311, as table.name:contype (c check, f foreign key, p primary key, u unique, t trigger).
CONSTRAINTS = (
    "cps_deals.pk_cps_deals:p", "cps_deals.ck_cps_deals_id:c", "cps_deals.ck_cps_deals_display_name:c",
    "cps_deals.ck_cps_deals_merchant_id:c", "cps_deals.ck_cps_deals_status:c", "cps_deals.ck_cps_deals_created_by:c",
    "cps_deals.fk_cps_deals_created_by:f", "cps_deals.cps_deals_status_checked:t",
    "cps_deal_domains.pk_cps_deal_domains:p", "cps_deal_domains.fk_cps_deal_domains_deal:f",
    "cps_deal_domains.ck_cps_deal_domains_domain:c", "cps_deal_domains.ck_cps_deal_domains_released:c",
    "cps_deal_terms.pk_cps_deal_terms:p", "cps_deal_terms.ck_cps_deal_terms_id:c",
    "cps_deal_terms.fk_cps_deal_terms_deal:f", "cps_deal_terms.ck_cps_deal_terms_base_rate:c",
    "cps_deal_terms.ck_cps_deal_terms_category_rates:c", "cps_deal_terms.ck_cps_deal_terms_basis:c",
    "cps_deal_terms.ck_cps_deal_terms_return_window:c", "cps_deal_terms.ck_cps_deal_terms_currency:c",
    "cps_deal_terms.ck_cps_deal_terms_payment_due:c", "cps_deal_terms.ck_cps_deal_terms_agent_share:c",
    "cps_deal_terms.ck_cps_deal_terms_proposed_by:c", "cps_deal_terms.fk_cps_deal_terms_proposed_by:f",
    "cps_deal_terms.uq_cps_deal_terms_proposer:u", "cps_deal_terms.uq_cps_deal_terms_terms_deal:u",
    "cps_deal_terms_decisions.pk_cps_deal_terms_decisions:p",
    "cps_deal_terms_decisions.ck_cps_deal_terms_decisions_decision:c",
    "cps_deal_terms_decisions.ck_cps_deal_terms_decisions_decided_by:c",
    "cps_deal_terms_decisions.fk_cps_deal_terms_decisions_decided_by:f",
    "cps_deal_terms_decisions.fk_cps_deal_terms_decisions_terms:f",
    "cps_deal_terms_decisions.ck_cps_deal_terms_second_person:c",
    "cps_deal_terms_decisions.ck_cps_deal_terms_withdrawn_by_proposer:c",
    "cps_deal_events.pk_cps_deal_events:p", "cps_deal_events.fk_cps_deal_events_deal:f",
    "cps_deal_events.ck_cps_deal_events_kind:c", "cps_deal_events.ck_cps_deal_events_actor:c",
    "cps_deal_events.fk_cps_deal_events_actor:f", "cps_deal_events.fk_cps_deal_events_terms:f",
)
#: The one index a rule rests on: a domain held by one deal at a time.
HELD_INDEX_DEF = "CREATE UNIQUE INDEX uq_cps_deal_domains_held ON public.cps_deal_domains USING btree (domain) " \
                 "WHERE (released_at IS NULL)"
#: Writes are admins' (utils.auth.ADMIN_ROLES; tests/test_cps_deals.py keeps the two equal), proved per write.
WRITE_ROLES = ("super_admin", "admin")
LOCK_TIMEOUT = "5s"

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
#: An all-digit last label: an IPv4 address (an IPv6 one has ":", which _DOMAIN refuses). 311's CHECK has the same.
_NUMERIC_TLD = re.compile(r"\.[0-9]+$")
_MERCHANT_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_CATEGORY = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
#: The ISO 4217 codes an invoice can be in: services/payment_orchestration/checkout_amounts._ISO_4217 without the
#: fund, precious-metal, testing and no-currency codes (tests/test_cps_deals.py keeps the two in step).
NOT_INVOICE_CURRENCIES = frozenset("BOV CHE CHW CLF COU MXV USN UYI UYW XAG XAU XBA XBB XBC XBD XDR XPD XPT XSU XTS "
                                   "XUA XXX".split())
INVOICE_CURRENCIES = frozenset("""
AED AFN ALL AMD ANG AOA ARS AUD AWG AZN BAM BBD BDT BGN BHD BIF BMD BND BOB BRL BSD BTN BWP BYN BZD CAD CDF CHF CLP
CNY COP CRC CUC CUP CVE CZK DJF DKK DOP DZD EGP ERN ETB EUR FJD FKP GBP GEL GHS GIP GMD GNF GTQ GYD HKD HNL HTG HUF
IDR ILS INR IQD IRR ISK JMD JOD JPY KES KGS KHR KMF KPW KRW KWD KYD KZT LAK LBP LKR LRD LSL LYD MAD MDL MGA MKD MMK
MNT MOP MRU MUR MVR MWK MXN MYR MZN NAD NGN NIO NOK NPR NZD OMR PAB PEN PGK PHP PKR PLN PYG QAR RON RSD RUB RWF SAR
SBD SCR SDG SEK SGD SHP SLE SLL SOS SRD SSP STN SVC SYP SZL THB TJS TMT TND TOP TRY TTD TWD TZS UAH UGX USD UYU UZS
VED VES VND VUV WST XAF XCD XCG XOF XPF YER ZAR ZMW ZWG ZWL
""".split())
_ID = {"deal": re.compile(r"cpsd_[0-9a-f]{24}"), "terms": re.compile(r"cpst_[0-9a-f]{24}"),
       "entry": re.compile(r"cpse_[0-9a-f]{24}")}


def normalize_domain(raw: Any) -> str:
    """A store's host as the deal holds it: lower case, no trailing dot, no leading "www." (however many). A URL, a
    port, a path, a user, an IP address or anything not plain ASCII is refused (a non-ASCII name is sent as its
    punycode). ASCII is checked BEFORE lower case: str.lower() turns some non-ASCII letters (the Kelvin sign) into
    ASCII ones."""
    if not isinstance(raw, str) or not raw.isascii():
        raise DealError(400, "domain_invalid")
    host = raw.strip().lower().rstrip(".")
    while host.startswith("www."):
        host = host[4:]
    if len(host) > 253 or not _DOMAIN.fullmatch(host) or _NUMERIC_TLD.search(host):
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
    if not isinstance(currency, str) or currency not in INVOICE_CURRENCIES:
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


class Staff(str):
    """The employees.employee_id a write is recorded under, with the membership_id it was claimed under. A str, so
    it is written and compared as the id itself."""

    membership_id: str

    def __new__(cls, employee_id: str, membership_id: str) -> "Staff":
        self = super().__new__(cls, employee_id)
        self.membership_id = membership_id
        return self


def check_actor(raw: Any) -> "Staff":
    """A Staff of the right shape (never an email; 311's CHECKs refuse one too). Proved in the write's transaction."""
    if not isinstance(raw, Staff) or not isinstance(getattr(raw, "membership_id", None), str):
        raise DealError(403, "actor_unrecorded")
    actor = str(raw)
    if not actor or actor != actor.strip() or "@" in actor or len(actor) > 50 or not raw.membership_id.strip():
        raise DealError(403, "actor_unrecorded")
    return raw


#: The caller's membership, read in the write's transaction: active, an employee one, for this employee id, with an
#: admin role now (a token outlives a demotion), and the employees row active. Both rows are held FOR SHARE until the
#: write commits, so a demotion or deactivation either commits first (and this read sees it) or waits for the write.
_STAFF_SQL = """
SELECT e.employee_id FROM public.auth_memberships m
JOIN public.employees e ON e.employee_id = m.entity_id
WHERE m.membership_id = :membership_id AND m.membership_type = 'employee' AND m.status = 'active'
  AND m.entity_id = :employee_id AND m.role = ANY(CAST(:roles AS TEXT[]))
  AND COALESCE(e.status, 'active') = 'active'
FOR SHARE OF m, e
"""
_LOCK_TIMEOUT_SQL = f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'"


@contextlib.asynccontextmanager
async def _write(staff: "Staff"):
    """One write's transaction: a lock wait bounded by LOCK_TIMEOUT (409 deal_busy beyond it), then the caller
    proved (403 staff_unproven)."""
    try:
        async with database.transaction():
            await database.execute(_LOCK_TIMEOUT_SQL)
            row = await database.fetch_one(_STAFF_SQL, {"membership_id": staff.membership_id,
                                                        "employee_id": str(staff), "roles": list(WRITE_ROLES)})
            if row is None or row["employee_id"] != str(staff):
                raise DealError(403, "staff_unproven")
            yield
    except Exception as exc:
        if getattr(exc, "sqlstate", None) == "55P03" or exc.__class__.__name__ == "LockNotAvailableError":
            raise DealError(409, "deal_busy") from exc
        raise


# ── readiness ───────────────────────────────────────────────────────────────────────────────────────────────────

_READY_SQL = """
SELECT (SELECT COUNT(*) FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
         WHERE n.nspname = 'public' AND c.relkind = 'r' AND c.relname = ANY(CAST(:tables AS TEXT[]))) AS tables,
       (SELECT COUNT(*) FROM pg_catalog.pg_trigger t JOIN pg_catalog.pg_class c ON c.oid = t.tgrelid
         JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
         JOIN pg_catalog.pg_proc p ON p.oid = t.tgfoid JOIN pg_catalog.pg_namespace pn ON pn.oid = p.pronamespace
         WHERE n.nspname = 'public' AND pn.nspname = 'public' AND NOT t.tgisinternal AND t.tgenabled IN ('O', 'A')
           AND c.relname || '.' || t.tgname || '=' || p.proname || ':' || t.tgtype
               = ANY(CAST(:triggers AS TEXT[]))) AS triggers,
       (SELECT COUNT(*) FROM pg_catalog.pg_trigger t JOIN pg_catalog.pg_class c ON c.oid = t.tgrelid
         JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
         WHERE n.nspname = 'public' AND NOT t.tgisinternal
           AND c.relname = ANY(CAST(:tables AS TEXT[]))) AS all_triggers,
       (SELECT COUNT(*) FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
         WHERE n.nspname = 'public' AND NOT p.prosecdef
           AND p.proconfig = CAST(ARRAY['search_path=pg_catalog, pg_temp'] AS TEXT[])
           AND p.proname || '=' || md5(p.prosrc) = ANY(CAST(:functions AS TEXT[]))) AS functions,
       (SELECT COUNT(*) FROM pg_catalog.pg_constraint k JOIN pg_catalog.pg_class c ON c.oid = k.conrelid
         JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
         WHERE n.nspname = 'public' AND k.convalidated
           AND c.relname || '.' || k.conname || ':' || CAST(k.contype AS TEXT) = ANY(CAST(:constraints AS TEXT[]))) AS constraints,
       (SELECT COUNT(*) FROM pg_catalog.pg_index i JOIN pg_catalog.pg_class x ON x.oid = i.indexrelid
         JOIN pg_catalog.pg_namespace n ON n.oid = x.relnamespace
         WHERE n.nspname = 'public' AND x.relname = 'uq_cps_deal_domains_held' AND i.indisunique AND i.indisvalid
           AND pg_catalog.pg_get_indexdef(i.indexrelid) = :held_index) AS held_index
"""


def _ready_values() -> Dict[str, Any]:
    return {
        "tables": list(TABLES),
        "triggers": [f"{table}.{name}={fn}:{tgtype}" for table, named in TRIGGERS.items()
                     for name, (fn, tgtype) in named.items()],
        "functions": [f"{name}={digest}" for name, digest in FUNCTIONS.items()],
        "constraints": list(CONSTRAINTS),
        "held_index": HELD_INDEX_DEF,
    }


async def deals_ready() -> bool:
    """True only when 311 is applied whole and unweakened: all five tables; every guard trigger on its function,
    with its events and firing always (not disabled, not replica-only), and NO other trigger on them (one that fired
    after a guard could rewrite what the guard set); every function's body as written, with its
    search_path pinned; every named constraint, validated; and the held-domain index with its predicate."""
    values = _ready_values()
    row = await database.fetch_one(_READY_SQL, values)
    return bool(row) and (row["tables"], row["triggers"], row["all_triggers"], row["functions"], row["constraints"],
                          row["held_index"]) == (len(TABLES), len(values["triggers"]), len(values["triggers"]),
                                                 len(FUNCTIONS), len(CONSTRAINTS), 1)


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
_MERCHANT_SQL = """
SELECT 1 AS found FROM public.merchant_onboarding
WHERE merchant_id = :merchant_id AND status IS DISTINCT FROM 'deleted'
"""
#: Who holds a domain now (any deal, any status but released), read under the deal's lock before inserting; 311's
#: domain lock and partial unique index are what make two racing writers safe.
_HOLDER_SQL = "SELECT deal_id FROM public.cps_deal_domains WHERE domain = :domain AND released_at IS NULL"
_HOLD_SQL = "INSERT INTO public.cps_deal_domains (deal_id, domain) VALUES (:deal_id, :domain)"
_RELEASE_SQL = """
UPDATE public.cps_deal_domains SET released_at = clock_timestamp()
WHERE deal_id = :deal_id AND domain = :domain AND released_at IS NULL
RETURNING domain
"""
_RELEASE_ALL_SQL = """
UPDATE public.cps_deal_domains SET released_at = clock_timestamp()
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
UPDATE public.cps_deals SET status = :status WHERE deal_id = :deal_id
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
    async with _write(actor):
        if merchant_id is not None and await database.fetch_one(_MERCHANT_SQL, {"merchant_id": merchant_id}) is None:
            raise DealError(400, "merchant_not_found")
        await database.execute(_INSERT_DEAL_SQL, {"deal_id": deal_id, "display_name": name, "merchant_id": merchant_id,
                                                  "contract_signed_on": signed, "actor": actor})
        await _event(deal_id, "created", actor)
        for domain in sorted(domains):  # one order for every writer: two deals' domain locks never cross
            await _hold(deal_id, domain)
            await _event(deal_id, "domain_added", actor, domain=domain)
    return await get_deal(deal_id)


async def add_domain(actor: Any, deal_id: str, raw_domain: Any) -> Dict[str, Any]:
    actor, deal_id, domain = check_actor(actor), check_id("deal", deal_id), normalize_domain(raw_domain)
    async with _write(actor):
        await _locked(deal_id)
        await _hold(deal_id, domain)
        await _event(deal_id, "domain_added", actor, domain=domain)
    return await get_deal(deal_id)


async def release_domain(actor: Any, deal_id: str, raw_domain: Any) -> Dict[str, Any]:
    actor, deal_id, domain = check_actor(actor), check_id("deal", deal_id), normalize_domain(raw_domain)
    async with _write(actor):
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
    async with _write(actor):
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
    async with _write(actor):
        await _locked(deal_id)
        row = await database.fetch_one(_TERMS_OF_DEAL_SQL, {"terms_id": terms_id, "deal_id": deal_id})
        if row is None:
            raise DealError(404, "terms_not_found")
        if row["decision"] is not None:
            raise DealError(409, "terms_already_decided")
        if decision == "approved" and row["proposed_by"].lower() == actor.lower():
            raise DealError(403, "second_person_required")
        if decision == "withdrawn" and row["proposed_by"] != actor:
            raise DealError(403, "only_the_proposer_withdraws")
        if decision == "rejected" and row["proposed_by"].lower() == actor.lower():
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
    async with _write(actor):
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
