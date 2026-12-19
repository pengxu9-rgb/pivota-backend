"""The Shop Pay rail's ledger (ADR-036): one row per purchase attempt, a state machine in a column.

Executor `ucp_complete`: Pivota completes the store's own UCP checkout with the buyer's saved Shop Pay instrument,
from ONE backend function (services/payment_orchestration/shop_pay_complete, a later PR). This module holds the
rows that function and the rail's worker move; it calls nothing outside the database.

── THE MONEY RULES, IN THE SCHEMA AS WELL AS HERE ───────────────────────────────────────────────

1. ONE CHECKOUT PER PURCHASE. `store_checkout_id` (the store's own UCP checkout id) is written once
   (`record_checkout_once_as_holder`, compare-and-set on NULL). The create carries the key
   `create_idempotency_key(id)`; a timed-out create is never resent.
2. ONE COMPLETE PER PURCHASE, JOURNALLED FIRST. `begin_complete_as_holder` moves `awaiting_pay` -> `completing` and
   stamps `complete_started_at` in ONE statement, BEFORE anything is sent. The key `complete_idempotency_key(id)`
   is derived from the id and never regenerated. CHECKs: a `completing` row has its journal stamp, its checkout
   and the buyer's Pay tap; a `completed` row has its journal stamp.
3. HELD > FAILED, AND NO REFUSAL AFTER THE JOURNAL. From `completing` the only edges are `completed` and `failed`
   (the caller writes `failed` only on an answer that itself says nothing was charged; anything else stays in
   `completing`, held, and is read). A CHECK refuses `refused` / `expired` on any row with a journal stamp.
4. THE BUYER CONFIRMED EXACTLY THIS. The Pay tap is stored column by column (total, currency, instrument label,
   checkout fingerprint, terms version, time) so the sender can compare a fresh read with it.
5. THE TOKEN ENDS WITH THE PURCHASE. `buyer_token_ciphertext` (the encrypted buyer-linked token, written by the
   login PR) is NULLed by every terminal write, and a CHECK refuses a terminal row that still holds one. No address,
   email or phone is stored on this rail: the address is read through for display only.

The same DDL is in db/migrations/316_shop_pay_rail_ledger.sql.disabled (HAND-APPLIED, in parts, by its kit);
`ensure_shop_pay_rail_schema` runs it at boot on SQLite always and on Postgres only with SHOP_PAY_RAIL_SCHEMA_ENABLED
on (db/schema_guard.ensure_required_schema_light). A BEFORE UPDATE trigger holds the moves a CHECK cannot see.
"""

from __future__ import annotations

import logging
import os
import re
import uuid
from datetime import datetime
from typing import Any, Dict, FrozenSet, Iterable, List, Optional, Sequence

from db import shop_pay_rail_stops as stops
from db.database import IS_POSTGRES, database
from db.reap_agentic_ledger import _bind_dt, _decode_dt, _states_in

logger = logging.getLogger(__name__)

RAIL = "shop_pay"
ID_PREFIX = "sp_"
EXECUTOR = "ucp_complete"

# ── the state machine ────────────────────────────────────────────────────────────────────────

TERMINAL_STATES: FrozenSet[str] = frozenset({"completed", "failed", "refused", "expired"})

#: THE ONE MAP. A terminal state maps to the empty set: "exists and permits nothing", not "unknown".
ALLOWED_TRANSITIONS: Dict[str, FrozenSet[str]] = {
    "opened": frozenset({"awaiting_shop_login", "refused", "failed", "expired"}),
    "awaiting_shop_login": frozenset({"building_checkout", "refused", "failed", "expired"}),
    "building_checkout": frozenset({"awaiting_pay", "refused", "failed", "expired"}),
    # -> completing ONLY through `begin_complete_as_holder`, which stamps the journal in the same statement.
    "awaiting_pay": frozenset({"completing", "refused", "failed", "expired"}),
    # Money may be moving: only the store's own answer ends it. No expiry, no refusal after the fact.
    "completing": frozenset({"completed", "failed"}),
    "completed": frozenset(),
    "failed": frozenset(),
    "refused": frozenset(),
    "expired": frozenset(),
}
PURCHASE_STATES: FrozenSet[str] = frozenset(ALLOWED_TRANSITIONS)

#: What the buyer is asked to do, by state (services/payment_orchestration/rails.RAIL_BUYER_ACTION_KIND).
BUYER_ACTION_KINDS = ("wallet_sign_in", "pay_confirm", "authenticate")

_ID_RE = re.compile(r"^sp_[0-9a-f]{24}\Z")
_CODE_RE = re.compile(r"^[a-z0-9_:.-]{1,64}\Z")
_RAIL_REF_RE = re.compile(r"^[A-Za-z0-9_.:/=-]{1,128}\Z")
_WORKER_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}\Z")
_CURRENCY_RE = re.compile(r"^[A-Z]{3}\Z")
_MARKET_RE = re.compile(r"^[A-Z]{2}\Z")
_FINGERPRINT_RE = re.compile(r"^[0-9a-f]{64}\Z")
_TERMS_RE = re.compile(r"^[A-Za-z0-9_.-]{1,32}\Z")
_DOMAIN_RE = re.compile(
    r"^(?=.{1,253}\Z)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+\Z")
#: The label the page shows ("Shop Pay · Visa ending 4242"): printable, short, no markup characters.
_LABEL_RE = re.compile(r"^[^\x00-\x1f\x7f<>]{1,80}\Z")
_BIGINT_MAX = 2 ** 63 - 1


def new_purchase_id() -> str:
    return f"{ID_PREFIX}{uuid.uuid4().hex[:24]}"


def create_idempotency_key(purchase_id: str) -> str:
    """The one key every create_checkout for this purchase carries (ADR-036 D3)."""
    return f"pvt-{_require(_ID_RE, purchase_id, 'purchase_id')}-create"


def complete_idempotency_key(purchase_id: str) -> str:
    """The one key the purchase's complete_checkout carries. Derived, never stored, never regenerated."""
    return f"pvt-{_require(_ID_RE, purchase_id, 'purchase_id')}-complete"


# ── schema ───────────────────────────────────────────────────────────────────────────────────

