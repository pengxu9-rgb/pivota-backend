"""An agent's admission of a seller found live (ADR-033 Amendment 1 and 2): the live checks in the request, the full
checks right after the answer, and the writer of the agent's own rows. Behind routes/internal_seller_admission.py.

WHAT DECIDES. Whether a stored admission lets a seller be shown is ONE function, migration 304's
`seller_may_show(selling_domain, brand_key, market, merchant_id) -> (show, tier, reason)` (read here through its
`seller_may_show_detail`, the same decision with the deciding record's id and origin beside it), which calls migration
303's `seller_exclusion_for_row` for the exclusion. Nothing here restates either. This module adds only what is the live
lane's own, in the order Amendment 1 and 2 give:

    1-3  exclusion -> held -> withdrawn            seller_may_show; any of them: not shown, nothing written
    4    marketplace host                          refused in the answer, and NOTHING written (S5's marketplace list is
                                                   not built: the known-retailer list stands in, as P1's exclusion
                                                   write already refuses those hosts): never shown live, whatever its
                                                   tier, while a person's own record of it keeps serving elsewhere
    5    a served tier already covers it           seller_may_show's `served_tier`: shown, nothing written (but an
                                                   agent's row is not shown while agent writes are not permitted, and
                                                   nobody's is when a live check of THIS call fails; when one
                                                   cannot be read an agent's row is not shown (owner, 2026-12-01)
                                                   and a person's is)
    6    this request's live checks                all pass: admitted, a `verified_retailer` row written at once
                                                   (checks_stage 'live', expires decided_at + LIVE_STAGE_TTL);
                                                   one FAILS or cannot be read: LIVE_CHECK_FAIL_ACTION decides.
                                                   'refuse' (the owner's decisions of 2026-11-29 for a check that
                                                   FAILS and of 2026-12-01 for one that cannot be read; the default):
                                                   refused in the answer, NO row written, like a marketplace host.
                                                   'hold' (kept so the constant can be switched in code): a held row
                                                   naming the failing or unreadable checks. Not shown either way.
                                                   This departs from ADR-033 Amendment 1 item 2 ("a check that fails
                                                   is held"); holds remain for the full checks only.
                                                   A transient fault at the door is the gateway's skip: no call here,
                                                   nothing written.

  The live checks are the door's facts (the store answers; prices in the market's currency; the brand listed and in
  stock) and three the backend reads itself: the seller is not quarantined (services.source_quarantine
  .is_source_quarantined, on the host and on its registrable domain), not a test merchant
  (services.test_merchant_policy: its demo storefront-domain prefix, and its excluded merchant ids among the
  merchant_stores rows of this domain), and on the brand's published seller list for the market. NO BRAND LIST IS
  STORED ANYWHERE TODAY (no table holds a brand's authorised sellers), so that check is recorded as
  {check: 'brand_list', source: 'brand_list.not_published', result: 'pass'}: S2 says a verified_retailer is enough
  where a brand publishes no list. When a store of brand lists exists, this check must read it.

  A held or withdrawn row is never shown, even when the live checks pass again (Amendment 2 item 1): the writer never
  gets past step 1-3 for it, and migration 304's insert trigger refuses an agent row while one of the same seller, of any
  brand and market, stands (owner, 2026-12-01: the whole seller, so a brand's spelling is no way round it). After a
  person's clear the brand key that was held or withdrawn stays down for agents in every market (owner, 2026-12-01); the
  seller's other brand keys come back.

THE FULL CHECKS (S3's published legal identity, contact details, shipping and returns policies) are reported by the
gateway after the answer, with the DECISION TOKEN the admission answered (only its sha256 is stored; a call without
the matching token is refused). All found: checks_stage 'full', expires decided_at + AGENT_ADMISSION_MAX_TTL. Any not
found: withdrawn (withdrawn_by 'agent:full_checks'). Any unreadable (and none not found): held.

THE AGENT NEVER TOUCHES A PERSON'S ROW. Every statement here says origin <> 'person'. As DEFENCE IN DEPTH ONLY, every
write runs in a transaction marked `pivota.seller_admission_actor = agent`, in which migration 304's triggers refuse an
insert or an update of a person's row: any session can set or omit that mark, so it is not a fence (a real one needs a
separate database role, out of scope). What binds an agent row is 304's CHECKs and its triggers' unconditional rules.

THE TWO SWITCHES.
  SELLER_ADMISSION_AGENT (env, read per call): off (default; the route answers 404) | report | on.
      report  decides and logs, and writes NOTHING; the answer always says show=false (Amendment 1: report serves
              nothing), with what `on` would have answered beside it.
      on      decides, writes the agent's row, and answers show as decided.
  seller_admission_settings.admission_mode (migration 303, the S12 SELLER_ADMISSION switch, in the database):
      a WIDENING write (an admission, a lapse-and-readmit, the move to 'full') needs that mode to permit agent writes:
      ADMISSION_MODES_PERMITTING_AGENT_WRITES ('report', and phase 3's 'enforce_new' and 'enforce' once 303's CHECK is
      widened), read inside the writer's own transaction. A NARROWING write (a hold, a withdrawal) is always made in
      `on`, whatever the mode, on an expired but not yet lapsed agent row too. While widening
      writes are not permitted, an admission is not shown (agent_writes_not_permitted), and neither is a served tier
      that rests on an agent's own row: only a person's records serve then. Today 303's CHECK allows 'off' and
      'report', so agent admissions need a person to set admission_mode = 'report'.

THE LOCK. 304's triggers take a transaction advisory lock per selling domain; the writer sets lock_timeout to
LOCK_TIMEOUT_MS for its transaction, so a write that cannot get the lock answers no decision (503), never a wait on the
request path.

THE LOG. One line per call: the mode, the decision's reason and action, whether a row was written, and counts of
checks passed, failed and unreadable. Never a domain, a brand, a market or an evidence value.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, AsyncIterator, Dict, List, Mapping, Optional, Sequence, Tuple

import db.database as _db_core
from db.database import database
from services import market_registry, source_quarantine, test_merchant_policy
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


#: What a live check that FAILS or cannot be read does. 'refuse' (owner, 2026-11-29: "Yes, refuse"): refused in the
#: answer and NO row written, as for a marketplace host. 'hold': a held row naming the checks (ADR-033 Amendment 1
#: item 2's text, which the owner's decision departs from). A CODE CONSTANT ONLY: it is never read from the
#: environment or any config, so a deploy edit cannot switch holds back on.
LIVE_CHECK_FAIL_ACTION = "refuse"
LIVE_CHECK_FAIL_ACTIONS = ("hold", "refuse")

#: The longest the writer waits for 304's per-seller advisory lock before it answers no decision.
LOCK_TIMEOUT_MS = 500

#: migration 303's admission_mode values under which `on` may make a widening write (see the module docstring).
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
#: in hours (interval '720 hours': timezone-proof), and tests/test_seller_live_admission.py holds the two equal.
AGENT_ADMISSION_MAX_TTL = timedelta(days=30)
#: An admission on the live checks alone, until the full checks report (304: interval '24 hours').
LIVE_STAGE_TTL = timedelta(hours=24)
#: Once the full checks passed.
FULL_STAGE_TTL = AGENT_ADMISSION_MAX_TTL

EVIDENCE_MAX_ITEMS = 16
EVIDENCE_MAX_BYTES = 4096

#: Transaction-local settings migration 304's triggers read (defence in depth only: see the module docstring).
ACTOR_SETTING = "pivota.seller_admission_actor"
ACTOR_AGENT = "agent"
STAGE_SETTING = "pivota.seller_admission_stage_write"
STAGE_WRITE_FULL = "full"

HELD_BY_LIVE_CHECKS = "agent:live_checks"
HELD_BY_FULL_CHECKS = "agent:full_checks"
WITHDRAWN_BY_FULL_CHECKS = "agent:full_checks"
#: An expired, unheld agent row that is re-admitted lapses first (304 allows this withdrawal only on such a row, and
#: it alone does not keep the seller down).
WITHDRAWN_BY_EXPIRY = "agent:expired"

SERVED_TIERS = frozenset({"brand_own", "authorised", "verified_retailer", "established"})

RESULT_PASS = "pass"
RESULT_FAIL = "fail"
RESULT_UNREADABLE = "unreadable"

LIVE_CHECKS = ("store_answered", "currency", "brand_listed", "brand_in_stock")
STANDING_CHECKS = ("not_quarantined", "not_test_merchant", "brand_list")
FULL_CHECKS = ("legal_identity", "contact", "shipping_policy", "returns_policy")

#: Where each live fact was read, at the seller's own UCP door (the gateway's src/services/liveLane/sellerDoorFacts.js).
LIVE_CHECK_SOURCES = {
    "store_answered": "ucp_door.profile",
    "currency": "ucp_door.lookup_catalog",
    "brand_listed": "ucp_door.search_catalog",
    "brand_in_stock": "ucp_door.lookup_catalog",
}
STANDING_CHECK_SOURCES = {
    "not_quarantined": "catalog_source_quarantine",
    "not_test_merchant": "test_merchant_policy",
    "brand_list": "brand_list.not_published",
}
NOT_EXCLUDED_CHECK = "not_excluded"
NOT_EXCLUDED_SOURCE = "seller_admissions"

# The item shape, as migration 304's seller_admission_agent_evidence_ok spells it. No '%' in a link: percent-encoded
# text could carry an email address or a query.
_CHECK_RE = re.compile(r"[a-z][a-z0-9_]{0,47}")
_SOURCE_TOKEN_RE = re.compile(r"[a-z][a-z0-9_.-]{0,63}")
_SOURCE_LINK_RE = re.compile(r"https?://[a-z0-9.-]+(/[A-Za-z0-9._~/-]*)?")
_SOURCE_LINK_MAX = 512
_READ_AT_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}(T[0-9]{2}:[0-9]{2}:[0-9]{2}([.][0-9]{1,6})?Z)?")
_EVIDENCE_KEYS = ("check", "read_at", "result", "source")
_RESULTS = (RESULT_PASS, RESULT_FAIL, RESULT_UNREADABLE)

#: The decision token the admission answers: 32 random bytes, base64url. Only its sha256 is stored.
DECISION_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{43}")


def source_ok(source: Any) -> bool:
    """A token (`ucp_door.search_catalog`) or an http(s) link with a lower-case host and no user info, port, '%',
    query or fragment, at most 512 characters."""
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


def new_decision_token() -> Tuple[str, str]:
    """(token, sha256 hex). The token is answered once; only the digest is stored."""
    token = secrets.token_urlsafe(32)
    return token, hashlib.sha256(token.encode("ascii")).hexdigest()


def token_matches(token: Any, stored_sha256: Optional[str]) -> bool:
    if not isinstance(token, str) or not DECISION_TOKEN_RE.fullmatch(token) or not stored_sha256:
        return False
    return hmac.compare_digest(hashlib.sha256(token.encode("ascii")).hexdigest(), stored_sha256)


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
class Standing:
    """What the backend reads itself about the seller: True means the seller IS quarantined / a test merchant."""

    quarantined: bool
    test_merchant: bool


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


class TokenRefused(Exception):
    """The full checks named no admission token, or not the one this row's admission answered. The route answers
    409 and writes nothing."""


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
    """results: (check, source, result). A failure outranks an unreadable check in the result; both are named."""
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


def _standing_results(standing: Standing) -> List[Tuple[str, str, str]]:
    return [
        ("not_quarantined", STANDING_CHECK_SOURCES["not_quarantined"],
         RESULT_FAIL if standing.quarantined else RESULT_PASS),
        ("not_test_merchant", STANDING_CHECK_SOURCES["not_test_merchant"],
         RESULT_FAIL if standing.test_merchant else RESULT_PASS),
        # No stored brand list exists (module docstring): S2's "no list, a verified_retailer is enough".
        ("brand_list", STANDING_CHECK_SOURCES["brand_list"], RESULT_PASS),
    ]


def evaluate_live_checks(market: str, facts: DoorFacts, standing: Standing) -> CheckOutcome:
    """Amendment 1's live checks: the store answers; its prices are in the market's currency; the brand is in its own
    listings and in stock; the seller is not quarantined or a test merchant; the brand's list (none is stored). When
    the store did not answer, nothing else at the door was read."""
    expected = market_registry.currency_for(market)
    if not facts.store_answered:
        results = [("store_answered", LIVE_CHECK_SOURCES["store_answered"], RESULT_FAIL)]
        results += [(c, LIVE_CHECK_SOURCES[c], RESULT_UNREADABLE) for c in LIVE_CHECKS[1:]]
        return _outcome(results + _standing_results(standing), facts.read_at)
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
    return _outcome(results + _standing_results(standing), facts.read_at)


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
    """seller_may_show_detail's answer: seller_may_show's (show, tier, reason), and the deciding record's origin."""

    show: bool
    tier: str
    reason: str
    record_id: Optional[int] = None
    origin: Optional[str] = None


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
        # Refused in the answer only: a held row would hide a person's own record of the seller everywhere.
        return Decision(ACTION_NONE, False, "unverified", "marketplace_host")
    if may.reason == "served_tier":
        if checks.result == RESULT_FAIL:
            # A live fact given in THIS call failed: not shown in this answer, whoever admitted the seller. The record
            # stands and nothing is written.
            return Decision(ACTION_NONE, False, may.tier, "live_check_failed")
        if checks.result == RESULT_UNREADABLE and may.origin != ORIGIN_PERSON:
            # An agent's row stands on checks; when they cannot be read now, nothing is shown and nothing is written.
            return Decision(ACTION_NONE, False, may.tier, "live_check_unreadable")
        if may.show and may.tier in SERVED_TIERS:
            return Decision(ACTION_NONE, True, may.tier, "served_tier")
        return Decision(ACTION_NONE, False, "unverified", "unknown_decision")
    if checks.result in (RESULT_FAIL, RESULT_UNREADABLE):
        if LIVE_CHECK_FAIL_ACTION not in LIVE_CHECK_FAIL_ACTIONS:
            raise ValueError("LIVE_CHECK_FAIL_ACTION is 'hold' or 'refuse'")
        action = ACTION_HOLD if LIVE_CHECK_FAIL_ACTION == "hold" else ACTION_NONE
        reason = "live_check_failed" if checks.result == RESULT_FAIL else "live_check_unreadable"
        return Decision(action, False, "unverified", reason)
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


