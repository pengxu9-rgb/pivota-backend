"""An agent's admission of a seller found live (ADR-033 Amendment 1 and 2): the live checks in the request, the full
checks right after the answer, and the writer of the agent's own rows. Behind routes/internal_seller_admission.py.

WHAT DECIDES. Whether a stored admission lets a seller be shown is ONE function, migration 304's
`seller_may_show(selling_domain, brand_key, market, merchant_id) -> (show, tier, reason)`, which calls migration 303's
`seller_exclusion_for_row` for the exclusion. Nothing here restates either. This module adds only what is the live
lane's own, in the order Amendment 1 and 2 give:

    1-3  exclusion -> held -> withdrawn            seller_may_show; any of them: not shown, nothing written
    4    marketplace host                          held for a person (S5's marketplace list is not built: the known-
                                                   retailer list stands in, as P1's exclusion write already refuses
                                                   those hosts); never shown live, whatever its tier
    5    a served tier already covers it           seller_may_show's `served_tier`: shown, nothing written
    6    this request's live checks                all pass: admitted, a `verified_retailer` row written at once
                                                   (checks_stage 'live', expires decided_at + LIVE_STAGE_TTL);
                                                   one fails: not shown, nothing written;
                                                   one cannot be read: a held row, not shown

  A held or withdrawn row is never shown, even when the live checks pass again (Amendment 2 item 1): the writer never
  gets past step 1-3 for it, and migration 304's insert trigger refuses an agent row while one stands.

THE FULL CHECKS (S3's published legal identity, contact details, shipping and returns policies) are reported by the
gateway after the answer. All found: checks_stage 'full', expires decided_at + AGENT_ADMISSION_MAX_TTL. Any not found:
withdrawn (withdrawn_by 'agent:full_checks'). Any unreadable (and none not found): held.

THE AGENT NEVER TOUCHES A PERSON'S ROW. Every UPDATE here says origin <> 'person', and every write runs in a transaction
marked `pivota.seller_admission_actor = agent`, in which migration 304's triggers refuse an insert or an update of a
person's row. A key a person's live row holds is never written by an agent, whatever its tier.

THE TWO SWITCHES.
  SELLER_ADMISSION_AGENT (env, read per call): off (default; the route answers 404) | report | on.
      report  decides and logs, and writes NOTHING; the answer always says show=false (Amendment 1: report serves
              nothing), with what `on` would have answered beside it.
      on      decides, writes the agent's row, and answers show as decided.
  seller_admission_settings.admission_mode (migration 303, the S12 SELLER_ADMISSION switch, in the database):
      `on` writes only while that mode permits it: ADMISSION_MODES_PERMITTING_AGENT_WRITES ('report', and phase 3's
      'enforce_new' and 'enforce' once 303's CHECK is widened). With admission_mode 'off' (303's default) `on`
      decides but writes nothing, and an admission it cannot write is not shown (reason agent_writes_not_permitted):
      a seller shown live with no record could never be withdrawn by its full checks. A served tier and every refusal
      are answered as decided whatever the mode, since they need no write. Today 303's CHECK allows 'off' and
      'report', so writing is possible once a person sets admission_mode = 'report'.

THE LOG. One line per call: the mode, the decision's reason and action, whether a row was written, and counts of
checks passed, failed and unreadable. Never a domain, a brand, a market or an evidence value.
"""

from __future__ import annotations

import json
import logging
import os
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, AsyncIterator, Dict, List, Mapping, Optional, Sequence, Tuple

import db.database as _db_core
from db.database import database
from services import market_registry
from services.seller_admission import exclusions
from services.seller_admission.brand_key import WILDCARD_BRAND, seller_brand_key
from services.seller_admission.domain import (
    is_international_domain,
    is_seller_suffix,
    is_valid_seller_host,
    seller_registrable_domain,
)

logger = logging.getLogger(__name__)

# ── the switch ─────────────────────────────────────────────────────────────────────────────────────────────

SWITCH = "SELLER_ADMISSION_AGENT"
MODE_OFF = "off"
MODE_REPORT = "report"
MODE_ON = "on"


def agent_mode(env: Optional[Mapping[str, str]] = None) -> str:
    """SELLER_ADMISSION_AGENT, read per call. `report` and `on` are the only on-words; anything else is off."""
    raw = (env if env is not None else os.environ).get(SWITCH)
    value = str(raw or "").strip().lower()
    return value if value in (MODE_REPORT, MODE_ON) else MODE_OFF


#: migration 303's admission_mode values under which `on` may write an agent row (see the module docstring).
ADMISSION_MODES_PERMITTING_AGENT_WRITES = frozenset({"report", "enforce_new", "enforce"})

# ── the record's rules, mirrored from migration 304 ────────────────────────────────────────────────────────