_CREATE_PURCHASES_PG = """
CREATE TABLE IF NOT EXISTS shop_pay_purchases (
    id VARCHAR(40) PRIMARY KEY,
    agent_id VARCHAR(128) NOT NULL,
    agent_user_ref_hash VARCHAR(64) NOT NULL,
    state VARCHAR(32) NOT NULL DEFAULT 'opened' CONSTRAINT ck_shop_pay_purchases_state CHECK (state::text IN (
        'opened', 'awaiting_shop_login', 'building_checkout', 'awaiting_pay', 'completing',
        'completed', 'failed', 'refused', 'expired')),
    merchant_domain VARCHAR(253) NOT NULL,
    checkout_url TEXT NOT NULL,
    product_key VARCHAR(255),
    product_name TEXT,
    variant_title TEXT,
    quantity INTEGER NOT NULL DEFAULT 1 CONSTRAINT ck_shop_pay_purchases_quantity CHECK (quantity > 0),
    market VARCHAR(2) NOT NULL,
    currency VARCHAR(3) NOT NULL,
    our_price_minor BIGINT NOT NULL CONSTRAINT ck_shop_pay_purchases_price CHECK (our_price_minor > 0),
    consent_version VARCHAR(32),
    store_checkout_id VARCHAR(128),
    store_total_minor BIGINT,
    store_shipping_minor BIGINT,
    store_tax_minor BIGINT,
    pay_confirmed_at TIMESTAMPTZ,
    pay_total_minor BIGINT,
    pay_currency VARCHAR(3),
    pay_instrument_label TEXT,
    pay_checkout_fingerprint VARCHAR(64),
    pay_terms_version VARCHAR(32),
    complete_started_at TIMESTAMPTZ,
    buyer_action_kind VARCHAR(24) CONSTRAINT ck_shop_pay_purchases_action CHECK (
        buyer_action_kind IS NULL OR buyer_action_kind::text IN ('wallet_sign_in', 'pay_confirm', 'authenticate')),
    buyer_action_url TEXT,
    buyer_action_expires_at TIMESTAMPTZ,
    merchant_order_id VARCHAR(128),
    merchant_order_status_url TEXT,
    refusal_reason VARCHAR(64),
    last_error_code VARCHAR(64),
    buyer_token_ciphertext TEXT,
    buyer_token_expires_at TIMESTAMPTZ,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_poll_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    claimed_by VARCHAR(64),
    claimed_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    state_entered_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    terminal_at TIMESTAMPTZ,
    CONSTRAINT ck_shop_pay_purchases_journal CHECK (
        complete_started_at IS NULL OR state::text IN ('completing', 'completed', 'failed')),
    CONSTRAINT ck_shop_pay_purchases_completing CHECK (
        state <> 'completing' OR (complete_started_at IS NOT NULL AND store_checkout_id IS NOT NULL
                                  AND pay_confirmed_at IS NOT NULL AND pay_checkout_fingerprint IS NOT NULL
                                  AND pay_total_minor IS NOT NULL AND pay_currency IS NOT NULL)),
    CONSTRAINT ck_shop_pay_purchases_completed CHECK (state <> 'completed' OR complete_started_at IS NOT NULL),
    CONSTRAINT ck_shop_pay_purchases_terminal CHECK (
        (state::text IN ('completed', 'failed', 'refused', 'expired')) = (terminal_at IS NOT NULL)),
    CONSTRAINT ck_shop_pay_purchases_token_ends CHECK (terminal_at IS NULL OR buyer_token_ciphertext IS NULL)
)
"""
# Each list CHECK is written `col::text IN (...)` (as in 311 and 313): the one spelling PostgreSQL prints back the same
# after a dump and restore. SQLite has no `::` cast; there the column is compared as it is.
_CREATE_PURCHASES_SQLITE = (
    _CREATE_PURCHASES_PG.replace("TIMESTAMPTZ", "TIMESTAMP").replace("now()", "CURRENT_TIMESTAMP")
    .replace("::text IN (", " IN (")
)
_CREATE_PURCHASES_OWNER_INDEX = """
CREATE INDEX IF NOT EXISTS idx_shop_pay_purchases_owner
    ON shop_pay_purchases (agent_id, agent_user_ref_hash, created_at)
"""
_CREATE_PURCHASES_DUE_INDEX = """
CREATE INDEX IF NOT EXISTS idx_shop_pay_purchases_due
    ON shop_pay_purchases (state, next_poll_at)
"""
#: One store checkout is one purchase's: two purchases never share it.
_CREATE_PURCHASES_STORE_CHECKOUT_INDEX = """
CREATE UNIQUE INDEX IF NOT EXISTS uq_shop_pay_purchases_store_checkout
    ON shop_pay_purchases (merchant_domain, store_checkout_id) WHERE store_checkout_id IS NOT NULL
"""
#: THE MOVES A CHECK CANNOT SEE (a CHECK reads one row version, never the one before it). Before every UPDATE:
#:   * the complete's journal stamp, once written, is never changed or cleared;
#:   * the store checkout, once recorded, is never replaced; it is cleared (NULL) only on an ended row that stays
#:     ended (the staging scrub's link clearing; a `completing` row is held there and never written);
#:   * `completing` is left only for the store's answer (completed | failed);
#:   * an ended row (completed, failed, refused, expired) never changes state again.
#: Each refusal is SQLSTATE 23514 (check_violation), as a CHECK's is. Installed once (the boot heal's guard looks for
#: the trigger by name): a change to it ships as a new migration, as 246's did.
#: The one session setting under which a recorded store checkout may be cleared from an ended purchase that a complete
#: was sent for: set (SET LOCAL, in its one transaction) only by the staging scrub, scripts/ops/reap_staging_preflight.py.
#: Without it such a checkout stays on its row for good, so the partial UNIQUE keeps any other purchase from taking it.
SCRUB_CLEARS_CHECKOUTS_SETTING = "pivota.shop_pay_scrub"
#: The guard runs with its own search_path (pg_catalog, pg_temp): it names no table, and no caller's path reaches it.
_GUARD_FUNCTION_PG = """
CREATE OR REPLACE FUNCTION shop_pay_purchases_guard() RETURNS trigger LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp AS $fn$
BEGIN
    IF OLD.complete_started_at IS NOT NULL AND NEW.complete_started_at IS DISTINCT FROM OLD.complete_started_at THEN
        RAISE EXCEPTION 'shop_pay_purchases: the journal stamp is never changed' USING ERRCODE = 'check_violation';
    END IF;
    IF OLD.store_checkout_id IS NOT NULL AND NEW.store_checkout_id IS DISTINCT FROM OLD.store_checkout_id
       AND NOT (NEW.store_checkout_id IS NULL AND OLD.terminal_at IS NOT NULL AND NEW.state = OLD.state
                AND (OLD.complete_started_at IS NULL
                     OR coalesce(current_setting('pivota.shop_pay_scrub', true), '') = 'on')) THEN
        RAISE EXCEPTION 'shop_pay_purchases: the store checkout is never replaced' USING ERRCODE = 'check_violation';
    END IF;
    IF OLD.store_checkout_id IS NULL AND NEW.store_checkout_id IS NOT NULL AND OLD.terminal_at IS NOT NULL THEN
        RAISE EXCEPTION 'shop_pay_purchases: an ended purchase takes no store checkout' USING ERRCODE = 'check_violation';
    END IF;
    IF OLD.state = 'completing' AND NEW.state NOT IN ('completing', 'completed', 'failed') THEN
        RAISE EXCEPTION 'shop_pay_purchases: completing ends only as completed or failed'
            USING ERRCODE = 'check_violation';
    END IF;
    IF OLD.state IN ('completed', 'failed', 'refused', 'expired') AND NEW.state <> OLD.state THEN
        RAISE EXCEPTION 'shop_pay_purchases: an ended purchase never changes state' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$fn$
"""
_CREATE_GUARD_TRIGGER_PG = """
CREATE TRIGGER trg_shop_pay_purchases_guard BEFORE UPDATE ON shop_pay_purchases
    FOR EACH ROW EXECUTE FUNCTION shop_pay_purchases_guard()
"""
_GUARD_TRIGGER_MISSING = (
    "NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgrelid = to_regclass('shop_pay_purchases') "
    "AND tgname = 'trg_shop_pay_purchases_guard' AND NOT tgisinternal)"
)
#: 316's rail objects missing, read with no DDL (production's boot): either table, or the guard trigger.
_RAIL_TABLES_ABSENT = (
    "to_regclass('shop_pay_purchases') IS NULL OR to_regclass('shop_pay_rail_worker_heartbeat') IS NULL OR "
    + _GUARD_TRIGGER_MISSING
)
#: The same rules on SQLite (local and test databases), where no session setting can be read: a checkout a complete
#: was sent for is never cleared there.
_CREATE_GUARD_TRIGGER_SQLITE = """
CREATE TRIGGER IF NOT EXISTS trg_shop_pay_purchases_guard BEFORE UPDATE ON shop_pay_purchases
FOR EACH ROW WHEN
    (OLD.complete_started_at IS NOT NULL AND NEW.complete_started_at IS NOT OLD.complete_started_at)
    OR (OLD.store_checkout_id IS NOT NULL AND NEW.store_checkout_id IS NOT OLD.store_checkout_id
        AND NOT (NEW.store_checkout_id IS NULL AND OLD.terminal_at IS NOT NULL AND NEW.state = OLD.state
                 AND OLD.complete_started_at IS NULL))
    OR (OLD.store_checkout_id IS NULL AND NEW.store_checkout_id IS NOT NULL AND OLD.terminal_at IS NOT NULL)
    OR (OLD.state = 'completing' AND NEW.state NOT IN ('completing', 'completed', 'failed'))
    OR (OLD.state IN ('completed', 'failed', 'refused', 'expired') AND NEW.state <> OLD.state)
BEGIN
    SELECT RAISE(ABORT, 'shop_pay_purchases guard: a move no CHECK can see');
END
"""
#: ONE row, stamped by every tick of the rail's worker that will step purchases, read by the create route.
_CREATE_WORKER_HEARTBEAT_PG = """
CREATE TABLE IF NOT EXISTS shop_pay_rail_worker_heartbeat (
    id SMALLINT PRIMARY KEY CONSTRAINT ck_shop_pay_rail_worker_heartbeat_one CHECK (id = 1),
    ticked_at TIMESTAMPTZ NOT NULL
)
"""
_CREATE_WORKER_HEARTBEAT_SQLITE = _CREATE_WORKER_HEARTBEAT_PG.replace("TIMESTAMPTZ", "TIMESTAMP")


