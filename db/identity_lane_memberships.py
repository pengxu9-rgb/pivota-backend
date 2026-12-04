"""Request-judge memberships: the write-back of live get_offers (migration 305).

ADR-032 Amendment 1 item 7: a decision made in a request is recorded as an M7 membership with its
stage, models and fingerprints, under M3's storage rule. After a get_offers answer the gateway sends
the pairs its live search judged (routes/identity_lane_intake.py); this module keeps them and reads
them back. One row per (anchor, door pointer) in `identity_lane_memberships`.

WHAT IS KEPT (ADR-031 D1 and Amendment 1 item 3, from a DOOR only): the pointer (registrable seller
domain, the store's own product id and variant id, the market), how the seller was found, our verdict
and grain, which fields agreed (names from the judge's closed list, never values), the judge version,
the matcher and sceptic model ids and prompt versions, and a sha256 of the judged inputs. NOTHING ELSE:
no price, title, URL, image, description or other listing text. A platform CATALOG pair never reaches
this module (the route refuses it per pair, `catalog_not_kept`), and the table's CHECK admits the
door's source only.

A SEPARATE TABLE (see migration 305's header). No existing reader names it: the catalog arm, the
group lane (routes/agent_shop_gateway._read_resolved_members) and the autogrouper never see these
rows. tests/test_identity_lane_memberships.py holds that as a text check over the repo.

THE WRITE RULES (ADR-032 M7 and Amendment 1 item 6: a reverted pair is not proposed again "until its
cause is cleared AND the rule or model version has changed"). Each pair is ONE conditional statement on
the database's clock, labelled from what it RETURNS; a status is read only to label a write that
returned nothing (no read-then-write, so a concurrent writer cannot make the label or the write stale):

  * confirmed / likely, NO ROW: inserted `active` (`judgements` = 1).
  * confirmed / likely, ACTIVE ROW: every decision column and `last_judged_at` are replaced; the
    decision before goes to `previous_verdict` / `previous_judged_at`.
  * confirmed / likely, REVERTED ROW (the cannot-link): re-activated ONLY when the input fingerprint
    differs from the cause's AND at least one of the five versions has changed from the cause's. The
    judge version is ORDERED (`judge_order`): `<prefix>.v<int>` counts only when the prefix is the
    cause's and the number is greater; an unparseable version or a rollback is no change. A matcher or
    sceptic model id, or a prompt version, counts on any change. Otherwise the row stays reverted
    (`blocked_reverted`). Re-activation clears the cause.
  * not_shown for a VETO or a DISAGREEMENT, ACTIVE ROW: marked `reverted` (never deleted; the decision
    columns keep the state before) with its cause: the reason, the fingerprint and the five versions.
  * not_shown, REVERTED ROW: nothing changes (`already_reverted`). The first cause stands until a
    re-activation, so alternating fingerprints cannot step around the rule.
  * not_shown VETO, NO ROW: a row BORN reverted is inserted (`inserted_reverted`): a veto on first sight
    is kept. Its verdict and grain are NULL (the table's CHECK admits that only for a row born so).
  * not_shown DISAGREED, NO ROW: nothing written (`not_shown_no_row`).
  * not_shown NOT RUN (deadline, agent error, source terms): nothing written (`not_run_kept`). No
    judgement was made, so nothing is reverted.
  * any verdict, WITHDRAWN ROW: left as it is (`withdrawn_kept`). Withdrawal is not the intake's to undo.
  * REVERT ONLY (`Pair.revert_only`: the route may not create a row for this pair, because its seller was
    found by the platform catalog while that is not kept, or its door-search claim is unverified): a veto
    or a disagreement still reverts an EXISTING active row (status, cause, versions), and nothing is ever
    inserted. A cannot-link is safety and is never lost to a storage rule.

TIMING (v1): `last_judged_at` (the `judged_at` a read returns) is the WRITE time, by the database's clock,
not the time the judge ran; the request id is not used. On an active row the last writer wins.

NEVER RAISES. A missing table (305 is applied in production by hand, after its PR has merged), a slow
or failed statement: the pair's outcome is `store_error` and nothing is claimed written. The reader
answers None (unreadable) so the route can tell "no pointers" from "could not read".

NO STARTUP HEAL. The SQLite tests build their own copy of the table.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from db.database import database
from db.merchant_purchasability import normalize_domain as normalize_directory_domain

logger = logging.getLogger(__name__)

TABLE = "identity_lane_memberships"
STAGE = "request_judge"
DOOR_SOURCE = "shopify_door"

ACTIVE = "active"
REVERTED = "reverted"
WITHDRAWN = "withdrawn"

KEPT_VERDICTS = ("confirmed", "likely")
NOT_SHOWN = "not_shown"
GRAINS = ("variant", "family")
ANCHOR_KINDS = ("product_key", "partner_anchor")
FOUND_BY = ("door_search", "catalog")

#: Why a pair was not shown. A veto or a disagreement is a judgement and reverts; `not_run` is none.
VETO = "veto"
DISAGREED = "disagreed"
NOT_RUN = "not_run"
NOT_SHOWN_REASONS = (VETO, DISAGREED, NOT_RUN)

#: The most active pointers one read returns, newest judged first; also the most candidates one read checks.
MAX_POINTERS = 8
MAX_CANDIDATES = 8
#: The most distinct seller domains one directory read checks (one get_offers answer has at most 8 pairs).
MAX_DIRECTORY_DOMAINS = 8

WRITE_TIMEOUT_SECONDS = 2.0
READ_TIMEOUT_SECONDS = 1.5
#: A write that returned nothing while the row reads `active` met a concurrent writer: tried again once.
WRITE_ATTEMPTS = 2

# Per-pair outcomes (the route counts them; nothing else is logged).
INSERTED = "inserted"
UPDATED = "updated"
REACTIVATED = "reactivated"
BLOCKED_REVERTED = "blocked_reverted"
REVERTED_OUTCOME = "reverted"
INSERTED_REVERTED = "inserted_reverted"
ALREADY_REVERTED = "already_reverted"
NOT_SHOWN_NO_ROW = "not_shown_no_row"
NOT_RUN_KEPT = "not_run_kept"
WITHDRAWN_KEPT = "withdrawn_kept"
RACED = "raced"
STORE_ERROR = "store_error"


@dataclass(frozen=True)
class Pair:
    """One judged pair, already validated and normalised by the route. Keys, tokens, versions and a
    hash: there is no member that could carry listing text."""

    anchor_kind: str
    anchor_key: str
    seller_domain: str
    store_product_id: str
    store_variant_id: str
    market: str
    found_by: str
    verdict: str
    grain: Optional[str]
    fields_agreed: Tuple[str, ...]
    judge_version: str
    matcher_model: str
    sceptic_model: str
    matcher_prompt_version: str
    sceptic_prompt_version: str
    input_fingerprint: str
    not_shown_reason: Optional[str] = None
    #: True when the route may not create a row for this pair: a judgement can only revert an existing one.
    revert_only: bool = False


_JUDGE_VERSION = re.compile(r"^(.+)\.v([0-9]{1,9})$")


def judge_order(version: Any) -> Tuple[Optional[str], Optional[int]]:
    """(prefix, number) of a `<prefix>.v<int>` judge version (`lj.v2` -> ("lj", 2)); (None, None) when it
    does not parse. Only a greater number under the same prefix is a judge-version change."""
    m = _JUDGE_VERSION.match(version) if isinstance(version, str) else None
    return (m.group(1), int(m.group(2))) if m else (None, None)


# ── statements (module-level literals; one text for both dialects: CURRENT_TIMESTAMP is portable) ──

# Read ONLY to label a write that returned nothing.
_SELECT_STATUS_SQL = """
SELECT status
  FROM identity_lane_memberships
 WHERE anchor_kind = :anchor_kind
   AND anchor_key = :anchor_key
   AND seller_domain = :seller_domain
   AND store_product_id = :store_product_id
   AND store_variant_id = :store_variant_id
   AND market = :market
