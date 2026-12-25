"""Persistence for the A2A token rail (migration 268): buyer refs + purchases.

The second payment rail behind the rail-neutral ledger (db/agent_purchase_ledger.py, executor
`rail_managed`: the rail's own checkout agent places the merchant order, as Reap's does). The
transport is services/payment_orchestration/a2a_rail.py. This module is the WHOLE data layer for the
rail: no client, no route, no worker. Those call the shapes exported here.

  a2a_rail_buyer_refs  - one opaque member id per (agent, end user), minted here and never derived
                         from the user: a derived id is enumerable, and rotating its key would
                         orphan every card the buyer bound on the rail. One more kind of row: a BROWSER
                         the buyer had the AgenPaz page remember (BROWSER_BUYER_AGENT, below).
  a2a_rail_purchases   - one row per purchase attempt, a state machine in a column.

── THE STATE MACHINE ────────────────────────────────────────────────────────────────────────

  opened -> needs_payment_method -> quoting -> awaiting_authorization -> paying -> completed
     opened                  the row exists; nothing has been sent to the rail
     needs_payment_method    the buyer must bind a card on the rail's hosted page
     quoting                 the rail prices the exact cart at the merchant; nothing is charged
     awaiting_authorization  the buyer must approve this purchase on the rail's page
     paying                  the rail's checkout agent is placing the order with the buyer's token
  terminal: completed | failed | refused | expired

`paying` is the only state in which money may be moving, so it is the only state no sweep may
expire: it ends only on the rail's own answer (completed / failed), read by the worker. There is no
`awaiting_authorization -> completed` edge (Reap has one): every completion passes through `paying`,
where the pay write-ahead lives. A merchant challenge (3DS) during `paying` is a buyer page set with
`set_payment_challenge`, without leaving the state. `attempts` counts every claim outside the two
buyer states, `paying` included: a worker must never end `paying` on an attempts cap (money may be
moving); only the rail's answer ends it. A purchase that ends (expired, failed, refused) while it
holds a `payment_token_id` keeps the id on purpose: the worker must void that token on the rail
(`list_orphan_tokens` / `forget_orphan_token`; until the rail has a void, the worker counts them). There is NO re-quote edge (`awaiting_authorization ->
quoting`): nothing wrote it, and the AgenPas approval consent binds to a purchase's one approval
(re-adding it needs an approval epoch on agent_purchase_consents). The transition's quoting branch
still replaces the quote, order and token fields on entry and refuses entry while a payment token is
recorded: an abandoned authorization must be voided, which needs its id (`forget_voided_token`).
Entering `quoting` also requires the contact not to have been purged (the quote needs the address).

── WRITE-AHEAD, BECAUSE THE RAIL CANNOT DEDUPLICATE (YET) ────────────────────────────────────

The rail mints its own idempotency key per call, so a write resent after a timeout is a NEW write.
Before any call that may change state on the rail, the worker records `pending_write` (the action)
under its claim; it clears it only on a definite answer. A row found with `pending_write` set had a
write whose outcome nobody saw: the next worker must READ the rail's state before it may send any
other write. The ledger enforces that, not only documents it:
  - `mark_pending_write` refuses a second write while one is pending;
  - `transition_as_holder` refuses to move a row with a pending write unless it names that write in
    `resolves_write` (its outcome is known: answered, or read back from the rail). So a worker that
    gives up ("rail unreachable -> failed") cannot erase the only evidence that a charge may be in
    flight: its transition returns None, like any lost race;
  - the expiry sweep never touches a row with a pending write, and the requeue keeps it.

── PROPERTIES OF THIS DRIVER (see db/reap_agentic_ledger.py, the same six apply) ────────────────

1. An UPDATE's `execute()` has no rowcount on Postgres: every conditional write is
   `fetch_one(... RETURNING ...)`, and "did it change?" is "did a row come back?".
2. A raw jsonb column reads back as text: `_purchase` decodes it.
3. `CAST(:x AS JSONB)` stores 0 on SQLite: dialect splits.
4. Every cutoff is computed server-side; no naive datetime is bound.
5. Every statement is a module-level literal and dialect splits are `if`/`else` statements, so the
   PREPARE gate (tests/test_repo_sql_prepare_postgres.py) plans each one. State lists in SQL are the
   source of truth; the Python tuples are parsed out of them (`_states_in`).
6. clock_timestamp() on Postgres (statement time), never CURRENT_TIMESTAMP inside a worker loop.

No PII leaves this module except through `get_purchase_internal` (the worker's read). The owner
read returns the full row to the caller that proved ownership; the agent-facing projection is
services/payment_orchestration/a2a_purchase_view.py, which never includes the email, the address,
the member id, the rail's ids or a URL it has not vetted. Every terminal write NULLs the email, the
address, the buyer page and the pending write, and clears the claim, in the same statement.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, FrozenSet, Iterable, List, Mapping, Optional, Sequence, Tuple

from db.database import IS_POSTGRES, database
from db.reap_agentic_ledger import _bind_dt, _decode_dt, _decode_json, _states_in, require_consent_version

logger = logging.getLogger(__name__)

RAIL = "a2a"
ID_PREFIX = "ap_"

# ── the state machine ────────────────────────────────────────────────────────────────────────

TERMINAL_STATES: FrozenSet[str] = frozenset({"completed", "failed", "refused", "expired"})

#: THE ONE MAP. `transition` refuses an illegal pair before any SQL runs. A terminal state maps to
#: the empty set: "exists and permits nothing", not "unknown".
ALLOWED_TRANSITIONS: Dict[str, FrozenSet[str]] = {
    "opened": frozenset({"needs_payment_method", "quoting", "refused", "failed", "expired"}),
    "needs_payment_method": frozenset({"quoting", "expired", "failed"}),
    # -> needs_payment_method: the buyer picked "Add a new card" on the card choice (migration 301), only before any
    # token (the transition refuses a row with one); the binding brings it back to `quoting`, which locks again.
    "quoting": frozenset({"awaiting_authorization", "needs_payment_method", "refused", "failed", "expired"}),
    # NO -> quoting (re-quote) edge: nothing wrote it, and the AgenPas approval consent
    # (db/agent_purchase_consents, services/payment_orchestration/purchase_consent.approval_epoch) binds to the
    # purchase's one approval. Re-adding needs an approval epoch on agent_purchase_consents.
    "awaiting_authorization": frozenset({"paying", "refused", "failed", "expired"}),
    # Money may be moving: only the rail's own answer ends it. No expiry, no refusal after the fact.
    "paying": frozenset({"completed", "failed"}),
    "completed": frozenset(),
    "failed": frozenset(),
    "refused": frozenset(),
    "expired": frozenset(),
}
PURCHASE_STATES: FrozenSet[str] = frozenset(ALLOWED_TRANSITIONS)

#: What the buyer is asked to do on the rail's page, by state.
BUYER_ACTION_KINDS = ("card_binding", "approval", "authenticate")

_ID_RE = re.compile(r"^ap_[0-9a-f]{24}\Z")
_MEMBER_RE = re.compile(r"^pvm_[0-9a-f]{24}\Z")
_CODE_RE = re.compile(r"^[a-z0-9_:.-]{1,64}\Z")
_ACTION_RE = re.compile(r"^[a-z0-9_.:#-]{1,64}\Z")
_RAIL_REF_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}\Z")
_WORKER_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}\Z")
_CURRENCY_RE = re.compile(r"^[A-Z]{3}\Z")
_DOMAIN_RE = re.compile(r"^(?=.{1,253}\Z)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+\Z")


def new_purchase_id() -> str:
    return f"{ID_PREFIX}{uuid.uuid4().hex[:24]}"


def new_member_id() -> str:
    return f"pvm_{uuid.uuid4().hex[:24]}"


# ── schema ───────────────────────────────────────────────────────────────────────────────────
#
# db/migrations/268_a2a_rail_ledger.sql is the same DDL; db/schema_guard.ensure_required_schema_light
# calls `ensure_a2a_rail_schema` on both dialects (a fast-mode boot skips db/migrations/), and
# tests/test_a2a_rail_ledger_postgres.py proves both build the same schema. New, empty tables: they
# lock nothing that exists.

_CREATE_BUYER_REFS_PG = """
CREATE TABLE IF NOT EXISTS a2a_rail_buyer_refs (
    member_id VARCHAR(40) PRIMARY KEY,
    agent_id VARCHAR(128) NOT NULL,
    agent_user_ref_hash VARCHAR(64) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
)
"""
_CREATE_BUYER_REFS_SQLITE = _CREATE_BUYER_REFS_PG.replace("TIMESTAMPTZ", "TIMESTAMP").replace(
    "now()", "CURRENT_TIMESTAMP"
)
_CREATE_BUYER_REFS_OWNER_INDEX = """
CREATE UNIQUE INDEX IF NOT EXISTS uq_a2a_rail_buyer_refs_owner
    ON a2a_rail_buyer_refs (agent_id, agent_user_ref_hash)
"""

_CREATE_PURCHASES_PG = """
CREATE TABLE IF NOT EXISTS a2a_rail_purchases (
    id VARCHAR(40) PRIMARY KEY,
    member_id VARCHAR(40) NOT NULL,
    agent_id VARCHAR(128) NOT NULL,
    agent_user_ref_hash VARCHAR(64) NOT NULL,
    state VARCHAR(32) NOT NULL DEFAULT 'opened' CONSTRAINT ck_a2a_rail_purchases_state CHECK (state IN (
        'opened', 'needs_payment_method', 'quoting', 'awaiting_authorization', 'paying',
        'completed', 'failed', 'refused', 'expired')),
    merchant_domain VARCHAR(253) NOT NULL,
    checkout_url TEXT NOT NULL,
    product_key VARCHAR(255),
    product_name TEXT,
    variant_title TEXT,
    quantity INTEGER NOT NULL DEFAULT 1 CONSTRAINT ck_a2a_rail_purchases_quantity CHECK (quantity > 0),
    currency VARCHAR(3) NOT NULL,
    our_price_minor BIGINT NOT NULL CONSTRAINT ck_a2a_rail_purchases_price CHECK (our_price_minor > 0),
    consent_version VARCHAR(32),
    consented_at TIMESTAMPTZ,
    payment_method_id VARCHAR(128),
    payment_token_id VARCHAR(128),
    quote_id VARCHAR(128),
    order_id VARCHAR(128),
    quoted_total_minor BIGINT,
    final_total_minor BIGINT,
    shipping_minor BIGINT,
    tax_minor BIGINT,
    buyer_action_kind VARCHAR(24) CONSTRAINT ck_a2a_rail_purchases_action CHECK (
        buyer_action_kind IS NULL OR buyer_action_kind IN ('card_binding', 'approval', 'authenticate')),
    buyer_action_url TEXT,
    buyer_action_expires_at TIMESTAMPTZ,
    merchant_order_id VARCHAR(128),
    merchant_order_status_url TEXT,
    refusal_reason VARCHAR(64),
    last_error_code VARCHAR(64),
    pending_write VARCHAR(64),
    pending_write_at TIMESTAMPTZ,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_poll_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    claimed_by VARCHAR(64),
    claimed_at TIMESTAMPTZ,
    buyer_email TEXT,
    shipping_address JSONB,
    contact_purged_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    state_entered_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    terminal_at TIMESTAMPTZ
)
"""
_CREATE_PURCHASES_SQLITE = (
    _CREATE_PURCHASES_PG.replace("TIMESTAMPTZ", "TIMESTAMP")
    .replace("JSONB", "TEXT")
    .replace("now()", "CURRENT_TIMESTAMP")
)
_CREATE_PURCHASES_OWNER_INDEX = """
CREATE INDEX IF NOT EXISTS idx_a2a_rail_purchases_owner
    ON a2a_rail_purchases (agent_id, agent_user_ref_hash, created_at)
"""
_CREATE_PURCHASES_DUE_INDEX = """
CREATE INDEX IF NOT EXISTS idx_a2a_rail_purchases_due
    ON a2a_rail_purchases (state, next_poll_at)
"""

# Migration 278: the worker's heartbeat. ONE row, stamped at the start of every armed tick, so the
# create route (which runs on another service and cannot see the worker's settings) can tell whether
# anything will ever advance a purchase it opens.
_CREATE_WORKER_HEARTBEAT_PG = """
CREATE TABLE IF NOT EXISTS a2a_rail_worker_heartbeat (
    id SMALLINT PRIMARY KEY CONSTRAINT ck_a2a_rail_worker_heartbeat_one CHECK (id = 1),
    ticked_at TIMESTAMPTZ NOT NULL
)
"""
_CREATE_WORKER_HEARTBEAT_SQLITE = _CREATE_WORKER_HEARTBEAT_PG.replace("TIMESTAMPTZ", "TIMESTAMP")

# Migration 299: the contact purge's heartbeat. ONE row, stamped by every enabled run of
# jobs/a2a_rail_contact_purge that finished its purge, so the create route can refuse A2A purchases
# while nothing would delete their buyer's contact within the 72 h the terms promise. Its own table:
# a2a_rail_worker_heartbeat is CHECK (id = 1).
_CREATE_CONTACT_PURGE_HEARTBEAT_PG = """
CREATE TABLE IF NOT EXISTS a2a_rail_contact_purge_heartbeat (
    id SMALLINT PRIMARY KEY CONSTRAINT ck_a2a_rail_contact_purge_heartbeat_one CHECK (id = 1),
    ran_at TIMESTAMPTZ NOT NULL
)
"""
_CREATE_CONTACT_PURGE_HEARTBEAT_SQLITE = _CREATE_CONTACT_PURGE_HEARTBEAT_PG.replace("TIMESTAMPTZ", "TIMESTAMP")

# Migration 287: the provider's checkout task id (`ckout_...`), written once the checkout's confirm is
# answered, read to poll and look the submission up. Nullable, no default: a catalog-only change on
# Postgres 11+. Only the checkout step (`record_checkout_task_as_holder`) and its readers touch it, so
# every other statement works on a table that does not have it yet.
_ADD_CHECKOUT_TASK_ID_PG = (
    "ALTER TABLE IF EXISTS a2a_rail_purchases ADD COLUMN IF NOT EXISTS checkout_task_id VARCHAR(128)"
)
_ADD_CHECKOUT_TASK_ID_SQLITE = "ALTER TABLE a2a_rail_purchases ADD COLUMN checkout_task_id VARCHAR(128)"
# Migration 288: how the checkout path's approval ceiling (`quoted_total_minor`) was built, e.g.
# `allowance_v1` (Pivota's own estimate: items + a tax and a shipping allowance). Written only by
# `lock_checkout_order_as_holder`, with the ceiling, so the view can say the amount is an upper bound.
# Nullable, no default, like 287; every other statement works on a table that does not have it yet.
_ADD_CEILING_SOURCE_PG = (
    "ALTER TABLE IF EXISTS a2a_rail_purchases ADD COLUMN IF NOT EXISTS ceiling_source VARCHAR(32)"
)
_ADD_CEILING_SOURCE_SQLITE = "ALTER TABLE a2a_rail_purchases ADD COLUMN ceiling_source VARCHAR(32)"
# Migration 290: how many times a held checkout was looked up, counted BEFORE each lookup goes out
# (`count_checkout_lookup_as_holder`), so a crash mid-lookup still counts. Nullable, no default, like 287.
_ADD_CHECKOUT_LOOKUPS_PG = (
    "ALTER TABLE IF EXISTS a2a_rail_purchases ADD COLUMN IF NOT EXISTS checkout_lookups INTEGER"
)
_ADD_CHECKOUT_LOOKUPS_SQLITE = "ALTER TABLE a2a_rail_purchases ADD COLUMN checkout_lookups INTEGER"
#: Both checkout columns in ONE guarded ALTER on Postgres (the DDL of 287 and 288, as one statement): they
#: land together or not at all, so a boot that times out never leaves one without the other. The worker
#: also refuses the checkout path on a row read without either (`a2a_rail_worker._checkout_schema_ready`):
#: that row-level check is the real guard. SQLite cannot add two columns in one ALTER: one each.
_HEAL_CHECKOUT_COLUMNS_PG = (
    "ALTER TABLE IF EXISTS a2a_rail_purchases"
    " ADD COLUMN IF NOT EXISTS checkout_task_id VARCHAR(128),"
    " ADD COLUMN IF NOT EXISTS ceiling_source VARCHAR(32),"
    " ADD COLUMN IF NOT EXISTS checkout_lookups INTEGER"
)
# Migration 298: the paying card's two display attributes for the buyer page, and the card they belong to
# (`record_payment_card_as_holder`, written as the token is minted on it). Display only, never PII, nullable, no
# default; every other statement works on a table that does not have them yet. One guarded ALTER on Postgres, so the
# three land together or not at all; SQLite one each.
_HEAL_CARD_COLUMNS_PG = (
    "ALTER TABLE IF EXISTS a2a_rail_purchases"
    " ADD COLUMN IF NOT EXISTS card_network VARCHAR(32),"
    " ADD COLUMN IF NOT EXISTS card_last4 VARCHAR(4),"
    " ADD COLUMN IF NOT EXISTS card_method_id VARCHAR(128)"
)
# Migration 300: the buyer's card choice before the token (`park_for_card_choice_as_holder`,
# `confirm_card_choice`): the ACTIVE cards the buyer may pick from, and when they confirmed one. Nullable, no
# default; only the card-choice wait reads them (dark: AGENPAS_CARD_PICKER_ENABLED). One guarded ALTER on Postgres,
# so the two land together or not at all; SQLite one each.
_HEAL_CARD_CHOICE_COLUMNS_PG = (
    "ALTER TABLE IF EXISTS a2a_rail_purchases"
    " ADD COLUMN IF NOT EXISTS card_options TEXT,"
    " ADD COLUMN IF NOT EXISTS card_confirmed_at TIMESTAMPTZ"
)
# Migration 301: the buyer asked for a new card from the card choice (`request_new_card`). Nullable, no default; only
# the new-card path reads it (a missing column reads as "not asked"; the write then fails, a 503).
_HEAL_CARD_NEW_COLUMN_PG = (
    "ALTER TABLE IF EXISTS a2a_rail_purchases ADD COLUMN IF NOT EXISTS card_new_requested_at TIMESTAMPTZ"
)
#: (column, SQLite heal), in migration order.
_HEALED_COLUMNS_SQLITE = (
    ("agenpaz_seller_id", "ALTER TABLE a2a_rail_purchases ADD COLUMN agenpaz_seller_id VARCHAR(50)"),
    ("hosted_terms_version", "ALTER TABLE a2a_rail_purchases ADD COLUMN hosted_terms_version VARCHAR(32)"),
    ("stated_payment_method", "ALTER TABLE a2a_rail_purchases ADD COLUMN stated_payment_method VARCHAR(32)"),
    ("checkout_task_id", _ADD_CHECKOUT_TASK_ID_SQLITE),
    ("ceiling_source", _ADD_CEILING_SOURCE_SQLITE),
    ("checkout_lookups", _ADD_CHECKOUT_LOOKUPS_SQLITE),
    ("card_network", "ALTER TABLE a2a_rail_purchases ADD COLUMN card_network VARCHAR(32)"),
    ("card_last4", "ALTER TABLE a2a_rail_purchases ADD COLUMN card_last4 VARCHAR(4)"),
    ("card_method_id", "ALTER TABLE a2a_rail_purchases ADD COLUMN card_method_id VARCHAR(128)"),
    ("card_options", "ALTER TABLE a2a_rail_purchases ADD COLUMN card_options TEXT"),
    ("card_confirmed_at", "ALTER TABLE a2a_rail_purchases ADD COLUMN card_confirmed_at TIMESTAMP"),
    ("card_new_requested_at", "ALTER TABLE a2a_rail_purchases ADD COLUMN card_new_requested_at TIMESTAMP"),
)
_SQLITE_PURCHASE_COLUMNS = "SELECT name FROM pragma_table_info('a2a_rail_purchases')"


async def ensure_a2a_rail_schema() -> None:
    """Self-heal parity with migrations 268, 278, 287, 288, 290, 298, 299, 300 and 301. Idempotent; called at every startup.
    NOT 296 (a2a_rail_manual_resolution_audit): that table has no startup heal, on purpose (see its section)."""
    if IS_POSTGRES:
        await database.execute(_CREATE_BUYER_REFS_PG)
        await database.execute(_CREATE_PURCHASES_PG)
        # Built only while missing, under the heal lock_timeout (see db/agent_purchase_ledger): once
        # these tables are live, a bare CREATE INDEX IF NOT EXISTS would queue every boot behind writers.
        from db.schema_guard import _ensure_index, guarded_add_columns

        for statement in (_CREATE_BUYER_REFS_OWNER_INDEX, _CREATE_PURCHASES_OWNER_INDEX, _CREATE_PURCHASES_DUE_INDEX):
            await _ensure_index(statement)
        await database.execute(_CREATE_WORKER_HEARTBEAT_PG)
        await database.execute(_CREATE_CONTACT_PURGE_HEARTBEAT_PG)
        # A lock-free catalog check first; the ALTER (ACCESS EXCLUSIVE) runs only while a column is
        # missing, under schema_guard's lock_timeout. A timeout defers the heal to the next boot: only
        # the dark checkout step needs these columns.
        for statement in guarded_add_columns(_HEAL_CHECKOUT_COLUMNS_PG + ";"):
            try:
                await database.execute(statement)
            except Exception as exc:  # noqa: BLE001
                logger.warning("a2a_rail_ledger: checkout columns heal deferred to next boot error_type=%s",
                               type(exc).__name__)
        # The card columns, the same way: only the buyer page's card reads them, so a deferred heal hides the card.
        for statement in guarded_add_columns(_HEAL_CARD_COLUMNS_PG + ";"):
            try:
                await database.execute(statement)
            except Exception as exc:  # noqa: BLE001
                logger.warning("a2a_rail_ledger: card columns heal deferred to next boot error_type=%s",
                               type(exc).__name__)
        # The card-choice columns, the same way: only the dark card-choice wait needs them. The worker never waits
        # on a row read without them (`a2a_rail_worker._card_choice_ready`), so a deferred heal mints as before.
        for statement in guarded_add_columns(_HEAL_CARD_CHOICE_COLUMNS_PG + ";"):
            try:
                await database.execute(statement)
            except Exception as exc:  # noqa: BLE001
                logger.warning("a2a_rail_ledger: card choice columns heal deferred to next boot error_type=%s",
                               type(exc).__name__)
        for statement in guarded_add_columns(_HEAL_CARD_NEW_COLUMN_PG + ";"):
            try:
                await database.execute(statement)
            except Exception as exc:  # noqa: BLE001
                logger.warning("a2a_rail_ledger: card new column heal deferred to next boot error_type=%s",
                               type(exc).__name__)
    else:
        await database.execute(_CREATE_BUYER_REFS_SQLITE)
        await database.execute(_CREATE_PURCHASES_SQLITE)
        await database.execute(_CREATE_WORKER_HEARTBEAT_SQLITE)
        await database.execute(_CREATE_CONTACT_PURGE_HEARTBEAT_SQLITE)
        columns = {row["name"] for row in await database.fetch_all(_SQLITE_PURCHASE_COLUMNS)}
        for column, heal_sqlite in _HEALED_COLUMNS_SQLITE:
            if column not in columns:
                await database.execute(heal_sqlite)
        await database.execute(_CREATE_BUYER_REFS_OWNER_INDEX)
        await database.execute(_CREATE_PURCHASES_OWNER_INDEX)
        await database.execute(_CREATE_PURCHASES_DUE_INDEX)


# ── row decoding ─────────────────────────────────────────────────────────────────────────────

_TS_COLUMNS = (
    "contact_purged_at", "consented_at", "card_confirmed_at", "card_new_requested_at", "buyer_action_expires_at",
    "pending_write_at",
    "next_poll_at", "claimed_at",
    "created_at", "updated_at", "state_entered_at", "terminal_at",
)


def _purchase(row: Any) -> Optional[Dict[str, Any]]:
    if row is None:
        return None
    out = dict(row)
    out["shipping_address"] = _decode_json(out.get("shipping_address"))
    for column in _TS_COLUMNS:
        if column in out:
            out[column] = _decode_dt(out[column])
    return out


# ── validation ───────────────────────────────────────────────────────────────────────────────


def _require(pattern: "re.Pattern[str]", value: Any, name: str) -> str:
    text = str(value or "")
    if not pattern.match(text):
        raise ValueError(f"{name} is not valid")
    return text


def _optional(pattern: "re.Pattern[str]", value: Any, name: str) -> Optional[str]:
    return None if value is None else _require(pattern, value, name)


#: Order references are legitimately all digits (a merchant's order number, the rail's order id), and
#: about 1 in 10 such 14-19 digit numbers pass the Luhn check: the same exemption the transport makes
#: (a2a_rail._REFERENCE_KEYS + _PURE_DIGITS_RE). Refusing them would strand a paid purchase in `paying`.
_ORDER_REF_FIELDS = frozenset({"order_id", "merchant_order_id"})
#: `vic:` is the VIC order step's marker on `order_id` (a2a_rail_worker.VIC_ORDER_PREFIX): the digits after
#: it are the rail's order reference, exempt the same way.
_PURE_DIGITS_RE = re.compile(r"^(?:vic:)?\d{1,124}\Z|^\d{1,128}\Z")


def _rail_ref(value: Any, name: str) -> Optional[str]:
    """A rail id (method, token, quote, order). Never a card number: a PAN or DPAN shaped value is
    refused before it can be stored (the transport strips them; this is the second line). An order
    reference may be all digits; a card number embedded in other text, or spaced, is still refused."""
    from services.payment_orchestration.a2a_rail import _has_card_number

    ref = _optional(_RAIL_REF_RE, value, name)
    if ref is None:
        return None
    if name in _ORDER_REF_FIELDS and _PURE_DIGITS_RE.match(ref):
        return ref
    if _has_card_number(ref):
        raise ValueError(f"{name} looks like a card number")
    return ref


def _require_https_url(value: Any, name: str, *, required: bool) -> Optional[str]:
    if value is None and not required:
        return None
    text = str(value or "").strip()
    authority = text.split("/", 3)[2] if text.startswith("https://") else ""
    if (
        not authority or "@" in authority or len(text) > 2048
        or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text)
    ):
        raise ValueError(f"{name} must be an https URL with a host, no credentials and no control characters")
    return text


#: The amount columns are BIGINT: a larger value is refused here, not by the database mid-step.
_BIGINT_MAX = 2 ** 63 - 1


def _require_minor(value: Any, name: str, *, positive: bool = False) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer number of minor units")
    if not (1 if positive else 0) <= value <= _BIGINT_MAX:
        raise ValueError(f"{name} is out of range")
    return value


# ── buyer refs ───────────────────────────────────────────────────────────────────────────────

_INSERT_BUYER_REF_SQL = """
    INSERT INTO a2a_rail_buyer_refs (member_id, agent_id, agent_user_ref_hash)
    VALUES (:member_id, :agent_id, :agent_user_ref_hash)
    ON CONFLICT (agent_id, agent_user_ref_hash) DO NOTHING
"""
_SELECT_BUYER_REF_SQL = """
    SELECT member_id FROM a2a_rail_buyer_refs
     WHERE agent_id = :agent_id AND agent_user_ref_hash = :agent_user_ref_hash
"""


async def member_id_for(agent_id: str, agent_user_ref_hash: str) -> str:
    """The rail member id for this (agent, end user), minted on first use. Race-safe: the insert is
    ON CONFLICT DO NOTHING on the owner index and the id is read back, so concurrent callers agree."""
    agent_id = str(agent_id or "").strip()
    owner = str(agent_user_ref_hash or "").strip()
    if not agent_id or not owner:
        raise ValueError("agent_id and agent_user_ref_hash are required")
    params = {"agent_id": agent_id, "agent_user_ref_hash": owner}
    await database.execute(_INSERT_BUYER_REF_SQL, {**params, "member_id": new_member_id()})
    row = await database.fetch_one(_SELECT_BUYER_REF_SQL, params)
    if row is None:  # pragma: no cover - the insert above or a concurrent one made it
        raise RuntimeError("a2a_rail: buyer ref vanished after insert")
    return str(row["member_id"])


# THE REMEMBERED BROWSER (dark: AGENPAS_BROWSER_MEMORY_ENABLED). A person who buys through two assistants is two buyers to
# the rail, and a card one of them added cannot be added by the other in the same browser. So the AgenPaz page keeps a random
# cookie, and a purchase accepted there is made for THAT browser's member instead of the assistant's: the card is there for
# the next assistant too. The ref is the SHA-256 of the cookie (the cookie itself never reaches this service), kept as a
# buyer ref under an agent id no agent has. No account, no contact, nothing about the person.
#   - Only while the purchase waits for the card step's terms: nothing was asked of the rail for it but its cards, no card or
#     page is on the row, nobody holds it, and no acceptance is on record. The first acceptance decides, for good: a link's
#     other holder (the agent has it too) can never move the purchase, or its cards, to a browser of its own.
#   - Per purchase: the assistant's own member is untouched, and its other purchases are not moved.
BROWSER_MEMORY_ENABLED_ENV = "AGENPAS_BROWSER_MEMORY_ENABLED"
BROWSER_BUYER_AGENT = "agenpaz:browser"
_BROWSER_BUYER_RE = re.compile(r"^[0-9a-f]{64}\Z")
_BIND_BROWSER_BUYER_SQL = """
    UPDATE a2a_rail_purchases
       SET member_id = :member_id, updated_at = clock_timestamp()
     WHERE id = :id AND agent_id = :agent_id AND claimed_by IS NULL AND pending_write IS NULL
       AND state = 'needs_payment_method' AND buyer_action_kind IS NULL AND buyer_action_url IS NULL
       AND payment_method_id IS NULL AND card_new_requested_at IS NULL AND payment_token_id IS NULL
       AND contact_purged_at IS NULL
       AND (last_error_code IS NULL OR last_error_code NOT LIKE '%money_result_seen%')
       AND NOT EXISTS (SELECT 1 FROM agent_purchase_consents c
                        WHERE c.rail = 'a2a' AND c.rail_purchase_id = :consent_purchase_id AND c.step = 'card_binding')
    RETURNING id
"""
_BIND_BROWSER_BUYER_SQL_SQLITE = _BIND_BROWSER_BUYER_SQL.replace("clock_timestamp()", "CURRENT_TIMESTAMP")
_SELECT_BROWSER_BIND_STATE_SQL = """
    SELECT p.member_id, p.claimed_by, p.state, p.buyer_action_kind, p.buyer_action_url, p.last_error_code,
           EXISTS (SELECT 1 FROM agent_purchase_consents c
                    WHERE c.rail = 'a2a' AND c.rail_purchase_id = p.id AND c.step = 'card_binding') AS accepted
      FROM a2a_rail_purchases p
     WHERE p.id = :id AND p.agent_id = :agent_id
"""
_SELECT_BROWSER_BUYER_SQL = """
    SELECT r.agent_user_ref_hash AS browser_buyer
      FROM a2a_rail_purchases p JOIN a2a_rail_buyer_refs r ON r.member_id = p.member_id
     WHERE p.id = :id AND p.agent_id = :agent_id AND r.agent_id = :browser_agent