#: On Postgres the boot builds migration 316's objects (these two tables, and the parent's widened rail and executor
#: CHECKs in db/agent_purchase_ledger) only while this is on. Default OFF: on production 316 is applied by its kit under
#: its own go, never as a side effect of a deploy. The order (FLAG_MANIFEST.md): apply 316, then turn this on; every
#: boot after finds 316 built and its heal issues no DDL. SQLite (local and test databases) always builds them.
SHOP_PAY_RAIL_SCHEMA_ENABLED_ENV = "SHOP_PAY_RAIL_SCHEMA_ENABLED"
_TRUTHY = frozenset({"1", "true", "on", "yes"})


def shop_pay_rail_schema_enabled() -> bool:
    return (os.getenv(SHOP_PAY_RAIL_SCHEMA_ENABLED_ENV) or "").strip().lower() in _TRUTHY


async def ensure_shop_pay_rail_schema() -> None:
    """Self-heal parity with migration 316. Idempotent; called at every startup. On Postgres a no-op, with no
    statement at all, while SHOP_PAY_RAIL_SCHEMA_ENABLED is off."""
    if IS_POSTGRES:
        if not shop_pay_rail_schema_enabled():
            return
        from config.platform import is_production

        if is_production():
            # Production never builds 316 at boot, even with the flag on: its kit applies it under its own go. Not in
            # place, the rail's statements fail on the missing table (nothing written): fail closed.
            from db.schema_guard import heal_still_needed

            if await heal_still_needed(_RAIL_TABLES_ABSENT):
                logger.error(
                    "shop_pay_purchases: SHOP_PAY_RAIL_SCHEMA_ENABLED is on but migration 316's tables are not applied; "
                    "production never applies them at boot. The Shop Pay rail fails closed until its kit applies it.")
            elif await heal_still_needed(stops.STOPS_TABLE_ABSENT):
                # Not an error for the rail: only the one complete needs it, and every begin is refused without it.
                logger.warning(
                    "shop_pay_rail_stops: migration 323 is not applied; no Shop Pay complete can begin until its kit "
                    "applies it (production never applies it at boot).")
            return
        await database.execute(_CREATE_PURCHASES_PG)
        # Built only while missing, under the heal lock_timeout (see db/agent_purchase_ledger).
        from db.schema_guard import _ensure_index

        for statement in (_CREATE_PURCHASES_OWNER_INDEX, _CREATE_PURCHASES_DUE_INDEX,
                          _CREATE_PURCHASES_STORE_CHECKOUT_INDEX):
            await _ensure_index(statement)
        from db.schema_guard import _heal_guarded

        await _heal_guarded("shop_pay_purchases", _GUARD_TRIGGER_MISSING,
                            _GUARD_FUNCTION_PG + ";\n" + _CREATE_GUARD_TRIGGER_PG + ";")
        await database.execute(_CREATE_WORKER_HEARTBEAT_PG)
        await stops.ensure_shop_pay_rail_stops_schema(postgres_build=True)
    else:
        await database.execute(_CREATE_PURCHASES_SQLITE)
        await database.execute(_CREATE_PURCHASES_OWNER_INDEX)
        await database.execute(_CREATE_PURCHASES_DUE_INDEX)
        await database.execute(_CREATE_PURCHASES_STORE_CHECKOUT_INDEX)
        await database.execute(_CREATE_GUARD_TRIGGER_SQLITE)
        await database.execute(_CREATE_WORKER_HEARTBEAT_SQLITE)
        await stops.ensure_shop_pay_rail_stops_schema(postgres_build=False)


# ── decoding and validation ──────────────────────────────────────────────────────────────────

_TS_COLUMNS = (
    "pay_confirmed_at", "complete_started_at", "buyer_action_expires_at", "buyer_token_expires_at",
    "next_poll_at", "claimed_at", "created_at", "updated_at", "state_entered_at", "terminal_at",
)


def _purchase(row: Any) -> Optional[Dict[str, Any]]:
    if row is None:
        return None
    out = dict(row)
    for column in _TS_COLUMNS:
        if column in out:
            out[column] = _decode_dt(out[column])
    return out


def _require(pattern: "re.Pattern[str]", value: Any, name: str) -> str:
    if not isinstance(value, str) or not pattern.match(value):
        raise ValueError(f"{name} is not valid")
    return value


def _optional(pattern: "re.Pattern[str]", value: Any, name: str) -> Optional[str]:
    return None if value is None else _require(pattern, value, name)


