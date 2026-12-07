"""The back-mark: marking the rows stored before an exclusion was written, and clearing them after its lift
(ADR-033 S6 "Exclusion, in stored state", S11; Amendment 3 item 2; phase 1 P3).

From migration 307 on, the database marks every row of the three tables as it is written or re-pointed
(`zz_seller_exclusion_mark`, while seller_admission_settings.marking is on). The rows already stored when a record
is written are not written again, so this sets their mark; after a lift, it clears the marks that record left.
It runs ONLY as a gated one-off with the owner's go (jobs/seller_exclusion_backmark.py), never on a schedule and
never from the admin route: the route answers `backmark: "pending"` with the command (`pending_backmark`).

ONE RECORD AT A TIME, ONE RULE. For the record, every row where the record and the row function disagree is
brought into line: a row the row function (seller_exclusion_for_seed / _for_offer / _for_product) says the record
covers and that does not carry it is marked; a row that carries the record's mark but that the function no longer
gives the record is set to what the function now says (another live record covering the row, or NULL). For a live
record that is the MARK pass, and its second half clears stale marks, such as a row whose domain moved while marking
was off. For a withdrawn record only the second half can apply: the CLEAR pass. No other record's mark is touched,
so lifting one of two overlapping exclusions leaves the row marked by the other, and a withdrawn record whose own
clear has not run keeps its marks.

THE SAME FUNCTION AS THE TRIGGER. On Postgres every mark is written as `excluded_by_admission_id =
seller_exclusion_for_<table>(<the row's key columns>)`, the function the trigger calls, so the two cannot disagree.
The trigger also fires on that UPDATE (it watches the mark column) and computes the same value. On SQLite, which
has no trigger and no such function, the code copy (services/seller_admission/row_keys.py) stands in; the
Postgres dialect gate holds the copies equal.

BOUNDED. Each table is walked by its primary key (a keyset cursor), BATCH_ROWS rows a batch, each batch in its
own transaction under `SET LOCAL statement_timeout = '5s'` and `lock_timeout = '3s'`, with the checkpoint
(seller_exclusion_backmark_runs: the last key, per record, pass and table) written in the same transaction, so a
run killed at any point resumes after the last committed batch. BATCH_SLEEP_SECONDS between batches.

THE CAP (Amendment 3 item 2). Before the mark pass writes anything it counts, read-only, every row the record would
mark; above BACKMARK_CAP_ROWS it writes nothing and stops, held for review (status `held_over_cap`); exactly
BACKMARK_CAP_ROWS goes on. While it runs, a batch that would take the record's valid marks (the rows it covers that
already carried its mark at the count, plus those set since) above the cap is rolled back and the run holds there.
Stale marks the pass clears never count. The clear pass has no cap: it only gives back what a record took. The
admin write refuses an exclusion whose dry run is over the cap (`over_backmark_cap`), so the trigger never marks
past it from a record this route wrote.

SERVING IS NOT REFRESHED BY DEFAULT (phase 1 P3 review). Nothing serves from the mark in phase 1, so rebuilding the
stored product views and recomputing row trust for the changed products would change what is served (a rebuild can
drop a view) with no exclusion benefit. `refresh_serving=True` (`--refresh-serving`, for phase 1 P4) calls, after
each batch and for the product keys it changed, catalog_row_trust_upserter.upsert_catalog_row_trust_many and
agent_pdp_view_assembler.refresh_agent_pdp_view_for_content_key (refresh_source REFRESH_SOURCE). A failed refresh
is counted and listed, and never undoes the batch. A seed changes its attached product's key. The dry run reports
how many products (`poke_product_keys`) and content keys (`poke_content_keys`) that would touch.

THE BRAND RE-MARK QUEUE. A product whose brand changed, and a product just inserted (offers written before their
product were judged with no brand), puts its key on seller_exclusion_remark_queue (migration 307's AFTER UPDATE OF
brand and AFTER INSERT triggers, while marking is on and a live exclusion exists); `drain_remark_queue` re-marks
that product's offers through the offer function and removes the key. One product per transaction, and it never
waits for a writer: it claims the queue row FIRST (FOR UPDATE SKIP LOCKED: a row a writer is enqueueing is left for
the next drain), then locks the product's offers with NOWAIT (an offer a writer holds leaves the product queued,
`skipped_busy`). Waiting on either, in either order, is how a drain deadlocked with a live writer. It never moves a
mark that names a WITHDRAWN record: that record's own clear pass does (its own go). Every apply run drains it after
its pass.

KNOWN LIMITS (kept as they are; services/seller_admission/row_keys.py says more): an offer with no address of its
own never falls back to its product's domain, and a seed's brand is read in the backend serving order only (not
the gateway's `brand_name` / `merchant_display_name`).

MARKING OFF. When seller_admission_settings.marking is false the database marks nothing, so neither does this: a
run with --apply is refused (`marking_off`); the dry run still counts. RUNBOOK: after marking goes from off back to
on, run the back-mark for EVERY live exclusion record; rows written meanwhile kept whatever mark they had.

THE EXPIRY SWEEP (`expiry_sweep`) withdraws every live `excluded` record whose expires_at has passed
(withdrawn_by 'expiry', with the time in the reason) and runs its clear pass; it also retries the clear of every
record it withdrew before whose marks remain. Its status is `incomplete` when a clear is refused or pending. Called
by hand (jobs/seller_exclusion_expiry_sweep.py) and later by phase 1 P9's daily check; nothing schedules it here.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Awaitable, Callable, Dict, List, Mapping, Optional, Sequence, Set

import db.database as _db_core
from db.database import database
from services.seller_admission import row_keys
from services.seller_admission.constants import BACKMARK_CAP_ROWS

logger = logging.getLogger(__name__)

TABLES = ("external_product_seeds", "catalog_offers", "catalog_products")
MARK = "mark"
CLEAR = "clear"
BATCH_ROWS = 500
#: A pass ends with a fresh count of what the record covers. Out of line there (a row a writer in flight wrote under an
#: older snapshot, behind the walk; a mark that changed while marking was off; a table a checkpoint called done), its
#: table is walked again from the start, at most this many walks in all; then the run stops as `out_of_line`.
VERIFY_ROUNDS = 3
BATCH_SLEEP_SECONDS = 0.2
COUNT_BATCH_ROWS = 5000
CONTENT_KEY_BATCH = 1000
STATEMENT_TIMEOUT = "5s"
LOCK_TIMEOUT = "3s"
REFRESH_SOURCE = "seller_exclusion_backmark"
ONEOFF_RUNNER = "scripts/ops/run_oneoff_job.sh"
JOB_MODULE = "jobs.seller_exclusion_backmark"
EXPIRY_WITHDRAWN_BY = "expiry"

#: Every refusal of an apply run, by code.
BACKMARK_REFUSALS = ("record_not_found", "not_an_exclusion", "marking_off", "record_rules_off")


class BackmarkRefused(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class _HeldOverCap(Exception):
    pass


class _Busy(Exception):
    """A writer holds one of the product's offers: the drain leaves the product queued."""