ORIGIN_PERSON = "person"
ORIGIN_LANE_REQUEST = "lane_request"
ORIGIN_COVERAGE_GAP_CHECK = "coverage_gap_check"
ORIGINS = (ORIGIN_PERSON, ORIGIN_LANE_REQUEST, ORIGIN_COVERAGE_GAP_CHECK)
AGENT_ORIGINS = (ORIGIN_LANE_REQUEST, ORIGIN_COVERAGE_GAP_CHECK)

#: The only tier an agent writes (Amendment 1 item 1).
AGENT_TIER = "verified_retailer"
STAGE_LIVE = "live"
STAGE_FULL = "full"

#: The longest an agent's row may stand before it expires: migration 304's CHECK spells the same interval
#: (interval '30 days'), and tests/test_seller_live_admission.py holds the two equal.
AGENT_ADMISSION_MAX_TTL = timedelta(days=30)
#: An admission on the live checks alone, until the full checks report.
LIVE_STAGE_TTL = timedelta(hours=24)
#: Once the full checks passed.
FULL_STAGE_TTL = AGENT_ADMISSION_MAX_TTL

EVIDENCE_MAX_ITEMS = 16
EVIDENCE_MAX_BYTES = 4096

#: The transaction-local setting migration 304's triggers read: while it says `agent`, a person's row is never
#: inserted or updated.
ACTOR_SETTING = "pivota.seller_admission_actor"
ACTOR_AGENT = "agent"

HELD_BY_LIVE_CHECKS = "agent:live_checks"
HELD_BY_FULL_CHECKS = "agent:full_checks"
WITHDRAWN_BY_FULL_CHECKS = "agent:full_checks"

SERVED_TIERS = frozenset({"brand_own", "authorised", "verified_retailer", "established"})

RESULT_PASS = "pass"
RESULT_FAIL = "fail"
RESULT_UNREADABLE = "unreadable"

LIVE_CHECKS = ("store_answered", "currency", "brand_listed", "brand_in_stock")
FULL_CHECKS = ("legal_identity", "contact", "shipping_policy", "returns_policy")

#: Where each live fact was read, at the seller's own UCP door (the gateway's src/services/liveLane/sellerDoorFacts.js).
LIVE_CHECK_SOURCES = {
    "store_answered": "ucp_door.profile",
    "currency": "ucp_door.lookup_catalog",
    "brand_listed": "ucp_door.search_catalog",
    "brand_in_stock": "ucp_door.lookup_catalog",
}
NOT_EXCLUDED_CHECK = "not_excluded"
NOT_EXCLUDED_SOURCE = "seller_admissions"

# The item shape, as migration 304's seller_admission_agent_evidence_ok spells it.
_CHECK_RE = re.compile(r"[a-z][a-z0-9_]{0,47}")
_SOURCE_TOKEN_RE = re.compile(r"[a-z][a-z0-9_.-]{0,63}")
_SOURCE_LINK_RE = re.compile(r"https?://[a-z0-9.-]+(/[A-Za-z0-9._~%/-]*)?")
_SOURCE_LINK_MAX = 512
_READ_AT_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}(T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,6})?Z)?")
_EVIDENCE_KEYS = ("check", "read_at", "result", "source")
_RESULTS = (RESULT_PASS, RESULT_FAIL, RESULT_UNREADABLE)


def source_ok(source: Any) -> bool:
    """A token (`ucp_door.search_catalog`) or an http(s) link with a lower-case host and no user info, port, query or
    fragment, at most 512 characters."""
    if not isinstance(source, str):
        return False
    if _SOURCE_TOKEN_RE.fullmatch(source):
        return True
    return len(source) <= _SOURCE_LINK_MAX and _SOURCE_LINK_RE.fullmatch(source) is not None


def evidence_size(items: Sequence[Mapping[str, Any]]) -> int:
    """The bytes of `items` as Postgres prints a jsonb (', ' and ': ' separators), which is what 304's CHECK
    measures. Key order does not change the size."""
    return len(json.dumps(list(items), separators=(", ", ": "), ensure_ascii=False).encode("utf-8"))


def evidence_ok(items: Any) -> bool:
    """migration 304's seller_admission_agent_evidence_ok, in Python: the writer checks before it writes."""
    if not isinstance(items, (list, tuple)) or len(items) > EVIDENCE_MAX_ITEMS:
        return False
    for item in items:
        if not isinstance(item, Mapping) or tuple(sorted(item)) != _EVIDENCE_KEYS:
            return False
        if not all(isinstance(item[k], str) for k in _EVIDENCE_KEYS):
            return False
        if not _CHECK_RE.fullmatch(item["check"]) or not source_ok(item["source"]):
            return False
        if not _READ_AT_RE.fullmatch(item["read_at"]) or item["result"] not in _RESULTS:
            return False
    return evidence_size(items) <= EVIDENCE_MAX_BYTES


