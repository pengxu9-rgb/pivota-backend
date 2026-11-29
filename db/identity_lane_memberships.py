"""Request-judge memberships: the write-back of live get_offers (migration 305).

ADR-032 Amendment 1 item 7: a decision made in a request is recorded as an M7 membership with its
stage, models and fingerprints, under M3's storage rule. After a get_offers answer the gateway sends
the pairs its live search judged (routes/identity_lane_intake.py); this module keeps them and reads
them back. One row per (anchor, door pointer) in `identity_lane_memberships`.

WHAT IS KEPT (ADR-031 D1 and Amendment 1 item 3, from a DOOR only): the pointer (registrable seller
domain, the store's own product id and variant id, the market), our verdict and grain, which fields
agreed (names from the judge's closed list, never values), the judge version, the matcher and sceptic
model ids and prompt versions, and a sha256 of the judged inputs. NOTHING ELSE: no price, title, URL,
image, description or other listing text. A platform CATALOG pair never reaches this module (the
route refuses it per pair, `catalog_not_kept`), and the table's CHECK admits the door's source only.

A SEPARATE TABLE (see migration 305's header). No existing reader names it: the catalog arm, the
group lane (routes/agent_shop_gateway._read_resolved_members) and the autogrouper never see these
rows. tests/test_identity_lane_memberships.py holds that as a text check over the repo.

THE WRITE RULES, each pair its own conditional statement on the database's clock:

  * confirmed / likely, NO ROW: inserted `active`.
  * confirmed / likely, ACTIVE ROW: every decision column and `last_judged_at` are replaced (a re-judge
    with a different fingerprint updates verdict, fingerprint and time).
  * confirmed / likely, REVERTED ROW (M7 cannot-link): re-activated ONLY when the input fingerprint or
    the judge version differs from the ones that reverted it. The same inputs judged by the same judge
    leave it reverted (`blocked_reverted`).
  * confirmed / likely, WITHDRAWN ROW: left as it is (`withdrawn_kept`). Withdrawal is not the
    intake's to undo.
  * not_shown, ACTIVE or REVERTED ROW: marked `reverted` (never deleted; the decision columns keep the
    state before), with the fingerprint and judge version that reverted it and `reverted_at`.
  * not_shown, NO ROW (or a withdrawn one): nothing written (`not_shown_no_row` / `withdrawn_kept`).
    A not_shown verdict only ever reverts.

NEVER RAISES. A missing table (305 is applied in production by hand, after its PR has merged), a slow
or failed statement: the pair's outcome is `store_error` and nothing is claimed written. The reader
answers None (unreadable) so the route can tell "no pointers" from "could not read".

NO STARTUP HEAL. The SQLite tests build their own copy of the table.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from db.database import database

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

#: The most pointers one read returns, newest judged first.
MAX_POINTERS = 8

WRITE_TIMEOUT_SECONDS = 2.0
READ_TIMEOUT_SECONDS = 1.5

# Per-pair outcomes (the route counts them; nothing else is logged).
INSERTED = "inserted"
UPDATED = "updated"
REACTIVATED = "reactivated"
BLOCKED_REVERTED = "blocked_reverted"
REVERTED_OUTCOME = "reverted"
NOT_SHOWN_NO_ROW = "not_shown_no_row"
WITHDRAWN_KEPT = "withdrawn_kept"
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
    verdict: str
    grain: Optional[str]
    fields_agreed: Tuple[str, ...]
    judge_version: str
    matcher_model: str
    sceptic_model: str
    matcher_prompt_version: str
    sceptic_prompt_version: str
    input_fingerprint: str


# ── statements (module-level literals; one text for both dialects: CURRENT_TIMESTAMP is portable) ──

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

# The WHERE of the DO UPDATE is the M7 rule: an active row is re-judged; a reverted row comes back only
# on changed inputs or a changed judge; a withdrawn row is never touched.
_UPSERT_SQL = """
INSERT INTO identity_lane_memberships
    (anchor_kind, anchor_key, seller_domain, store_product_id, store_variant_id, market,
     source, stage, verdict, grain, fields_agreed, judge_version,
     matcher_model, sceptic_model, matcher_prompt_version, sceptic_prompt_version,
     input_fingerprint, status, created_at, last_judged_at)