# ── the statements ─────────────────────────────────────────────────────────────────────────────────────────────
# Module constants at their call sites (and `if IS_POSTGRES:` splits), so tests/test_repo_sql_prepare_postgres.py
# plans every one against the migrated schema, migration 307 included.

_RECORD_SQL = "SELECT id, tier, withdrawn_at, expires_at FROM seller_admissions WHERE id = :id"
_MARKING_SQL = "SELECT marking FROM seller_admission_settings WHERE id"
#: Migration 304's record rules are the one rule for a record's key, tier and covered merchant ids (307 holds none of
#: its own): its two guards on seller_admissions, there, enabled (O or A) and pinned, and no replica session that would
#: skip them. A mark names a record and stands for what it covers, so nothing is marked or cleared while they are off.
#: Postgres only: the SQLite suite has no triggers.
_RECORD_RULES_SQL = """
SELECT public.seller_exclusion_record_rules_in_force() AND current_setting('session_replication_role') <> 'replica'
    AS in_force
"""
_LIVE_RECORDS_SQL = """
SELECT id, selling_domain, brand_key, market, covered_merchant_ids
FROM seller_admissions
WHERE tier = 'excluded' AND withdrawn_at IS NULL
ORDER BY id
"""
_STATEMENT_TIMEOUT_SQL = "SET LOCAL statement_timeout = '5s'"
_LOCK_TIMEOUT_SQL = "SET LOCAL lock_timeout = '3s'"
#: Every transaction of the job pins its path too: its statements name tables unqualified (the SQLite arm shares
#: them), and a session's temp tables would otherwise come first.
_PIN_PATH_SQL = "SET LOCAL search_path = pg_catalog, public, pg_temp"
#: SQLSTATEs that end a batch without being a fault: a statement or lock timeout, a deadlock, a serialization failure.
RETRYABLE_SQLSTATES = frozenset({"57014", "55P03", "40P01", "40001"})

_CHECKPOINT_GET_SQL = """
SELECT last_key, rows_scanned, rows_changed, status FROM seller_exclusion_backmark_runs
WHERE admission_id = :id AND pass = :pass AND table_name = :t
"""
_CHECKPOINT_PUT_SQL = """
INSERT INTO seller_exclusion_backmark_runs
    (admission_id, pass, table_name, last_key, rows_scanned, rows_changed, status, started_at, updated_at)
VALUES (:id, :pass, :t, :last_key, :scanned, :changed, :status, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
ON CONFLICT (admission_id, pass, table_name) DO UPDATE SET
    last_key = EXCLUDED.last_key,
    rows_scanned = EXCLUDED.rows_scanned,
    rows_changed = EXCLUDED.rows_changed,
    status = EXCLUDED.status,
    updated_at = CURRENT_TIMESTAMP
"""
_CHECKPOINT_RESET_SQL = "DELETE FROM seller_exclusion_backmark_runs WHERE admission_id = :id AND pass = :pass"
_CHECKPOINT_RESET_TABLE_SQL = """
DELETE FROM seller_exclusion_backmark_runs WHERE admission_id = :id AND pass = :pass AND table_name = :t
"""

# external_product_seeds
_SEED_KEYS_SQL = "SELECT id AS k FROM external_product_seeds WHERE id > :after ORDER BY id LIMIT :n"
_SEED_COUNT_SQL_POSTGRES = """
SELECT count(*) AS scanned, max(b.k) AS last_key,
       count(*) FILTER (WHERE b.fresh = :rid) AS covered,
       count(*) FILTER (WHERE b.cur = :rid) AS marked,
       count(*) FILTER (WHERE b.fresh = :rid AND b.cur IS DISTINCT FROM :rid) AS to_set,
       count(*) FILTER (WHERE b.cur = :rid AND b.fresh IS DISTINCT FROM :rid) AS to_clear,
       array_agg(DISTINCT b.pk) FILTER (WHERE b.pk IS NOT NULL
           AND ((b.fresh = :rid AND b.cur IS DISTINCT FROM :rid) OR (b.cur = :rid AND b.fresh IS DISTINCT FROM :rid)))
           AS changing_pks
FROM (
    SELECT id AS k, excluded_by_admission_id AS cur, attached_product_key AS pk,
           seller_exclusion_for_seed(domain, canonical_url, destination_url, seed_data, price_currency, seller_ref)
               AS fresh
    FROM external_product_seeds
    WHERE id > :after
    ORDER BY id
    LIMIT :n
) b
"""
_SEED_SYNC_SQL_POSTGRES = """
UPDATE external_product_seeds
SET excluded_by_admission_id = seller_exclusion_for_seed(
    domain, canonical_url, destination_url, seed_data, price_currency, seller_ref)
WHERE id = ANY(:keys)
  AND ((seller_exclusion_for_seed(domain, canonical_url, destination_url, seed_data, price_currency, seller_ref) = :rid
        AND excluded_by_admission_id IS DISTINCT FROM :rid)
       OR (excluded_by_admission_id = :rid
           AND seller_exclusion_for_seed(domain, canonical_url, destination_url, seed_data, price_currency, seller_ref)
               IS DISTINCT FROM :rid))
RETURNING id AS k, attached_product_key AS product_key, excluded_by_admission_id IS NOT DISTINCT FROM :rid AS is_set
"""
_SEED_ROWS_SQL_SQLITE = """
SELECT id AS k, domain, canonical_url, destination_url, seed_data, price_currency, seller_ref,
       attached_product_key AS product_key, excluded_by_admission_id AS cur
FROM external_product_seeds
WHERE id > :after
ORDER BY id
LIMIT :n
"""
_SEED_SET_SQL = "UPDATE external_product_seeds SET excluded_by_admission_id = :v WHERE id = :k"