"""


def browser_memory_enabled() -> bool:
    return (os.getenv(BROWSER_MEMORY_ENABLED_ENV) or "").strip().lower() in ("1", "true", "yes", "on")


def is_browser_buyer(value: Any) -> bool:
    return isinstance(value, str) and bool(_BROWSER_BUYER_RE.match(value))


async def bind_browser_buyer(purchase_id: str, agent_id: str, browser_buyer: str) -> str:
    """Make the waiting purchase the remembered browser's (above), in the caller's transaction and BEFORE the acceptance is
    written. `linked`: it is this browser's (now, or since an earlier acceptance). `busy`: a worker holds the row for a
    moment, so nothing was changed and the same call again is safe. `not_offered`: it stays the assistant's buyer's."""
    if not _ID_RE.match(str(purchase_id or "")) or not is_browser_buyer(browser_buyer):
        raise ValueError("purchase_id or browser_buyer is not valid")
    agent = str(agent_id or "").strip()
    member_id = await member_id_for(BROWSER_BUYER_AGENT, browser_buyer)
    bound = await database.fetch_one(
        _BIND_BROWSER_BUYER_SQL if IS_POSTGRES else _BIND_BROWSER_BUYER_SQL_SQLITE,
        {"id": purchase_id, "consent_purchase_id": purchase_id, "agent_id": agent, "member_id": member_id})
    if bound is not None:
        return "linked"
    found = await database.fetch_one(_SELECT_BROWSER_BIND_STATE_SQL, {"id": purchase_id, "agent_id": agent})
    row = dict(found) if found is not None else {}
    if row.get("member_id") == member_id:
        return "linked"
    if row.get("claimed_by") and not row.get("accepted") and card_consent_waits(row):
        return "busy"
    return "not_offered"


async def browser_memory_offered(purchase_id: str, agent_id: str) -> bool:
    """The purchase waits for the card step's terms and nobody accepted them yet: accepting them in a browser can make it
    that browser's. What the page's notice is shown on. A row a worker holds this moment still says yes."""
    if not (browser_memory_enabled() and card_picker_active()):
        return False
    found = await database.fetch_one(_SELECT_BROWSER_BIND_STATE_SQL, {"id": purchase_id, "agent_id": str(agent_id or "").strip()})
    row = dict(found) if found is not None else {}
    return card_consent_waits(row) and not row.get("accepted")


async def browser_buyer_of(purchase_id: str, agent_id: str) -> Optional[str]:
    """The remembered browser this purchase was accepted in, or None (it is the assistant's buyer's). Who may see its saved
    cards is decided on it: read whatever the switch says, so turning it off never shows them to the link's other holder."""
    row = await database.fetch_one(_SELECT_BROWSER_BUYER_SQL, {
        "id": purchase_id, "agent_id": str(agent_id or "").strip(), "browser_agent": BROWSER_BUYER_AGENT})
    return str(row["browser_buyer"]) if row is not None else None


# ── purchases: create + read ─────────────────────────────────────────────────────────────────

_INSERT_PURCHASE_SQL = """
    INSERT INTO a2a_rail_purchases (
        id, member_id, agent_id, agent_user_ref_hash, state, merchant_domain, checkout_url,
        product_key, product_name, variant_title, quantity, currency, our_price_minor,
        consent_version, consented_at, buyer_email, shipping_address
    ) VALUES (
        :id, :member_id, :agent_id, :agent_user_ref_hash, 'opened', :merchant_domain, :checkout_url,
        :product_key, :product_name, :variant_title, :quantity, :currency, :our_price_minor,
        :consent_version, CASE WHEN CAST(:consent_version_probe AS TEXT) IS NULL THEN NULL ELSE clock_timestamp() END,
        :buyer_email, CAST(:shipping_address AS JSONB)
    )
    RETURNING *
"""
_INSERT_PURCHASE_SQL_SQLITE = """
    INSERT INTO a2a_rail_purchases (
        id, member_id, agent_id, agent_user_ref_hash, state, merchant_domain, checkout_url,
        product_key, product_name, variant_title, quantity, currency, our_price_minor,
        consent_version, consented_at, buyer_email, shipping_address
    ) VALUES (
        :id, :member_id, :agent_id, :agent_user_ref_hash, 'opened', :merchant_domain, :checkout_url,
        :product_key, :product_name, :variant_title, :quantity, :currency, :our_price_minor,
        :consent_version, CASE WHEN CAST(:consent_version_probe AS TEXT) IS NULL THEN NULL ELSE CURRENT_TIMESTAMP END,
        :buyer_email, :shipping_address
    )
    RETURNING *
"""