def held_reason_for(decision: Decision, checks: CheckOutcome) -> str:
    """held_reason for a hold on the live checks: the failing checks, else the unreadable ones."""
    if decision.reason == "live_check_failed":
        return _named("live_check_failed", checks.failed)
    return _named("live_check_unreadable", checks.unreadable)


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
    token_sha256: Optional[str] = None


_MAY_SHOW_SQL = """
SELECT show, tier, reason, record_id, origin
FROM public.seller_may_show_detail(CAST(:d AS TEXT), CAST(:b AS TEXT), CAST(:m AS TEXT), CAST(:mid AS TEXT))
"""
_ADMISSION_MODE_SQL = "SELECT admission_mode FROM public.seller_admission_settings WHERE id"
# The writer's transaction pins its path. The reads it shares with the app (the quarantine, the test merchants, the key
# copies) are made before it, unpinned, as they always were: they are slow or fail-soft, and nothing of ours shadows them.
_PIN_PATH_SQL = "SELECT pg_catalog.set_config('search_path', 'pg_catalog, public, pg_temp', true)"
# THE ATTESTATION. 'no_served_tier' means "nothing known", which is not a stop: the live checks then decide. A database
# where the gate or a guard is missing, unpinned or off, or where row security hides rows, answers the same words. So the
# catalog is asked once per process at first use and then at most every ATTEST_TTL_SECONDS (outside the writer's
# transaction, cached), so a change is believed for no longer than that; a failed answer is 503 record_unattested. Not "the seller has a row" and
# not "the table is empty": a lifted exclusion, a lapsed row and a first-met seller are legitimate 'no_served_tier's.
ATTEST_TTL_SECONDS = 300.0
#: A failed answer is asked again sooner: 304 applied just after a deploy must not stay 503 for five minutes.
ATTEST_FAILED_TTL_SECONDS = 30.0
_ATTEST_SQL = """
SELECT (
    SELECT count(*) = 3 FROM pg_catalog.pg_class c
    WHERE c.oid IN (to_regclass('public.seller_admissions'), to_regclass('public.seller_admission_settings'),
                    to_regclass('public.seller_admission_seller_clears'))
      AND c.relkind = 'r'
) AS the_tables,
(
    SELECT count(*) = 0 FROM unnest(ARRAY['seller_admissions', 'seller_admission_settings',
        'seller_admission_seller_clears', 'catalog_source_quarantine', 'merchant_stores', 'merchant_onboarding']) AS t(name)
    WHERE to_regclass(t.name) IS DISTINCT FROM to_regclass('public.' || t.name)
) AS names_are_public,
(
    SELECT count(*) = 0 FROM unnest(ARRAY['seller_admissions', 'seller_admission_settings',
        'seller_admission_seller_clears', 'catalog_source_quarantine', 'merchant_stores', 'merchant_onboarding']) AS t(name)
    JOIN pg_catalog.pg_class c ON c.oid = to_regclass('public.' || t.name)
    WHERE row_security_active(c.oid)
) AS no_row_is_hidden,
(
    SELECT count(*) = 11 FROM pg_catalog.pg_proc p
    WHERE p.pronamespace = to_regnamespace('public')
      AND p.proname IN ('seller_may_show', 'seller_may_show_detail', 'seller_admission_withdrawal_stays_down',
          'seller_admission_agent_evidence_ok', 'seller_admissions_guard_insert', 'seller_admissions_guard_update',
          'seller_admission_blocked_at', 'seller_admission_clears_guard', 'seller_admission_clock',
          'seller_admission_standing_ids', 'seller_admission_refuse_agent')
      AND p.proconfig = ARRAY['search_path=pg_catalog, public, pg_temp', 'standard_conforming_strings=on',
                              'row_security=off']
) AS functions_are_pinned,
(
    SELECT count(*) = 2 FROM pg_catalog.pg_trigger t JOIN pg_catalog.pg_proc p ON p.oid = t.tgfoid
    WHERE t.tgrelid = to_regclass('public.seller_admissions') AND t.tgenabled IN ('O', 'A')
      AND p.pronamespace = to_regnamespace('public')
      AND p.proname IN ('seller_admissions_guard_insert', 'seller_admissions_guard_update')
) AND (
    SELECT count(*) = 2 FROM pg_catalog.pg_trigger t JOIN pg_catalog.pg_proc p ON p.oid = t.tgfoid
    WHERE t.tgrelid = to_regclass('public.seller_admission_seller_clears') AND t.tgenabled IN ('O', 'A')
      AND p.pronamespace = to_regnamespace('public') AND p.proname = 'seller_admission_clears_guard'
) AND current_setting('session_replication_role') <> 'replica' AS guards_are_on,
(
    SELECT count(*) = 0 FROM pg_catalog.pg_inherits h WHERE h.inhparent = to_regclass('public.seller_admissions')
) AS no_child_table
"""
_MARK_AGENT_SQL = "SELECT set_config('pivota.seller_admission_actor', 'agent', true)"
_MARK_STAGE_SQL = "SELECT set_config('pivota.seller_admission_stage_write', 'full', true)"
# The writer's first statement: the pin rides with the lock wait, so it costs no round trip.
_LOCK_TIMEOUT_SQL = _PIN_PATH_SQL + ", pg_catalog.set_config('lock_timeout', CAST(:ms AS TEXT) || 'ms', true)"
_LIVE_ROW_FOR_UPDATE_SQL = """
SELECT id, origin, tier, checks_stage, held_at IS NOT NULL AS held,
       ((expires_at IS NULL OR expires_at > clock_timestamp())
        AND (origin = 'person' OR decided_at <= clock_timestamp() + INTERVAL '5 minutes')) AS unexpired, evidence, decision_token_sha256
FROM public.seller_admissions
WHERE selling_domain = :d AND brand_key = :b AND market = :m AND withdrawn_at IS NULL
FOR UPDATE
"""
# decided_at and created_at are set by 304's insert trigger (the database's clock), whatever is sent.
_INSERT_ADMIT_SQL = """
INSERT INTO public.seller_admissions (
    selling_domain, brand_key, market, tier, origin, checks_stage, evidence, decided_at, expires_at,
    decision_token_sha256, created_at, updated_at
) VALUES (
    :d, :b, :m, 'verified_retailer', :origin, 'live', CAST(:evidence AS JSONB), CURRENT_TIMESTAMP,
    CURRENT_TIMESTAMP + CAST(:ttl AS INTEGER) * INTERVAL '1 second', :token_sha, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
)
RETURNING id
"""
_INSERT_HELD_SQL = """
INSERT INTO public.seller_admissions (
    selling_domain, brand_key, market, tier, origin, checks_stage, evidence, decided_at, expires_at,
    held_at, held_by, held_reason, created_at, updated_at
) VALUES (
    :d, :b, :m, 'verified_retailer', :origin, 'live', CAST(:evidence AS JSONB), CURRENT_TIMESTAMP,
    CURRENT_TIMESTAMP + CAST(:ttl AS INTEGER) * INTERVAL '1 second', CURRENT_TIMESTAMP, :by, :reason,
    CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
)
RETURNING id
"""
_EXPIRE_SQL = """
UPDATE public.seller_admissions
SET withdrawn_at = CURRENT_TIMESTAMP, withdrawn_by = 'agent:expired', withdraw_reason = 'expired',
    updated_at = CURRENT_TIMESTAMP
WHERE id = :id AND origin <> 'person' AND withdrawn_at IS NULL AND held_at IS NULL
  AND (expires_at <= clock_timestamp() OR decided_at > clock_timestamp() + INTERVAL '5 minutes')
RETURNING id
"""
_HOLD_SQL = """
UPDATE public.seller_admissions
SET held_at = CURRENT_TIMESTAMP, held_by = :by, held_reason = :reason, evidence = CAST(:evidence AS JSONB),
    updated_at = CURRENT_TIMESTAMP
WHERE id = :id AND origin <> 'person' AND withdrawn_at IS NULL AND held_at IS NULL
RETURNING id
"""
_FULL_SQL = """
UPDATE public.seller_admissions
SET checks_stage = 'full', evidence = CAST(:evidence AS JSONB),
    expires_at = decided_at + CAST(:ttl AS INTEGER) * INTERVAL '1 second', updated_at = CURRENT_TIMESTAMP
WHERE id = :id AND origin <> 'person' AND withdrawn_at IS NULL AND held_at IS NULL AND checks_stage = 'live'
  AND expires_at > clock_timestamp()
RETURNING id
"""
_WITHDRAW_SQL = """
UPDATE public.seller_admissions
SET withdrawn_at = CURRENT_TIMESTAMP, withdrawn_by = :by, withdraw_reason = :reason,
    evidence = CAST(:evidence AS JSONB), updated_at = CURRENT_TIMESTAMP
WHERE id = :id AND origin <> 'person' AND withdrawn_at IS NULL
RETURNING id
"""
# services.test_merchant_policy's domain leg reads merchant_stores the same way; its excluded ids are its own.
_STORE_MERCHANTS_SQL = """
SELECT DISTINCT merchant_id FROM public.merchant_stores
WHERE lower(coalesce(domain, '')) IN (:host, :domain, :www_domain)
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


def _is_lock_timeout(exc: BaseException) -> bool:
    text = f"{type(exc).__name__} {exc}".lower()
    return "locknotavailable" in text or "lock timeout" in text or "55p03" in text


def _is_unique_violation(exc: Exception) -> bool:
    text = f"{type(exc).__name__} {exc}".lower()
    return "ux_seller_admissions_live_key" in text or "uniqueviolation" in text or "duplicate key" in text


RECORD_UNATTESTED = "record_unattested"
#: (time.monotonic() of the answer, the clauses that failed), or None before the first use.
_attestation: Optional[Tuple[float, Tuple[str, ...]]] = None


def attestation_payload() -> Dict[str, Any]:
    """For the admin half of /health: the cached answer only, never a database read. `attested` is null before first use."""
    if _attestation is None:
        return {"attested": None, "failed": [], "age_seconds": None}
    at, failed = _attestation
    return {"attested": not failed, "failed": list(failed), "age_seconds": int(time.monotonic() - at)}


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

    async def standing(self, seller_host: str, key: SellerKey) -> Standing:
        """The quarantine and test-merchant checks, with the repo's own predicates. A read that fails is no decision
        (a transient fault must never become a hold)."""
        self._require_postgres()
        host = seller_host.strip().lower().rstrip(".")
        try:
            quarantined = any([
                await source_quarantine.is_source_quarantined(h, None, None, None, None, db=database)
                for h in (host, key.selling_domain)
            ])
            demo = any(h.startswith(test_merchant_policy.DEMO_DOMAIN_PREFIX) for h in (host, key.selling_domain))
            rows = await database.fetch_all(_STORE_MERCHANTS_SQL, {
                "host": host, "domain": key.selling_domain, "www_domain": f"www.{key.selling_domain}"})
            ids = {str(dict(r)["merchant_id"]).strip() for r in rows if dict(r).get("merchant_id")}
            excluded = await test_merchant_policy.get_excluded_merchant_ids(database) if ids else set()
        except NoDecision:
            raise
        except Exception as exc:  # noqa: BLE001 - the type only; never a value
            raise NoDecision(f"standing_unreadable:{type(exc).__name__}") from exc
        return Standing(quarantined=quarantined, test_merchant=demo or bool(ids & excluded))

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
        r = dict(row)
        return MayShow(bool(r["show"]), str(r["tier"]), str(r["reason"]),
                       int(r["record_id"]) if r["record_id"] is not None else None, r["origin"])

    async def attested(self) -> None:
        """The cached attestation, asked again when it is ATTEST_TTL_SECONDS old (a failed one ATTEST_FAILED_TTL_SECONDS). An unreadable one is not cached."""
        global _attestation
        self._require_postgres()
        ttl = ATTEST_FAILED_TTL_SECONDS if _attestation is not None and _attestation[1] else ATTEST_TTL_SECONDS
        if _attestation is None or time.monotonic() - _attestation[0] >= ttl:
            try:
                async with database.transaction():
                    await database.fetch_val(_PIN_PATH_SQL)
                    row = await database.fetch_one(_ATTEST_SQL)
            except Exception as exc:  # noqa: BLE001 - the type only; never a value
                raise NoDecision(f"{RECORD_UNATTESTED}:unreadable:{type(exc).__name__}") from exc
            failed = tuple(sorted(k for k, v in dict(row).items() if v is not True)) if row else ("no_answer",)
            _attestation = (time.monotonic(), failed)
        if _attestation[1]:
            raise NoDecision(f"{RECORD_UNATTESTED}:" + ",".join(_attestation[1]))

    @asynccontextmanager
    async def agent_transaction(self) -> AsyncIterator[None]:
        self._require_postgres()
        # Named, not the role's default: 304 refuses an agent's write, a hold and a withdrawal at any other level.
        async with database.transaction(isolation="read_committed"):
            await database.fetch_val(_LOCK_TIMEOUT_SQL, {"ms": str(LOCK_TIMEOUT_MS)})
            await database.fetch_val(_MARK_AGENT_SQL)
            yield

    async def live_row_for_update(self, key: SellerKey) -> Optional[LiveRow]:
        row = await database.fetch_one(
            _LIVE_ROW_FOR_UPDATE_SQL, {"d": key.selling_domain, "b": key.brand_key, "m": key.market})
        if row is None:
            return None
        r = dict(row)
        return LiveRow(int(r["id"]), str(r["origin"]), str(r["tier"]), r["checks_stage"], bool(r["held"]),
                       bool(r["unexpired"]), _evidence_list(r["evidence"]), r["decision_token_sha256"])

    async def _insert(self, sql: str, values: Dict[str, Any]) -> int:
        try:
            return int(await database.fetch_val(sql, values))
        except Exception as exc:  # noqa: BLE001 - only the live-key race is ours to name; anything else propagates
            if _is_unique_violation(exc):
                raise _Concurrent() from exc
            raise

    async def insert_admitted(self, key: SellerKey, origin: str, evidence: Sequence[Mapping[str, Any]],
                              token_sha256: str) -> int:
        return await self._insert(_INSERT_ADMIT_SQL, {
            "d": key.selling_domain, "b": key.brand_key, "m": key.market, "origin": origin,
            "evidence": json.dumps(list(evidence)), "ttl": _ttl_seconds(LIVE_STAGE_TTL), "token_sha": token_sha256})

    async def insert_held(self, key: SellerKey, origin: str, evidence: Sequence[Mapping[str, Any]], *, by: str,
                          reason: str) -> int:
        return await self._insert(_INSERT_HELD_SQL, {
            "d": key.selling_domain, "b": key.brand_key, "m": key.market, "origin": origin,
            "evidence": json.dumps(list(evidence)), "ttl": _ttl_seconds(LIVE_STAGE_TTL), "by": by, "reason": reason})

    async def expire(self, row_id: int) -> bool:
        return await database.fetch_val(_EXPIRE_SQL, {"id": row_id}) is not None

    async def hold(self, row_id: int, evidence: Sequence[Mapping[str, Any]], *, by: str, reason: str) -> bool:
        return await database.fetch_val(_HOLD_SQL, {
            "id": row_id, "evidence": json.dumps(list(evidence)), "by": by, "reason": reason}) is not None

    async def set_full(self, row_id: int, evidence: Sequence[Mapping[str, Any]]) -> bool:
        await database.fetch_val(_MARK_STAGE_SQL)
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
            would: Optional[Dict[str, Any]] = None, decision_token: Optional[str] = None) -> Dict[str, Any]:
    out: Dict[str, Any] = {"show": show, "tier": tier, "reason": reason, "checks_stage": checks_stage,
                           "mode": mode, "written": written}
    if would is not None:
        out["would"] = would
    if decision_token is not None:
        out["decision_token"] = decision_token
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
    await store.attested()
    if await store.database_keys_disagree(seller_host, brand, key):
        _log("live", mode, "key_mismatch_database", ACTION_NONE, False, None)
        decided = _answer(mode, False, "unverified", "key_mismatch_database", None, written=False)
        return _report_answer(decided) if mode == MODE_REPORT else decided

    checks = evaluate_live_checks(key.market, facts, await store.standing(seller_host, key))
    marketplace = is_marketplace_stand_in(seller_host, key)

    if mode == MODE_REPORT:
        decision = decide_live(await store.may_show(key), marketplace=marketplace, checks=checks)
        _log("live", mode, decision.reason, decision.action, False, checks)
        return _report_answer(_answer(MODE_ON, decision.show, decision.tier, decision.reason,
                                      STAGE_LIVE if decision.action == ACTION_ADMIT else None, written=False))

    decision = None
    try:
        async with store.agent_transaction():
            widening_permitted = await _writes_permitted(store)
            may = await store.may_show(key)
            decision = decide_live(may, marketplace=marketplace, checks=checks)
            if not widening_permitted and (decision.action == ACTION_ADMIT or (
                    decision.show and may.origin != ORIGIN_PERSON)):
                # An admission that cannot be written is not shown (its full checks could never withdraw it), and an
                # agent's own row does not serve while agent writes are not permitted. A hold is still made.
                answer = _answer(MODE_ON, False, "unverified", "agent_writes_not_permitted", None, written=False)
            else:
                answer = await _apply_live(store, key, origin, decision, checks)
    except _Concurrent:
        _log("live", mode, "concurrent_write", decision.action if decision else ACTION_NONE, False, checks)
        return _answer(MODE_ON, False, "unverified", "concurrent_write", None, written=False)
    except Exception as exc:  # noqa: BLE001 - only the lock wait is named; anything else propagates
        if _is_lock_timeout(exc):
            _log("live", mode, "lock_timeout", decision.action if decision else ACTION_NONE, False, checks)
            raise NoDecision("lock_timeout") from exc
        raise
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
        reason = held_reason_for(decision, checks)
        evidence = list(checks.evidence)
        if row is None:
            await store.insert_held(key, origin, evidence, by=HELD_BY_LIVE_CHECKS, reason=reason)
            return _answer(MODE_ON, False, "unverified", decision.reason, None, written=True)
        held = await store.hold(row.id, capped_evidence(row.evidence, evidence), by=HELD_BY_LIVE_CHECKS, reason=reason)
        return _answer(MODE_ON, False, "unverified", decision.reason, None, written=held)

    # ACTION_ADMIT
    if row is not None and row.unexpired:
        # Another request admitted it between seller_may_show and this lock. The gate is asked again: the seller may have
        # been stopped since.
        now = await store.may_show(key)
        return _answer(MODE_ON, now.show, now.tier, now.reason, row.checks_stage if now.show else None, written=False)
    if row is not None and not await store.expire(row.id):
        return _answer(MODE_ON, False, "unverified", "not_written", None, written=False)
    evidence = list(checks.evidence) + [
        evidence_item(NOT_EXCLUDED_CHECK, NOT_EXCLUDED_SOURCE, checks_read_at(checks), RESULT_PASS)]
    token, token_sha = new_decision_token()
    await store.insert_admitted(key, origin, evidence, token_sha)
    return _answer(MODE_ON, True, AGENT_TIER, decision.reason, STAGE_LIVE, written=True, decision_token=token)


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
    decision_token: Any,
    store: Any = None,
) -> Dict[str, Any]:
    """The full checks after the answer, on the agent's live row of this key; in `on`, write the outcome. Raises
    TokenRefused when the row's admission answered another token (or none)."""
    if mode not in (MODE_REPORT, MODE_ON):
        raise ValueError("the agent admission is off")
    store = store or default_store()
    try:
        key = resolve_key(seller_host, brand, market)
    except _KeyRefused as refused:
        _log("full", mode, refused.reason, ACTION_NONE, False, None)
        decided = _answer(mode, False, "unverified", refused.reason, None, written=False)
        return _report_answer(decided) if mode == MODE_REPORT else decided
    await store.attested()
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
    try:
        async with store.agent_transaction():
            widening_permitted = await _writes_permitted(store)
            row = await store.live_row_for_update(key)
            answer = await _apply_full(store, key, row, verdict, outcome, planned, decision_token, widening_permitted)
            if answer["reason"] in (FULL_PASSED, FULL_NOT_FOUND, FULL_UNREADABLE, "already_full"):
                # What a reader sees now is seller_may_show's answer, not this call's verdict.
                may = await store.may_show(key)
                shown = may.show and (may.origin == ORIGIN_PERSON or widening_permitted)
                answer = {**answer, "show": shown, "tier": may.tier if shown else answer["tier"]}
    except Exception as exc:  # noqa: BLE001 - only the lock wait is named; anything else propagates
        if _is_lock_timeout(exc):
            _log("full", mode, "lock_timeout", verdict, False, outcome)
            raise NoDecision("lock_timeout") from exc
        raise
    _log("full", mode, answer["reason"], verdict, answer["written"], outcome)
    return answer