# catalog_offers
_OFFER_KEYS_SQL = "SELECT offer_id AS k FROM catalog_offers WHERE offer_id > :after ORDER BY offer_id LIMIT :n"
_OFFER_COUNT_SQL_POSTGRES = """
SELECT count(*) AS scanned, max(b.k) AS last_key,
       count(*) FILTER (WHERE b.fresh = :rid) AS covered,
       count(*) FILTER (WHERE b.cur = :rid) AS marked,
       count(*) FILTER (WHERE b.fresh = :rid AND b.cur IS DISTINCT FROM :rid) AS to_set,
       count(*) FILTER (WHERE b.cur = :rid AND b.fresh IS DISTINCT FROM :rid) AS to_clear,
       array_agg(DISTINCT b.pk) FILTER (WHERE b.pk IS NOT NULL
           AND ((b.fresh = :rid AND b.cur IS DISTINCT FROM :rid) OR (b.cur = :rid AND b.fresh IS DISTINCT FROM :rid)))
           AS changing_pks
FROM (
    SELECT offer_id AS k, excluded_by_admission_id AS cur, product_key AS pk,
           seller_exclusion_for_offer(source_domain, offer_payload, currency, product_key, merchant_id) AS fresh
    FROM catalog_offers
    WHERE offer_id > :after
    ORDER BY offer_id
    LIMIT :n
) b
"""
_OFFER_SYNC_SQL_POSTGRES = """
UPDATE catalog_offers
SET excluded_by_admission_id = seller_exclusion_for_offer(source_domain, offer_payload, currency, product_key, merchant_id)
WHERE offer_id = ANY(:keys)
  AND ((seller_exclusion_for_offer(source_domain, offer_payload, currency, product_key, merchant_id) = :rid
        AND excluded_by_admission_id IS DISTINCT FROM :rid)
       OR (excluded_by_admission_id = :rid
           AND seller_exclusion_for_offer(source_domain, offer_payload, currency, product_key, merchant_id)
               IS DISTINCT FROM :rid))
RETURNING offer_id AS k, product_key, excluded_by_admission_id IS NOT DISTINCT FROM :rid AS is_set
"""
_OFFER_ROWS_SQL_SQLITE = """
SELECT co.offer_id AS k, co.source_domain, co.offer_payload, co.currency, co.product_key, co.merchant_id,
       co.excluded_by_admission_id AS cur, cp.brand AS product_brand
FROM catalog_offers co
LEFT JOIN catalog_products cp ON cp.product_key = co.product_key
WHERE co.offer_id > :after
ORDER BY co.offer_id
LIMIT :n
"""
_OFFER_SET_SQL = "UPDATE catalog_offers SET excluded_by_admission_id = :v WHERE offer_id = :k"

# catalog_products
_PRODUCT_KEYS_SQL = "SELECT product_key AS k FROM catalog_products WHERE product_key > :after ORDER BY product_key LIMIT :n"
_PRODUCT_COUNT_SQL_POSTGRES = """
SELECT count(*) AS scanned, max(b.k) AS last_key,
       count(*) FILTER (WHERE b.fresh = :rid) AS covered,
       count(*) FILTER (WHERE b.cur = :rid) AS marked,
       count(*) FILTER (WHERE b.fresh = :rid AND b.cur IS DISTINCT FROM :rid) AS to_set,
       count(*) FILTER (WHERE b.cur = :rid AND b.fresh IS DISTINCT FROM :rid) AS to_clear,
       array_agg(DISTINCT b.pk) FILTER (WHERE b.pk IS NOT NULL
           AND ((b.fresh = :rid AND b.cur IS DISTINCT FROM :rid) OR (b.cur = :rid AND b.fresh IS DISTINCT FROM :rid)))
           AS changing_pks
FROM (
    SELECT product_key AS k, excluded_by_admission_id AS cur, product_key AS pk,
           seller_exclusion_for_product(source_domain, brand, merchant_id) AS fresh
    FROM catalog_products
    WHERE product_key > :after
    ORDER BY product_key
    LIMIT :n
) b
"""
_PRODUCT_SYNC_SQL_POSTGRES = """
UPDATE catalog_products
SET excluded_by_admission_id = seller_exclusion_for_product(source_domain, brand, merchant_id)
WHERE product_key = ANY(:keys)
  AND ((seller_exclusion_for_product(source_domain, brand, merchant_id) = :rid
        AND excluded_by_admission_id IS DISTINCT FROM :rid)
       OR (excluded_by_admission_id = :rid
           AND seller_exclusion_for_product(source_domain, brand, merchant_id) IS DISTINCT FROM :rid))
RETURNING product_key AS k, product_key, excluded_by_admission_id IS NOT DISTINCT FROM :rid AS is_set
"""
_PRODUCT_ROWS_SQL_SQLITE = """
SELECT product_key AS k, source_domain, brand, merchant_id, product_key, excluded_by_admission_id AS cur
FROM catalog_products
WHERE product_key > :after
ORDER BY product_key
LIMIT :n
"""
_PRODUCT_SET_SQL = "UPDATE catalog_products SET excluded_by_admission_id = :v WHERE product_key = :k"

# the brand re-mark queue
_QUEUE_COUNT_SQL = "SELECT count(*) AS n FROM seller_exclusion_remark_queue"
_QUEUE_CLAIM_SQL_POSTGRES = """
SELECT product_key, enqueued_at FROM seller_exclusion_remark_queue
WHERE product_key > :after
ORDER BY product_key
LIMIT 1
FOR UPDATE SKIP LOCKED
"""
_QUEUE_CLAIM_SQL_SQLITE = """
SELECT product_key, enqueued_at FROM seller_exclusion_remark_queue WHERE product_key > :after ORDER BY product_key LIMIT 1
"""
_QUEUE_LOCK_OFFERS_SQL_POSTGRES = "SELECT offer_id FROM catalog_offers WHERE product_key = :pk FOR UPDATE NOWAIT"
_QUEUE_REMARK_SQL_POSTGRES = """
UPDATE catalog_offers
SET excluded_by_admission_id = seller_exclusion_for_offer(source_domain, offer_payload, currency, product_key, merchant_id)
WHERE product_key = :pk
  AND excluded_by_admission_id IS DISTINCT FROM
      seller_exclusion_for_offer(source_domain, offer_payload, currency, product_key, merchant_id)
  AND (excluded_by_admission_id IS NULL
       OR EXISTS (SELECT 1 FROM seller_admissions a
                  WHERE a.id = catalog_offers.excluded_by_admission_id AND a.withdrawn_at IS NULL))
RETURNING offer_id AS k, product_key
"""
_QUEUE_OFFERS_SQL_SQLITE = """
SELECT co.offer_id AS k, co.source_domain, co.offer_payload, co.currency, co.product_key, co.merchant_id,
       co.excluded_by_admission_id AS cur, cp.brand AS product_brand
FROM catalog_offers co
LEFT JOIN catalog_products cp ON cp.product_key = co.product_key
WHERE co.product_key = :pk
"""
_QUEUE_DONE_SQL = "DELETE FROM seller_exclusion_remark_queue WHERE product_key = :pk AND enqueued_at = :at"