"""

# A kept verdict. The DO UPDATE's WHERE is the M7 rule: an active row is re-judged; a reverted row comes
# back only on a changed fingerprint AND a changed version; a withdrawn row is never touched.
_UPSERT_SQL = """
INSERT INTO identity_lane_memberships
    (anchor_kind, anchor_key, seller_domain, store_product_id, store_variant_id, market,
     source, found_by, stage, verdict, grain, fields_agreed, judge_version,
     matcher_model, sceptic_model, matcher_prompt_version, sceptic_prompt_version,
     input_fingerprint, status, first_verdict, judgements, created_at, last_judged_at)
VALUES
    (:anchor_kind, :anchor_key, :seller_domain, :store_product_id, :store_variant_id, :market,
     'shopify_door', :found_by, 'request_judge', :verdict, :grain, :fields_agreed, :judge_version,
     :matcher_model, :sceptic_model, :matcher_prompt_version, :sceptic_prompt_version,
     :input_fingerprint, 'active', :verdict, 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
ON CONFLICT (anchor_kind, anchor_key, seller_domain, store_product_id, store_variant_id, market) DO UPDATE SET
    found_by = EXCLUDED.found_by,
    verdict = EXCLUDED.verdict,
    grain = EXCLUDED.grain,
    fields_agreed = EXCLUDED.fields_agreed,
    judge_version = EXCLUDED.judge_version,
    matcher_model = EXCLUDED.matcher_model,
    sceptic_model = EXCLUDED.sceptic_model,
    matcher_prompt_version = EXCLUDED.matcher_prompt_version,
    sceptic_prompt_version = EXCLUDED.sceptic_prompt_version,
    input_fingerprint = EXCLUDED.input_fingerprint,
    previous_verdict = CASE WHEN identity_lane_memberships.status = 'reverted' THEN 'not_shown'
                            ELSE identity_lane_memberships.verdict END,
    previous_judged_at = identity_lane_memberships.last_judged_at,
    last_judged_at = EXCLUDED.last_judged_at,
    judgements = identity_lane_memberships.judgements + 1,
    status = 'active',
    reverted_at = NULL,
    reverted_reason = NULL,
    reverted_fingerprint = NULL,
    reverted_judge_version = NULL,
    reverted_judge_prefix = NULL,
    reverted_judge_seq = NULL,
    reverted_matcher_model = NULL,
    reverted_sceptic_model = NULL,
    reverted_matcher_prompt_version = NULL,
    reverted_sceptic_prompt_version = NULL
WHERE identity_lane_memberships.status = 'active'
   OR (identity_lane_memberships.status = 'reverted'
       AND COALESCE(identity_lane_memberships.reverted_fingerprint, '') <> EXCLUDED.input_fingerprint
       AND ((identity_lane_memberships.reverted_judge_seq IS NOT NULL
             AND identity_lane_memberships.reverted_judge_prefix = :judge_prefix
             AND CAST(:judge_seq AS INTEGER) > identity_lane_memberships.reverted_judge_seq)
            OR COALESCE(identity_lane_memberships.reverted_matcher_model, '') <> EXCLUDED.matcher_model
            OR COALESCE(identity_lane_memberships.reverted_sceptic_model, '') <> EXCLUDED.sceptic_model
            OR COALESCE(identity_lane_memberships.reverted_matcher_prompt_version, '')
               <> EXCLUDED.matcher_prompt_version
            OR COALESCE(identity_lane_memberships.reverted_sceptic_prompt_version, '')
               <> EXCLUDED.sceptic_prompt_version))
RETURNING judgements, previous_verdict
"""

# A VETO: a row born reverted when none exists, or an active row reverted with this cause. A reverted
# row keeps its first cause; a withdrawn row is never touched.
_VETO_SQL = """
INSERT INTO identity_lane_memberships
    (anchor_kind, anchor_key, seller_domain, store_product_id, store_variant_id, market,
     source, found_by, stage, verdict, grain, fields_agreed, judge_version,
     matcher_model, sceptic_model, matcher_prompt_version, sceptic_prompt_version,
     input_fingerprint, status, first_verdict, judgements, created_at, last_judged_at,
     reverted_at, reverted_reason, reverted_fingerprint, reverted_judge_version,
     reverted_judge_prefix, reverted_judge_seq,
     reverted_matcher_model, reverted_sceptic_model, reverted_matcher_prompt_version,
     reverted_sceptic_prompt_version)
VALUES
    (:anchor_kind, :anchor_key, :seller_domain, :store_product_id, :store_variant_id, :market,
     'shopify_door', :found_by, 'request_judge', NULL, NULL, '', :judge_version,
     :matcher_model, :sceptic_model, :matcher_prompt_version, :sceptic_prompt_version,
     :input_fingerprint, 'reverted', 'not_shown', 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP,
     CURRENT_TIMESTAMP, :reason, :input_fingerprint, :judge_version,
     :judge_prefix, CAST(:judge_seq AS INTEGER),
     :matcher_model, :sceptic_model, :matcher_prompt_version,
     :sceptic_prompt_version)
ON CONFLICT (anchor_kind, anchor_key, seller_domain, store_product_id, store_variant_id, market) DO UPDATE SET
    status = 'reverted',
    reverted_at = EXCLUDED.reverted_at,
    reverted_reason = EXCLUDED.reverted_reason,
    reverted_fingerprint = EXCLUDED.reverted_fingerprint,
    reverted_judge_version = EXCLUDED.reverted_judge_version,
    reverted_judge_prefix = EXCLUDED.reverted_judge_prefix,
    reverted_judge_seq = EXCLUDED.reverted_judge_seq,
    reverted_matcher_model = EXCLUDED.reverted_matcher_model,
    reverted_sceptic_model = EXCLUDED.reverted_sceptic_model,
    reverted_matcher_prompt_version = EXCLUDED.reverted_matcher_prompt_version,
    reverted_sceptic_prompt_version = EXCLUDED.reverted_sceptic_prompt_version,
    previous_verdict = identity_lane_memberships.verdict,
    previous_judged_at = identity_lane_memberships.last_judged_at,
    last_judged_at = EXCLUDED.last_judged_at,
    judgements = identity_lane_memberships.judgements + 1
WHERE identity_lane_memberships.status = 'active'
RETURNING judgements
"""

# A DISAGREEMENT reverts an active row only; it never creates one.
_REVERT_SQL = """
UPDATE identity_lane_memberships
   SET status = 'reverted',
       reverted_at = CURRENT_TIMESTAMP,
       reverted_reason = :reason,
       reverted_fingerprint = :input_fingerprint,
       reverted_judge_version = :judge_version,
       reverted_judge_prefix = :judge_prefix,
       reverted_judge_seq = CAST(:judge_seq AS INTEGER),
       reverted_matcher_model = :matcher_model,
       reverted_sceptic_model = :sceptic_model,
       reverted_matcher_prompt_version = :matcher_prompt_version,
       reverted_sceptic_prompt_version = :sceptic_prompt_version,
       previous_verdict = verdict,
       previous_judged_at = last_judged_at,
       last_judged_at = CURRENT_TIMESTAMP,
       judgements = judgements + 1
 WHERE anchor_kind = :anchor_kind
   AND anchor_key = :anchor_key
   AND seller_domain = :seller_domain
   AND store_product_id = :store_product_id
   AND store_variant_id = :store_variant_id
   AND market = :market
   AND status = 'active'
RETURNING judgements
"""

# `found_by` IN (:found_a, :found_b): ('door_search', 'door_search') leaves out the sellers the catalog
# found (while IDENTITY_LANE_INTAKE_CATALOG_FOUND is off), ('door_search', 'catalog') keeps them.
_SELECT_POINTERS_SQL = """
SELECT seller_domain, store_product_id, store_variant_id, verdict, grain, input_fingerprint, last_judged_at
  FROM identity_lane_memberships
 WHERE anchor_kind = :anchor_kind
   AND anchor_key = :anchor_key
   AND market = :market
   AND status = 'active'
   AND found_by IN (:found_a, :found_b)
 ORDER BY last_judged_at DESC, id DESC
 LIMIT :limit
"""

# The cannot-link, for EXACTLY the caller's candidates: every reverted row among them, whoever found it.
# No LIMIT and no ordering cut: the pair key is unique, so eight candidates match at most eight rows. An
# unused slot is bound to '' and matches nothing (a stored seller domain is never empty).
_SELECT_BLOCKED_SQL = """
SELECT seller_domain, store_product_id, store_variant_id
  FROM identity_lane_memberships
 WHERE anchor_kind = :anchor_kind
   AND anchor_key = :anchor_key
   AND market = :market
   AND status = 'reverted'
   AND ((seller_domain = :d0 AND store_product_id = :p0 AND store_variant_id = :v0)
     OR (seller_domain = :d1 AND store_product_id = :p1 AND store_variant_id = :v1)
     OR (seller_domain = :d2 AND store_product_id = :p2 AND store_variant_id = :v2)
     OR (seller_domain = :d3 AND store_product_id = :p3 AND store_variant_id = :v3)
     OR (seller_domain = :d4 AND store_product_id = :p4 AND store_variant_id = :v4)
     OR (seller_domain = :d5 AND store_product_id = :p5 AND store_variant_id = :v5)
     OR (seller_domain = :d6 AND store_product_id = :p6 AND store_variant_id = :v6)
     OR (seller_domain = :d7 AND store_product_id = :p7 AND store_variant_id = :v7))
"""

# OUR OWN STORED MERCHANT DIRECTORY (the census population: be#2969's held domains, without the census
# fact table and never an admission row): a seller domain, or any host under it, in either table. One
# statement for the whole call. Each slot is `= :dN` or `LIKE :lN` ('%.' + the domain); an unused slot
# is bound to '' and matches nothing. The caller compares the answers on the registrable-domain form.
_DIRECTORY_SQL = """
SELECT shop_domain AS domain
  FROM tierb_cart_link_eligibility
 WHERE shop_domain IN (:d0, :d1, :d2, :d3, :d4, :d5, :d6, :d7)
    OR shop_domain LIKE :l0 OR shop_domain LIKE :l1 OR shop_domain LIKE :l2 OR shop_domain LIKE :l3
    OR shop_domain LIKE :l4 OR shop_domain LIKE :l5 OR shop_domain LIKE :l6 OR shop_domain LIKE :l7
UNION
SELECT merchant_domain AS domain
  FROM merchant_purchasability
 WHERE merchant_domain IN (:d0, :d1, :d2, :d3, :d4, :d5, :d6, :d7)
    OR merchant_domain LIKE :l0 OR merchant_domain LIKE :l1 OR merchant_domain LIKE :l2
    OR merchant_domain LIKE :l3 OR merchant_domain LIKE :l4 OR merchant_domain LIKE :l5
    OR merchant_domain LIKE :l6 OR merchant_domain LIKE :l7
"""

_KEY_COLUMNS = ("anchor_kind", "anchor_key", "seller_domain", "store_product_id", "store_variant_id", "market")
VERSION_COLUMNS = ("judge_version", "matcher_model", "sceptic_model", "matcher_prompt_version",
                   "sceptic_prompt_version")


def _key(pair: Pair) -> Dict[str, Any]:
    return {c: getattr(pair, c) for c in _KEY_COLUMNS}


def _judgement(pair: Pair) -> Dict[str, Any]:
    prefix, seq = judge_order(pair.judge_version)
    return {**_key(pair), **{c: getattr(pair, c) for c in VERSION_COLUMNS},
            "found_by": pair.found_by, "input_fingerprint": pair.input_fingerprint,
            "judge_prefix": prefix, "judge_seq": seq}


async def _fetch_one(sql: str, values: Dict[str, Any], timeout: float) -> Any:
    return await asyncio.wait_for(database.fetch_one(sql, values), timeout)


async def _status(pair: Pair) -> Optional[str]:
    row = await _fetch_one(_SELECT_STATUS_SQL, _key(pair), READ_TIMEOUT_SECONDS)
    return row["status"] if row is not None else None


def _kept_label(row: Any) -> str:
    if int(row["judgements"]) == 1:
        return INSERTED
    return REACTIVATED if row["previous_verdict"] == NOT_SHOWN else UPDATED


def _veto_label(row: Any) -> str:
    return INSERTED_REVERTED if int(row["judgements"]) == 1 else REVERTED_OUTCOME


async def _write(pair: Pair, sql: str, values: Dict[str, Any], label: Any,
                 none_labels: Dict[Optional[str], str]) -> str:
    """Send the pair's one statement and label it from RETURNING. When it returned nothing, the status
    is read only to say why; a row that reads `active` there met a concurrent writer, so the statement
    is sent once more."""
    for _ in range(WRITE_ATTEMPTS):
        row = await _fetch_one(sql, values, WRITE_TIMEOUT_SECONDS)
        if row is not None:
            return label(row)
        status = await _status(pair)
        if status in none_labels:
            return none_labels[status]
        if status != ACTIVE:
            break
    return RACED


async def record_pair(pair: Pair) -> str:
    """Keep, revert or hold one door pair under the write rules in the module header; the outcome.
    Never raises: any failure is `store_error`, with only the error's type logged."""
    try:
        if pair.verdict == NOT_SHOWN:
            if pair.not_shown_reason == NOT_RUN:
                return NOT_RUN_KEPT  # no judgement was made: nothing to revert, nothing to keep
            if pair.not_shown_reason not in (VETO, DISAGREED):
                return STORE_ERROR  # the route never sends one; refused rather than written
            values = {**_judgement(pair), "reason": pair.not_shown_reason}
            if pair.not_shown_reason == VETO and not pair.revert_only:
                return await _write(pair, _VETO_SQL, values, _veto_label,
                                    {REVERTED: ALREADY_REVERTED, WITHDRAWN: WITHDRAWN_KEPT})
            values.pop("found_by")
            return await _write(pair, _REVERT_SQL, values, lambda row: REVERTED_OUTCOME,
                                {None: NOT_SHOWN_NO_ROW, REVERTED: ALREADY_REVERTED, WITHDRAWN: WITHDRAWN_KEPT})
        if (pair.verdict not in KEPT_VERDICTS or pair.grain not in GRAINS or pair.not_shown_reason is not None
                or pair.revert_only):
            return STORE_ERROR  # the route never sends one; refused rather than written
        values = {**_judgement(pair), "verdict": pair.verdict, "grain": pair.grain,
                  "fields_agreed": ",".join(pair.fields_agreed)}
        return await _write(pair, _UPSERT_SQL, values, _kept_label,
                            {REVERTED: BLOCKED_REVERTED, WITHDRAWN: WITHDRAWN_KEPT})
    except Exception as error:  # noqa: BLE001 - a missing table and timeouts included
        logger.warning("identity_lane_memberships: write skipped error_type=%s", type(error).__name__)
        return STORE_ERROR


def _iso(value: Any) -> Optional[str]:
    """A stored time as ISO 8601 UTC (`...Z`). Postgres hands back a datetime, SQLite a string."""
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return None


def _ids(r: Any) -> Dict[str, Any]:
    return {"seller_domain": r["seller_domain"], "store_product_id": r["store_product_id"],
            "store_variant_id": r["store_variant_id"]}


def _candidate_binds(candidates: List[Dict[str, str]]) -> Dict[str, str]:
    binds: Dict[str, str] = {}
    for i in range(MAX_CANDIDATES):
        c = candidates[i] if i < len(candidates) else {}
        binds[f"d{i}"] = c.get("seller_domain", "")
        binds[f"p{i}"] = c.get("store_product_id", "")
        binds[f"v{i}"] = c.get("store_variant_id", "")
    return binds


async def read_lane(anchor_kind: str, anchor_key: str, market: str, *,
                    candidates: Optional[List[Dict[str, str]]] = None,
                    include_catalog_found: bool = False,
                    limit: int = MAX_POINTERS) -> Optional[Dict[str, List[Dict[str, Any]]]]:
    """For one anchor in one market:

      * `pointers`: the ACTIVE pairs, newest judged first, at most MAX_POINTERS (seller_domain,
        store_product_id, store_variant_id, verdict, grain, input_fingerprint, judged_at). Never a price or an
        availability: the caller re-reads both live from the door, and re-judges a pointer whose fresh inputs
        hash differently from `input_fingerprint`. Sellers the catalog found are left out unless
        `include_catalog_found`;
      * `blocked`: EXACTLY those of `candidates` (at most MAX_CANDIDATES, already in canonical form) that are
        reverted, whoever found them, in the candidates' order: the M7 cannot-link, never cut by a cap.

    None when the store cannot be read (missing table, timeout), or more candidates than MAX_CANDIDATES are
    given (the cannot-link would not cover them all). Never raises."""
    candidates = list(candidates or [])
    if len(candidates) > MAX_CANDIDATES:
        return None
    cap = max(0, min(int(limit), MAX_POINTERS))
    anchor = {"anchor_kind": anchor_kind, "anchor_key": anchor_key, "market": market}
    try:
        active = []
        if cap:
            active = await asyncio.wait_for(database.fetch_all(_SELECT_POINTERS_SQL, {
                **anchor, "limit": cap, "found_a": "door_search",
                "found_b": "catalog" if include_catalog_found else "door_search"}), READ_TIMEOUT_SECONDS)
        reverted = []
        if candidates:
            reverted = await asyncio.wait_for(database.fetch_all(
                _SELECT_BLOCKED_SQL, {**anchor, **_candidate_binds(candidates)}), READ_TIMEOUT_SECONDS)
    except Exception as error:  # noqa: BLE001
        logger.warning("identity_lane_memberships: read skipped error_type=%s", type(error).__name__)
        return None
    found = {(r["seller_domain"], r["store_product_id"], r["store_variant_id"]) for r in reverted or []}
    return {
        "pointers": [
            {**_ids(r), "verdict": r["verdict"], "grain": r["grain"], "input_fingerprint": r["input_fingerprint"],
             "judged_at": _iso(r["last_judged_at"])}
            for r in (active or [])[:cap]
        ],
        "blocked": [dict(c) for c in candidates
                    if (c["seller_domain"], c["store_product_id"], c["store_variant_id"]) in found],
    }


async def verified_seller_domains(domains: List[str]) -> Optional[set]:
    """Which of `domains` (registrable, canonical; at most MAX_DIRECTORY_DOMAINS) our own stored merchant
    directory holds: `tierb_cart_link_eligibility.shop_domain` or `merchant_purchasability.merchant_domain`,
    compared on the registrable-domain form. ONE statement. None when it cannot be read (a missing table
    included): the caller then treats every domain as unverified. Never raises."""
    from services.seller_identity import etld1

    wanted = sorted(set(domains))
    if not wanted:
        return set()
    if len(wanted) > MAX_DIRECTORY_DOMAINS:
        return None
    binds: Dict[str, str] = {}
    for i in range(MAX_DIRECTORY_DOMAINS):
        d = wanted[i] if i < len(wanted) else ""
        binds[f"d{i}"] = d
        binds[f"l{i}"] = f"%.{d}" if d else ""
    try:
        rows = await asyncio.wait_for(database.fetch_all(_DIRECTORY_SQL, binds), READ_TIMEOUT_SECONDS)
    except Exception as error:  # noqa: BLE001
        logger.warning("identity_lane_memberships: directory read skipped error_type=%s", type(error).__name__)
        return None
    held = set()
    for r in rows or []:
        try:
            held.add(etld1(normalize_directory_domain(r["domain"])))
        except Exception:  # noqa: BLE001 - an unreadable stored domain verifies nothing
            continue
    return {d for d in wanted if d in held}


async def read_pointers(anchor_kind: str, anchor_key: str, market: str, *, include_catalog_found: bool = False,
                        limit: int = MAX_POINTERS) -> Optional[List[Dict[str, Any]]]:
    """The `pointers` of read_lane alone, or None when the store cannot be read."""
    lane = await read_lane(anchor_kind, anchor_key, market, include_catalog_found=include_catalog_found,
                           limit=limit)
    return None if lane is None else lane["pointers"]