def _require_minor(value: Any, name: str, *, positive: bool = False) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not (0 < value if positive else 0 <= value) \
            or value > _BIGINT_MAX:
        raise ValueError(f"{name} is not a whole amount in minor units")
    return value


def _require_https_url(value: Any, name: str, *, required: bool) -> Optional[str]:
    if value is None and not required:
        return None
    if not isinstance(value, str) or len(value) > 2048 or not value.startswith("https://") \
            or any(c in value for c in " \t\r\n\x00"):
        raise ValueError(f"{name} must be an https URL")
    host = value[len("https://"):].split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    if not host or "@" in host:
        raise ValueError(f"{name} must be an https URL")
    return value


# ── purchases: create + read ─────────────────────────────────────────────────────────────────

_INSERT_PURCHASE_SQL = """
    INSERT INTO shop_pay_purchases (
        id, agent_id, agent_user_ref_hash, state, merchant_domain, checkout_url,
        product_key, product_name, variant_title, quantity, market, currency, our_price_minor, consent_version
    ) VALUES (
        :id, :agent_id, :agent_user_ref_hash, 'opened', :merchant_domain, :checkout_url,
        :product_key, :product_name, :variant_title, :quantity, :market, :currency, :our_price_minor, :consent_version
    )
    RETURNING *
"""


async def create_purchase(
    *,
    agent_id: str,
    agent_user_ref_hash: str,
    merchant_domain: str,
    checkout_url: str,
    market: str,
    currency: str,
    our_price_minor: int,
    quantity: int = 1,
    product_key: Optional[str] = None,
    product_name: Optional[str] = None,
    variant_title: Optional[str] = None,
    consent_version: Optional[str] = None,
) -> Dict[str, Any]:
    """Open a purchase in `opened`. Validates everything it stores; the cart URL must be https on exactly
    `merchant_domain`. Stores no buyer contact."""
    agent = str(agent_id or "").strip()
    owner = str(agent_user_ref_hash or "").strip()
    if not agent or len(agent) > 128 or not owner or len(owner) > 64:
        raise ValueError("agent_id and agent_user_ref_hash are required")
    domain = _require(_DOMAIN_RE, str(merchant_domain or "").strip().lower(), "merchant_domain")
    url = _require_https_url(checkout_url, "checkout_url", required=True)
    assert url is not None
    host = url[len("https://"):].split("/", 1)[0].split("?", 1)[0].split(":", 1)[0].lower()
    if host != domain:
        raise ValueError("checkout_url must be on merchant_domain")
    if isinstance(quantity, bool) or not isinstance(quantity, int) or not 1 <= quantity <= 99:
        raise ValueError("quantity is out of range")
    values = {
        "id": new_purchase_id(),
        "agent_id": agent,
        "agent_user_ref_hash": owner,
        "merchant_domain": domain,
        "checkout_url": url,
        "product_key": product_key,
        "product_name": product_name,
        "variant_title": variant_title,
        "quantity": quantity,
        "market": _require(_MARKET_RE, market, "market"),
        "currency": _require(_CURRENCY_RE, currency, "currency"),
        "our_price_minor": _require_minor(our_price_minor, "our_price_minor", positive=True),
        "consent_version": _optional(_TERMS_RE, consent_version, "consent_version"),
    }
    out = _purchase(await database.fetch_one(_INSERT_PURCHASE_SQL, values))
    assert out is not None
    return out


_SELECT_PURCHASE_SQL = "SELECT * FROM shop_pay_purchases WHERE id = :id"
_SELECT_PURCHASE_FOR_OWNER_SQL = """
    SELECT * FROM shop_pay_purchases
     WHERE id = :id AND agent_id = :agent_id AND agent_user_ref_hash = :agent_user_ref_hash
"""


async def get_purchase_internal(purchase_id: str) -> Optional[Dict[str, Any]]:
    """The UNSCOPED read, for the worker and the sender only. It carries the encrypted token: never hand it to an
    agent or the page."""
    if not _ID_RE.match(str(purchase_id or "")):
        return None
    return _purchase(await database.fetch_one(_SELECT_PURCHASE_SQL, {"id": purchase_id}))


async def get_purchase_for_owner(
    purchase_id: str, agent_id: str, agent_user_ref_hash: str
) -> Optional[Dict[str, Any]]:
    """Both owner conjuncts in the SQL: "not yours" and "does not exist" are the same None. The encrypted token
    is dropped from the answer."""
    if not _ID_RE.match(str(purchase_id or "")):
        return None
    row = _purchase(await database.fetch_one(
        _SELECT_PURCHASE_FOR_OWNER_SQL,
        {"id": purchase_id, "agent_id": agent_id, "agent_user_ref_hash": agent_user_ref_hash}))
    if row is not None:
        row.pop("buyer_token_ciphertext", None)
    return row


# ── purchases: the fenced transition ─────────────────────────────────────────────────────────

#: Columns a transition may write, COALESCEd (None = leave alone), except the buyer page and the error code,
#: which belong to the state that set them and are replaced on every transition.
_TRANSITION_FIELDS: Sequence[str] = (
    "buyer_action_kind", "buyer_action_url", "buyer_action_expires_at",
    "merchant_order_id", "merchant_order_status_url", "refusal_reason", "last_error_code", "next_poll_at",
)
_FROM_SLOTS = 5
_TERMINAL_SQL_LIST = "('completed', 'failed', 'refused', 'expired')"

# One statement. Every terminal write NULLs the buyer page, the claim and THE TOKEN, and stamps terminal_at.
# `refused` / `expired` also require no journal stamp (the CHECK says the same; this makes the race a lost
# write rather than an error).
_TRANSITION_SQL = f"""
    UPDATE shop_pay_purchases
       SET state = :to_state,
           buyer_action_kind = CASE WHEN :to_state_probe IN {_TERMINAL_SQL_LIST}
                THEN NULL ELSE CAST(:buyer_action_kind AS TEXT) END,
           buyer_action_url = CASE WHEN :to_state_probe IN {_TERMINAL_SQL_LIST}
                THEN NULL ELSE CAST(:buyer_action_url AS TEXT) END,
           buyer_action_expires_at = CASE WHEN :to_state_probe IN {_TERMINAL_SQL_LIST}
                THEN NULL ELSE CAST(:buyer_action_expires_at AS TIMESTAMPTZ) END,
           merchant_order_id = COALESCE(:merchant_order_id, merchant_order_id),
           merchant_order_status_url = COALESCE(:merchant_order_status_url, merchant_order_status_url),
           refusal_reason = COALESCE(:refusal_reason, refusal_reason),
           last_error_code = :last_error_code,
           next_poll_at = COALESCE(:next_poll_at, next_poll_at),
           buyer_token_ciphertext = CASE WHEN :to_state_probe IN {_TERMINAL_SQL_LIST}
                THEN NULL ELSE buyer_token_ciphertext END,
           buyer_token_expires_at = CASE WHEN :to_state_probe IN {_TERMINAL_SQL_LIST}
                THEN NULL ELSE buyer_token_expires_at END,
           claimed_by = CASE WHEN :to_state_probe IN {_TERMINAL_SQL_LIST} THEN NULL ELSE claimed_by END,
           claimed_at = CASE WHEN :to_state_probe IN {_TERMINAL_SQL_LIST} THEN NULL ELSE claimed_at END,
           terminal_at = CASE WHEN :to_state_probe IN {_TERMINAL_SQL_LIST}
                THEN clock_timestamp() ELSE terminal_at END,
           state_entered_at = clock_timestamp(),
           updated_at = clock_timestamp()
     WHERE id = :id
       AND state IN (:from_0, :from_1, :from_2, :from_3, :from_4)
       AND claimed_by = :holder
       AND (:to_state_probe NOT IN ('refused', 'expired') OR complete_started_at IS NULL)
    RETURNING *
"""
# SQLite must not see CAST(... AS TIMESTAMPTZ): an unknown type name gets NUMERIC affinity and stores a number.
_TRANSITION_SQL_SQLITE = _TRANSITION_SQL.replace("clock_timestamp()", "CURRENT_TIMESTAMP").replace(
    "CAST(:buyer_action_expires_at AS TIMESTAMPTZ)", ":buyer_action_expires_at")