# the pokes
_CONTENT_KEYS_SQL_POSTGRES = """
SELECT DISTINCT content_key FROM catalog_products WHERE product_key = ANY(:pks) AND content_key IS NOT NULL
"""
_CONTENT_KEY_SQL_SQLITE = "SELECT content_key FROM catalog_products WHERE product_key = :pk AND content_key IS NOT NULL"

# the expiry sweep
_EXPIRED_SQL = """
SELECT id, selling_domain, brand_key, expires_at FROM seller_admissions
WHERE tier = 'excluded' AND withdrawn_at IS NULL AND expires_at IS NOT NULL AND expires_at <= :now
ORDER BY id
"""
_EXPIRE_SQL = """
UPDATE seller_admissions
SET withdrawn_at = CURRENT_TIMESTAMP,
    withdrawn_by = 'expiry',
    withdraw_reason = :reason,
    updated_at = CURRENT_TIMESTAMP
WHERE id = :id AND tier = 'excluded' AND withdrawn_at IS NULL AND expires_at IS NOT NULL AND expires_at <= :now
RETURNING id
"""
#: Records the sweep withdrew before whose marks remain (a clear refused, held off or cut short): retried.
_EXPIRED_UNCLEARED_SQL = """
SELECT a.id FROM seller_admissions a
WHERE a.tier = 'excluded' AND a.withdrawn_at IS NOT NULL AND a.withdrawn_by = 'expiry'
  AND (EXISTS (SELECT 1 FROM external_product_seeds s WHERE s.excluded_by_admission_id = a.id)
       OR EXISTS (SELECT 1 FROM catalog_offers o WHERE o.excluded_by_admission_id = a.id)
       OR EXISTS (SELECT 1 FROM catalog_products p WHERE p.excluded_by_admission_id = a.id))
ORDER BY a.id
"""


@dataclass(frozen=True)
class _Table:
    name: str
    keys_sql: str
    count_sql: str
    sync_sql: str
    rows_sql: str
    set_sql: str
    fresh: Callable[[Sequence[Mapping[str, Any]], Mapping[str, Any]], Optional[int]]


def _seed_fresh(records: Sequence[Mapping[str, Any]], row: Mapping[str, Any]) -> Optional[int]:
    return row_keys.seed_exclusion(records, row)


def _offer_fresh(records: Sequence[Mapping[str, Any]], row: Mapping[str, Any]) -> Optional[int]:
    return row_keys.offer_exclusion(records, row, row.get("product_brand"))


def _product_fresh(records: Sequence[Mapping[str, Any]], row: Mapping[str, Any]) -> Optional[int]:
    return row_keys.product_exclusion(records, row)


_SPECS: Dict[str, _Table] = {
    "external_product_seeds": _Table(
        "external_product_seeds", _SEED_KEYS_SQL, _SEED_COUNT_SQL_POSTGRES, _SEED_SYNC_SQL_POSTGRES,
        _SEED_ROWS_SQL_SQLITE, _SEED_SET_SQL, _seed_fresh,
    ),
    "catalog_offers": _Table(
        "catalog_offers", _OFFER_KEYS_SQL, _OFFER_COUNT_SQL_POSTGRES, _OFFER_SYNC_SQL_POSTGRES,
        _OFFER_ROWS_SQL_SQLITE, _OFFER_SET_SQL, _offer_fresh,
    ),
    "catalog_products": _Table(
        "catalog_products", _PRODUCT_KEYS_SQL, _PRODUCT_COUNT_SQL_POSTGRES, _PRODUCT_SYNC_SQL_POSTGRES,
        _PRODUCT_ROWS_SQL_SQLITE, _PRODUCT_SET_SQL, _product_fresh,
    ),
}


def _out_of_line(rid: int, fresh: Optional[int], cur: Optional[int]) -> bool:
    """The record and the row function disagree about the row: it should carry the record and does not, or it
    carries the record and should not."""
    return (fresh == rid and cur != rid) or (cur == rid and fresh != rid)


# ── small reads ────────────────────────────────────────────────────────────────────────────────────────────────


@asynccontextmanager
async def read_committed(db: Any) -> AsyncIterator[None]:
    """A transaction at READ COMMITTED, named rather than the role's default: migration 304 refuses a withdrawal (a
    lift, an expiry) and a hold at any other level, because a snapshot older than its lock would misread the seller's
    records. SQLite has no levels: the statement runs as it is.

    Inside a transaction the caller already opened, the level is the caller's (a nested transaction is a savepoint and
    cannot change it): the statement then runs in a savepoint, and 304 answers a wrong level with its own named refusal.
    (databases 0.7 keeps a connection's open transactions in `_transaction_stack`.)"""
    if not _db_core.IS_POSTGRES:
        yield
        return
    if getattr(db.connection(), "_transaction_stack", None):
        async with db.transaction():
            yield
        return
    async with db.transaction(isolation="read_committed"):
        # A withdrawal waits for a writer's lock on its record at most this long, then fails by SQLSTATE (55P03):
        # the admin lift answers it, the sweep reports it and goes on with the next record.
        await db.execute(_LOCK_TIMEOUT_SQL)
        yield


async def record_rules_in_force(db: Any = None) -> bool:
    """True when migration 304's record rules are on (see _RECORD_RULES_SQL). Unreadable is False."""
    db = db or database
    if not _db_core.IS_POSTGRES:
        return True
    try:
        return (await db.fetch_val(_RECORD_RULES_SQL)) is True
    except Exception:  # noqa: BLE001 - an unreadable catalog is "not in force"
        return False


async def _refuse_unless_record_rules(db: Any) -> None:
    if not await record_rules_in_force(db):
        raise BackmarkRefused(
            "record_rules_off",
            "migration 304's record rules are not in force (its guards on seller_admissions are missing, disabled or "
            "unpinned, or the session skips triggers): nothing is marked or cleared",
        )


