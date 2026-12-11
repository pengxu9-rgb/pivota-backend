"""The buyer's acceptance of Pivota's terms and privacy policy on an AgenPas page (migrations 289, 293, 317).

One row per (rail, rail purchase id, step, approval epoch): the link holder ticked "I agree" on Pivota's
own page before the rail's card page (`card_binding`) or approval page (`approval`) was opened to them, or
(A2A only) before the buyer's shipping-address form was shown (`shipping_address`, migration 293), or (the Shop Pay
rail, ADR-036) before the page opened Shop's sign-in for them (`wallet_sign_in`, migration 317).
services/payment_orchestration/purchase_consent.py decides when a row is needed and whether a request may
write one; routes/agent_internal_commerce_purchases.py is the one writer.

INSERT-ONLY. There is no UPDATE and no DELETE of this table anywhere in the repo (a test greps for one).
It is not in either rail's transition field list, and no PII scrub or purchase cleanup touches it: a
purchase that ends keeps the record of what its buyer accepted, and the row holds no PII to scrub (no IP,
no user agent, no email; `rail_buyer_ref` is the rail's opaque enrollment / member id, never shown).

KEYED ON THE RAIL ID, not the `pp_` parent: the write does not need the parent row (it is healed best
effort), and `purchase_id` is filled when the parent is known. `approval_epoch` is 0 for `card_binding`
and `shipping_address`, and the purchase's approval number for `approval` (purchase_consent.approval_epoch).

A double click is one row: the INSERT is ON CONFLICT DO NOTHING on the unique key, and the row that exists
afterwards is SELECTed back (on Postgres an `ON CONFLICT DO NOTHING ... RETURNING` returns nothing for the
loser, so "which row won" is always the re-select, as in db/reap_agentic_ledger).

Opens no transactions. Every statement is a module-level literal; dialect splits are if/else statements
(the PREPARE gate's rule, tests/test_repo_sql_prepare_postgres.py).
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime
from typing import Any, Dict, FrozenSet, Iterable, Optional, Tuple

from db.database import IS_POSTGRES, database
from db.reap_agentic_ledger import _bind_dt, _normalize_row

logger = logging.getLogger(__name__)

#: The buyer steps a consent unlocks. The CHECK below holds the same strings; a test parses them back. A step
#: is at most 16 characters (the column): "shipping_address" is exactly 16, "wallet_sign_in" 14.
STEPS = ("card_binding", "approval", "shipping_address", "wallet_sign_in")
#: The step CHECK, as migration 289 built it, as 293 widened it (adding `shipping_address`) and as it is now (317 added
#: `wallet_sign_in`, written `step::text IN`: the one spelling PostgreSQL prints back the same after a dump and restore,
#: as 316 writes the parent's). `_CREATE_TABLE_PG` carries the current one; `_WIDEN_STEP_CHECK_DDL` widens a table
#: built with the 289 one to 293's; the 317 heal below widens it the rest of the way.
_STEP_CHECK_289 = "step IN ('card_binding', 'approval')"
_STEP_CHECK_293 = "step IN ('card_binding', 'approval', 'shipping_address')"
_STEP_CHECK = "step::text IN ('card_binding', 'approval', 'shipping_address', 'wallet_sign_in')"
#: What the record is evidence of: the holder of the AgenPas link accepted on Pivota's page. The agent
#: holds the link too; the record does not claim more than that (docs/agent_purchases_routes.md).
EVIDENCE = ("link_holder_on_pivota_page",)
#: The rails, as the CHECK lists them: 'shop_pay' since migration 317 (ADR-036).
RAILS = ("reap", "a2a", "shop_pay")
_RAIL_CHECK_289 = "rail IN ('reap', 'a2a')"
_RAIL_CHECK = "rail::text IN ('reap', 'a2a', 'shop_pay')"

_CREATE_TABLE_PG = """
CREATE TABLE IF NOT EXISTS agent_purchase_consents (
    id VARCHAR(40) PRIMARY KEY,
    purchase_id VARCHAR(64),
    rail VARCHAR(16) NOT NULL CONSTRAINT ck_agent_purchase_consents_rail CHECK (rail::text IN ('reap', 'a2a', 'shop_pay')),
    rail_purchase_id VARCHAR(64) NOT NULL,
    agent_id VARCHAR(128) NOT NULL,
    step VARCHAR(16) NOT NULL CONSTRAINT ck_agent_purchase_consents_step CHECK (step::text IN ('card_binding', 'approval', 'shipping_address', 'wallet_sign_in')),
    approval_epoch INTEGER NOT NULL DEFAULT 0 CONSTRAINT ck_agent_purchase_consents_epoch CHECK (approval_epoch >= 0),
    terms_version VARCHAR(32) NOT NULL,
    privacy_version VARCHAR(32) NOT NULL,
    terms_url TEXT NOT NULL,
    privacy_url TEXT NOT NULL,
    evidence VARCHAR(40) NOT NULL CONSTRAINT ck_agent_purchase_consents_evidence CHECK (evidence IN ('link_holder_on_pivota_page')),
    rail_buyer_ref VARCHAR(128),
    offer_issued_at TIMESTAMPTZ NOT NULL,
    accepted_at TIMESTAMPTZ NOT NULL DEFAULT now()
)
"""
_CREATE_TABLE_SQLITE = (
    _CREATE_TABLE_PG.replace("TIMESTAMPTZ", "TIMESTAMP").replace("now()", "CURRENT_TIMESTAMP")
    .replace("::text IN (", " IN (")  # SQLite has no `::` cast
)

#: Migration 293's widening, for a table an earlier boot built with the 289 CHECK (prod: the boot heal built
#: it). WIDEN ONLY, idempotent: it runs only while the step CHECK does not yet admit `shipping_address`, and
#: then as one DROP + ADD pair (never seen half-done) under the heal lock_timeout (db/schema_guard.guarded_ddl).
_WIDEN_STEP_CHECK_DDL = """
    ALTER TABLE agent_purchase_consents DROP CONSTRAINT IF EXISTS ck_agent_purchase_consents_step;
    ALTER TABLE agent_purchase_consents ADD CONSTRAINT ck_agent_purchase_consents_step
        CHECK (step IN ('card_binding', 'approval', 'shipping_address'));