async def transition_as_holder(
    purchase_id: str,
    worker_id: str,
    *,
    from_states: Iterable[str],
    to_state: str,
    **fields: Any,
) -> Optional[Dict[str, Any]]:
    """Advance a purchase the worker holds, atomically. None when the row is not in `from_states` or the claim has
    moved on: a lost race, never an error. Re-read, do not retry the same write.

    `completing` is NOT reachable here: only `begin_complete_as_holder` enters it, with the journal stamp. Illegal
    pairs, unknown fields and malformed values raise before any SQL."""
    _require(_WORKER_RE, worker_id, "worker_id")
    if to_state == "completing":
        raise ValueError("completing is entered only by begin_complete_as_holder")
    sources = list(dict.fromkeys(from_states))
    if not sources or not 1 <= len(sources) <= _FROM_SLOTS:
        raise ValueError("from_states must name 1..5 states")
    for state in sources:
        if to_state not in ALLOWED_TRANSITIONS.get(state, frozenset()):
            raise ValueError(f"illegal transition {state!r} -> {to_state!r}")
    unknown = set(fields) - set(_TRANSITION_FIELDS)
    if unknown:
        raise TypeError(f"unknown transition fields: {sorted(unknown)}")
    values: Dict[str, Any] = {name: None for name in _TRANSITION_FIELDS}
    values.update(fields)
    values["merchant_order_id"] = _optional(_RAIL_REF_RE, values["merchant_order_id"], "merchant_order_id")
    for name in ("refusal_reason", "last_error_code"):
        values[name] = _optional(_CODE_RE, values[name], name)
    kind = values["buyer_action_kind"]
    if kind is not None and kind not in BUYER_ACTION_KINDS:
        raise ValueError("buyer_action_kind is not valid")
    values["buyer_action_url"] = _require_https_url(values["buyer_action_url"], "buyer_action_url", required=False)
    if values["buyer_action_url"] is not None and kind != "authenticate":
        # The sign-in and the Pay tap are steps on OUR page: no URL is ever stored or shown for them.
        raise ValueError("only an authenticate step carries a URL")
    values["merchant_order_status_url"] = _require_https_url(
        values["merchant_order_status_url"], "merchant_order_status_url", required=False)
    values["buyer_action_expires_at"] = _bind_dt(values["buyer_action_expires_at"])
    values["next_poll_at"] = _bind_dt(values["next_poll_at"])
    padded = sources + [sources[0]] * (_FROM_SLOTS - len(sources))
    values.update({f"from_{i}": state for i, state in enumerate(padded)})
    values.update({"id": purchase_id, "to_state": to_state, "to_state_probe": to_state, "holder": worker_id})
    if IS_POSTGRES:
        return _purchase(await database.fetch_one(_TRANSITION_SQL, values))
    return _purchase(await database.fetch_one(_TRANSITION_SQL_SQLITE, values))


# ── the checkout, once ───────────────────────────────────────────────────────────────────────

_RECORD_CHECKOUT_SQL = """
    UPDATE shop_pay_purchases
       SET store_checkout_id = :store_checkout_id,
           store_total_minor = :store_total_minor,
           store_shipping_minor = :store_shipping_minor,
           store_tax_minor = :store_tax_minor,
           updated_at = clock_timestamp()
     WHERE id = :id
       AND state = 'building_checkout'
       AND claimed_by = :holder
       AND store_checkout_id IS NULL
    RETURNING *
"""
_RECORD_CHECKOUT_SQL_SQLITE = _RECORD_CHECKOUT_SQL.replace("clock_timestamp()", "CURRENT_TIMESTAMP")