async def marking_state(db: Any = None) -> Optional[bool]:
    """seller_admission_settings.marking, or None when it cannot be read."""
    db = db or database
    try:
        row = await db.fetch_one(_MARKING_SQL)
    except Exception:  # noqa: BLE001 - reported as unknown, never as on
        logger.warning("seller exclusion: the marking setting could not be read", exc_info=True)
        return None
    return bool(row["marking"]) if row is not None else None


def backmark_commands(record_id: int) -> Dict[str, str]:
    base = f"{ONEOFF_RUNNER} -m {JOB_MODULE} --admission-id {int(record_id)}"
    return {"backmark_dry_run_command": base, "backmark_apply_command": f"{base} --apply"}


async def pending_backmark(record_id: int, db: Any = None) -> Dict[str, Any]:
    """What the admin route answers after a write or a lift: the back-mark is pending, as a gated one-off."""
    marking = await marking_state(db)
    out: Dict[str, Any] = {
        "backmark": "pending",
        "backmark_record_id": int(record_id),
        **backmark_commands(record_id),
        "backmark_note": "the stored rows are marked by a gated one-off with the owner's go: run the dry run "
                         "first, then the apply",
        "marking": marking,
    }
    if marking is False:
        out["marking_note"] = ("marking is off (seller_admission_settings.marking): the record is stored, but no "
                               "row is marked, by the database or by the back-mark, until marking is on")
    elif marking is None:
        out["marking_note"] = "the marking setting could not be read"
    return out


async def _live_records(db: Any) -> List[Dict[str, Any]]:
    return [dict(r) for r in await db.fetch_all(_LIVE_RECORDS_SQL)]


async def _record(db: Any, admission_id: int) -> Optional[Dict[str, Any]]:
    row = await db.fetch_one(_RECORD_SQL, {"id": int(admission_id)})
    return dict(row) if row is not None else None


def _pass_for(record: Mapping[str, Any]) -> str:
    return MARK if record["withdrawn_at"] is None else CLEAR


# ── the counts ─────────────────────────────────────────────────────────────────────────────────────────────────


def _zero() -> Dict[str, int]:
    return {"scanned": 0, "covered": 0, "marked": 0, "to_set": 0, "to_clear": 0}


async def _count_table(db: Any, spec: _Table, rid: int, batch: int, changing: Set[str]) -> Dict[str, int]:
    """Read-only, in keyset batches: rows scanned; rows the record covers (`covered`), carries (`marked`), would
    get (`to_set`) and would lose (`to_clear`). The product keys of the rows that would change go to `changing`."""
    totals = _zero()
    after = ""
    while True:
        if _db_core.IS_POSTGRES:
            async with db.transaction():
                await db.execute(_STATEMENT_TIMEOUT_SQL)
                await db.execute(_PIN_PATH_SQL)
                row = dict(await db.fetch_one(spec.count_sql, {"after": after, "n": batch, "rid": rid}))
            scanned = int(row["scanned"] or 0)
            for name in ("covered", "marked", "to_set", "to_clear"):
                totals[name] += int(row[name] or 0)
            changing.update(str(pk) for pk in (row["changing_pks"] or []))
            last = row["last_key"]
        else:
            rows = [dict(r) for r in await db.fetch_all(spec.rows_sql, {"after": after, "n": batch})]
            records = await _live_records(db)
            scanned = len(rows)
            for r in rows:
                fresh, cur = spec.fresh(records, r), r["cur"]
                totals["covered"] += int(fresh == rid)
                totals["marked"] += int(cur == rid)
                totals["to_set"] += int(fresh == rid and cur != rid)
                totals["to_clear"] += int(cur == rid and fresh != rid)
                if _out_of_line(rid, fresh, cur) and r.get("product_key"):
                    changing.add(str(r["product_key"]))
            last = rows[-1]["k"] if rows else None
        totals["scanned"] += scanned
        if scanned < batch or last is None:
            return totals
        after = str(last)


async def _content_key_count(db: Any, product_keys: Set[str]) -> int:
    keys = sorted(product_keys)
    found: Set[str] = set()
    if _db_core.IS_POSTGRES:
        for start in range(0, len(keys), CONTENT_KEY_BATCH):
            rows = await db.fetch_all(_CONTENT_KEYS_SQL_POSTGRES, {"pks": keys[start:start + CONTENT_KEY_BATCH]})
            found.update(r["content_key"] for r in rows)
    else:
        for pk in keys:
            row = await db.fetch_one(_CONTENT_KEY_SQL_SQLITE, {"pk": pk})
            if row is not None:
                found.add(row["content_key"])
    return len(found)


async def count_backmark(admission_id: int, *, db: Any = None, batch: int = COUNT_BATCH_ROWS) -> Dict[str, Any]:
    """Per table the counts of `_count_table`, and under "_pokes" the products and content keys a serving refresh
    after the run would touch."""
    db = db or database
    changing: Set[str] = set()
    out: Dict[str, Any] = {name: await _count_table(db, _SPECS[name], int(admission_id), batch, changing)
                           for name in TABLES}
    out["_pokes"] = {"poke_product_keys": len(changing), "poke_content_keys": await _content_key_count(db, changing)}
    return out


# ── the pokes ──────────────────────────────────────────────────────────────────────────────────────────────────


async def poke_product_keys(product_keys: Sequence[str], *, db: Any = None) -> Dict[str, Any]:
    """Row trust for every product key, then the stored product view of every content key they carry."""
    from services.agent_pdp_view_assembler import refresh_agent_pdp_view_for_content_key
    from services.catalog_row_trust_upserter import upsert_catalog_row_trust_many

    db = db or database
    keys = sorted({str(k) for k in product_keys if k})
    out: Dict[str, Any] = {"product_keys": len(keys), "trust": 0, "views": 0, "failed": []}
    if not keys:
        return out
    try:
        out["trust"] = int(await upsert_catalog_row_trust_many(db=db, product_keys=keys) or 0)
    except Exception as exc:  # noqa: BLE001 - a refresh never undoes a committed mark
        out["failed"].append({"step": "row_trust", "error": f"{type(exc).__name__}: {exc}"[:200]})
    try:
        if _db_core.IS_POSTGRES:
            content_keys = [r["content_key"] for r in await db.fetch_all(_CONTENT_KEYS_SQL_POSTGRES, {"pks": keys})]
        else:
            content_keys = []
            for pk in keys:
                row = await db.fetch_one(_CONTENT_KEY_SQL_SQLITE, {"pk": pk})
                if row is not None:
                    content_keys.append(row["content_key"])
    except Exception as exc:  # noqa: BLE001
        out["failed"].append({"step": "content_keys", "error": f"{type(exc).__name__}: {exc}"[:200]})
        return out
    for ck in sorted(set(content_keys)):
        try:
            out["views"] += int(bool(await refresh_agent_pdp_view_for_content_key(
                ck, refresh_source=REFRESH_SOURCE, db=db)))
        except Exception as exc:  # noqa: BLE001
            out["failed"].append({"step": "agent_pdp_view", "content_key": ck,
                                  "error": f"{type(exc).__name__}: {exc}"[:200]})
    return out