def utc_read_at(value: datetime) -> str:
    """A read time as evidence carries it: UTC, to the second, with a Z."""
    if value.tzinfo is None:
        raise ValueError("read_at must carry a time zone")
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def evidence_item(check: str, source: str, read_at: datetime, result: str) -> Dict[str, str]:
    return {"check": check, "source": source, "read_at": utc_read_at(read_at), "result": result}


def capped_evidence(older: Sequence[Mapping[str, Any]], newer: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """`older` then `newer`, the oldest items dropped until the list fits the caps. `newer` alone always fits."""
    kept = [dict(i) for i in older if isinstance(i, Mapping)] + [dict(i) for i in newer]
    while kept and (len(kept) > EVIDENCE_MAX_ITEMS or evidence_size(kept) > EVIDENCE_MAX_BYTES):
        kept.pop(0)
    return kept


# ── the input ──────────────────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class DoorFacts:
    """What the seller's own UCP door answered in the request. None: the door answered but the fact could not be
    read from its answer."""

    store_answered: bool
    currency: Optional[str]
    brand_listed: Optional[bool]
    brand_in_stock: Optional[bool]
    read_at: datetime


@dataclass(frozen=True)
class FullCheckFact:
    """One full check. found None: it could not be read."""

    found: Optional[bool]
    source: str
    read_at: datetime


@dataclass(frozen=True)
class SellerKey:
    selling_domain: str
    brand_key: str
    market: str


class NoDecision(Exception):
    """Nothing could be decided (the decision function or the record could not be read). The route answers 503 and
    the gateway reads any non-200 as no decision."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _KeyRefused(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def resolve_key(seller_host: str, brand: str, market: str) -> SellerKey:
    """The record key, from P1's own key functions. Raises _KeyRefused with the reason no row may carry it."""
    code = market_registry.normalize_market(market)
    if not re.fullmatch(r"[A-Z]{2}", code) or market_registry.market_or_none(code) is None:
        raise _KeyRefused("unknown_market")
    # P1's own host rules, in P1's order (exclusions.exclusion_key): an international domain, a malformed host, and
    # a public suffix or shared hosting platform given alone are no seller key.
    if is_international_domain(seller_host):
        raise _KeyRefused("international_domain")  # Amendment 3 item 8: its key form is not chosen yet
    if not is_valid_seller_host(seller_host):
        raise _KeyRefused("invalid_host")
    if is_seller_suffix(seller_host):
        raise _KeyRefused("shared_platform_host")
    domain = seller_registrable_domain(seller_host)
    if domain is None:
        raise _KeyRefused("unregistrable_domain")
    brand_key = seller_brand_key(brand)
    if brand_key is None:
        raise _KeyRefused("empty_brand_key")
    if brand_key == WILDCARD_BRAND:  # '*' and ' * ' alike: an agent never writes the wildcard brand
        raise _KeyRefused("wildcard_brand")
    return SellerKey(domain, brand_key, code)


def is_marketplace_stand_in(seller_host: str, key: SellerKey) -> bool:
    """S5's marketplace list is not built: P1's own known-retailer test stands in (the host as given, and its
    registrable domain), exactly as P1's exclusion write uses it."""
    return exclusions._known_retailer(seller_host, exclusions.ExclusionKey(key.selling_domain, key.brand_key))


# ── the checks, pure ───────────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class CheckOutcome:
    result: str  # pass | fail | unreadable
    passed: Tuple[str, ...]
    failed: Tuple[str, ...]
    unreadable: Tuple[str, ...]
    evidence: Tuple[Dict[str, str], ...]


def _outcome(results: Sequence[Tuple[str, str, str]], read_at: datetime) -> CheckOutcome:
    """results: (check, source, result). A failure outranks an unreadable check: a definite no is not a hold."""
    passed = tuple(c for c, _, r in results if r == RESULT_PASS)
    failed = tuple(c for c, _, r in results if r == RESULT_FAIL)
    unreadable = tuple(c for c, _, r in results if r == RESULT_UNREADABLE)
    result = RESULT_FAIL if failed else (RESULT_UNREADABLE if unreadable else RESULT_PASS)
    evidence = tuple(evidence_item(c, s, read_at, r) for c, s, r in results)
    return CheckOutcome(result, passed, failed, unreadable, evidence)


def _tri(value: Optional[bool]) -> str:
    if value is None:
        return RESULT_UNREADABLE
    return RESULT_PASS if value else RESULT_FAIL


def evaluate_live_checks(market: str, facts: DoorFacts) -> CheckOutcome:
    """Amendment 1's live checks from the door's facts: the store answers; its prices are in the market's currency;
    the brand is in its own listings and in stock. When the store did not answer, nothing else was read."""
    expected = market_registry.currency_for(market)
    if not facts.store_answered:
        results = [("store_answered", LIVE_CHECK_SOURCES["store_answered"], RESULT_FAIL)]
        results += [(c, LIVE_CHECK_SOURCES[c], RESULT_UNREADABLE) for c in LIVE_CHECKS[1:]]
        return _outcome(results, facts.read_at)
    if facts.currency is None:
        currency = RESULT_UNREADABLE
    else:
        currency = RESULT_PASS if facts.currency.strip().upper() == expected else RESULT_FAIL
    results = [
        ("store_answered", LIVE_CHECK_SOURCES["store_answered"], RESULT_PASS),
        ("currency", LIVE_CHECK_SOURCES["currency"], currency),
        ("brand_listed", LIVE_CHECK_SOURCES["brand_listed"], _tri(facts.brand_listed)),
        ("brand_in_stock", LIVE_CHECK_SOURCES["brand_in_stock"], _tri(facts.brand_in_stock)),
    ]
    return _outcome(results, facts.read_at)


def evaluate_full_checks(checks: Mapping[str, FullCheckFact]) -> CheckOutcome:
    """S3's full checks. Each check's own source and read time are kept."""
    results = []
    items = []
    for name in FULL_CHECKS:
        fact = checks[name]
        result = _tri(fact.found)
        results.append((name, fact.source, result))
        items.append(evidence_item(name, fact.source, fact.read_at, result))
    outcome = _outcome(results, datetime.now(timezone.utc))
    return CheckOutcome(outcome.result, outcome.passed, outcome.failed, outcome.unreadable, tuple(items))


# ── the decision, pure ─────────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class MayShow:
    """seller_may_show's answer."""

    show: bool
    tier: str
    reason: str


#: seller_may_show reasons that end the decision before anything of the live lane's own: never shown, never written.
STOPPING_REASONS = frozenset({"excluded", "held", "withdrawn", "no_seller_key", "empty_brand_key", "invalid_market"})

ACTION_NONE = "none"
ACTION_ADMIT = "admit"
ACTION_HOLD = "hold"


@dataclass(frozen=True)
class Decision:
    action: str  # none | admit | hold
    show: bool
    tier: str
    reason: str


def decide_live(may: MayShow, *, marketplace: bool, checks: CheckOutcome) -> Decision:
    """Steps 4 to 6 of the module docstring, on top of seller_may_show's steps 1 to 3 and its served tier."""
    if may.reason in STOPPING_REASONS:
        return Decision(ACTION_NONE, False, may.tier, may.reason)
    if may.reason not in ("served_tier", "no_served_tier"):
        return Decision(ACTION_NONE, False, "unverified", "unknown_decision")  # fail closed on a reason not known here
    if marketplace:
        return Decision(ACTION_HOLD, False, "unverified", "marketplace_host")
    if may.reason == "served_tier":
        if may.show and may.tier in SERVED_TIERS:
            return Decision(ACTION_NONE, True, may.tier, "served_tier")
        return Decision(ACTION_NONE, False, "unverified", "unknown_decision")
    if checks.result == RESULT_FAIL:
        return Decision(ACTION_NONE, False, "unverified", "live_check_failed")
    if checks.result == RESULT_UNREADABLE:
        return Decision(ACTION_HOLD, False, "unverified", "live_check_unreadable")
    return Decision(ACTION_ADMIT, True, AGENT_TIER, "live_checks_passed")


FULL_PASSED = "full_checks_passed"
FULL_NOT_FOUND = "full_check_not_found"
FULL_UNREADABLE = "full_check_unreadable"


def decide_full(checks: CheckOutcome) -> str:
    if checks.result == RESULT_FAIL:
        return FULL_NOT_FOUND
    if checks.result == RESULT_UNREADABLE:
        return FULL_UNREADABLE
    return FULL_PASSED


def _named(prefix: str, names: Sequence[str]) -> str:
    return f"{prefix}:{','.join(names)}" if names else prefix


# ── the store ──────────────────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class LiveRow:
    """The live (not withdrawn) row of one exact key."""

    id: int
    origin: str
    tier: str
    checks_stage: Optional[str]
    held: bool
    unexpired: bool
    evidence: Tuple[Dict[str, Any], ...]


_MAY_SHOW_SQL = """
SELECT show, tier, reason
FROM seller_may_show(CAST(:d AS TEXT), CAST(:b AS TEXT), CAST(:m AS TEXT), CAST(:mid AS TEXT))
"""
_ADMISSION_MODE_SQL = "SELECT admission_mode FROM seller_admission_settings WHERE id"
_MARK_AGENT_SQL = "SELECT set_config('pivota.seller_admission_actor', 'agent', true)"
_LIVE_ROW_FOR_UPDATE_SQL = """
SELECT id, origin, tier, checks_stage, held_at IS NOT NULL AS held,
       (expires_at IS NULL OR expires_at > CURRENT_TIMESTAMP) AS unexpired, evidence
FROM seller_admissions
WHERE selling_domain = :d AND brand_key = :b AND market = :m AND withdrawn_at IS NULL
FOR UPDATE
"""
_INSERT_ADMIT_SQL = """
INSERT INTO seller_admissions (
    selling_domain, brand_key, market, tier, origin, checks_stage, evidence, decided_at, expires_at,
    created_at, updated_at
) VALUES (
    :d, :b, :m, 'verified_retailer', :origin, 'live', CAST(:evidence AS JSONB), CURRENT_TIMESTAMP,
    CURRENT_TIMESTAMP + CAST(:ttl AS INTEGER) * INTERVAL '1 second', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
)
RETURNING id
"""
_INSERT_HELD_SQL = """
INSERT INTO seller_admissions (
    selling_domain, brand_key, market, tier, origin, checks_stage, evidence, decided_at, expires_at,
    held_at, held_by, held_reason, created_at, updated_at
) VALUES (
    :d, :b, :m, 'verified_retailer', :origin, 'live', CAST(:evidence AS JSONB), CURRENT_TIMESTAMP,
    CURRENT_TIMESTAMP + CAST(:ttl AS INTEGER) * INTERVAL '1 second', CURRENT_TIMESTAMP, :by, :reason,
    CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
)
RETURNING id
"""
_REFRESH_SQL = """
UPDATE seller_admissions
SET checks_stage = 'live', evidence = CAST(:evidence AS JSONB), decided_at = CURRENT_TIMESTAMP,
    expires_at = CURRENT_TIMESTAMP + CAST(:ttl AS INTEGER) * INTERVAL '1 second', updated_at = CURRENT_TIMESTAMP
WHERE id = :id AND origin <> 'person' AND withdrawn_at IS NULL AND held_at IS NULL
RETURNING id
"""
_HOLD_SQL = """
UPDATE seller_admissions
SET held_at = CURRENT_TIMESTAMP, held_by = :by, held_reason = :reason, evidence = CAST(:evidence AS JSONB),
    updated_at = CURRENT_TIMESTAMP
WHERE id = :id AND origin <> 'person' AND withdrawn_at IS NULL AND held_at IS NULL
RETURNING id
"""
_FULL_SQL = """
UPDATE seller_admissions
SET checks_stage = 'full', evidence = CAST(:evidence AS JSONB), decided_at = CURRENT_TIMESTAMP,
    expires_at = CURRENT_TIMESTAMP + CAST(:ttl AS INTEGER) * INTERVAL '1 second', updated_at = CURRENT_TIMESTAMP
WHERE id = :id AND origin <> 'person' AND withdrawn_at IS NULL AND held_at IS NULL AND checks_stage = 'live'
RETURNING id
"""
_WITHDRAW_SQL = """
UPDATE seller_admissions
SET withdrawn_at = CURRENT_TIMESTAMP, withdrawn_by = :by, withdraw_reason = :reason,
    evidence = CAST(:evidence AS JSONB), updated_at = CURRENT_TIMESTAMP
WHERE id = :id AND origin <> 'person' AND withdrawn_at IS NULL
RETURNING id
"""


def _ttl_seconds(ttl: timedelta) -> int:
    return int(ttl.total_seconds())


def _evidence_list(value: Any) -> Tuple[Dict[str, Any], ...]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return ()
    return tuple(dict(i) for i in value if isinstance(i, Mapping)) if isinstance(value, list) else ()


def _is_unique_violation(exc: Exception) -> bool:
    text = f"{type(exc).__name__} {exc}".lower()
    return "ux_seller_admissions_live_key" in text or "uniqueviolation" in text or "duplicate key" in text


class _Concurrent(Exception):
    """Another writer took the key between the read and the insert."""


class PostgresStore:
    """The record, on Postgres: migration 303 and 304's table and functions. SQLite has neither, so every method
    raises NoDecision there."""

    def _require_postgres(self) -> None:
        if not _db_core.IS_POSTGRES:
            raise NoDecision("decision_function_unavailable")

    async def database_keys_disagree(self, seller_host: str, brand: str, key: SellerKey) -> bool:
        self._require_postgres()
        mismatch = await exclusions._database_keys_agree(
            seller_host, brand, exclusions.ExclusionKey(key.selling_domain, key.brand_key))
        return bool(mismatch)

    async def admission_mode(self) -> Optional[str]:
        self._require_postgres()
        row = await database.fetch_one(_ADMISSION_MODE_SQL)
        return str(row["admission_mode"]) if row else None

    async def may_show(self, key: SellerKey) -> MayShow:
        self._require_postgres()
        row = await database.fetch_one(
            _MAY_SHOW_SQL, {"d": key.selling_domain, "b": key.brand_key, "m": key.market, "mid": None})
        if row is None:
            raise NoDecision("decision_function_unavailable")
        return MayShow(bool(row["show"]), str(row["tier"]), str(row["reason"]))

    @asynccontextmanager
    async def agent_transaction(self) -> AsyncIterator[None]:
        self._require_postgres()
        async with database.transaction():
            await database.fetch_val(_MARK_AGENT_SQL)
            yield

    async def live_row_for_update(self, key: SellerKey) -> Optional[LiveRow]:
        row = await database.fetch_one(
            _LIVE_ROW_FOR_UPDATE_SQL, {"d": key.selling_domain, "b": key.brand_key, "m": key.market})
        if row is None:
            return None
        r = dict(row)
        return LiveRow(int(r["id"]), str(r["origin"]), str(r["tier"]), r["checks_stage"], bool(r["held"]),
                       bool(r["unexpired"]), _evidence_list(r["evidence"]))

    async def _insert(self, sql: str, values: Dict[str, Any]) -> int:
        try:
            return int(await database.fetch_val(sql, values))
        except Exception as exc:  # noqa: BLE001 - only the live-key race is ours to name; anything else propagates
            if _is_unique_violation(exc):
                raise _Concurrent() from exc
            raise

    async def insert_admitted(self, key: SellerKey, origin: str, evidence: Sequence[Mapping[str, Any]]) -> int:
        return await self._insert(_INSERT_ADMIT_SQL, {
            "d": key.selling_domain, "b": key.brand_key, "m": key.market, "origin": origin,
            "evidence": json.dumps(list(evidence)), "ttl": _ttl_seconds(LIVE_STAGE_TTL)})

    async def insert_held(self, key: SellerKey, origin: str, evidence: Sequence[Mapping[str, Any]], *, by: str,
                          reason: str) -> int:
        return await self._insert(_INSERT_HELD_SQL, {
            "d": key.selling_domain, "b": key.brand_key, "m": key.market, "origin": origin,
            "evidence": json.dumps(list(evidence)), "ttl": _ttl_seconds(LIVE_STAGE_TTL), "by": by, "reason": reason})

    async def refresh_live(self, row_id: int, evidence: Sequence[Mapping[str, Any]]) -> bool:
        return await database.fetch_val(_REFRESH_SQL, {
            "id": row_id, "evidence": json.dumps(list(evidence)), "ttl": _ttl_seconds(LIVE_STAGE_TTL)}) is not None

    async def hold(self, row_id: int, evidence: Sequence[Mapping[str, Any]], *, by: str, reason: str) -> bool:
        return await database.fetch_val(_HOLD_SQL, {
            "id": row_id, "evidence": json.dumps(list(evidence)), "by": by, "reason": reason}) is not None

    async def set_full(self, row_id: int, evidence: Sequence[Mapping[str, Any]]) -> bool:
        return await database.fetch_val(_FULL_SQL, {
            "id": row_id, "evidence": json.dumps(list(evidence)), "ttl": _ttl_seconds(FULL_STAGE_TTL)}) is not None

    async def withdraw(self, row_id: int, evidence: Sequence[Mapping[str, Any]], *, by: str, reason: str) -> bool:
        return await database.fetch_val(_WITHDRAW_SQL, {
            "id": row_id, "evidence": json.dumps(list(evidence)), "by": by, "reason": reason}) is not None


def default_store() -> PostgresStore:
    return PostgresStore()


# ── the runs ───────────────────────────────────────────────────────────────────────────────────────────────


def _log(kind: str, mode: str, reason: str, action: str, written: bool, checks: Optional[CheckOutcome]) -> None:
    # Counts and decision reasons only: never a domain, a brand, a market or an evidence value.
    logger.info(
        "seller_agent_admission: kind=%s mode=%s reason=%s action=%s written=%d "
        "checks_passed=%d checks_failed=%d checks_unreadable=%d",
        kind, mode, reason, action, int(written),
        len(checks.passed) if checks else 0, len(checks.failed) if checks else 0,
        len(checks.unreadable) if checks else 0,
    )


def _answer(mode: str, show: bool, tier: str, reason: str, checks_stage: Optional[str], *, written: bool,
            would: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    out: Dict[str, Any] = {"show": show, "tier": tier, "reason": reason, "checks_stage": checks_stage,
                           "mode": mode, "written": written}
    if would is not None:
        out["would"] = would
    return out


def _report_answer(decided: Dict[str, Any]) -> Dict[str, Any]:
    """`report` serves nothing: show is false, and what `on` would have answered is beside it."""
    would = {k: decided[k] for k in ("show", "tier", "reason", "checks_stage")}
    return _answer(MODE_REPORT, False, decided["tier"], "report_only", None, written=False, would=would)


async def _writes_permitted(store: Any) -> bool:
    try:
        mode = await store.admission_mode()
    except NoDecision:
        raise
    except Exception:  # noqa: BLE001 - an unreadable setting permits nothing
        logger.warning("seller_agent_admission: the admission setting could not be read")
        return False
    return mode in ADMISSION_MODES_PERMITTING_AGENT_WRITES


async def run_live_admission(
    *,
    mode: str,
    seller_host: str,
    brand: str,
    market: str,
    facts: DoorFacts,
    origin: str = ORIGIN_LANE_REQUEST,
    store: Any = None,
) -> Dict[str, Any]:
    """Decide one seller found live; in `on`, write the agent's row. Raises NoDecision when nothing can be decided."""
    if mode not in (MODE_REPORT, MODE_ON):
        raise ValueError("the agent admission is off")
    if origin not in AGENT_ORIGINS:
        raise ValueError("an agent row's origin is never 'person'")
    store = store or default_store()
    try:
        key = resolve_key(seller_host, brand, market)
    except _KeyRefused as refused:
        _log("live", mode, refused.reason, ACTION_NONE, False, None)
        decided = _answer(mode, False, "unverified", refused.reason, None, written=False)
        return _report_answer(decided) if mode == MODE_REPORT else decided
    if await store.database_keys_disagree(seller_host, brand, key):
        _log("live", mode, "key_mismatch_database", ACTION_NONE, False, None)
        decided = _answer(mode, False, "unverified", "key_mismatch_database", None, written=False)
        return _report_answer(decided) if mode == MODE_REPORT else decided

    checks = evaluate_live_checks(key.market, facts)
    marketplace = is_marketplace_stand_in(seller_host, key)

    if mode == MODE_REPORT:
        decision = decide_live(await store.may_show(key), marketplace=marketplace, checks=checks)
        _log("live", mode, decision.reason, decision.action, False, checks)
        return _report_answer(_answer(MODE_ON, decision.show, decision.tier, decision.reason,
                                      STAGE_LIVE if decision.action == ACTION_ADMIT else None, written=False))
    if not await _writes_permitted(store):
        decision = decide_live(await store.may_show(key), marketplace=marketplace, checks=checks)
        if decision.action == ACTION_ADMIT:
            # An admission that cannot be written is not shown: its full checks could never withdraw it.
            _log("live", mode, "agent_writes_not_permitted", decision.action, False, checks)
            return _answer(MODE_ON, False, "unverified", "agent_writes_not_permitted", None, written=False)
        _log("live", mode, decision.reason, decision.action, False, checks)
        return _answer(MODE_ON, decision.show, decision.tier, decision.reason, None, written=False)

    decision = None
    try:
        async with store.agent_transaction():
            decision = decide_live(await store.may_show(key), marketplace=marketplace, checks=checks)
            answer = await _apply_live(store, key, origin, decision, checks)
    except _Concurrent:
        _log("live", mode, "concurrent_write", decision.action if decision else ACTION_NONE, False, checks)
        return _answer(MODE_ON, False, "unverified", "concurrent_write", None, written=False)
    _log("live", mode, answer["reason"], decision.action, answer["written"], checks)
    return answer


async def _apply_live(store: Any, key: SellerKey, origin: str, decision: Decision,
                      checks: CheckOutcome) -> Dict[str, Any]:
    if decision.action == ACTION_NONE:
        return _answer(MODE_ON, decision.show, decision.tier, decision.reason, None, written=False)
    row = await store.live_row_for_update(key)
    if row is not None and row.origin == ORIGIN_PERSON:
        # A person's live row holds this key: the agent never writes it, whatever its tier.
        return _answer(MODE_ON, False, "unverified", "person_record_stands", None, written=False)
    if row is not None and row.held:
        return _answer(MODE_ON, False, row.tier, "held", None, written=False)

    if decision.action == ACTION_HOLD:
        reason = "marketplace_host" if decision.reason == "marketplace_host" else _named(
            "live_check_unreadable", checks.unreadable)
        evidence = list(checks.evidence)
        if decision.reason == "marketplace_host":
            evidence = [evidence_item("marketplace_host", "known_retailer_list", checks_read_at(checks), RESULT_FAIL)]
        if row is None:
            await store.insert_held(key, origin, evidence, by=HELD_BY_LIVE_CHECKS, reason=reason)
            return _answer(MODE_ON, False, "unverified", decision.reason, None, written=True)
        held = await store.hold(row.id, capped_evidence(row.evidence, evidence), by=HELD_BY_LIVE_CHECKS, reason=reason)
        return _answer(MODE_ON, False, "unverified", decision.reason, None, written=held)

    # ACTION_ADMIT
    evidence = list(checks.evidence) + [
        evidence_item(NOT_EXCLUDED_CHECK, NOT_EXCLUDED_SOURCE, checks_read_at(checks), RESULT_PASS)]
    if row is None:
        await store.insert_admitted(key, origin, evidence)
        return _answer(MODE_ON, True, AGENT_TIER, decision.reason, STAGE_LIVE, written=True)
    if row.unexpired:
        # Another request admitted it between seller_may_show and this lock: it is served.
        return _answer(MODE_ON, True, row.tier, "served_tier", row.checks_stage, written=False)
    refreshed = await store.refresh_live(row.id, evidence)
    if not refreshed:
        return _answer(MODE_ON, False, "unverified", "not_written", None, written=False)
    return _answer(MODE_ON, True, AGENT_TIER, decision.reason, STAGE_LIVE, written=True)


def checks_read_at(checks: CheckOutcome) -> datetime:
    """The read time the checks carry (all of a live run's items share it)."""
    first = checks.evidence[0]["read_at"] if checks.evidence else None
    if first:
        return datetime.strptime(first, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc)


async def run_full_checks(
    *,
    mode: str,
    seller_host: str,
    brand: str,
    market: str,
    checks: Mapping[str, FullCheckFact],
    store: Any = None,
) -> Dict[str, Any]:
    """The full checks after the answer, on the agent's live row of this key; in `on`, write the outcome."""
    if mode not in (MODE_REPORT, MODE_ON):
        raise ValueError("the agent admission is off")
    store = store or default_store()
    try:
        key = resolve_key(seller_host, brand, market)
    except _KeyRefused as refused:
        _log("full", mode, refused.reason, ACTION_NONE, False, None)
        decided = _answer(mode, False, "unverified", refused.reason, None, written=False)
        return _report_answer(decided) if mode == MODE_REPORT else decided
    if await store.database_keys_disagree(seller_host, brand, key):
        _log("full", mode, "key_mismatch_database", ACTION_NONE, False, None)
        decided = _answer(mode, False, "unverified", "key_mismatch_database", None, written=False)
        return _report_answer(decided) if mode == MODE_REPORT else decided

    outcome = evaluate_full_checks(checks)
    verdict = decide_full(outcome)
    planned = {
        FULL_PASSED: _answer(MODE_ON, True, AGENT_TIER, FULL_PASSED, STAGE_FULL, written=False),
        FULL_NOT_FOUND: _answer(MODE_ON, False, AGENT_TIER, FULL_NOT_FOUND, None, written=False),
        FULL_UNREADABLE: _answer(MODE_ON, False, AGENT_TIER, FULL_UNREADABLE, None, written=False),
    }[verdict]
    if mode == MODE_REPORT:
        _log("full", mode, verdict, verdict, False, outcome)
        return _report_answer(planned)
    if not await _writes_permitted(store):
        _log("full", mode, "agent_writes_not_permitted", verdict, False, outcome)
        return _answer(MODE_ON, False, "unverified", "agent_writes_not_permitted", None, written=False)

    async with store.agent_transaction():
        row = await store.live_row_for_update(key)
        answer = await _apply_full(store, row, verdict, outcome, planned)
    _log("full", mode, answer["reason"], verdict, answer["written"], outcome)
    return answer


async def _apply_full(store: Any, row: Optional[LiveRow], verdict: str, outcome: CheckOutcome,
                      planned: Dict[str, Any]) -> Dict[str, Any]:
    if row is None:
        return _answer(MODE_ON, False, "unverified", "no_agent_record", None, written=False)
    if row.origin == ORIGIN_PERSON:
        return _answer(MODE_ON, False, "unverified", "person_record_stands", None, written=False)
    if row.held:
        return _answer(MODE_ON, False, row.tier, "held", None, written=False)
    if not row.unexpired:
        return _answer(MODE_ON, False, "unverified", "record_expired", None, written=False)
    evidence = capped_evidence(row.evidence, outcome.evidence)
    if verdict == FULL_PASSED:
        if row.checks_stage == STAGE_FULL:
            return _answer(MODE_ON, True, row.tier, "already_full", STAGE_FULL, written=False)
        written = await store.set_full(row.id, evidence)
        return {**planned, "written": written} if written else _answer(
            MODE_ON, False, "unverified", "not_written", None, written=False)
    if verdict == FULL_NOT_FOUND:
        written = await store.withdraw(row.id, evidence, by=WITHDRAWN_BY_FULL_CHECKS,
                                       reason=_named(FULL_NOT_FOUND, outcome.failed))
        return {**planned, "written": written}
    written = await store.hold(row.id, evidence, by=HELD_BY_FULL_CHECKS, reason=_named(FULL_UNREADABLE,
                                                                                       outcome.unreadable))
    return {**planned, "written": written}