async def create_purchase(
    *,
    agent_id: str,
    agent_user_ref_hash: str,
    merchant_domain: str,
    checkout_url: str,
    currency: str,
    our_price_minor: int,
    quantity: int = 1,
    product_key: Optional[str] = None,
    product_name: Optional[str] = None,
    variant_title: Optional[str] = None,
    consent_version: Optional[str] = None,
    buyer_email: Optional[str] = None,
    shipping_address: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Open a purchase in `opened`. Validates everything it stores; the checkout URL must be https
    on exactly `merchant_domain` (the rail checks it out as received, byte for byte)."""
    domain = _require(_DOMAIN_RE, str(merchant_domain or "").strip().lower(), "merchant_domain")
    url = _require_https_url(checkout_url, "checkout_url", required=True)
    host = url.split("/", 3)[2].split(":", 1)[0].lower()
    if host != domain:
        raise ValueError("checkout_url must be on merchant_domain")
    if isinstance(quantity, bool) or not isinstance(quantity, int) or not 1 <= quantity <= 99:
        raise ValueError("quantity is out of range")
    consent = require_consent_version(consent_version)
    if shipping_address is not None and not isinstance(shipping_address, Mapping):
        raise ValueError("shipping_address must be an object")
    member_id = await member_id_for(agent_id, agent_user_ref_hash)
    values = {
        "id": new_purchase_id(),
        "member_id": member_id,
        "agent_id": str(agent_id).strip(),
        "agent_user_ref_hash": str(agent_user_ref_hash).strip(),
        "merchant_domain": domain,
        "checkout_url": url,
        "product_key": product_key,
        "product_name": product_name,
        "variant_title": variant_title,
        "quantity": quantity,
        "currency": _require(_CURRENCY_RE, currency, "currency"),
        "our_price_minor": _require_minor(our_price_minor, "our_price_minor", positive=True),
        "consent_version": consent,
        "consent_version_probe": consent,
        "buyer_email": (str(buyer_email).strip() or None) if buyer_email is not None else None,
        "shipping_address": json.dumps(dict(shipping_address), sort_keys=True) if shipping_address else None,
    }
    if IS_POSTGRES:
        row = await database.fetch_one(_INSERT_PURCHASE_SQL, values)
    else:
        row = await database.fetch_one(_INSERT_PURCHASE_SQL_SQLITE, values)
    out = _purchase(row)
    assert out is not None
    return out


_RECORD_STATED_METHOD_SQL = """
    UPDATE a2a_rail_purchases SET stated_payment_method = :method WHERE id = :id AND state = 'opened' RETURNING id
"""


async def record_stated_method(purchase_id: str, method: str) -> None:
    """What the agent said the buyer wants to pay with (migration 342), in the transaction that opens the purchase and
    never after. STATED, never the card that paid (`card_network`). Without the column it raises and the create rolls
    back: a purchase whose stated method was lost would skip the wrong-card rule."""
    if await database.fetch_val(_RECORD_STATED_METHOD_SQL, {"id": purchase_id, "method": method}) is None:
        raise RuntimeError("no purchase just opened to record the stated payment method on")


# THE KIND OF CARD THE BUYER SAYS ON THE PAGE, right before they add it (payment_programs.networks_offered): the same column,
# in the transaction that records what they pressed, so the worker never opens a card page without it. Only while no card page
# was stored for the row, and never over another method: the first press wins, a second tab reads what it was.
_STATE_CARD_KIND_SQL = """
    UPDATE a2a_rail_purchases SET stated_payment_method = CAST(:method AS VARCHAR), updated_at = clock_timestamp()
     WHERE id = :id AND agent_id = :agent_id AND state IN ('quoting', 'needs_payment_method')
       AND buyer_action_url IS NULL AND card_confirmed_at IS NULL AND payment_token_id IS NULL
       AND (stated_payment_method IS NULL OR stated_payment_method = CAST(:method AS VARCHAR))
    RETURNING id
"""
_STATE_CARD_KIND_SQL_SQLITE = _STATE_CARD_KIND_SQL.replace("clock_timestamp()", "CURRENT_TIMESTAMP")
# Back to the saved cards: they take back what kind of card they were going to add too, so the page asks again.
_FORGET_CARD_KIND_SQL = """
    UPDATE a2a_rail_purchases SET stated_payment_method = NULL, updated_at = clock_timestamp()
     WHERE id = :id AND agent_id = :agent_id AND state = 'quoting'
       AND card_new_requested_at IS NULL AND card_confirmed_at IS NULL AND payment_token_id IS NULL
    RETURNING id
"""
_FORGET_CARD_KIND_SQL_SQLITE = _FORGET_CARD_KIND_SQL.replace("clock_timestamp()", "CURRENT_TIMESTAMP")


async def state_card_kind(purchase_id: str, agent_id: str, method: str) -> bool:
    """Record the kind of card the buyer is about to add (above). False when the row is past it or says another."""
    values = {"id": purchase_id, "agent_id": agent_id, "method": method}
    sql = _STATE_CARD_KIND_SQL if IS_POSTGRES else _STATE_CARD_KIND_SQL_SQLITE
    return await database.fetch_val(sql, values) is not None


async def forget_card_kind(purchase_id: str, agent_id: str) -> None:
    sql = _FORGET_CARD_KIND_SQL if IS_POSTGRES else _FORGET_CARD_KIND_SQL_SQLITE
    await database.fetch_val(sql, {"id": purchase_id, "agent_id": agent_id})


_SELECT_PURCHASE_SQL = """
    SELECT * FROM a2a_rail_purchases WHERE id = :id
"""
_SELECT_PURCHASE_FOR_OWNER_SQL = """
    SELECT * FROM a2a_rail_purchases
     WHERE id = :id AND agent_id = :agent_id AND agent_user_ref_hash = :agent_user_ref_hash
"""


async def get_purchase_internal(purchase_id: str) -> Optional[Dict[str, Any]]:
    """The UNSCOPED, UNREDACTED read, for the worker only (it carries the buyer's PII and the rail's
    ids). Never hand its result to an agent; see a2a_purchase_view for the agent-facing shape."""
    if not _ID_RE.match(str(purchase_id or "")):
        return None
    return _purchase(await database.fetch_one(_SELECT_PURCHASE_SQL, {"id": purchase_id}))


async def get_purchase_for_owner(
    purchase_id: str, agent_id: str, agent_user_ref_hash: str
) -> Optional[Dict[str, Any]]:
    """Both owner conjuncts in the SQL: "not yours" and "does not exist" are the same None."""
    if not _ID_RE.match(str(purchase_id or "")):
        return None
    return _purchase(
        await database.fetch_one(
            _SELECT_PURCHASE_FOR_OWNER_SQL,
            {"id": purchase_id, "agent_id": agent_id, "agent_user_ref_hash": agent_user_ref_hash},
        )
    )


# ── purchases: the fenced transition ─────────────────────────────────────────────────────────

#: Columns a transition may write, COALESCEd (None = leave alone). An allowlist, not **fields in SQL.
_TRANSITION_FIELDS: Sequence[str] = (
    "payment_method_id", "payment_token_id", "quote_id", "order_id",
    "quoted_total_minor", "final_total_minor", "shipping_minor", "tax_minor",
    "buyer_action_kind", "buyer_action_url", "buyer_action_expires_at",
    "merchant_order_id", "merchant_order_status_url", "refusal_reason", "last_error_code",
    "next_poll_at",
)
_FROM_SLOTS = 9

# A transition is one statement. The buyer page is replaced or cleared on EVERY transition (a page
# belongs to the state that issued it, so a new state never inherits the old state's link), and
# every terminal write NULLs the PII, the page, the pending write and the claim. `last_error_code` is
# replaced, not kept (a transient code from an earlier release must not ride into a healthy state),
# and `next_poll_at` is left alone unless given (scheduling belongs to `release_claim`). A pending write
# blocks the transition unless `resolves_write` names it. Only an answered mint without
# buyer approval can refuse and clear a journal entry. The separate VIC expiry closes its
# authorization marker only on the provider's explicit, gateway-recognized expiry code.
_TRANSITION_SQL = """
    UPDATE a2a_rail_purchases
       SET state = :to_state,
           payment_method_id = COALESCE(:payment_method_id, payment_method_id),
           payment_token_id = CASE WHEN :to_state_probe = 'quoting'
                THEN CAST(:payment_token_id AS TEXT) ELSE COALESCE(:payment_token_id, payment_token_id) END,
           quote_id = CASE WHEN :to_state_probe = 'quoting'
                THEN CAST(:quote_id AS TEXT) ELSE COALESCE(:quote_id, quote_id) END,
           order_id = CASE WHEN :to_state_probe = 'quoting'
                THEN CAST(:order_id AS TEXT) ELSE COALESCE(:order_id, order_id) END,
           quoted_total_minor = CASE WHEN :to_state_probe = 'quoting'
                THEN CAST(:quoted_total_minor AS BIGINT) ELSE COALESCE(:quoted_total_minor, quoted_total_minor) END,
           final_total_minor = COALESCE(:final_total_minor, final_total_minor),
           shipping_minor = CASE WHEN :to_state_probe = 'quoting'
                THEN CAST(:shipping_minor AS BIGINT) ELSE COALESCE(:shipping_minor, shipping_minor) END,
           tax_minor = CASE WHEN :to_state_probe = 'quoting'
                THEN CAST(:tax_minor AS BIGINT) ELSE COALESCE(:tax_minor, tax_minor) END,
           buyer_action_kind = CASE WHEN :to_state_probe IN ('completed', 'failed', 'refused', 'expired')
                THEN NULL ELSE CAST(:buyer_action_kind AS TEXT) END,
           buyer_action_url = CASE WHEN :to_state_probe IN ('completed', 'failed', 'refused', 'expired')
                THEN NULL ELSE CAST(:buyer_action_url AS TEXT) END,
           buyer_action_expires_at = CASE WHEN :to_state_probe IN ('completed', 'failed', 'refused', 'expired')
                THEN NULL ELSE CAST(:buyer_action_expires_at AS TIMESTAMPTZ) END,
           merchant_order_id = COALESCE(:merchant_order_id, merchant_order_id),
           merchant_order_status_url = COALESCE(:merchant_order_status_url, merchant_order_status_url),
           refusal_reason = COALESCE(:refusal_reason, refusal_reason),
           last_error_code = :last_error_code,
           next_poll_at = COALESCE(:next_poll_at, next_poll_at),
           pending_write = NULL,
           pending_write_at = NULL,
           buyer_email = CASE WHEN :to_state_probe IN ('completed', 'failed', 'refused', 'expired')
                THEN NULL ELSE buyer_email END,
           shipping_address = CASE WHEN :to_state_probe IN ('completed', 'failed', 'refused', 'expired')
                THEN NULL ELSE shipping_address END,
           claimed_by = CASE WHEN :to_state_probe IN ('completed', 'failed', 'refused', 'expired')
                THEN NULL ELSE claimed_by END,
           claimed_at = CASE WHEN :to_state_probe IN ('completed', 'failed', 'refused', 'expired')
                THEN NULL ELSE claimed_at END,
           terminal_at = CASE WHEN :to_state_probe IN ('completed', 'failed', 'refused', 'expired')
                THEN clock_timestamp() ELSE terminal_at END,
           state_entered_at = clock_timestamp(),
           updated_at = clock_timestamp()
     WHERE id = :id
       AND state IN (:from_0, :from_1, :from_2, :from_3, :from_4, :from_5, :from_6, :from_7, :from_8)
       AND claimed_by = :holder
       AND (pending_write IS NULL OR pending_write = :resolves_write)
       AND (:to_state_probe NOT IN ('refused', 'expired') OR CAST(:resolves_write AS TEXT) IS NULL
            OR (:to_state_probe = 'refused' AND state = 'quoting'
                AND pending_write IN ('payment.token-setup#submit', 'payment.method-list#select-method')
                AND :refusal_reason = 'buyer_approval_missing'
                AND payment_token_id IS NULL AND checkout_task_id IS NULL AND merchant_order_id IS NULL)
            OR (:to_state_probe = 'expired' AND state = 'awaiting_authorization'
                AND pending_write = 'vic.order#authorization' AND :last_error_code = 'vic_authorization_expired'
                AND substr(order_id, 1, 4) = 'vic:' AND length(order_id) > 4 AND payment_token_id IS NULL))
       AND (:to_state_probe <> 'quoting' OR (payment_token_id IS NULL AND contact_purged_at IS NULL))
       AND (:to_state_probe <> 'needs_payment_method' OR payment_token_id IS NULL)
    RETURNING *
"""
# SQLite must not see CAST(... AS TIMESTAMPTZ): an unknown type name gets NUMERIC affinity and stores
# a number (driver property 3). The text casts are harmless there.
_TRANSITION_SQL_SQLITE = _TRANSITION_SQL.replace("clock_timestamp()", "CURRENT_TIMESTAMP").replace(
    "CAST(:buyer_action_expires_at AS TIMESTAMPTZ)", ":buyer_action_expires_at"
)


async def transition_as_holder(
    purchase_id: str,
    worker_id: str,
    *,
    from_states: Iterable[str],
    to_state: str,
    resolves_write: Optional[str] = None,
    **fields: Any,
) -> Optional[Dict[str, Any]]:
    """Advance a purchase the worker holds, atomically. Returns the new row, or None when the row
    is not in `from_states`, the claim has moved on, or a write is pending that `resolves_write` does
    not name: a lost race or an unseen outcome, never an error. Re-read, do not retry the same write.

    Illegal pairs, unknown fields and malformed values raise before any SQL. The buyer page fields
    are replaced on every transition: pass them for a state that asks the buyer to act, omit them
    to clear the previous state's page.
    """
    _require(_WORKER_RE, worker_id, "worker_id")
    sources = list(dict.fromkeys(from_states))
    if not sources or not 1 <= len(sources) <= _FROM_SLOTS:
        raise ValueError("from_states must name 1..9 states")
    for state in sources:
        if to_state not in ALLOWED_TRANSITIONS.get(state, frozenset()):
            raise ValueError(f"illegal transition {state!r} -> {to_state!r}")
    unknown = set(fields) - set(_TRANSITION_FIELDS)
    if unknown:
        raise TypeError(f"unknown transition fields: {sorted(unknown)}")
    values: Dict[str, Any] = {name: None for name in _TRANSITION_FIELDS}
    values.update(fields)
    for name in ("payment_method_id", "payment_token_id", "quote_id", "order_id", "merchant_order_id"):
        values[name] = _rail_ref(values[name], name)
    for name in ("quoted_total_minor", "final_total_minor", "shipping_minor", "tax_minor"):
        values[name] = _require_minor(values[name], name)
    for name in ("refusal_reason", "last_error_code"):
        values[name] = _optional(_CODE_RE, values[name], name)
    kind = values["buyer_action_kind"]
    if kind is not None and kind not in BUYER_ACTION_KINDS:
        raise ValueError("buyer_action_kind is not valid")
    values["buyer_action_url"] = _require_https_url(values["buyer_action_url"], "buyer_action_url", required=False)
    if (kind is None) != (values["buyer_action_url"] is None):
        raise ValueError("buyer_action_kind and buyer_action_url go together")
    values["merchant_order_status_url"] = _require_https_url(
        values["merchant_order_status_url"], "merchant_order_status_url", required=False
    )
    values["buyer_action_expires_at"] = _bind_dt(values["buyer_action_expires_at"])
    values["next_poll_at"] = _bind_dt(values["next_poll_at"])
    padded = sources + [sources[0]] * (_FROM_SLOTS - len(sources))
    values.update({f"from_{i}": state for i, state in enumerate(padded)})
    values.update({"id": purchase_id, "to_state": to_state, "to_state_probe": to_state, "holder": worker_id,
                   "resolves_write": _optional(_ACTION_RE, resolves_write, "resolves_write")})
    if IS_POSTGRES:
        return _purchase(await database.fetch_one(_TRANSITION_SQL, values))
    return _purchase(await database.fetch_one(_TRANSITION_SQL_SQLITE, values))


# ── write-ahead ──────────────────────────────────────────────────────────────────────────────

_MARK_PENDING_WRITE_SQL = """
    UPDATE a2a_rail_purchases
       SET pending_write = :action, pending_write_at = clock_timestamp(), updated_at = clock_timestamp()
     WHERE id = :id AND claimed_by = :holder AND pending_write IS NULL
       AND state IN ('opened', 'needs_payment_method', 'quoting', 'awaiting_authorization', 'paying')
    RETURNING *
"""
_MARK_PENDING_WRITE_SQL_SQLITE = _MARK_PENDING_WRITE_SQL.replace("clock_timestamp()", "CURRENT_TIMESTAMP")

# The same mark for ANOTHER card page over one that ended without a card (the worker's CARD_PAGE_RETRIES), with the count of
# such pages in the same statement: counted before it is asked for, so nothing after it (an answer nobody saw, a crash, a
# lost connection) can ask uncounted. Only over the very page of the card it is for.
_MARK_CARD_PAGE_TRY_SQL = """
    UPDATE a2a_rail_purchases
       SET pending_write = :action, pending_write_at = clock_timestamp(), last_error_code = :code,
           updated_at = clock_timestamp()
     WHERE id = :id AND claimed_by = :holder AND pending_write IS NULL
       AND state = 'needs_payment_method' AND buyer_action_kind = 'card_binding' AND payment_method_id = :replaces
       AND payment_token_id IS NULL
    RETURNING *
"""
_MARK_CARD_PAGE_TRY_SQL_SQLITE = _MARK_CARD_PAGE_TRY_SQL.replace("clock_timestamp()", "CURRENT_TIMESTAMP")

_CLEAR_PENDING_WRITE_SQL = """
    UPDATE a2a_rail_purchases
       SET pending_write = NULL, pending_write_at = NULL, updated_at = clock_timestamp()
     WHERE id = :id AND claimed_by = :holder AND pending_write = :action
    RETURNING *
"""
_CLEAR_PENDING_WRITE_SQL_SQLITE = _CLEAR_PENDING_WRITE_SQL.replace("clock_timestamp()", "CURRENT_TIMESTAMP")


# ── the wait for the card step's consent, before any card page (the consent gate on) ──────────────
#
# With the consent gate on, a purchase whose buyer has no ACTIVE card waits in `needs_payment_method` WITHOUT a page
# until the buyer accepts the card step's terms on the AgenPas page: the rail's binding request carries the buyer's
# email, and nothing of theirs goes to the rail before that acceptance. The row has no page (`buyer_action_kind` and
# `_url` NULL), the wait's deadline in `buyer_action_expires_at`, and the park code below, `<code>[:<sends>]`: how many
# binding requests went out on this path. A reason a release adds rides after it, as the bound / paid schedules do.
CARD_CONSENT_REQUIRED = "card_consent_required"
CARD_CONSENT_EXPIRED = "card_consent_expired"
#: Binding requests one purchase may send from the wait that the rail MAY have acted on (an answer nobody saw is resolved by
#: a read and asked again). One it definitely refused is not counted: it backs off, until the wait's deadline.
#: `needs_payment_method` is exempt from the claim's attempts, so the cap is its own.
CARD_CONSENT_MAX_SENDS = 3


def card_consent_sends(code: Any) -> Optional[int]:
    """The ONE parser of the wait's code: how many binding requests it has sent, or None when `code` is not the wait's
    (absent, another code, or a count this module would not have written). The code is a LABEL that carries the count:
    whether anything may be sent is the write-ahead's, which never reads it."""
    parts = str(code or "").split(":")
    if parts[0] != CARD_CONSENT_REQUIRED:
        return None
    if len(parts) == 1 or not parts[1].isdigit():
        # No count yet, or a reason appended to a wait that has sent nothing (`card_consent_required:cards_read`).
        return 0 if len(parts) == 1 or _CARD_CONSENT_REASON_RE.match(parts[1]) else None
    if not re.fullmatch(r"[0-9]", parts[1]) or int(parts[1]) > CARD_CONSENT_MAX_SENDS:
        return None
    return int(parts[1])


_CARD_CONSENT_REASON_RE = re.compile(r"^[a-z][a-z0-9_]*\Z")


def unread_hold(row: Mapping[str, Any]) -> bool:
    """Nobody reads or moves this row again without a person: an answer reported money moving, or a step crashed with its write
    pending (from the crash on, before the worker's next look says so in the code). The buyer has no step on it. Not a VIC
    order: its step has its own holds. Pure."""
    code, write = str(row.get("last_error_code") or ""), str(row.get("pending_write") or "")
    if write.startswith("vic.") or str(row.get("order_id") or "").startswith("vic:"):
        return False
    return "money_result_seen" in code.split(":") or (bool(write) and code.split(":")[-1] == "worker_error")


def card_consent_waits(row: Mapping[str, Any]) -> bool:
    """The row waits for the card step's consent: no page was ever stored for it. THE rule the view, the worker and
    the consent write share. By shape, not by the code: a page is written with its kind and url, or not at all, so a
    row in this state without one is only ever the wait (an older worker may have written over its code). But one parked
    on an answer that reported money moving is a human's: no step is offered for it."""
    return (str(row.get("state") or "") == "needs_payment_method"
            and row.get("buyer_action_kind") is None and row.get("buyer_action_url") is None
            and "money_result_seen" not in str(row.get("last_error_code") or ""))


# THE WRITE-AHEAD FOR THE BINDING REQUEST ON THIS PATH. One statement: the row is held, waits, has no page, no write
# pending and its contact, AND the card step's consent for exactly this purchase is on record. No row: nothing may be
# sent. The consent is not read before and passed in: a read and a write apart could disagree. Under ANY versions: the
# terms apply to the purchase they were accepted for (a newer text to purchases approved after accepting it), and the
# insert-only row cannot be replaced, so a match would leave the buyer waiting with no way on. NOT under any code: an
# older worker writes its own over the wait's, and a buyer who accepted would be left by a label. What makes the row the
# wait is its shape (no page, no card, no new-card request, no token) and what allows the send is the consent.
_MARK_BINDING_WITH_CONSENT_SQL = """
    UPDATE a2a_rail_purchases
       SET pending_write = :action, pending_write_at = clock_timestamp(), updated_at = clock_timestamp(),
           last_error_code = :next_code
     WHERE id = :id AND claimed_by = :holder AND pending_write IS NULL
       AND state = 'needs_payment_method' AND buyer_action_kind IS NULL AND buyer_action_url IS NULL
       AND payment_method_id IS NULL AND card_new_requested_at IS NULL AND payment_token_id IS NULL
       AND contact_purged_at IS NULL AND buyer_email IS NOT NULL
       AND buyer_action_expires_at > clock_timestamp()
       AND EXISTS (SELECT 1 FROM agent_purchase_consents c
                    WHERE c.rail = 'a2a' AND c.rail_purchase_id = :consent_purchase_id AND c.step = 'card_binding'
                      AND c.approval_epoch = :epoch)
    RETURNING *
"""
_MARK_BINDING_WITH_CONSENT_SQL_SQLITE = _MARK_BINDING_WITH_CONSENT_SQL.replace(
    "clock_timestamp()", "CURRENT_TIMESTAMP")


async def mark_binding_write_with_consent(
    purchase_id: str, worker_id: str, action: str, *, sends: int, epoch: int,
) -> Optional[Dict[str, Any]]:
    """Record the wait's binding request BEFORE it is sent, only with its consent on record (above), counting it. None:
    it must NOT be sent."""
    if isinstance(sends, bool) or not isinstance(sends, int) or not 1 <= sends <= CARD_CONSENT_MAX_SENDS:
        raise ValueError("sends is not valid")
    values = {
        "id": _require(_ID_RE, purchase_id, "purchase_id"),
        "consent_purchase_id": purchase_id,
        "holder": _require(_WORKER_RE, worker_id, "worker_id"),
        "action": _require(_ACTION_RE, action, "action"),
        "next_code": f"{CARD_CONSENT_REQUIRED}:{sends}",
        "epoch": epoch,
    }
    if IS_POSTGRES:
        return _purchase(await database.fetch_one(_MARK_BINDING_WITH_CONSENT_SQL, values))
    return _purchase(await database.fetch_one(_MARK_BINDING_WITH_CONSENT_SQL_SQLITE, values))


# The page the rail answered with: stored only while the worker still holds exactly the write that asked for it. Not a
# transition (the state does not change): the same columns, the same clearing of the write. `replaces` (B7): the card whose
# page this one takes the place of; without it only a purchase that has no page yet takes one.
_STORE_BINDING_PAGE_SQL = """
    UPDATE a2a_rail_purchases
       SET payment_method_id = :payment_method_id,
           buyer_action_kind = 'card_binding',
           buyer_action_url = :buyer_action_url,
           buyer_action_expires_at = CAST(:buyer_action_expires_at AS TIMESTAMPTZ),
           last_error_code = :last_error_code,
           pending_write = NULL, pending_write_at = NULL,
           state_entered_at = clock_timestamp(), updated_at = clock_timestamp()
     WHERE id = :id AND claimed_by = :holder AND pending_write = :action
       AND state = 'needs_payment_method'
       AND ((CAST(:replaces AS TEXT) IS NULL AND buyer_action_kind IS NULL AND buyer_action_url IS NULL)
            OR (buyer_action_kind = 'card_binding' AND payment_method_id = CAST(:replaces AS TEXT)))
       AND payment_token_id IS NULL
    RETURNING *
"""
_STORE_BINDING_PAGE_SQL_SQLITE = _STORE_BINDING_PAGE_SQL.replace("clock_timestamp()", "CURRENT_TIMESTAMP").replace(
    "CAST(:buyer_action_expires_at AS TIMESTAMPTZ)", ":buyer_action_expires_at")


async def store_binding_page_as_holder(
    purchase_id: str, worker_id: str, *, action: str, payment_method_id: str, buyer_action_url: str,
    buyer_action_expires_at: Any, last_error_code: Optional[str] = None, replaces: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Store the binding page of a waiting purchase (above). Raises ValueError for a value the transition refuses too."""
    method = _rail_ref(payment_method_id, "payment_method_id")
    if method is None:
        raise ValueError("payment_method_id is required")
    values = {
        "id": _require(_ID_RE, purchase_id, "purchase_id"),
        "holder": _require(_WORKER_RE, worker_id, "worker_id"),
        "action": _require(_ACTION_RE, action, "action"),
        "payment_method_id": method,
        "buyer_action_url": _require_https_url(buyer_action_url, "buyer_action_url", required=True),
        "buyer_action_expires_at": _bind_dt(buyer_action_expires_at),
        "last_error_code": _optional(_CODE_RE, last_error_code, "last_error_code"),
        "replaces": _rail_ref(replaces, "replaces"),
    }
    if values["buyer_action_expires_at"] is None:
        raise ValueError("buyer_action_expires_at is required")
    if IS_POSTGRES:
        return _purchase(await database.fetch_one(_STORE_BINDING_PAGE_SQL, values))
    return _purchase(await database.fetch_one(_STORE_BINDING_PAGE_SQL_SQLITE, values))


# Before the consent is written, in its transaction: hold the waiting row (an UPDATE that changes nothing; a row lock on
# Postgres, the write lock on SQLite). The expiry sweep then waits for the transaction and reads the row again, with its new
# deadline: it can never end a purchase between the consent and the deadline that goes with it.
_HOLD_CARD_CONSENT_WAIT_SQL = """
    UPDATE a2a_rail_purchases
       SET updated_at = updated_at
     WHERE id = :id AND agent_id = :agent_id
       AND state = 'needs_payment_method' AND buyer_action_kind IS NULL AND buyer_action_url IS NULL
    RETURNING id
"""


#: For the rest of the caller's transaction only. A read by shape (the PREPARE gate plans it), Postgres only: SQLite has no
#: row locks.
_BOUND_LOCK_WAITS_SQL = "SELECT set_config('lock_timeout', CAST(:wait AS TEXT), true)"


async def bound_lock_waits(milliseconds: int) -> None:
    """In the caller's transaction: no statement after this one waits longer than this for a lock (SQLSTATE 55P03 past it)."""
    if isinstance(milliseconds, bool) or not isinstance(milliseconds, int) or not 1 <= milliseconds <= 60000:
        raise ValueError("milliseconds is not valid")
    if IS_POSTGRES:
        await database.fetch_one(_BOUND_LOCK_WAITS_SQL, {"wait": f"{milliseconds}ms"})


async def hold_card_consent_wait(purchase_id: str, agent_id: str) -> bool:
    if not _ID_RE.match(str(purchase_id or "")):
        return False
    values = {"id": purchase_id, "agent_id": str(agent_id or "").strip()}
    return await database.fetch_one(_HOLD_CARD_CONSENT_WAIT_SQL, values) is not None


# THE ACCEPTANCE, written with the consent (routes/agent_internal_commerce_purchases.py, one transaction). Two things, both
# only on a row that waits:
#   the deadline  at least CARD_CONSENT_GRACE_SECONDS after the acceptance, so a buyer who accepted at the last moment is
#                 not ended as if they had not. Reckoned from the consent's own time: a repeat moves nothing. A row a worker
#                 holds, or with the request in flight, gets it too (no fence reads it but the send's own "not passed").
#   the nudge     due now, but only a row nobody holds, with nothing pending, whose code is the plain wait's: one that backs
#                 off after a refusal, or whose read just failed, keeps its time. Lost, the poll finds the consent.
# Takes no claim and changes nothing else.
CARD_CONSENT_GRACE_SECONDS = 600
_ACCEPT_CARD_CONSENT_SQL = """
    UPDATE a2a_rail_purchases
       SET buyer_action_expires_at = CASE WHEN buyer_action_expires_at < CAST(:until AS TIMESTAMPTZ)
                THEN CAST(:until AS TIMESTAMPTZ) ELSE buyer_action_expires_at END,
           next_poll_at = CASE WHEN claimed_by IS NULL AND pending_write IS NULL
                AND last_error_code = 'card_consent_required' AND next_poll_at > clock_timestamp()
                THEN clock_timestamp() ELSE next_poll_at END
     WHERE id = :id AND agent_id = :agent_id
       AND state = 'needs_payment_method' AND buyer_action_kind IS NULL AND buyer_action_url IS NULL
       AND (last_error_code IS NULL OR last_error_code NOT LIKE '%money_result_seen%')
    RETURNING id
"""
_ACCEPT_CARD_CONSENT_SQL_SQLITE = _ACCEPT_CARD_CONSENT_SQL.replace("clock_timestamp()", "CURRENT_TIMESTAMP").replace(
    "CAST(:until AS TIMESTAMPTZ)", ":until")


async def accept_card_consent(purchase_id: str, agent_id: str, accepted_at: datetime) -> bool:
    """Whether a waiting row was found (above). `accepted_at` is the consent row's own."""
    if not _ID_RE.match(str(purchase_id or "")):
        return False
    if not isinstance(accepted_at, datetime):
        raise ValueError("accepted_at must be a datetime")
    values = {"id": purchase_id, "agent_id": str(agent_id or "").strip(),
              "until": _bind_dt(accepted_at + timedelta(seconds=CARD_CONSENT_GRACE_SECONDS))}
    if IS_POSTGRES:
        return await database.fetch_one(_ACCEPT_CARD_CONSENT_SQL, values) is not None
    return await database.fetch_one(_ACCEPT_CARD_CONSENT_SQL_SQLITE, values) is not None


# A binding request the rail definitely REFUSED (a 4xx, an error card, no token): nothing was opened, so it is not one of the
# wait's sends. One statement clears the write, gives the claim back, backs off and puts the count back, so no crash between
# them can leave a cleared write with the count of before (or the count without the clearing).
_RELEASE_REFUSED_BINDING_SQL = """
    UPDATE a2a_rail_purchases
       SET pending_write = NULL, pending_write_at = NULL, claimed_by = NULL, claimed_at = NULL,
           next_poll_at = CAST(:next_poll_at AS TIMESTAMPTZ), last_error_code = :next_code, updated_at = clock_timestamp()
     WHERE id = :id AND claimed_by = :holder AND pending_write = :action AND last_error_code = :code
       AND state = 'needs_payment_method' AND buyer_action_kind IS NULL AND buyer_action_url IS NULL
    RETURNING *
"""
_RELEASE_REFUSED_BINDING_SQL_SQLITE = _RELEASE_REFUSED_BINDING_SQL.replace(
    "clock_timestamp()", "CURRENT_TIMESTAMP").replace("CAST(:next_poll_at AS TIMESTAMPTZ)", ":next_poll_at")


async def release_refused_binding_as_holder(
    purchase_id: str, worker_id: str, *, action: str, sends: int, reason: str, next_poll_at: Any,
) -> Optional[Dict[str, Any]]:
    """`sends` is the count the write-ahead wrote (this refused one included); the row goes back to one fewer. None when
    the row is not exactly that."""
    if isinstance(sends, bool) or not isinstance(sends, int) or not 1 <= sends <= CARD_CONSENT_MAX_SENDS:
        raise ValueError("sends is not valid")
    values = {
        "id": _require(_ID_RE, purchase_id, "purchase_id"),
        "holder": _require(_WORKER_RE, worker_id, "worker_id"),
        "action": _require(_ACTION_RE, action, "action"),
        "code": f"{CARD_CONSENT_REQUIRED}:{sends}",
        "next_code": _require(_CODE_RE, f"{CARD_CONSENT_REQUIRED}:{sends - 1}:{reason}"[:64].rstrip(":"), "reason"),
        "next_poll_at": _bind_dt(next_poll_at),
    }
    if values["next_poll_at"] is None:
        raise ValueError("next_poll_at is required")
    if IS_POSTGRES:
        return _purchase(await database.fetch_one(_RELEASE_REFUSED_BINDING_SQL, values))
    return _purchase(await database.fetch_one(_RELEASE_REFUSED_BINDING_SQL_SQLITE, values))


# THE WRITE-AHEAD FOR WHAT A LOCKED PURCHASE SENDS THE RAIL with the consent gate on: the token request (a payer-named
# brand's carries the buyer's name and email) and "add a new card" (the email). The same mark, and in the same statement the
# APPROVAL consent for exactly this purchase, under any versions (the card step's write-ahead says why). No row: nothing may
# be sent. With the card picker on it is always there (the card-choice POST requires it before it records anything).
_MARK_WITH_APPROVAL_CONSENT_SQL = """
    UPDATE a2a_rail_purchases
       SET pending_write = :action, pending_write_at = clock_timestamp(), updated_at = clock_timestamp()
     WHERE id = :id AND claimed_by = :holder AND pending_write IS NULL
       AND state = 'quoting'
       AND EXISTS (SELECT 1 FROM agent_purchase_consents c
                    WHERE c.rail = 'a2a' AND c.rail_purchase_id = :consent_purchase_id AND c.step = 'approval'
                      AND c.approval_epoch = :epoch)
    RETURNING *
"""
_MARK_WITH_APPROVAL_CONSENT_SQL_SQLITE = _MARK_WITH_APPROVAL_CONSENT_SQL.replace(
    "clock_timestamp()", "CURRENT_TIMESTAMP")


async def mark_pending_write_with_approval_consent(
    purchase_id: str, worker_id: str, action: str, *, epoch: int
) -> Optional[Dict[str, Any]]:
    """`mark_pending_write`, only with the purchase's approval consent on record (above). None: it must NOT be sent."""
    values = {
        "id": _require(_ID_RE, purchase_id, "purchase_id"),
        "consent_purchase_id": purchase_id,
        "holder": _require(_WORKER_RE, worker_id, "worker_id"),
        "action": _require(_ACTION_RE, action, "action"),
        "epoch": epoch,
    }
    if IS_POSTGRES:
        return _purchase(await database.fetch_one(_MARK_WITH_APPROVAL_CONSENT_SQL, values))
    return _purchase(await database.fetch_one(_MARK_WITH_APPROVAL_CONSENT_SQL_SQLITE, values))


# THE ENDING of a locked purchase whose approval was never accepted, after that write-ahead found no consent. Its own
# statement, with the same consent in its WHERE: an acceptance that landed between the two ends nothing (no row), and the
# next poll goes on with it. Same columns as every other ending here; no token may be on the row.
_END_WITHOUT_APPROVAL_CONSENT_SQL = """
    UPDATE a2a_rail_purchases
       SET state = 'failed', last_error_code = :code,
           buyer_action_kind = NULL, buyer_action_url = NULL, buyer_action_expires_at = NULL,
           buyer_email = NULL, shipping_address = NULL,
           claimed_by = NULL, claimed_at = NULL,
           terminal_at = clock_timestamp(), state_entered_at = clock_timestamp(),
           updated_at = clock_timestamp()
     WHERE id = :id AND claimed_by = :holder AND pending_write IS NULL
       AND state = 'quoting' AND payment_token_id IS NULL
       AND NOT EXISTS (SELECT 1 FROM agent_purchase_consents c
                        WHERE c.rail = 'a2a' AND c.rail_purchase_id = :consent_purchase_id AND c.step = 'approval'
                          AND c.approval_epoch = :epoch)
    RETURNING *
"""
_END_WITHOUT_APPROVAL_CONSENT_SQL_SQLITE = _END_WITHOUT_APPROVAL_CONSENT_SQL.replace(
    "clock_timestamp()", "CURRENT_TIMESTAMP")


async def end_without_approval_consent_as_holder(
    purchase_id: str, worker_id: str, *, code: str, epoch: int
) -> Optional[Dict[str, Any]]:
    """The ended row, or None: not held, not a locked purchase with nothing out, or the consent is there now."""
    values = {
        "id": _require(_ID_RE, purchase_id, "purchase_id"),
        "consent_purchase_id": purchase_id,
        "holder": _require(_WORKER_RE, worker_id, "worker_id"),
        "code": _require(_CODE_RE, code, "code"),
        "epoch": epoch,
    }
    if IS_POSTGRES:
        return _purchase(await database.fetch_one(_END_WITHOUT_APPROVAL_CONSENT_SQL, values))
    return _purchase(await database.fetch_one(_END_WITHOUT_APPROVAL_CONSENT_SQL_SQLITE, values))


# A waiting purchase HELD for a human (its request went out and nobody can say what came back): the buyer's contact is not
# needed for that, and the sweep never takes a row with a pending write, so it would sit here until the purge. Contact only:
# the row stays exactly as it is, held, its pending write included.
_CLEAR_HELD_WAIT_CONTACT_SQL = """
    UPDATE a2a_rail_purchases
       SET buyer_email = NULL, shipping_address = NULL, contact_purged_at = clock_timestamp(), updated_at = clock_timestamp()
     WHERE id = :id AND claimed_by = :holder AND pending_write = :action
       AND state = 'needs_payment_method' AND buyer_action_kind IS NULL AND buyer_action_url IS NULL
       AND contact_purged_at IS NULL
    RETURNING id
"""
_CLEAR_HELD_WAIT_CONTACT_SQL_SQLITE = _CLEAR_HELD_WAIT_CONTACT_SQL.replace("clock_timestamp()", "CURRENT_TIMESTAMP")


async def clear_held_wait_contact_as_holder(purchase_id: str, worker_id: str, action: str) -> bool:
    values = {
        "id": _require(_ID_RE, purchase_id, "purchase_id"),
        "holder": _require(_WORKER_RE, worker_id, "worker_id"),
        "action": _require(_ACTION_RE, action, "action"),
    }
    if IS_POSTGRES:
        return await database.fetch_one(_CLEAR_HELD_WAIT_CONTACT_SQL, values) is not None
    return await database.fetch_one(_CLEAR_HELD_WAIT_CONTACT_SQL_SQLITE, values) is not None


async def mark_pending_write(purchase_id: str, worker_id: str, action: str) -> Optional[Dict[str, Any]]:
    """Record, BEFORE sending it, a write whose outcome must be seen. None when the worker does not
    hold the row, the row is terminal, or another write is already pending: in every one of those
    cases the write must NOT be sent."""
    values = {
        "id": purchase_id,
        "holder": _require(_WORKER_RE, worker_id, "worker_id"),
        "action": _require(_ACTION_RE, action, "action"),
    }
    if IS_POSTGRES:
        return _purchase(await database.fetch_one(_MARK_PENDING_WRITE_SQL, values))
    return _purchase(await database.fetch_one(_MARK_PENDING_WRITE_SQL_SQLITE, values))


async def mark_card_page_try(
    purchase_id: str, worker_id: str, action: str, *, code: str, replaces: str
) -> Optional[Dict[str, Any]]:
    """`mark_pending_write` for another card page, counted by `code` in the same statement (above). None: it must NOT be sent."""
    values = {
        "id": _require(_ID_RE, purchase_id, "purchase_id"),
        "holder": _require(_WORKER_RE, worker_id, "worker_id"),
        "action": _require(_ACTION_RE, action, "action"),
        "code": _require(_CODE_RE, code, "code"),
        "replaces": _rail_ref(_require(_RAIL_REF_RE, replaces, "replaces"), "replaces"),
    }
    if IS_POSTGRES:
        return _purchase(await database.fetch_one(_MARK_CARD_PAGE_TRY_SQL, values))
    return _purchase(await database.fetch_one(_MARK_CARD_PAGE_TRY_SQL_SQLITE, values))


# THE BUYER ASKS FOR ANOTHER CARD PAGE (services/payment_orchestration/a2a_card_page_again: the rule, and what `code` says). Only
# over exactly the page and the code the caller read, while nobody is on the row: a worker writes the code it claimed with, and
# would write over this one. The row is due at once.
_ASK_FOR_CARD_PAGE_SQL = """
    UPDATE a2a_rail_purchases
       SET last_error_code = :code, next_poll_at = clock_timestamp(), updated_at = clock_timestamp()
     WHERE id = :id AND agent_id = :agent_id AND agent_user_ref_hash = :agent_user_ref_hash
       AND state = 'needs_payment_method' AND buyer_action_kind = 'card_binding' AND payment_method_id = :method_id
       AND COALESCE(last_error_code, '') = :code_was
       AND claimed_by IS NULL AND pending_write IS NULL AND payment_token_id IS NULL
       AND card_confirmed_at IS NULL AND contact_purged_at IS NULL
       AND buyer_action_expires_at > clock_timestamp()
    RETURNING *
"""
_ASK_FOR_CARD_PAGE_SQL_SQLITE = _ASK_FOR_CARD_PAGE_SQL.replace("clock_timestamp()", "CURRENT_TIMESTAMP")


async def ask_for_card_page(row: Mapping[str, Any], *, code: str) -> Optional[Dict[str, Any]]:
    """Record the press (the SQL above) on the owner's `row` as just read. None when it moved on, or a worker is on it."""
    values = {**_owner_values(row["id"], row["agent_id"], row["agent_user_ref_hash"]),
              "method_id": _rail_ref(_require(_RAIL_REF_RE, row["payment_method_id"], "payment_method_id"), "payment_method_id"),
              "code": _require(_CODE_RE, code, "code"), "code_was": str(row.get("last_error_code") or "")}
    return _purchase(await database.fetch_one(
        _ASK_FOR_CARD_PAGE_SQL if IS_POSTGRES else _ASK_FOR_CARD_PAGE_SQL_SQLITE, values))


# ── one buyer's other purchases (a second payment for the same item) ─────────────────────────────────────────────────
#
# One lock per buyer of an agent, held to the end of the caller's transaction. The create door takes it before it looks
# for a purchase of the same item that may be paid, and the worker takes it before the write-ahead of a send that can lead
# to a payment, so of two purchases of one item only one can record that write: the other sees it.

#: How long either caller waits for the lock. Its holders do one short read and one short write under it.
BUYER_LOCK_WAIT_MS = 5000
_LOCK_BUYER_SQL = "SELECT pg_advisory_xact_lock(CAST(hashtext(CAST(:key AS TEXT)) AS BIGINT))"
_SELECT_BUYER_PURCHASES_SQL = """
    SELECT id, state, last_error_code, pending_write, pending_write_at, claimed_by, claimed_at, payment_token_id, order_id,
           merchant_domain, checkout_url, product_key, variant_title, created_at
      FROM a2a_rail_purchases
     WHERE agent_id = :agent_id AND agent_user_ref_hash = :agent_user_ref_hash AND id <> :not_id
       AND (state IN ('opened', 'needs_payment_method', 'quoting', 'awaiting_authorization', 'paying')
            OR (state = 'completed' AND terminal_at >= (
                SELECT p.created_at FROM a2a_rail_purchases p WHERE p.id = :since_id)))
     ORDER BY created_at, id
"""


async def lock_buyer(agent_id: str, agent_user_ref_hash: str) -> None:
    """In the caller's transaction, until it ends. Postgres only: SQLite has one writer."""
    if IS_POSTGRES:
        await bound_lock_waits(BUYER_LOCK_WAIT_MS)
        await database.execute(_LOCK_BUYER_SQL, {"key": f"a2a_buyer:{agent_id}:{agent_user_ref_hash}"})


async def buyer_purchases(agent_id: str, agent_user_ref_hash: str, *, purchase_id: str = "") -> List[Dict[str, Any]]:
    """The buyer's purchases that have not ended, oldest first. With `purchase_id`: the others, and those COMPLETED
    since that one was opened. Which item each buys: `purchase_item.item_of`. For our own code only, never an agent."""
    rows = await database.fetch_all(_SELECT_BUYER_PURCHASES_SQL, {
        "agent_id": agent_id, "agent_user_ref_hash": agent_user_ref_hash, "not_id": purchase_id,
        "since_id": purchase_id})
    return [_purchase(row) for row in rows]


# The provider's quote for a purchase in `quoting` (the VIC order step): the all-in total the order is then
# sent with and the buyer approves. Only while the worker holds the row, before any token or pending write
# (the quote precedes the order's write-ahead). A fresh quote replaces an earlier one: a quote is free and
# no order was sent with the old one (a sent order holds a pending write until its answer is seen).
_RECORD_QUOTE_SQL = """
    UPDATE a2a_rail_purchases
       SET quote_id = :quote_id,
           quoted_total_minor = :quoted_total_minor,
           shipping_minor = :shipping_minor,
           tax_minor = :tax_minor,
           updated_at = clock_timestamp()
     WHERE id = :id
       AND state = 'quoting'
       AND claimed_by = :holder
       AND pending_write IS NULL
       AND payment_token_id IS NULL
       AND contact_purged_at IS NULL
    RETURNING *
"""
_RECORD_QUOTE_SQL_SQLITE = _RECORD_QUOTE_SQL.replace("clock_timestamp()", "CURRENT_TIMESTAMP")


async def record_quote_as_holder(
    purchase_id: str,
    worker_id: str,
    *,
    quote_id: str,
    quoted_total_minor: int,
    shipping_minor: int,
    tax_minor: int,
) -> Optional[Dict[str, Any]]:
    """Record the provider's quote on a held `quoting` row. None when the row is not held in `quoting`,
    holds a token or a pending write, or its contact was purged: the quote must not be used then.
    Malformed values raise before any SQL."""
    values = {
        "id": purchase_id,
        "holder": _require(_WORKER_RE, worker_id, "worker_id"),
        "quote_id": _rail_ref(_require(_RAIL_REF_RE, quote_id, "quote_id"), "quote_id"),
        "quoted_total_minor": _require_minor(quoted_total_minor, "quoted_total_minor"),
        "shipping_minor": _require_minor(shipping_minor, "shipping_minor"),
        "tax_minor": _require_minor(tax_minor, "tax_minor"),
    }
    if values["quoted_total_minor"] is None or values["quoted_total_minor"] <= 0:
        raise ValueError("quoted_total_minor must be a positive number of minor units")
    if values["shipping_minor"] is None or values["tax_minor"] is None:
        raise ValueError("shipping_minor and tax_minor are required")
    if IS_POSTGRES:
        return _purchase(await database.fetch_one(_RECORD_QUOTE_SQL, values))
    return _purchase(await database.fetch_one(_RECORD_QUOTE_SQL_SQLITE, values))


async def clear_pending_write(purchase_id: str, worker_id: str, action: str) -> Optional[Dict[str, Any]]:
    """The write's outcome is known (from its answer, or from a read of the rail's state)."""
    values = {
        "id": purchase_id,
        "holder": _require(_WORKER_RE, worker_id, "worker_id"),
        "action": _require(_ACTION_RE, action, "action"),
    }
    if IS_POSTGRES:
        return _purchase(await database.fetch_one(_CLEAR_PENDING_WRITE_SQL, values))
    return _purchase(await database.fetch_one(_CLEAR_PENDING_WRITE_SQL_SQLITE, values))


# ── the paying card's display attributes (migration 298) ─────────────────────────────────────

#: A network name as the buyer may see it: the rail's own word (`visa`), a letter first, nothing else.
_CARD_NETWORK_RE = re.compile(r"^[A-Za-z][A-Za-z0-9 _-]{0,31}\Z")
_CARD_LAST4_RE = re.compile(r"^[0-9]{4}\Z")
#: The states in which the recorded card IS the card paying: its token was minted on it (awaiting the buyer's
#: approval of that token, paying with it, or paid). Never before: the buyer may still change the card.
PAYMENT_CARD_STATES = ("awaiting_authorization", "paying", "completed")

# Only on the held row, in `quoting` (the token step), and only for the card the row names: the card the token is
# minted on. Never cleared afterwards: not by a terminal state, not by the contact purge (a network, four digits and an
# opaque card id are display attributes, not cardholder data). The worker trusts the rail to mint on the card it named;
# if the rail's own approval page ever let the buyer switch cards, the page would still name the earlier one.
_RECORD_PAYMENT_CARD_SQL = """
    UPDATE a2a_rail_purchases
       SET card_network = :card_network,
           card_last4 = :card_last4,
           card_method_id = :card_method_id
     WHERE id = :id AND state = 'quoting' AND claimed_by = :holder AND payment_method_id = :card_method_id
    RETURNING id
"""
_SELECT_PAYMENT_CARD_FOR_OWNER_SQL = """
    SELECT state, payment_method_id, card_method_id, card_network, card_last4
      FROM a2a_rail_purchases
     WHERE id = :id AND agent_id = :agent_id AND agent_user_ref_hash = :agent_user_ref_hash
"""


async def record_payment_card_as_holder(
    purchase_id: str, worker_id: str, *, method_id: str, network: Any, last4: Any
) -> bool:
    """Record the paying card's network and last four, from the rail's own card list, on the held row whose card it
    is. Nothing is written without exactly four digits; a network that is not a plain name is stored as NULL (the
    page then says "Card"). True when the row took it. Display only: the caller never lets a fault stop a step."""
    last4_text = str(last4 or "").strip() if isinstance(last4, str) else ""
    if not _CARD_LAST4_RE.match(last4_text):
        return False
    network_text = str(network or "").strip() if isinstance(network, str) else ""
    row = await database.fetch_one(_RECORD_PAYMENT_CARD_SQL, {
        "id": purchase_id, "holder": _require(_WORKER_RE, worker_id, "worker_id"),
        "card_method_id": str(method_id), "card_last4": last4_text,
        "card_network": network_text if _CARD_NETWORK_RE.match(network_text) else None,
    })
    return row is not None


async def get_payment_card_for_owner(
    purchase_id: str, agent_id: str, agent_user_ref_hash: str
) -> Optional[Dict[str, Any]]:
    """`{"network": str | None, "last4": "4242"}` for the card this owner's purchase is paying with, or None: not the
    owner's, not yet in a PAYMENT_CARD_STATES state, no card recorded, or one recorded for ANOTHER card than the one
    the row now names (the buyer changed card). Writes nothing."""
    row = await database.fetch_one(_SELECT_PAYMENT_CARD_FOR_OWNER_SQL, {
        "id": purchase_id, "agent_id": agent_id, "agent_user_ref_hash": agent_user_ref_hash})
    if row is None:
        return None
    row = dict(row)
    if row.get("state") not in PAYMENT_CARD_STATES:
        return None
    method_id = str(row.get("payment_method_id") or "")
    if not method_id or str(row.get("card_method_id") or "") != method_id:
        return None
    last4 = str(row.get("card_last4") or "")
    if not _CARD_LAST4_RE.match(last4):
        return None
    network = str(row.get("card_network") or "")
    return {"network": network if _CARD_NETWORK_RE.match(network) else None, "last4": last4}


# ── the buyer's card choice before the token (migration 300) ─────────────────────────────────
#
# With AGENPAS_CARD_PICKER_ENABLED on, the worker locks the order, then WAITS in `quoting` until the buyer confirms a
# card on the AgenPas page; only then does it ask the rail for the token. A token is bound to the card it was asked for
# on (the purchase never swaps it for another card; only an ended purchase's orphan token is voided), so the card is
# chosen before the token is asked for, or not at all. The worker writes the buyer's ACTIVE cards (`card_options`) as the
# row starts waiting; the page reads them (`get_card_choice_for_owner`, no rail call) and the buyer's confirmation is a
# compare-and-swap on exactly the list the write read just before it (`confirm_card_choice`): a card's handle is fixed
# for its purchase, so a handle the page showed still names the same card, and a card the worker dropped since is no
# longer offered. Display attributes and opaque rail ids only.

#: The dial. Read per call, on BOTH web (the page's read and write) and the worker (the wait). It counts only while the
#: consent gate (purchase_consent.GATE_ENV) is on too, in the same process: the card is the buyer's approval step, so it
#: is taken only after the buyer accepted the terms on our page (`card_picker_active`). Turn it on on `web` FIRST, then
#: the worker (web alone shows nothing: no row has options until the worker waits); off: the worker FIRST, then `web` (a
#: waiting row then mints on the card it names). Worker on with web off strands rows until they expire. And only while
#: every A2A purchase's buyer is on the AgenPas page (the gateway's AGENPAS_CARD_PICKER_ENABLED): an agent sees only
#: `locking` while a purchase waits, so a buyer who is not on the page is never asked and the purchase expires.
CARD_PICKER_ENABLED_ENV = "AGENPAS_CARD_PICKER_ENABLED"
#: The park code while the buyer has not confirmed.
CARD_CHOICE_REQUIRED = "card_choice_required"
CARD_RESELECTION_REQUIRED = "card_reselection_required"
#: The most cards one choice offers, newest first.
CARD_OPTIONS_MAX = 10
_CARD_ADDED_AT_RE = re.compile(r"^[0-9T:.+\-Z ]{1,40}\Z")
_CARD_HANDLE_RE = re.compile(r"^[0-9a-f]{24}\Z")
_TRUTHY = frozenset({"1", "true", "on", "yes"})


def card_picker_enabled() -> bool:
    """The dial alone. Callers ask `card_picker_active`, which also needs the consent gate."""
    return (os.getenv(CARD_PICKER_ENABLED_ENV) or "").strip().lower() in _TRUTHY


def card_picker_active() -> bool:
    """The card choice runs: its dial AND the consent gate are on (in this process)."""
    from services.payment_orchestration import purchase_consent

    return card_picker_enabled() and purchase_consent.gate_on()


def card_handle(purchase_id: str, method_id: str, key: str) -> str:
    """The page's name for one of this purchase's cards: an HMAC under a server key (the internal read's key), so it
    can be neither reversed to the rail's card id (short, guessable ids included) nor computed by the page; different
    per purchase, so a handle names nothing outside the purchase it was shown for. A rotated key changes every handle:
    a page then re-reads (`card_choice_stale`)."""
    if not key:
        raise ValueError("a card handle needs a key")
    message = f"a2a-card:{purchase_id}:{method_id}".encode("utf-8")
    return hmac.new(key.encode("utf-8"), message, hashlib.sha256).hexdigest()[:24]


def is_card_handle(value: Any) -> bool:
    return isinstance(value, str) and bool(_CARD_HANDLE_RE.match(value))


def _card_option(raw: Mapping[str, Any]) -> Dict[str, Any]:
    """One card as the choice keeps it. The id must be a rail id (never a card number: `_rail_ref` refuses one); the
    network, last four and date are kept only in their display shapes, else None."""
    method_id = _rail_ref(raw.get("id"), "card option id")
    if method_id is None:
        raise ValueError("card option id is required")
    network, last4, added = raw.get("network"), raw.get("last4"), raw.get("added_at")
    return {
        "id": method_id,
        "network": network if isinstance(network, str) and _CARD_NETWORK_RE.match(network) else None,
        "last4": last4 if isinstance(last4, str) and _CARD_LAST4_RE.match(last4) else None,
        "added_at": added if isinstance(added, str) and _CARD_ADDED_AT_RE.match(added) else None,
    }


def card_options_text(options: Iterable[Mapping[str, Any]], *, went_back: int = 0, late: Iterable[str] = ()) -> str:
    """The canonical text the row keeps (and the compare-and-swap compares): 1..CARD_OPTIONS_MAX cards, ids unique.
    `went_back` and `late`: BACK TO THE SAVED CARDS, below."""
    cleaned = [_card_option(o) for o in options]
    if not 1 <= len(cleaned) <= CARD_OPTIONS_MAX:
        raise ValueError("card options must name 1..10 cards")
    ids = {o["id"] for o in cleaned}
    if len(ids) != len(cleaned):
        raise ValueError("card option ids must be unique")
    late = set(late)
    if not went_back and not late:
        return _json_text(cleaned)
    if went_back not in range(1, NEW_CARD_REQUESTS_MAX + 1) or not late <= ids:
        raise ValueError("card options marks are not valid")
    return _json_text({"cards": cleaned, "late": sorted(late), "went_back": went_back})


def _json_text(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _card_list(raw: Any) -> Optional[List[Dict[str, Any]]]:
    if not isinstance(raw, list) or not 1 <= len(raw) <= CARD_OPTIONS_MAX or not all(isinstance(o, dict) for o in raw):
        return None
    try:
        return [_card_option(o) for o in raw]
    except (ValueError, TypeError):
        return None


def _card_marks(text: Any) -> Tuple[Any, int]:
    """(the stored value, how often the buyer went back). An unreadable value, or a count this code would not have
    written, is (None, 0)."""
    if not isinstance(text, str) or not text:
        return None, 0
    try:
        raw = json.loads(text)
    except ValueError:
        return None, 0
    if isinstance(raw, list):
        return raw, 0
    count = raw.get("went_back") if isinstance(raw, dict) else None
    if type(count) is not int or not 1 <= count <= NEW_CARD_REQUESTS_MAX:
        return None, 0
    return raw, count


def decode_card_options(text: Any) -> Optional[List[Dict[str, Any]]]:
    """The cards a row offers, or None (none recorded, none offered yet after going back, or a value this code would not
    have written)."""
    raw, _ = _card_marks(text)
    return _card_list(raw.get("cards") if isinstance(raw, dict) else raw)


# A BUYER WITH NO CARD YET, on the same wait (a2a_rail_worker `_approves_with_first_card`): the price is locked and the page
# offers no saved card, only to add one. In `card_options` as this, a value no list of cards has: a reader that does not know
# it finds no list, and offers nothing.
FIRST_CARD_TEXT = '{"first_card":true}'


# BACK TO THE SAVED CARDS: the buyer asked for a new card (below, `request_new_card`), changed their mind on the partner's
# page and wants one they had. What has to be remembered of it is kept in `card_options`, so a purchase that never went back
# has the same value as before, and no column is needed:
#   [cards]                                             the cards offered; never went back
#   {"before": [cards], "went_back": n}                 just went back: the cards of before, offered to NOBODY (every reader
#                                                       of the list finds none) until the worker has locked the order again
#                                                       and read the cards again
#   {"cards": [cards], "late": [ids], "went_back": n}   the cards offered since. `late`: not one of those of before (the one
#                                                       added on the partner's page after all, say). It is in the list like any
#                                                       other, never the card the purchase names: only the buyer picks it.
#: How many times one purchase may ask for a new card. Each asks the partner for a card page, and going back lets the buyer ask
#: again. Counted by going back, which stays possible after the last one: the buyer is never left without the saved cards.
NEW_CARD_REQUESTS_MAX = 3


def went_back(text: Any) -> int:
    """How many times the buyer went back to the saved cards."""
    return _card_marks(text)[1]


def new_card_spent(text: Any) -> bool:
    """No new card may be asked for any more (`_REQUEST_NEW_CARD_SQL` refuses it too)."""
    return went_back(text) >= NEW_CARD_REQUESTS_MAX


def late_card_ids(text: Any) -> FrozenSet[str]:
    raw, _ = _card_marks(text)
    late = raw.get("late") if isinstance(raw, dict) else None
    return frozenset(i for i in late if isinstance(i, str)) if isinstance(late, list) else frozenset()


def cards_before(text: Any) -> List[Dict[str, Any]]:
    """The offered cards that were the buyer's before any was added here: all of them for a purchase that never went back."""
    raw, _ = _card_marks(text)
    late = late_card_ids(text)
    cards = _card_list(raw.get("before", raw.get("cards")) if isinstance(raw, dict) else raw)
    return [o for o in cards or [] if o["id"] not in late]


def card_options_as_written(text: Any) -> bool:
    """`text` is exactly what this module writes for the cards it offers."""
    options = decode_card_options(text)
    return options is not None and card_options_text(options, went_back=went_back(text), late=late_card_ids(text)) == text


# Park the held row for the buyer's choice: the cards written, the card the row names set to the default (both only
# while unconfirmed), the deadline set once (never moved later), the claim given back in the same statement. When the
# buyer confirmed meanwhile (the write below landed while the worker read the rail), nothing of theirs is touched and the
# row is due at once. No default (every card offered was added after the buyer went back): the row keeps the card it names,
# which can no longer pay, and waits for another one as after a refused card (`card_reselection_required`).
_PARK_FOR_CARD_CHOICE_SQL = """
    UPDATE a2a_rail_purchases
       SET card_options = CASE WHEN card_confirmed_at IS NULL THEN :card_options ELSE card_options END,
           payment_method_id = CASE WHEN card_confirmed_at IS NULL
                THEN COALESCE(CAST(:default_method_id AS TEXT), payment_method_id) ELSE payment_method_id END,
           buyer_action_expires_at = CASE WHEN card_confirmed_at IS NULL
                THEN COALESCE(buyer_action_expires_at, CAST(:expires_at AS TIMESTAMPTZ)) ELSE buyer_action_expires_at END,
           last_error_code = CASE WHEN card_confirmed_at IS NULL THEN CAST(:wait_code AS TEXT) ELSE NULL END,
           next_poll_at = CASE WHEN card_confirmed_at IS NULL
                THEN CAST(:next_poll_at AS TIMESTAMPTZ) ELSE clock_timestamp() END,
           claimed_by = NULL,
           claimed_at = NULL,
           updated_at = clock_timestamp()
     WHERE id = :id AND claimed_by = :holder AND state = 'quoting' AND pending_write IS NULL
       AND payment_token_id IS NULL
    RETURNING *
"""
_PARK_FOR_CARD_CHOICE_SQL_SQLITE = (
    _PARK_FOR_CARD_CHOICE_SQL.replace("clock_timestamp()", "CURRENT_TIMESTAMP")
    .replace("CAST(:expires_at AS TIMESTAMPTZ)", ":expires_at")
    .replace("CAST(:next_poll_at AS TIMESTAMPTZ)", ":next_poll_at")
)


async def park_for_card_choice_as_holder(
    purchase_id: str, worker_id: str, *, options: Iterable[Mapping[str, Any]], default_method_id: Optional[str],
    expires_at: Any, next_poll_at: Any, went_back: int = 0, late: Iterable[str] = (), first_card: bool = False,
) -> Optional[Dict[str, Any]]:
    """Park a held `quoting` row (order locked, no token, no pending write) until the buyer confirms a card: see the SQL
    above. `default_method_id` must be one of `options` the buyer had before going back (`went_back`, `late`), or None when
    there is none left. `first_card`: the buyer has no card at all (FIRST_CARD_TEXT), so no option and no default. None when the
    row is not held, not in that state, or has a pending write or a token."""
    if first_card and (list(options) or default_method_id is not None or went_back or list(late)):
        raise ValueError("a first card has no options")
    text = FIRST_CARD_TEXT if first_card else card_options_text(options, went_back=went_back, late=late)
    default = _rail_ref(default_method_id, "default_method_id")
    earlier = {o["id"] for o in cards_before(text)}
    if default not in earlier and (default is not None or earlier):
        raise ValueError("default_method_id must be one of the options")
    values = {
        "id": _require(_ID_RE, purchase_id, "purchase_id"),
        "holder": _require(_WORKER_RE, worker_id, "worker_id"),
        "card_options": text,
        "default_method_id": default,
        "wait_code": CARD_CHOICE_REQUIRED if default is not None or first_card else CARD_RESELECTION_REQUIRED,
        "expires_at": _bind_dt(expires_at),
        "next_poll_at": _bind_dt(next_poll_at),
    }
    if values["expires_at"] is None or values["next_poll_at"] is None:
        raise ValueError("expires_at and next_poll_at are required")
    if IS_POSTGRES:
        return _purchase(await database.fetch_one(_PARK_FOR_CARD_CHOICE_SQL, values))
    return _purchase(await database.fetch_one(_PARK_FOR_CARD_CHOICE_SQL_SQLITE, values))


# Resolve only the specific refused attempt held by this worker. Preserve the
# rejected method ID so stale buyer-page confirmations cannot select it again.
_RESELECT_CARD_SQL = """
    UPDATE a2a_rail_purchases
       SET pending_write = NULL, pending_write_at = NULL, card_confirmed_at = NULL,
           card_new_requested_at = NULL, last_error_code = 'card_reselection_required',
           buyer_action_expires_at = CAST(:expires_at AS TIMESTAMPTZ),
           claimed_by = NULL, claimed_at = NULL, next_poll_at = CAST(:next_poll_at AS TIMESTAMPTZ),
           updated_at = clock_timestamp()
     WHERE id = :id AND claimed_by = :holder AND state = 'quoting'
       AND payment_method_id = :method_id AND card_confirmed_at IS NOT NULL
       AND card_options = :options AND payment_token_id IS NULL AND buyer_action_kind IS NULL
       AND contact_purged_at IS NULL AND COALESCE(pending_write, '') = :action
    RETURNING *
"""
_RESELECT_CARD_SQL_SQLITE = (
    _RESELECT_CARD_SQL.replace("clock_timestamp()", "CURRENT_TIMESTAMP")
    .replace("CAST(:expires_at AS TIMESTAMPTZ)", ":expires_at")
    .replace("CAST(:next_poll_at AS TIMESTAMPTZ)", ":next_poll_at")
)


async def reselect_card_as_holder(row, worker_id, *, action, expires_at, next_poll_at):
    """A refused pre-authorization write or a disabled method observed before any write."""
    if action not in (None, "payment.token-setup#submit", "payment.method-list#select-method", "vic.order#submit"):
        raise ValueError("unexpected card action")
    values = {"id": row["id"], "holder": worker_id, "method_id": row["payment_method_id"],
              "options": row["card_options"], "action": action or "",
              "expires_at": _bind_dt(expires_at), "next_poll_at": _bind_dt(next_poll_at)}
    if IS_POSTGRES:
        return _purchase(await database.fetch_one(_RESELECT_CARD_SQL, values))
    return _purchase(await database.fetch_one(_RESELECT_CARD_SQL_SQLITE, values))


# THE BUYER'S CONFIRMATION, a compare-and-swap. Owner-scoped like every agent read. The caller checked the buyer's
# consent to the approval step first (routes/agent_internal_commerce_purchases: the card is part of what they approve). Only while the row waits (`quoting`,
# no token, no pending write, never purged, not confirmed yet, the deadline not passed), only while NO worker holds it
# (a held row may be on its way to the token on the card it names: a worker whose dial is off mints without waiting, so
# a card changed under it would be a token on a card the buyer did not pick, which the rail cannot void), and only on
# EXACTLY the cards the caller read just before (`card_options` as read): a list the worker rewrote since is a refusal,
# and the page re-reads. Never after the buyer asked for a new card (migration 301: the two are exclusive in the SQL
# itself, not only in the route's read). Sets the card, records the confirmation, clears the deadline (the row now waits
# on nobody) and makes the row due at once.
_CONFIRM_CARD_CHOICE_SQL = """
    UPDATE a2a_rail_purchases
       SET payment_method_id = :method_id,
           card_confirmed_at = clock_timestamp(),
           buyer_action_expires_at = CASE WHEN buyer_action_kind IS NULL THEN NULL ELSE buyer_action_expires_at END,
           last_error_code = CASE WHEN last_error_code IN ('card_choice_required', 'card_reselection_required') THEN NULL ELSE last_error_code END,
           next_poll_at = clock_timestamp(),
           updated_at = clock_timestamp()
     WHERE id = :id AND agent_id = :agent_id AND agent_user_ref_hash = :agent_user_ref_hash
       AND state = 'quoting' AND pending_write IS NULL AND payment_token_id IS NULL
       AND contact_purged_at IS NULL AND card_confirmed_at IS NULL AND claimed_by IS NULL
       AND card_new_requested_at IS NULL
       AND (last_error_code IS NULL OR last_error_code <> 'card_reselection_required' OR payment_method_id <> :method_id)
       AND card_options = :card_options
       AND (buyer_action_expires_at IS NULL OR buyer_action_expires_at > clock_timestamp())
       AND (last_error_code IS NULL OR last_error_code NOT LIKE '%money_result_seen%')
    RETURNING *
"""
_CONFIRM_CARD_CHOICE_SQL_SQLITE = _CONFIRM_CARD_CHOICE_SQL.replace("clock_timestamp()", "CURRENT_TIMESTAMP")

# The dial was turned off while the row waited: it no longer waits on the buyer, so the wait's deadline goes (else the
# sweep would end it at 30 minutes as `buyer_action_expired`). Only the wait's own deadline: the held `quoting` row with
# a card list and no confirmation, no buyer page (whatever code a later failed read left on it); its park code goes too.
_END_CARD_CHOICE_WAIT_SQL = """
    UPDATE a2a_rail_purchases
       SET buyer_action_expires_at = NULL,
           last_error_code = CASE WHEN last_error_code IN ('card_choice_required', 'card_reselection_required') THEN NULL ELSE last_error_code END,
           updated_at = clock_timestamp()
     WHERE id = :id AND claimed_by = :holder AND state = 'quoting' AND buyer_action_kind IS NULL
       AND card_options IS NOT NULL AND card_confirmed_at IS NULL AND buyer_action_expires_at IS NOT NULL
    RETURNING *
"""
_END_CARD_CHOICE_WAIT_SQL_SQLITE = _END_CARD_CHOICE_WAIT_SQL.replace("clock_timestamp()", "CURRENT_TIMESTAMP")


async def end_card_choice_wait_as_holder(purchase_id: str, worker_id: str) -> Optional[Dict[str, Any]]:
    """Drop the wait's deadline and park code from a held row that no longer waits (the SQL above); None otherwise."""
    values = {"id": _require(_ID_RE, purchase_id, "purchase_id"), "holder": _require(_WORKER_RE, worker_id, "worker_id")}
    if IS_POSTGRES:
        return _purchase(await database.fetch_one(_END_CARD_CHOICE_WAIT_SQL, values))
    return _purchase(await database.fetch_one(_END_CARD_CHOICE_WAIT_SQL_SQLITE, values))


async def get_card_choice_for_owner(
    purchase_id: str, agent_id: str, agent_user_ref_hash: str
) -> Optional[Dict[str, Any]]:
    """The choice this owner's purchase offers, or None (not the owner's, not waiting on a card, none recorded):
    `{"options": [...], "options_text": <the stored text>, "selected": <rail id>, "confirmed": bool, "expires_at",
    "new_card": bool}` (`new_card`: the buyer asked to add a new card, migration 301), and `late` (rail ids) and
    `new_card_spent` once they went back from it. A buyer with no card yet: no options, nothing selected, `first_card`.
    A row past its token (or its deadline) offers nothing. Writes nothing, calls no rail."""
    if not _ID_RE.match(str(purchase_id or "")):
        return None
    # The whole row (owner-scoped): a column a deferred heal has not added yet (301) reads as None, never a failed read.
    row = await database.fetch_one(_SELECT_PURCHASE_FOR_OWNER_SQL, {
        "id": purchase_id, "agent_id": agent_id, "agent_user_ref_hash": agent_user_ref_hash})
    if row is None:
        return None
    row = dict(row)
    if row.get("state") != "quoting" or row.get("payment_token_id") or row.get("contact_purged_at"):
        return None
    if unread_hold(row) or "money_result_seen" in str(row.get("last_error_code") or ""):
        return None  # held for a person (a VIC order's money park too): it takes no card, and the statements below agree
    first = row.get("card_options") == FIRST_CARD_TEXT and row.get("payment_method_id") is None
    options = [] if first else decode_card_options(row.get("card_options"))
    selected = str(row.get("payment_method_id") or "")
    reselect = row.get("last_error_code") == CARD_RESELECTION_REQUIRED
    if not first and (options is None or not selected or (not reselect and selected not in {o["id"] for o in options})):
        return None
    expires_at = _decode_dt(row.get("buyer_action_expires_at"))
    confirmed = row.get("card_confirmed_at") is not None
    if not confirmed and isinstance(expires_at, datetime) and expires_at <= datetime.now(timezone.utc):
        return None
    return {**({"choose_another": True} if reselect else {}),
            "options": options, "options_text": row["card_options"], "selected": selected,
            "confirmed": confirmed, "expires_at": expires_at,
            "new_card": row.get("card_new_requested_at") is not None,
            **({"first_card": True} if first else {}),
            **({"late": late_card_ids(row["card_options"]), "new_card_spent": new_card_spent(row["card_options"])}
               if went_back(row["card_options"]) else {})}


# THE BUYER ASKS FOR A NEW CARD instead of a saved one (migration 301): the same conditions as the confirmation (waiting,
# unheld, no token, no pending write, not purged, not confirmed, the deadline not passed, a card list offered), recorded
# once (a repeat keeps the first time). The row is due at once: the worker then leaves the wait for the card page. Not once
# the purchase has asked for as many as it may (`:spent`, the mark of NEW_CARD_REQUESTS_MAX in the list itself).
_REQUEST_NEW_CARD_SQL = """
    UPDATE a2a_rail_purchases
       SET card_new_requested_at = COALESCE(card_new_requested_at, clock_timestamp()),
           last_error_code = CASE WHEN last_error_code IN ('card_choice_required', 'card_reselection_required') THEN NULL ELSE last_error_code END,
           next_poll_at = clock_timestamp(),
           updated_at = clock_timestamp()
     WHERE id = :id AND agent_id = :agent_id AND agent_user_ref_hash = :agent_user_ref_hash
       AND state = 'quoting' AND pending_write IS NULL AND payment_token_id IS NULL
       AND contact_purged_at IS NULL AND card_confirmed_at IS NULL AND claimed_by IS NULL
       AND card_options IS NOT NULL
       AND card_options NOT LIKE :spent
       AND (buyer_action_expires_at IS NULL OR buyer_action_expires_at > clock_timestamp())
       AND (last_error_code IS NULL OR last_error_code NOT LIKE '%money_result_seen%')
    RETURNING *
"""
_REQUEST_NEW_CARD_SQL_SQLITE = _REQUEST_NEW_CARD_SQL.replace("clock_timestamp()", "CURRENT_TIMESTAMP")


async def request_new_card(purchase_id: str, agent_id: str, agent_user_ref_hash: str) -> Optional[Dict[str, Any]]:
    """Record that the buyer asked for a new card (the SQL above). None when the row is not this owner's or no longer
    waits: the caller re-reads to tell a repeat from a refusal."""
    if not _ID_RE.match(str(purchase_id or "")):
        return None
    values = {"id": purchase_id, "agent_id": str(agent_id or "").strip(),
              "agent_user_ref_hash": str(agent_user_ref_hash or "").strip(),
              "spent": f'%"went_back":{NEW_CARD_REQUESTS_MAX}}}'}
    if vic_checkout_enabled():
        # The limit fence (migration 328): a new card leads to a token of its own, never for a limit purchase.
        if IS_POSTGRES:
            return _purchase(await database.fetch_one(_REQUEST_NEW_CARD_FENCED_SQL, values))
        return _purchase(await database.fetch_one(_REQUEST_NEW_CARD_FENCED_SQL_SQLITE, values))
    if IS_POSTGRES:
        return _purchase(await database.fetch_one(_REQUEST_NEW_CARD_SQL, values))
    return _purchase(await database.fetch_one(_REQUEST_NEW_CARD_SQL_SQLITE, values))


# THE BUYER GOES BACK TO THE SAVED CARDS (above) from a new card they asked for: one guarded write, by the page and never by the
# worker. Only while that card is still waited for, on its page (`needs_payment_method`) or a moment before it (`quoting`): not
# confirmed, no token, nothing pending, not purged, the deadline ahead, and NO worker on the row. The worker takes a bound card
# as the confirmed one under its claim (`_CONFIRM_NEW_CARD_SQL`), so of the two only the first to commit writes: it finds the
# card no longer waited for, or this finds it confirmed. All at once:
#   - the request goes, and the row names a card the buyer had: the unfinished one is not the row's any more, so nothing binds
#     it, confirms it or pays with it, whenever it is finished on a page that is still open;
#   - the page goes with its address, and with it the schedule's code: how often `bound` was sent and how many pages were opened
#     over a failed one are counted afresh for a next page (their number is bounded by NEW_CARD_REQUESTS_MAX);
#   - the order lock goes, as on every way to `quoting`: the price is locked again before the buyer can approve;
#   - THE DEADLINE STAYS. The next wait keeps it (`_PARK_FOR_CARD_CHOICE_SQL` never moves one) and a next card page ends by it
#     (a2a_rail_worker `_card_page_until`), so going back and forth never makes the purchase live longer.
_BACK_TO_SAVED_CARDS_SQL = """
    UPDATE a2a_rail_purchases
       SET state = 'quoting',
           card_new_requested_at = NULL,
           card_options = :before,
           payment_method_id = :method_id,
           order_id = NULL, quote_id = NULL, quoted_total_minor = NULL, shipping_minor = NULL, tax_minor = NULL,
           buyer_action_kind = NULL, buyer_action_url = NULL,
           last_error_code = NULL,
           next_poll_at = clock_timestamp(),
           state_entered_at = clock_timestamp(),
           updated_at = clock_timestamp()
     WHERE id = :id AND agent_id = :agent_id AND agent_user_ref_hash = :agent_user_ref_hash
       AND state IN ('quoting', 'needs_payment_method')
       AND card_new_requested_at IS NOT NULL AND card_confirmed_at IS NULL
       AND claimed_by IS NULL AND pending_write IS NULL AND payment_token_id IS NULL
       AND contact_purged_at IS NULL
       AND card_options = :card_options
       AND (order_id IS NULL OR order_id NOT LIKE 'vic:%')
       AND buyer_action_expires_at > clock_timestamp()
       AND (last_error_code IS NULL OR last_error_code NOT LIKE '%money_result_seen%')
    RETURNING *
"""
_BACK_TO_SAVED_CARDS_SQL_SQLITE = _BACK_TO_SAVED_CARDS_SQL.replace("clock_timestamp()", "CURRENT_TIMESTAMP")


def _text_before(text: Any) -> Optional[str]:
    """The list as going back leaves it, or None: no saved card of before to go back to."""
    before, count = cards_before(text), went_back(text) + 1
    if not before or count > NEW_CARD_REQUESTS_MAX:
        return None
    return _json_text({"before": before, "went_back": count})


def can_use_saved_card(row: Mapping[str, Any]) -> bool:
    """The buyer may go back from the new card this row waits for to a card they had. A worker on the row or a write of its
    does not say no (it is over in a moment: the write is then asked for again). Pure but for the clock."""
    expires_at = _decode_dt(row.get("buyer_action_expires_at"))
    return (
        row.get("state") in ("quoting", "needs_payment_method")
        and row.get("card_new_requested_at") is not None and row.get("card_confirmed_at") is None
        and not row.get("payment_token_id") and row.get("contact_purged_at") is None and not limit_mode(row)
        and not str(row.get("order_id") or "").startswith("vic:")
        and not unread_hold(row) and "money_result_seen" not in str(row.get("last_error_code") or "")
        and isinstance(expires_at, datetime) and expires_at > datetime.now(timezone.utc)
        and _text_before(row.get("card_options")) is not None
    )


async def back_to_saved_cards(row: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """Go back (the SQL above) on the owner's `row` as just read. None when it moved on since, or a worker holds it: the caller
    re-reads to tell which."""
    if not can_use_saved_card(row):
        return None
    before = cards_before(row["card_options"])
    current = row.get("payment_method_id")
    values = {**_owner_values(row["id"], row["agent_id"], row["agent_user_ref_hash"]),
              "card_options": row["card_options"], "before": _text_before(row["card_options"]),
              # Its own card while the page was not opened yet, else the newest of before.
              "method_id": current if current in {o["id"] for o in before} else before[0]["id"]}
    fenced = vic_checkout_enabled()  # the limit fence (migration 328), as for the request
    if IS_POSTGRES:
        sql = _BACK_TO_SAVED_CARDS_FENCED_SQL if fenced else _BACK_TO_SAVED_CARDS_SQL
    else:
        sql = _BACK_TO_SAVED_CARDS_FENCED_SQL_SQLITE if fenced else _BACK_TO_SAVED_CARDS_SQL_SQLITE
    return _purchase(await database.fetch_one(sql, values))


# THE NEW CARD IS THE BUYER'S CONFIRMED CARD once it is bound: they chose "Add card and approve". On the held
# `needs_payment_method` row that asked for it, before it moves back to `quoting` (so a crash in between leaves a
# confirmed row the next tick moves on, never an unconfirmed one that would ask for another card).
_CONFIRM_NEW_CARD_SQL = """
    UPDATE a2a_rail_purchases
       SET card_confirmed_at = clock_timestamp(), updated_at = clock_timestamp()
     WHERE id = :id AND claimed_by = :holder AND state = 'needs_payment_method' AND payment_method_id = :method_id
       AND card_new_requested_at IS NOT NULL AND card_confirmed_at IS NULL AND payment_token_id IS NULL
       AND (last_error_code IS NULL OR last_error_code NOT LIKE '%money_result_seen%')
    RETURNING *
"""
_CONFIRM_NEW_CARD_SQL_SQLITE = _CONFIRM_NEW_CARD_SQL.replace("clock_timestamp()", "CURRENT_TIMESTAMP")


async def confirm_new_card_as_holder(purchase_id: str, worker_id: str, *, method_id: str) -> Optional[Dict[str, Any]]:
    """Take the newly bound card as the confirmed one (the SQL above). None when the row is not held, not binding the
    card it names, did not ask for a new card, or is confirmed already."""
    values = {"id": _require(_ID_RE, purchase_id, "purchase_id"), "holder": _require(_WORKER_RE, worker_id, "worker_id"),
              "method_id": _rail_ref(method_id, "method_id")}
    if values["method_id"] is None:
        raise ValueError("method_id is required")
    if IS_POSTGRES:
        return _purchase(await database.fetch_one(_CONFIRM_NEW_CARD_SQL, values))
    return _purchase(await database.fetch_one(_CONFIRM_NEW_CARD_SQL_SQLITE, values))


async def confirm_card_choice(
    purchase_id: str, agent_id: str, agent_user_ref_hash: str, *, method_id: str, options_text: str
) -> Optional[Dict[str, Any]]:
    """Record the buyer's card (the compare-and-swap above). `method_id` must be one of the cards in `options_text`, the
    stored list the caller read. None when the row is not this owner's or no longer waits with exactly those cards: the
    caller re-reads to tell an identical repeat (the same card, already confirmed) from a conflict."""
    if not _ID_RE.match(str(purchase_id or "")):
        return None
    method = _rail_ref(method_id, "method_id")
    options = decode_card_options(options_text)
    if method is None or options is None or method not in {o["id"] for o in options}:
        raise ValueError("method_id must be one of the options")
    values = {
        "id": purchase_id, "agent_id": str(agent_id or "").strip(),
        "agent_user_ref_hash": str(agent_user_ref_hash or "").strip(),
        "method_id": method, "card_options": options_text,
    }
    if vic_checkout_enabled():
        # The limit fence (migration 328): never a card confirmed for a purchase paid from a limit.
        if IS_POSTGRES:
            return _purchase(await database.fetch_one(_CONFIRM_CARD_CHOICE_FENCED_SQL, values))
        return _purchase(await database.fetch_one(_CONFIRM_CARD_CHOICE_FENCED_SQL_SQLITE, values))
    if IS_POSTGRES:
        return _purchase(await database.fetch_one(_CONFIRM_CARD_CHOICE_SQL, values))
    return _purchase(await database.fetch_one(_CONFIRM_CARD_CHOICE_SQL_SQLITE, values))


# ── THE LIMIT FENCE (migration 328, reusable Visa limits, PR 4; dark: AGENPAS_VIC_CHECKOUT_ENABLED) ──────────
#
# A purchase is paid EITHER by the rail's one-time token (the card choice, then the mint) OR by a draw on the buyer's
# reusable Visa limit, never both. `payment_mode = 'limit'` is the fence, set by ONE compare-and-swap with the card
# confirmation's own preconditions (waiting in `quoting`, unheld, no token, no pending write, not purged, unconfirmed, no
# new card asked for, the cards as read), and only while it is NULL:
#   - with the switch on, the confirmation and the new-card request refuse a limit row in their own SQL (the FENCED
#     variants below), and choosing a limit refuses a confirmed row: whichever lands first wins;
#   - the worker never mints a token for a limit row, switch on or off (a2a_rail_worker._limit_mode);
#   - the draw runs only on a limit row under the worker's write-ahead (`vic.limit#draw`), and the move that hands its
#     credential to the checkout (`start_limit_relay_as_holder`) requires no token, the limit mode and that write-ahead;
#   - `release_limit` (a declined or expired limit create, back to the card choice) only while nothing is pending or
#     drawn: still `quoting`, no pending write, no token, unconfirmed.
# The saved-card review (saved_card_snapshot) does not read the column, so a fenced row can still be reviewed for the
# limit's create. A row read without the column (328 not applied) reads as no limit: nothing here is called then, and
# with the switch on every statement below fails (the caller answers "unavailable"): apply 328 before the switch.

VIC_CHECKOUT_ENABLED_ENV = "AGENPAS_VIC_CHECKOUT_ENABLED"
PAYMENT_MODE_LIMIT = "limit"


def vic_checkout_enabled() -> bool:
    """The reusable-Visa checkout's switch, read live. Exactly "1"."""
    return os.getenv(VIC_CHECKOUT_ENABLED_ENV) == "1"


def limit_mode(row: Optional[Mapping[str, Any]]) -> bool:
    """The row is paid from a limit (whatever the switch says: the fence holds with it off too)."""
    return bool(row) and row.get("payment_mode") == PAYMENT_MODE_LIMIT


_CONFIRM_CARD_CHOICE_FENCED_SQL = _CONFIRM_CARD_CHOICE_SQL.replace(
    "AND card_new_requested_at IS NULL\n", "AND card_new_requested_at IS NULL AND payment_mode IS NULL\n")
_CONFIRM_CARD_CHOICE_FENCED_SQL_SQLITE = _CONFIRM_CARD_CHOICE_FENCED_SQL.replace("clock_timestamp()", "CURRENT_TIMESTAMP")
_REQUEST_NEW_CARD_FENCED_SQL = _REQUEST_NEW_CARD_SQL.replace(
    "AND card_options IS NOT NULL\n", "AND card_options IS NOT NULL AND payment_mode IS NULL\n")
_REQUEST_NEW_CARD_FENCED_SQL_SQLITE = _REQUEST_NEW_CARD_FENCED_SQL.replace("clock_timestamp()", "CURRENT_TIMESTAMP")
assert "payment_mode IS NULL" in _CONFIRM_CARD_CHOICE_FENCED_SQL and "payment_mode IS NULL" in _REQUEST_NEW_CARD_FENCED_SQL
_BACK_TO_SAVED_CARDS_FENCED_SQL = _BACK_TO_SAVED_CARDS_SQL.replace(
    "AND contact_purged_at IS NULL\n", "AND contact_purged_at IS NULL AND payment_mode IS NULL\n")
_BACK_TO_SAVED_CARDS_FENCED_SQL_SQLITE = _BACK_TO_SAVED_CARDS_FENCED_SQL.replace("clock_timestamp()", "CURRENT_TIMESTAMP")
assert "payment_mode IS NULL" in _BACK_TO_SAVED_CARDS_FENCED_SQL

# The buyer chose "Set a spending limit" (the AgenPaz page's prepare): the card confirmation's own preconditions, and
# no limit yet. Sets nothing the review reads; the row stays parked (its poll, its deadline, its park code).
_CHOOSE_LIMIT_SQL = """
    UPDATE a2a_rail_purchases
       SET payment_mode = 'limit', updated_at = clock_timestamp()
     WHERE id = :id AND agent_id = :agent_id AND agent_user_ref_hash = :agent_user_ref_hash
       AND state = 'quoting' AND pending_write IS NULL AND payment_token_id IS NULL
       AND contact_purged_at IS NULL AND card_confirmed_at IS NULL AND claimed_by IS NULL
       AND card_new_requested_at IS NULL AND payment_mode IS NULL
       AND (last_error_code IS NULL OR last_error_code <> 'card_reselection_required')
       AND card_options = :card_options
       AND (buyer_action_expires_at IS NULL OR buyer_action_expires_at > clock_timestamp())
       AND (last_error_code IS NULL OR last_error_code NOT LIKE '%money_result_seen%')
    RETURNING *
"""
_CHOOSE_LIMIT_SQL_SQLITE = _CHOOSE_LIMIT_SQL.replace("clock_timestamp()", "CURRENT_TIMESTAMP")

# Back to "Pay for this item" (the limit's create was declined or expired): only while nothing is pending or drawn.
# Due at once, so the worker parks it for the card choice again.
_RELEASE_LIMIT_SQL = """
    UPDATE a2a_rail_purchases
       SET payment_mode = NULL, next_poll_at = clock_timestamp(), updated_at = clock_timestamp()
     WHERE id = :id AND agent_id = :agent_id AND agent_user_ref_hash = :agent_user_ref_hash
       AND state = 'quoting' AND payment_mode = 'limit' AND pending_write IS NULL AND payment_token_id IS NULL
       AND claimed_by IS NULL AND card_confirmed_at IS NULL
    RETURNING *
"""
_RELEASE_LIMIT_SQL_SQLITE = _RELEASE_LIMIT_SQL.replace("clock_timestamp()", "CURRENT_TIMESTAMP")

# The worker's fall-back (a declined draw): the held row, nothing pending, no token.
_RELEASE_LIMIT_AS_HOLDER_SQL = """
    UPDATE a2a_rail_purchases
       SET payment_mode = NULL, updated_at = clock_timestamp()
     WHERE id = :id AND claimed_by = :holder AND state = 'quoting' AND payment_mode = 'limit'
       AND pending_write IS NULL AND payment_token_id IS NULL
    RETURNING *
"""
_RELEASE_LIMIT_AS_HOLDER_SQL_SQLITE = _RELEASE_LIMIT_AS_HOLDER_SQL.replace("clock_timestamp()", "CURRENT_TIMESTAMP")

# The draw is issued: in ONE statement the draw's write-ahead becomes the relay's and the row moves to
# `awaiting_authorization` (the limit authorized it; no buyer page, no deadline: the relay's pending write keeps the
# sweep off it). A crash anywhere after it leaves the relay's write pending: held, never resent (the worker's rule for
# every relay). Before it, the draw's write: read again by purchase (vic_autodraw.draw is idempotent).
_START_LIMIT_RELAY_SQL = """
    UPDATE a2a_rail_purchases
       SET state = 'awaiting_authorization',
           pending_write = :relay_action, pending_write_at = clock_timestamp(),
           buyer_action_kind = NULL, buyer_action_url = NULL, buyer_action_expires_at = NULL,
           last_error_code = NULL,
           state_entered_at = clock_timestamp(), updated_at = clock_timestamp()
     WHERE id = :id AND claimed_by = :holder AND state = 'quoting' AND payment_mode = 'limit'
       AND pending_write = :draw_action AND payment_token_id IS NULL AND card_confirmed_at IS NULL
       AND contact_purged_at IS NULL
    RETURNING *
"""
_START_LIMIT_RELAY_SQL_SQLITE = _START_LIMIT_RELAY_SQL.replace("clock_timestamp()", "CURRENT_TIMESTAMP")


def _owner_values(purchase_id: str, agent_id: str, agent_user_ref_hash: str) -> Dict[str, Any]:
    return {"id": _require(_ID_RE, purchase_id, "purchase_id"), "agent_id": str(agent_id or "").strip(),
            "agent_user_ref_hash": str(agent_user_ref_hash or "").strip()}


async def choose_limit(
    purchase_id: str, agent_id: str, agent_user_ref_hash: str, *, options_text: str
) -> Optional[Dict[str, Any]]:
    """Set the limit fence on this owner's waiting purchase (the SQL above). None when it no longer waits with exactly
    those cards, is confirmed, or already chose a limit: the caller re-reads to tell a repeat from a refusal. The caller
    holds the purchase's action guard (services/payment_orchestration/vic_checkout.choose_limit). Its own switch first:
    with AGENPAS_VIC_CHECKOUT_ENABLED off nothing is written, whoever calls."""
    if not vic_checkout_enabled():
        return None
    if decode_card_options(options_text) is None:
        raise ValueError("options_text must be the stored card list")
    values = {**_owner_values(purchase_id, agent_id, agent_user_ref_hash), "card_options": options_text}
    if IS_POSTGRES:
        return _purchase(await database.fetch_one(_CHOOSE_LIMIT_SQL, values))
    return _purchase(await database.fetch_one(_CHOOSE_LIMIT_SQL_SQLITE, values))


async def release_limit(purchase_id: str, agent_id: str, agent_user_ref_hash: str) -> Optional[Dict[str, Any]]:
    """Lift the fence (the SQL above). None when there is none, or a draw is pending or done."""
    values = _owner_values(purchase_id, agent_id, agent_user_ref_hash)
    if IS_POSTGRES:
        return _purchase(await database.fetch_one(_RELEASE_LIMIT_SQL, values))
    return _purchase(await database.fetch_one(_RELEASE_LIMIT_SQL_SQLITE, values))


async def release_limit_as_holder(purchase_id: str, worker_id: str) -> Optional[Dict[str, Any]]:
    values = {"id": _require(_ID_RE, purchase_id, "purchase_id"), "holder": _require(_WORKER_RE, worker_id, "worker_id")}
    if IS_POSTGRES:
        return _purchase(await database.fetch_one(_RELEASE_LIMIT_AS_HOLDER_SQL, values))
    return _purchase(await database.fetch_one(_RELEASE_LIMIT_AS_HOLDER_SQL_SQLITE, values))


async def start_limit_relay_as_holder(
    purchase_id: str, worker_id: str, *, draw_action: str, relay_action: str
) -> Optional[Dict[str, Any]]:
    values = {"id": _require(_ID_RE, purchase_id, "purchase_id"), "holder": _require(_WORKER_RE, worker_id, "worker_id"),
              "draw_action": _require(_ACTION_RE, draw_action, "draw_action"),
              "relay_action": _require(_ACTION_RE, relay_action, "relay_action")}
    if IS_POSTGRES:
        return _purchase(await database.fetch_one(_START_LIMIT_RELAY_SQL, values))
    return _purchase(await database.fetch_one(_START_LIMIT_RELAY_SQL_SQLITE, values))


# The checkout path's order lock: Pivota's own order reference and the approval ceiling the token is
# then minted for, on a held `quoting` row that has neither yet, no token and no pending write. Never a
# second time: a locked row is not locked again (a re-quote clears both first, through the transition).
_LOCK_CHECKOUT_ORDER_SQL = """
    UPDATE a2a_rail_purchases
       SET order_id = :order_id,
           quoted_total_minor = :quoted_total_minor,
           ceiling_source = :ceiling_source,
           updated_at = clock_timestamp()
     WHERE id = :id
       AND state = 'quoting'
       AND claimed_by = :holder
       AND pending_write IS NULL
       AND payment_token_id IS NULL
       AND order_id IS NULL
       AND quoted_total_minor IS NULL
       AND contact_purged_at IS NULL
    RETURNING *
"""
_LOCK_CHECKOUT_ORDER_SQL_SQLITE = _LOCK_CHECKOUT_ORDER_SQL.replace("clock_timestamp()", "CURRENT_TIMESTAMP")
_CEILING_SOURCE_RE = re.compile(r"^[a-z0-9_]{1,32}\Z")


async def lock_checkout_order_as_holder(
    purchase_id: str, worker_id: str, *, order_id: str, quoted_total_minor: int, ceiling_source: str
) -> Optional[Dict[str, Any]]:
    """Lock a held `quoting` row for the checkout path. None when the row is not held in `quoting`, is
    already locked, holds a token or a pending write, or its contact was purged. Malformed values (a
    card-number shaped order id included) raise before any SQL."""
    values = {
        "id": purchase_id,
        "holder": _require(_WORKER_RE, worker_id, "worker_id"),
        "order_id": _rail_ref(_require(_RAIL_REF_RE, order_id, "order_id"), "order_id"),
        "quoted_total_minor": _require_minor(quoted_total_minor, "quoted_total_minor", positive=True),
        "ceiling_source": _require(_CEILING_SOURCE_RE, ceiling_source, "ceiling_source"),
    }
    if values["quoted_total_minor"] is None:
        raise ValueError("quoted_total_minor is required")
    if IS_POSTGRES:
        return _purchase(await database.fetch_one(_LOCK_CHECKOUT_ORDER_SQL, values))
    return _purchase(await database.fetch_one(_LOCK_CHECKOUT_ORDER_SQL_SQLITE, values))


# The provider's checkout task, once its confirm is answered: recorded in the SAME statement that
# resolves the confirm's write-ahead, on a held `paying` row with no task yet, so an answer seen twice
# (or a task id from another flow) can never replace the one being polled.
_RECORD_CHECKOUT_TASK_SQL = """
    UPDATE a2a_rail_purchases
       SET checkout_task_id = :checkout_task_id,
           pending_write = NULL,
           pending_write_at = NULL,
           updated_at = clock_timestamp()
     WHERE id = :id
       AND state = 'paying'
       AND claimed_by = :holder
       AND pending_write = :resolves_write
       AND checkout_task_id IS NULL
    RETURNING *
"""
_RECORD_CHECKOUT_TASK_SQL_SQLITE = _RECORD_CHECKOUT_TASK_SQL.replace("clock_timestamp()", "CURRENT_TIMESTAMP")


async def record_checkout_task_as_holder(
    purchase_id: str, worker_id: str, *, checkout_task_id: str, resolves_write: str
) -> Optional[Dict[str, Any]]:
    """Record the checkout's task id and resolve the confirm's pending write (`resolves_write`). None
    when the row is not held in `paying` with that write pending and no task yet. Malformed values
    (a card-number shaped id included) raise before any SQL."""
    values = {
        "id": purchase_id,
        "holder": _require(_WORKER_RE, worker_id, "worker_id"),
        "checkout_task_id": _rail_ref(_require(_RAIL_REF_RE, checkout_task_id, "checkout_task_id"), "checkout_task_id"),
        "resolves_write": _require(_ACTION_RE, resolves_write, "resolves_write"),
    }
    if IS_POSTGRES:
        return _purchase(await database.fetch_one(_RECORD_CHECKOUT_TASK_SQL, values))
    return _purchase(await database.fetch_one(_RECORD_CHECKOUT_TASK_SQL_SQLITE, values))


# A held checkout's lookups, counted WRITE-AHEAD (before the read goes out), so a step that crashes in the
# middle of one still counts it: at most `max_tries` per row, ever. Fenced on the holder and `paying`.
_COUNT_CHECKOUT_LOOKUP_SQL = """
    UPDATE a2a_rail_purchases
       SET checkout_lookups = COALESCE(checkout_lookups, 0) + 1,
           updated_at = clock_timestamp()
     WHERE id = :id
       AND state = 'paying'
       AND claimed_by = :holder
       AND COALESCE(checkout_lookups, 0) < :max_tries
    RETURNING *
"""
_COUNT_CHECKOUT_LOOKUP_SQL_SQLITE = _COUNT_CHECKOUT_LOOKUP_SQL.replace("clock_timestamp()", "CURRENT_TIMESTAMP")


async def count_checkout_lookup_as_holder(purchase_id: str, worker_id: str, *, max_tries: int) -> Optional[Dict[str, Any]]:
    """Count one lookup of a held checkout before it is sent. None when the cap is reached, or the row is not
    this worker's `paying` row: then no lookup may go out."""
    if isinstance(max_tries, bool) or not isinstance(max_tries, int) or not 1 <= max_tries <= 50:
        raise ValueError("max_tries must be in 1..50")
    values = {"id": _require(_ID_RE, purchase_id, "purchase_id"),
              "holder": _require(_WORKER_RE, worker_id, "worker_id"), "max_tries": max_tries}
    if IS_POSTGRES:
        return _purchase(await database.fetch_one(_COUNT_CHECKOUT_LOOKUP_SQL, values))
    return _purchase(await database.fetch_one(_COUNT_CHECKOUT_LOOKUP_SQL_SQLITE, values))


# A task id an answer AFTER the confirm named, noted on a row held for that answer (its card code was
# scrubbed): recorded so a human has the task to look up, WITHOUT resolving the confirm's pending write.
_NOTE_CHECKOUT_TASK_SQL = """
    UPDATE a2a_rail_purchases
       SET checkout_task_id = :checkout_task_id, updated_at = clock_timestamp()
     WHERE id = :id AND state = 'paying' AND claimed_by = :holder AND checkout_task_id IS NULL
    RETURNING *
"""
_NOTE_CHECKOUT_TASK_SQL_SQLITE = _NOTE_CHECKOUT_TASK_SQL.replace("clock_timestamp()", "CURRENT_TIMESTAMP")


async def note_checkout_task_as_holder(purchase_id: str, worker_id: str, *, checkout_task_id: str) -> Optional[Dict[str, Any]]:
    """Record the task id on a `paying` row this worker holds that has none, leaving any pending write. None
    otherwise. Malformed values raise before any SQL."""
    values = {
        "id": _require(_ID_RE, purchase_id, "purchase_id"),
        "holder": _require(_WORKER_RE, worker_id, "worker_id"),
        "checkout_task_id": _rail_ref(_require(_RAIL_REF_RE, checkout_task_id, "checkout_task_id"), "checkout_task_id"),
    }
    if IS_POSTGRES:
        return _purchase(await database.fetch_one(_NOTE_CHECKOUT_TASK_SQL, values))
    return _purchase(await database.fetch_one(_NOTE_CHECKOUT_TASK_SQL_SQLITE, values))


# ── the operator's resolution of a HELD checkout ─────────────────────────────────────────────
#
# A checkout the worker HELD (a code in a2a_rail_worker._CHECKOUT_HOLD_CODES) stays in `paying` for good:
# no sweep ends `paying`, and the worker never resolves a hold by itself. A HUMAN who has checked the
# provider's side (no order, no charge for this purchase) ends it here, through jobs/a2a_rail_operator.py.
# Compare-and-swap on the hold code the human read, on an UNCLAIMED `paying` checkout row (it has a token
# id): a row that moved since, or that a worker holds right now, is not touched. The terminal write NULLs
# the contact, the page, the pending write and the claim, like every terminal write here.
_OPERATOR_FAIL_HELD_CHECKOUT_SQL = """
    UPDATE a2a_rail_purchases
       SET state = 'failed',
           last_error_code = :code,
           pending_write = NULL,
           pending_write_at = NULL,
           buyer_action_kind = NULL,
           buyer_action_url = NULL,
           buyer_action_expires_at = NULL,
           buyer_email = NULL,
           shipping_address = NULL,
           claimed_by = NULL,
           claimed_at = NULL,
           terminal_at = clock_timestamp(),
           state_entered_at = clock_timestamp(),
           updated_at = clock_timestamp()
     WHERE id = :id
       AND state = 'paying'
       AND claimed_by IS NULL
       AND payment_token_id IS NOT NULL
       AND last_error_code = :expected_code
       AND merchant_order_id IS NULL AND final_total_minor IS NULL
       AND state_entered_at < clock_timestamp() - (:min_age_seconds * INTERVAL '1 second')
    RETURNING *
"""
_OPERATOR_FAIL_HELD_CHECKOUT_SQL_SQLITE = """
    UPDATE a2a_rail_purchases
       SET state = 'failed',
           last_error_code = :code,
           pending_write = NULL,
           pending_write_at = NULL,
           buyer_action_kind = NULL,
           buyer_action_url = NULL,
           buyer_action_expires_at = NULL,
           buyer_email = NULL,
           shipping_address = NULL,
           claimed_by = NULL,
           claimed_at = NULL,
           terminal_at = CURRENT_TIMESTAMP,
           state_entered_at = CURRENT_TIMESTAMP,
           updated_at = CURRENT_TIMESTAMP
     WHERE id = :id
       AND state = 'paying'
       AND claimed_by IS NULL
       AND payment_token_id IS NOT NULL
       AND last_error_code = :expected_code
       AND merchant_order_id IS NULL AND final_total_minor IS NULL
       AND state_entered_at < datetime('now', '-' || :min_age_seconds || ' seconds')
    RETURNING *
"""
#: The operator's list: `paying` checkout rows whose code is one of the caller's (the hold set). Names its columns: no contact, no URL, no rail id beyond the purchase's own.
_LIST_PAYING_CHECKOUTS_SQL = """
    SELECT id, state, last_error_code, pending_write, claimed_by,
           CASE WHEN checkout_task_id IS NULL THEN 0 ELSE 1 END AS has_task, state_entered_at, updated_at
      FROM a2a_rail_purchases
     WHERE state = 'paying'
       AND payment_token_id IS NOT NULL
       AND last_error_code = ANY(string_to_array(CAST(:codes AS TEXT), ','))
     ORDER BY updated_at, id
     LIMIT :limit
"""
_LIST_PAYING_CHECKOUTS_SQL_SQLITE = _LIST_PAYING_CHECKOUTS_SQL.replace(
    "last_error_code = ANY(string_to_array(CAST(:codes AS TEXT), ','))", "instr(',' || :codes || ',', ',' || last_error_code || ',') > 0")
#: The other rows a person has to look at, in every live state: a checkout hold is in the list above. `vic`: a VIC order's, whose
#: step has its own holds. Not one whose authorization's step crashed: the worker goes on reading that by itself.
_LIST_UNREAD_HOLDS_SQL = """
    SELECT id, state, last_error_code, pending_write, claimed_by,
           CASE WHEN checkout_task_id IS NULL THEN 0 ELSE 1 END AS has_task, state_entered_at, updated_at,
           CASE WHEN pending_write LIKE 'vic.%' OR order_id LIKE 'vic:%' THEN 1 ELSE 0 END AS vic
      FROM a2a_rail_purchases
     WHERE state IN ('opened', 'needs_payment_method', 'quoting', 'awaiting_authorization', 'paying')
       AND (last_error_code LIKE '%money_result_seen%' OR last_error_code LIKE '%vic_limit_fence_held%'
            OR (pending_write IS NOT NULL AND pending_write <> 'vic.order#authorization' AND last_error_code LIKE '%worker_error'))
     ORDER BY updated_at, id
     LIMIT :limit
"""
#: A limit draw held for a person (a2a_rail_worker.LIMIT_DRAW_UNSPENT, PR 5c): a `quoting` row whose drawn credential was
#: never relayed, the draw's own write still pending. The same columns as the lists above (no payment_mode: it reads
#: without migration 328's column).
_LIST_LIMIT_UNSPENT_SQL = """
    SELECT id, state, last_error_code, pending_write, claimed_by,
           CASE WHEN checkout_task_id IS NULL THEN 0 ELSE 1 END AS has_task, state_entered_at, updated_at
      FROM a2a_rail_purchases
     WHERE state = 'quoting'
       AND last_error_code = :code
       AND pending_write = :draw_action
       AND payment_token_id IS NULL
     ORDER BY updated_at, id
     LIMIT :limit
"""
_GET_LIMIT_UNSPENT_SQL = """
    SELECT id, state, last_error_code, pending_write, claimed_by,
           CASE WHEN checkout_task_id IS NULL THEN 0 ELSE 1 END AS has_task, state_entered_at, updated_at
      FROM a2a_rail_purchases
     WHERE id = :id
       AND state = 'quoting'
       AND pending_write = :draw_action
       AND payment_token_id IS NULL
"""
#: The operator's end of such a row, once its give-back is done (a2a_rail_worker.operator_resolve_limit_unspent):
#: `failed` with the operator's code, by its exact hold code and the draw's own pending write, unclaimed, no token.
_RESOLVE_LIMIT_UNSPENT_SQL = """
    UPDATE a2a_rail_purchases
       SET state = 'failed',
           last_error_code = :code,
           pending_write = NULL,
           pending_write_at = NULL,
           buyer_action_kind = NULL,
           buyer_action_url = NULL,
           buyer_action_expires_at = NULL,
           buyer_email = NULL,
           shipping_address = NULL,
           claimed_by = NULL,
           claimed_at = NULL,
           terminal_at = clock_timestamp(),
           state_entered_at = clock_timestamp(),
           updated_at = clock_timestamp()
     WHERE id = :id
       AND state = 'quoting'
       AND claimed_by IS NULL
       AND payment_token_id IS NULL
       AND last_error_code = :expected_code
       AND pending_write = :draw_action
    RETURNING *
"""
_RESOLVE_LIMIT_UNSPENT_SQL_SQLITE = _RESOLVE_LIMIT_UNSPENT_SQL.replace("clock_timestamp()", "CURRENT_TIMESTAMP")
#: The preview's read of ONE row, by id (the same columns as the list).
_GET_PAYING_CHECKOUT_SQL = """
    SELECT id, state, last_error_code, pending_write, claimed_by,
           CASE WHEN checkout_task_id IS NULL THEN 0 ELSE 1 END AS has_task, state_entered_at, updated_at
      FROM a2a_rail_purchases
     WHERE id = :id
       AND state = 'paying'
       AND payment_token_id IS NOT NULL
"""


_PAYMENT_MODE_COLUMN_PG = """
    SELECT 1 FROM information_schema.columns
     WHERE table_schema = current_schema() AND table_name = 'a2a_rail_purchases' AND column_name = 'payment_mode'
"""
_PAYMENT_MODE_COLUMN_SQLITE = "SELECT 1 FROM pragma_table_info('a2a_rail_purchases') WHERE name = 'payment_mode'"


async def _has_payment_mode_column() -> bool:
    """Whether migration 328's `payment_mode` column is on the table (a catalog read; no lock)."""
    sql = _PAYMENT_MODE_COLUMN_PG if IS_POSTGRES else _PAYMENT_MODE_COLUMN_SQLITE
    return await database.fetch_one(sql) is not None


async def held_limit_rows_included() -> bool:
    """THE one rule for which `paying` checkouts the operator sees and closes: limit rows too whenever the switch is
    on OR migration 328's column is there (a limit row drawn while the switch was on stays a person's to end after it
    went off). The close, the by-id read (dry run and apply) and list-held all use it, so they see exactly the same
    rows: an apply never closes a row its own read (and provider lookup) did not see."""
    return vic_checkout_enabled() or await _has_payment_mode_column()


async def operator_fail_held_checkout(
    purchase_id: str, *, expected_code: str, code: str, min_age_seconds: int
) -> Optional[Dict[str, Any]]:
    """End a HELD checkout as `failed` with `code`. None when the row is not an unclaimed `paying` checkout
    whose code is exactly `expected_code`, in `paying` for at least `min_age_seconds`. Callers: the operator
    job only (a2a_rail_worker's wrapper, which also refuses every code that recorded payment)."""
    if isinstance(min_age_seconds, bool) or not isinstance(min_age_seconds, int) or min_age_seconds < 1800:
        raise ValueError("min_age_seconds must be at least 1800")
    values = {
        "id": _require(_ID_RE, purchase_id, "purchase_id"),
        "expected_code": _require(_CODE_RE, expected_code, "expected_code"),
        "code": _require(_CODE_RE, code, "code"),
        "min_age_seconds": min_age_seconds,
    }
    # A held limit checkout is closed with the switch OFF too: the shared rule (`held_limit_rows_included`).
    limit_on = await held_limit_rows_included()
    if IS_POSTGRES:
        sql = _OPERATOR_FAIL_HELD_CHECKOUT_LIMIT_SQL if limit_on else _OPERATOR_FAIL_HELD_CHECKOUT_SQL
    else:
        sql = _OPERATOR_FAIL_HELD_CHECKOUT_LIMIT_SQL_SQLITE if limit_on else _OPERATOR_FAIL_HELD_CHECKOUT_SQL_SQLITE
    return _purchase(await database.fetch_one(sql, values))


# ── the buyer's shipping address, when the agent did not send it (AgenPas asks the buyer) ──────────
#
# NO NEW COLUMN, NO NEW STATE. A row waits in `opened` with `last_error_code` = 'shipping_address_required'
# and its deadline in `buyer_action_expires_at` (no `buyer_action_kind` / `_url`: there is no rail page). The
# worker parks it (`park_for_shipping_address_as_holder`); the gateway's write (`submit_shipping_address`)
# fills the email and the address ONLY while the row waits and the part it fills is still empty; the expiry
# sweep ends a row past its deadline as 'shipping_address_expired'. Nothing here logs a value.
SHIPPING_ADDRESS_REQUIRED_CODE = "shipping_address_required"
SHIPPING_ADDRESS_EXPIRED_CODE = "shipping_address_expired"

_PARK_FOR_SHIPPING_ADDRESS_SQL = """
    UPDATE a2a_rail_purchases
       SET claimed_by = NULL,
           claimed_at = NULL,
           -- The buyer's submit can land while this worker holds the row (it takes no claim): when both parts
           -- are there by now, the wait is over. The code and the deadline are cleared, never re-armed, so the
           -- expiry sweep can never end a purchase whose contact is complete. An address still EXACTLY the
           -- incomplete one the worker read (incomplete_address) is not there: it counts as absent, as in
           -- a2a_shipping_address.awaits_contact and the submit below.
           buyer_action_expires_at = CASE WHEN buyer_email IS NOT NULL AND shipping_address IS NOT NULL
                AND (CAST(:incomplete_address AS JSONB) IS NULL OR shipping_address <> CAST(:incomplete_address AS JSONB))
                THEN NULL ELSE COALESCE(buyer_action_expires_at, CAST(:expires_at AS TIMESTAMPTZ)) END,
           last_error_code = CASE WHEN buyer_email IS NOT NULL AND shipping_address IS NOT NULL
                AND (CAST(:incomplete_address AS JSONB) IS NULL OR shipping_address <> CAST(:incomplete_address AS JSONB))
                THEN NULL ELSE 'shipping_address_required' END,
           next_poll_at = CASE WHEN buyer_email IS NOT NULL AND shipping_address IS NOT NULL
                AND (CAST(:incomplete_address AS JSONB) IS NULL OR shipping_address <> CAST(:incomplete_address AS JSONB))
                THEN clock_timestamp() ELSE CAST(:next_poll_at AS TIMESTAMPTZ) END,
           updated_at = clock_timestamp()
     WHERE id = :id AND claimed_by = :holder AND state = 'opened' AND pending_write IS NULL
    RETURNING *
"""
_PARK_FOR_SHIPPING_ADDRESS_SQL_SQLITE = (
    _PARK_FOR_SHIPPING_ADDRESS_SQL.replace("clock_timestamp()", "CURRENT_TIMESTAMP")
    .replace("CAST(:expires_at AS TIMESTAMPTZ)", ":expires_at")
    .replace("CAST(:next_poll_at AS TIMESTAMPTZ)", ":next_poll_at")
    .replace("CAST(:incomplete_address AS JSONB)", ":incomplete_address")
)


async def park_for_shipping_address_as_holder(
    purchase_id: str, worker_id: str, *, expires_at: Any, next_poll_at: Any,
    incomplete_address: Optional[Mapping[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Park an `opened` row the worker holds until the buyer's contact arrives: the claim given back, the
    deadline set once (never moved later), the park code written. When the contact landed meanwhile, the
    row is due at once. `incomplete_address`: the stored address the worker read when it lacks a required
    field (a2a_shipping_address.incomplete_address); while the row still holds exactly that, its address is
    not there. None when the row is not held, not `opened`, or has a pending write."""
    values = {
        "id": _require(_ID_RE, purchase_id, "purchase_id"),
        "holder": _require(_WORKER_RE, worker_id, "worker_id"),
        "expires_at": _bind_dt(expires_at),
        "next_poll_at": _bind_dt(next_poll_at),
        "incomplete_address": _address_text(incomplete_address),
    }
    if values["expires_at"] is None or values["next_poll_at"] is None:
        raise ValueError("expires_at and next_poll_at are required")
    if IS_POSTGRES:
        return _purchase(await database.fetch_one(_PARK_FOR_SHIPPING_ADDRESS_SQL, values))
    return _purchase(await database.fetch_one(_PARK_FOR_SHIPPING_ADDRESS_SQL_SQLITE, values))


# THE COMPARE-AND-SWAP. Only while the row waits (`opened`, a part of the contact empty, the deadline not
# passed, the contact never purged, no write pending), and only into an EMPTY part: a stored email (compared
# case-insensitively) or address that differs is never overwritten. Owner-scoped like every agent read.
# "Empty" is THE waiting rule's (a2a_shipping_address.awaits_contact): an address that lacks a required field
# counts as absent. The caller passes the incomplete address it read (:replaces_address), and only a row that
# still holds exactly that one may have it replaced (a compare-and-swap on the value, so a concurrent write
# of a complete address is never overwritten).
_SUBMIT_SHIPPING_ADDRESS_SQL = """
    UPDATE a2a_rail_purchases
       SET buyer_email = COALESCE(buyer_email, CAST(:buyer_email AS TEXT)),
           shipping_address = CASE WHEN shipping_address IS NULL OR shipping_address = CAST(:replaces_address AS JSONB)
                THEN COALESCE(CAST(:shipping_address AS JSONB), shipping_address) ELSE shipping_address END,
           last_error_code = CASE WHEN last_error_code = 'shipping_address_required'
                THEN NULL ELSE last_error_code END,
           buyer_action_expires_at = CASE WHEN buyer_action_kind IS NULL
                THEN NULL ELSE buyer_action_expires_at END,
           next_poll_at = clock_timestamp(),
           updated_at = clock_timestamp()
     WHERE id = :id AND agent_id = :agent_id AND agent_user_ref_hash = :agent_user_ref_hash
       AND state = 'opened' AND pending_write IS NULL AND contact_purged_at IS NULL
       AND (last_error_code IS NULL OR last_error_code NOT LIKE '%money_result_seen%')
       AND (buyer_email IS NULL OR shipping_address IS NULL OR shipping_address = CAST(:replaces_address AS JSONB))
       AND (buyer_action_expires_at IS NULL OR buyer_action_expires_at > clock_timestamp())
       AND (buyer_email IS NOT NULL OR CAST(:email_sent AS TEXT) IS NOT NULL)
       AND ((shipping_address IS NOT NULL AND CAST(:replaces_sent AS TEXT) IS NULL)
            OR CAST(:address_sent AS TEXT) IS NOT NULL)
       AND (CAST(:email_sent AS TEXT) IS NULL OR buyer_email IS NULL
            OR lower(buyer_email) = lower(CAST(:buyer_email AS TEXT)))
       AND (CAST(:address_sent AS TEXT) IS NULL OR shipping_address IS NULL
            OR shipping_address = CAST(:shipping_address AS JSONB)
            OR shipping_address = CAST(:replaces_address AS JSONB))
    RETURNING *
"""
_SUBMIT_SHIPPING_ADDRESS_SQL_SQLITE = (
    _SUBMIT_SHIPPING_ADDRESS_SQL.replace("clock_timestamp()", "CURRENT_TIMESTAMP")
    .replace("CAST(:shipping_address AS JSONB)", ":shipping_address")
    .replace("CAST(:replaces_address AS JSONB)", ":replaces_address")
)


def _address_text(address: Optional[Mapping[str, Any]]) -> Optional[str]:
    """An address as the door stores it (create_purchase): one canonical text, so equal addresses compare
    equal on both dialects. None for none."""
    if address is None:
        return None
    if not isinstance(address, Mapping):
        raise ValueError("an address must be an object")
    return json.dumps(dict(address), sort_keys=True) if address else None


async def submit_shipping_address(
    purchase_id: str, agent_id: str, agent_user_ref_hash: str, *,
    buyer_email: Optional[str], shipping_address: Optional[Mapping[str, Any]],
    replaces_address: Optional[Mapping[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Fill the waiting row's empty email and/or address (the compare-and-swap above) and make it due now.
    `replaces_address`: the stored address the caller read when it lacks a required field
    (a2a_shipping_address.incomplete_address); it counts as empty, and is replaced only while the row still
    holds exactly it. None when the row is not this owner's, does not wait, or a part sent differs from the
    stored one: the caller re-reads to tell an identical resubmission (idempotent) from a conflict."""
    if not _ID_RE.match(str(purchase_id or "")):
        return None
    if buyer_email is None and not shipping_address:
        raise ValueError("nothing to submit")
    if shipping_address is not None and not isinstance(shipping_address, Mapping):
        raise ValueError("shipping_address must be an object")
    values = {
        "id": purchase_id,
        "agent_id": str(agent_id or "").strip(),
        "agent_user_ref_hash": str(agent_user_ref_hash or "").strip(),
        "buyer_email": (str(buyer_email).strip() or None) if buyer_email is not None else None,
        # The door's own encoding (create_purchase): one canonical text, so equal addresses compare equal.
        "shipping_address": json.dumps(dict(shipping_address), sort_keys=True) if shipping_address else None,
    }
    # Whether each part was sent, as its own TEXT parameter: one placeholder is never cast two ways.
    values["email_sent"] = "1" if values["buyer_email"] is not None else None
    values["address_sent"] = "1" if values["shipping_address"] is not None else None
    values["replaces_address"] = _address_text(replaces_address)
    values["replaces_sent"] = "1" if values["replaces_address"] is not None else None
    if IS_POSTGRES:
        return _purchase(await database.fetch_one(_SUBMIT_SHIPPING_ADDRESS_SQL, values))
    return _purchase(await database.fetch_one(_SUBMIT_SHIPPING_ADDRESS_SQL_SQLITE, values))


# THE BUYER'S CHANGE on the AgenPaz page, before the approval (services/payment_orchestration/a2a_delivery_details has the
# rule). The card confirmation's own preconditions (waiting in `quoting`, unheld, no token, no pending write, not purged,
# unconfirmed, no new card asked for, a card list offered, the deadline not passed), and only in place of exactly the details
# the page showed. The row goes on waiting: its deadline, its poll and its amount stay. The caller holds the row's lock and
# has refused a purchase paid from a limit.
_CHANGE_DELIVERY_DETAILS_SQL = """
    UPDATE a2a_rail_purchases
       SET buyer_email = :buyer_email, shipping_address = CAST(:shipping_address AS JSONB), updated_at = clock_timestamp()
     WHERE id = :id AND agent_id = :agent_id AND agent_user_ref_hash = :agent_user_ref_hash
       AND state = 'quoting' AND pending_write IS NULL AND payment_token_id IS NULL
       AND contact_purged_at IS NULL AND card_confirmed_at IS NULL AND claimed_by IS NULL
       AND card_new_requested_at IS NULL AND card_options IS NOT NULL
       AND buyer_email = :seen_email AND shipping_address = CAST(:seen_address AS JSONB)
       AND (buyer_action_expires_at IS NULL OR buyer_action_expires_at > clock_timestamp())
       AND (last_error_code IS NULL OR last_error_code NOT LIKE '%money_result_seen%')
    RETURNING *
"""
_CHANGE_DELIVERY_DETAILS_SQL_SQLITE = (
    _CHANGE_DELIVERY_DETAILS_SQL.replace("clock_timestamp()", "CURRENT_TIMESTAMP")
    .replace("CAST(:shipping_address AS JSONB)", ":shipping_address").replace("CAST(:seen_address AS JSONB)", ":seen_address")
)


async def change_delivery_details(
    purchase_id: str, agent_id: str, agent_user_ref_hash: str, *,
    buyer_email: str, shipping_address: Mapping[str, Any], seen_email: str, seen_address: Mapping[str, Any],
) -> Optional[Dict[str, Any]]:
    """The change (the SQL above). None when the purchase does not wait for its approval any more, or holds other details
    than the ones seen."""
    if not str(buyer_email or "").strip() or not shipping_address:
        raise ValueError("both the email and the address are required")
    values = {**_owner_values(purchase_id, agent_id, agent_user_ref_hash),
              "buyer_email": str(buyer_email).strip(), "shipping_address": _address_text(shipping_address),
              "seen_email": seen_email, "seen_address": _address_text(seen_address)}
    if IS_POSTGRES:
        return _purchase(await database.fetch_one(_CHANGE_DELIVERY_DETAILS_SQL, values))
    return _purchase(await database.fetch_one(_CHANGE_DELIVERY_DETAILS_SQL_SQLITE, values))


async def list_limit_unspent(*, code: str, draw_action: str, limit: int = 50) -> List[Dict[str, Any]]:
    """The limit draws held for a person (the SQL above), the oldest first. PII-free columns only."""
    values = {"code": str(code),
              "draw_action": _require(_ACTION_RE, draw_action, "draw_action"), "limit": _limit(limit, 500)}
    return _listed(await database.fetch_all(_LIST_LIMIT_UNSPENT_SQL, values))


async def get_limit_unspent(purchase_id: str, *, draw_action: str) -> Optional[Dict[str, Any]]:
    """ONE `quoting` row with the draw's write pending, by id (the preview's read), or None. PII-free columns only."""
    if not _ID_RE.match(str(purchase_id or "")):
        return None
    row = await database.fetch_one(_GET_LIMIT_UNSPENT_SQL, {
        "id": purchase_id, "draw_action": _require(_ACTION_RE, draw_action, "draw_action")})
    return None if row is None else _listed([row])[0]


async def operator_resolve_limit_unspent(
    purchase_id: str, *, expected_code: str, code: str, draw_action: str
) -> Optional[Dict[str, Any]]:
    """End a limit draw held for a person as `failed` with `code` (the SQL above). None when the row is not an unclaimed
    `quoting` row held with exactly `expected_code` and the draw's write. Caller: the operator job only, through
    a2a_rail_worker.operator_resolve_limit_unspent (which gives the draw back first)."""
    values = {"id": _require(_ID_RE, purchase_id, "purchase_id"), "expected_code": str(expected_code),
              "code": str(code), "draw_action": _require(_ACTION_RE, draw_action, "draw_action")}
    if IS_POSTGRES:
        return _purchase(await database.fetch_one(_RESOLVE_LIMIT_UNSPENT_SQL, values))
    return _purchase(await database.fetch_one(_RESOLVE_LIMIT_UNSPENT_SQL_SQLITE, values))


# A held checkout paid from a limit (PR 4) carries no token: with the limit checkout on (migration 328 applied, so the
# column exists), the operator's list, preview and close take a limit row too. Off: the statements above, unchanged.
_TOKEN_ONLY = "AND payment_token_id IS NOT NULL"
_TOKEN_OR_LIMIT = "AND (payment_token_id IS NOT NULL OR payment_mode = 'limit')"


def _with_limit(sql: str) -> str:
    assert sql.count(_TOKEN_ONLY) == 1, "the held checkout's token predicate moved"
    return sql.replace(_TOKEN_ONLY, _TOKEN_OR_LIMIT)


_LIST_PAYING_CHECKOUTS_LIMIT_SQL = _with_limit(_LIST_PAYING_CHECKOUTS_SQL)
_LIST_PAYING_CHECKOUTS_LIMIT_SQL_SQLITE = _with_limit(_LIST_PAYING_CHECKOUTS_SQL_SQLITE)
_GET_PAYING_CHECKOUT_LIMIT_SQL = _with_limit(_GET_PAYING_CHECKOUT_SQL)
_OPERATOR_FAIL_HELD_CHECKOUT_LIMIT_SQL = _with_limit(_OPERATOR_FAIL_HELD_CHECKOUT_SQL)
_OPERATOR_FAIL_HELD_CHECKOUT_LIMIT_SQL_SQLITE = _with_limit(_OPERATOR_FAIL_HELD_CHECKOUT_SQL_SQLITE)


async def get_paying_checkout(purchase_id: str) -> Optional[Dict[str, Any]]:
    """ONE `paying` checkout row by id (the preview's read), or None. PII-free columns only."""
    if not _ID_RE.match(str(purchase_id or "")):
        return None
    sql = _GET_PAYING_CHECKOUT_LIMIT_SQL if await held_limit_rows_included() else _GET_PAYING_CHECKOUT_SQL
    row = await database.fetch_one(sql, {"id": purchase_id})
    if row is None:
        return None
    item = dict(row)
    for column in ("state_entered_at", "updated_at"):
        item[column] = _decode_dt(item.get(column))
    return item


async def list_unread_holds(*, limit: int = 50) -> List[Dict[str, Any]]:
    """A crashed step's pending write and a money park, as `list_paying_checkouts` shows its own rows: no rail id, contact or URL."""
    return _listed(await database.fetch_all(_LIST_UNREAD_HOLDS_SQL, {"limit": _limit(limit, 500)}))


async def list_paying_checkouts(*, codes: Iterable[str], limit: int = 50) -> List[Dict[str, Any]]:
    """The `paying` checkouts whose code is one of `codes`, the oldest first: chosen before the limit, so no other row takes a place."""
    values = {"codes": ",".join(sorted(codes)), "limit": _limit(limit, 500)}
    limit_on = await held_limit_rows_included()
    if IS_POSTGRES:
        sql = _LIST_PAYING_CHECKOUTS_LIMIT_SQL if limit_on else _LIST_PAYING_CHECKOUTS_SQL
    else:
        sql = _LIST_PAYING_CHECKOUTS_LIMIT_SQL_SQLITE if limit_on else _LIST_PAYING_CHECKOUTS_SQL_SQLITE
    return _listed(await database.fetch_all(sql, values))


def _listed(rows: Iterable[Any]) -> List[Dict[str, Any]]:
    out = []
    for row in rows:
        item = dict(row)
        for column in ("state_entered_at", "updated_at"):
            item[column] = _decode_dt(item.get(column))
        out.append(item)
    return out


# ── the worker's claim pair ──────────────────────────────────────────────────────────────────
#
# House style (db/reap_agentic_ledger): an advisory SELECT of due candidates, then ONE conditional
# UPDATE per candidate that re-checks the state, the lease and the due time. Waiting on the buyer is
# not a failed attempt, so `attempts` does not move in the two buyer states, nor while a row waits for the buyer's card
# (the card choice's park code, only ever written on a `quoting` row and replaced by every transition), nor while an
# `opened` row waits for the buyer's address (its park code, with its deadline set and still ahead on the DB's clock:
# the deadline ends that wait; a NULL or passed deadline counts as before): a long wait must not leave a later write
# no reconcile attempts, nor end a purchase before its own deadline.

_SELECT_DUE_SQL = """
    SELECT id FROM a2a_rail_purchases
     WHERE state IN ('opened', 'needs_payment_method', 'quoting', 'awaiting_authorization', 'paying')
       AND claimed_by IS NULL
       AND next_poll_at <= clock_timestamp()
     ORDER BY next_poll_at, id
     LIMIT :limit
"""
_SELECT_DUE_SQL_SQLITE = _SELECT_DUE_SQL.replace("clock_timestamp()", "CURRENT_TIMESTAMP")

#: The same for a caller that steps several at once: of every buyer the one that has been due longest, and nothing of the
#: buyers named in `:in_hand` or the stores named in `:stores_full` (`_key`, one after the other).
_SELECT_DUE_ONE_A_BUYER_SQL = """
    SELECT id FROM (
        SELECT id, next_poll_at,
               ROW_NUMBER() OVER (PARTITION BY agent_id, agent_user_ref_hash ORDER BY next_poll_at, id) AS nth
          FROM a2a_rail_purchases
         WHERE state IN ('opened', 'needs_payment_method', 'quoting', 'awaiting_authorization', 'paying')
           AND claimed_by IS NULL
           AND next_poll_at <= clock_timestamp()
           AND strpos(:in_hand, '|' || agent_id || '|' || agent_user_ref_hash || '|') = 0
           AND strpos(:stores_full, '|' || merchant_domain || '|') = 0
    ) AS due
     WHERE nth = 1
     ORDER BY next_poll_at, id
     LIMIT :limit
"""
_SELECT_DUE_ONE_A_BUYER_SQL_SQLITE = _SELECT_DUE_ONE_A_BUYER_SQL.replace(
    "clock_timestamp()", "CURRENT_TIMESTAMP").replace("strpos(", "instr(")


def _key(*parts: str) -> str:
    return f"|{'|'.join(parts)}|"

_CLAIM_SQL = """
    UPDATE a2a_rail_purchases
       SET claimed_by = :worker_id,
           claimed_at = clock_timestamp(),
           attempts = CASE WHEN state IN ('needs_payment_method', 'awaiting_authorization')
                OR last_error_code IN ('card_choice_required', 'card_reselection_required')
                OR (last_error_code = 'shipping_address_required' AND buyer_action_expires_at IS NOT NULL
                    AND buyer_action_expires_at > clock_timestamp())
                THEN attempts ELSE attempts + 1 END,
           updated_at = clock_timestamp()
     WHERE id = :id
       AND claimed_by IS NULL
       AND next_poll_at <= clock_timestamp()
       AND state IN ('opened', 'needs_payment_method', 'quoting', 'awaiting_authorization', 'paying')
    RETURNING *
"""
_CLAIM_SQL_SQLITE = _CLAIM_SQL.replace("clock_timestamp()", "CURRENT_TIMESTAMP")

#: Releases the lease; `state_entered_at` is NOT touched (the expiry sweep's clock).
_RELEASE_SQL = """
    UPDATE a2a_rail_purchases
       SET claimed_by = NULL,
           claimed_at = NULL,
           merchant_order_status_url = CASE WHEN state = 'paying'
               THEN COALESCE(merchant_order_status_url, :held_status_url)
               ELSE merchant_order_status_url END,
           merchant_order_id = CASE WHEN state = 'paying'
               THEN COALESCE(merchant_order_id, CAST(:held_order_id AS VARCHAR)) ELSE merchant_order_id END,
           final_total_minor = CASE WHEN state = 'paying'
               THEN COALESCE(final_total_minor, CAST(:held_total AS BIGINT)) ELSE final_total_minor END,
           shipping_minor = CASE WHEN state = 'paying'
               THEN COALESCE(shipping_minor, CAST(:held_shipping AS BIGINT)) ELSE shipping_minor END,
           tax_minor = CASE WHEN state = 'paying'
               THEN COALESCE(tax_minor, CAST(:held_tax AS BIGINT)) ELSE tax_minor END,
           next_poll_at = COALESCE(:next_poll_at, next_poll_at),
           last_error_code = COALESCE(:last_error_code, last_error_code),
           updated_at = clock_timestamp()
     WHERE id = :id AND claimed_by = :worker_id
    RETURNING *
"""
_RELEASE_SQL_SQLITE = _RELEASE_SQL.replace("clock_timestamp()", "CURRENT_TIMESTAMP")

# THE OUTER WHERE RESTATES THE SUBQUERY'S WHOLE PREDICATE (state, pending write AND the clocks),
# here and in the expiry sweep. Under READ
# COMMITTED an UPDATE that waited on a row lock re-checks only its OWN qual against the row's new
# version; `id IN (subquery)` is already decided. Without the restatement a row released and
# re-claimed meanwhile loses its fresh lease here, and the sweep below expires a row whose worker
# recorded a pay write while the sweep waited (db/reap_agentic_ledger.py, the same guard).
_REQUEUE_STALE_SQL = """
    UPDATE a2a_rail_purchases
       SET claimed_by = NULL, claimed_at = NULL, updated_at = clock_timestamp()
     WHERE id IN (
            SELECT id FROM a2a_rail_purchases
             WHERE claimed_by IS NOT NULL
               AND claimed_at < clock_timestamp() - (:lease_seconds * INTERVAL '1 second')
             ORDER BY claimed_at
             LIMIT :limit
           )
       AND claimed_by IS NOT NULL
       AND claimed_at < clock_timestamp() - (:lease_seconds * INTERVAL '1 second')
    RETURNING id
"""
_REQUEUE_STALE_SQL_SQLITE = """
    UPDATE a2a_rail_purchases
       SET claimed_by = NULL, claimed_at = NULL, updated_at = CURRENT_TIMESTAMP
     WHERE id IN (
            SELECT id FROM a2a_rail_purchases
             WHERE claimed_by IS NOT NULL
               AND claimed_at < datetime('now', '-' || :lease_seconds || ' seconds')
             ORDER BY claimed_at
             LIMIT :limit
           )
       AND claimed_by IS NOT NULL
       AND claimed_at < datetime('now', '-' || :lease_seconds || ' seconds')
    RETURNING id
"""

POLLABLE_STATES = _states_in(_CLAIM_SQL, "AND state IN (")
CLAIM_ATTEMPT_EXEMPT_STATES = _states_in(_CLAIM_SQL, "attempts = CASE WHEN state IN (")


def _limit(value: Any, maximum: int) -> int:
    return max(1, min(maximum, int(value)))


async def claim_due_purchases(
    worker_id: str, *, limit: int = 10, buyers_in_hand: Optional[Iterable[Tuple[str, str]]] = None,
    stores_full: Iterable[str] = (),
) -> List[Dict[str, Any]]:
    """Lease up to `limit` purchases whose next poll has come.

    `buyers_in_hand` (`(agent_id, agent_user_ref_hash)`, for a caller that steps several purchases at once): nothing of those
    buyers is leased, of any other buyer one purchase at most, and nothing at the stores (`merchant_domain`) in `stores_full`."""
    _require(_WORKER_RE, worker_id, "worker_id")
    params: Dict[str, Any] = {"limit": _limit(limit, 100)}
    if buyers_in_hand is not None:
        params["in_hand"] = "".join(_key(*buyer) for buyer in buyers_in_hand)
        params["stores_full"] = "".join(map(_key, stores_full))
        candidates = await database.fetch_all(
            _SELECT_DUE_ONE_A_BUYER_SQL if IS_POSTGRES else _SELECT_DUE_ONE_A_BUYER_SQL_SQLITE, params)
    elif IS_POSTGRES:
        candidates = await database.fetch_all(_SELECT_DUE_SQL, params)
    else:
        candidates = await database.fetch_all(_SELECT_DUE_SQL_SQLITE, params)
    claimed: List[Dict[str, Any]] = []
    for candidate in candidates:
        values = {"id": candidate["id"], "worker_id": worker_id}
        if IS_POSTGRES:
            row = await database.fetch_one(_CLAIM_SQL, values)
        else:
            row = await database.fetch_one(_CLAIM_SQL_SQLITE, values)
        got = _purchase(row)
        if got is not None:
            claimed.append(got)
    return claimed


async def release_claim(
    purchase_id: str, worker_id: str, *, next_poll_at: Any = None, last_error_code: Optional[str] = None,
    held_status_url: Optional[str] = None, held_order: Optional[Mapping[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Release a lease. A bound checkout can retain with the hold, in the same holder-fenced write, its first private
    link and its paid order's facts (`held_order`: merchant_order_id, final_total_minor, shipping_minor, tax_minor, each
    kept only where the `paying` row has none). They end nothing: the state stays, and no pending write is resolved."""
    if (held_status_url is not None or held_order is not None) and not last_error_code:
        raise ValueError("held_status_url and held_order require a hold reason")
    order = held_order or {}
    if set(order) - {"merchant_order_id", "final_total_minor", "shipping_minor", "tax_minor"}:
        raise ValueError("held_order has an unknown field")
    values = {
        "id": purchase_id,
        "worker_id": _require(_WORKER_RE, worker_id, "worker_id"),
        "held_status_url": _require_https_url(held_status_url, "held_status_url", required=False),
        "held_order_id": _rail_ref(order.get("merchant_order_id"), "merchant_order_id"),
        **{name: None if order.get(key) is None else _require_minor(order[key], key, positive=key == "final_total_minor")
           for name, key in (("held_total", "final_total_minor"), ("held_shipping", "shipping_minor"),
                             ("held_tax", "tax_minor"))},
        "next_poll_at": _bind_dt(next_poll_at),
        "last_error_code": _optional(_CODE_RE, last_error_code, "last_error_code"),
    }
    if IS_POSTGRES:
        return _purchase(await database.fetch_one(_RELEASE_SQL, values))
    return _purchase(await database.fetch_one(_RELEASE_SQL_SQLITE, values))


_LIST_CLAIMS_OF_SQL = "SELECT id FROM a2a_rail_purchases WHERE claimed_by = :holder"


async def list_claims_of(worker_id: str) -> List[str]:
    """The purchases this worker holds right now (ids only)."""
    rows = await database.fetch_all(_LIST_CLAIMS_OF_SQL, {"holder": _require(_WORKER_RE, worker_id, "worker_id")})
    return [str(row["id"]) for row in rows]


async def requeue_stale_claims(*, lease_seconds: int = 300, limit: int = 50) -> int:
    """Free leases held past `lease_seconds` (a worker that died mid-step). Its pending write, if
    any, stays: the next holder must read the rail before it writes."""
    values = {"lease_seconds": _limit(lease_seconds, 86400), "limit": _limit(limit, 500)}
    if IS_POSTGRES:
        rows = await database.fetch_all(_REQUEUE_STALE_SQL, values)
    else:
        rows = await database.fetch_all(_REQUEUE_STALE_SQL_SQLITE, values)
    return len(rows)


# ── the expiry sweep ─────────────────────────────────────────────────────────────────────────
#
# Unfenced and in bulk, like Reap's: it may end a purchase a worker holds, and clears the claim when
# it does (the worker learns it from a None transition). NEVER 'paying' (money may be moving), never a
# row with a pending write (a write whose outcome nobody has seen yet), and never a row parked on an
# answer that reported money moving (`money_result_seen`): that park is for a human, and expiring it
# would overwrite the only record that money may have moved.
_EXPIRE_SQL = """
    UPDATE a2a_rail_purchases
       SET state = 'expired',
           last_error_code = CASE WHEN buyer_action_expires_at IS NOT NULL
                AND buyer_action_expires_at < clock_timestamp() AND last_error_code = 'shipping_address_required'
                THEN 'shipping_address_expired'
                WHEN buyer_action_expires_at IS NOT NULL AND buyer_action_expires_at < clock_timestamp()
                AND state = 'needs_payment_method' AND buyer_action_kind = 'card_binding' THEN 'card_page_expired'
                WHEN buyer_action_expires_at IS NOT NULL
                AND buyer_action_expires_at < clock_timestamp() THEN 'buyer_action_expired' ELSE 'stale' END,
           buyer_action_kind = NULL, buyer_action_url = NULL, buyer_action_expires_at = NULL,
           buyer_email = NULL, shipping_address = NULL,
           claimed_by = NULL, claimed_at = NULL,
           terminal_at = clock_timestamp(), state_entered_at = clock_timestamp(),
           updated_at = clock_timestamp()
     WHERE id IN (
            SELECT id FROM a2a_rail_purchases
             WHERE state IN ('opened', 'needs_payment_method', 'quoting', 'awaiting_authorization')
               AND pending_write IS NULL
               AND (last_error_code IS NULL OR last_error_code NOT LIKE '%money_result_seen%')
               AND ((buyer_action_expires_at IS NOT NULL AND buyer_action_expires_at < clock_timestamp())
                    OR state_entered_at < clock_timestamp() - (:max_age_seconds * INTERVAL '1 second')
                    OR created_at < clock_timestamp() - (:max_lifetime_seconds * INTERVAL '1 second'))
             ORDER BY state_entered_at
             LIMIT :limit
           )
       AND state IN ('opened', 'needs_payment_method', 'quoting', 'awaiting_authorization')
       AND pending_write IS NULL
       AND (last_error_code IS NULL OR last_error_code NOT LIKE '%money_result_seen%')
       AND ((buyer_action_expires_at IS NOT NULL AND buyer_action_expires_at < clock_timestamp())
            OR state_entered_at < clock_timestamp() - (:max_age_seconds * INTERVAL '1 second')
            OR created_at < clock_timestamp() - (:max_lifetime_seconds * INTERVAL '1 second'))
    RETURNING id
"""
# With the consent gate on, the same statement with ONE branch more: a purchase that waited for the card step's terms (no page)
# and has no such consent ends as `card_consent_expired`. Only then does the sweep read agent_purchase_consents, and a
# fault there never stops it (services/payment_orchestration/a2a_expiry). Off: the text above, unchanged. A test holds the two together.
_EXPIRE_WITH_CONSENT_SQL = """
    UPDATE a2a_rail_purchases
       SET state = 'expired',
           last_error_code = CASE WHEN buyer_action_expires_at IS NOT NULL
                AND buyer_action_expires_at < clock_timestamp() AND last_error_code = 'shipping_address_required'
                THEN 'shipping_address_expired'
                WHEN buyer_action_expires_at IS NOT NULL AND buyer_action_expires_at < clock_timestamp()
                AND state = 'needs_payment_method' AND buyer_action_kind IS NULL AND buyer_action_url IS NULL
                AND NOT EXISTS (SELECT 1 FROM agent_purchase_consents c
                                 WHERE c.rail = 'a2a' AND c.rail_purchase_id = a2a_rail_purchases.id
                                   AND c.step = 'card_binding' AND c.approval_epoch = 0)
                THEN 'card_consent_expired'
                WHEN buyer_action_expires_at IS NOT NULL AND buyer_action_expires_at < clock_timestamp()
                AND state = 'needs_payment_method' AND buyer_action_kind = 'card_binding' THEN 'card_page_expired'
                WHEN buyer_action_expires_at IS NOT NULL
                AND buyer_action_expires_at < clock_timestamp() THEN 'buyer_action_expired' ELSE 'stale' END,
           buyer_action_kind = NULL, buyer_action_url = NULL, buyer_action_expires_at = NULL,
           buyer_email = NULL, shipping_address = NULL,
           claimed_by = NULL, claimed_at = NULL,
           terminal_at = clock_timestamp(), state_entered_at = clock_timestamp(),
           updated_at = clock_timestamp()
     WHERE id IN (
            SELECT id FROM a2a_rail_purchases
             WHERE state IN ('opened', 'needs_payment_method', 'quoting', 'awaiting_authorization')
               AND pending_write IS NULL
               AND (last_error_code IS NULL OR last_error_code NOT LIKE '%money_result_seen%')
               AND ((buyer_action_expires_at IS NOT NULL AND buyer_action_expires_at < clock_timestamp())
                    OR state_entered_at < clock_timestamp() - (:max_age_seconds * INTERVAL '1 second')
                    OR created_at < clock_timestamp() - (:max_lifetime_seconds * INTERVAL '1 second'))
             ORDER BY state_entered_at
             LIMIT :limit
           )
       AND state IN ('opened', 'needs_payment_method', 'quoting', 'awaiting_authorization')
       AND pending_write IS NULL
       AND (last_error_code IS NULL OR last_error_code NOT LIKE '%money_result_seen%')
       AND ((buyer_action_expires_at IS NOT NULL AND buyer_action_expires_at < clock_timestamp())
            OR state_entered_at < clock_timestamp() - (:max_age_seconds * INTERVAL '1 second')
            OR created_at < clock_timestamp() - (:max_lifetime_seconds * INTERVAL '1 second'))
    RETURNING id
"""
_EXPIRE_SQL_SQLITE = """
    UPDATE a2a_rail_purchases
       SET state = 'expired',
           last_error_code = CASE WHEN buyer_action_expires_at IS NOT NULL
                AND buyer_action_expires_at < CURRENT_TIMESTAMP AND last_error_code = 'shipping_address_required'
                THEN 'shipping_address_expired'
                WHEN buyer_action_expires_at IS NOT NULL AND buyer_action_expires_at < CURRENT_TIMESTAMP
                AND state = 'needs_payment_method' AND buyer_action_kind = 'card_binding' THEN 'card_page_expired'
                WHEN buyer_action_expires_at IS NOT NULL
                AND buyer_action_expires_at < CURRENT_TIMESTAMP THEN 'buyer_action_expired' ELSE 'stale' END,
           buyer_action_kind = NULL, buyer_action_url = NULL, buyer_action_expires_at = NULL,
           buyer_email = NULL, shipping_address = NULL,
           claimed_by = NULL, claimed_at = NULL,
           terminal_at = CURRENT_TIMESTAMP, state_entered_at = CURRENT_TIMESTAMP,
           updated_at = CURRENT_TIMESTAMP
     WHERE id IN (
            SELECT id FROM a2a_rail_purchases
             WHERE state IN ('opened', 'needs_payment_method', 'quoting', 'awaiting_authorization')
               AND pending_write IS NULL
               AND (last_error_code IS NULL OR last_error_code NOT LIKE '%money_result_seen%')
               AND ((buyer_action_expires_at IS NOT NULL AND buyer_action_expires_at < CURRENT_TIMESTAMP)
                    OR state_entered_at < datetime('now', '-' || :max_age_seconds || ' seconds')
                    OR created_at < datetime('now', '-' || :max_lifetime_seconds || ' seconds'))
             ORDER BY state_entered_at
             LIMIT :limit
           )
       AND state IN ('opened', 'needs_payment_method', 'quoting', 'awaiting_authorization')
       AND pending_write IS NULL
       AND (last_error_code IS NULL OR last_error_code NOT LIKE '%money_result_seen%')
       AND ((buyer_action_expires_at IS NOT NULL AND buyer_action_expires_at < CURRENT_TIMESTAMP)
            OR state_entered_at < datetime('now', '-' || :max_age_seconds || ' seconds')
            OR created_at < datetime('now', '-' || :max_lifetime_seconds || ' seconds'))
    RETURNING id
"""
_EXPIRE_WITH_CONSENT_SQL_SQLITE = """
    UPDATE a2a_rail_purchases
       SET state = 'expired',
           last_error_code = CASE WHEN buyer_action_expires_at IS NOT NULL
                AND buyer_action_expires_at < CURRENT_TIMESTAMP AND last_error_code = 'shipping_address_required'
                THEN 'shipping_address_expired'
                WHEN buyer_action_expires_at IS NOT NULL AND buyer_action_expires_at < CURRENT_TIMESTAMP
                AND state = 'needs_payment_method' AND buyer_action_kind IS NULL AND buyer_action_url IS NULL
                AND NOT EXISTS (SELECT 1 FROM agent_purchase_consents c
                                 WHERE c.rail = 'a2a' AND c.rail_purchase_id = a2a_rail_purchases.id
                                   AND c.step = 'card_binding' AND c.approval_epoch = 0)
                THEN 'card_consent_expired'
                WHEN buyer_action_expires_at IS NOT NULL AND buyer_action_expires_at < CURRENT_TIMESTAMP
                AND state = 'needs_payment_method' AND buyer_action_kind = 'card_binding' THEN 'card_page_expired'
                WHEN buyer_action_expires_at IS NOT NULL
                AND buyer_action_expires_at < CURRENT_TIMESTAMP THEN 'buyer_action_expired' ELSE 'stale' END,
           buyer_action_kind = NULL, buyer_action_url = NULL, buyer_action_expires_at = NULL,
           buyer_email = NULL, shipping_address = NULL,
           claimed_by = NULL, claimed_at = NULL,
           terminal_at = CURRENT_TIMESTAMP, state_entered_at = CURRENT_TIMESTAMP,
           updated_at = CURRENT_TIMESTAMP
     WHERE id IN (
            SELECT id FROM a2a_rail_purchases
             WHERE state IN ('opened', 'needs_payment_method', 'quoting', 'awaiting_authorization')
               AND pending_write IS NULL
               AND (last_error_code IS NULL OR last_error_code NOT LIKE '%money_result_seen%')
               AND ((buyer_action_expires_at IS NOT NULL AND buyer_action_expires_at < CURRENT_TIMESTAMP)
                    OR state_entered_at < datetime('now', '-' || :max_age_seconds || ' seconds')
                    OR created_at < datetime('now', '-' || :max_lifetime_seconds || ' seconds'))
             ORDER BY state_entered_at
             LIMIT :limit
           )
       AND state IN ('opened', 'needs_payment_method', 'quoting', 'awaiting_authorization')
       AND pending_write IS NULL
       AND (last_error_code IS NULL OR last_error_code NOT LIKE '%money_result_seen%')
       AND ((buyer_action_expires_at IS NOT NULL AND buyer_action_expires_at < CURRENT_TIMESTAMP)
            OR state_entered_at < datetime('now', '-' || :max_age_seconds || ' seconds')
            OR created_at < datetime('now', '-' || :max_lifetime_seconds || ' seconds'))
    RETURNING id
"""
#: Read from the OUTER predicate (the race guard); a test holds the inner list equal to it.
EXPIRE_SOURCE_STATES = _states_in(_EXPIRE_SQL, "AND state IN (")
EXPIRE_CANDIDATE_STATES = _states_in(_EXPIRE_SQL, "WHERE state IN (")
MAX_AGE_SECONDS_DEFAULT = 86400
#: An absolute ceiling for a purchase that never reached `paying`, measured from creation: the
#: re-quote edge resets `state_entered_at`, so without it a re-quoting row would never expire. Below
#: the contact retention, so a pre-pay row ends before its address is purged.
MAX_LIFETIME_SECONDS_DEFAULT = 2 * 86400


async def expire_overdue_purchases(
    *,
    max_age_seconds: int = MAX_AGE_SECONDS_DEFAULT,
    max_lifetime_seconds: int = MAX_LIFETIME_SECONDS_DEFAULT,
    limit: int = 100,
    with_consents: bool = False,
) -> int:
    """`with_consents`: the statement that also reads the consents; only services/payment_orchestration/a2a_expiry asks for it,
    in a savepoint. Without it, the plain one."""
    values = {
        "max_age_seconds": _limit(max_age_seconds, 7 * 86400),
        "max_lifetime_seconds": _limit(max_lifetime_seconds, 7 * 86400),
        "limit": _limit(limit, 1000),
    }
    if with_consents:
        if IS_POSTGRES:
            rows = await database.fetch_all(_EXPIRE_WITH_CONSENT_SQL, values)
        else:
            rows = await database.fetch_all(_EXPIRE_WITH_CONSENT_SQL_SQLITE, values)
        return len(rows)
    if IS_POSTGRES:
        rows = await database.fetch_all(_EXPIRE_SQL, values)
    else:
        rows = await database.fetch_all(_EXPIRE_SQL_SQLITE, values)
    return len(rows)


# ── contact retention ────────────────────────────────────────────────────────────────────────
#
# The buyer's email and address are needed only until the rail has the cart. Terminal writes NULL
# them, and the expiry sweep ends every pre-pay row within MAX_LIFETIME_SECONDS_DEFAULT; this purge is
# the BACKSTOP for what neither reaches (a long `paying`, a row parked on a money result, which the sweep
# never ends), in any state, without moving the state: such a row keeps its contact for up to
# CONTACT_RETENTION_SECONDS_DEFAULT (72 h). The purge runs inside the worker's tick AND, on its own
# clock with no dependency on the rail's dials, in jobs/a2a_rail_contact_purge (71 h, every 15 min, on by
# default, kill switch A2A_RAIL_CONTACT_PURGE_DISABLED): with the worker's dial off, that job still purges.
# Postgres skips rows another purge (the tick, the job, a run-now) has locked: two purges never wait on
# each other, and what one skips the other is already NULLing. A purged row cannot re-enter `quoting` (see the transition). Restated in the outer WHERE for the same reason as the sweeps above.
_PURGE_CONTACT_SQL = """
    UPDATE a2a_rail_purchases
       SET buyer_email = NULL, shipping_address = NULL, contact_purged_at = clock_timestamp(),
           updated_at = clock_timestamp()
     WHERE id IN (
            SELECT id FROM a2a_rail_purchases
             WHERE (buyer_email IS NOT NULL OR shipping_address IS NOT NULL)
               AND created_at < clock_timestamp() - (:max_age_seconds * INTERVAL '1 second')
             ORDER BY created_at
             LIMIT :limit
             FOR UPDATE SKIP LOCKED
           )
       AND (buyer_email IS NOT NULL OR shipping_address IS NOT NULL)
    RETURNING id
"""
_PURGE_CONTACT_SQL_SQLITE = """
    UPDATE a2a_rail_purchases
       SET buyer_email = NULL, shipping_address = NULL, contact_purged_at = CURRENT_TIMESTAMP,
           updated_at = CURRENT_TIMESTAMP
     WHERE id IN (
            SELECT id FROM a2a_rail_purchases
             WHERE (buyer_email IS NOT NULL OR shipping_address IS NOT NULL)
               AND created_at < datetime('now', '-' || :max_age_seconds || ' seconds')
             ORDER BY created_at
             LIMIT :limit
           )
       AND (buyer_email IS NOT NULL OR shipping_address IS NOT NULL)
    RETURNING id
"""
CONTACT_RETENTION_SECONDS_DEFAULT = 3 * 86400


async def purge_stale_contact(*, max_age_seconds: int = CONTACT_RETENTION_SECONDS_DEFAULT, limit: int = 200) -> int:
    """NULL the email and address of purchases opened more than `max_age_seconds` ago."""
    values = {"max_age_seconds": max(3600, _limit(max_age_seconds, 30 * 86400)), "limit": _limit(limit, 1000)}
    if IS_POSTGRES:
        rows = await database.fetch_all(_PURGE_CONTACT_SQL, values)
    else:
        rows = await database.fetch_all(_PURGE_CONTACT_SQL_SQLITE, values)
    return len(rows)


# ── the worker's heartbeat ───────────────────────────────────────────────────────────────────
#
# Stamped by jobs/a2a_rail_purchase_poll at the start of every tick that will step purchases (the job
# armed AND the rail client configured). Read by the create route: a purchase opened while nothing
# ticks never advances, never expires (the sweep runs in the tick) and never has its contact purged.
_RECORD_HEARTBEAT_SQL = """
    INSERT INTO a2a_rail_worker_heartbeat (id, ticked_at) VALUES (1, clock_timestamp())
    ON CONFLICT (id) DO UPDATE SET ticked_at = excluded.ticked_at
"""
_RECORD_HEARTBEAT_SQL_SQLITE = _RECORD_HEARTBEAT_SQL.replace("clock_timestamp()", "CURRENT_TIMESTAMP")
_WORKER_ALIVE_SQL = """
    SELECT 1 AS alive FROM a2a_rail_worker_heartbeat
     WHERE id = 1 AND ticked_at > clock_timestamp() - (:max_age_seconds * INTERVAL '1 second')
"""
_WORKER_ALIVE_SQL_SQLITE = """
    SELECT 1 AS alive FROM a2a_rail_worker_heartbeat
     WHERE id = 1 AND ticked_at > datetime('now', '-' || :max_age_seconds || ' seconds')
"""
#: How old the last tick may be for the worker to count as running. Above the job's longest interval
#: (A2A_RAIL_POLL_INTERVAL_SECONDS is clamped to 600) plus a tick's run deadline (300 s).
WORKER_HEARTBEAT_MAX_AGE_SECONDS = 900


async def record_worker_heartbeat() -> None:
    if IS_POSTGRES:
        await database.execute(_RECORD_HEARTBEAT_SQL)
    else:
        await database.execute(_RECORD_HEARTBEAT_SQL_SQLITE)


async def worker_is_alive(*, max_age_seconds: int = WORKER_HEARTBEAT_MAX_AGE_SECONDS) -> bool:
    """True when an armed worker tick started within `max_age_seconds`. Raises on a database error:
    the caller decides (the create route treats it as not alive)."""
    values = {"max_age_seconds": _limit(max_age_seconds, 7 * 86400)}
    if IS_POSTGRES:
        row = await database.fetch_one(_WORKER_ALIVE_SQL, values)
    else:
        row = await database.fetch_one(_WORKER_ALIVE_SQL_SQLITE, values)
    return row is not None


# ── the contact purge's heartbeat ──────────────────────────────────────────────────────────────
#
# Stamped by jobs/a2a_rail_contact_purge after every enabled run whose purge finished (a failed or
# killed run stamps nothing). Read by the create route beside the worker's heartbeat: no fresh stamp,
# no new A2A purchase, because nothing would delete its buyer's contact on time.
_RECORD_CONTACT_PURGE_HEARTBEAT_SQL = """
    INSERT INTO a2a_rail_contact_purge_heartbeat (id, ran_at) VALUES (1, clock_timestamp())
    ON CONFLICT (id) DO UPDATE SET ran_at = excluded.ran_at
"""
_RECORD_CONTACT_PURGE_HEARTBEAT_SQL_SQLITE = _RECORD_CONTACT_PURGE_HEARTBEAT_SQL.replace(
    "clock_timestamp()", "CURRENT_TIMESTAMP")
_CONTACT_PURGE_ALIVE_SQL = """
    SELECT 1 AS alive FROM a2a_rail_contact_purge_heartbeat
     WHERE id = 1 AND ran_at > clock_timestamp() - (:max_age_seconds * INTERVAL '1 second')
"""
_CONTACT_PURGE_ALIVE_SQL_SQLITE = """
    SELECT 1 AS alive FROM a2a_rail_contact_purge_heartbeat
     WHERE id = 1 AND ran_at > datetime('now', '-' || :max_age_seconds || ' seconds')
"""
#: How old the purge's last finished run may be for it to count as running. Two missed runs put three
#: 15-minute slots (2700 s) between stamps, and a run may start late (misfire grace) and take up to its
#: 120 s deadline: 3000 s keeps a healthy-but-late purge from closing A2A creates. Stalled or switched
#: off for longer and they close; the 71 h threshold leaves the hour before 72 h for what is open.
CONTACT_PURGE_HEARTBEAT_MAX_AGE_SECONDS = 3000


async def record_contact_purge_heartbeat() -> None:
    if IS_POSTGRES:
        await database.execute(_RECORD_CONTACT_PURGE_HEARTBEAT_SQL)
    else:
        await database.execute(_RECORD_CONTACT_PURGE_HEARTBEAT_SQL_SQLITE)


async def contact_purge_is_alive(*, max_age_seconds: int = CONTACT_PURGE_HEARTBEAT_MAX_AGE_SECONDS) -> bool:
    """True when an enabled contact purge run finished within `max_age_seconds`. Raises on a database
    error: the caller decides (the create route treats it as not alive)."""
    values = {"max_age_seconds": _limit(max_age_seconds, 7 * 86400)}
    if IS_POSTGRES:
        row = await database.fetch_one(_CONTACT_PURGE_ALIVE_SQL, values)
    else:
        row = await database.fetch_one(_CONTACT_PURGE_ALIVE_SQL_SQLITE, values)
    return row is not None


# ── a challenge while paying ─────────────────────────────────────────────────────────────────
#
# The merchant may challenge the payment (3DS) while the rail's agent is placing the order. The buyer
# must open a page, but the purchase stays in `paying`: money may be moving, so it must not go back
# to a state the sweep can expire. Fenced on the claim and on `paying`.
_SET_CHALLENGE_SQL = """
    UPDATE a2a_rail_purchases
       SET buyer_action_kind = CASE WHEN CAST(:url AS TEXT) IS NULL THEN NULL ELSE 'authenticate' END,
           buyer_action_url = CAST(:url AS TEXT),
           buyer_action_expires_at = CAST(:expires_at AS TIMESTAMPTZ),
           updated_at = clock_timestamp()
     WHERE id = :id AND claimed_by = :holder AND state = 'paying'
    RETURNING *
"""
_SET_CHALLENGE_SQL_SQLITE = """
    UPDATE a2a_rail_purchases
       SET buyer_action_kind = CASE WHEN CAST(:url AS TEXT) IS NULL THEN NULL ELSE 'authenticate' END,
           buyer_action_url = CAST(:url AS TEXT),
           buyer_action_expires_at = :expires_at,
           updated_at = CURRENT_TIMESTAMP
     WHERE id = :id AND claimed_by = :holder AND state = 'paying'
    RETURNING *
"""


async def set_payment_challenge(
    purchase_id: str, worker_id: str, *, url: Optional[str], expires_at: Any = None
) -> Optional[Dict[str, Any]]:
    """Show the buyer the merchant's challenge page (`url`), or clear it (`url=None`). None when the
    worker does not hold the row or it is not `paying`."""
    if url is not None and isinstance(expires_at, datetime):
        aware = expires_at if expires_at.tzinfo else expires_at.replace(tzinfo=timezone.utc)
        if aware <= datetime.now(timezone.utc):
            raise ValueError("expires_at must be in the future")
    bound = _bind_dt(expires_at) if url is not None else None
    values = {
        "id": purchase_id,
        "holder": _require(_WORKER_RE, worker_id, "worker_id"),
        "url": _require_https_url(url, "url", required=False),
        "expires_at": bound,
    }
    if IS_POSTGRES:
        return _purchase(await database.fetch_one(_SET_CHALLENGE_SQL, values))
    return _purchase(await database.fetch_one(_SET_CHALLENGE_SQL_SQLITE, values))


# ── a voided token ───────────────────────────────────────────────────────────────────────────
_FORGET_TOKEN_SQL = """
    UPDATE a2a_rail_purchases
       SET payment_token_id = NULL, updated_at = clock_timestamp()
     WHERE id = :id AND claimed_by = :holder AND payment_token_id = :payment_token_id
       AND state IN ('quoting', 'awaiting_authorization')
       AND pending_write IS NULL
    RETURNING *
"""
_FORGET_TOKEN_SQL_SQLITE = _FORGET_TOKEN_SQL.replace("clock_timestamp()", "CURRENT_TIMESTAMP")


async def forget_voided_token(purchase_id: str, worker_id: str, payment_token_id: str) -> Optional[Dict[str, Any]]:
    """Drop the token id AFTER the worker has voided that token on the rail (and seen the answer), so
    a re-quote may proceed. Names the token it forgets; None when it does not match, the worker does
    not hold the row, a write is pending, or the purchase is past authorization."""
    values = {
        "id": purchase_id,
        "holder": _require(_WORKER_RE, worker_id, "worker_id"),
        "payment_token_id": _rail_ref(_require(_RAIL_REF_RE, payment_token_id, "payment_token_id"), "payment_token_id"),
    }
    if IS_POSTGRES:
        return _purchase(await database.fetch_one(_FORGET_TOKEN_SQL, values))
    return _purchase(await database.fetch_one(_FORGET_TOKEN_SQL_SQLITE, values))


# ── tokens left on ended purchases ───────────────────────────────────────────────────────────
#
# A purchase that ended without paying (failed, refused, expired) and still names a token: that token is
# live on the rail until it is voided or lapses. A completed purchase's token paid: not an orphan. Nor is that of a
# purchase a human ended as refunded (`operator_confirmed_refunded`): it paid too, and the refund goes back through it.
#: Only purchases that ended within ORPHAN_MAX_AGE_SECONDS: a token outlives its purchase by at most the
#: rail's own token lifetime (an unbounded authorisation is 30 days), so an older one has lapsed and is
#: neither voided nor counted (the hourly warning does not fire for ever).
_LIST_ORPHAN_TOKENS_SQL = """
    SELECT id, state, member_id, payment_token_id, terminal_at FROM a2a_rail_purchases
     WHERE state IN ('failed', 'refused', 'expired')
       AND payment_token_id IS NOT NULL
       AND COALESCE(last_error_code, '') <> 'operator_confirmed_refunded'
       AND terminal_at > clock_timestamp() - (:max_age_seconds * INTERVAL '1 second')
       AND NOT (COALESCE(last_error_code, '') IN ('operator_confirmed_declined', 'checkout_payment_declined')
                AND terminal_at > clock_timestamp() - (:declined_hold_seconds * INTERVAL '1 second'))
     ORDER BY terminal_at, id
     LIMIT :limit
"""
_LIST_ORPHAN_TOKENS_SQL_SQLITE = """
    SELECT id, state, member_id, payment_token_id, terminal_at FROM a2a_rail_purchases
     WHERE state IN ('failed', 'refused', 'expired')
       AND payment_token_id IS NOT NULL
       AND COALESCE(last_error_code, '') <> 'operator_confirmed_refunded'
       AND terminal_at > datetime('now', '-' || :max_age_seconds || ' seconds')
       AND NOT (COALESCE(last_error_code, '') IN ('operator_confirmed_declined', 'checkout_payment_declined')
                AND terminal_at > datetime('now', '-' || :declined_hold_seconds || ' seconds'))
     ORDER BY terminal_at, id
     LIMIT :limit
"""
_COUNT_ORPHAN_TOKENS_SQL = """
    SELECT COUNT(*) AS n FROM a2a_rail_purchases
     WHERE state IN ('failed', 'refused', 'expired')
       AND payment_token_id IS NOT NULL
       AND COALESCE(last_error_code, '') <> 'operator_confirmed_refunded'
       AND terminal_at > clock_timestamp() - (:max_age_seconds * INTERVAL '1 second')
"""
_COUNT_ORPHAN_TOKENS_SQL_SQLITE = """
    SELECT COUNT(*) AS n FROM a2a_rail_purchases
     WHERE state IN ('failed', 'refused', 'expired')
       AND payment_token_id IS NOT NULL
       AND COALESCE(last_error_code, '') <> 'operator_confirmed_refunded'
       AND terminal_at > datetime('now', '-' || :max_age_seconds || ' seconds')
"""
ORPHAN_MAX_AGE_SECONDS = 31 * 86400
#: A purchase that ended on a decline (a human's `operator_confirmed_declined`, or the worker's `checkout_payment_declined`)
#: keeps its token OFF the orphan list (so never voided or forgotten) for this long after it ended: a late authorisation or a
#: dispute can still be matched to a live token record first. The count below still counts it.
ORPHAN_DECLINED_HOLD_SECONDS = 72 * 3600
#: Fenced on the token it names and on the row having ended: a voided token is forgotten only where it
#: was an orphan. `last_error_code` is left alone (it is what the agent was told about the purchase).
_FORGET_ORPHAN_TOKEN_SQL = """
    UPDATE a2a_rail_purchases
       SET payment_token_id = NULL, updated_at = clock_timestamp()
     WHERE id = :id AND payment_token_id = :payment_token_id
       AND state IN ('failed', 'refused', 'expired')
    RETURNING id
"""
_FORGET_ORPHAN_TOKEN_SQL_SQLITE = _FORGET_ORPHAN_TOKEN_SQL.replace("clock_timestamp()", "CURRENT_TIMESTAMP")
ORPHAN_TOKEN_STATES = _states_in(_LIST_ORPHAN_TOKENS_SQL, "WHERE state IN (")


async def list_orphan_tokens(*, limit: int = 10) -> List[Dict[str, Any]]:
    """Ended purchases that still name a token, oldest end first. Worker-only (carries the member id)."""
    values = {"limit": _limit(limit, 500), "max_age_seconds": ORPHAN_MAX_AGE_SECONDS,
              "declined_hold_seconds": ORPHAN_DECLINED_HOLD_SECONDS}
    if IS_POSTGRES:
        rows = await database.fetch_all(_LIST_ORPHAN_TOKENS_SQL, values)
    else:
        rows = await database.fetch_all(_LIST_ORPHAN_TOKENS_SQL_SQLITE, values)
    return [_purchase(row) for row in rows]


async def count_orphan_tokens() -> int:
    values = {"max_age_seconds": ORPHAN_MAX_AGE_SECONDS}
    if IS_POSTGRES:
        row = await database.fetch_one(_COUNT_ORPHAN_TOKENS_SQL, values)
    else:
        row = await database.fetch_one(_COUNT_ORPHAN_TOKENS_SQL_SQLITE, values)
    return int(row["n"]) if row else 0


async def forget_orphan_token(purchase_id: str, payment_token_id: str) -> Optional[Dict[str, Any]]:
    """Drop the token id of an ENDED purchase after its token was voided on the rail. None when the row
    has not ended, names another token, or does not exist."""
    values = {"id": purchase_id, "payment_token_id": _require(_RAIL_REF_RE, payment_token_id, "payment_token_id")}
    if IS_POSTGRES:
        return _purchase(await database.fetch_one(_FORGET_ORPHAN_TOKEN_SQL, values))
    return _purchase(await database.fetch_one(_FORGET_ORPHAN_TOKEN_SQL_SQLITE, values))


# ── a human's close of a provider-confirmed decline (append-only audit; migration 296) ─────────
#
# ONE caller: services/payment_orchestration/a2a_rail_decline_close.py (jobs/a2a_rail_operator.py
# `close-declined`). It ends ONE `paying` row held as `checkout_payment_reached_declined` (or, with a bound
# lookup that agrees, the legacy `checkout_payment_reached_unconfirmed`) as `failed` /
# `operator_confirmed_declined`, and records why in `a2a_rail_manual_resolution_audit`, in ONE statement on Postgres.
# The audit row is append-only in the database (a trigger refuses UPDATE, DELETE and TRUNCATE). It holds no
# statement text, no card data, no contact, no token id: an opaque reference, hashes, the operator handle,
# times and the two attestations.
MANUAL_RESOLUTION_AUDIT_TABLE = "a2a_rail_manual_resolution_audit"
MANUAL_RESOLUTION_AUDIT_TRIGGER = "a2a_rail_manual_resolution_audit_immutable"
MANUAL_RESOLUTION_AUDIT_FUNCTION = "prevent_a2a_rail_manual_resolution_audit_mutation"
#: pg_trigger.tgtype event bits (TRIGGER_TYPE_DELETE 8 | UPDATE 16 | TRUNCATE 32): migration 296's trigger
#: fires on all three, and the gate requires all three.
_AUDIT_TRIGGER_EVENT_BITS = 8 | 16 | 32
# NO STARTUP HEAL, ON PURPOSE. Production does not run db/migrations/ at boot, and migration 296 is applied
# there once, as a gated one-off after its PR has merged: nothing in this module or db/schema_guard creates
# the table, its function or its trigger, so a deploy never builds them ahead of that run. Until it has run,
# `manual_resolution_audit_ready` answers False and the close refuses (`manual_resolution_audit_not_ready`).
# tests/test_a2a_rail_decline_close.py pins that no startup path creates any of the three.


async def manual_resolution_audit_ready() -> bool:
    """The audit table exists AND carries its append-only trigger(s) (migration 296 on Postgres; the test
    arm's own builder on SQLite). The close refuses otherwise.

    On Postgres the trigger must also FIRE in an ordinary session: `tgenabled` 'O' (origin, the default) or
    'A' (always). 'D' (ALTER TABLE ... DISABLE TRIGGER) and 'R' (replica-only) leave the audit row writable by
    UPDATE/DELETE/TRUNCATE, so they read as not ready. It must also be migration 296's guard, not only its name:
    it runs the append-only function and fires on UPDATE, DELETE and TRUNCATE. SQLite has no disabled
    trigger: present = enforced."""
    return await _append_only_ready(MANUAL_RESOLUTION_AUDIT_TABLE, MANUAL_RESOLUTION_AUDIT_TABLE,
                                    MANUAL_RESOLUTION_AUDIT_TRIGGER, MANUAL_RESOLUTION_AUDIT_FUNCTION)


async def _append_only_ready(table: str, regclass: str, trigger: str, function: str) -> bool:
    """`table` exists AND carries its append-only trigger, enabled, running `function` on UPDATE, DELETE and TRUNCATE
    (Postgres; `regclass` is the name to_regclass reads). SQLite: the table and its two triggers (`_no_update`,
    `_no_delete`) exist."""
    if IS_POSTGRES:
        row = await database.fetch_one(
            "SELECT to_regclass(:t) IS NOT NULL AS has_table, EXISTS (SELECT 1 FROM pg_trigger t "
            "JOIN pg_proc p ON p.oid = t.tgfoid "
            "WHERE t.tgrelid = to_regclass(:t) AND t.tgname = :g AND NOT t.tgisinternal "
            "AND t.tgenabled IN ('O', 'A') AND p.proname = :f "
            "AND (CAST(t.tgtype AS INTEGER) & :events) = :events) AS has_trigger",
            {"t": regclass, "g": trigger, "f": function, "events": _AUDIT_TRIGGER_EVENT_BITS})
        return bool(row and row["has_table"] and row["has_trigger"])
    names = {r["name"] for r in await database.fetch_all(
        "SELECT name FROM sqlite_master WHERE (type = 'table' AND name = :t) OR (type = 'trigger' AND tbl_name = :t)",
        {"t": table})}
    return {table, f"{trigger}_no_update", f"{trigger}_no_delete"} <= names


_AUDIT_INSERT_COLUMNS = (
    "purchase_id", "from_state", "from_code", "from_state_entered_at", "resolved_state", "resolution_code",
    "provider_status", "operator_ref", "evidence_source", "evidence_reference", "evidence_file_sha256",
    "evidence_observed_at", "provider_reference_kind", "provider_reference", "attests_no_authorization",
    "attests_no_merchant_order", "lookup_ran", "lookup_agreed", "provider_origin", "evidence_sha256",
)

#: The candidate, by id (no lock). The decision (a2a_rail_decline_close.decide) runs on what this returns; the
#: write then fences on the SAME stored values (`_raw_fence`), so a row that moved in between is not touched.
_GET_DECLINE_CANDIDATE_SQL = """
    SELECT id, state, last_error_code, state_entered_at, payment_token_id, checkout_task_id, order_id,
           pending_write, claimed_by, terminal_at
      FROM a2a_rail_purchases WHERE id = :id
"""
#: The fenced terminal write. NO `claimed_by` fence: a held payment-reached row is claimed and released every
#: POLL_PARKED by the worker, which only ever releases it (its release is fenced `claimed_by = :worker_id`, so
#: it writes nothing once this NULLs the claim). Fenced on what only a real transition changes.
_CLOSE_DECLINED_SET_AND_FENCE = """
       SET state = 'failed',
           last_error_code = 'operator_confirmed_declined',
           pending_write = NULL,
           pending_write_at = NULL,
           buyer_action_kind = NULL,
           buyer_action_url = NULL,
           buyer_action_expires_at = NULL,
           buyer_email = NULL,
           shipping_address = NULL,
           claimed_by = NULL,
           claimed_at = NULL,
           terminal_at = clock_timestamp(),
           state_entered_at = clock_timestamp(),
           updated_at = clock_timestamp()
     WHERE id = :id
       AND state = 'paying'
       AND last_error_code = :expected_code
       AND state_entered_at = CAST(:fence_state_entered_at AS TIMESTAMPTZ)
       AND payment_token_id = :fence_payment_token_id
       AND checkout_task_id = :fence_checkout_task_id
       AND order_id IS NOT DISTINCT FROM CAST(:fence_order_id AS VARCHAR)
       AND pending_write IS NOT DISTINCT FROM CAST(:fence_pending_write AS VARCHAR)
       AND state_entered_at < clock_timestamp() - (:min_age_seconds * INTERVAL '1 second')
"""
_AUDIT_CASTS = {
    "from_state_entered_at": "TIMESTAMPTZ", "evidence_observed_at": "TIMESTAMPTZ",
    "attests_no_authorization": "BOOLEAN", "attests_no_merchant_order": "BOOLEAN",
    "lookup_ran": "BOOLEAN", "lookup_agreed": "BOOLEAN",
}
#: Postgres: ONE statement, so the transition and its audit row land together or not at all (a moved row
#: returns nothing from `moved`, and the INSERT then inserts nothing).
_CLOSE_DECLINED_SQL = (
    "WITH moved AS (UPDATE a2a_rail_purchases" + _CLOSE_DECLINED_SET_AND_FENCE + " RETURNING id) "
    f"INSERT INTO {MANUAL_RESOLUTION_AUDIT_TABLE} ({', '.join(_AUDIT_INSERT_COLUMNS)}) SELECT moved.id, "
    + ", ".join(f"CAST(:a_{c} AS {_AUDIT_CASTS.get(c, 'VARCHAR')})" for c in _AUDIT_INSERT_COLUMNS[1:])
    + " FROM moved RETURNING purchase_id"
)
#: SQLite (the test arm only; production is Postgres) has no data-modifying CTE: the fenced UPDATE, then the
#: INSERT, in sequence.
_CLOSE_DECLINED_UPDATE_SQL_SQLITE = (
    ("UPDATE a2a_rail_purchases" + _CLOSE_DECLINED_SET_AND_FENCE + " RETURNING id")
    .replace("clock_timestamp() - (:min_age_seconds * INTERVAL '1 second')",
             "datetime('now', '-' || :min_age_seconds || ' seconds')")
    .replace("clock_timestamp()", "CURRENT_TIMESTAMP")
    .replace("CAST(:fence_state_entered_at AS TIMESTAMPTZ)", ":fence_state_entered_at")
    .replace("CAST(:fence_order_id AS VARCHAR)", ":fence_order_id")
    .replace("CAST(:fence_pending_write AS VARCHAR)", ":fence_pending_write")
    .replace("IS NOT DISTINCT FROM", "IS")
)
_INSERT_MANUAL_RESOLUTION_AUDIT_SQL_SQLITE = (
    f"INSERT INTO {MANUAL_RESOLUTION_AUDIT_TABLE} ({', '.join(_AUDIT_INSERT_COLUMNS)}) "
    f"VALUES ({', '.join(':a_' + c for c in _AUDIT_INSERT_COLUMNS)})"
)
_GET_MANUAL_RESOLUTION_SQL = f"SELECT * FROM {MANUAL_RESOLUTION_AUDIT_TABLE} WHERE purchase_id = :id"


async def get_manual_resolution(purchase_id: str) -> Optional[Dict[str, Any]]:
    if not _ID_RE.match(str(purchase_id or "")):
        return None
    row = await database.fetch_one(_GET_MANUAL_RESOLUTION_SQL, {"id": purchase_id})
    return dict(row) if row is not None else None


async def get_decline_candidate(purchase_id: str) -> Optional[Dict[str, Any]]:
    """The close's read of ONE row by id. Decoded columns for the decision, plus `_raw_fence`: the STORED
    values the write fences on (exact on both dialects). Carries the token id and the task id for the
    CALLER'S comparisons only; the caller never prints either."""
    if not _ID_RE.match(str(purchase_id or "")):
        return None
    row = await database.fetch_one(_GET_DECLINE_CANDIDATE_SQL, {"id": purchase_id})
    if row is None:
        return None
    raw = dict(row)
    out = _purchase(dict(raw))
    out["_raw_fence"] = {k: raw[k] for k in ("state_entered_at", "payment_token_id", "checkout_task_id",
                                             "order_id", "pending_write")}
    return out


async def close_declined(purchase_id: str, *, expected_code: str, fence: Mapping[str, Any],
                         audit: Mapping[str, Any], min_age_seconds: int) -> bool:
    """End ONE held row as `failed` / `operator_confirmed_declined` and record `audit`, fenced on `fence`
    (get_decline_candidate's `_raw_fence`). True when written; False when the row moved (nothing written).
    One caller: a2a_rail_decline_close.close, after its decision."""
    if isinstance(min_age_seconds, bool) or not isinstance(min_age_seconds, int) or min_age_seconds < 1800:
        raise ValueError("min_age_seconds must be at least 1800")
    values: Dict[str, Any] = {
        "id": _require(_ID_RE, purchase_id, "purchase_id"),
        "expected_code": _require(_CODE_RE, expected_code, "expected_code"),
        "min_age_seconds": min_age_seconds,
    }
    for key in ("state_entered_at", "payment_token_id", "checkout_task_id", "order_id", "pending_write"):
        values[f"fence_{key}"] = fence[key]
    if not values["fence_payment_token_id"] or not values["fence_checkout_task_id"]:
        raise ValueError("fence_incomplete")
    record = {c: audit[c] for c in _AUDIT_INSERT_COLUMNS}
    if record["purchase_id"] != values["id"]:
        raise ValueError("audit_purchase_mismatch")
    for column in ("from_state_entered_at", "evidence_observed_at"):
        record[column] = _bind_dt(record[column])
    if IS_POSTGRES:
        values.update({f"a_{c}": record[c] for c in _AUDIT_INSERT_COLUMNS[1:]})
        return await database.fetch_one(_CLOSE_DECLINED_SQL, values) is not None
    moved = await database.fetch_one(_CLOSE_DECLINED_UPDATE_SQL_SQLITE, values)
    if moved is None:
        return False
    await database.execute(_INSERT_MANUAL_RESOLUTION_AUDIT_SQL_SQLITE, {f"a_{c}": record[c] for c in _AUDIT_INSERT_COLUMNS})
    return True


# ── a human's close of a held consent wait ─────────────────────────────────────────────────────
#
# ONE caller: services/payment_orchestration/a2a_rail_held_wait_close.py (jobs/a2a_rail_operator.py `close-held-wait`). It ends
# ONE row the worker holds because its card request's answer was never recorded, as `failed`, on the provider's written word.
#: Set on none of the rows it may end: each means the purchase went further than one card request, or an answer was stored.
HELD_WAIT_MUST_BE_EMPTY = (
    "payment_method_id", "payment_token_id", "quote_id", "order_id", "quoted_total_minor", "final_total_minor",
    "merchant_order_id", "checkout_task_id", "buyer_action_kind", "buyer_action_url", "card_new_requested_at",
    "card_confirmed_at", "terminal_at",
)
_GET_HELD_WAIT_CANDIDATE_SQL = """
    SELECT id, member_id, state, last_error_code, state_entered_at, pending_write, pending_write_at,
           payment_method_id, payment_token_id, quote_id, order_id, quoted_total_minor, final_total_minor,
           merchant_order_id, checkout_task_id, buyer_action_kind, buyer_action_url, card_new_requested_at,
           card_confirmed_at, terminal_at
      FROM public.a2a_rail_purchases WHERE id = :id
"""
#: NO `claimed_by` fence, as for a confirmed decline: the worker claims and releases a held row every POLL_PARKED, and each of
#: its writes is fenced on the claim this clears. Everything that only a real step changes is in the WHERE.
_CLOSE_HELD_WAIT_SQL = """
    UPDATE public.a2a_rail_purchases
       SET state = 'failed',
           last_error_code = :code,
           pending_write = NULL,
           pending_write_at = NULL,
           buyer_action_expires_at = NULL,
           buyer_email = NULL,
           shipping_address = NULL,
           claimed_by = NULL,
           claimed_at = NULL,
           terminal_at = clock_timestamp(),
           state_entered_at = clock_timestamp(),
           updated_at = clock_timestamp()
     WHERE id = :id
       AND state = 'needs_payment_method'
       AND last_error_code = :expected_code
       AND state_entered_at = CAST(:fence_state_entered_at AS TIMESTAMPTZ)
       AND pending_write = :fence_pending_write
       AND pending_write = 'payment.method-add#submit'
       AND pending_write_at = CAST(:fence_pending_write_at AS TIMESTAMPTZ)
       AND pending_write_at < clock_timestamp() - (:min_age_seconds * INTERVAL '1 second')
       AND payment_method_id IS NULL AND payment_token_id IS NULL AND quote_id IS NULL AND order_id IS NULL
       AND quoted_total_minor IS NULL AND final_total_minor IS NULL AND merchant_order_id IS NULL
       AND checkout_task_id IS NULL AND buyer_action_kind IS NULL AND buyer_action_url IS NULL
       AND card_new_requested_at IS NULL AND card_confirmed_at IS NULL AND terminal_at IS NULL
    RETURNING id
"""
#: The same close for a held request for ANOTHER card page (a2a_rail_worker `_another_card_page`, or the Agent Pay page of a
#: buyer whose Mastercard was saved as a regular one). The row still shows the page and the card before it, and a buyer who
#: chose "new card" left a price and the provider's order lock on it. The row names no token: none was asked for, or one was
#: and it was voided on the rail before the row dropped it (`forget_voided_token`). So the price and the lock may be there, the
#: card is fenced on, and everything a token, a checkout or an order leaves must not be. The page goes with the close.
HELD_PAGE_MUST_BE_SET = ("payment_method_id", "buyer_action_kind", "buyer_action_url")
HELD_PAGE_MUST_BE_EMPTY = (
    "payment_token_id", "final_total_minor", "merchant_order_id", "checkout_task_id", "card_confirmed_at", "terminal_at",
)
_CLOSE_HELD_PAGE_SQL = """
    UPDATE public.a2a_rail_purchases
       SET state = 'failed',
           last_error_code = :code,
           pending_write = NULL,
           pending_write_at = NULL,
           buyer_action_kind = NULL,
           buyer_action_url = NULL,
           buyer_action_expires_at = NULL,
           buyer_email = NULL,
           shipping_address = NULL,
           claimed_by = NULL,
           claimed_at = NULL,
           terminal_at = clock_timestamp(),
           state_entered_at = clock_timestamp(),
           updated_at = clock_timestamp()
     WHERE id = :id
       AND state = 'needs_payment_method'
       AND last_error_code = :expected_code
       AND state_entered_at = CAST(:fence_state_entered_at AS TIMESTAMPTZ)
       AND pending_write = :fence_pending_write
       AND pending_write = 'payment.method-add#submit'
       AND pending_write_at = CAST(:fence_pending_write_at AS TIMESTAMPTZ)
       AND pending_write_at < clock_timestamp() - (:min_age_seconds * INTERVAL '1 second')
       AND payment_method_id = :fence_payment_method_id
       AND buyer_action_kind = 'card_binding' AND buyer_action_url IS NOT NULL
       AND (order_id IS NULL OR order_id NOT LIKE 'vic:%')
       AND payment_token_id IS NULL AND final_total_minor IS NULL AND merchant_order_id IS NULL
       AND checkout_task_id IS NULL AND card_confirmed_at IS NULL AND terminal_at IS NULL
    RETURNING id
"""
#: The close's record (migration 308, append-only, NO startup heal: until the gated one-off has applied it,
#: `held_wait_close_audit_ready` answers False and the close refuses). Its evidence file hash and reference are each
#: UNIQUE: one provider statement closes one wait.
HELD_WAIT_CLOSE_AUDIT_TABLE = "a2a_rail_held_wait_close_audit"
HELD_WAIT_CLOSE_AUDIT_TRIGGER = "a2a_rail_held_wait_close_audit_immutable"
HELD_WAIT_CLOSE_AUDIT_FUNCTION = "prevent_a2a_rail_held_wait_close_audit_mutation"
HELD_WAIT_CLOSE_AUDIT_COLUMNS = (
    "purchase_id", "from_state", "from_code", "from_state_entered_at", "from_pending_write", "from_pending_write_at",
    "resolved_state", "resolution_code", "provider_status", "operator_ref", "evidence_source", "evidence_reference",
    "evidence_file_sha256", "evidence_observed_at", "provider_reference_kind", "attests_no_authorization",
    "attests_no_charge", "attests_no_merchant_order", "provider_origin", "evidence_sha256",
)
_HELD_WAIT_AUDIT_CASTS = {
    "from_state_entered_at": "TIMESTAMPTZ", "from_pending_write_at": "TIMESTAMPTZ", "evidence_observed_at": "TIMESTAMPTZ",
    "attests_no_authorization": "BOOLEAN", "attests_no_charge": "BOOLEAN", "attests_no_merchant_order": "BOOLEAN",
}
#: The evidence columns whose UNIQUE refuses a second close on the same statement (both dialects name the column or
#: the constraint in the error).
_HELD_WAIT_EVIDENCE_UNIQUE = ("evidence_file_sha256", "evidence_reference", "uq_a2a_rail_held_wait_close_audit_evidence")
#: Postgres: ONE statement, so the transition and its record land together or not at all (a moved row returns nothing
#: from `moved`, and the INSERT then inserts nothing; a UNIQUE refusal undoes the UPDATE with it).
def _held_close_audited(update: str) -> str:
    return (
        "WITH moved AS (" + update.strip() + ") "
        f"INSERT INTO public.{HELD_WAIT_CLOSE_AUDIT_TABLE} ({', '.join(HELD_WAIT_CLOSE_AUDIT_COLUMNS)}) SELECT moved.id, "
        + ", ".join(f"CAST(:a_{c} AS {_HELD_WAIT_AUDIT_CASTS.get(c, 'VARCHAR')})" for c in HELD_WAIT_CLOSE_AUDIT_COLUMNS[1:])
        + " FROM moved RETURNING purchase_id"
    )


_CLOSE_HELD_WAIT_AUDITED_SQL = _held_close_audited(_CLOSE_HELD_WAIT_SQL)
_CLOSE_HELD_PAGE_AUDITED_SQL = _held_close_audited(_CLOSE_HELD_PAGE_SQL)
#: SQLite (the test arm only; production is Postgres) has no data-modifying CTE, and this module opens no transaction: the
#: record first, inserted only where the row still matches the write's own fence (so a refused record changes nothing), then
#: the fenced UPDATE.
_INSERT_HELD_WAIT_CLOSE_AUDIT_SQL_SQLITE = (
    f"INSERT INTO main.{HELD_WAIT_CLOSE_AUDIT_TABLE} ({', '.join(HELD_WAIT_CLOSE_AUDIT_COLUMNS)}) "
    f"VALUES ({', '.join(':a_' + c for c in HELD_WAIT_CLOSE_AUDIT_COLUMNS)})"
)
#: Every name qualified (public on Postgres, main on SQLite): a session's temporary table of the same name never takes a read
#: or a write.
_GET_HELD_WAIT_CLOSE_SQL = f"SELECT * FROM public.{HELD_WAIT_CLOSE_AUDIT_TABLE} WHERE purchase_id = :id"
_GET_HELD_WAIT_CLOSE_SQL_SQLITE = _GET_HELD_WAIT_CLOSE_SQL.replace("public.", "main.")
_GET_HELD_WAIT_CANDIDATE_SQL_SQLITE = _GET_HELD_WAIT_CANDIDATE_SQL.replace("public.", "main.")


def _held_close_sqlite(update: str) -> str:
    return (
        update
        .replace("clock_timestamp() - (:min_age_seconds * INTERVAL '1 second')", "datetime('now', '-' || :min_age_seconds || ' seconds')")
        .replace("clock_timestamp()", "CURRENT_TIMESTAMP")
        .replace("CAST(:fence_state_entered_at AS TIMESTAMPTZ)", ":fence_state_entered_at")
        .replace("CAST(:fence_pending_write_at AS TIMESTAMPTZ)", ":fence_pending_write_at")
        .replace("public.", "main.")
    )


def _held_close_record_sqlite(update: str) -> str:
    return (
        f"INSERT INTO main.{HELD_WAIT_CLOSE_AUDIT_TABLE} ({', '.join(HELD_WAIT_CLOSE_AUDIT_COLUMNS)}) "
        f"SELECT {', '.join(':a_' + c for c in HELD_WAIT_CLOSE_AUDIT_COLUMNS)} FROM main.a2a_rail_purchases "
        + update[update.index("WHERE id = :id"):update.index("RETURNING")]
        + "RETURNING purchase_id"
    )


_CLOSE_HELD_WAIT_SQL_SQLITE = _held_close_sqlite(_CLOSE_HELD_WAIT_SQL)
_INSERT_HELD_WAIT_CLOSE_AUDIT_FENCED_SQL_SQLITE = _held_close_record_sqlite(_CLOSE_HELD_WAIT_SQL_SQLITE)
_CLOSE_HELD_PAGE_SQL_SQLITE = _held_close_sqlite(_CLOSE_HELD_PAGE_SQL)
_INSERT_HELD_PAGE_CLOSE_AUDIT_FENCED_SQL_SQLITE = _held_close_record_sqlite(_CLOSE_HELD_PAGE_SQL_SQLITE)


async def get_held_wait_candidate(purchase_id: str) -> Optional[Dict[str, Any]]:
    """The close's read of ONE row by id, decoded for the decision, plus `_raw_fence`: the STORED values the write fences on.
    Carries the buyer reference for the CALLER'S comparison only; the caller never prints it."""
    if not _ID_RE.match(str(purchase_id or "")):
        return None
    row = await database.fetch_one(_GET_HELD_WAIT_CANDIDATE_SQL if IS_POSTGRES else _GET_HELD_WAIT_CANDIDATE_SQL_SQLITE,
                                   {"id": purchase_id})
    if row is None:
        return None
    raw = dict(row)
    out = _purchase(dict(raw))
    out["_raw_fence"] = {k: raw[k] for k in ("state_entered_at", "pending_write", "pending_write_at", "payment_method_id")}
    return out


async def held_wait_close_audit_ready() -> bool:
    """Migration 308's table exists with its append-only trigger (enabled, its own function, all three events). The
    close refuses otherwise. SQLite: the test arm's own builder."""
    return await _append_only_ready(HELD_WAIT_CLOSE_AUDIT_TABLE, f"public.{HELD_WAIT_CLOSE_AUDIT_TABLE}",
                                    HELD_WAIT_CLOSE_AUDIT_TRIGGER, HELD_WAIT_CLOSE_AUDIT_FUNCTION)


#: Migration 341's CHECK on the record's `from_code`: it takes a held card page's codes too. NO startup heal, as 308.
HELD_PAGE_CLOSE_AUDIT_CHECK = "ck_a2a_rail_held_wait_close_audit_from_code"


async def held_page_close_audit_ready() -> bool:
    """The record can hold a held card page's close (migration 341, on 308): the close refuses one otherwise."""
    if IS_POSTGRES:
        row = await database.fetch_one(
            "SELECT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = to_regclass(:t) AND conname = :c "
            "AND contype = 'c' AND convalidated) AS ready",
            {"t": f"public.{HELD_WAIT_CLOSE_AUDIT_TABLE}", "c": HELD_PAGE_CLOSE_AUDIT_CHECK})
        return bool(row and row["ready"])
    row = await database.fetch_one("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = :t", {"t": HELD_WAIT_CLOSE_AUDIT_TABLE})
    return bool(row and HELD_PAGE_CLOSE_AUDIT_CHECK in row["sql"])


async def get_held_wait_close(purchase_id: str) -> Optional[Dict[str, Any]]:
    """The close's record of ONE purchase, or None."""
    if not _ID_RE.match(str(purchase_id or "")):
        return None
    row = await database.fetch_one(_GET_HELD_WAIT_CLOSE_SQL if IS_POSTGRES else _GET_HELD_WAIT_CLOSE_SQL_SQLITE, {"id": purchase_id})
    return dict(row) if row is not None else None


def _evidence_already_used(exc: BaseException) -> bool:
    text = f"{type(exc).__name__} {getattr(exc, 'constraint_name', '') or ''} {exc}".lower()
    return ("unique" in text or "duplicate" in text) and any(name in text for name in _HELD_WAIT_EVIDENCE_UNIQUE)


async def close_held_wait(purchase_id: str, *, code: str, expected_code: str, fence: Mapping[str, Any],
                          min_age_seconds: int, audit: Mapping[str, Any], page: bool = False) -> bool:
    """End ONE held wait (`page`: one held request for another card page, `_CLOSE_HELD_PAGE_SQL`) and record `audit` (migration 308), fenced on `fence` (get_held_wait_candidate's `_raw_fence`):
    both or neither. False when the row moved (nothing written). ValueError("evidence_already_used") when the statement
    already closed another wait (nothing written). One caller: a2a_rail_held_wait_close.close, after its decision."""
    if isinstance(min_age_seconds, bool) or not isinstance(min_age_seconds, int) or min_age_seconds < 1800:
        raise ValueError("min_age_seconds must be at least 1800")
    values: Dict[str, Any] = {
        "id": _require(_ID_RE, purchase_id, "purchase_id"),
        "code": _require(_CODE_RE, code, "code"),
        "expected_code": _require(_CODE_RE, expected_code, "expected_code"),
        "min_age_seconds": min_age_seconds,
        **{f"fence_{k}": fence[k] for k in ("state_entered_at", "pending_write", "pending_write_at",
                                            *(("payment_method_id",) if page else ()))},
    }
    record = {c: audit[c] for c in HELD_WAIT_CLOSE_AUDIT_COLUMNS}
    if record["purchase_id"] != values["id"]:
        raise ValueError("audit_purchase_mismatch")
    for column in ("from_state_entered_at", "from_pending_write_at", "evidence_observed_at"):
        record[column] = _bind_dt(record[column])
    try:
        if IS_POSTGRES:
            values.update({f"a_{c}": record[c] for c in HELD_WAIT_CLOSE_AUDIT_COLUMNS[1:]})
            return await database.fetch_one(_CLOSE_HELD_PAGE_AUDITED_SQL if page else _CLOSE_HELD_WAIT_AUDITED_SQL, values) is not None
        both = {**{k: v for k, v in values.items() if k != "code"}, **{f"a_{c}": record[c] for c in HELD_WAIT_CLOSE_AUDIT_COLUMNS}}
        if await database.fetch_one(_INSERT_HELD_PAGE_CLOSE_AUDIT_FENCED_SQL_SQLITE if page
                                    else _INSERT_HELD_WAIT_CLOSE_AUDIT_FENCED_SQL_SQLITE, both) is None:
            return False
        if await database.fetch_one(_CLOSE_HELD_PAGE_SQL_SQLITE if page else _CLOSE_HELD_WAIT_SQL_SQLITE, values) is None:
            raise ValueError("record_without_transition")  # one writer in the test arm: not reached
        return True
    except Exception as exc:  # noqa: BLE001 - only the evidence's UNIQUE is named; anything else propagates
        if _evidence_already_used(exc):
            raise ValueError("evidence_already_used") from None
        raise


# ── a human's finish of a held, paid order (append-only audit; migration 340) ───────────────────
#
# ONE caller: services/payment_orchestration/a2a_rail_held_order_finish.py (jobs/a2a_rail_operator.py `finish-paid` and
# `finish-refunded`). It ends ONE `paying` row held as `checkout_item_price_mismatch`, on the store's written confirmation:
# `completed` / `operator_confirmed_paid`, or `failed` / `operator_confirmed_refunded` (cancelled or refunded in full).
HELD_ORDER_FINISH_AUDIT_TABLE = "a2a_rail_held_order_finish_audit"
HELD_ORDER_FINISH_AUDIT_TRIGGER = "a2a_rail_held_order_finish_audit_immutable"
HELD_ORDER_FINISH_AUDIT_FUNCTION = "prevent_a2a_rail_held_order_finish_audit_mutation"
HELD_ORDER_FINISH_AUDIT_COLUMNS = (
    "purchase_id", "from_state", "from_code", "from_state_entered_at", "from_pending_write", "resolved_state",
    "resolution_code", "attests_right_item", "attests_paid", "attests_refunded_in_full", "operator_ref",
    "evidence_source", "evidence_reference", "evidence_file_sha256", "evidence_observed_at", "store_domain",
    "store_order_number", "order_total_minor", "approved_total_minor", "currency", "lookup_outcome", "provider_origin",
    "evidence_sha256",
)
_FINISH_AUDIT_CASTS = {
    "from_state_entered_at": "TIMESTAMPTZ", "evidence_observed_at": "TIMESTAMPTZ", "attests_right_item": "BOOLEAN",
    "attests_paid": "BOOLEAN", "attests_refunded_in_full": "BOOLEAN", "order_total_minor": "BIGINT",
    "approved_total_minor": "BIGINT",
}
#: What the write fences on: the STORED values the decision read.
_FINISH_FENCE_COLUMNS = ("state_entered_at", "payment_token_id", "checkout_task_id", "order_id", "pending_write",
                         "merchant_domain", "currency", "quoted_total_minor")
_ENDED_CLEARS = """
           pending_write = NULL,
           pending_write_at = NULL,
           buyer_action_kind = NULL,
           buyer_action_url = NULL,
           buyer_action_expires_at = NULL,
           buyer_email = NULL,
           shipping_address = NULL,
           claimed_by = NULL,
           claimed_at = NULL,
           terminal_at = clock_timestamp(),
           state_entered_at = clock_timestamp(),
           updated_at = clock_timestamp()
"""
#: NO `claimed_by` fence, as for the other closes: the worker claims and releases a held row every POLL_PARKED, and each of its
#: writes is fenced on the claim this clears. `payment_mode` is not here either (its column is migration 328's, which this
#: write must not need): it is set in `quoting` only, so the decision's read of it stays true while `state_entered_at` holds.
_FINISH_HELD_ORDER_WHERE = """
     WHERE id = :id
       AND state = 'paying'
       AND last_error_code = 'checkout_item_price_mismatch'
       AND state_entered_at = CAST(:fence_state_entered_at AS TIMESTAMPTZ)
       AND payment_token_id = :fence_payment_token_id
       AND checkout_task_id = :fence_checkout_task_id
       AND order_id IS NOT DISTINCT FROM CAST(:fence_order_id AS VARCHAR)
       AND pending_write IS NOT DISTINCT FROM CAST(:fence_pending_write AS VARCHAR)
       AND merchant_domain = :fence_merchant_domain
       AND currency = :fence_currency
       AND quoted_total_minor = :fence_quoted_total_minor
       AND CAST(:order_total_minor AS BIGINT) > 0
       AND quoted_total_minor >= CAST(:order_total_minor AS BIGINT)
       AND (merchant_order_id IS NULL OR merchant_order_id = CAST(:order_number AS VARCHAR))
       AND (final_total_minor IS NULL OR final_total_minor = CAST(:order_total_minor AS BIGINT))
       AND terminal_at IS NULL
       AND state_entered_at < clock_timestamp() - (:min_age_seconds * INTERVAL '1 second')
       AND NOT EXISTS (
            SELECT 1 FROM public.a2a_rail_purchases other
             WHERE other.id <> CAST(:id AS VARCHAR)
               AND other.merchant_domain IN (CAST(:store AS VARCHAR), CAST(:store_www AS VARCHAR))
               AND lower(other.merchant_order_id) = lower(CAST(:order_number AS VARCHAR)))
"""
_FINISH_PAID_SQL = (
    """
    UPDATE public.a2a_rail_purchases
       SET state = 'completed',
           last_error_code = 'operator_confirmed_paid',
           merchant_order_id = CAST(:order_number AS VARCHAR),
           final_total_minor = CAST(:order_total_minor AS BIGINT),"""
    + _ENDED_CLEARS + _FINISH_HELD_ORDER_WHERE + "    RETURNING id\n"
)
#: A refunded order's number and total are in the record only, so what the hold kept goes: an ended purchase that names them
#: reads as an order.
_FINISH_REFUNDED_SQL = (
    """
    UPDATE public.a2a_rail_purchases
       SET state = 'failed',
           last_error_code = 'operator_confirmed_refunded',
           merchant_order_id = NULL,
           final_total_minor = NULL,
           shipping_minor = NULL,
           tax_minor = NULL,"""
    + _ENDED_CLEARS + _FINISH_HELD_ORDER_WHERE + "    RETURNING id\n"
)


def _finish_audited(update: str) -> str:
    """Postgres: ONE statement, so the transition and its record land together or not at all (a moved row returns nothing from
    `moved`, and the INSERT then inserts nothing; a refused record undoes the UPDATE with it)."""
    return (
        "WITH moved AS (" + update.strip() + ") "
        f"INSERT INTO public.{HELD_ORDER_FINISH_AUDIT_TABLE} ({', '.join(HELD_ORDER_FINISH_AUDIT_COLUMNS)}) SELECT moved.id, "
        + ", ".join(f"CAST(:a_{c} AS {_FINISH_AUDIT_CASTS.get(c, 'VARCHAR')})" for c in HELD_ORDER_FINISH_AUDIT_COLUMNS[1:])
        + " FROM moved RETURNING purchase_id"
    )


def _finish_sqlite(sql: str) -> str:
    return (
        sql.replace("clock_timestamp() - (:min_age_seconds * INTERVAL '1 second')",
                    "datetime('now', '-' || :min_age_seconds || ' seconds')")
        .replace("clock_timestamp()", "CURRENT_TIMESTAMP")
        .replace("CAST(:fence_state_entered_at AS TIMESTAMPTZ)", ":fence_state_entered_at")
        .replace("IS NOT DISTINCT FROM", "IS")
        .replace("public.", "main.")
    )


#: By the ending's code: the statement of each. An ending that is not here writes nothing.
_FINISH_UPDATES = {"operator_confirmed_paid": _FINISH_PAID_SQL, "operator_confirmed_refunded": _FINISH_REFUNDED_SQL}
_FINISH_HELD_ORDER_SQL = {code: _finish_audited(sql) for code, sql in _FINISH_UPDATES.items()}
#: SQLite (the test arm only; production is Postgres) has no data-modifying CTE, and this module opens no transaction: the
#: record first, inserted only where the row still matches the write's own fence (so a refused record changes nothing), then
#: the fenced UPDATE.
_FINISH_UPDATES_SQLITE = {code: _finish_sqlite(sql) for code, sql in _FINISH_UPDATES.items()}
_INSERT_FINISH_AUDIT_FENCED_SQL_SQLITE = (
    f"INSERT INTO main.{HELD_ORDER_FINISH_AUDIT_TABLE} ({', '.join(HELD_ORDER_FINISH_AUDIT_COLUMNS)}) "
    f"SELECT {', '.join(':a_' + c for c in HELD_ORDER_FINISH_AUDIT_COLUMNS)} FROM main.a2a_rail_purchases "
    + _finish_sqlite(_FINISH_HELD_ORDER_WHERE).strip() + " RETURNING purchase_id"
)
_GET_HELD_ORDER_SQL = "SELECT * FROM public.a2a_rail_purchases WHERE id = :id"
_GET_HELD_ORDER_FINISH_SQL = f"SELECT * FROM public.{HELD_ORDER_FINISH_AUDIT_TABLE} WHERE purchase_id = :id"
_ORDER_NUMBER_USED_SQL = f"""
    SELECT 1 AS used FROM public.a2a_rail_purchases
     WHERE id <> CAST(:id AS VARCHAR)
       AND merchant_domain IN (CAST(:store AS VARCHAR), CAST(:store_www AS VARCHAR))
       AND lower(merchant_order_id) = lower(CAST(:order_number AS VARCHAR))
    UNION ALL
    SELECT 1 AS used FROM public.{HELD_ORDER_FINISH_AUDIT_TABLE}
     WHERE purchase_id <> CAST(:id AS VARCHAR)
       AND store_domain = CAST(:store AS VARCHAR)
       AND lower(store_order_number) = lower(CAST(:order_number AS VARCHAR))
     LIMIT 1
"""
#: What each UNIQUE's refusal names, on both dialects.
_FINISH_EVIDENCE_UNIQUE = ("evidence_file_sha256", "evidence_reference",
                           "uq_a2a_rail_held_order_finish_audit_evidence")
_FINISH_ORDER_UNIQUE = ("uq_a2a_rail_held_order_finish_audit_store_order",)


def store_domain(merchant_domain: str) -> str:
    """The store a purchase's domain names: www.<domain> and <domain> are one."""
    domain = str(merchant_domain or "").lower()
    return domain[4:] if domain.startswith("www.") else domain


def _store_values(merchant_domain: str) -> Dict[str, str]:
    store = store_domain(merchant_domain)
    return {"store": store, "store_www": f"www.{store}"}


async def held_order_finish_audit_ready() -> bool:
    """Migration 340's table exists with its append-only trigger (enabled, its own function, all three events). Both commands
    refuse otherwise. SQLite: the test arm's own builder."""
    return await _append_only_ready(HELD_ORDER_FINISH_AUDIT_TABLE, f"public.{HELD_ORDER_FINISH_AUDIT_TABLE}",
                                    HELD_ORDER_FINISH_AUDIT_TRIGGER, HELD_ORDER_FINISH_AUDIT_FUNCTION)


async def get_held_order(purchase_id: str) -> Optional[Dict[str, Any]]:
    """The finish's read of ONE row by id (every column: `payment_mode` is there only once 328 is), decoded for the decision,
    plus `_raw_fence`: the STORED values the write fences on. Carries the member id, the token id and the task id for the
    caller's lookup and comparisons; the caller never prints one."""
    if not _ID_RE.match(str(purchase_id or "")):
        return None
    sql = _GET_HELD_ORDER_SQL if IS_POSTGRES else _GET_HELD_ORDER_SQL.replace("public.", "main.")
    row = await database.fetch_one(sql, {"id": purchase_id})
    if row is None:
        return None
    raw = dict(row)
    out = _purchase(dict(raw))
    out["_raw_fence"] = {k: raw[k] for k in _FINISH_FENCE_COLUMNS}
    return out


async def get_held_order_finish(purchase_id: str) -> Optional[Dict[str, Any]]:
    """The finish's record of ONE purchase, or None."""
    if not _ID_RE.match(str(purchase_id or "")):
        return None
    sql = _GET_HELD_ORDER_FINISH_SQL if IS_POSTGRES else _GET_HELD_ORDER_FINISH_SQL.replace("public.", "main.")
    row = await database.fetch_one(sql, {"id": purchase_id})
    return dict(row) if row is not None else None


async def store_order_number_used(purchase_id: str, merchant_domain: str, order_number: str) -> bool:
    """Whether ANOTHER purchase on this rail, or another finish's record, already names this order of this store. The write
    checks it again itself."""
    sql = _ORDER_NUMBER_USED_SQL if IS_POSTGRES else _ORDER_NUMBER_USED_SQL.replace("public.", "main.")
    values = {"id": purchase_id, "order_number": _require(_RAIL_REF_RE, order_number, "order_number"),
              **_store_values(merchant_domain)}
    return await database.fetch_one(sql, values) is not None


def _finish_unique_refusal(exc: BaseException) -> Optional[str]:
    text = f"{type(exc).__name__} {getattr(exc, 'constraint_name', '') or ''} {exc}".lower()
    if "unique" not in text and "duplicate" not in text:
        return None
    if any(name in text for name in _FINISH_ORDER_UNIQUE):
        return "order_number_already_used"
    return "evidence_already_used" if any(name in text for name in _FINISH_EVIDENCE_UNIQUE) else None


async def finish_held_order(purchase_id: str, *, code: str, order_number: str, order_total_minor: int,
                            fence: Mapping[str, Any], min_age_seconds: int, audit: Mapping[str, Any]) -> bool:
    """End ONE held order with `code` (operator_confirmed_paid or operator_confirmed_refunded) and record `audit` (migration
    340), fenced on `fence` (get_held_order's `_raw_fence`): both or neither. False when the row moved, or the order number is
    on another purchase of that store (nothing written). ValueError("evidence_already_used" | "order_number_already_used")
    when a record's UNIQUE refuses it (nothing written). One caller: a2a_rail_held_order_finish.finish, after its decision."""
    if code not in _FINISH_UPDATES:
        raise ValueError("code is not a finish")
    if isinstance(min_age_seconds, bool) or not isinstance(min_age_seconds, int) or min_age_seconds < 1800:
        raise ValueError("min_age_seconds must be at least 1800")
    if not fence.get("payment_token_id") or not fence.get("checkout_task_id"):
        raise ValueError("fence_incomplete")
    number = _rail_ref(_require(_RAIL_REF_RE, order_number, "order_number"), "merchant_order_id")
    total = _require_minor(order_total_minor, "order_total_minor", positive=True)
    values: Dict[str, Any] = {
        "id": _require(_ID_RE, purchase_id, "purchase_id"),
        "min_age_seconds": min_age_seconds, "order_number": number, "order_total_minor": total,
        **_store_values(fence["merchant_domain"]),
        **{f"fence_{k}": fence[k] for k in _FINISH_FENCE_COLUMNS},
    }
    record = {c: audit[c] for c in HELD_ORDER_FINISH_AUDIT_COLUMNS}
    same = {"purchase_id": values["id"], "resolution_code": code, "store_domain": values["store"], "store_order_number": number,
            "order_total_minor": total, "approved_total_minor": fence["quoted_total_minor"], "currency": fence["currency"]}
    if any(record[column] != value for column, value in same.items()):
        raise ValueError("audit_mismatch")
    for column in ("from_state_entered_at", "evidence_observed_at"):
        record[column] = _bind_dt(record[column])
    try:
        if IS_POSTGRES:
            values.update({f"a_{c}": record[c] for c in HELD_ORDER_FINISH_AUDIT_COLUMNS[1:]})
            return await database.fetch_one(_FINISH_HELD_ORDER_SQL[code], values) is not None
        both = {**values, **{f"a_{c}": record[c] for c in HELD_ORDER_FINISH_AUDIT_COLUMNS}}
        if await database.fetch_one(_INSERT_FINISH_AUDIT_FENCED_SQL_SQLITE, both) is None:
            return False
        if await database.fetch_one(_FINISH_UPDATES_SQLITE[code], values) is None:
            raise ValueError("record_without_transition")  # one writer in the test arm: not reached
        return True
    except Exception as exc:  # noqa: BLE001 - only a record's own UNIQUE is named; anything else propagates
        refusal = _finish_unique_refusal(exc)
        if refusal is not None:
            raise ValueError(refusal) from None
        raise