Poke = Callable[[Sequence[str]], Awaitable[Dict[str, Any]]]
Progress = Callable[[Dict[str, Any]], None]


def _log_progress(event: Dict[str, Any]) -> None:
    logger.info("seller exclusion back-mark: %s", event)


async def _no_poke(_keys: Sequence[str]) -> Dict[str, Any]:  # pragma: no cover - never called
    raise AssertionError("a serving refresh was called with refresh_serving off")


# ── one batch ──────────────────────────────────────────────────────────────────────────────────────────────────


async def _apply_batch(db: Any, spec: _Table, rid: int, after: str, batch: int):
    """Inside the caller's transaction: (keys scanned, changed rows as (key, product_key, set to the record))."""
    if _db_core.IS_POSTGRES:
        keys = [r["k"] for r in await db.fetch_all(spec.keys_sql, {"after": after, "n": batch})]
        if not keys:
            return [], []
        rows = await db.fetch_all(spec.sync_sql, {"keys": keys, "rid": rid})
        return keys, [(r["k"], r["product_key"], bool(r["is_set"])) for r in rows]
    rows = [dict(r) for r in await db.fetch_all(spec.rows_sql, {"after": after, "n": batch})]
    records = await _live_records(db)
    changed = []
    for r in rows:
        fresh, cur = spec.fresh(records, r), r["cur"]
        if _out_of_line(rid, fresh, cur):
            await db.execute(spec.set_sql, {"v": fresh, "k": r["k"]})
            changed.append((r["k"], r.get("product_key"), fresh == rid))
    return [r["k"] for r in rows], changed


async def _checkpoint(db: Any, rid: int, pass_: str, table: str) -> Dict[str, Any]:
    row = await db.fetch_one(_CHECKPOINT_GET_SQL, {"id": rid, "pass": pass_, "t": table})
    if row is None:
        return {"last_key": "", "rows_scanned": 0, "rows_changed": 0, "status": "new"}
    return dict(row)


async def _put_checkpoint(db: Any, rid: int, pass_: str, table: str, cp: Mapping[str, Any]) -> None:
    await db.execute(_CHECKPOINT_PUT_SQL, {
        "id": rid, "pass": pass_, "t": table, "last_key": cp["last_key"], "scanned": int(cp["rows_scanned"]),
        "changed": int(cp["rows_changed"]), "status": cp["status"],
    })


# ── the run ────────────────────────────────────────────────────────────────────────────────────────────────────


@dataclass
class _Run:
    rid: int
    pass_: str
    batch: int
    sleep: Callable[[float], Awaitable[Any]]
    poke: Optional[Poke]
    progress: Progress
    cap: int
    #: Rows the record covers that already carried its mark at the count: its valid marks. Stale marks excluded.
    valid_at_start: int = 0
    set_total: int = 0
    changed_total: int = 0
    tables: Dict[str, Dict[str, Any]] = field(default_factory=dict)


async def _walk_table(db: Any, run: _Run, table: str) -> str:
    """One table's pass, from its checkpoint. Returns 'done' or 'held_over_cap'."""
    spec = _SPECS[table]
    cp = await _checkpoint(db, run.rid, run.pass_, table)
    summary = run.tables.setdefault(table, {"scanned": 0, "changed": 0, "set": 0, "cleared": 0, "pokes": [],
                                            "resumed_after": None})
    if cp["status"] == "done":
        summary["status"] = "done"
        summary["already_done"] = True
        return "done"
    if cp["last_key"]:
        summary["resumed_after"] = cp["last_key"]
    while True:
        try:
            async with db.transaction():
                if _db_core.IS_POSTGRES:
                    await db.execute(_STATEMENT_TIMEOUT_SQL)
                    await db.execute(_PIN_PATH_SQL)
                    await db.execute(_LOCK_TIMEOUT_SQL)
                keys, changed = await _apply_batch(db, spec, run.rid, cp["last_key"], run.batch)
                sets = sum(1 for _, _, is_set in changed if is_set)
                if run.pass_ == MARK and run.valid_at_start + run.set_total + sets > run.cap:
                    raise _HeldOverCap()
                done = len(keys) < run.batch
                cp = {
                    "last_key": str(keys[-1]) if keys else cp["last_key"],
                    "rows_scanned": int(cp["rows_scanned"]) + len(keys),
                    "rows_changed": int(cp["rows_changed"]) + len(changed),
                    "status": "done" if done else "running",
                }
                await _put_checkpoint(db, run.rid, run.pass_, table, cp)
        except _HeldOverCap:
            held = dict(cp, status="held_over_cap")
            await _put_checkpoint(db, run.rid, run.pass_, table, held)
            summary["status"] = "held_over_cap"
            run.progress({"table": table, "status": "held_over_cap", "last_key": cp["last_key"]})
            return "held_over_cap"
        except Exception as exc:  # noqa: BLE001 - only the named SQLSTATEs end the pass; anything else is a fault
            code = _sqlstate(exc)
            if code not in RETRYABLE_SQLSTATES:
                raise
            # The batch rolled back; every batch before it is committed and checkpointed: a rerun resumes there.
            summary["status"] = "interrupted"
            summary["sqlstate"] = code
            run.progress({"table": table, "status": "interrupted", "sqlstate": code, "last_key": cp["last_key"]})
            return "interrupted"
        run.set_total += sets
        run.changed_total += len(changed)
        summary["scanned"] += len(keys)
        summary["changed"] += len(changed)
        summary["set"] += sets
        summary["cleared"] += len(changed) - sets
        run.progress({"table": table, "pass": run.pass_, "batch_rows": len(keys), "changed": len(changed),
                      "set": sets, "last_key": cp["last_key"], "changed_total": run.changed_total})
        if changed and run.poke is not None:
            summary["pokes"].append(await run.poke([pk for _, pk, _ in changed if pk]))
        if done:
            summary["status"] = "done"
            return "done"
        await run.sleep(BATCH_SLEEP_SECONDS)


