"""Retention of the purchase door's idempotency keys: spend each request fingerprint after its purchase.

`reap_agentic_purchase_keys` (one table, every rail: Reap `rp_…`, A2A `ap_…` and Shop Pay `sp_…` purchases,
plus `refused:…` tombstones) kept every row's `request_hash` forever, and that value is a fingerprint of the request, the
buyer's email and address included (services/purchase_request_fingerprint). The owner's rule: no buyer
contact outlives its purchase.

SPENT, NOT DELETED. The ROW stays: it is what stops a second purchase under the same key ("age never
authorizes a second possibly charged checkout"; a deleted key would let a stale retry open a new purchase),
and nothing in it but `request_hash` derives from the buyer's contact. Only `request_hash` is overwritten
with `SPENT`, which matches no request: a retry of a spent key is `409 idempotency_key_spent`, naming the
purchase when the key opened one, and the caller reads that purchase.

ELIGIBLE, all of:
  * opened more than `max_age_seconds` ago (the caller passes 71 h: the A2A buyer terms promise deletion
    within 72 h of opening, and the same schedule arithmetic as the contact purge keeps that);
  * not already spent;
  * the key's purchase is TERMINAL (completed, failed, refused, expired, in all three ledgers: no state
    leaves those), or the key never opened one: a `refused:<reason>` tombstone, or an `rp_`/`ap_`/`sp_` id
    with no row in its ledger.
NEVER ELIGIBLE: a key whose purchase is still live (contact re-entry, `POST …/resume`, compares the original
request against this value while the purchase can still move), an operator's retirement fence
(`refused:attempt_retired:…`, whose receipt in `reap_unopened_attempt_retirements` re-checks it), and a
purchase id of a rail this module does not know (left alone, never guessed terminal). While the Shop Pay
ledger's table does not exist (migration 316 is hand-applied, ADR-036), an `sp_` key is left alone too, and
the statement never names the missing table.

Bounded: at most `limit` rows per statement, oldest first; Postgres skips rows another run holds. Returns a
count only; nothing about a row is logged.
"""

from __future__ import annotations

from db.a2a_rail_ledger import TERMINAL_STATES as _A2A_TERMINAL
from db.database import IS_POSTGRES, database
from db.reap_agentic_ledger import TERMINAL_STATES as _REAP_TERMINAL
from db.shop_pay_rail_ledger import TERMINAL_STATES as _SHOP_PAY_TERMINAL
from services.purchase_request_fingerprint import SPENT

#: The retirement fence's purchase-id prefix (services/reap_unopened_attempt.MARKER).
_RETIREMENT_PREFIX = "refused:attempt_retired:"


def _states(states) -> str:
    # Constants of the ledgers, never input: inlined so both dialects read one statement.
    return ", ".join("'%s'" % s for s in sorted(states))


_ELIGIBLE = f"""
       k.request_hash <> :spent
   AND k.created_at < {{cutoff}}
   AND substr(k.purchase_id, 1, {len(_RETIREMENT_PREFIX)}) <> '{_RETIREMENT_PREFIX}'
   AND (
        substr(k.purchase_id, 1, 8) = 'refused:'
     OR (substr(k.purchase_id, 1, 3) = 'rp_' AND NOT EXISTS (
            SELECT 1 FROM reap_agentic_purchases p
             WHERE p.id = k.purchase_id AND p.state NOT IN ({_states(_REAP_TERMINAL)})))
     OR (substr(k.purchase_id, 1, 3) = 'ap_' AND NOT EXISTS (
            SELECT 1 FROM a2a_rail_purchases a
             WHERE a.id = k.purchase_id AND a.state NOT IN ({_states(_A2A_TERMINAL)})))
     {{shop_pay}}
   )
"""

#: The Shop Pay branch, named only while its table exists (`_shop_pay_table_exists`).
_SHOP_PAY_BRANCH = f"""OR (substr(k.purchase_id, 1, 3) = 'sp_' AND NOT EXISTS (
            SELECT 1 FROM shop_pay_purchases s
             WHERE s.id = k.purchase_id AND s.state NOT IN ({_states(_SHOP_PAY_TERMINAL)})))"""

_SPEND_TEMPLATE_PG = """
    WITH picked AS MATERIALIZED (
        SELECT k.agent_id, k.agent_user_ref_hash, k.idempotency_key
          FROM reap_agentic_purchase_keys k
         WHERE {eligible}
         ORDER BY k.created_at
         LIMIT :limit
           FOR UPDATE OF k SKIP LOCKED
    )
    UPDATE reap_agentic_purchase_keys t
       SET request_hash = :spent
      FROM picked
     WHERE t.agent_id = picked.agent_id
       AND t.agent_user_ref_hash = picked.agent_user_ref_hash
       AND t.idempotency_key = picked.idempotency_key
       AND t.request_hash <> :spent
    RETURNING 1
"""
_PG_CUTOFF = "clock_timestamp() - (:max_age_seconds * INTERVAL '1 second')"

_SPEND_TEMPLATE_SQLITE = """
    UPDATE reap_agentic_purchase_keys
       SET request_hash = :spent
     WHERE rowid IN (
            SELECT k.rowid FROM reap_agentic_purchase_keys k
             WHERE {eligible}
             ORDER BY k.created_at
             LIMIT :limit
           )
       AND request_hash <> :spent
    RETURNING 1
"""
_SQLITE_CUTOFF = "datetime('now', '-' || :max_age_seconds || ' seconds')"


def spend_sql(*, postgres: bool, shop_pay: bool) -> str:
    """The one statement for a dialect, with the Shop Pay branch only when its table exists."""
    eligible = _ELIGIBLE.format(cutoff=_PG_CUTOFF if postgres else _SQLITE_CUTOFF,
                                shop_pay=_SHOP_PAY_BRANCH if shop_pay else "")
    return (_SPEND_TEMPLATE_PG if postgres else _SPEND_TEMPLATE_SQLITE).format(eligible=eligible)


async def _shop_pay_table_exists() -> bool:
    if IS_POSTGRES:
        # Resolved through the search_path, exactly as the unqualified name in the statement is.
        return bool(await database.fetch_val("SELECT to_regclass('shop_pay_purchases') IS NOT NULL"))
    return bool(await database.fetch_val(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'shop_pay_purchases'"))

MIN_AGE_SECONDS = 3600
MAX_AGE_SECONDS = 30 * 86400


async def spend_stale_request_hashes(*, max_age_seconds: int, limit: int = 200) -> int:
    """Overwrite `request_hash` with SPENT on up to `limit` eligible key rows; the count overwritten."""
    if type(max_age_seconds) is not int or not MIN_AGE_SECONDS <= max_age_seconds <= MAX_AGE_SECONDS:
        raise ValueError("max_age_seconds out of range")
    if type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError("limit out of range")
    values = {"spent": SPENT, "max_age_seconds": max_age_seconds, "limit": limit}
    sql = spend_sql(postgres=IS_POSTGRES, shop_pay=await _shop_pay_table_exists())
    rows = await database.fetch_all(sql, values)
    return len(rows)