async def record_checkout_once_as_holder(
    purchase_id: str, worker_id: str, *, store_checkout_id: str, store_total_minor: int,
    store_shipping_minor: Optional[int] = None, store_tax_minor: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """Write the store's checkout id and totals, ONCE (compare-and-set on NULL), in `building_checkout`. None when a
    checkout is already recorded, the state moved or the claim was lost: never a second checkout."""
    values = {
        "id": purchase_id,
        "holder": _require(_WORKER_RE, worker_id, "worker_id"),
        "store_checkout_id": _require(_RAIL_REF_RE, store_checkout_id, "store_checkout_id"),
        "store_total_minor": _require_minor(store_total_minor, "store_total_minor", positive=True),
        "store_shipping_minor": _require_minor(store_shipping_minor, "store_shipping_minor"),
        "store_tax_minor": _require_minor(store_tax_minor, "store_tax_minor"),
    }
    if IS_POSTGRES:
        return _purchase(await database.fetch_one(_RECORD_CHECKOUT_SQL, values))
    return _purchase(await database.fetch_one(_RECORD_CHECKOUT_SQL_SQLITE, values))


# ── the buyer's Pay tap ──────────────────────────────────────────────────────────────────────

# Written by the page's Pay POST (the gateway, through an internal write), owner-scoped. Replaced by a new tap while
# the row is still `awaiting_pay` with no journal stamp (the buyer confirms again after "the store updated the
# total"); never once the complete has begun.
_RECORD_PAY_CONFIRM_SQL = """
    UPDATE shop_pay_purchases
       SET pay_confirmed_at = clock_timestamp(),
           pay_total_minor = :total_minor,
           pay_currency = :currency,
           pay_instrument_label = :instrument_label,
           pay_checkout_fingerprint = :checkout_fingerprint,
           pay_terms_version = :terms_version,
           next_poll_at = clock_timestamp(),
           updated_at = clock_timestamp()
     WHERE id = :id
       AND agent_id = :agent_id
       AND agent_user_ref_hash = :agent_user_ref_hash
       AND state = 'awaiting_pay'
       AND store_checkout_id IS NOT NULL
       AND complete_started_at IS NULL
    RETURNING *
"""
_RECORD_PAY_CONFIRM_SQL_SQLITE = _RECORD_PAY_CONFIRM_SQL.replace("clock_timestamp()", "CURRENT_TIMESTAMP")


async def record_pay_confirm(
    purchase_id: str, agent_id: str, agent_user_ref_hash: str, *, total_minor: int, currency: str,
    instrument_label: str, checkout_fingerprint: str, terms_version: str,
) -> Optional[Dict[str, Any]]:
    """Record what the buyer saw when they tapped "Pay $X". Both owner conjuncts in the SQL, as for the owner read.
    None when the purchase is not this buyer's, not waiting for the tap, or its complete has begun."""
    if not _ID_RE.match(str(purchase_id or "")):
        return None
    values = {
        "id": purchase_id,
        "agent_id": str(agent_id or ""),
        "agent_user_ref_hash": str(agent_user_ref_hash or ""),
        "total_minor": _require_minor(total_minor, "total_minor", positive=True),
        "currency": _require(_CURRENCY_RE, currency, "currency"),
        "instrument_label": _require(_LABEL_RE, instrument_label, "instrument_label"),
        "checkout_fingerprint": _require(_FINGERPRINT_RE, checkout_fingerprint, "checkout_fingerprint"),
        "terms_version": _require(_TERMS_RE, terms_version, "terms_version"),
    }
    if IS_POSTGRES:
        return _purchase(await database.fetch_one(_RECORD_PAY_CONFIRM_SQL, values))
    return _purchase(await database.fetch_one(_RECORD_PAY_CONFIRM_SQL_SQLITE, values))


# A stale, unsubmitted tap must not become usable again if the earlier checkout returns later.
# A concurrent buyer action, lost lease or journal stamp makes this a no-op.
_DISCARD_PAY_CONFIRM_SQL = """
    UPDATE shop_pay_purchases
       SET pay_confirmed_at = NULL, pay_checkout_fingerprint = NULL, pay_total_minor = NULL,
           pay_currency = NULL, pay_instrument_label = NULL, pay_terms_version = NULL,
           updated_at = clock_timestamp()
     WHERE id = :id AND claimed_by = :holder AND claimed_at = :claimed_at
       AND state = 'awaiting_pay' AND terminal_at IS NULL AND complete_started_at IS NULL
       AND pay_checkout_fingerprint = :fingerprint AND pay_confirmed_at = :confirmed_at
       AND pay_total_minor = :amount AND pay_currency = :currency AND pay_terms_version = :terms
       AND pay_instrument_label = :label
    RETURNING *
"""
_DISCARD_PAY_CONFIRM_SQL_SQLITE = _DISCARD_PAY_CONFIRM_SQL.replace("clock_timestamp()", "CURRENT_TIMESTAMP")


async def discard_pay_confirm_as_holder(row: Dict[str, Any], worker_id: str) -> Optional[Dict[str, Any]]:
    """Only the held, unchanged tap before the journal can be returned to buyer review."""
    values = dict(id=row["id"], holder=_require(_WORKER_RE, worker_id, "worker_id"),
                  claimed_at=_bind_dt(row["claimed_at"]), confirmed_at=_bind_dt(row["pay_confirmed_at"]),
                  fingerprint=row["pay_checkout_fingerprint"], amount=row["pay_total_minor"],
                  currency=row["pay_currency"], terms=row["pay_terms_version"], label=row["pay_instrument_label"])
    sql = _DISCARD_PAY_CONFIRM_SQL if IS_POSTGRES else _DISCARD_PAY_CONFIRM_SQL_SQLITE
    return _purchase(await database.fetch_one(sql, values))


# ── the complete's journal: written BEFORE the send ─────────────────────────────────────────

#: How old the buyer's Pay tap may be when the one complete is begun (database time). Older, nothing is sent.
PAY_TAP_MAX_AGE_SECONDS = 600

_BEGIN_COMPLETE_SQL = """
    UPDATE shop_pay_purchases
       SET state = 'completing',
           complete_started_at = clock_timestamp(),
           buyer_action_kind = NULL,
           buyer_action_url = NULL,
           buyer_action_expires_at = NULL,
           last_error_code = NULL,
           state_entered_at = clock_timestamp(),
           updated_at = clock_timestamp()
     WHERE id = :id
       AND state = 'awaiting_pay'
       AND claimed_by = :holder
       AND store_checkout_id IS NOT NULL
       AND pay_confirmed_at IS NOT NULL
       AND pay_checkout_fingerprint = :checkout_fingerprint
       AND (CAST(:offer_expires_at AS TIMESTAMPTZ) IS NULL OR clock_timestamp() < :offer_expires_at)
       AND pay_confirmed_at > clock_timestamp() - (:tap_max_age_seconds * INTERVAL '1 second')
       AND complete_started_at IS NULL
       AND NOT {active_stop}
    RETURNING *
""".format(active_stop=stops.ACTIVE_STOP_EXISTS)
_BEGIN_COMPLETE_SQL_SQLITE = _BEGIN_COMPLETE_SQL.replace(
    "clock_timestamp() - (:tap_max_age_seconds * INTERVAL '1 second')",
    "datetime('now', '-' || :tap_max_age_seconds || ' seconds')",
).replace("clock_timestamp()", "CURRENT_TIMESTAMP")


async def begin_complete_as_holder(
    purchase_id: str, worker_id: str, *, checkout_fingerprint: str, tap_max_age_seconds: int = PAY_TAP_MAX_AGE_SECONDS,
    offer_expires_at: Optional[datetime] = None,
) -> Optional[Dict[str, Any]]:
    """Enter `completing` and stamp the journal, in one statement, BEFORE the one complete_checkout is sent. Only
    for the checkout version the buyer tapped Pay on (`checkout_fingerprint`, the sender's fresh read). None means
    DO NOT SEND: the state moved, the claim was lost, the tap is missing or older than `tap_max_age_seconds` (database
    time), the buyer confirmed another version, or a stop is active (db/shop_pay_rail_stops: read in this same
    statement, so a stop committed before it is never raced). A missing stop table makes the statement fail: raise."""
    if type(tap_max_age_seconds) is not int or not 1 <= tap_max_age_seconds <= 3600:
        raise ValueError("tap_max_age_seconds is out of range")
    values = {
        "tap_max_age_seconds": tap_max_age_seconds,
        "offer_expires_at": _bind_dt(offer_expires_at),
        "id": purchase_id,
        "holder": _require(_WORKER_RE, worker_id, "worker_id"),
        "checkout_fingerprint": _require(_FINGERPRINT_RE, checkout_fingerprint, "checkout_fingerprint"),
    }
    if IS_POSTGRES:
        return _purchase(await database.fetch_one(_BEGIN_COMPLETE_SQL, values))
    return _purchase(await database.fetch_one(_BEGIN_COMPLETE_SQL_SQLITE, values))


# ── the buyer-linked token, from the Shop login ─────────────────────────────────────────────

#: A sealed token as utils/token_cipher writes it: `tc1.<kid>.<base64url>`. Nothing else is ever stored.
_SEALED_TOKEN_RE = re.compile(r"^tc1\.[A-Za-z0-9_-]{1,32}\.[A-Za-z0-9_-]{16,16384}\Z")

# Written by the login callback (services/payment_orchestration/shop_pay_login), owner-scoped, ONCE: only while the
# row waits for the sign-in with no token on it, and only with an expiry still ahead. The state is NOT moved here:
# the worker sees the token (the row is due at once) and is the one that moves the row on.
_RECORD_BUYER_TOKEN_SQL = """
    UPDATE shop_pay_purchases
       SET buyer_token_ciphertext = :ciphertext,
           buyer_token_expires_at = CAST(:expires_at AS TIMESTAMPTZ),
           next_poll_at = clock_timestamp(),
           updated_at = clock_timestamp()
     WHERE id = :id
       AND agent_id = :agent_id
       AND agent_user_ref_hash = :agent_user_ref_hash
       AND state = 'awaiting_shop_login'
       AND terminal_at IS NULL
       AND buyer_token_ciphertext IS NULL
       AND buyer_token_expires_at IS NULL
       AND CAST(:expires_at AS TIMESTAMPTZ) > clock_timestamp()
    RETURNING id
"""
_RECORD_BUYER_TOKEN_SQL_SQLITE = _RECORD_BUYER_TOKEN_SQL.replace("clock_timestamp()", "CURRENT_TIMESTAMP").replace(
    "CAST(:expires_at AS TIMESTAMPTZ)", ":expires_at")


async def record_buyer_token(
    purchase_id: str, agent_id: str, agent_user_ref_hash: str, *, ciphertext: str, expires_at: datetime,
) -> bool:
    """Store the SEALED buyer-linked token on a purchase waiting for its Shop sign-in. True when written; False when
    the purchase is not this buyer's, no longer waits for the sign-in, already holds a token, or `expires_at` has
    passed. Never overwrites a token: a second sign-in for the same purchase is refused, not merged."""
    if not _ID_RE.match(str(purchase_id or "")):
        return False
    if not isinstance(expires_at, datetime):
        raise ValueError("expires_at must be a datetime")
    values = {
        "id": purchase_id,
        "agent_id": str(agent_id or ""),
        "agent_user_ref_hash": str(agent_user_ref_hash or ""),
        "ciphertext": _require(_SEALED_TOKEN_RE, ciphertext, "ciphertext"),
        "expires_at": _bind_dt(expires_at),
    }
    # Statement form, not an IfExp, so the PREPARE gate plans the Postgres UPDATE.
    if IS_POSTGRES:
        return await database.fetch_one(_RECORD_BUYER_TOKEN_SQL, values) is not None
    return await database.fetch_one(_RECORD_BUYER_TOKEN_SQL_SQLITE, values) is not None


# ── the worker's own writes on a held row ────────────────────────────────────────────────────

#: The create's marker, written BEFORE `create_checkout` is sent: a row found in `building_checkout` with the marker and
#: no checkout had a create that may have reached the store, and it is never sent again (ADR-036 D3). The state is not
#: moved; `last_error_code` carries it (a release keeps it, the next transition replaces it).
CREATE_SENT_MARKER = "create_sent"
_MARK_CREATE_SENT_SQL = """
    UPDATE shop_pay_purchases
       SET last_error_code = 'create_sent',
           updated_at = clock_timestamp()
     WHERE id = :id
       AND state = 'building_checkout'
       AND claimed_by = :holder
       AND store_checkout_id IS NULL
       AND (last_error_code IS NULL OR last_error_code <> 'create_sent')
    RETURNING *
"""
_MARK_CREATE_SENT_SQL_SQLITE = _MARK_CREATE_SENT_SQL.replace("clock_timestamp()", "CURRENT_TIMESTAMP")


async def mark_create_sent_as_holder(purchase_id: str, worker_id: str) -> Optional[Dict[str, Any]]:
    """Mark the purchase's one create as about to be sent. None means DO NOT SEND: the marker was already there (a
    create may have gone out before), a checkout is recorded, the state moved or the claim was lost."""
    values = {"id": purchase_id, "holder": _require(_WORKER_RE, worker_id, "worker_id")}
    if IS_POSTGRES:
        return _purchase(await database.fetch_one(_MARK_CREATE_SENT_SQL, values))
    return _purchase(await database.fetch_one(_MARK_CREATE_SENT_SQL_SQLITE, values))


# The store handed the buyer a step (an escalation page) after the complete: the row stays `completing` (held) and only
# its buyer action is set. The URL is vetted by the caller (shop_pay_complete._buyer_step_url) and checked again here.
_SET_BUYER_STEP_SQL = """
    UPDATE shop_pay_purchases
       SET buyer_action_kind = 'authenticate',
           buyer_action_url = :url,
           updated_at = clock_timestamp()
     WHERE id = :id
       AND state = 'completing'
       AND claimed_by = :holder
    RETURNING *
"""
_SET_BUYER_STEP_SQL_SQLITE = _SET_BUYER_STEP_SQL.replace("clock_timestamp()", "CURRENT_TIMESTAMP")


async def set_buyer_step_as_holder(purchase_id: str, worker_id: str, *, url: str) -> Optional[Dict[str, Any]]:
    values = {"id": purchase_id, "holder": _require(_WORKER_RE, worker_id, "worker_id"),
              "url": _require_https_url(url, "url", required=True)}
    if IS_POSTGRES:
        return _purchase(await database.fetch_one(_SET_BUYER_STEP_SQL, values))
    return _purchase(await database.fetch_one(_SET_BUYER_STEP_SQL_SQLITE, values))


# The token's 60 minutes are over on a row that is still `completing` (held): the token goes, the row stays. Every other
# state ends at that moment instead, and its terminal write NULLs the token.
_ERASE_TOKEN_SQL = """
    UPDATE shop_pay_purchases
       SET buyer_token_ciphertext = NULL,
           buyer_token_expires_at = NULL,
           updated_at = clock_timestamp()
     WHERE id = :id
       AND claimed_by = :holder
       AND buyer_token_ciphertext IS NOT NULL
    RETURNING id
"""
_ERASE_TOKEN_SQL_SQLITE = _ERASE_TOKEN_SQL.replace("clock_timestamp()", "CURRENT_TIMESTAMP")


async def erase_token_as_holder(purchase_id: str, worker_id: str) -> bool:
    values = {"id": purchase_id, "holder": _require(_WORKER_RE, worker_id, "worker_id")}
    if IS_POSTGRES:
        return await database.fetch_one(_ERASE_TOKEN_SQL, values) is not None
    return await database.fetch_one(_ERASE_TOKEN_SQL_SQLITE, values) is not None


# ── the worker's claim ───────────────────────────────────────────────────────────────────────

_SELECT_DUE_SQL = """
    SELECT id FROM shop_pay_purchases
     WHERE state IN ('opened', 'awaiting_shop_login', 'building_checkout', 'awaiting_pay', 'completing')
       AND claimed_by IS NULL
       AND next_poll_at <= clock_timestamp()
     ORDER BY next_poll_at, id
     LIMIT :limit
"""
_SELECT_DUE_SQL_SQLITE = _SELECT_DUE_SQL.replace("clock_timestamp()", "CURRENT_TIMESTAMP")
# The outer WHERE restates the selection's whole predicate (see db/a2a_rail_ledger: a row released and re-claimed
# meanwhile must not be taken twice).
_CLAIM_SQL = """
    UPDATE shop_pay_purchases
       SET claimed_by = :worker_id,
           claimed_at = clock_timestamp(),
           attempts = CASE WHEN state IN ('awaiting_shop_login', 'awaiting_pay') THEN attempts ELSE attempts + 1 END,
           updated_at = clock_timestamp()
     WHERE id = :id
       AND claimed_by IS NULL
       AND next_poll_at <= clock_timestamp()
       AND state IN ('opened', 'awaiting_shop_login', 'building_checkout', 'awaiting_pay', 'completing')
    RETURNING *
"""
_CLAIM_SQL_SQLITE = _CLAIM_SQL.replace("clock_timestamp()", "CURRENT_TIMESTAMP")
#: Releases the lease; `state_entered_at` is NOT touched (the expiry clock).
_RELEASE_SQL = """
    UPDATE shop_pay_purchases
       SET claimed_by = NULL,
           claimed_at = NULL,
           next_poll_at = COALESCE(:next_poll_at, next_poll_at),
           last_error_code = COALESCE(:last_error_code, last_error_code),
           updated_at = clock_timestamp()
     WHERE id = :id AND claimed_by = :worker_id
    RETURNING *
"""
_RELEASE_SQL_SQLITE = _RELEASE_SQL.replace("clock_timestamp()", "CURRENT_TIMESTAMP")

POLLABLE_STATES = _states_in(_CLAIM_SQL, "AND state IN (")

#: A lease older than this was left by a worker that died mid-step. Taking it back is safe in every state: a
#: `building_checkout` row whose create was marked ends `failed` and is never sent again, and a `completing` row is only
#: ever read (shop_pay_complete.read_completing).
_RELEASE_STALE_SQL = """
    UPDATE shop_pay_purchases
       SET claimed_by = NULL,
           claimed_at = NULL,
           updated_at = clock_timestamp()
     WHERE claimed_by IS NOT NULL
       AND claimed_at < clock_timestamp() - (:max_age_seconds * INTERVAL '1 second')
       AND terminal_at IS NULL
    RETURNING id
"""
_RELEASE_STALE_SQL_SQLITE = """
    UPDATE shop_pay_purchases
       SET claimed_by = NULL,
           claimed_at = NULL,
           updated_at = CURRENT_TIMESTAMP
     WHERE claimed_by IS NOT NULL
       AND claimed_at < datetime('now', '-' || :max_age_seconds || ' seconds')
       AND terminal_at IS NULL
    RETURNING id
"""


async def release_stale_claims(*, max_age_seconds: int) -> int:
    """Take back every lease older than `max_age_seconds` (at least 60). Returns how many."""
    values = {"max_age_seconds": max(60, _limit(max_age_seconds, 86400))}
    if IS_POSTGRES:
        rows = await database.fetch_all(_RELEASE_STALE_SQL, values)
    else:
        rows = await database.fetch_all(_RELEASE_STALE_SQL_SQLITE, values)
    return len(rows)



def _limit(value: Any, maximum: int) -> int:
    return max(1, min(maximum, int(value)))


async def claim_due_purchases(worker_id: str, *, limit: int = 10) -> List[Dict[str, Any]]:
    """Lease up to `limit` purchases whose next poll has come."""
    _require(_WORKER_RE, worker_id, "worker_id")
    params = {"limit": _limit(limit, 100)}
    if IS_POSTGRES:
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
) -> Optional[Dict[str, Any]]:
    """Give the lease back, scheduling the next poll and recording why. None when not held."""
    values = {
        "id": purchase_id,
        "worker_id": _require(_WORKER_RE, worker_id, "worker_id"),
        "next_poll_at": _bind_dt(next_poll_at),
        "last_error_code": _optional(_CODE_RE, last_error_code, "last_error_code"),
    }
    if IS_POSTGRES:
        return _purchase(await database.fetch_one(_RELEASE_SQL, values))
    return _purchase(await database.fetch_one(_RELEASE_SQL_SQLITE, values))