async def run_backmark(
    admission_id: int,
    *,
    apply: bool = False,
    restart: bool = False,
    refresh_serving: bool = False,
    db: Any = None,
    batch: int = BATCH_ROWS,
    count_batch: int = COUNT_BATCH_ROWS,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    poke: Optional[Poke] = None,
    progress: Progress = _log_progress,
) -> Dict[str, Any]:
    """The back-mark of one record. Dry run (counts only) unless `apply`. Serving is refreshed only with
    `refresh_serving` (then `poke`, else the real refresh). Raises BackmarkRefused."""
    db = db or database
    rid = int(admission_id)
    record = await _record(db, rid)
    if record is None:
        raise BackmarkRefused("record_not_found", f"no seller admission record {rid}")
    if record["tier"] != "excluded":
        raise BackmarkRefused("not_an_exclusion", f"record {rid} is a {record['tier']!r} record, not an exclusion")
    pass_ = _pass_for(record)
    marking = await marking_state(db)
    counts = await count_backmark(rid, db=db, batch=count_batch)
    pokes = counts.pop("_pokes", {"poke_product_keys": 0, "poke_content_keys": 0})
    covered = sum(c["covered"] for c in counts.values())
    summary: Dict[str, Any] = {
        "admission_id": rid,
        "pass": pass_,
        "apply": bool(apply),
        "marking": marking,
        "refresh_serving": bool(refresh_serving),
        "backmark_cap_rows": BACKMARK_CAP_ROWS,
        "counts": counts,
        "rows_covered": covered,
        "rows_to_set": sum(c["to_set"] for c in counts.values()),
        "rows_to_clear": sum(c["to_clear"] for c in counts.values()),
        **pokes,
    }
    if pass_ == MARK and covered > BACKMARK_CAP_ROWS:
        summary.update(status="held_over_cap", held_at="count")
        progress({"status": "held_over_cap", "held_at": "count", "rows_covered": covered})
        return summary
    if not apply:
        summary["status"] = "dry_run"
        return summary
    if marking is not True:
        raise BackmarkRefused("marking_off", "marking is off (seller_admission_settings.marking): nothing is marked")
    await _refuse_unless_record_rules(db)
    if restart:
        await db.execute(_CHECKPOINT_RESET_SQL, {"id": rid, "pass": pass_})
    serving_poke = (poke or (lambda pks: poke_product_keys(pks, db=db))) if refresh_serving else None
    run = _Run(
        rid=rid, pass_=pass_, batch=int(batch), sleep=sleep, poke=serving_poke, progress=progress,
        cap=BACKMARK_CAP_ROWS,
        valid_at_start=sum(c["covered"] - c["to_set"] for c in counts.values()),
    )
    status = "done"
    summary["verify"] = []
    for round_ in range(1, VERIFY_ROUNDS + 1):
        for table in TABLES:
            walked = await _walk_table(db, run, table)
            if walked in ("held_over_cap", "interrupted"):
                status = walked
                summary["held_at" if walked == "held_over_cap" else "interrupted_at"] = table
                break
        if status in ("held_over_cap", "interrupted"):
            break
        # The verifying count: a finished checkpoint is never taken as proof that the marks are right.
        fresh = await count_backmark(rid, db=db, batch=count_batch)
        fresh.pop("_pokes", None)
        out_of_line = {t: c["to_set"] + c["to_clear"] for t, c in fresh.items() if c["to_set"] + c["to_clear"]}
        summary["verify"].append({"round": round_, "out_of_line": out_of_line})
        if not out_of_line:
            break
        if round_ == VERIFY_ROUNDS:
            status = "out_of_line"
            summary["out_of_line"] = out_of_line
            progress({"status": "out_of_line", "out_of_line": out_of_line, "rounds": round_})
            break
        for table in out_of_line:
            await db.execute(_CHECKPOINT_RESET_TABLE_SQL, {"id": rid, "pass": pass_, "t": table})
            run.tables.pop(table, None)
        run.valid_at_start = sum(c["covered"] - c["to_set"] for c in fresh.values())
        run.set_total = 0
        progress({"status": "walking_again", "out_of_line": out_of_line, "round": round_ + 1})
    summary["tables"] = run.tables
    summary["rows_changed"] = run.changed_total
    summary["rows_set"] = run.set_total
    summary["status"] = status
    if status == "done":
        summary["remark_queue"] = await drain_remark_queue(
            apply=True, db=db, refresh_serving=refresh_serving, poke=poke, progress=progress)
    return summary


# ── the brand re-mark queue ────────────────────────────────────────────────────────────────────────────────────


#: SQLSTATE lock_not_available: what FOR UPDATE NOWAIT raises when a writer holds the row.
LOCK_NOT_AVAILABLE = "55P03"


def _sqlstate(exc: BaseException) -> Optional[str]:
    """The SQLSTATE of a driver error (asyncpg: `sqlstate`; psycopg: `pgcode`), through its causes."""
    seen = 0
    while exc is not None and seen < 5:
        code = getattr(exc, "sqlstate", None) or getattr(exc, "pgcode", None)
        if code:
            return str(code)
        exc, seen = exc.__cause__ or exc.__context__, seen + 1
    return None


async def _remark_one(db: Any, product_key: str) -> int:
    """Inside the caller's transaction, after the queue row is claimed: re-mark the product's offers."""
    if _db_core.IS_POSTGRES:
        try:
            async with db.transaction():  # a savepoint: a NOWAIT refusal rolls back only this
                await db.fetch_all(_QUEUE_LOCK_OFFERS_SQL_POSTGRES, {"pk": product_key})
        except Exception as exc:  # noqa: BLE001 - only lock_not_available (SQLSTATE 55P03) is "busy"
            if _sqlstate(exc) == LOCK_NOT_AVAILABLE:
                raise _Busy() from exc
            raise
        return len(await db.fetch_all(_QUEUE_REMARK_SQL_POSTGRES, {"pk": product_key}))
    records = await _live_records(db)
    live = {int(r["id"]) for r in records}
    n = 0
    for offer in [dict(r) for r in await db.fetch_all(_QUEUE_OFFERS_SQL_SQLITE, {"pk": product_key})]:
        fresh = _offer_fresh(records, offer)
        if fresh != offer["cur"] and (offer["cur"] is None or int(offer["cur"]) in live):
            await db.execute(_OFFER_SET_SQL, {"v": fresh, "k": offer["k"]})
            n += 1
    return n