"""
_STEP_CHECK_WIDENED = """NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conrelid = to_regclass('agent_purchase_consents')
                  AND conname = 'ck_agent_purchase_consents_step'
                  AND pg_get_constraintdef(oid) LIKE '%''shipping_address''%'
            )"""

#: Migration 317's widening of a live table (rail 'shop_pay', step 'wallet_sign_in'), as 316 widens the parent's: each
#: CHECK re-added NOT VALID (no scan, an instant lock), then VALIDATEd (SHARE UPDATE EXCLUSIVE: reads and writes go on).
#: Each step runs only while needed: a constraint of that name without the exact new definition (validated or not),
#: then one not yet validated. Compared with PostgreSQL's own print of the definition, so a restored copy matches.
_RAIL_CHECK_PG_DEF = "CHECK (((rail)::text = ANY (ARRAY['reap'::text, 'a2a'::text, 'shop_pay'::text])))"
_STEP_CHECK_PG_DEF = ("CHECK (((step)::text = ANY (ARRAY['card_binding'::text, 'approval'::text, "
                      "'shipping_address'::text, 'wallet_sign_in'::text])))")
_WIDEN_RAIL_CHECK_317 = f"""
    ALTER TABLE agent_purchase_consents DROP CONSTRAINT IF EXISTS ck_agent_purchase_consents_rail;
    ALTER TABLE agent_purchase_consents ADD CONSTRAINT ck_agent_purchase_consents_rail CHECK ({_RAIL_CHECK}) NOT VALID;
"""
_WIDEN_STEP_CHECK_317 = f"""
    ALTER TABLE agent_purchase_consents DROP CONSTRAINT IF EXISTS ck_agent_purchase_consents_step;
    ALTER TABLE agent_purchase_consents ADD CONSTRAINT ck_agent_purchase_consents_step CHECK ({_STEP_CHECK}) NOT VALID;