# ── held completes, for the alert (H6) ─────────────────────────────────────────────────────────

_LONG_HELD_SQL = """
    SELECT count(*) AS held, min(complete_started_at) AS oldest_started_at, min(id) AS first_id
      FROM shop_pay_purchases
     WHERE state = 'completing'
       AND complete_started_at < clock_timestamp() - (:older_than_seconds * INTERVAL '1 second')
"""
_LONG_HELD_SQL_SQLITE = _LONG_HELD_SQL.replace(
    "clock_timestamp() - (:older_than_seconds * INTERVAL '1 second')",
    "datetime('now', '-' || :older_than_seconds || ' seconds')")


async def long_held_completing(*, older_than_seconds: int) -> Dict[str, Any]:
    """How many purchases have sat in `completing` (a complete begun, its outcome not known) for longer than
    `older_than_seconds`, the oldest's start and the lowest such id. Read only; raises on a database error."""
    values = {"older_than_seconds": _limit(older_than_seconds, 7 * 86400)}
    row = await database.fetch_one(_LONG_HELD_SQL if IS_POSTGRES else _LONG_HELD_SQL_SQLITE, values)
    found = dict(row) if row is not None else {}
    return {"held": int(found.get("held") or 0), "oldest_started_at": _decode_dt(found.get("oldest_started_at")),
            "first_id": found.get("first_id")}