async def drain_remark_queue(
    *,
    apply: bool = False,
    db: Any = None,
    refresh_serving: bool = False,
    poke: Optional[Poke] = None,
    progress: Progress = _log_progress,
) -> Dict[str, Any]:
    """Re-mark the offers of every product key on the queue, one product per transaction, and remove each key.
    A key a writer holds, or whose offers a writer holds, stays queued for the next drain."""
    db = db or database
    queued = int((await db.fetch_one(_QUEUE_COUNT_SQL))["n"])
    out: Dict[str, Any] = {"queued": queued, "drained": 0, "offers_changed": 0, "skipped_busy": 0}
    if not apply or not queued:
        out["left_in_queue"] = queued
        return out
    if await marking_state(db) is not True:
        raise BackmarkRefused("marking_off", "marking is off (seller_admission_settings.marking): nothing is marked")
    await _refuse_unless_record_rules(db)
    serving_poke = (poke or (lambda pks: poke_product_keys(pks, db=db))) if refresh_serving else None
    after = ""
    while True:
        claimed = None
        n = 0
        try:
            async with db.transaction():
                if _db_core.IS_POSTGRES:
                    await db.execute(_STATEMENT_TIMEOUT_SQL)
                    await db.execute(_PIN_PATH_SQL)
                    await db.execute(_LOCK_TIMEOUT_SQL)
                    row = await db.fetch_one(_QUEUE_CLAIM_SQL_POSTGRES, {"after": after})
                else:
                    row = await db.fetch_one(_QUEUE_CLAIM_SQL_SQLITE, {"after": after})
                if row is None:
                    break
                claimed = dict(row)
                after = claimed["product_key"]
                n = await _remark_one(db, claimed["product_key"])
                await db.execute(_QUEUE_DONE_SQL, {"pk": claimed["product_key"], "at": claimed["enqueued_at"]})
        except _Busy:
            out["skipped_busy"] += 1
            continue
        except Exception as exc:  # noqa: BLE001 - only the named SQLSTATEs; the product stays queued
            if _sqlstate(exc) not in RETRYABLE_SQLSTATES:
                raise
            out["skipped_error"] = out.get("skipped_error", 0) + 1
            continue
        out["drained"] += 1
        out["offers_changed"] += n
        if n and serving_poke is not None:
            await serving_poke([claimed["product_key"]])
    out["left_in_queue"] = int((await db.fetch_one(_QUEUE_COUNT_SQL))["n"])
    progress({"remark_queue": True, **out})
    return out


# ── the expiry sweep ───────────────────────────────────────────────────────────────────────────────────────────


def _db_time(moment: datetime) -> Any:
    if _db_core.IS_POSTGRES:
        return moment
    return moment.astimezone(timezone.utc).replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S.%f")


def _iso(moment: Any) -> str:
    if isinstance(moment, datetime):
        moment = moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)
        return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    return str(moment)


async def _clear(db: Any, rid: int, backmark_kwargs: Mapping[str, Any], *, restart: bool = False) -> Dict[str, Any]:
    try:
        return await run_backmark(rid, apply=True, db=db, restart=restart, **backmark_kwargs)
    except BackmarkRefused as exc:
        return {"status": "pending", "refused": exc.code, "message": exc.message, **backmark_commands(rid)}


async def _clear_or_report(db: Any, rid: int, backmark_kwargs: Mapping[str, Any], out: Dict[str, Any], *,
                           restart: bool = False) -> Dict[str, Any]:
    try:
        return await _clear(db, rid, backmark_kwargs, restart=restart)
    except Exception as exc:  # noqa: BLE001 - only the named SQLSTATEs
        if _sqlstate(exc) not in RETRYABLE_SQLSTATES:
            raise
        out["errors"][rid] = {"step": "clear", "sqlstate": _sqlstate(exc)}
        return {"status": "pending", "sqlstate": _sqlstate(exc), **backmark_commands(rid)}


async def expiry_sweep(
    *,
    apply: bool = False,
    now: Optional[datetime] = None,
    db: Any = None,
    **backmark_kwargs: Any,
) -> Dict[str, Any]:
    """Withdraw every live exclusion past its expires_at (withdrawn_by 'expiry') and run its clear pass; retry the
    clear of every record the sweep withdrew before whose marks remain. A dry run lists both and writes nothing.
    `status` is 'done', 'incomplete' (a clear refused, pending or not finished) or 'dry_run'."""
    db = db or database
    now = now or datetime.now(timezone.utc)
    expired = [dict(r) for r in await db.fetch_all(_EXPIRED_SQL, {"now": _db_time(now)})]
    uncleared = [int(r["id"]) for r in await db.fetch_all(_EXPIRED_UNCLEARED_SQL)]
    out: Dict[str, Any] = {
        "apply": bool(apply),
        "now": _iso(now),
        "expired": [{"record_id": int(r["id"]), "selling_domain": r["selling_domain"], "brand_key": r["brand_key"],
                     "expires_at": _iso(r["expires_at"])} for r in expired],
        "uncleared": uncleared,
        "withdrawn": [],
        "backmarks": {},
    }
    if not apply:
        out["status"] = "dry_run"
        return out
    await _refuse_unless_record_rules(db)
    out["errors"] = {}
    for r in expired:
        reason = f"expired at {_iso(r['expires_at'])} (ADR-033 S11 expiry sweep)"
        # One record at a time: a timeout or a deadlock on one is reported and the sweep goes on with the rest.
        try:
            async with read_committed(db):
                row = await db.fetch_one(_EXPIRE_SQL, {"id": int(r["id"]), "reason": reason, "now": _db_time(now)})
        except Exception as exc:  # noqa: BLE001 - only the named SQLSTATEs
            if _sqlstate(exc) not in RETRYABLE_SQLSTATES:
                raise
            out["errors"][int(r["id"])] = {"step": "withdraw", "sqlstate": _sqlstate(exc)}
            continue
        if row is None:
            continue  # withdrawn by someone else meanwhile
        rid = int(row["id"])
        out["withdrawn"].append(rid)
        out["backmarks"][rid] = await _clear_or_report(db, rid, backmark_kwargs, out)
    for rid in uncleared:
        if rid not in out["backmarks"]:
            # A retry walks the record's clear pass from the start: its checkpoint may say done while marks remain.
            out["backmarks"][rid] = await _clear_or_report(db, rid, backmark_kwargs, out, restart=True)
    incomplete = sorted(set(rid for rid, result in out["backmarks"].items() if result.get("status") != "done")
                        | set(out["errors"]))
    out["incomplete"] = incomplete
    out["status"] = "incomplete" if incomplete else "done"
    return out