VALUES
    (:anchor_kind, :anchor_key, :seller_domain, :store_product_id, :store_variant_id, :market,
     'shopify_door', 'request_judge', :verdict, :grain, :fields_agreed, :judge_version,
     :matcher_model, :sceptic_model, :matcher_prompt_version, :sceptic_prompt_version,
     :input_fingerprint, 'active', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
ON CONFLICT (anchor_kind, anchor_key, seller_domain, store_product_id, store_variant_id, market) DO UPDATE SET
    verdict = EXCLUDED.verdict,
    grain = EXCLUDED.grain,
    fields_agreed = EXCLUDED.fields_agreed,
    judge_version = EXCLUDED.judge_version,
    matcher_model = EXCLUDED.matcher_model,
    sceptic_model = EXCLUDED.sceptic_model,
    matcher_prompt_version = EXCLUDED.matcher_prompt_version,
    sceptic_prompt_version = EXCLUDED.sceptic_prompt_version,
    input_fingerprint = EXCLUDED.input_fingerprint,
    last_judged_at = EXCLUDED.last_judged_at,
    status = 'active'
WHERE identity_lane_memberships.status = 'active'
   OR (identity_lane_memberships.status = 'reverted'
       AND (COALESCE(identity_lane_memberships.reverted_fingerprint, '') <> EXCLUDED.input_fingerprint
            OR COALESCE(identity_lane_memberships.reverted_judge_version, '') <> EXCLUDED.judge_version))
RETURNING status
"""

# M7 undo: a not_shown verdict reverts; it never deletes, and it never touches a withdrawn row.
_REVERT_SQL = """
UPDATE identity_lane_memberships
   SET status = 'reverted',
       reverted_at = CURRENT_TIMESTAMP,
       reverted_fingerprint = :input_fingerprint,
       reverted_judge_version = :judge_version,
       last_judged_at = CURRENT_TIMESTAMP
 WHERE anchor_kind = :anchor_kind
   AND anchor_key = :anchor_key
   AND seller_domain = :seller_domain
   AND store_product_id = :store_product_id
   AND store_variant_id = :store_variant_id
   AND market = :market
   AND status IN ('active', 'reverted')
RETURNING status
"""

_SELECT_POINTERS_SQL = """
SELECT seller_domain, store_product_id, store_variant_id, verdict, grain, last_judged_at
  FROM identity_lane_memberships
 WHERE anchor_kind = :anchor_kind
   AND anchor_key = :anchor_key
   AND market = :market
   AND status = 'active'
 ORDER BY last_judged_at DESC, id DESC
 LIMIT :limit
"""

_KEY_COLUMNS = ("anchor_kind", "anchor_key", "seller_domain", "store_product_id", "store_variant_id", "market")


def _key(pair: Pair) -> Dict[str, Any]:
    return {c: getattr(pair, c) for c in _KEY_COLUMNS}


def _values(pair: Pair) -> Dict[str, Any]:
    return {
        **_key(pair),
        "verdict": pair.verdict,
        "grain": pair.grain,
        "fields_agreed": ",".join(pair.fields_agreed),
        "judge_version": pair.judge_version,
        "matcher_model": pair.matcher_model,
        "sceptic_model": pair.sceptic_model,
        "matcher_prompt_version": pair.matcher_prompt_version,
        "sceptic_prompt_version": pair.sceptic_prompt_version,
        "input_fingerprint": pair.input_fingerprint,
    }


async def _fetch_one(sql: str, values: Dict[str, Any], timeout: float) -> Any:
    return await asyncio.wait_for(database.fetch_one(sql, values), timeout)


async def record_pair(pair: Pair) -> str:
    """Keep (or revert) one door pair under the write rules in the module header; the outcome. Never
    raises: any failure is `store_error`, with only the error's type logged."""
    try:
        prior_row = await _fetch_one(_SELECT_STATUS_SQL, _key(pair), READ_TIMEOUT_SECONDS)
        prior = prior_row["status"] if prior_row is not None else None
        if pair.verdict == NOT_SHOWN:
            if prior is None:
                return NOT_SHOWN_NO_ROW
            if prior == WITHDRAWN:
                return WITHDRAWN_KEPT
            values = {**_key(pair), "input_fingerprint": pair.input_fingerprint,
                      "judge_version": pair.judge_version}
            done = await _fetch_one(_REVERT_SQL, values, WRITE_TIMEOUT_SECONDS)
            return REVERTED_OUTCOME if done is not None else WITHDRAWN_KEPT
        if pair.verdict not in KEPT_VERDICTS or pair.grain not in GRAINS:
            return STORE_ERROR  # the route never sends one; refused rather than written
        if prior == WITHDRAWN:
            return WITHDRAWN_KEPT
        done = await _fetch_one(_UPSERT_SQL, _values(pair), WRITE_TIMEOUT_SECONDS)
        if done is None:
            return BLOCKED_REVERTED if prior == REVERTED else WITHDRAWN_KEPT
        if prior is None:
            return INSERTED
        return REACTIVATED if prior == REVERTED else UPDATED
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


async def read_pointers(anchor_kind: str, anchor_key: str, market: str, *,
                        limit: int = MAX_POINTERS) -> Optional[List[Dict[str, Any]]]:
    """The ACTIVE pointers for one anchor in one market, newest judged first, at most MAX_POINTERS.

    Each: seller_domain, store_product_id, store_variant_id, verdict, grain, judged_at. Never a price
    or an availability: the caller re-reads both live from the door. None when the store cannot be
    read (missing table, timeout). Never raises."""
    cap = max(0, min(int(limit), MAX_POINTERS))
    if cap == 0:
        return []
    try:
        rows = await asyncio.wait_for(
            database.fetch_all(_SELECT_POINTERS_SQL, {"anchor_kind": anchor_kind, "anchor_key": anchor_key,
                                                      "market": market, "limit": cap}),
            READ_TIMEOUT_SECONDS)
    except Exception as error:  # noqa: BLE001
        logger.warning("identity_lane_memberships: read skipped error_type=%s", type(error).__name__)
        return None
    return [
        {
            "seller_domain": r["seller_domain"],
            "store_product_id": r["store_product_id"],
            "store_variant_id": r["store_variant_id"],
            "verdict": r["verdict"],
            "grain": r["grain"],
            "judged_at": _iso(r["last_judged_at"]),
        }
        for r in (rows or [])[:cap]
    ]