"""


def _wide_absent(name: str, definition: str) -> str:
    return ("NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = to_regclass('agent_purchase_consents') "
            f"AND conname = '{name}' "
            f"AND replace(pg_get_constraintdef(oid), ' NOT VALID', '') = $def${definition}$def$)")


def _unvalidated(name: str) -> str:
    return ("EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = to_regclass('agent_purchase_consents') "
            f"AND conname = '{name}' AND NOT convalidated)")


_HEAL_317 = (
    (_wide_absent("ck_agent_purchase_consents_rail", _RAIL_CHECK_PG_DEF), _WIDEN_RAIL_CHECK_317),
    (_unvalidated("ck_agent_purchase_consents_rail"),
     "ALTER TABLE agent_purchase_consents VALIDATE CONSTRAINT ck_agent_purchase_consents_rail;"),
    (_wide_absent("ck_agent_purchase_consents_step", _STEP_CHECK_PG_DEF), _WIDEN_STEP_CHECK_317),
    (_unvalidated("ck_agent_purchase_consents_step"),
     "ALTER TABLE agent_purchase_consents VALIDATE CONSTRAINT ck_agent_purchase_consents_step;"),
)

#: The guards that say 317's lists are missing (a NOT VALID CHECK already admits new rows, so VALIDATE is not needed
#: for the rail's consents to be written).
_WIDE_ABSENT_317 = (_HEAL_317[0][0], _HEAL_317[2][0])


async def shop_pay_consents_schema_ready() -> bool:
    """True when the table admits rail `shop_pay` and step `wallet_sign_in` (317's lists, validated or not). Always
    True on SQLite, whose CREATE has them. Read each time (two catalog reads, on the Shop Pay rail's consent calls
    only), never cached: a cached answer would outlive a down file."""
    if not IS_POSTGRES:
        return True
    from db.schema_guard import heal_still_needed

    for needed in _WIDE_ABSENT_317:
        if await heal_still_needed(needed):
            return False
    return True


#: One consent per (rail purchase, step, approval). The rail id leads, so the reads below use it.
_CREATE_UNIQUE_INDEX = """
CREATE UNIQUE INDEX IF NOT EXISTS uq_agent_purchase_consents_step
    ON agent_purchase_consents (rail_purchase_id, rail, step, approval_epoch)
"""


async def ensure_agent_purchase_consents_schema() -> None:
    """Self-heal parity with migrations 289, 293 and 317. Idempotent; called at every startup
    (db/schema_guard.ensure_required_schema_light, which a fast-mode boot runs although it skips
    db/migrations/). Creating the table locks nothing that exists. A table an earlier boot built with the 289
    step CHECK is widened here (migration 293's DROP + ADD), only while still needed and under the heal
    lock_timeout; on a lock timeout it is left for the next boot (a `shipping_address` consent is then refused
    by the CHECK: fail closed, the form stays withheld)."""
    if IS_POSTGRES:
        await database.execute(_CREATE_TABLE_PG)
        # Built only while missing, under the heal lock_timeout (see db/agent_purchase_ledger).
        from db.schema_guard import _ensure_index, guarded_ddl, is_lock_timeout

        await _ensure_index(_CREATE_UNIQUE_INDEX)
        try:
            await database.execute(guarded_ddl("agent_purchase_consents", _STEP_CHECK_WIDENED, _WIDEN_STEP_CHECK_DDL))
        except Exception as exc:
            if not is_lock_timeout(exc):
                raise
            logger.warning("agent_purchase_consents: step CHECK widening deferred to next boot")
        from db.shop_pay_rail_ledger import shop_pay_rail_schema_enabled

        # 317's widening of a live table runs at boot only once 317 is meant to be there (applied by its kit, then
        # SHOP_PAY_RAIL_SCHEMA_ENABLED on, as for 316): a deploy never changes these CHECKs by itself. 293's heal
        # above never narrows them back (it looks only for 'shipping_address', which 317's list keeps).
        if shop_pay_rail_schema_enabled():
            from config.platform import is_production

            if is_production():
                # Production never builds 317 at boot, even with the flag on: its kit applies it under its own go.
                # Not in place, the rail's consents are refused (rail_purchase_for_agent answers None).
                if not await shop_pay_consents_schema_ready():
                    logger.error(
                        "agent_purchase_consents: SHOP_PAY_RAIL_SCHEMA_ENABLED is on but migration 317 is not applied; "
                        "production never applies it at boot. Shop Pay consents are refused until its kit applies it.")
            else:
                from db.schema_guard import _heal_guarded

                for needed, ddl in _HEAL_317:
                    await _heal_guarded("agent_purchase_consents", needed, ddl)
    else:
        await database.execute(_CREATE_TABLE_SQLITE)
        await database.execute(_CREATE_UNIQUE_INDEX)


def new_consent_id() -> str:
    return f"pcn_{uuid.uuid4().hex[:24]}"


_TS_COLUMNS = ("offer_issued_at", "accepted_at")

_INSERT_SQL = """
    INSERT INTO agent_purchase_consents (
        id, purchase_id, rail, rail_purchase_id, agent_id, step, approval_epoch, terms_version,
        privacy_version, terms_url, privacy_url, evidence, rail_buyer_ref, offer_issued_at
    ) VALUES (
        :id, :purchase_id, :rail, :rail_purchase_id, :agent_id, :step, :approval_epoch, :terms_version,
        :privacy_version, :terms_url, :privacy_url, :evidence, :rail_buyer_ref, :offer_issued_at
    )
    ON CONFLICT (rail_purchase_id, rail, step, approval_epoch) DO NOTHING
"""

_SELECT_ONE_SQL = """
    SELECT * FROM agent_purchase_consents
     WHERE rail_purchase_id = :rail_purchase_id AND rail = :rail AND step = :step
       AND approval_epoch = :approval_epoch
"""


async def record(
    *,
    rail: str,
    rail_purchase_id: str,
    agent_id: str,
    step: str,
    approval_epoch: int,
    terms_version: str,
    privacy_version: str,
    terms_url: str,
    privacy_url: str,
    offer_issued_at: datetime,
    purchase_id: Optional[str] = None,
    rail_buyer_ref: Optional[str] = None,
) -> Tuple[Dict[str, Any], bool]:
    """Write the consent unless one exists for its key. Returns (the row that exists afterwards, whether
    THIS call wrote it). Callers have validated every value; the CHECKs are the backstop."""
    if rail not in RAILS or step not in STEPS:
        raise ValueError("rail or step is not valid")
    if isinstance(approval_epoch, bool) or not isinstance(approval_epoch, int) or approval_epoch < 0:
        raise ValueError("approval_epoch is not valid")
    if not isinstance(offer_issued_at, datetime):
        raise ValueError("offer_issued_at must be a datetime")
    values = {
        "id": new_consent_id(), "purchase_id": purchase_id, "rail": rail, "rail_purchase_id": rail_purchase_id,
        "agent_id": agent_id, "step": step, "approval_epoch": approval_epoch, "terms_version": terms_version,
        "privacy_version": privacy_version, "terms_url": terms_url, "privacy_url": privacy_url,
        "evidence": EVIDENCE[0], "rail_buyer_ref": rail_buyer_ref, "offer_issued_at": _bind_dt(offer_issued_at),
    }
    await database.execute(_INSERT_SQL, values)
    row = _normalize_row(
        await database.fetch_one(_SELECT_ONE_SQL, {
            "rail_purchase_id": rail_purchase_id, "rail": rail, "step": step, "approval_epoch": approval_epoch}),
        _TS_COLUMNS,
    )
    if row is None:  # pragma: no cover - the INSERT or a concurrent writer left a row, or the table is gone
        raise RuntimeError("agent_purchase_consents: no row after insert")
    return row, row["id"] == values["id"]


#: Every consent this agent holds for the given rail purchase ids, in ONE statement (a list page is one
#: read, however many purchases it shows). The ids travel as one JSON array.
_SELECT_FOR_PURCHASES_SQL = """
    SELECT rail, rail_purchase_id, step, approval_epoch FROM agent_purchase_consents
     WHERE agent_id = :agent_id
       AND rail_purchase_id IN (SELECT value FROM jsonb_array_elements_text(CAST(:ids AS JSONB)))
"""
_SELECT_FOR_PURCHASES_SQL_SQLITE = """
    SELECT rail, rail_purchase_id, step, approval_epoch FROM agent_purchase_consents
     WHERE agent_id = :agent_id
       AND rail_purchase_id IN (SELECT value FROM json_each(:ids))
"""


async def consents_for(agent_id: str, rail_purchase_ids: Iterable[str]) -> FrozenSet[Tuple[str, str, str, int]]:
    """{(rail, rail_purchase_id, step, approval_epoch)} this agent's consents for these purchases. Raises on a
    database fault: the caller fails CLOSED on that (no hosted URL), never open."""
    ids = sorted({str(i) for i in rail_purchase_ids if i})
    if not ids:
        return frozenset()
    params = {"agent_id": agent_id, "ids": json.dumps(ids)}
    if IS_POSTGRES:
        rows = await database.fetch_all(_SELECT_FOR_PURCHASES_SQL, params)
    else:
        rows = await database.fetch_all(_SELECT_FOR_PURCHASES_SQL_SQLITE, params)
    return frozenset(
        (str(r["rail"]), str(r["rail_purchase_id"]), str(r["step"]), int(r["approval_epoch"])) for r in rows
    )


# ── the rail row the consent write checks (agent-scoped, read-only) ──────────────────────────
#
# The write needs only the rail row's state and its card-side ref, scoped by the agent the gateway
# verified on the signed link (as the internal read is). Read here rather than through the rails' owner
# reads: the gateway holds no owner hash. Neither statement returns PII.

_SELECT_REAP_FOR_AGENT_SQL = """
    SELECT id, state, enrollment_id AS rail_buyer_ref, contact_purged_at, last_error_code
      FROM reap_agentic_purchases
     WHERE id = :id AND agent_id = :agent_id
"""
#: The contact columns and the deadline are read ONLY for the shared waiting-for-contact rule
#: (a2a_shipping_address.awaits_contact, the same one the read applies); the write never returns or logs them.
_SELECT_A2A_FOR_AGENT_SQL = """
    SELECT id, state, member_id AS rail_buyer_ref, contact_purged_at, buyer_email, shipping_address,
           buyer_action_kind, buyer_action_expires_at
      FROM a2a_rail_purchases
     WHERE id = :id AND agent_id = :agent_id
"""


#: The Shop Pay rail's row (ADR-036): its state only. It holds no buyer contact and no card-side ref.
_SELECT_SHOP_PAY_FOR_AGENT_SQL = """
    SELECT id, state, NULL AS rail_buyer_ref, NULL AS contact_purged_at
      FROM shop_pay_purchases
     WHERE id = :id AND agent_id = :agent_id
"""


async def rail_purchase_for_agent(rail: str, rail_purchase_id: str, agent_id: str) -> Optional[Dict[str, Any]]:
    """{id, state, rail_buyer_ref, contact_purged_at[, last_error_code (Reap) | buyer_email, shipping_address,
    buyer_action_kind, buyer_action_expires_at (A2A: for the waiting-for-contact rule only; never returned, never
    logged)]} of this agent's rail purchase, or None ("not this agent's" and "does not exist" are the same None)."""
    params = {"id": rail_purchase_id, "agent_id": agent_id}
    if rail == "reap":
        row = await database.fetch_one(_SELECT_REAP_FOR_AGENT_SQL, params)
    elif rail == "a2a":
        row = await database.fetch_one(_SELECT_A2A_FOR_AGENT_SQL, params)
    elif rail == "shop_pay":
        from db.shop_pay_rail_ledger import shop_pay_rail_schema_enabled

        # The rail's table exists only once its migration is meant to be there: off, there is no such purchase. And
        # its consents need 317's lists: without them (production before its kit, which no boot applies there) the
        # purchase is not offered a consent at all.
        if not shop_pay_rail_schema_enabled() or not await shop_pay_consents_schema_ready():
            return None
        row = await database.fetch_one(_SELECT_SHOP_PAY_FOR_AGENT_SQL, params)
    else:
        return None
    return dict(row) if row is not None else None