async def _apply_full(store: Any, key: SellerKey, row: Optional[LiveRow], verdict: str, outcome: CheckOutcome,
                      planned: Dict[str, Any], decision_token: Any, widening_permitted: bool) -> Dict[str, Any]:
    if row is None:
        return _answer(MODE_ON, False, "unverified", "no_agent_record", None, written=False)
    if row.origin == ORIGIN_PERSON:
        return _answer(MODE_ON, False, "unverified", "person_record_stands", None, written=False)
    if not token_matches(decision_token, row.token_sha256):
        raise TokenRefused()
    if row.held:
        return _answer(MODE_ON, False, row.tier, "held", None, written=False)
    evidence = capped_evidence(row.evidence, outcome.evidence)
    if verdict == FULL_PASSED:
        if not row.unexpired:
            return _answer(MODE_ON, False, "unverified", "record_expired", None, written=False)
        if row.checks_stage == STAGE_FULL:
            return _answer(MODE_ON, True, row.tier, "already_full", STAGE_FULL, written=False)
        if not widening_permitted:
            return _answer(MODE_ON, False, "unverified", "agent_writes_not_permitted", None, written=False)
        now = await store.may_show(key)
        if now.show and now.origin == ORIGIN_PERSON:
            # A person's record is what serves the key; the agent's row says nothing, and the seller may be stopped.
            return _answer(MODE_ON, True, now.tier, "person_record_serves", None, written=False)
        if not now.show:
            # Stopped since it was admitted (another brand held, an exclusion): not given the longer life. 304 refuses it too.
            return _answer(MODE_ON, False, now.tier, now.reason, None, written=False)
        written = await store.set_full(row.id, evidence)
        return {**planned, "written": written} if written else _answer(
            MODE_ON, False, "unverified", "not_written", None, written=False)
    # Narrowing: made whatever P1's admission_mode says, and on an expired agent row that has not lapsed yet too, so
    # the next live call cannot re-admit it.
    if verdict == FULL_NOT_FOUND:
        written = await store.withdraw(row.id, evidence, by=WITHDRAWN_BY_FULL_CHECKS,
                                       reason=_named(FULL_NOT_FOUND, outcome.failed))
        return {**planned, "written": written}
    written = await store.hold(row.id, evidence, by=HELD_BY_FULL_CHECKS, reason=_named(FULL_UNREADABLE,
                                                                                       outcome.unreadable))
    return {**planned, "written": written}