# ── the worker's heartbeat ───────────────────────────────────────────────────────────────────

_RECORD_HEARTBEAT_SQL = """
    INSERT INTO shop_pay_rail_worker_heartbeat (id, ticked_at) VALUES (1, clock_timestamp())
    ON CONFLICT (id) DO UPDATE SET ticked_at = excluded.ticked_at
"""
_RECORD_HEARTBEAT_SQL_SQLITE = _RECORD_HEARTBEAT_SQL.replace("clock_timestamp()", "CURRENT_TIMESTAMP")
_WORKER_ALIVE_SQL = """
    SELECT 1 AS alive FROM shop_pay_rail_worker_heartbeat
     WHERE id = 1 AND ticked_at > clock_timestamp() - (:max_age_seconds * INTERVAL '1 second')
"""
_WORKER_ALIVE_SQL_SQLITE = """
    SELECT 1 AS alive FROM shop_pay_rail_worker_heartbeat
     WHERE id = 1 AND ticked_at > datetime('now', '-' || :max_age_seconds || ' seconds')
"""
WORKER_HEARTBEAT_MAX_AGE_SECONDS = 900


async def record_worker_heartbeat() -> None:
    if IS_POSTGRES:
        await database.execute(_RECORD_HEARTBEAT_SQL)
    else:
        await database.execute(_RECORD_HEARTBEAT_SQL_SQLITE)


async def worker_is_alive(*, max_age_seconds: int = WORKER_HEARTBEAT_MAX_AGE_SECONDS) -> bool:
    """True when a worker tick started within `max_age_seconds`. Raises on a database error: the caller decides
    (the create route treats it as not alive)."""
    values = {"max_age_seconds": _limit(max_age_seconds, 7 * 86400)}
    if IS_POSTGRES:
        row = await database.fetch_one(_WORKER_ALIVE_SQL, values)
    else:
        row = await database.fetch_one(_WORKER_ALIVE_SQL_SQLITE, values)
    return row is not None
