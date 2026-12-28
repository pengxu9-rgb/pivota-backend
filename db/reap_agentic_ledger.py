"""Persistence for the Reap AGENTIC rail (migrations 224 + 225 + 229): purchases + enrollments.

Two tables, one job each:

  reap_agentic_enrollments — the buyer's own card, enrolled once on Reap's hosted page.
                             Long-lived, at most ONE 'active' row per buyer_ref.
  reap_agentic_purchases   — one row per purchase attempt, a state machine in a column.

This module is the WHOLE data layer for that rail. There is no HTTP client here, no route, no
scheduler job and no state-machine service — those are later work packages, and the shapes they
need are the ones this file exports: `transition` for the service, `claim_due_purchases` /
`release_claim` / `requeue_stale_claims` for the poller, `get_purchase_for_owner` /
`list_purchases_for_owner` for the routes.

── WHAT MIGRATION 225 ADDED, AND WHY IT IS A COLUMN AND NOT AN ARGUMENT ─────────────────────

`start_purchase` and `advance` run in DIFFERENT PROCESSES, minutes apart, and `advance` may run
many times. Anything the RESOLVER needs that is not in a column is gone by the time the resolve
happens — so the three resolution hints (`accept_variant_labels`, `also_accept_domains`,
`market_country`) are stored on the purchase row by `create_purchase` and read back by
`get_purchase_internal` on every re-resolve. Before they existed,
services/reap_agentic_purchase.py refused any purchase carrying them, with
`resolution_hints_not_persistable`; the Flower Beauty Tier-A row is the case that cannot resolve
at all without an accepted alias.

Two smaller gaps closed with them, both named by that same caller: `release_claim` can now record
`last_error_code`, so a step that made no progress says WHY in the row rather than only in a log
line; and `get_enrollment_internal` / `get_enrollment_by_reap_id` are plain enrollment READS,
retiring the workaround of calling `upsert_pending_enrollment` — a write — to get a row back.

── WHAT MIGRATION 233 ADDED ─────────────────────────────────────────────────────────────────

`consent_version` and `consented_at` ON THE PURCHASE ROW: the version of the terms that was in
force WHEN THIS PURCHASE WAS OPENED. Migration 227 put the same pair on
`reap_agentic_buyer_refs` and argued a per-purchase copy would be the same string repeated —
which stopped being the whole story when WP4c taught the hosted-checkout sign-in path to DELETE
that refs row on a repoint. The refs row now answers "what is this buyer's LATEST consent"; these
two answer "what was THIS purchase opened under", and nothing deletes them.

Written by `create_purchase` and NEVER AGAIN. They are not in `_TRANSITION_FIELDS`, so no poller
step can revise them, and the terminal write that NULLs `shipping_address` and `buyer_email`
leaves them alone: a completed purchase keeps its consent and keeps none of the buyer's PII.
They ARE in `PUBLIC_PURCHASE_COLUMNS` — see the note on that tuple.

── WHAT MIGRATION 229 ADDED ─────────────────────────────────────────────────────────────────

`item_source` ('reap_variant' | 'cart_link') and `cart_url`. A cart_link row carries a Shopify
cart permalink that Reap quotes and checks out as received (the Tier B lane); `create_purchase`
enforces the pairing and runs `services.reap_cart_link` on the URL before the INSERT, and the
column CHECKs enforce the pairing for any other writer. Both are create-only.

── FIVE PROPERTIES OF THIS DRIVER THAT SHAPED EVERY STATEMENT BELOW ─────────────────────────

1. `execute()` OF AN UPDATE RETURNS NO ROWCOUNT ON POSTGRES. databases==0.7.0's asyncpg backend
   implements `execute` as `fetchval`, which yields None for an UPDATE with no RETURNING —
   success and no-match alike. That is not a detail: every conditional update in this file is
   ALSO the concurrency guard, and a guard whose answer is a constant None guards nothing.
   (db/agent_issued_cards.mark_revoked shipped exactly that bug.) So every UPDATE here is
   `fetch_one(... RETURNING *)` or `fetch_all(... RETURNING id)`, and "did anything change?" is
   "did a row come back?".

2. A RAW-SQL jsonb COLUMN COMES BACK AS A STRING. No SQLAlchemy bind/result processor runs on a
   raw statement, so asyncpg hands back the jsonb text verbatim. `_normalize_row` decodes it —
   callers get a dict/list, on both dialects.

3. `CAST(:x AS JSONB)` IS POISON ON SQLITE. SQLite resolves the unknown type name JSONB to
   NUMERIC affinity, so `CAST('{"a":1}' AS JSONB)` silently stores 0 and the payload is gone
   without an error. Hence the dialect splits below — Postgres casts, SQLite must not.

4. A NAIVE DATETIME BINDS WITH THE CLIENT PROCESS TIMEZONE. asyncpg encodes a naive datetime for
   a timestamptz parameter as local wall time, local to THIS PROCESS — measured seven hours off
   from a Pacific box against a UTC database. So: every cutoff in this file is computed
   SERVER-SIDE (`CURRENT_TIMESTAMP - interval`), and every datetime a caller passes goes through
   `_bind_dt`, which makes it timezone-aware UTC.

5. THE DIALECT SPLITS ARE MODULE-LEVEL CONSTANTS, NOT f-STRINGS BUILT AT CALL TIME.
   tests/test_repo_sql_prepare_postgres.py resolves a `database.*` first argument only when it
   is a literal or a MODULE-level name. SQL assembled at call time is invisible to it, and
   statements on a live path that nothing ever PREPAREs are how #1588 reached production.
   The state vocabularies inside those statements are therefore literal too, and the Python
   tuples are parsed back OUT of the SQL — see `_states_in` for why that direction.

6. WORKER LOOPS ARE NOT ONE LONG TRANSACTION. PostgreSQL CURRENT_TIMESTAMP freezes at
   transaction start; due/sweep predicates therefore use clock_timestamp(), the statement-time
   wall clock. Short atomic caller units (purchase plus immutable request key, or an audited
   manual outcome plus audit entry) may deliberately use database.transaction(). They must not
   hold a transaction across provider/merchant I/O. SQLite CURRENT_TIMESTAMP is statement-time.

── WHY `transition` IS ONE STATEMENT ────────────────────────────────────────────────────────

Read-then-write cannot be made safe here without a lock we may not have. `UPDATE ... WHERE
id = :id AND state IN (...) RETURNING *` is atomic on both engines: two workers advancing the
same purchase from the same state produce exactly one non-empty result, and the loser gets None
— which is not an error, it is the answer "somebody else moved this row first". Every caller
reads that None as "re-read and reconsider", never as a failure.

The optional fields are `COALESCE(:param, column)` in ONE static statement rather than an
assignment list built from whichever keyword arguments were not None. Same contract (None means
"leave this column alone"), but the SQL is a constant, which is what property 5 requires.
"""

from __future__ import annotations

import json
import re
import sqlite3
import unicodedata
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, FrozenSet, Iterable, List, Mapping, Optional, Sequence

from db.database import IS_POSTGRES, database

# The shared minor-unit converter. The rationale lives on `amount_minor_or_none` below, which is
# the only thing that calls it; services/reap_webhooks imports nothing from db/, so this is not
# a cycle (unlike db/agent_card_auth_decisions.py's lazy import of services.reap_external_auth).
from services.reap_webhooks import major_to_minor

# The cart-link validator (mig 229). Pure — stdlib only — so importing it from the data layer
# costs nothing and cannot cycle. The ledger runs it itself rather than trusting the caller to
# have run it, because the URL is stored and later sent to a partner that checks it out AS
# RECEIVED; see `create_purchase`.
from services.reap_cart_link import cart_link_refusal, validate_cart_link

# The offer-code rule (mig 247). The client owns it because it is the PARTNER's field shape, and
# it imports nothing from db/ (stdlib, `services.reap_cart_link`, `utils.logger`), so this cannot
# cycle. Imported rather than re-implemented: the route, the service and this module call the
# same function object, pinned by identity in the tests.
from services.reap_agentic_client import ReapRequestError, validate_offer_code

# The display-text rules (#2462 and its follow-up) for the two merchant-typed names a public view
# shows. Both modules are stdlib-only (plus each other), so this cannot cycle.
from services.shopify_variant_identity import clean_variant_title
from services.text_normalization.display_text import clean_product_name

# `get_purchase_internal`, `get_enrollment_internal` AND `get_enrollment_by_reap_id` are
# deliberately ABSENT. The first two are the unscoped, unredacted reads and their names say so.
#
# The third is here on the same list rather than exported, and that is a decision worth stating
# because the obvious argument goes the other way: `get_enrollment_by_reap_id` is a
# self-describing name nobody reaches for by mistake, and `get_active_enrollment` is exported
# although it is unscoped too. What settles it is WHAT THE ROW CARRIES. Both new reads hand back
# `hosted_url` — a live page on which a card can be enrolled — keyed on an identifier that comes
# from OUTSIDE this system. `get_active_enrollment` is keyed on `buyer_ref`, which we minted, and
# by the time a caller holds one it has already proved whose it is. A partner's enrollment id has
# proved nothing on its own.
#
# THE PRECONDITION, THEREFORE: a caller must have AUTHENTICATED the reap enrollment id before
# using it here — a verified webhook signature, or an id read out of a row we already own. It is
# not a value to accept from a request. Keeping it off `__all__` does not enforce that (nothing
# in Python would), but it makes the import the deliberate act the precondition needs.
__all__ = [
    "ALLOWED_TRANSITIONS",
    "PURCHASE_STATES",
    "TERMINAL_STATES",
    "amount_minor_or_none",
    # THE ONE consent-tag validator. Exported because routes/ and services/ call THIS function
    # rather than keeping copies of its rule — see its docstring for the production divergence
    # that three copies produced.
    "require_consent_version",
    "public_purchase_view",
    "PUBLIC_PURCHASE_COLUMNS",
    "create_purchase",
    "get_purchase_for_owner",
    "list_purchases_for_owner",
    "transition",
    "transition_as_holder",
    "claim_due_purchases",
    "release_claim",
    "requeue_stale_claims",
    "expire_overdue_purchases",
    "scrub_reconciling_purchase_pii",
    "lapse_contact_reentry",
    "CONTACT_REENTRY_WINDOW_SECONDS_DEFAULT",
    "fail_exhausted_purchases",
    "count_stuck_purchases",
    "count_contact_retention_blocked",
    "count_checkout_needs_human",
    "upsert_pending_enrollment",
    "EnrollmentClaimLost",
    "PendingEnrollmentExpired",
    "EnrollmentIdConflict",
    "PendingEnrollmentTaken",
    "HOSTED_SESSION_SECONDS",
    "get_pending_enrollments",
    "mark_enrollment_active",
    "mark_enrollment_dead",
    "get_active_enrollment",
    # Keyed on `buyer_ref`, like `get_active_enrollment`; see its docstring.
    "get_pending_enrollment",
    "ENROLLMENT_GRACE_SECONDS_DEFAULT",
    "ENROLLMENT_GRACE_SECONDS_MAX",
    # WP4c. Exported because its caller is OUTSIDE this rail — routes/buyer_api, the hosted
    # checkout — and it is scoped by construction: it takes a buyer id and touches only what
    # hangs off that buyer id. Nothing it returns identifies anybody (see `RetireReport`).
    "RetireReport",
    "retire_buyer_refs_for_buyer",
    # WP6. The ONE definition of "which merchant x market rows does the variant lane admit?".
    "ELIGIBILITY_MERCHANT_ROW",
    "list_enabled_merchant_markets",
]


def amount_minor_or_none(value: Any, currency: str) -> Optional[int]:
    """Convert a MAJOR-unit amount to the integer MINOR units this ledger's columns hold.

    REUSED, NOT REIMPLEMENTED. `services.reap_webhooks.major_to_minor` is already the one place
    this repo turns a decimal major-unit amount into integer minor units; it already REFUSES
    rather than rounds (NaN, inf, a binary float, a negative, zero, an amount with more decimals
    than the currency has, or one over the ceiling all come back None) and it already knows the
    zero-decimal currencies. A second implementation would be a second rounding policy, and the
    rounding policy is the entire point of the function.

    IT RETURNS Optional[int] — None IS THE REFUSAL — where this package's brief asked for
    `-> int`. The repo's contract wins: None is what every existing caller on this rail checks
    for, and raising here would make this module the odd one out. Callers must handle None.

    WHY A NAMED WRAPPER rather than a bare re-export. The first cut of this module re-exported
    `major_to_minor`, listed it in `__all__`, and called it from nowhere — decoration that reads
    as an endorsed entry point. This has the caller the ledger actually needs (`our_price_minor`,
    `quoted_total_minor`, `final_total_minor` and `shipping_minor`/`tax_minor` are all BIGINT
    minor units, and every one of them arrives from an upstream decimal), and it has tests. The
    name also says what the None means, which the upstream name does not.
    """
    return major_to_minor(value, currency)


# ── the state machine ────────────────────────────────────────────────────────────────────────

TERMINAL_STATES: FrozenSet[str] = frozenset({"completed", "failed", "refused", "expired"})

# The ONE map. `transition` refuses an illegal pair BEFORE any SQL runs, so an illegal advance is
# a ValueError in the caller's stack trace rather than a row that quietly did not move (which is
# indistinguishable from losing a race, and would therefore be retried forever).
#
# A terminal state maps to the empty set, not to a missing key: "this state exists and permits
# nothing" is a different statement from "I have never heard of this state", and only the first
# one is true of 'completed'.
ALLOWED_TRANSITIONS: Dict[str, FrozenSet[str]] = {
    "resolving": frozenset({"needs_enrollment", "quoting", "refused", "failed"}),
    "needs_enrollment": frozenset({"quoting", "expired", "failed"}),
    "quoting": frozenset({"awaiting_approval", "refused", "failed"}),
    "awaiting_approval": frozenset({"processing", "completed", "failed", "expired"}),
    "processing": frozenset({"completed", "failed"}),
    "completed": frozenset(),
    "failed": frozenset(),
    "refused": frozenset(),
    "expired": frozenset(),
}

PURCHASE_STATES: FrozenSet[str] = frozenset(ALLOWED_TRANSITIONS)

def _states_in(sql: str, anchor: str = "state IN (") -> tuple:
    """Parse the literal state list out of a SQL statement, after `anchor`.

    THE DIRECTION OF THIS DERIVATION IS DELIBERATE, AND IT IS THE OPPOSITE OF THE OBVIOUS ONE.
    The obvious design builds each statement's `IN` list by interpolating a Python tuple; that
    makes the tuple the single source of truth, and it makes every statement an f-string. An
    f-string is INVISIBLE to tests/test_repo_sql_prepare_postgres.py, which resolves a
    `database.*` first argument only when it is a literal or a module-level name bound to one —
    so the whole poller path would ship unplanned, which is the #1588 shape this repo already
    paid for once.

    So the SQL keeps its literal list and the Python constants are parsed OUT of it. There is
    still exactly one source of truth, it is just the statement rather than the tuple, and the
    statements stay PREPARE-visible. This matters: while the constants were written out
    separately, `test_the_bulk_sweeps_only_use_legal_edges` was watching a tuple the SQL never
    read, and adding 'processing' to the expire sweep's IN list — expiring a purchase the buyer
    had ALREADY APPROVED — survived both dialects.
    """
    start = sql.index(anchor) + len(anchor)
    end = sql.index(")", start)
    return tuple(re.findall(r"'([a-z_]+)'", sql[start:end]))

# The `state IN (...)` list in _TRANSITION_SQL is FIXED WIDTH — nine binds, one per state in the
# machine, so the statement can be a module-level constant (property 5) while `from_states`
# stays a caller-chosen set. Short sets are padded by repeating their first element, which
# cannot widen the match. Nine is the number of states, so it can never overflow.
_FROM_SLOTS = 9

# Columns `transition` will write through COALESCE. An allowlist, not `**fields` interpolated
# into SQL: the second form is both a static-analysis blind spot and an injection surface, and
# this way an unknown field name is a TypeError at the call site instead of a silently dropped
# write.
_TRANSITION_FIELDS: Sequence[str] = (
    "enrollment_id",
    "merchant_domain",
    "product_key",
    "variant_key",
    "product_name",
    "variant_title",
    "brand",
    "category",
    "quantity",
    "currency",
    "our_price_minor",
    "click_id",
    "return_url",
    "reap_product_id",
    "reap_variant_id",
    "reap_quote_id",
    "reap_quote_expires_at",
    "reap_checkout_id",
    "reap_order_id",
    "quoted_total_minor",
    "final_total_minor",
    "shipping_minor",
    "tax_minor",
    "hosted_url",
    "hosted_url_expires_at",
    "refusal_reason",
    "queries_tried",
    "last_error_code",
    "next_poll_at",
    "shipping_address",
    "buyer_email",
    # mig 247: what the buyer's offer code came to at the quote, and what Reap took off. Written
    # by the 'quoting' step, never by create. `offer_code` itself is NOT here: it is the buyer's
    # input, stated once at create like the consent tag, and no poller step may revise it.
    "offer_code_outcome",
    "discount_minor",
    # mig 247: whether `tax_minor` is ALREADY INSIDE the prices (Reap's `tax.includedInPrices`), so a
    # reader summing subtotal + shipping + tax knows not to add it a second time.
    "tax_included",
)

#: `offer_code_outcome` values (mig 247). The same set as
#: `services.reap_agentic_purchase.OFFER_CODE_OUTCOMES`, written out here because the ledger does
#: not import the service; `test_the_offer_code_outcomes_agree` pins the two equal.
OFFER_CODE_OUTCOMES = frozenset({"applied", "no_discount", "dropped_invalid", "dropped_expired"})


def _require_offer_code_outcome(value: Any) -> Optional[str]:
    """None, or one of `OFFER_CODE_OUTCOMES`; anything else is refused before any statement."""
    if value is not None and value not in OFFER_CODE_OUTCOMES:
        raise ValueError("offer_code_outcome is not a known outcome")
    return value

# Columns stored as jsonb on Postgres / TEXT-holding-JSON on SQLite. Encoded on the way in,
# decoded on the way out — see properties 2 and 3.
#
# THE TWO HINT COLUMNS (mig 225) ARE HERE FOR THE READ SIDE, NOT THE WRITE SIDE. They are written
# only by `create_purchase`, which binds them through `_bind_json` explicitly; they are
# deliberately NOT in `_TRANSITION_FIELDS`, because a hint is an assertion the CALLER made when
# the purchase was opened and a poller step has no standing to revise it. What this tuple buys
# them is `_normalize_row`: without it, `get_purchase_internal` hands the resolver the raw jsonb
# TEXT asyncpg returns (property 2) and `for label in row["accept_variant_labels"]` iterates the
# CHARACTERS of a JSON string — a resolve that silently accepts nothing, on the one path that
# exists to make a resolve succeed.
_JSON_COLUMNS = (
    "queries_tried",
    "shipping_address",
    "accept_variant_labels",
    "also_accept_domains",
)

_PURCHASE_TS_COLUMNS = (
    "consented_at",
    "state_entered_at",
    "reap_quote_expires_at",
    "hosted_url_expires_at",
    "claimed_at",
    "next_poll_at",
    "created_at",
    "updated_at",
    "terminal_at",
    "contact_received_at",
    "contact_purged_at",
    # mig 258 (db/reap_price_witness.py)
    "preflight_checked_at",
    "price_corroborated_at",
)
_ENROLLMENT_TS_COLUMNS = ("hosted_url_expires_at", "created_at", "updated_at")

# The format SQLite's own CURRENT_TIMESTAMP emits. Binding datetimes in the SAME text format the
# server writes is what makes `next_poll_at <= CURRENT_TIMESTAMP` a correct comparison on SQLite
# rather than a lexicographic accident: sqlite3's default datetime adapter appends "+00:00",
# which sorts AFTER every server-written timestamp of the same second.
_SQLITE_TS_FORMAT = "%Y-%m-%d %H:%M:%S"


# ── value coercion ───────────────────────────────────────────────────────────────────────────


def _bind_dt(value: Any) -> Any:
    """Make a datetime safe to bind on either engine.

    NAIVE IN MEANS UTC ASSUMED, and the `.replace(tzinfo=utc)` below is the whole of that rule.
    Without it the `.astimezone(utc)` on the next line reads a naive datetime as LOCAL time, so
    the same value written from a Pacific box and a UTC box lands eight hours apart — on
    next_poll_at that is a poll that fires eight hours early or late, and on
    reap_quote_expires_at it is a quote we believe is valid after Reap has expired it. asyncpg
    applies the same local-time reading to a naive bind for a timestamptz parameter, so the
    defect exists on both engines by two different routes and this one line closes both.
    tests/test_reap_agentic_ledger.py::test_a_naive_datetime_is_read_as_utc_not_as_local_time
    runs under a shifted process timezone and kills the removal of it.

    On SQLite the result becomes the server's own text format so comparisons against
    CURRENT_TIMESTAMP are exact rather than lexicographic luck.
    """
    if value is None or not isinstance(value, datetime):
        return value
    aware = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value
    if IS_POSTGRES:
        return aware.astimezone(timezone.utc)
    return aware.astimezone(timezone.utc).strftime(_SQLITE_TS_FORMAT)


def _bind_json(value: Any) -> Optional[str]:
    """Serialize on the way in. A raw dict bound through raw SQL reaches Postgres as a dict with
    no bind processor in front of it and dies at Bind time, which the PREPARE gate structurally
    cannot see — so the encoding happens here, explicitly, for both engines."""
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return json.dumps(value, separators=(",", ":"), sort_keys=True, default=str)


def _decode_json(value: Any) -> Any:
    if value is None or isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        # A column that is not valid JSON is evidence of a bad write, not a reason to raise on
        # a read path. Hand back what is there.
        return value


# ── mig-225 hint validation ──────────────────────────────────────────────────────────────────
#
# THESE VALIDATE AT THE LEDGER, NOT ONLY AT THE SERVICE, and the duplication is on purpose. These
# three values are CALLER ASSERTIONS that change what a resolver will ACCEPT — "this other label
# names my product", "this other domain is also this merchant". They are the one class of input
# on this rail whose whole job is to widen a match, so a malformed one does not fail loudly, it
# quietly widens the match by more than the caller meant. `services/reap_agentic_purchase.py`
# checks its own inputs at its own boundary; this checks what actually reaches the column, which
# is the last place anything can.
#
# THE BOUNDS ARE THERE TO KEEP THE ROW A ROW. `queries_tried` is diagnostic and unbounded because
# WE write it; these arrive from a caller and land in a column every resolve reads, so 32 entries
# of 128 characters is stated rather than left to whatever the caller happened to send. The
# 128-character bound applies to BOTH lists: on labels it is the only length rule there is, and
# on domains it sits inside the stricter hostname shape below (which already caps the whole name
# at 253 and each label at 63), where it is belt to that brace rather than the operative rule.

_HINT_MAX_ENTRIES = 32
_HINT_LABEL_MAX_CHARS = 128

# CONTROL CHARACTERS ARE REFUSED IN EVERY HINT ENTRY, and this is not tidiness. A label is free
# text — it is the one field here with no shape rule beyond a length — so before this it could
# carry anything a caller put in it:
#
#   * a NUL byte was STORED on SQLite and reached Postgres as a raw asyncpg
#     UntranslatableCharacterError, unwrapped, naming a parameter index rather than the field —
#     two different wrong answers for one bad input, and neither says "accept_variant_labels";
#   * a newline makes a one-line log entry into two, so a label can forge a log line;
#   * an ESC introduces an ANSI escape sequence, and these values are printed to operator
#     terminals by every diagnostic that shows why a resolve refused.
#
# The domains path never needed this (the hostname shape admits no control character), but the
# check runs for both so that "what may be in a hint entry" has one answer.
_HINT_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")

# A DELIBERATELY PLAIN HOSTNAME SHAPE, not a URL parser and not a public-suffix check. Labels of
# letters/digits/hyphen, not starting or ending with a hyphen, at least two of them, a TLD that is
# alphabetic. It refuses a scheme, a path, a port, a space, an empty label and a bare hostname
# with no dot — which is the whole set of things a caller sends when it meant to send a URL. What
# it does NOT do is decide whether the domain exists; that is the resolver's business and cannot
# be answered here.
#
# `\Z` AND NOT `$`, IN ALL THREE PATTERNS BELOW. In Python `$` also matches immediately before a
# trailing newline, so `re.match(r"^[a-z_]+$", "brand.example\n")` SUCCEEDS — a trailing newline
# would sail through every one of these validators and into the column, where it is invisible in
# every log line and in every diff that prints the value. `\Z` is the true end of the string.
# Caught by tests/test_reap_agentic_ledger.py::test_release_refuses_a_malformed_error_code, whose
# trailing-newline case was written as an ordinary "a code is not a sentence" case and found this.
_HINT_DOMAIN_RE = re.compile(
    r"^(?=.{1,253}\Z)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}\Z"
)

# ISO-3166-1 alpha-2, UPPERCASE. Not case-folded: the column feeds a market lookup, 'us' and 'US'
# must not become two markets, and picking a canonical spelling is cheaper than normalising at
# every read. A caller with a lowercase code gets a ValueError naming the rule rather than a row
# that is subtly the wrong market.
_HINT_COUNTRY_RE = re.compile(r"^[A-Z]{2}\Z")

# The shape of a `last_error_code`. Lowercase word characters plus the three separators the
# rail's own vocabulary already uses — ':' for the transport codes' `family:detail`, '.' and '-'
# for partner codes echoed back. 64 characters because that is what the column is.
_ERROR_CODE_RE = re.compile(r"^[a-z0-9_:.-]{1,64}\Z")

# mig 229: what a purchase row asks the quote to price. The SAME vocabulary as the column's
# CHECK; tests/test_reap_agentic_cart_link.py parses the migration to hold the two together.
ITEM_SOURCES: FrozenSet[str] = frozenset({"reap_variant", "cart_link"})


def _require_hint_list(value: Any, name: str, *, max_chars: int, domains: bool) -> Optional[list]:
    """Validate one hint list; return the (normalised) list, or None for "no hints".

    NONE AND `[]` COLLAPSE TO NONE, and that is the module's answer to "what does an empty list
    mean?". They are the same assertion — the caller offered no aliases — and storing two
    spellings of it would make every reader carry a `or []`. NULL is the one spelling.
    """
    if value is None:
        return None
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise ValueError(
            f"{name} must be a list of strings or None (got {type(value).__name__} {value!r}); "
            "a bare string is refused because it would be stored as a list of its characters"
        )
    items = list(value)
    if not items:
        return None
    if len(items) > _HINT_MAX_ENTRIES:
        raise ValueError(
            f"{name} may name at most {_HINT_MAX_ENTRIES} entries (got {len(items)})"
        )
    out: List[str] = []
    for entry in items:
        if not isinstance(entry, str):
            raise ValueError(
                f"{name} entries must be strings (got {type(entry).__name__} {entry!r})"
            )
        text = entry.strip()
        if not text:
            raise ValueError(f"{name} entries must not be blank")
        # BEFORE the length bound and before the hostname shape, so the message names the real
        # problem. `.strip()` above has already removed leading/trailing whitespace including a
        # trailing newline, so what reaches here is a control character INSIDE the value — which
        # is never a typo worth repairing.
        if _HINT_CONTROL_CHARS_RE.search(text):
            raise ValueError(
                f"{name} entries must not contain control characters (got {entry!r}); a NUL is "
                "unstorable on Postgres, and a newline or an ESC forges a log line"
            )
        if len(text) > max_chars:
            raise ValueError(
                f"{name} entries must be at most {max_chars} characters (got {len(text)})"
            )
        if domains:
            # Hostnames are case-insensitive, so lowercasing is a normalisation and not a
            # judgement — and it is what makes the stored value comparable to a domain the
            # resolver read off a URL without either side remembering to fold.
            text = text.lower()
            if not _HINT_DOMAIN_RE.match(text):
                raise ValueError(
                    f"{name} entries must be plain hostnames (got {entry!r}); no scheme, no "
                    "path, no port"
                )
        out.append(text)
    return out


def _require_country(value: Any) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str) or not _HINT_COUNTRY_RE.match(value):
        raise ValueError(
            f"market_country must be two UPPERCASE letters (ISO-3166-1 alpha-2) or None, got "
            f"{value!r}"
        )
    return value


#: `reap_agentic_purchases.consent_version` is `VARCHAR(32)` (migration 233), the same width as
#: `reap_agentic_buyer_refs.consent_version` (227) and the same cap
#: `routes.agent_commerce_reap._CONSENT_VERSION_MAX_CHARS` applies before it binds. Enforced
#: HERE as well, because a value past the column's width is a driver error on one dialect and a
#: silent truncation on the other — and A TRUNCATED VERSION TAG NAMES A DIFFERENT VERSION, which
#: is the one thing this column exists to get right.
_CONSENT_VERSION_MAX_CHARS = 32

#: The unicode categories that are not printable text. The SAME set
#: `routes.agent_commerce_reap._UNPRINTABLE` names, and it is defined once here because
#: `require_consent_version` below is the one function all three layers call.
_CONSENT_UNPRINTABLE = frozenset({"Cc", "Cf", "Cs", "Co", "Cn"})


def require_consent_version(value: Any, *, required: bool = False) -> Optional[str]:
    """THE ONE CONSENT-TAG VALIDATOR ON THIS RAIL. Returns the stripped tag, or None.

    ── WHY THIS IS EXPORTED, AND WHY IT LIVES IN THE STORAGE LAYER ──────────────────────────

    `routes.agent_commerce_reap` and `services.reap_agentic_purchase` IMPORT THIS FUNCTION and
    call it. They do not re-implement it, and they do not each keep "the same three checks
    spelled the same way" — which is what they used to do, and which was WRONG IN PRODUCTION.

    The three copies had drifted. The route and this module tested unicode CATEGORY membership
    (`{Cc,Cf,Cs,Co,Cn}`); the service used `str.isprintable()`, which is additionally False for
    every `Zs` except U+0020 and for U+2028/U+2029. So a tag containing a non-breaking space, an
    ideographic space or a line separator was ACCEPTED by the route, which WROTE it onto the
    buyer-ref row, and then REFUSED by the service, which raised `consent_required` after the
    consent had already been recorded. Measured end to end on Postgres: `buyer_refs = 1`,
    `purchases = 0`. That is precisely the failure three copies existed to prevent, and prose in
    three files saying they agreed did not make them agree.

    So the rule is not "keep them in step"; it is that THERE IS ONLY ONE OF THEM. It lives here
    because this module is the SINK — the value ends in a column of this module's table — and
    because the ledger imports nothing route-side, so both callers can reach it without a cycle.
    `tests/test_reap_agentic_ledger.py` asserts BY IDENTITY that the route's and the service's
    names ARE this function object, which is what makes a re-implementation impossible rather
    than merely discouraged.

    ── WHAT IS CHECKED ──────────────────────────────────────────────────────────────────────

    A string, non-empty after `.strip()`, at most `_CONSENT_VERSION_MAX_CHARS`, and carrying no
    character in `_CONSENT_UNPRINTABLE`. In that order, so the message names the real problem.

    NOT MATCHED AGAINST AN ALLOWLIST, and there must never be one: the wording is the owner's, it
    changes without a deploy, and a backend that refused an unrecognised tag would reject the
    NEWEST consent — the strongest one — the moment the door shipped it and before we had.

    ── `required` ───────────────────────────────────────────────────────────────────────────

    `required=False` (the default, and what `create_purchase` passes): `None` means "no consent
    on this row" and comes back as None. The column is nullable because rows opened before
    migration 233 exist, and a storage layer is the wrong place for the rail's policy.

    `required=True` (what the route and the service pass): `None` is refused like a blank. That
    is the rail's actual policy — every purchase opened from today on carries a consent — and it
    belongs at the two doors rather than in the column.

    A BLANK STRING IS NEVER None, under either flag. `""` and `"   "` are a caller that meant to
    send a tag and sent nothing; storing them as NULL would make them indistinguishable from a
    pre-233 row, which is the one distinction this column exists for.

    ── WHAT IT RAISES ───────────────────────────────────────────────────────────────────────

    `ValueError`, always, with a message that names the FIELD and the RULE and never the value —
    an unprintable character in an error message is an unprintable character in a log line. Each
    caller maps it to its own vocabulary: the route and the service to
    `PurchaseRefused("consent_required")`, `create_purchase` by letting it out as the ValueError
    its other validators raise. One rule, three exception vocabularies, no second opinion about
    what a tag may contain.
    """
    if value is None:
        if required:
            raise ValueError("consent_version is required")
        return None
    if not isinstance(value, str):
        # A non-string never reaches this from the route — pydantic types the field and refuses
        # one as a malformed body — but it does reach it from a direct call, and `str(123)`
        # would have stored "123" as a consent somebody gave.
        raise ValueError(
            f"consent_version must be a string or None (got {type(value).__name__})"
        )
    text = value.strip()
    if not text:
        raise ValueError(
            "consent_version must not be blank — pass None for a row with no recorded consent, "
            "which is not the same thing"
        )
    if len(text) > _CONSENT_VERSION_MAX_CHARS:
        raise ValueError(
            f"consent_version must be at most {_CONSENT_VERSION_MAX_CHARS} characters (got "
            f"{len(text)}); a truncated version tag names a different version"
        )
    if any(unicodedata.category(ch) in _CONSENT_UNPRINTABLE for ch in text):
        # THE VALUE IS NOT NAMED. A NUL here would otherwise reach an asyncpg bind as an
        # untranslatable-character error naming a parameter index, and be stored happily by
        # SQLite — two wrong answers for one bad input.
        raise ValueError("consent_version contains characters that are not printable")
    return text


def _require_consented_at(value: Any, *, consent_version: Optional[str]) -> Optional[datetime]:
    """When the consent named by `consent_version` was in force for THIS purchase.

    DEFAULTED, NOT REQUIRED. A caller that passes a version and no timestamp gets `now()` — the
    moment the purchase is opened, which is when the tag was in force by construction. The two
    always travel together: a timestamp with no version would be a moment attached to nothing,
    and it is refused.

    CLIENT-SIDE `now()`, WHICH IS A DEPARTURE FROM PROPERTY 4 IN THE HEADER AND IS DELIBERATE.
    Every CUTOFF in this module is computed server-side because a clock that disagrees with the
    database turns a comparison into a wrong answer. This value is never compared to a server
    clock — nothing sweeps on it, nothing polls on it — so what matters instead is that it can be
    made to match the `consented_at` the route writes on the buyer-ref row in the same request.
    `_bind_dt` makes it timezone-aware UTC on both engines, so the naive-datetime trap that
    property 4 is really about cannot be reached from here.
    """
    if value is None:
        return datetime.now(timezone.utc) if consent_version else None
    if not isinstance(value, datetime):
        raise ValueError(
            f"consented_at must be a datetime or None (got {type(value).__name__} {value!r})"
        )
    if consent_version is None:
        raise ValueError(
            "consented_at was given without a consent_version — a moment attached to no version "
            "records nothing"
        )
    if value.tzinfo is None:
        # REFUSED, NOT ASSUMED UTC, unlike `_bind_dt`'s rule for the poller's clocks. Those are
        # internal values this rail computes; this one is EVIDENCE about a human act, and a
        # timestamp read eight hours off is evidence of the wrong moment. `_bind_dt` would
        # silently repair it; the caller is told instead.
        raise ValueError(
            "consented_at must be timezone-aware — a naive datetime binds with the client "
            "process timezone and would record the wrong moment"
        )
    return value


def _require_error_code(value: Any) -> Optional[str]:
    """Validate a `last_error_code` on its way into the column, or None for "do not write one".

    REFUSES RATHER THAN TRUNCATES OR FOLDS. This value is written by a poller and read by a human
    deciding why a purchase stalled, so the two failure modes to avoid are a code that is silently
    a different code (case-folded, truncated at 64) and a code that is a sentence. A ValueError
    names the offending value at the call site that produced it, which is the only place the real
    vocabulary can be fixed.

    THE CALLER'S OBLIGATION, STATED HERE BECAUSE IT IS NOT OBVIOUS: the pattern is LOWERCASE.
    services/reap_agentic_purchase.py builds codes like `transport_error:ReadTimeout` by
    appending an httpx exception TYPE name, and passes partner codes through unfolded — both are
    refused here. That caller must lower-case what it hands to `release_claim`.
    """
    if value is None:
        return None
    if not isinstance(value, str) or not _ERROR_CODE_RE.match(value):
        raise ValueError(
            f"last_error_code must match {_ERROR_CODE_RE.pattern} (lowercase, at most 64 "
            f"characters), got {value!r}"
        )
    return value


def _require_item_source(
    item_source: Any,
    cart_url: Any,
    *,
    click_id: Optional[str],
    merchant_domain: Optional[str],
    market_country: Optional[str],
) -> Optional[str]:
    """Enforce the item-source PAIRING and return the URL to store (canonical), or None.

    reap_variant — MUST NOT carry a URL. Every caller before mig 229 lands here with the
                   defaults and gets None back, which is what makes those callers unchanged.
    cart_link    — MUST carry a URL, and the URL must pass `services.reap_cart_link` against
                   THIS ROW's click id, merchant domain and market: the one cart line, our click
                   attribute carrying `click_id`, the market pinned by `country=market_country`,
                   on the shop's own host. What is stored is the validator's CANONICAL form.

    THE MESSAGE NEVER CONTAINS THE URL. A refused URL may carry the very `checkout[...]` PII it
    was refused for, and a ValueError message is a thing that gets logged and re-raised; the
    validator's reason code is a fixed vocabulary word and says enough.
    """
    if not isinstance(item_source, str) or item_source not in ITEM_SOURCES:
        raise ValueError(f"item_source must be one of {sorted(ITEM_SOURCES)}")
    if item_source == "reap_variant":
        if cart_url is not None:
            raise ValueError("a reap_variant purchase must not carry a cart_url")
        return None
    if cart_url is None:
        raise ValueError("a cart_link purchase requires a cart_url")
    reason = cart_link_refusal(
        cart_url, click_id=click_id, shop_domain=merchant_domain, market=market_country
    )
    if reason is not None:
        raise ValueError(f"cart_url refused: {reason}")
    canonical = validate_cart_link(
        cart_url, click_id=click_id, shop_domain=merchant_domain, market=market_country
    )
    if canonical is None:  # pragma: no cover — the refusal above is the same predicate
        raise ValueError("cart_url refused")
    return canonical


def _decode_dt(value: Any) -> Any:
    """Postgres hands back a datetime; SQLite hands back the text it stored. Out of here it is a
    timezone-AWARE UTC datetime on both, so no caller and no test has to know which engine it is
    talking to."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str):
        text = value.strip().replace("T", " ")
        for fmt in (_SQLITE_TS_FORMAT, "%Y-%m-%d %H:%M:%S.%f"):
            try:
                return datetime.strptime(text, fmt).replace(tzinfo=timezone.utc)
            except ValueError:
                continue
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return value
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return value


def _normalize_row(row: Any, ts_columns: Sequence[str]) -> Optional[Dict[str, Any]]:
    """One shape out, whatever the engine put in. jsonb columns come back as dict/list and
    timestamps as timezone-aware UTC datetimes on BOTH dialects — otherwise every caller would
    carry its own dialect branch, and the SQLite tests would prove nothing about Postgres."""
    if row is None:
        return None
    out = dict(row)
    for column in _JSON_COLUMNS:
        if column in out:
            out[column] = _decode_json(out[column])
    for column in ts_columns:
        if column in out:
            out[column] = _decode_dt(out[column])
    # SQLite hands a BOOLEAN back as 0/1; one shape out on both engines (mig 247).
    if out.get("tax_included") is not None:
        out["tax_included"] = bool(out["tax_included"])
    if out.get("preflight_tax_included") is not None:  # mig 258, the same rule
        out["preflight_tax_included"] = bool(out["preflight_tax_included"])
    return out


def _is_unique_violation(exc: BaseException) -> bool:
    """Is this exception a UNIQUE-constraint violation, on either driver?

    NEITHER DRIVER IS WRAPPED BY `databases` 0.7.0, so there is no one exception type to catch:
    asyncpg raises `asyncpg.exceptions.UniqueViolationError` and aiosqlite raises
    `sqlite3.IntegrityError`. Matched by SQLSTATE and by type rather than by importing asyncpg at
    module scope, which would make this module unimportable on a SQLite-only install.

    SQLAlchemy's `IntegrityError` is unwrapped too, for the paths where something does wrap.
    """
    seen = set()
    candidates = [exc]
    while candidates:
        current = candidates.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        # asyncpg: 23505 is unique_violation. Checked before the type name so a subclass or a
        # re-export cannot slip past.
        if getattr(current, "sqlstate", None) == "23505":
            return True
        if type(current).__name__ == "UniqueViolationError":
            return True
        if isinstance(current, sqlite3.IntegrityError) and "unique" in str(current).lower():
            return True
        for nested in (current.__cause__, current.__context__, getattr(current, "orig", None)):
            if isinstance(nested, BaseException):
                candidates.append(nested)
    return False


# EXACTLY what an owner-facing read may contain. AN ALLOWLIST, and the first cut of this was a
# denylist — which failed for the reason denylists fail: deleting "shipping_address" or
# "agent_user_ref_hash" from it left both suites entirely green, because the only content test
# intersected the view with the very set under test. A test that asks "is the view free of the
# things I currently call private?" cannot notice the definition of private shrinking.
#
# An allowlist inverts the default. A column added to the table later does NOT appear until
# somebody adds it here, and the test asserts the view's key set EQUALS a list written out
# independently in the test file — so the two have to be changed together, deliberately, by
# someone who looked at the new column.
#
# NOT HERE, AND WHY, since the absences are the point:
#   buyer_ref, agent_id, agent_user_ref_hash — identity we minted; the caller already knows who
#       it is, and buyer_ref is what we send Reap as owner.id.
#   buyer_email, shipping_address — PII. These are the columns the rail NULLs on terminal;
#       handing them back on every read before then is that same leak through another door.
#   enrollment_id, click_id, return_url — our plumbing.
#   reap_product_id, reap_variant_id, reap_quote_id, reap_checkout_id — EVIDENCE, never identity.
#       A substituted variant id handed out here would read as identity to everyone downstream.
#   queries_tried — our resolver's search terms.
#   attempts, next_poll_at, claimed_by, claimed_at — poller bookkeeping.
#   item_source, cart_url (mig 229) — how the quote is asked for, and the cart permalink itself.
#       cart_url carries our click id and the merchant's variant id; neither is the owner's
#       business, and "keep the allowlist minimal" decides item_source the same way.
#   accept_variant_labels, also_accept_domains, market_country — CATALOG assertions the caller
#       made. Not PII and not identity, so their absence here is the "keep the allowlist minimal"
#       argument rather than a confidentiality one: no owner-facing read has a use for its own
#       echoed input. They ARE returned by `get_purchase_for_owner(include_private=True)` and by
#       `get_purchase_internal`, which is the point of the column — this list governs the
#       REDACTED view, not what the row holds.
#
# HERE, AND WHY — consent_version, consented_at (mig 233). THE BUYER'S OWN CONSENT TAG IS THEIRS
# TO READ. Every other judgement on this list is "is this the owner's business?", and for a
# record of what the owner themselves accepted the answer is yes in a way it is for nothing else
# on the row: it names no person, it is not PII (which is why the terminal write leaves it while
# it NULLs the email and the address), it is not partner evidence, and it is not our plumbing —
# it is a version tag the owner's own door chose and sent us. An owner asking "what did I agree
# to when I opened this?" is asking about their own act, and a purchase view that could not
# answer it would be making the record less legible to the only person entitled to it. That is
# the argument that beats "keep the allowlist minimal" here and does not beat it for
# `market_country`: an echoed catalog hint tells the owner nothing they did not send; a consent
# tag tells them which of several versions was in force, which they may well not know.
#
# HERE, AND WHY — offer_code, offer_code_outcome, discount_minor, tax_included (mig 247). The
# outcome is the point: a code Reap refused is DROPPED and the purchase re-quoted without it, and
# the buyer must be told that before they approve a price that is not the one they expected. The
# code is echoed beside it while the purchase is in flight so "dropped" names which code; it is
# buyer-ENTERED, so the terminal write NULLs it with the email and the address, and only the
# outcome and the discount survive. `discount_minor` is what Reap took off, and `tax_included`
# says whether `tax_minor` is already inside the prices, next to the totals they explain.
#
# HERE, AND WHY — the price witness (mig 258, db/reap_price_witness.py). Facts about what Reap
# QUOTED for the owner's own purchase -- the confirmed totals of the buy-intent preflight, the
# merchant's live price when a quote disagreed with ours, and a corroborated lower price the
# purchase continued at -- so the door can say "price updated to $X" or show the confirmed total
# before the card page. None is PII, a partner id, or our plumbing (the witness's quote id is
# never stored at all). The route nests them (`preflight`, `live_price`, `price_rebound`) and
# emits each ONLY when it applies, so a row the dark dials never touched answers exactly as before.
PUBLIC_PURCHASE_COLUMNS = (
    "id",
    "state",
    "merchant_domain",
    "product_key",
    "variant_key",
    "product_name",
    "variant_title",
    "brand",
    "category",
    "quantity",
    "currency",
    "our_price_minor",
    "quoted_total_minor",
    "final_total_minor",
    "shipping_minor",
    "tax_minor",
    "tax_included",
    "hosted_url",
    "hosted_url_expires_at",
    "reap_quote_expires_at",
    "reap_order_id",
    "refusal_reason",
    "last_error_code",
    "consent_version",
    "consented_at",
    "offer_code",
    "offer_code_outcome",
    "discount_minor",
    "created_at",
    "updated_at",
    "terminal_at",
    "preflight_outcome",
    "preflight_error_code",
    "preflight_checked_at",
    "preflight_items_subtotal_minor",
    "preflight_shipping_minor",
    "preflight_tax_minor",
    "preflight_tax_included",
    "preflight_total_minor",
    "live_unit_price_minor",
    "live_items_subtotal_minor",
    "live_quoted_total_minor",
    "live_price_stage",
    "price_rebound_from_minor",
    "price_rebound_to_minor",
    "price_corroboration_source",
    "price_corroborated_at",
)


def public_purchase_view(row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Project a purchase row down to exactly `PUBLIC_PURCHASE_COLUMNS`.

    Keys absent from the row are absent from the view (a partial row projects to a partial view
    rather than to one padded with None), so this is safe to hand a row from any SELECT.
    """
    if row is None:
        return None
    view = {key: row[key] for key in PUBLIC_PURCHASE_COLUMNS if key in row}
    # THE TWO NAMES ARE CLEANED ON THE WAY OUT, not only on the way in. They are merchant-typed
    # display text, and a row written before the display rule existed (#2462) still holds
    # whatever the storefront sent -- a U+202E, a newline. This view is what GET, the list and an
    # idempotent replay all answer with, so all three agree with a fresh 202, whatever the row
    # was written under. The ROW is untouched: the variant lane's resolver matches on the stored
    # value, never on this projection.
    if "product_name" in view:
        view["product_name"] = clean_product_name(view["product_name"])
    if "variant_title" in view:
        view["variant_title"] = clean_variant_title(view["variant_title"])
    return view


def _purchase(row: Any) -> Optional[Dict[str, Any]]:
    return _normalize_row(row, _PURCHASE_TS_COLUMNS)


def _enrollment(row: Any) -> Optional[Dict[str, Any]]:
    return _normalize_row(row, _ENROLLMENT_TS_COLUMNS)


def new_purchase_id() -> str:
    return f"rp_{uuid.uuid4().hex[:24]}"


def new_enrollment_id() -> str:
    return f"re_{uuid.uuid4().hex[:24]}"


# ── purchases: create + read ─────────────────────────────────────────────────────────────────

_INSERT_PURCHASE_SQL = """
    INSERT INTO reap_agentic_purchases (
        id, buyer_ref, agent_id, agent_user_ref_hash, enrollment_id, state,
        merchant_domain, product_key, variant_key, product_name, variant_title,
        brand, category, quantity, currency, our_price_minor, click_id, return_url,
        queries_tried, next_poll_at, shipping_address, buyer_email,
        accept_variant_labels, also_accept_domains, market_country,
        dispatch_tracking_version, consent_version, consented_at, offer_code
    ) VALUES (
        :id, :buyer_ref, :agent_id, :agent_user_ref_hash, :enrollment_id, :state,
        :merchant_domain, :product_key, :variant_key, :product_name, :variant_title,
        :brand, :category, :quantity, :currency, :our_price_minor, :click_id, :return_url,
        CAST(:queries_tried AS JSONB), COALESCE(:next_poll_at, clock_timestamp()),
        CAST(:shipping_address AS JSONB),
        :buyer_email,
        CAST(:accept_variant_labels AS JSONB), CAST(:also_accept_domains AS JSONB),
        :market_country,
        1, :consent_version, :consented_at, :offer_code
    )
    RETURNING *
"""

_INSERT_PURCHASE_SQL_SQLITE = """
    INSERT INTO reap_agentic_purchases (
        id, buyer_ref, agent_id, agent_user_ref_hash, enrollment_id, state,
        merchant_domain, product_key, variant_key, product_name, variant_title,
        brand, category, quantity, currency, our_price_minor, click_id, return_url,
        queries_tried, next_poll_at, shipping_address, buyer_email,
        accept_variant_labels, also_accept_domains, market_country,
        dispatch_tracking_version, consent_version, consented_at, offer_code
    ) VALUES (
        :id, :buyer_ref, :agent_id, :agent_user_ref_hash, :enrollment_id, :state,
        :merchant_domain, :product_key, :variant_key, :product_name, :variant_title,
        :brand, :category, :quantity, :currency, :our_price_minor, :click_id, :return_url,
        :queries_tried, COALESCE(:next_poll_at, CURRENT_TIMESTAMP), :shipping_address,
        :buyer_email,
        :accept_variant_labels, :also_accept_domains, :market_country,
        1, :consent_version, :consented_at, :offer_code
    )
    RETURNING *
"""

# THE cart_link INSERT IS A SEPARATE STATEMENT because the two lanes write different columns:
# a reap_variant row must not name `item_source`/`cart_url` at all, so that a database where the
# mig-229 heal did not land (its try swallowed a failure) still opens reap_variant purchases —
# only a statement that NAMES those two can fail on their absence, and only the cart_link lane,
# dark behind its own dial, issues one.
#
# MIG 233 IS IN BOTH STATEMENTS AND THAT PROTECTION DOES NOT EXTEND TO IT, deliberately. The
# consent columns are on the LIVE lane as much as the dark one, and a database missing them must
# not quietly open purchases with no consent evidence: naming them here makes a missing mig-233
# heal an UndefinedColumn on the first purchase — loud, immediate, and before any money moves —
# rather than a silent NULL that reads as "a row from before 233" forever after. The down
# migration says the same thing from the other side.
#
# `item_source` is BOUND rather than written as the literal 'cart_link' so the PREPARE sweep
# plans it the way every other column is planned; the ledger has already refused any other value.
_INSERT_CART_LINK_PURCHASE_SQL = """
    INSERT INTO reap_agentic_purchases (
        id, buyer_ref, agent_id, agent_user_ref_hash, enrollment_id, state,
        merchant_domain, product_key, variant_key, product_name, variant_title,
        brand, category, quantity, currency, our_price_minor, click_id, return_url,
        queries_tried, next_poll_at, shipping_address, buyer_email,
        accept_variant_labels, also_accept_domains, market_country,
        dispatch_tracking_version, consent_version, consented_at, offer_code,
        item_source, cart_url
    ) VALUES (
        :id, :buyer_ref, :agent_id, :agent_user_ref_hash, :enrollment_id, :state,
        :merchant_domain, :product_key, :variant_key, :product_name, :variant_title,
        :brand, :category, :quantity, :currency, :our_price_minor, :click_id, :return_url,
        CAST(:queries_tried AS JSONB), COALESCE(:next_poll_at, clock_timestamp()),
        CAST(:shipping_address AS JSONB),
        :buyer_email,
        CAST(:accept_variant_labels AS JSONB), CAST(:also_accept_domains AS JSONB),
        :market_country,
        1, :consent_version, :consented_at, :offer_code,
        :item_source, :cart_url
    )
    RETURNING *
"""

_INSERT_CART_LINK_PURCHASE_SQL_SQLITE = """
    INSERT INTO reap_agentic_purchases (
        id, buyer_ref, agent_id, agent_user_ref_hash, enrollment_id, state,
        merchant_domain, product_key, variant_key, product_name, variant_title,
        brand, category, quantity, currency, our_price_minor, click_id, return_url,
        queries_tried, next_poll_at, shipping_address, buyer_email,
        accept_variant_labels, also_accept_domains, market_country,
        dispatch_tracking_version, consent_version, consented_at, offer_code,
        item_source, cart_url
    ) VALUES (
        :id, :buyer_ref, :agent_id, :agent_user_ref_hash, :enrollment_id, :state,
        :merchant_domain, :product_key, :variant_key, :product_name, :variant_title,
        :brand, :category, :quantity, :currency, :our_price_minor, :click_id, :return_url,
        :queries_tried, COALESCE(:next_poll_at, CURRENT_TIMESTAMP), :shipping_address,
        :buyer_email,
        :accept_variant_labels, :also_accept_domains, :market_country,
        1, :consent_version, :consented_at, :offer_code,
        :item_source, :cart_url
    )
    RETURNING *
"""

_SELECT_PURCHASE_SQL = """
    SELECT * FROM reap_agentic_purchases WHERE id = :id
"""

# THE OWNERSHIP CONJUNCT LIVES HERE, IN THE SQL — not in Python after the fetch. A filter applied
# after the read is a filter a later refactor can drop while every test that checks the returned
# value still passes, and the row has already been loaded into the process either way. In the
# statement, "not yours" and "does not exist" are the same answer and there is nothing to forget.
_SELECT_PURCHASE_FOR_OWNER_SQL = """
    SELECT * FROM reap_agentic_purchases
     WHERE id = :id
       AND agent_id = :agent_id
       AND agent_user_ref_hash = :agent_user_ref_hash
"""

_LIST_PURCHASES_FOR_OWNER_SQL = """
    SELECT * FROM reap_agentic_purchases
     WHERE agent_id = :agent_id
       AND agent_user_ref_hash = :agent_user_ref_hash
     ORDER BY created_at DESC, id DESC
     LIMIT :limit OFFSET :offset
"""


async def create_purchase(
    *,
    buyer_ref: str,
    agent_id: str,
    agent_user_ref_hash: str,
    enrollment_id: Optional[str] = None,
    state: str = "resolving",
    purchase_id: Optional[str] = None,
    merchant_domain: Optional[str] = None,
    product_key: Optional[str] = None,
    variant_key: Optional[str] = None,
    product_name: Optional[str] = None,
    variant_title: Optional[str] = None,
    brand: Optional[str] = None,
    category: Optional[str] = None,
    quantity: int = 1,
    currency: Optional[str] = None,
    our_price_minor: Optional[int] = None,
    click_id: Optional[str] = None,
    return_url: Optional[str] = None,
    queries_tried: Any = None,
    next_poll_at: Optional[datetime] = None,
    shipping_address: Any = None,
    buyer_email: Optional[str] = None,
    accept_variant_labels: Any = None,
    also_accept_domains: Any = None,
    market_country: Optional[str] = None,
    consent_version: Optional[str] = None,
    consented_at: Optional[datetime] = None,
    item_source: str = "reap_variant",
    cart_url: Optional[str] = None,
    offer_code: Optional[str] = None,
) -> Dict[str, Any]:
    """Open a purchase, always in 'resolving'. `buyer_ref` is the OPAQUE reference we send Reap
    as owner.id — never the global buyer id, which must not leave this system.

    ── THE THREE RESOLUTION HINTS (mig 225) ─────────────────────────────────────────────────

    `accept_variant_labels`, `also_accept_domains` and `market_country` are stated ONCE, here,
    and the resolver re-reads them on EVERY re-resolve. They are accepted at CREATE and nowhere
    else — they are not in `_TRANSITION_FIELDS`, so no poller step can revise them. That is the
    point: a hint is an assertion the CALLER made about what it is willing to buy, and a worker
    that could widen it mid-flight could widen it past what the buyer approved.

    They exist because `advance` runs in a DIFFERENT PROCESS from the call that opens the
    purchase, minutes later and possibly repeatedly: anything not in a column is gone by the time
    the resolve happens. services/reap_agentic_purchase.py (PR #2204) refuses a purchase carrying
    the two lists today, with `resolution_hints_not_persistable`, precisely because migration 224
    had nowhere to keep them.

    VALIDATED HERE AS WELL AS AT THE SERVICE. These are the one class of input on this rail whose
    job is to WIDEN what a resolver accepts, so a malformed one does not fail loudly — it widens
    the match by more than the caller meant. See `_require_hint_list`. `None` and `[]` both store
    NULL: "no hints" has one spelling in the column.

    A PURCHASE CANNOT BE CREATED IN ANY OTHER STATE, AND THAT IS THE FIX FOR A REAL DEFECT. This
    used to accept any state in the vocabulary, including the four terminal ones — and creating
    directly in a terminal state produced a row that KEPT shipping_address and buyer_email and
    never stamped terminal_at, because the PII rule lives in the transition statement and a
    create is not a transition. "The resolve failed instantly, record it and stop" is exactly the
    shape the next package will want, and it would have written the buyer's address into a
    permanently-terminal row.

    The replacement is not a reminder, it is an impossibility: an instant refusal is
    `create_purchase(...)` followed by `transition(..., to_state='refused')`, which nulls the PII
    because every terminal write goes through the one statement that does. The `state` parameter
    is kept rather than deleted so the refusal names what happened.

    EMPTY OWNERSHIP IS ALSO REFUSED. A row whose agent_id or agent_user_ref_hash is None or blank
    is invisible to `get_purchase_for_owner` (NULL = NULL is NULL) — its owner could never read
    it back — and "" is a bucket that two unrelated callers would silently share.

    ── THE ITEM SOURCE (mig 229) ────────────────────────────────────────────────────────────

    `item_source='reap_variant'` with `cart_url=None` is the default and is every caller before
    mig 229: same checks, same statement, same row. `item_source='cart_link'` REQUIRES a
    `cart_url`, and the URL is validated HERE against this row's `click_id`, `merchant_domain`
    and `market_country` (see `_require_item_source`) — before the INSERT, so a refused URL
    leaves no row, and a `checkout[...]` URL carrying buyer PII can never be stored. Both
    columns are create-only: neither is in `_TRANSITION_FIELDS`.

    ── THE CONSENT (mig 233) ────────────────────────────────────────────────────────────────

    `consent_version` is the version tag of the terms that was in force WHEN THIS PURCHASE WAS
    OPENED, and `consented_at` is when. Both are CREATE-ONLY in the strongest sense available
    here: they are not in `_TRANSITION_FIELDS`, so no poller step can revise them, and the
    transition statement that NULLs `shipping_address` and `buyer_email` on a terminal state does
    not name them, so a completed purchase keeps its consent and keeps none of the PII.

    NOT ENFORCED HERE, AND THAT IS NOT AN OVERSIGHT. `None` is accepted, because the column is
    nullable for the rows this rail opened before migration 233 and because a storage layer is
    the wrong place for the rail's policy. The requirement lives one layer up:
    `services.reap_agentic_purchase.start_purchase` refuses `consent_required` on BOTH lanes,
    before the INSERT, so nothing opened from today on arrives here without one. What IS enforced
    here is the SHAPE — through `require_consent_version`, which is THE SAME FUNCTION OBJECT the
    route and the service call. Not "the same rule spelled the same way": the same function, so
    this call cannot refuse a tag the route already wrote onto the buyer-ref row in the same
    request. Its docstring records the production divergence that three copies produced.

    `consented_at` DEFAULTS TO `now()` WHEN A VERSION IS GIVEN, and is refused without one. The
    default is what makes the pair agree with the refs row the route writes in the same request,
    to within the milliseconds between the two statements.
    """
    if state != "resolving":
        raise ValueError(
            f"a purchase may only be created in 'resolving' (got {state!r}). To record an "
            "instant refusal, create it and then transition it — the terminal write is what "
            "nulls shipping_address and buyer_email, and a create does not."
        )
    for name, value in (
        ("buyer_ref", buyer_ref),
        ("agent_id", agent_id),
        ("agent_user_ref_hash", agent_user_ref_hash),
    ):
        if not (value or "").strip():
            raise ValueError(
                f"{name} is required and must not be blank — a purchase without it cannot be "
                "read back by its owner"
            )
    if int(quantity) <= 0:
        raise ValueError("quantity must be a positive integer")

    # BEFORE THE INSERT, so a refused hint leaves NO ROW AT ALL. A purchase created and then
    # rejected would be a 'resolving' row holding the buyer's address and email with nothing
    # scheduled to terminate it — the PII deadline only starts once the row exists.
    labels = _require_hint_list(
        accept_variant_labels,
        "accept_variant_labels",
        max_chars=_HINT_LABEL_MAX_CHARS,
        domains=False,
    )
    domains = _require_hint_list(
        also_accept_domains,
        "also_accept_domains",
        max_chars=_HINT_LABEL_MAX_CHARS,
        domains=True,
    )
    country = _require_country(market_country)
    # BEFORE THE INSERT, same rule as the hints above: a malformed consent tag must leave NO ROW.
    # A purchase written and then refused for its consent would be a 'resolving' row holding the
    # buyer's address and email with no consent evidence and nothing scheduled to terminate it.
    consent = require_consent_version(consent_version)
    consented = _require_consented_at(consented_at, consent_version=consent)
    # mig 247. THE SAME FUNCTION OBJECT the route and the service call -- one rule. Raises a
    # ValueError here (the ledger's one refusal type) rather than the client's request error.
    try:
        code = validate_offer_code(offer_code)
    except ReapRequestError as exc:
        raise ValueError(str(exc)) from None
    stored_cart_url = _require_item_source(
        item_source,
        cart_url,
        click_id=click_id,
        merchant_domain=merchant_domain,
        market_country=country,
    )

    values: Dict[str, Any] = {
        "id": purchase_id or new_purchase_id(),
        "buyer_ref": buyer_ref,
        "agent_id": agent_id,
        "agent_user_ref_hash": agent_user_ref_hash,
        "enrollment_id": enrollment_id,
        "state": state,
        "merchant_domain": merchant_domain,
        "product_key": product_key,
        "variant_key": variant_key,
        "product_name": product_name,
        "variant_title": variant_title,
        "brand": brand,
        "category": category,
        "quantity": int(quantity),
        "currency": currency,
        "our_price_minor": our_price_minor,
        "click_id": click_id,
        "return_url": return_url,
        "queries_tried": _bind_json(queries_tried),
        "next_poll_at": _bind_dt(next_poll_at),
        "shipping_address": _bind_json(shipping_address),
        "buyer_email": buyer_email,
        "accept_variant_labels": _bind_json(labels),
        "also_accept_domains": _bind_json(domains),
        "market_country": country,
        "consent_version": consent,
        "consented_at": _bind_dt(consented),
        "offer_code": code,
    }
    # THE BRANCH IS AT THE CALL SITE, not `sql = A if IS_POSTGRES else B` one line up. Both
    # forms read the same; only this one is visible to tests/test_repo_sql_prepare_postgres.py,
    # which resolves a `database.*` first argument when it is a module-level name but declines a
    # local bound to a conditional expression. Same shape as
    # db/product_quality_backfill_jobs.requeue_stale_quality_backfill_jobs.
    if item_source == "cart_link":
        values["item_source"] = item_source
        values["cart_url"] = stored_cart_url
        if IS_POSTGRES:
            row = await database.fetch_one(_INSERT_CART_LINK_PURCHASE_SQL, values)
        else:
            row = await database.fetch_one(_INSERT_CART_LINK_PURCHASE_SQL_SQLITE, values)
    elif IS_POSTGRES:
        row = await database.fetch_one(_INSERT_PURCHASE_SQL, values)
    else:
        row = await database.fetch_one(_INSERT_PURCHASE_SQL_SQLITE, values)
    created = _purchase(row)
    if created is None:  # pragma: no cover — an INSERT ... RETURNING that returns nothing
        raise RuntimeError("purchase insert returned no row")
    return created


async def get_purchase_internal(purchase_id: str) -> Optional[Dict[str, Any]]:
    """The UNSCOPED, UNREDACTED read. For internal callers — the poller, the webhook receiver —
    that already hold the id from our own storage and need the private columns to do their job.

    NAMED `_internal` AND ABSENT FROM `__all__` ON PURPOSE. It was `get_purchase`, which is the
    obvious name and therefore the one a route author reaches for; the difference between it and
    `get_purchase_for_owner` is the entire access-control story on this rail, and a name that
    does not say so is a trap. The suffix is the only thing that makes the wrong call look wrong
    at the call site.
    """
    return _purchase(await database.fetch_one(_SELECT_PURCHASE_SQL, {"id": purchase_id}))


async def get_purchase_for_owner(
    purchase_id: str,
    agent_id: str,
    agent_user_ref_hash: str,
    *,
    include_private: bool = False,
) -> Optional[Dict[str, Any]]:
    """The read every agent-facing route makes. None when the purchase is someone else's — the
    SAME answer as when it does not exist, so the endpoint cannot be used to probe for ids.

    REDACTED BY DEFAULT. `include_private=False` runs the row through `public_purchase_view`,
    which strips the PII and the internals. The default is the safe one because the caller who
    forgets to think about it is a route, and the failure of forgetting is a leak; an internal
    caller that genuinely needs the private columns has to say so, and that word is greppable.
    """
    row = _purchase(
        await database.fetch_one(
            _SELECT_PURCHASE_FOR_OWNER_SQL,
            {
                "id": purchase_id,
                "agent_id": agent_id,
                "agent_user_ref_hash": agent_user_ref_hash,
            },
        )
    )
    return row if include_private else public_purchase_view(row)


# THE CARD A BOUND CHECKOUT PAYS WITH, for the AgenPas buyer page ("Visa ending 4242"). Only the two
# attributes migration 224 lets the enrollment table hold, and only for a purchase whose checkout EXISTS
# and was dispatched under the journal (dispatch_tracking_version 1): `reap_continuation.begin_dispatch`
# writes the enrollment it dispatches with onto the row (`enrollment_id=:enrollment_row`), atomically with
# the journal's `started` event and BEFORE the create, and the create names exactly that enrollment
# (`POST /agentic/checkouts`: quoteId, enrollmentId, presentation). So on such a row `enrollment_id` IS the
# card the checkout is bound to. Before the checkout (resolving, needs_enrollment, quoting) no card is bound
# yet, and a legacy row (no journal) cannot show which card its create used: neither has a card here. The
# enrollment must be the same buyer's. Scoped like `get_purchase_for_owner` (agent AND agent user).
_SELECT_PAYMENT_CARD_FOR_OWNER_SQL = """
    SELECT e.card_network, e.card_last4
      FROM reap_agentic_purchases p
      JOIN reap_agentic_enrollments e
        ON e.id = p.enrollment_id
       AND e.buyer_ref = p.buyer_ref
     WHERE p.id = :id
       AND p.agent_id = :agent_id
       AND p.agent_user_ref_hash = :agent_user_ref_hash
       AND p.state IN ('awaiting_approval', 'processing', 'completed')
       AND p.reap_checkout_id IS NOT NULL
       AND p.checkout_dispatch_key IS NOT NULL
       AND p.dispatch_tracking_version = 1
"""

_RECORD_STATED_METHOD_SQL = """
    UPDATE reap_agentic_purchases SET stated_payment_method = :method WHERE id = :id AND state = 'resolving' RETURNING id
"""


async def record_stated_method(purchase_id: str, method: str) -> None:
    """What the agent said the buyer wants to pay with (migration 342), in the transaction that opens the purchase and
    never after. STATED, never the card that paid (the enrollment's `card_network`). Without the column it raises and
    the create rolls back: a purchase whose stated method was lost would skip the wrong-card rule."""
    if await database.fetch_val(_RECORD_STATED_METHOD_SQL, {"id": purchase_id, "method": method}) is None:
        raise RuntimeError("no purchase just opened to record the stated payment method on")


#: A network name as the buyer may see it: the partner's own word (`VISA`), a letter first, nothing else.
_CARD_NETWORK_RE = re.compile(r"^[A-Za-z][A-Za-z0-9 _-]{0,31}\Z")
_CARD_LAST4_RE = re.compile(r"^[0-9]{4}\Z")


async def get_payment_card_for_owner(
    purchase_id: str, agent_id: str, agent_user_ref_hash: str
) -> Optional[Dict[str, Any]]:
    """`{"network": str | None, "last4": "4242"}` for the card the purchase's checkout is bound to, or None.

    None when the purchase is not the owner's, has no bound checkout (see the statement above), is in any
    other state, or its enrollment holds no four-digit last4. A network that is not a plain name is dropped
    (`network: None`; the page then says "Card"). Writes nothing."""
    row = await database.fetch_one(
        _SELECT_PAYMENT_CARD_FOR_OWNER_SQL,
        {"id": purchase_id, "agent_id": agent_id, "agent_user_ref_hash": agent_user_ref_hash},
    )
    if row is None:
        return None
    last4 = str(row["card_last4"] or "").strip()
    if not _CARD_LAST4_RE.match(last4):
        return None
    network = str(row["card_network"] or "").strip()
    return {"network": network if _CARD_NETWORK_RE.match(network) else None, "last4": last4}


async def list_purchases_for_owner(
    agent_id: str,
    agent_user_ref_hash: str,
    *,
    limit: int = 50,
    offset: int = 0,
    include_private: bool = False,
) -> List[Dict[str, Any]]:
    """Owner-scoped history, newest first. The conjunct is the same one `get_purchase_for_owner`
    uses and for the same reason — a list endpoint that leaks is a worse leak than a get, and so
    is the redaction default."""
    rows = await database.fetch_all(
        _LIST_PURCHASES_FOR_OWNER_SQL,
        {
            "agent_id": agent_id,
            "agent_user_ref_hash": agent_user_ref_hash,
            "limit": max(1, min(500, int(limit))),
            "offset": max(0, int(offset)),
        },
    )
    out = [r for r in (_purchase(row) for row in rows) if r is not None]
    if include_private:
        return out
    return [view for view in (public_purchase_view(r) for r in out) if view is not None]


# ── purchases: the conditional advance ───────────────────────────────────────────────────────


# THE ADVANCE, WRITTEN OUT PER DIALECT AS MODULE-LEVEL CONSTANTS.
#
# WHY NOT ONE TEMPLATE WITH A HELPER. These two statements differ in exactly three CASTs and the
# duplication is real, but a `_build_transition_sql(json_cast=...)` call bound to a module-level
# name is INVISIBLE to tests/test_repo_sql_prepare_postgres.py: that sweep resolves a
# `database.*` first argument only when it is a literal or a module-level name bound to one, and
# "a helper call returning SQL" is its own counted blind spot there. Written out, both statements
# are collected and PREPAREd against the real schema; generated, neither is, and the whole
# advance path on this rail would ship unplanned. That is the #1588 shape, so duplication wins.
#
# WHY THE `state IN` LIST IS NINE FIXED BINDS. `from_states` is caller-chosen, and an IN list
# sized to it would have to be built at call time — the same blind spot. Nine is the number of
# states in the machine, so a fixed-width list can never overflow, and `transition` pads a short
# set by repeating its first element, which cannot widen the match.
#
# WHY `:to_state` AND `:to_state_probe` CARRY THE SAME STRING. One is bound only as an assigned
# value, the other only inside comparisons. A single bind used both ways gets two deduced types
# and Postgres refuses the entire statement with AmbiguousParameter — see the note at the top of
# db/agent_card_auth_decisions.py.
#
# WHY THE jsonb COALESCE CASTS BOTH ARMS. The column is jsonb wherever migration 224 or the
# schema-guard self-heal built it, but Postgres has no implicit json<->jsonb coercion, so
# `COALESCE(CAST(:x AS JSONB), queries_tried)` is unplannable if the column ever lands as json.
# Casting both arms is correct under either declaration. On SQLite the cast MUST NOT be there:
# SQLite resolves the unknown type name JSONB to NUMERIC affinity and silently stores 0.
#
# WHY THE PII NULLING IS IN THIS STATEMENT AND NOT A SECOND ONE. A purchase that reaches a
# terminal state must not still carry the buyer's address and email. The only version of that
# rule which cannot be skipped by a crash, a retry, or a caller who forgot is the one that is
# part of the same write that makes the state terminal.
#
# WHY `last_error_code` IS THE ONE COLUMN WHOSE COALESCE IS CONDITIONAL. Everywhere else in this
# statement, None means "leave this column alone", and that is right for a column that accumulates
# what we know. It is WRONG on the last error once the purchase is FINISHED, because the column
# then stops meaning "the most recent thing that went wrong" and starts meaning "why this purchase
# ended" — and a retry that eventually SUCCEEDS would carry the failed attempt's code into a
# 'completed' row. Measured on the caller: a purchase that failed one `processing` poll with
# `completed_without_order_id` (or any transport code), then completed cleanly on the next, landed
# in 'completed' still carrying the stale code, and every reader of that row would have said the
# order had a problem it did not have.
#
# So the rule is: TERMINAL TARGET -> the bind is written straight through, so None CLEARS and an
# explicit code STAYS (which is how 'failed' and 'refused' say why). NON-TERMINAL target -> the
# ordinary COALESCE, because a step in flight that reports nothing must not erase the last thing
# that did go wrong. `release_claim` keeps its unconditional COALESCE for that same reason: a
# release is never terminal.
#
# `:last_error_code` APPEARS TWICE HERE AND THAT IS SAFE, unlike `:to_state`/`:to_state_probe`.
# Both occurrences are VALUE positions of the same column type, so Postgres deduces one type for
# them; the split that statement needs is between a value being assigned and a value being
# compared, which is not what this is. The PREPARE gate is what actually confirms it.
# ── A ROW ENTERING 'quoting' CARRIES NO HOSTED LINK ────────────────────────────────────────
#
# `hosted_url` / `hosted_url_expires_at` are CLEARED on any transition INTO 'quoting', and that
# is a rule about the target state, not a field a caller remembers to pass. The link a row
# carries into 'quoting' can only be the ENROLLMENT page it just finished with (from
# 'needs_enrollment') or nothing (from 'resolving'); the approval page does not exist until
# 'awaiting_approval' writes it. Keeping the spent enrollment link made the row say something
# false — a live-looking page and an expiry belonging to a state the purchase had left — and an
# expiry is exactly what `expire_overdue_purchases` acts on. `transition` REFUSES a caller that
# passes either field with to_state='quoting', so the CASE never silently drops a value.
#
_TRANSITION_SQL = """
    UPDATE reap_agentic_purchases
       SET state = :to_state,
           enrollment_id = COALESCE(:enrollment_id, enrollment_id),
           merchant_domain = COALESCE(:merchant_domain, merchant_domain),
           product_key = COALESCE(:product_key, product_key),
           variant_key = COALESCE(:variant_key, variant_key),
           product_name = COALESCE(:product_name, product_name),
           variant_title = COALESCE(:variant_title, variant_title),
           brand = COALESCE(:brand, brand),
           category = COALESCE(:category, category),
           quantity = COALESCE(:quantity, quantity),
           currency = COALESCE(:currency, currency),
           our_price_minor = COALESCE(:our_price_minor, our_price_minor),
           click_id = COALESCE(:click_id, click_id),
           return_url = COALESCE(:return_url, return_url),
           reap_product_id = COALESCE(:reap_product_id, reap_product_id),
           reap_variant_id = COALESCE(:reap_variant_id, reap_variant_id),
           reap_quote_id = COALESCE(:reap_quote_id, reap_quote_id),
           reap_quote_expires_at = COALESCE(:reap_quote_expires_at, reap_quote_expires_at),
           reap_checkout_id = COALESCE(:reap_checkout_id, reap_checkout_id),
           reap_order_id = COALESCE(:reap_order_id, reap_order_id),
           quoted_total_minor = COALESCE(:quoted_total_minor, quoted_total_minor),
           final_total_minor = COALESCE(:final_total_minor, final_total_minor),
           shipping_minor = COALESCE(:shipping_minor, shipping_minor),
           tax_minor = COALESCE(:tax_minor, tax_minor),
           tax_included = COALESCE(:tax_included, tax_included),
           offer_code_outcome = COALESCE(:offer_code_outcome, offer_code_outcome),
           discount_minor = COALESCE(:discount_minor, discount_minor),
           hosted_url = CASE WHEN :to_state_probe = 'quoting'
                THEN NULL ELSE COALESCE(:hosted_url, hosted_url) END,
           hosted_url_expires_at = CASE WHEN :to_state_probe = 'quoting'
                THEN NULL ELSE COALESCE(:hosted_url_expires_at, hosted_url_expires_at) END,
           refusal_reason = COALESCE(:refusal_reason, refusal_reason),
           queries_tried = COALESCE(CAST(:queries_tried AS JSONB), CAST(queries_tried AS JSONB)),
           last_error_code = CASE WHEN :to_state_probe IN ('completed', 'failed', 'refused', 'expired')
                THEN :last_error_code ELSE COALESCE(:last_error_code, last_error_code) END,
           next_poll_at = COALESCE(:next_poll_at, next_poll_at),
           shipping_address = CASE WHEN :to_state_probe IN ('completed', 'failed', 'refused', 'expired')
                THEN NULL ELSE COALESCE(CAST(:shipping_address AS JSONB), CAST(shipping_address AS JSONB)) END,
           buyer_email = CASE WHEN :to_state_probe IN ('completed', 'failed', 'refused', 'expired')
                THEN NULL ELSE COALESCE(:buyer_email, buyer_email) END,
           offer_code = CASE WHEN :to_state_probe IN ('completed', 'failed', 'refused', 'expired')
                THEN NULL ELSE offer_code END,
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
       AND (:holder_unfenced = 1 OR claimed_by = :holder)
    RETURNING *
"""

_TRANSITION_SQL_SQLITE = """
    UPDATE reap_agentic_purchases
       SET state = :to_state,
           enrollment_id = COALESCE(:enrollment_id, enrollment_id),
           merchant_domain = COALESCE(:merchant_domain, merchant_domain),
           product_key = COALESCE(:product_key, product_key),
           variant_key = COALESCE(:variant_key, variant_key),
           product_name = COALESCE(:product_name, product_name),
           variant_title = COALESCE(:variant_title, variant_title),
           brand = COALESCE(:brand, brand),
           category = COALESCE(:category, category),
           quantity = COALESCE(:quantity, quantity),
           currency = COALESCE(:currency, currency),
           our_price_minor = COALESCE(:our_price_minor, our_price_minor),
           click_id = COALESCE(:click_id, click_id),
           return_url = COALESCE(:return_url, return_url),
           reap_product_id = COALESCE(:reap_product_id, reap_product_id),
           reap_variant_id = COALESCE(:reap_variant_id, reap_variant_id),
           reap_quote_id = COALESCE(:reap_quote_id, reap_quote_id),
           reap_quote_expires_at = COALESCE(:reap_quote_expires_at, reap_quote_expires_at),
           reap_checkout_id = COALESCE(:reap_checkout_id, reap_checkout_id),
           reap_order_id = COALESCE(:reap_order_id, reap_order_id),
           quoted_total_minor = COALESCE(:quoted_total_minor, quoted_total_minor),
           final_total_minor = COALESCE(:final_total_minor, final_total_minor),
           shipping_minor = COALESCE(:shipping_minor, shipping_minor),
           tax_minor = COALESCE(:tax_minor, tax_minor),
           tax_included = COALESCE(:tax_included, tax_included),
           offer_code_outcome = COALESCE(:offer_code_outcome, offer_code_outcome),
           discount_minor = COALESCE(:discount_minor, discount_minor),
           hosted_url = CASE WHEN :to_state_probe = 'quoting'
                THEN NULL ELSE COALESCE(:hosted_url, hosted_url) END,
           hosted_url_expires_at = CASE WHEN :to_state_probe = 'quoting'
                THEN NULL ELSE COALESCE(:hosted_url_expires_at, hosted_url_expires_at) END,
           refusal_reason = COALESCE(:refusal_reason, refusal_reason),
           queries_tried = COALESCE(:queries_tried, queries_tried),
           last_error_code = CASE WHEN :to_state_probe IN ('completed', 'failed', 'refused', 'expired')
                THEN :last_error_code ELSE COALESCE(:last_error_code, last_error_code) END,
           next_poll_at = COALESCE(:next_poll_at, next_poll_at),
           shipping_address = CASE WHEN :to_state_probe IN ('completed', 'failed', 'refused', 'expired')
                THEN NULL ELSE COALESCE(:shipping_address, shipping_address) END,
           buyer_email = CASE WHEN :to_state_probe IN ('completed', 'failed', 'refused', 'expired')
                THEN NULL ELSE COALESCE(:buyer_email, buyer_email) END,
           offer_code = CASE WHEN :to_state_probe IN ('completed', 'failed', 'refused', 'expired')
                THEN NULL ELSE offer_code END,
           claimed_by = CASE WHEN :to_state_probe IN ('completed', 'failed', 'refused', 'expired')
                THEN NULL ELSE claimed_by END,
           claimed_at = CASE WHEN :to_state_probe IN ('completed', 'failed', 'refused', 'expired')
                THEN NULL ELSE claimed_at END,
           terminal_at = CASE WHEN :to_state_probe IN ('completed', 'failed', 'refused', 'expired')
                THEN CURRENT_TIMESTAMP ELSE terminal_at END,
           state_entered_at = CURRENT_TIMESTAMP,
           updated_at = CURRENT_TIMESTAMP
     WHERE id = :id
       AND state IN (:from_0, :from_1, :from_2, :from_3, :from_4, :from_5, :from_6, :from_7, :from_8)
       AND (:holder_unfenced = 1 OR claimed_by = :holder)
    RETURNING *
"""


async def transition(
    purchase_id: str,
    *,
    from_states: Iterable[str],
    to_state: str,
    holder: Optional[str] = None,
    **fields: Any,
) -> Optional[Dict[str, Any]]:
    """Advance a purchase, atomically.

    Returns the NEW row, or None when the row was not in one of `from_states` — which is the
    concurrency guard, not an error. Two workers advancing the same purchase from the same state
    both issue this statement; exactly one gets a row back.

    ── `last_error_code` DOES NOT BEHAVE LIKE THE OTHER OPTIONAL FIELDS ─────────────────────

    For every other column here, passing None means "leave this alone". For `last_error_code`
    that holds only while the target state is NON-TERMINAL. On a TERMINAL target the value is
    written straight through:

        to_state terminal, last_error_code=None   -> the column is CLEARED
        to_state terminal, last_error_code='x'    -> 'x' is stored (how 'failed'/'refused' speak)
        to_state non-terminal, last_error_code=None -> the previous code is KEPT

    Because once a purchase is finished the column stops meaning "the last thing that went wrong"
    and starts meaning "why this purchase ended". Without the distinction a retry that eventually
    SUCCEEDS carries the failed attempt's code into a 'completed' row — measured on the caller: a
    `processing` poll that failed with `completed_without_order_id` and then completed cleanly
    landed in 'completed' still carrying that code, and every reader of the row would have
    believed the order had a problem it did not have.

    A caller that wants a terminal row to KEEP the code it already had must pass it explicitly.
    `release_claim` is unaffected and keeps its unconditional COALESCE — a release is never
    terminal.

    Raises ValueError for a pair ALLOWED_TRANSITIONS does not permit, before any SQL runs. The
    distinction matters: an illegal pair is a bug in the caller and must be loud, while a lost
    race is ordinary and must be quiet, and if both produced None the first would be retried
    forever instead of being fixed.

    ── `holder`: THE CLAIM FENCE ────────────────────────────────────────────────────────────

    With `holder` set, the statement also carries `AND claimed_by = :holder`, so a worker can
    only advance a purchase it still holds the lease on. Any poller caller wants
    `transition_as_holder`, which is that call with the fence made non-optional.

    THE INTERLEAVING THIS EXISTS FOR, reproduced on both dialects before it was closed: worker A
    claims a 'quoting' row and stalls. Its lease ages out and `requeue_stale_claims` frees it.
    Worker B claims the row, quotes it, and advances it to 'awaiting_approval'. A then wakes up
    holding nothing, calls `transition(from_states=['awaiting_approval'], to_state='processing',
    reap_checkout_id=…)` — and SUCCEEDS. The row lands in 'processing' carrying a checkout id
    minted by a worker that does not own it, which is a buyer being charged for the wrong
    checkout. Nothing in `from_states` can catch this: A's view of the STATE is correct, it is
    A's view of OWNERSHIP that is stale.

    `claimed_by` is deliberately NOT in `_TRANSITION_FIELDS`, so the poller cannot build this
    fence itself out of a field write — it has to come from here.

    A fenced call whose claim has moved on returns None, exactly like any other lost race, and
    the caller re-reads. `holder=None` leaves the statement unfenced, which is what the route
    that first creates a purchase needs — nothing holds a lease at that point.

    TWO BINDS, `:holder_unfenced` AND `:holder`, for one concept. A single nullable bind used as
    `(:holder IS NULL OR claimed_by = :holder)` is the same parameter deduced two ways, which is
    the AmbiguousParameter shape this file avoids everywhere else. `:holder_unfenced` is only
    ever compared against the integer literal 1 and `:holder` only ever against `claimed_by`, so
    each has exactly one deducible type.
    """
    if to_state not in PURCHASE_STATES:
        raise ValueError(f"unknown target state {to_state!r}")
    sources = [s for s in dict.fromkeys(from_states)]
    if not sources:
        raise ValueError("from_states must name at least one state")
    if len(sources) > _FROM_SLOTS:  # pragma: no cover — there are only _FROM_SLOTS states
        raise ValueError(f"from_states may name at most {_FROM_SLOTS} states")
    for source in sources:
        if source not in PURCHASE_STATES:
            raise ValueError(f"unknown source state {source!r}")
        if to_state not in ALLOWED_TRANSITIONS[source]:
            raise ValueError(
                f"illegal transition {source!r} -> {to_state!r}; "
                f"{source!r} permits {sorted(ALLOWED_TRANSITIONS[source]) or 'nothing'}"
            )

    unknown = [key for key in fields if key not in _TRANSITION_FIELDS]
    if unknown:
        raise TypeError(f"transition() got unexpected field(s): {', '.join(sorted(unknown))}")
    if to_state == "quoting" and any(
        fields.get(column) is not None for column in ("hosted_url", "hosted_url_expires_at")
    ):
        # The statement CLEARS both on the way into 'quoting' (see the note on _TRANSITION_SQL);
        # a caller passing one expects it stored, and a silently dropped write is the thing this
        # function refuses everywhere else.
        raise ValueError("a transition into 'quoting' clears the hosted link; do not pass one")
    _require_offer_code_outcome(fields.get("offer_code_outcome"))
    tax_included = fields.get("tax_included")
    if tax_included is not None and not isinstance(tax_included, bool):
        raise ValueError("tax_included must be a bool or None")
    discount = fields.get("discount_minor")
    if discount is not None and (
        isinstance(discount, bool) or not isinstance(discount, int) or discount < 0
    ):
        raise ValueError("discount_minor must be a non-negative int")

    if holder is not None:
        _require_worker_id(holder, "holder")

    values: Dict[str, Any] = {
        "id": purchase_id,
        "to_state": to_state,
        "to_state_probe": to_state,
        "holder": holder,
        "holder_unfenced": 1 if holder is None else 0,
    }
    # Pad the fixed-width IN list by repeating the first source. A repeat cannot widen the match,
    # and it keeps the statement a module-level constant — see _FROM_SLOTS.
    for index in range(_FROM_SLOTS):
        values[f"from_{index}"] = sources[index] if index < len(sources) else sources[0]
    for column in _TRANSITION_FIELDS:
        raw = fields.get(column)
        if column in _JSON_COLUMNS:
            values[column] = _bind_json(raw)
        else:
            values[column] = _bind_dt(raw)

    # Branch at the call site, not into a local — see the note in `create_purchase`.
    if IS_POSTGRES:
        return _purchase(await database.fetch_one(_TRANSITION_SQL, values))
    return _purchase(await database.fetch_one(_TRANSITION_SQL_SQLITE, values))


async def transition_as_holder(
    purchase_id: str,
    worker_id: str,
    *,
    from_states: Iterable[str],
    to_state: str,
    **fields: Any,
) -> Optional[Dict[str, Any]]:
    """THE FORM THE POLLER USES. `transition` with the claim fence made non-optional.

    Every advance a worker makes while holding a lease goes through here. `transition(holder=…)`
    is the same call; this exists so that the poller package never has to remember the keyword,
    and so that a code review can see an unfenced worker advance by its NAME rather than by a
    missing argument.

    Returns None when the lease has moved on — the worker stalled, its claim was requeued, and
    somebody else owns the row now. That is a lost race like any other: re-read and reconsider,
    do not retry blindly.

    NONE ALSO MEANS "A SWEEP GOT THERE FIRST". `expire_overdue_purchases` and
    `fail_exhausted_purchases` are UNFENCED bulk terminal writes: they take no holder, they can
    terminate a purchase this worker currently holds, and they clear the claim when they do. The
    worker finds out here, by getting None. So None is never a reason to retry the same write —
    it is always a reason to re-read the row and decide again.
    """
    _require_worker_id(worker_id, "worker_id")
    return await transition(
        purchase_id,
        from_states=from_states,
        to_state=to_state,
        holder=worker_id,
        **fields,
    )


# ── purchases: the poller's claim pair ───────────────────────────────────────────────────────

# THE CLAIM PAIR, house style (db/product_quality_backfill_jobs.py): a plain SELECT picks the
# next candidates, then ONE conditional UPDATE per candidate decides who actually got it. The
# SELECT is advisory — it can be stale by the time the UPDATE runs, and that is fine, because the
# conjuncts in the UPDATE are what make the claim exclusive. A second worker that read the same
# candidate gets no row back and moves on.
#
# THE UPDATE RE-CHECKS THE STATE, AND NOT ONLY THE LEASE. The SELECT and the UPDATE are two
# statements with a gap between them, and the row can go TERMINAL inside that gap: worker A's
# SELECT offers a due 'processing' row, worker B completes it, worker A's claim then lands. With
# only `claimed_by IS NULL` that claim SUCCEEDS and hands the poller a finished purchase to poll.
# It is also unrecoverable, because a dead pod's claim on a terminal row was invisible to the
# requeue's old state filter — measured, a 99999-second-old claim freed 0 rows. Both halves are
# fixed: the state conjunct below, and a requeue that no longer filters on state at all.
#
# THE SELECT STILL FILTERS `claimed_by IS NULL` EVEN THOUGH THE UPDATE RE-CHECKS IT. Dropping it
# leaves the claim correct and the poller wasteful: N workers would each fill their whole `limit`
# with candidates somebody else already holds, and take none of them.
#
# `clock_timestamp()` RATHER THAN `CURRENT_TIMESTAMP` ON POSTGRES — see property 6 in the module
# header. Every cutoff in this file reads the wall clock at the moment the statement runs, not
# the moment its transaction began.
_SELECT_DUE_PURCHASES_SQL = """
    SELECT id FROM reap_agentic_purchases
     WHERE state IN ('resolving', 'needs_enrollment', 'quoting', 'awaiting_approval', 'processing')
       AND claimed_by IS NULL
       AND next_poll_at IS NOT NULL
       AND next_poll_at <= clock_timestamp()
       AND (:reconciliation_only = 0 OR
            (state IN ('awaiting_approval', 'processing') AND reap_checkout_id IS NOT NULL)
            OR (state = 'needs_enrollment' AND enrollment_id IS NOT NULL))
       AND ((state = 'needs_enrollment' AND enrollment_id IS NOT NULL) OR CAST(:pilot_scope AS TEXT) IS NULL OR state NOT IN ('resolving', 'needs_enrollment', 'quoting') OR COALESCE((CAST(agent_id AS TEXT) IN (SELECT value FROM jsonb_array_elements_text(CAST(:pilot_scope AS jsonb)->'agent_ids')) AND CAST(CASE WHEN lower(substr(merchant_domain,1,4))='www.' THEN lower(substr(merchant_domain,5)) ELSE lower(merchant_domain) END AS TEXT) IN (SELECT value FROM jsonb_array_elements_text(CAST(:pilot_scope AS jsonb)->'merchant_domains')) AND CAST(market_country AS TEXT) IN (SELECT value FROM jsonb_array_elements_text(CAST(:pilot_scope AS jsonb)->'markets')) AND CAST(product_key AS TEXT) IN (SELECT value FROM jsonb_array_elements_text(CAST(:pilot_scope AS jsonb)->'product_keys')) AND CAST(quantity AS TEXT) IN (SELECT value FROM jsonb_array_elements_text(CAST(:pilot_scope AS jsonb)->'quantities')) AND (NOT jsonb_exists(CAST(:pilot_scope AS jsonb), 'variant_keys') OR (
                variant_key IN (SELECT value FROM jsonb_array_elements_text(CAST(:pilot_scope AS jsonb)->'variant_keys'))
                AND currency = CAST(:pilot_scope AS jsonb)->>'currency'
                AND quantity > 0 AND our_price_minor > 0
                AND our_price_minor <= CAST(CAST(:pilot_scope AS jsonb)->>'max_total_minor' AS BIGINT) / quantity))), FALSE))
     ORDER BY next_poll_at ASC, id ASC
     LIMIT :limit
"""

_SELECT_DUE_PURCHASES_SQL_SQLITE = """
    SELECT id FROM reap_agentic_purchases
     WHERE state IN ('resolving', 'needs_enrollment', 'quoting', 'awaiting_approval', 'processing')
       AND claimed_by IS NULL
       AND next_poll_at IS NOT NULL
       AND next_poll_at <= CURRENT_TIMESTAMP
       AND (:reconciliation_only = 0 OR
            (state IN ('awaiting_approval', 'processing') AND reap_checkout_id IS NOT NULL)
            OR (state = 'needs_enrollment' AND enrollment_id IS NOT NULL))
       AND ((state = 'needs_enrollment' AND enrollment_id IS NOT NULL) OR CAST(:pilot_scope AS TEXT) IS NULL OR state NOT IN ('resolving', 'needs_enrollment', 'quoting') OR COALESCE((agent_id IN (SELECT value FROM json_each(:pilot_scope, '$.agent_ids')) AND (CASE WHEN lower(substr(merchant_domain,1,4))='www.' THEN lower(substr(merchant_domain,5)) ELSE lower(merchant_domain) END) IN (SELECT value FROM json_each(:pilot_scope, '$.merchant_domains')) AND market_country IN (SELECT value FROM json_each(:pilot_scope, '$.markets')) AND product_key IN (SELECT value FROM json_each(:pilot_scope, '$.product_keys')) AND quantity IN (SELECT value FROM json_each(:pilot_scope, '$.quantities')) AND (json_type(:pilot_scope, '$.variant_keys') IS NULL OR (
                variant_key IN (SELECT value FROM json_each(:pilot_scope, '$.variant_keys'))
                AND currency = json_extract(:pilot_scope, '$.currency')
                AND quantity > 0 AND our_price_minor > 0
                AND our_price_minor <= json_extract(:pilot_scope, '$.max_total_minor') / quantity))), FALSE))
     ORDER BY next_poll_at ASC, id ASC
     LIMIT :limit
"""

# `attempts` COUNTS CLAIMS, AND ONLY WHERE A CLAIM MEANS WORK WAS TRIED.
#
# A purchase sitting in 'awaiting_approval' is waiting on a HUMAN — the buyer has the hosted page
# open, or has not opened it yet. Polled every 30 seconds for the hour a buyer might reasonably
# take, that is ~120 claims on a purchase where nothing has gone wrong at all, and
# `fail_exhausted_purchases` would kill it for being patient. Same for 'needs_enrollment', which
# waits on the buyer enrolling a card.
#
# So the counter is incremented only in the states where a claim means WE tried something:
# resolving, quoting, processing. The two waiting states are excluded here rather than left to
# the poller to compensate for by choosing `max_attempts` against its own poll cadence — that is
# a coupling between two packages that nothing would check. `expire_overdue_purchases` is what
# bounds the waiting states, on a clock rather than a counter, which is the right instrument for
# waiting on a person.
#
# ONE MORE WAIT ON A PERSON, IN 'resolving': a row the purchase service RELEASED with
# `last_error_code = 'enrollment_settling'` is holding because the buyer's pending enrollment
# link has just died and Reap may still turn it ACTIVE (it flips at or after the session's
# expiry; services/reap_agentic_purchase._decide_pending). That hold re-checks every 30 s for up
# to `MIN_LINK_LIFETIME_SECONDS + REAP_AGENTIC_ENROLLMENT_GRACE_SECONDS`, and counting it would
# fail the purchase `attempts_exhausted` BEFORE the grace ends once the grace dial is large
# (3600 s = 122 claims against a default ceiling of 50; review of #2483, P2-3). It is bounded on
# a clock instead — the service stops holding when the link's expiry + grace has passed — so the
# claim is exempt. Any other code on a 'resolving' row (a transport error, anything) counts.
_CLAIM_PURCHASE_SQL = """
    UPDATE reap_agentic_purchases
       SET claimed_by = :worker_id,
           claimed_at = clock_timestamp(),
           attempts = CASE WHEN state IN ('awaiting_approval', 'needs_enrollment')
                  OR last_error_code = 'contact_retention_elapsed' OR contact_purged_at IS NOT NULL OR checkout_dispatch_key IS NOT NULL
                  OR (state = 'resolving' AND last_error_code = 'enrollment_settling')
                THEN attempts ELSE attempts + 1 END,
           updated_at = clock_timestamp()
     WHERE id = :id
       AND claimed_by IS NULL
       AND state IN (
           'resolving', 'needs_enrollment', 'quoting', 'awaiting_approval', 'processing'
       )
       AND (:reconciliation_only = 0 OR
            (state IN ('awaiting_approval', 'processing') AND reap_checkout_id IS NOT NULL)
            OR (state = 'needs_enrollment' AND enrollment_id IS NOT NULL))
       AND ((state = 'needs_enrollment' AND enrollment_id IS NOT NULL) OR CAST(:pilot_scope AS TEXT) IS NULL OR state NOT IN ('resolving', 'needs_enrollment', 'quoting') OR COALESCE((CAST(agent_id AS TEXT) IN (SELECT value FROM jsonb_array_elements_text(CAST(:pilot_scope AS jsonb)->'agent_ids')) AND CAST(CASE WHEN lower(substr(merchant_domain,1,4))='www.' THEN lower(substr(merchant_domain,5)) ELSE lower(merchant_domain) END AS TEXT) IN (SELECT value FROM jsonb_array_elements_text(CAST(:pilot_scope AS jsonb)->'merchant_domains')) AND CAST(market_country AS TEXT) IN (SELECT value FROM jsonb_array_elements_text(CAST(:pilot_scope AS jsonb)->'markets')) AND CAST(product_key AS TEXT) IN (SELECT value FROM jsonb_array_elements_text(CAST(:pilot_scope AS jsonb)->'product_keys')) AND CAST(quantity AS TEXT) IN (SELECT value FROM jsonb_array_elements_text(CAST(:pilot_scope AS jsonb)->'quantities')) AND (NOT jsonb_exists(CAST(:pilot_scope AS jsonb), 'variant_keys') OR (
                variant_key IN (SELECT value FROM jsonb_array_elements_text(CAST(:pilot_scope AS jsonb)->'variant_keys'))
                AND currency = CAST(:pilot_scope AS jsonb)->>'currency'
                AND quantity > 0 AND our_price_minor > 0
                AND our_price_minor <= CAST(CAST(:pilot_scope AS jsonb)->>'max_total_minor' AS BIGINT) / quantity))), FALSE))
    RETURNING *
"""

_CLAIM_PURCHASE_SQL_SQLITE = """
    UPDATE reap_agentic_purchases
       SET claimed_by = :worker_id,
           claimed_at = CURRENT_TIMESTAMP,
           attempts = CASE WHEN state IN ('awaiting_approval', 'needs_enrollment')
                  OR last_error_code = 'contact_retention_elapsed' OR contact_purged_at IS NOT NULL OR checkout_dispatch_key IS NOT NULL
                  OR (state = 'resolving' AND last_error_code = 'enrollment_settling')
                THEN attempts ELSE attempts + 1 END,
           updated_at = CURRENT_TIMESTAMP
     WHERE id = :id
       AND claimed_by IS NULL
       AND state IN (
           'resolving', 'needs_enrollment', 'quoting', 'awaiting_approval', 'processing'
       )
       AND (:reconciliation_only = 0 OR
            (state IN ('awaiting_approval', 'processing') AND reap_checkout_id IS NOT NULL)
            OR (state = 'needs_enrollment' AND enrollment_id IS NOT NULL))
       AND ((state = 'needs_enrollment' AND enrollment_id IS NOT NULL) OR CAST(:pilot_scope AS TEXT) IS NULL OR state NOT IN ('resolving', 'needs_enrollment', 'quoting') OR COALESCE((agent_id IN (SELECT value FROM json_each(:pilot_scope, '$.agent_ids')) AND (CASE WHEN lower(substr(merchant_domain,1,4))='www.' THEN lower(substr(merchant_domain,5)) ELSE lower(merchant_domain) END) IN (SELECT value FROM json_each(:pilot_scope, '$.merchant_domains')) AND market_country IN (SELECT value FROM json_each(:pilot_scope, '$.markets')) AND product_key IN (SELECT value FROM json_each(:pilot_scope, '$.product_keys')) AND quantity IN (SELECT value FROM json_each(:pilot_scope, '$.quantities')) AND (json_type(:pilot_scope, '$.variant_keys') IS NULL OR (
                variant_key IN (SELECT value FROM json_each(:pilot_scope, '$.variant_keys'))
                AND currency = json_extract(:pilot_scope, '$.currency')
                AND quantity > 0 AND our_price_minor > 0
                AND our_price_minor <= json_extract(:pilot_scope, '$.max_total_minor') / quantity))), FALSE))
    RETURNING *
"""

# Releasing is conjunct on the WORKER, not just the id: a worker whose lease was already requeued
# and handed to somebody else must not be able to clear the new holder's claim on its way out.
# This is the SAME fence `transition`'s `holder=` applies — `claimed_by = :worker_id` in both,
# both answering None when the claim has moved on.
#
# ── `last_error_code` IS WRITTEN HERE, IN THE SAME CONDITIONAL UPDATE ────────────────────────
#
# A release is the ONLY way a step that made no progress ends, and until now it could not say
# WHY. The poller's alternative was a `transition` — but a held step has not changed state, so
# there is no legal edge to take, and inventing a self-edge to carry an error string would put a
# diagnostic in the statement that also stamps `state_entered_at` and nulls PII. So the code
# rides on the release.
#
# `COALESCE(:last_error_code, last_error_code)` and not a bare assignment: a release that passes
# nothing must LEAVE THE PREVIOUS CODE ALONE. The poller releases on every ordinary poll of a
# healthy row, and a bare assignment would erase the reason the row stalled on the very next
# uneventful tick — the value would only ever survive for one poll interval, which is the same as
# not storing it.
#
# ── `state_entered_at` IS NOT TOUCHED, AND THAT IS LOAD-BEARING ──────────────────────────────
#
# It is the PII deadline's clock (see `expire_overdue_purchases`), and it is deliberately a clock
# the poll loop CANNOT RESET: `updated_at` already moves on every claim, release and requeue, so a
# deadline measured from it never fires under a 30-second cadence. Measured, before that was
# fixed: a row aged 99999 seconds, then ONE ordinary claim+release, was not expired and kept the
# buyer's address and email. Adding `state_entered_at = clock_timestamp()` to these two statements
# would re-open exactly that hole from the other end, and it would look like a harmless
# consistency tidy-up. tests/test_reap_agentic_ledger.py::
# test_release_with_an_error_code_does_not_touch_state_entered_at is the mutant that kills it, on
# both dialects.
_RELEASE_CLAIM_SQL = """
    UPDATE reap_agentic_purchases
       SET claimed_by = NULL,
           claimed_at = NULL,
           next_poll_at = COALESCE(:next_poll_at, next_poll_at),
           last_error_code = COALESCE(:last_error_code, last_error_code),
           offer_code_outcome = COALESCE(:offer_code_outcome, offer_code_outcome),
           updated_at = clock_timestamp()
     WHERE id = :id
       AND claimed_by = :worker_id
    RETURNING *
"""

_RELEASE_CLAIM_SQL_SQLITE = """
    UPDATE reap_agentic_purchases
       SET claimed_by = NULL,
           claimed_at = NULL,
           next_poll_at = COALESCE(:next_poll_at, next_poll_at),
           last_error_code = COALESCE(:last_error_code, last_error_code),
           offer_code_outcome = COALESCE(:offer_code_outcome, offer_code_outcome),
           updated_at = CURRENT_TIMESTAMP
     WHERE id = :id
       AND claimed_by = :worker_id
    RETURNING *
"""

# `claimed_at < cutoff` RATHER THAN `<=`, AND THAT CHOICE IS NOT TESTED. A mutation to `<=` frees
# a lease at most one tick early on a lease of at least thirty seconds, and the only way to
# observe the difference is to land exactly on the boundary — which needs control of the server
# clock finer than either engine offers here (on SQLite the column is second-resolution text, so
# ties are possible but arrive only when the wall clock happens to cross a second mid-run). It is
# left untested deliberately: a test that could see it would be a test that fails on timing, and
# the properties that matter — a fresh lease survives, a long-expired one does not — are covered.
# Stated here rather than called "equivalent", which it is not: it is a difference too small to
# be worth a flaky test.
#
# THE CUTOFF IS COMPUTED BY THE SERVER. `clock_timestamp() - interval` binds no datetime at all,
# so it is correct whatever the client process's timezone is and whatever the column's
# declaration turned out to be — see property 4. A Python-bound cutoff was measured seven hours
# wrong on this driver.
#
# `RETURNING id` is what makes the count true on BOTH engines: without it, asyncpg answers None
# however many rows moved, and the caller's "requeued N stale leases" log line disappears while
# the requeue itself silently works.
#
# IT FREES A STALE CLAIM WHATEVER STATE THE ROW IS IN. This used to filter on the pollable
# states, which sounds right and is not: a claim on a TERMINAL row is garbage to clear, not work
# to requeue, and filtering it out made it unclearable forever (measured: a 99999-second-old
# claim on a completed purchase freed 0 rows). Clearing it cannot resurrect the row, because
# `_CLAIM_PURCHASE_SQL` carries its own state conjunct — the two changes are one fix.
_REQUEUE_STALE_CLAIMS_SQL = """
    UPDATE reap_agentic_purchases
       SET claimed_by = NULL,
           claimed_at = NULL,
           updated_at = clock_timestamp()
     WHERE id IN (
        SELECT id FROM reap_agentic_purchases
         WHERE claimed_by IS NOT NULL
           AND claimed_at IS NOT NULL
           AND claimed_at < clock_timestamp() - (:lease_seconds * INTERVAL '1 second')
         ORDER BY claimed_at ASC
         LIMIT :limit
     )
    RETURNING id
"""

_REQUEUE_STALE_CLAIMS_SQL_SQLITE = """
    UPDATE reap_agentic_purchases
       SET claimed_by = NULL,
           claimed_at = NULL,
           updated_at = CURRENT_TIMESTAMP
     WHERE id IN (
        SELECT id FROM reap_agentic_purchases
         WHERE claimed_by IS NOT NULL
           AND claimed_at IS NOT NULL
           AND claimed_at < datetime('now', :lease_window)
         ORDER BY claimed_at ASC
         LIMIT :limit
     )
    RETURNING id
"""

# States the poller may hold a lease on, PARSED OUT OF the statements that actually enforce them
# — see `_states_in`. `_POLLABLE_STATES` is the claim's WHERE-clause list; the select-due
# statement must agree with it, and a test asserts that rather than assuming it.
#
# The anchors are specific because `_CLAIM_PURCHASE_SQL` contains TWO `state IN (…)` lists that
# mean different things — the WHERE clause's pollable states and the attempts CASE's exempt
# states — and a bare "state IN (" anchor silently returns the first one. It did, on the first
# cut of this: `_POLLABLE_STATES` came back as the two WAITING states.
_POLLABLE_STATES = _states_in(_CLAIM_PURCHASE_SQL, "AND state IN (")
_SELECT_DUE_STATES = _states_in(_SELECT_DUE_PURCHASES_SQL, "WHERE state IN (")
_CLAIM_ATTEMPT_EXEMPT_STATES = _states_in(_CLAIM_PURCHASE_SQL, "attempts = CASE WHEN state IN (")


def _scope_param(scope):
    return json.dumps(scope, sort_keys=True, separators=(",", ":")) if scope is not None else None


_COUNT_PRECHECKOUT_PAUSED_SQL = """
    SELECT COUNT(*) AS paused FROM reap_agentic_purchases
     WHERE state IN ('resolving', 'needs_enrollment', 'quoting')
       AND COALESCE(last_error_code,'') <> 'contact_retention_elapsed'
       AND (:precheckout_enabled = 0 OR NOT (CAST(:pilot_scope AS TEXT) IS NULL OR state NOT IN ('resolving', 'needs_enrollment', 'quoting') OR COALESCE((CAST(agent_id AS TEXT) IN (SELECT value FROM jsonb_array_elements_text(CAST(:pilot_scope AS jsonb)->'agent_ids')) AND CAST(CASE WHEN lower(substr(merchant_domain,1,4))='www.' THEN lower(substr(merchant_domain,5)) ELSE lower(merchant_domain) END AS TEXT) IN (SELECT value FROM jsonb_array_elements_text(CAST(:pilot_scope AS jsonb)->'merchant_domains')) AND CAST(market_country AS TEXT) IN (SELECT value FROM jsonb_array_elements_text(CAST(:pilot_scope AS jsonb)->'markets')) AND CAST(product_key AS TEXT) IN (SELECT value FROM jsonb_array_elements_text(CAST(:pilot_scope AS jsonb)->'product_keys')) AND CAST(quantity AS TEXT) IN (SELECT value FROM jsonb_array_elements_text(CAST(:pilot_scope AS jsonb)->'quantities')) AND (NOT jsonb_exists(CAST(:pilot_scope AS jsonb), 'variant_keys') OR (
                variant_key IN (SELECT value FROM jsonb_array_elements_text(CAST(:pilot_scope AS jsonb)->'variant_keys'))
                AND currency = CAST(:pilot_scope AS jsonb)->>'currency'
                AND quantity > 0 AND our_price_minor > 0
                AND our_price_minor <= CAST(CAST(:pilot_scope AS jsonb)->>'max_total_minor' AS BIGINT) / quantity))), FALSE)))
"""

_COUNT_PRECHECKOUT_PAUSED_SQL_SQLITE = """
    SELECT COUNT(*) AS paused FROM reap_agentic_purchases
     WHERE state IN ('resolving', 'needs_enrollment', 'quoting')
       AND COALESCE(last_error_code,'') <> 'contact_retention_elapsed'
       AND (:precheckout_enabled = 0 OR NOT (CAST(:pilot_scope AS TEXT) IS NULL OR state NOT IN ('resolving', 'needs_enrollment', 'quoting') OR COALESCE((agent_id IN (SELECT value FROM json_each(:pilot_scope, '$.agent_ids')) AND (CASE WHEN lower(substr(merchant_domain,1,4))='www.' THEN lower(substr(merchant_domain,5)) ELSE lower(merchant_domain) END) IN (SELECT value FROM json_each(:pilot_scope, '$.merchant_domains')) AND market_country IN (SELECT value FROM json_each(:pilot_scope, '$.markets')) AND product_key IN (SELECT value FROM json_each(:pilot_scope, '$.product_keys')) AND quantity IN (SELECT value FROM json_each(:pilot_scope, '$.quantities')) AND (json_type(:pilot_scope, '$.variant_keys') IS NULL OR (
                variant_key IN (SELECT value FROM json_each(:pilot_scope, '$.variant_keys'))
                AND currency = json_extract(:pilot_scope, '$.currency')
                AND quantity > 0 AND our_price_minor > 0
                AND our_price_minor <= json_extract(:pilot_scope, '$.max_total_minor') / quantity))), FALSE)))
"""

async def count_precheckout_paused(*, precheckout_enabled=True, pilot_scope=None):
    params = {"precheckout_enabled": int(precheckout_enabled), "pilot_scope": _scope_param(pilot_scope)}
    if IS_POSTGRES:
        row = await database.fetch_one(_COUNT_PRECHECKOUT_PAUSED_SQL, params)
    else:
        row = await database.fetch_one(_COUNT_PRECHECKOUT_PAUSED_SQL_SQLITE, params)
    return int(row["paused"]) if row is not None else 0


_RELEASE_PAUSED_CLAIM_SQL = """
    UPDATE reap_agentic_purchases
       SET claimed_by = NULL, claimed_at = NULL, updated_at = clock_timestamp(),
           next_poll_at = clock_timestamp() + (:next_poll_in_seconds * INTERVAL '1 second'),
           attempts = CASE WHEN state IN ('resolving', 'quoting') AND attempts > 0
                       AND COALESCE(last_error_code,'') <> 'contact_retention_elapsed'
                       AND NOT (state = 'resolving' AND COALESCE(last_error_code,'') = 'enrollment_settling')
                     THEN attempts - 1 ELSE attempts END
     WHERE id = :id AND claimed_by = :worker_id AND state = :state AND attempts = :attempts
       AND claimed_at = :claimed_at
    RETURNING *
"""

_RELEASE_PAUSED_CLAIM_SQL_SQLITE = """
    UPDATE reap_agentic_purchases
       SET claimed_by = NULL, claimed_at = NULL, updated_at = CURRENT_TIMESTAMP,
           next_poll_at = datetime('now', :next_poll_window),
           attempts = CASE WHEN state IN ('resolving', 'quoting') AND attempts > 0
                       AND COALESCE(last_error_code,'') <> 'contact_retention_elapsed'
                       AND NOT (state = 'resolving' AND COALESCE(last_error_code,'') = 'enrollment_settling')
                     THEN attempts - 1 ELSE attempts END
     WHERE id = :id AND claimed_by = :worker_id AND state = :state AND attempts = :attempts
       AND julianday(claimed_at) = julianday(:claimed_at)
    RETURNING *
"""

async def release_paused_claim(row, worker_id, *, next_poll_in_seconds: int):
    """Refund an unadvanced claim on a paused pre-checkout row and schedule its next look.

    `next_poll_in_seconds` (the state's poll interval; the caller owns that table) moves
    `next_poll_at` forward. Without it a paused row kept its old, already-due `next_poll_at`
    and sat at the head of the claim order (`ORDER BY next_poll_at`), taking a claim slot
    ahead of live work on every tick for as long as the pause lasted.
    """
    _require_worker_id(worker_id, "worker_id")
    seconds = _require_int(next_poll_in_seconds, "next_poll_in_seconds", minimum=1, maximum=3600)
    params = {"id": str(row["id"]), "worker_id": worker_id, "state": str(row["state"]), "attempts": row["attempts"], "claimed_at": row.get("claimed_at")}
    if IS_POSTGRES:
        released = await database.fetch_one(_RELEASE_PAUSED_CLAIM_SQL, {**params, "next_poll_in_seconds": seconds})
    else:
        released = await database.fetch_one(
            _RELEASE_PAUSED_CLAIM_SQL_SQLITE, {**params, "next_poll_window": f"+{seconds} seconds"})
    return _purchase(released)


async def claim_due_purchases(
    worker_id: str, *, limit: int = 10, reconciliation_only: bool = False, pilot_scope: Optional[Mapping[str, Any]] = None
) -> List[Dict[str, Any]]:
    """Take a lease on up to `limit` purchases whose next_poll_at has come.

    reconciliation_only filters both SELECT and UPDATE to checkout-backed approval/processing
    rows, permitting safe GET-only recovery while new purchase work is disabled.

    THERE IS NO `lease_seconds` PARAMETER, and there used to be. It was accepted here, documented
    as "what requeue_stale_claims measures against", and connected to nothing: the lease length
    lives entirely in `requeue_stale_claims`, and a caller that passed 60 here and took the
    default 300 there would have had a 300-second lease and no way to tell. A parameter that
    reads as configuration and configures nothing is worse than no parameter.

    FOUR THINGS RELEASE A CLAIM, and a caller reasoning about leases needs all four:
      * `release_claim(id, worker_id)` — the worker finished a poll and is scheduling the next;
      * a transition into a TERMINAL state — cleared in the same UPDATE that writes the state;
      * `expire_overdue_purchases()` / `fail_exhausted_purchases()` — the sweeps write terminal
        states in bulk and clear the claim with them;
      * `requeue_stale_claims()` — the worker died and its lease aged out.

    `attempts` is incremented only outside 'awaiting_approval' and 'needs_enrollment'; see the
    note on `_CLAIM_PURCHASE_SQL` for why waiting on a human is not a failed attempt.
    """
    _require_worker_id(worker_id, "worker_id")
    capped = _sweep_limit(limit)
    if IS_POSTGRES:
        candidates = await database.fetch_all(
            _SELECT_DUE_PURCHASES_SQL,
            {"limit": capped, "reconciliation_only": int(reconciliation_only), "pilot_scope": _scope_param(pilot_scope)},
        )
    else:
        candidates = await database.fetch_all(
            _SELECT_DUE_PURCHASES_SQL_SQLITE,
            {"limit": capped, "reconciliation_only": int(reconciliation_only), "pilot_scope": _scope_param(pilot_scope)},
        )
    claimed: List[Dict[str, Any]] = []
    for candidate in candidates:
        params = {
            "id": candidate["id"], "worker_id": worker_id,
            "reconciliation_only": int(reconciliation_only), "pilot_scope": _scope_param(pilot_scope),
        }
        if IS_POSTGRES:
            row = await database.fetch_one(_CLAIM_PURCHASE_SQL, params)
        else:
            row = await database.fetch_one(_CLAIM_PURCHASE_SQL_SQLITE, params)
        # None means another worker claimed it, or it went terminal, between the SELECT and here.
        # Expected, not an error: skip it.
        claimed_row = _purchase(row)
        if claimed_row is not None:
            claimed.append(claimed_row)
    return claimed


async def release_claim(
    purchase_id: str,
    worker_id: str,
    *,
    next_poll_at: Optional[datetime] = None,
    last_error_code: Optional[str] = None,
    offer_code_outcome: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Give the lease back, optionally scheduling the next poll and recording WHY. None when this
    worker no longer holds the claim — the same fence, and the same answer, as a fenced
    `transition`.

    ── `offer_code_outcome` (mig 247): WHAT A RELEASED QUOTE LEARNED ABOUT THE CODE ──────────

    A quote step that learned Reap refuses the buyer's code (`dropped_invalid` /
    `dropped_expired`) and then gives the lease back without a transition — no budget left for
    the re-quote, a transport error on it, an expired quote — must not FORGET that: the next step
    would send the same refused code again and spend another ~15 s at the merchant to hear the
    same answer, on every poll. So the release carries it, through the same fence, COALESCEd like
    `last_error_code`. Validated against `OFFER_CODE_OUTCOMES` before the statement.

    ── `last_error_code`: WHY THE STEP WAS RELEASED ─────────────────────────────────────────

    A step that made no progress ends here, and before this it ended SILENTLY: the code lived in
    a log line and in the poller's return value, so "why has this purchase been stuck in
    'quoting' for an hour?" had no answer in the row. It is written in the SAME conditional UPDATE
    as the release — not a second statement — so a worker cannot release the lease and then fail
    to record the reason, and so the write inherits the `claimed_by = :worker_id` fence: a worker
    that has already lost the lease cannot stamp an error code onto somebody else's step.

    Passing None LEAVES ANY PREVIOUS CODE IN PLACE (`COALESCE`), because the poller releases on
    every ordinary poll of a healthy row and a bare assignment would erase the reason on the next
    uneventful tick.

    NO `attempts_delta`. `attempts` is counted at CLAIM, in `_CLAIM_PURCHASE_SQL`, and only in the
    states where a claim means work was tried. A second place that could move it would make the
    counter mean two things at once, and `fail_exhausted_purchases` reads it as one.

    REFUSED, NOT TRUNCATED OR FOLDED, when the code does not match `^[a-z0-9_:.-]{1,64}\Z` — see
    `_require_error_code`, which also states what that means for the caller in PR #2204.

    `state_entered_at` IS NOT TOUCHED. It is the PII deadline's clock, and the poll loop must not
    be able to reset it; see the note on `_RELEASE_CLAIM_SQL`.
    """
    _require_worker_id(worker_id, "worker_id")
    values = {
        "id": purchase_id,
        "worker_id": worker_id,
        "next_poll_at": _bind_dt(next_poll_at),
        "last_error_code": _require_error_code(last_error_code),
        "offer_code_outcome": _require_offer_code_outcome(offer_code_outcome),
    }
    if IS_POSTGRES:
        return _purchase(await database.fetch_one(_RELEASE_CLAIM_SQL, values))
    return _purchase(await database.fetch_one(_RELEASE_CLAIM_SQL_SQLITE, values))


async def requeue_stale_claims(*, lease_seconds: int = 300, limit: int = 50) -> int:
    """Free leases held past `lease_seconds`; return how many moved.

    This is the only thing that recovers a purchase whose worker died mid-poll, and it is the ONE
    place the lease length is stated. The cutoff is server-side — see the constant above.

    A lease shorter than 30 seconds is a ValueError, not a silently-raised floor. This used to be
    `max(30, lease_seconds)`: a caller asking for a 5-second lease got 30 and no indication, which
    is the shape where an operator tunes a number and watches nothing change.
    """
    seconds = _require_int(lease_seconds, "lease_seconds", minimum=30)
    capped = _sweep_limit(limit)
    if IS_POSTGRES:
        rows = await database.fetch_all(
            _REQUEUE_STALE_CLAIMS_SQL, {"lease_seconds": seconds, "limit": capped}
        )
    else:
        rows = await database.fetch_all(
            _REQUEUE_STALE_CLAIMS_SQL_SQLITE,
            {"lease_window": f"-{seconds} seconds", "limit": capped},
        )
    return len(rows)


# ── the two sweeps the poller package needs and cannot build safely itself ───────────────────
#
# Both are ONE conditional UPDATE over a BOUNDED set of rows, and both write a terminal state —
# which means both must do everything a terminal transition does: NULL the PII, stamp
# terminal_at, and clear the claim. Written out here rather than left to the poller to assemble
# from `transition` in a loop, because a loop is N round trips with N chances to be interrupted
# halfway, and the half that gets skipped is the PII.
#
# THEY ARE BOUNDED, AND THE BOUND IS NOT COSMETIC. Prod's Postgres serves live traffic. An
# unbounded UPDATE on first arming — when the whole backlog qualifies at once — is a lock window
# over every matching row at the same time. `WHERE id IN (SELECT ... ORDER BY ... LIMIT :limit)`
# is the shape the requeue already uses; both return the ids they moved, so the caller loops
# until fewer than `limit` come back.
#
# THE STATE PREDICATE IS REPEATED IN THE OUTER `WHERE`, AND THAT REPETITION IS THE RACE GUARD.
# Found by this package's own two-connection test, not reasoned about in advance: with the
# predicate ONLY inside the LIMIT subquery, two concurrent sweeps BOTH moved the same row and
# both reported it (measured, `assert (1 + 1) == 1`). Under READ COMMITTED the second UPDATE
# blocks on the row lock and then re-checks its qual — but the subplan it re-checks has already
# been materialised, so `id IN (…)` is still true and the row is written a second time, its
# terminal_at overwritten and its id counted twice. Re-stating `state IN (…)` at the top level
# gives the re-check something that is actually false by then. The inner copy stays, because it
# is what makes the LIMIT select the right candidates in the first place; a test asserts the two
# lists are identical.
#
# THE SOURCE STATES ARE PARSED OUT OF THESE STATEMENTS (see `_states_in`), so
# tests/test_reap_agentic_ledger.py::test_the_bulk_sweeps_only_use_legal_edges checks the edges
# the SQL will really take against ALLOWED_TRANSITIONS. While the two were written out
# separately, that test watched a tuple the SQL never read, and adding 'processing' to the expire
# sweep's list — expiring a purchase the buyer had ALREADY APPROVED — survived both dialects.

#: THE ENROLLMENT GRACE, in seconds: how long after a 'needs_enrollment' purchase's
#: `hosted_url_expires_at` the expire sweep still leaves it alone. See the clock note below and
#: `expire_overdue_purchases`. The ENV dial (REAP_AGENTIC_ENROLLMENT_GRACE_SECONDS) is read by
#: `services.reap_agentic_purchase.enrollment_grace_seconds`, which falls back to THIS number —
#: one default, owned here because the ledger cannot import the service.
ENROLLMENT_GRACE_SECONDS_DEFAULT = 180
#: The largest grace either reader accepts. Above an hour the grace would outlive the absolute
#: `max_age` fallback's own default, and the dial would stop meaning anything.
ENROLLMENT_GRACE_SECONDS_MAX = 3600

# The expire sweep takes a row on EITHER of two clocks, and the second one is the reason the
# first is not enough:
#
#   hosted_url_expires_at — Reap told us when the approval page dies. Precise, and absent
#                           whenever we never got a hosted URL, or got one without an expiry.
#                           For 'needs_enrollment' the clock carries a GRACE
#                           (`enrollment_grace_seconds`, default 180): Reap flips an
#                           enrollment to ACTIVE at or AFTER its hosted session's expiry
#                           (staging 2026-09-30: completed ~11:23, still REQUIRES_ACTION
#                           until 11:36:43, 9 s past the 11:36:34 expiry). Without the grace
#                           the sweep expired the purchase before the poller could see the
#                           card it was waiting for. Checkout-backed awaiting_approval is
#                           excluded: a local deadline never proves the buyer did not pay. So is
#                           an awaiting_approval row without version-1 dispatch tracking (a legacy
#                           row's missing checkout id is unknown, never negative proof:
#                           db/reap_continuation.dispatch_state), so this sweep's codes are only
#                           ever written where there is no dispatch evidence
#                           (tests/test_terminal_write_dispatch_invariant.py).
#   updated_at + max_age  — the ABSOLUTE fallback. Without it a row in 'needs_enrollment' or
#                           'awaiting_approval' with a NULL hosted_url_expires_at is never
#                           expired by anything, and keeps the buyer's address and email
#                           indefinitely. The docstring used to claim this sweep was a PII
#                           deadline; with only the first clock that was false for exactly the
#                           rows most likely to be abandoned.
_EXPIRE_OVERDUE_SQL = """
    UPDATE reap_agentic_purchases
       SET state = 'expired',
           shipping_address = NULL,
           buyer_email = NULL,
           offer_code = NULL,
           claimed_by = NULL,
           claimed_at = NULL,
           last_error_code = COALESCE(last_error_code, 'hosted_url_expired'),
           terminal_at = clock_timestamp(),
           state_entered_at = clock_timestamp(),
           updated_at = clock_timestamp()
     WHERE state IN ('needs_enrollment', 'awaiting_approval')
       AND (state = 'needs_enrollment' OR reap_checkout_id IS NULL)
       AND (state = 'needs_enrollment' OR dispatch_tracking_version = 1)
       AND NOT (state = 'needs_enrollment' AND enrollment_id IS NOT NULL)
       AND contact_purged_at IS NULL AND checkout_dispatch_key IS NULL
       AND COALESCE(last_error_code,'') <> 'contact_retention_elapsed'
       AND id IN (
        SELECT id FROM reap_agentic_purchases
         WHERE state IN ('needs_enrollment', 'awaiting_approval')
           AND (state = 'needs_enrollment' OR reap_checkout_id IS NULL)
           AND (state = 'needs_enrollment' OR dispatch_tracking_version = 1)
       AND NOT (state = 'needs_enrollment' AND enrollment_id IS NOT NULL)
       AND contact_purged_at IS NULL AND checkout_dispatch_key IS NULL
       AND COALESCE(last_error_code,'') <> 'contact_retention_elapsed'
           AND (
                (state = 'awaiting_approval'
                 AND hosted_url_expires_at IS NOT NULL
                 AND hosted_url_expires_at < clock_timestamp())
                OR (state = 'needs_enrollment'
                 AND hosted_url_expires_at IS NOT NULL
                 AND hosted_url_expires_at
                     < clock_timestamp() - (:enrollment_grace_seconds * INTERVAL '1 second'))
                OR state_entered_at < clock_timestamp() - (:max_age_seconds * INTERVAL '1 second')
           )
         ORDER BY state_entered_at ASC, id ASC
         LIMIT :limit
     )
    RETURNING id
"""

_EXPIRE_OVERDUE_SQL_SQLITE = """
    UPDATE reap_agentic_purchases
       SET state = 'expired',
           shipping_address = NULL,
           buyer_email = NULL,
           offer_code = NULL,
           claimed_by = NULL,
           claimed_at = NULL,
           last_error_code = COALESCE(last_error_code, 'hosted_url_expired'),
           terminal_at = CURRENT_TIMESTAMP,
           state_entered_at = CURRENT_TIMESTAMP,
           updated_at = CURRENT_TIMESTAMP
     WHERE state IN ('needs_enrollment', 'awaiting_approval')
       AND (state = 'needs_enrollment' OR reap_checkout_id IS NULL)
       AND (state = 'needs_enrollment' OR dispatch_tracking_version = 1)
       AND NOT (state = 'needs_enrollment' AND enrollment_id IS NOT NULL)
       AND contact_purged_at IS NULL AND checkout_dispatch_key IS NULL
       AND COALESCE(last_error_code,'') <> 'contact_retention_elapsed'
       AND id IN (
        SELECT id FROM reap_agentic_purchases
         WHERE state IN ('needs_enrollment', 'awaiting_approval')
           AND (state = 'needs_enrollment' OR reap_checkout_id IS NULL)
           AND (state = 'needs_enrollment' OR dispatch_tracking_version = 1)
       AND NOT (state = 'needs_enrollment' AND enrollment_id IS NOT NULL)
       AND contact_purged_at IS NULL AND checkout_dispatch_key IS NULL
       AND COALESCE(last_error_code,'') <> 'contact_retention_elapsed'
           AND (
                (state = 'awaiting_approval'
                 AND hosted_url_expires_at IS NOT NULL
                 AND hosted_url_expires_at < CURRENT_TIMESTAMP)
                OR (state = 'needs_enrollment'
                 AND hosted_url_expires_at IS NOT NULL
                 AND hosted_url_expires_at < datetime('now', :enrollment_grace_window))
                OR state_entered_at < datetime('now', :max_age_window)
           )
         ORDER BY state_entered_at ASC, id ASC
         LIMIT :limit
     )
    RETURNING id
"""

_FAIL_EXHAUSTED_SQL = """
    UPDATE reap_agentic_purchases
       SET state = 'failed',
           last_error_code = 'attempts_exhausted',
           shipping_address = NULL,
           buyer_email = NULL,
           offer_code = NULL,
           claimed_by = NULL,
           claimed_at = NULL,
           terminal_at = clock_timestamp(),
           state_entered_at = clock_timestamp(),
           updated_at = clock_timestamp()
     WHERE state IN (
           'resolving', 'needs_enrollment', 'quoting', 'awaiting_approval', 'processing'
       )
       AND (:include_processing = 1 OR state <> 'processing')
       AND NOT ((state = 'awaiting_approval' OR state = 'processing') AND reap_checkout_id IS NOT NULL)
       AND COALESCE(last_error_code,'') <> 'contact_retention_elapsed'
       AND contact_purged_at IS NULL AND checkout_dispatch_key IS NULL
       AND NOT (state = 'quoting' AND COALESCE(dispatch_tracking_version,0) <> 1)
       AND (:precheckout_enabled = 1 OR state NOT IN ('resolving', 'needs_enrollment', 'quoting'))
       AND (CAST(:pilot_scope AS TEXT) IS NULL OR state NOT IN ('resolving', 'needs_enrollment', 'quoting') OR COALESCE((CAST(agent_id AS TEXT) IN (SELECT value FROM jsonb_array_elements_text(CAST(:pilot_scope AS jsonb)->'agent_ids')) AND CAST(CASE WHEN lower(substr(merchant_domain,1,4))='www.' THEN lower(substr(merchant_domain,5)) ELSE lower(merchant_domain) END AS TEXT) IN (SELECT value FROM jsonb_array_elements_text(CAST(:pilot_scope AS jsonb)->'merchant_domains')) AND CAST(market_country AS TEXT) IN (SELECT value FROM jsonb_array_elements_text(CAST(:pilot_scope AS jsonb)->'markets')) AND CAST(product_key AS TEXT) IN (SELECT value FROM jsonb_array_elements_text(CAST(:pilot_scope AS jsonb)->'product_keys')) AND CAST(quantity AS TEXT) IN (SELECT value FROM jsonb_array_elements_text(CAST(:pilot_scope AS jsonb)->'quantities')) AND (NOT jsonb_exists(CAST(:pilot_scope AS jsonb), 'variant_keys') OR (
                variant_key IN (SELECT value FROM jsonb_array_elements_text(CAST(:pilot_scope AS jsonb)->'variant_keys'))
                AND currency = CAST(:pilot_scope AS jsonb)->>'currency'
                AND quantity > 0 AND our_price_minor > 0
                AND our_price_minor <= CAST(CAST(:pilot_scope AS jsonb)->>'max_total_minor' AS BIGINT) / quantity))), FALSE))
       AND attempts >= :max_attempts
       AND id IN (
        SELECT id FROM reap_agentic_purchases
         WHERE state IN (
               'resolving', 'needs_enrollment', 'quoting', 'awaiting_approval', 'processing'
           )
           AND (:include_processing = 1 OR state <> 'processing')
           AND NOT ((state = 'awaiting_approval' OR state = 'processing') AND reap_checkout_id IS NOT NULL)
           AND COALESCE(last_error_code,'') <> 'contact_retention_elapsed'
       AND contact_purged_at IS NULL AND checkout_dispatch_key IS NULL
       AND NOT (state = 'quoting' AND COALESCE(dispatch_tracking_version,0) <> 1)
       AND (:precheckout_enabled = 1 OR state NOT IN ('resolving', 'needs_enrollment', 'quoting'))
       AND (CAST(:pilot_scope AS TEXT) IS NULL OR state NOT IN ('resolving', 'needs_enrollment', 'quoting') OR COALESCE((CAST(agent_id AS TEXT) IN (SELECT value FROM jsonb_array_elements_text(CAST(:pilot_scope AS jsonb)->'agent_ids')) AND CAST(CASE WHEN lower(substr(merchant_domain,1,4))='www.' THEN lower(substr(merchant_domain,5)) ELSE lower(merchant_domain) END AS TEXT) IN (SELECT value FROM jsonb_array_elements_text(CAST(:pilot_scope AS jsonb)->'merchant_domains')) AND CAST(market_country AS TEXT) IN (SELECT value FROM jsonb_array_elements_text(CAST(:pilot_scope AS jsonb)->'markets')) AND CAST(product_key AS TEXT) IN (SELECT value FROM jsonb_array_elements_text(CAST(:pilot_scope AS jsonb)->'product_keys')) AND CAST(quantity AS TEXT) IN (SELECT value FROM jsonb_array_elements_text(CAST(:pilot_scope AS jsonb)->'quantities')) AND (NOT jsonb_exists(CAST(:pilot_scope AS jsonb), 'variant_keys') OR (
                variant_key IN (SELECT value FROM jsonb_array_elements_text(CAST(:pilot_scope AS jsonb)->'variant_keys'))
                AND currency = CAST(:pilot_scope AS jsonb)->>'currency'
                AND quantity > 0 AND our_price_minor > 0
                AND our_price_minor <= CAST(CAST(:pilot_scope AS jsonb)->>'max_total_minor' AS BIGINT) / quantity))), FALSE))
       AND attempts >= :max_attempts
         ORDER BY attempts DESC, id ASC
         LIMIT :limit
     )
    RETURNING id
"""

_FAIL_EXHAUSTED_SQL_SQLITE = """
    UPDATE reap_agentic_purchases
       SET state = 'failed',
           last_error_code = 'attempts_exhausted',
           shipping_address = NULL,
           buyer_email = NULL,
           offer_code = NULL,
           claimed_by = NULL,
           claimed_at = NULL,
           terminal_at = CURRENT_TIMESTAMP,
           state_entered_at = CURRENT_TIMESTAMP,
           updated_at = CURRENT_TIMESTAMP
     WHERE state IN (
           'resolving', 'needs_enrollment', 'quoting', 'awaiting_approval', 'processing'
       )
       AND (:include_processing = 1 OR state <> 'processing')
       AND NOT ((state = 'awaiting_approval' OR state = 'processing') AND reap_checkout_id IS NOT NULL)
       AND COALESCE(last_error_code,'') <> 'contact_retention_elapsed'
       AND contact_purged_at IS NULL AND checkout_dispatch_key IS NULL
       AND NOT (state = 'quoting' AND COALESCE(dispatch_tracking_version,0) <> 1)
       AND (:precheckout_enabled = 1 OR state NOT IN ('resolving', 'needs_enrollment', 'quoting'))
       AND (CAST(:pilot_scope AS TEXT) IS NULL OR state NOT IN ('resolving', 'needs_enrollment', 'quoting') OR COALESCE((agent_id IN (SELECT value FROM json_each(:pilot_scope, '$.agent_ids')) AND (CASE WHEN lower(substr(merchant_domain,1,4))='www.' THEN lower(substr(merchant_domain,5)) ELSE lower(merchant_domain) END) IN (SELECT value FROM json_each(:pilot_scope, '$.merchant_domains')) AND market_country IN (SELECT value FROM json_each(:pilot_scope, '$.markets')) AND product_key IN (SELECT value FROM json_each(:pilot_scope, '$.product_keys')) AND quantity IN (SELECT value FROM json_each(:pilot_scope, '$.quantities')) AND (json_type(:pilot_scope, '$.variant_keys') IS NULL OR (
                variant_key IN (SELECT value FROM json_each(:pilot_scope, '$.variant_keys'))
                AND currency = json_extract(:pilot_scope, '$.currency')
                AND quantity > 0 AND our_price_minor > 0
                AND our_price_minor <= json_extract(:pilot_scope, '$.max_total_minor') / quantity))), FALSE))
       AND attempts >= :max_attempts
       AND id IN (
        SELECT id FROM reap_agentic_purchases
         WHERE state IN (
               'resolving', 'needs_enrollment', 'quoting', 'awaiting_approval', 'processing'
           )
           AND (:include_processing = 1 OR state <> 'processing')
           AND NOT ((state = 'awaiting_approval' OR state = 'processing') AND reap_checkout_id IS NOT NULL)
           AND COALESCE(last_error_code,'') <> 'contact_retention_elapsed'
       AND contact_purged_at IS NULL AND checkout_dispatch_key IS NULL
       AND NOT (state = 'quoting' AND COALESCE(dispatch_tracking_version,0) <> 1)
       AND (:precheckout_enabled = 1 OR state NOT IN ('resolving', 'needs_enrollment', 'quoting'))
       AND (CAST(:pilot_scope AS TEXT) IS NULL OR state NOT IN ('resolving', 'needs_enrollment', 'quoting') OR COALESCE((agent_id IN (SELECT value FROM json_each(:pilot_scope, '$.agent_ids')) AND (CASE WHEN lower(substr(merchant_domain,1,4))='www.' THEN lower(substr(merchant_domain,5)) ELSE lower(merchant_domain) END) IN (SELECT value FROM json_each(:pilot_scope, '$.merchant_domains')) AND market_country IN (SELECT value FROM json_each(:pilot_scope, '$.markets')) AND product_key IN (SELECT value FROM json_each(:pilot_scope, '$.product_keys')) AND quantity IN (SELECT value FROM json_each(:pilot_scope, '$.quantities')) AND (json_type(:pilot_scope, '$.variant_keys') IS NULL OR (
                variant_key IN (SELECT value FROM json_each(:pilot_scope, '$.variant_keys'))
                AND currency = json_extract(:pilot_scope, '$.currency')
                AND quantity > 0 AND our_price_minor > 0
                AND our_price_minor <= json_extract(:pilot_scope, '$.max_total_minor') / quantity))), FALSE))
       AND attempts >= :max_attempts
         ORDER BY attempts DESC, id ASC
         LIMIT :limit
     )
    RETURNING id
"""

# Parsed out of the statements above, not written alongside them. See `_states_in`.
_EXPIRE_SOURCE_STATES = _states_in(_EXPIRE_OVERDUE_SQL, "WHERE state IN (")
_FAIL_EXHAUSTED_SOURCE_STATES = _states_in(_FAIL_EXHAUSTED_SQL, "WHERE state IN (")


def _require_int(value: Any, name: str, *, minimum: int, maximum: Optional[int] = None) -> int:
    """A STRICT integer bound. No `int()` coercion, and `bool` is not an integer here.

    `int()` is quietly generous in ways that matter for these particular parameters: `int(True)`
    is 1, `int(2.9)` is 2, `int("5")` is 5. Every one of these parameters expresses a bound an
    operator chose — a lease length, an age deadline, an attempt ceiling, a batch size — and
    silently reading `limit=2.9` as 2 or `limit=True` as 1 turns a typo into a production setting
    nobody can see. Measured before this: `expire_overdue_purchases(limit=True)` ran happily, and
    so did `limit=2.9` and `fail_exhausted_purchases("5")`.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(
            f"{name} must be an int (got {type(value).__name__} {value!r}); this is a bound, "
            "not something to coerce"
        )
    if value < minimum or (maximum is not None and value > maximum):
        upper = f" and at most {maximum}" if maximum is not None else ""
        raise ValueError(f"{name} must be at least {minimum}{upper} (got {value})")
    return value


def _require_worker_id(value: Any, name: str) -> str:
    """A worker id must be a non-empty STRING.

    `bytes` is refused here rather than at the driver: on SQLite `b"w"` sailed straight through
    `(value or "").strip()` and was STORED as the claim holder, while asyncpg raised a DataError
    naming a parameter index. Two different wrong answers for one typo, neither of them saying
    "worker id".
    """
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a str (got {type(value).__name__} {value!r})")
    if not value.strip():
        raise ValueError(f"{name} must not be blank")
    return value


def _require_lookup_id(value: Any, name: str) -> str:
    """An id a read is keyed on must be a non-empty STRING.

    THE SAME RULE AS `_require_worker_id`, AND FOR THE SAME MEASURED REASON: a non-string id
    produces a DIFFERENT wrong answer on each engine, and neither of them names the argument.
    `get_enrollment_internal(123)` matched nothing on SQLite — a quiet None, which a caller reads
    as "no such enrollment" and acts on by failing the purchase for the wrong reason — and raised
    a raw asyncpg DataError naming a parameter index on Postgres.

    BLANK IS REFUSED TOO, and that is the half worth stating. `""` is not a lookup, it is a
    caller that lost its id somewhere upstream; answering None lets it keep going and report the
    enrollment as missing. The empty string also happens to match nothing in both engines today,
    which is exactly what makes the bug survivable and therefore worth refusing out loud.

    NOTE WHAT THIS IS NOT. It is not the guard that stops `get_enrollment_by_reap_id` wildcarding
    on a NULL bind — that lives in the SQL, which compares rather than testing for NULL, and
    tests exercise the statement directly with a None parameter precisely because this function
    would otherwise hide it.
    """
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a str (got {type(value).__name__} {value!r})")
    if not value.strip():
        raise ValueError(f"{name} must not be blank")
    return value


def _sweep_limit(limit: Any) -> int:
    return _require_int(limit, "limit", minimum=1, maximum=500)


async def expire_overdue_purchases(
    *,
    max_age_seconds: int = 3600,
    limit: int = 200,
    enrollment_grace_seconds: int = ENROLLMENT_GRACE_SECONDS_DEFAULT,
) -> List[str]:
    """Expire abandoned enrollment/pre-checkout rows; return the ids that moved.

    A stored checkout in awaiting_approval is excluded in BOTH the candidate query and UPDATE:
    it may be paid even while our last observed state still says awaiting_approval. Only an
    authoritative get_checkout outcome may terminate it. Its contact retention is separately
    bounded by scrub_reconciling_purchase_pii. Enrollment grace and the server-clock absolute
    fallback still bound pre-checkout rows. Bounded, unfenced terminal updates remain safe
    because holder writes use the state/owner fence.
    """
    seconds = _require_int(max_age_seconds, "max_age_seconds", minimum=60)
    grace = _require_int(
        enrollment_grace_seconds,
        "enrollment_grace_seconds",
        minimum=0,
        maximum=ENROLLMENT_GRACE_SECONDS_MAX,
    )
    capped = _sweep_limit(limit)
    if IS_POSTGRES:
        rows = await database.fetch_all(
            _EXPIRE_OVERDUE_SQL,
            {"max_age_seconds": seconds, "enrollment_grace_seconds": grace, "limit": capped},
        )
    else:
        rows = await database.fetch_all(
            _EXPIRE_OVERDUE_SQL_SQLITE,
            {
                "max_age_window": f"-{seconds} seconds",
                "enrollment_grace_window": f"-{grace} seconds",
                "limit": capped,
            },
        )
    return [str(r["id"]) for r in rows]


_SCRUB_RECONCILING_PII_SQL = """
    UPDATE reap_agentic_purchases
       SET shipping_address=NULL, buyer_email=NULL, offer_code=NULL,
           contact_purged_at=COALESCE(contact_purged_at, clock_timestamp()),
           last_error_code=CASE WHEN state IN ('resolving','needs_enrollment','quoting') AND checkout_dispatch_key IS NULL
                               THEN 'contact_retention_elapsed' ELSE last_error_code END
     WHERE claimed_by IS NULL
       AND state IN ('resolving','needs_enrollment','quoting','awaiting_approval','processing')
       AND (shipping_address IS NOT NULL OR buyer_email IS NOT NULL OR offer_code IS NOT NULL)
       AND (COALESCE(contact_received_at, created_at) < clock_timestamp() - (:max_age_seconds * INTERVAL '1 second')
            OR (state IN ('awaiting_approval','processing')
                AND hosted_url_expires_at IS NOT NULL AND hosted_url_expires_at <= clock_timestamp()))
       AND id IN (
           SELECT id FROM reap_agentic_purchases
            WHERE claimed_by IS NULL
              AND state IN ('resolving','needs_enrollment','quoting','awaiting_approval','processing')
              AND (shipping_address IS NOT NULL OR buyer_email IS NOT NULL OR offer_code IS NOT NULL)
              AND (COALESCE(contact_received_at, created_at) < clock_timestamp() - (:max_age_seconds * INTERVAL '1 second')
                   OR (state IN ('awaiting_approval','processing')
                       AND hosted_url_expires_at IS NOT NULL AND hosted_url_expires_at <= clock_timestamp()))
            ORDER BY created_at ASC,id ASC LIMIT :limit
       ) RETURNING id
"""

_SCRUB_RECONCILING_PII_SQL_SQLITE = """
    UPDATE reap_agentic_purchases
       SET shipping_address=NULL, buyer_email=NULL, offer_code=NULL,
           contact_purged_at=COALESCE(contact_purged_at, CURRENT_TIMESTAMP),
           last_error_code=CASE WHEN state IN ('resolving','needs_enrollment','quoting') AND checkout_dispatch_key IS NULL
                               THEN 'contact_retention_elapsed' ELSE last_error_code END
     WHERE claimed_by IS NULL
       AND state IN ('resolving','needs_enrollment','quoting','awaiting_approval','processing')
       AND (shipping_address IS NOT NULL OR buyer_email IS NOT NULL OR offer_code IS NOT NULL)
       AND (COALESCE(contact_received_at, created_at) < datetime('now', :max_age_window)
            OR (state IN ('awaiting_approval','processing')
                AND hosted_url_expires_at IS NOT NULL AND hosted_url_expires_at <= CURRENT_TIMESTAMP))
       AND id IN (
           SELECT id FROM reap_agentic_purchases
            WHERE claimed_by IS NULL
              AND state IN ('resolving','needs_enrollment','quoting','awaiting_approval','processing')
              AND (shipping_address IS NOT NULL OR buyer_email IS NOT NULL OR offer_code IS NOT NULL)
              AND (COALESCE(contact_received_at, created_at) < datetime('now', :max_age_window)
                   OR (state IN ('awaiting_approval','processing')
                       AND hosted_url_expires_at IS NOT NULL AND hosted_url_expires_at <= CURRENT_TIMESTAMP))
            ORDER BY created_at ASC,id ASC LIMIT :limit
       ) RETURNING id
"""

async def scrub_reconciling_purchase_pii(
    *, max_age_seconds: int = 900, limit: int = 200
) -> List[str]:
    """Bound contact retention without deciding whether an exposed checkout was paid.

    Checkout reads and conversion close need no shipping address/email/offer code. Keep all
    checkout, quote, amount, consent and attribution evidence; do not alter state, claims,
    state_entered_at or terminal_at. The independent creation-age cap cannot reset on
    transition. Exposed rows also scrub at explicit hosted expiry. Live claims defer cleanup
    until released/requeued; both selection and UPDATE fence claimed_by IS NULL.
    Contact-expired precheckout rows are preserved and cannot call the provider on resume.
    """
    seconds = _require_int(max_age_seconds, "max_age_seconds", minimum=60, maximum=3600)
    capped = _sweep_limit(limit)
    if IS_POSTGRES:
        rows = await database.fetch_all(
            _SCRUB_RECONCILING_PII_SQL, {"max_age_seconds": seconds, "limit": capped}
        )
    else:
        rows = await database.fetch_all(
            _SCRUB_RECONCILING_PII_SQL_SQLITE,
            {"max_age_window": f"-{seconds} seconds", "limit": capped},
        )
    return [str(r["id"]) for r in rows]


# ── the contact re-entry window: the exit for a contact-paused pre-checkout row ─────────────────
#
# The privacy scrub above pauses a 'resolving' / 'needs_enrollment' / 'quoting' row whose contact
# it erased, and only the owner's POST /purchases/{id}/resume can restore it. Every other sweep
# exempts that row (it is not abandoned, it is waiting on its owner), so before this a row whose
# owner never came back stayed non-terminal for ever and `contact_retention_blocked` never fell.
#
# This sweep gives that wait a bound: `contact_purged_at` older than the re-entry window moves the
# row to a terminal state ALREADY ALLOWED by ALLOWED_TRANSITIONS — 'needs_enrollment' → 'expired'
# (the buyer did not come back, like an abandoned hosted page), 'resolving' / 'quoting' → 'failed'
# — with `contact_reentry_lapsed`. It does not widen the state machine.
#
# IT NEVER TOUCHES A ROW WITH ANY DISPATCH EVIDENCE. A quoting row may have created a checkout,
# and terminalising it locally would be our ledger deciding a payment outcome on a clock. So the
# predicate requires all of: no dispatch fence (`checkout_dispatch_key IS NULL`), no stored
# checkout or order id, version-1 dispatch tracking for 'quoting' (a legacy row is unknown, never
# negative proof; 'resolving' and 'needs_enrollment' cannot have dispatched, because no edge leads
# back to them from 'quoting'), no `observed` journal event, and no `started` journal event without
# its own `not_created` receipt. An unclaimed row only: a live worker's lease is left alone.
#
# LEGACY ROWS (paused before migration 256): `last_error_code = 'contact_retention_elapsed'` with
# `contact_purged_at` NULL and `dispatch_tracking_version` NULL. They cannot be resumed (restore
# requires tracking version 1), so without this they would hold `contact_retention_blocked` above
# zero for ever. Only 'resolving' / 'needs_enrollment' qualify -- nothing in those states can have
# dispatched, while a legacy 'quoting' row may have and stays excluded -- and their window is
# measured from `state_entered_at`, which no claim, release, requeue, scrub or resume rewrites
# (only a state change does; tests/test_reap_agentic_ledger.py pins both facts). NOT
# `updated_at`, which every release bumps. The scrub stamps `contact_purged_at` on every row it
# pauses since 256, so a modern row never takes the legacy branch.
#
# The predicate is repeated at the top level for the same post-lock re-check reason the other
# sweeps carry it; that is also what makes it race cleanly with the owner's resume, which clears
# `contact_purged_at` (and with a dispatch, which sets the fence) in its own single UPDATE.
_LAPSE_CONTACT_REENTRY_SQL = """
    UPDATE reap_agentic_purchases
       SET state = CASE WHEN state = 'needs_enrollment' THEN 'expired' ELSE 'failed' END,
           last_error_code = 'contact_reentry_lapsed',
           shipping_address = NULL,
           buyer_email = NULL,
           offer_code = NULL,
           claimed_by = NULL,
           claimed_at = NULL,
           terminal_at = clock_timestamp(),
           state_entered_at = clock_timestamp(),
           updated_at = clock_timestamp()
     WHERE state IN ('resolving', 'needs_enrollment', 'quoting')
       AND claimed_by IS NULL
       AND (contact_purged_at IS NOT NULL
            OR (state IN ('resolving', 'needs_enrollment')
                AND contact_purged_at IS NULL AND dispatch_tracking_version IS NULL
                AND last_error_code = 'contact_retention_elapsed'))
       AND COALESCE(contact_purged_at, state_entered_at) < clock_timestamp() - (:window_seconds * INTERVAL '1 second')
       AND checkout_dispatch_key IS NULL AND reap_checkout_id IS NULL AND reap_order_id IS NULL
       AND (state <> 'quoting' OR dispatch_tracking_version = 1)
       AND NOT EXISTS (SELECT 1 FROM reap_checkout_dispatch_events o
                        WHERE o.purchase_id = reap_agentic_purchases.id AND o.event_type = 'observed')
       AND NOT EXISTS (SELECT 1 FROM reap_checkout_dispatch_events s
                        WHERE s.purchase_id = reap_agentic_purchases.id AND s.event_type = 'started'
                          AND NOT EXISTS (SELECT 1 FROM reap_checkout_dispatch_events n
                                           WHERE n.purchase_id = s.purchase_id
                                             AND n.dispatch_key = s.dispatch_key
                                             AND n.event_type = 'not_created'))
       AND id IN (
        SELECT p.id FROM reap_agentic_purchases p
         WHERE p.state IN ('resolving', 'needs_enrollment', 'quoting')
           AND p.claimed_by IS NULL
           AND (p.contact_purged_at IS NOT NULL
                OR (p.state IN ('resolving', 'needs_enrollment')
                    AND p.contact_purged_at IS NULL AND p.dispatch_tracking_version IS NULL
                    AND p.last_error_code = 'contact_retention_elapsed'))
           AND COALESCE(p.contact_purged_at, p.state_entered_at) < clock_timestamp() - (:window_seconds * INTERVAL '1 second')
           AND p.checkout_dispatch_key IS NULL AND p.reap_checkout_id IS NULL AND p.reap_order_id IS NULL
           AND (p.state <> 'quoting' OR p.dispatch_tracking_version = 1)
           AND NOT EXISTS (SELECT 1 FROM reap_checkout_dispatch_events o
                            WHERE o.purchase_id = p.id AND o.event_type = 'observed')
           AND NOT EXISTS (SELECT 1 FROM reap_checkout_dispatch_events s
                            WHERE s.purchase_id = p.id AND s.event_type = 'started'
                              AND NOT EXISTS (SELECT 1 FROM reap_checkout_dispatch_events n
                                               WHERE n.purchase_id = s.purchase_id
                                                 AND n.dispatch_key = s.dispatch_key
                                                 AND n.event_type = 'not_created'))
         ORDER BY COALESCE(p.contact_purged_at, p.state_entered_at) ASC, p.id ASC
         LIMIT :limit
     )
    RETURNING id
"""

_LAPSE_CONTACT_REENTRY_SQL_SQLITE = """
    UPDATE reap_agentic_purchases
       SET state = CASE WHEN state = 'needs_enrollment' THEN 'expired' ELSE 'failed' END,
           last_error_code = 'contact_reentry_lapsed',
           shipping_address = NULL,
           buyer_email = NULL,
           offer_code = NULL,
           claimed_by = NULL,
           claimed_at = NULL,
           terminal_at = CURRENT_TIMESTAMP,
           state_entered_at = CURRENT_TIMESTAMP,
           updated_at = CURRENT_TIMESTAMP
     WHERE state IN ('resolving', 'needs_enrollment', 'quoting')
       AND claimed_by IS NULL
       AND (contact_purged_at IS NOT NULL
            OR (state IN ('resolving', 'needs_enrollment')
                AND contact_purged_at IS NULL AND dispatch_tracking_version IS NULL
                AND last_error_code = 'contact_retention_elapsed'))
       AND COALESCE(contact_purged_at, state_entered_at) < datetime('now', :window)
       AND checkout_dispatch_key IS NULL AND reap_checkout_id IS NULL AND reap_order_id IS NULL
       AND (state <> 'quoting' OR dispatch_tracking_version = 1)
       AND NOT EXISTS (SELECT 1 FROM reap_checkout_dispatch_events o
                        WHERE o.purchase_id = reap_agentic_purchases.id AND o.event_type = 'observed')
       AND NOT EXISTS (SELECT 1 FROM reap_checkout_dispatch_events s
                        WHERE s.purchase_id = reap_agentic_purchases.id AND s.event_type = 'started'
                          AND NOT EXISTS (SELECT 1 FROM reap_checkout_dispatch_events n
                                           WHERE n.purchase_id = s.purchase_id
                                             AND n.dispatch_key = s.dispatch_key
                                             AND n.event_type = 'not_created'))
       AND id IN (
        SELECT p.id FROM reap_agentic_purchases p
         WHERE p.state IN ('resolving', 'needs_enrollment', 'quoting')
           AND p.claimed_by IS NULL
           AND (p.contact_purged_at IS NOT NULL
                OR (p.state IN ('resolving', 'needs_enrollment')
                    AND p.contact_purged_at IS NULL AND p.dispatch_tracking_version IS NULL
                    AND p.last_error_code = 'contact_retention_elapsed'))
           AND COALESCE(p.contact_purged_at, p.state_entered_at) < datetime('now', :window)
           AND p.checkout_dispatch_key IS NULL AND p.reap_checkout_id IS NULL AND p.reap_order_id IS NULL
           AND (p.state <> 'quoting' OR p.dispatch_tracking_version = 1)
           AND NOT EXISTS (SELECT 1 FROM reap_checkout_dispatch_events o
                            WHERE o.purchase_id = p.id AND o.event_type = 'observed')
           AND NOT EXISTS (SELECT 1 FROM reap_checkout_dispatch_events s
                            WHERE s.purchase_id = p.id AND s.event_type = 'started'
                              AND NOT EXISTS (SELECT 1 FROM reap_checkout_dispatch_events n
                                               WHERE n.purchase_id = s.purchase_id
                                                 AND n.dispatch_key = s.dispatch_key
                                                 AND n.event_type = 'not_created'))
         ORDER BY COALESCE(p.contact_purged_at, p.state_entered_at) ASC, p.id ASC
         LIMIT :limit
     )
    RETURNING id
"""

_LAPSE_CONTACT_REENTRY_SOURCE_STATES = _states_in(_LAPSE_CONTACT_REENTRY_SQL, "WHERE state IN (")

#: The contact re-entry window's bounds (seconds). The poller's dial
#: (REAP_AGENTIC_CONTACT_REENTRY_WINDOW_SECONDS) uses the same numbers.
CONTACT_REENTRY_WINDOW_SECONDS_DEFAULT = 86400
CONTACT_REENTRY_WINDOW_SECONDS_MIN = 3600
CONTACT_REENTRY_WINDOW_SECONDS_MAX = 604800


async def lapse_contact_reentry(
    *, window_seconds: int = CONTACT_REENTRY_WINDOW_SECONDS_DEFAULT, limit: int = 200
) -> List[str]:
    """Terminate contact-paused pre-checkout rows whose owner did not re-enter contact in time.

    Returns the ids that moved. One bounded, guarded UPDATE, no provider call, no transaction.
    'needs_enrollment' → 'expired'; 'resolving' / 'quoting' → 'failed'; both with
    `last_error_code = 'contact_reentry_lapsed'`. Rows with ANY dispatch evidence, a live claim,
    or a contact purge younger than `window_seconds` are untouched; see the note above the
    statement. The owner's resume inside the window is unaffected. Legacy (pre-256) paused
    'resolving' / 'needs_enrollment' rows with no `contact_purged_at` are measured from
    `state_entered_at` instead.
    """
    seconds = _require_int(
        window_seconds, "window_seconds",
        minimum=CONTACT_REENTRY_WINDOW_SECONDS_MIN, maximum=CONTACT_REENTRY_WINDOW_SECONDS_MAX,
    )
    capped = _sweep_limit(limit)
    if IS_POSTGRES:
        rows = await database.fetch_all(
            _LAPSE_CONTACT_REENTRY_SQL, {"window_seconds": seconds, "limit": capped}
        )
    else:
        rows = await database.fetch_all(
            _LAPSE_CONTACT_REENTRY_SQL_SQLITE, {"window": f"-{seconds} seconds", "limit": capped}
        )
    return [str(r["id"]) for r in rows]


async def fail_exhausted_purchases(
    max_attempts: int, *, limit: int = 200, include_processing: bool = False,
    precheckout_enabled: bool = True, pilot_scope: Optional[Mapping[str, Any]] = None
) -> List[str]:
    """Fail non-terminal purchases claimed `max_attempts` times or more; return the ids.

    `attempts` counts claims outside the human-wait states, not actual retries.
    Checkout-backed awaiting_approval/processing rows are ALWAYS excluded, including when
    include_processing=True: an attempt counter is not authoritative payment evidence.
    The optional flag only covers processing rows without a persisted checkout. Resolve a
    genuine payment through the provider-read step or an explicitly audited repair instead.

    BOUNDED, for the same reason as the expire sweep.

    UNFENCED, like the expire sweep: it takes no `holder` and can terminate a purchase a live
    worker holds. The worker's next write then returns None through the fence, which the poller
    must read as "re-read", never as "retry harder".
    """
    attempts_bound = _require_int(max_attempts, "max_attempts", minimum=1)
    capped = _sweep_limit(limit)
    params = {
        "max_attempts": attempts_bound,
        "limit": capped,
        "include_processing": 1 if include_processing else 0,
        "precheckout_enabled": int(precheckout_enabled), "pilot_scope": _scope_param(pilot_scope),
    }
    if IS_POSTGRES:
        rows = await database.fetch_all(_FAIL_EXHAUSTED_SQL, params)
    else:
        rows = await database.fetch_all(_FAIL_EXHAUSTED_SQL_SQLITE, params)
    return [str(r["id"]) for r in rows]


# ── the stuck count — READ ONLY ──────────────────────────────────────────────────────────────
#
# HOW MANY PURCHASES ARE MORE THAN `stuck_after` PAST THE LAST MOMENT THIS RAIL'S OWN RULES LET
# THEM STAY WHERE THEY ARE. The poller puts the number on its report line and Cloud Monitoring
# alerts on it (infra/gcp/setup_monitoring.sh); nothing in the state machine reads it.
#
# "In a non-terminal state for a long time" is NOT the definition, because two states wait on a
# PERSON and are allowed to. The deadline each row is measured from:
#
#   quoting, processing   `state_entered_at`. These are OUR work (and Reap's): nothing in them
#                         waits on anybody, and 'processing' is the row whose buyer has ALREADY
#                         APPROVED — the one case with no sweep behind it at all.
#   resolving             `state_entered_at` as well, EXCEPT while the row is holding at
#                         `enrollment_settling` — the wait on Reap flipping a just-finished
#                         enrollment ACTIVE, which the claim statement above exempts from
#                         `attempts` with this same predicate. That hold is bounded by the
#                         enrollment grace, so it gets the grace added.
#   needs_enrollment      the expire sweep's own two clocks: `hosted_url_expires_at` + the grace,
#   awaiting_approval     or `hosted_url_expires_at` exactly, and for both the absolute
#                         `state_entered_at + max_age` fallback. A buyer with a LIVE hosted page
#                         is waiting legitimately and is never counted; a row the sweep should
#                         have expired `stuck_after` ago, and which is still here, is.
#
# THE MARGIN IS ON THE DEADLINE, NOT ON THE AGE, for the two waiting states. The poller reads this
# AFTER its claim loop, which can run for minutes after the expire sweep did; "overdue at all"
# would count a row whose page died in that gap, one tick before the sweep takes it.
#
# The top-level `state IN (…)` is what `idx_reap_agentic_purchases_state_poll (state, …)` serves:
# the read touches the non-terminal rows — a handful — and never the terminal history.
_COUNT_STUCK_PURCHASES_SQL = """
    SELECT COUNT(*) AS stuck FROM reap_agentic_purchases
     WHERE state IN ('resolving', 'needs_enrollment', 'quoting', 'awaiting_approval', 'processing')
       AND (:reconciliation_only = 0 OR ((state = 'awaiting_approval' OR state = 'processing') AND reap_checkout_id IS NOT NULL))
       AND (CAST(:pilot_scope AS TEXT) IS NULL OR state NOT IN ('resolving', 'needs_enrollment', 'quoting') OR COALESCE((CAST(agent_id AS TEXT) IN (SELECT value FROM jsonb_array_elements_text(CAST(:pilot_scope AS jsonb)->'agent_ids')) AND CAST(CASE WHEN lower(substr(merchant_domain,1,4))='www.' THEN lower(substr(merchant_domain,5)) ELSE lower(merchant_domain) END AS TEXT) IN (SELECT value FROM jsonb_array_elements_text(CAST(:pilot_scope AS jsonb)->'merchant_domains')) AND CAST(market_country AS TEXT) IN (SELECT value FROM jsonb_array_elements_text(CAST(:pilot_scope AS jsonb)->'markets')) AND CAST(product_key AS TEXT) IN (SELECT value FROM jsonb_array_elements_text(CAST(:pilot_scope AS jsonb)->'product_keys')) AND CAST(quantity AS TEXT) IN (SELECT value FROM jsonb_array_elements_text(CAST(:pilot_scope AS jsonb)->'quantities')) AND (NOT jsonb_exists(CAST(:pilot_scope AS jsonb), 'variant_keys') OR (
                variant_key IN (SELECT value FROM jsonb_array_elements_text(CAST(:pilot_scope AS jsonb)->'variant_keys'))
                AND currency = CAST(:pilot_scope AS jsonb)->>'currency'
                AND quantity > 0 AND our_price_minor > 0
                AND our_price_minor <= CAST(CAST(:pilot_scope AS jsonb)->>'max_total_minor' AS BIGINT) / quantity))), FALSE))
       AND NOT (substr(COALESCE(last_error_code,''),1,21) = 'checkout_unresolvable' AND substr(last_error_code,22,1) = chr(58))
       AND COALESCE(last_error_code,'') <> 'contact_retention_elapsed'
       AND NOT ((state = 'resolving' OR state = 'needs_enrollment' OR state = 'quoting') AND contact_purged_at IS NOT NULL)
       AND (
            (state IN ('resolving', 'quoting', 'processing')
             AND state_entered_at < clock_timestamp() - (:stuck_seconds * INTERVAL '1 second')
             AND (state_entered_at
                      < clock_timestamp() - (:stuck_grace_seconds * INTERVAL '1 second')
                  OR NOT (state = 'resolving'
                          AND COALESCE(last_error_code, '') = 'enrollment_settling')))
            OR (state = 'awaiting_approval'
             AND hosted_url_expires_at IS NOT NULL
             AND hosted_url_expires_at
                 < clock_timestamp() - (:stuck_seconds * INTERVAL '1 second'))
            OR (state = 'needs_enrollment'
             AND hosted_url_expires_at IS NOT NULL
             AND hosted_url_expires_at
                 < clock_timestamp() - (:stuck_grace_seconds * INTERVAL '1 second'))
            OR (state IN ('needs_enrollment', 'awaiting_approval')
             AND state_entered_at
                 < clock_timestamp() - (:stuck_max_age_seconds * INTERVAL '1 second'))
       )
"""

_COUNT_STUCK_PURCHASES_SQL_SQLITE = """
    SELECT COUNT(*) AS stuck FROM reap_agentic_purchases
     WHERE state IN ('resolving', 'needs_enrollment', 'quoting', 'awaiting_approval', 'processing')
       AND (:reconciliation_only = 0 OR ((state = 'awaiting_approval' OR state = 'processing') AND reap_checkout_id IS NOT NULL))
       AND (CAST(:pilot_scope AS TEXT) IS NULL OR state NOT IN ('resolving', 'needs_enrollment', 'quoting') OR COALESCE((agent_id IN (SELECT value FROM json_each(:pilot_scope, '$.agent_ids')) AND (CASE WHEN lower(substr(merchant_domain,1,4))='www.' THEN lower(substr(merchant_domain,5)) ELSE lower(merchant_domain) END) IN (SELECT value FROM json_each(:pilot_scope, '$.merchant_domains')) AND market_country IN (SELECT value FROM json_each(:pilot_scope, '$.markets')) AND product_key IN (SELECT value FROM json_each(:pilot_scope, '$.product_keys')) AND quantity IN (SELECT value FROM json_each(:pilot_scope, '$.quantities')) AND (json_type(:pilot_scope, '$.variant_keys') IS NULL OR (
                variant_key IN (SELECT value FROM json_each(:pilot_scope, '$.variant_keys'))
                AND currency = json_extract(:pilot_scope, '$.currency')
                AND quantity > 0 AND our_price_minor > 0
                AND our_price_minor <= json_extract(:pilot_scope, '$.max_total_minor') / quantity))), FALSE))
       AND NOT (substr(COALESCE(last_error_code,''),1,21) = 'checkout_unresolvable' AND substr(last_error_code,22,1) = char(58))
       AND COALESCE(last_error_code,'') <> 'contact_retention_elapsed'
       AND NOT ((state = 'resolving' OR state = 'needs_enrollment' OR state = 'quoting') AND contact_purged_at IS NOT NULL)
       AND (
            (state IN ('resolving', 'quoting', 'processing')
             AND state_entered_at < datetime('now', :stuck_window)
             AND (state_entered_at < datetime('now', :stuck_grace_window)
                  OR NOT (state = 'resolving'
                          AND COALESCE(last_error_code, '') = 'enrollment_settling')))
            OR (state = 'awaiting_approval'
             AND hosted_url_expires_at IS NOT NULL
             AND hosted_url_expires_at < datetime('now', :stuck_window))
            OR (state = 'needs_enrollment'
             AND hosted_url_expires_at IS NOT NULL
             AND hosted_url_expires_at < datetime('now', :stuck_grace_window))
            OR (state IN ('needs_enrollment', 'awaiting_approval')
             AND state_entered_at < datetime('now', :stuck_max_age_window))
       )
"""

# Parsed out of the statement, like every other state list here. Tests hold the three against the
# claim's and the expire sweep's own lists, so a state added to the machine cannot be left out of
# the count, and a state the sweep starts bounding cannot stay on the wrong side of it.
_STUCK_COUNTED_STATES = _states_in(_COUNT_STUCK_PURCHASES_SQL, "WHERE state IN (")
_STUCK_WORK_STATES = _states_in(_COUNT_STUCK_PURCHASES_SQL, "(state IN (")
_STUCK_HUMAN_WAIT_STATES = _states_in(_COUNT_STUCK_PURCHASES_SQL, "OR (state IN (")


async def count_stuck_purchases(
    *,
    stuck_after_seconds: int,
    reconciliation_only: bool = False,
    pilot_scope: Optional[Mapping[str, Any]] = None,
    max_age_seconds: int = 3600,
    enrollment_grace_seconds: int = ENROLLMENT_GRACE_SECONDS_DEFAULT,
) -> int:
    """How many non-terminal purchases are more than `stuck_after_seconds` past their deadline.

    READ ONLY: one COUNT, no row returned, nothing written. See the note above the statement for
    what "deadline" means in each state — it is not the row's age in the two states that wait on
    a buyer.

    `max_age_seconds` and `enrollment_grace_seconds` MUST BE THE VALUES THE EXPIRE SWEEP WAS
    GIVEN. They are what makes a waiting row's deadline the sweep's own; a caller passing
    different numbers is counting against a rule nothing enforces.

    A COUNT, NEVER IDS. The poller's report carries counts only, and a caller that had the ids
    would be one refactor away from logging them.
    """
    stuck_after = _require_int(stuck_after_seconds, "stuck_after_seconds", minimum=60)
    max_age = _require_int(max_age_seconds, "max_age_seconds", minimum=60)
    grace = _require_int(
        enrollment_grace_seconds,
        "enrollment_grace_seconds",
        minimum=0,
        maximum=ENROLLMENT_GRACE_SECONDS_MAX,
    )
    if IS_POSTGRES:
        row = await database.fetch_one(
            _COUNT_STUCK_PURCHASES_SQL,
            {
                "reconciliation_only": int(reconciliation_only), "pilot_scope": _scope_param(pilot_scope),
                "stuck_seconds": stuck_after,
                "stuck_grace_seconds": stuck_after + grace,
                "stuck_max_age_seconds": stuck_after + max_age,
            },
        )
    else:
        row = await database.fetch_one(
            _COUNT_STUCK_PURCHASES_SQL_SQLITE,
            {
                "reconciliation_only": int(reconciliation_only), "pilot_scope": _scope_param(pilot_scope),
                "stuck_window": f"-{stuck_after} seconds",
                "stuck_grace_window": f"-{stuck_after + grace} seconds",
                "stuck_max_age_window": f"-{stuck_after + max_age} seconds",
            },
        )
    return int(row["stuck"]) if row is not None else 0


_COUNT_CHECKOUT_NEEDS_HUMAN_SQL = """
    SELECT count(*) AS n FROM reap_agentic_purchases
     WHERE (state IN ('awaiting_approval','processing') AND reap_checkout_id IS NOT NULL
       AND substr(COALESCE(last_error_code,''),1,21)='checkout_unresolvable'
       AND substr(last_error_code,22,1)=chr(58))
       OR (state='quoting' AND (checkout_dispatch_key IS NOT NULL OR COALESCE(dispatch_tracking_version,0) <> 1))
       OR (state='awaiting_approval' AND reap_checkout_id IS NULL AND COALESCE(dispatch_tracking_version,0) <> 1)
"""
_COUNT_CHECKOUT_NEEDS_HUMAN_SQL_SQLITE = """
    SELECT count(*) AS n FROM reap_agentic_purchases
     WHERE (state IN ('awaiting_approval','processing') AND reap_checkout_id IS NOT NULL
       AND substr(COALESCE(last_error_code,''),1,21)='checkout_unresolvable'
       AND substr(last_error_code,22,1)=char(58))
       OR (state='quoting' AND (checkout_dispatch_key IS NOT NULL OR COALESCE(dispatch_tracking_version,0) <> 1))
       OR (state='awaiting_approval' AND reap_checkout_id IS NULL AND COALESCE(dispatch_tracking_version,0) <> 1)
"""


async def count_checkout_needs_human() -> int:
    """Only explicitly classified unresolved reads; never general transport/refusal errors. Three cohorts:
    a stored checkout classified `checkout_unresolvable:`; a `quoting` row whose create may have reached Reap
    (a dispatch fence, or no version-1 tracking); and a LEGACY `awaiting_approval` row with no checkout id and
    no version-1 tracking. The expire sweep refuses that last one (a legacy row's missing id is unknown, never
    negative proof), and in reconciliation-only mode nothing claims it, so without this count it would wait
    for ever, unseen. A read: counting changes nothing."""
    if IS_POSTGRES:
        row = await database.fetch_one(_COUNT_CHECKOUT_NEEDS_HUMAN_SQL)
    else:
        row = await database.fetch_one(_COUNT_CHECKOUT_NEEDS_HUMAN_SQL_SQLITE)
    return int(row['n']) if row is not None else 0


async def count_contact_retention_blocked() -> int:
    """Privacy-blocked work is preserved operator work, not ordinary retryable stuck work."""
    return int(await database.fetch_val(
        "SELECT count(*) FROM reap_agentic_purchases WHERE state IN ('resolving','needs_enrollment','quoting') AND (last_error_code='contact_retention_elapsed' OR contact_purged_at IS NOT NULL)"
    ) or 0)


# ── enrollments ──────────────────────────────────────────────────────────────────────────────

# THE BUYER'S PENDING ENROLLMENTS, AND WHETHER EACH ONE'S HOSTED LINK IS ALREADY DEAD.
#
# `hosted_url_expired` is computed HERE, on the server's clock (property 4), because it is the
# guard `upsert_pending_enrollment` refuses on and a guard must not depend on the clock of
# whichever pod happens to run it. A row that HAS a link but NO recorded expiry (Reap's
# `expiresAt` is spec-optional, and `_parse_ts` answers None on a format it cannot read) is
# judged against `created_at + :session_seconds` — Reap's hosted-session lifetime — rather than
# treated as live for ever: that was a dead link replayed to every later purchase (review of
# #2483, P2-2). A row with no link at all (a create whose response was lost) is never "expired":
# its replay is how the lost response is recovered.
#
# EVERY pending row, OLDEST FIRST, not "the newest one". One pending row per buyer is what the
# rail wants and what `uq_reap_agentic_enrollments_one_pending` (migration 252) enforces — but
# on a database where that index is not yet applied (production applies migrations by hand; the
# self-heal creates it at startup and skips it if duplicates already exist), two purchases of
# one buyer can each mint one. Returning only the newest then left the older one — possibly the
# one the buyer finished — pending here and ACTIVE at Reap: the stranding #2483 fixes. So the
# caller sees them all and reconciles every one; the order is DETERMINISTIC (created_at, then
# id), which "newest by created_at DESC" inside one second was not.
_SELECT_PENDING_ENROLLMENTS_SQL = """
    SELECT id, buyer_ref, agent_id, reap_enrollment_id, status, reap_status,
           hosted_url, hosted_url_expires_at, hosted_url_expiry_invalid, card_network, card_last4,
           created_at, updated_at,
           CASE WHEN hosted_url_expires_at IS NOT NULL
                THEN CASE WHEN hosted_url_expires_at <= clock_timestamp() THEN 1 ELSE 0 END
                WHEN hosted_url IS NOT NULL
                THEN CASE WHEN created_at
                               <= clock_timestamp() - (:session_seconds * INTERVAL '1 second')
                          THEN 1 ELSE 0 END
                ELSE 0 END AS hosted_url_expired
      FROM reap_agentic_enrollments
     WHERE buyer_ref = :buyer_ref AND status = 'pending'
     ORDER BY created_at ASC, id ASC
"""

_SELECT_PENDING_ENROLLMENTS_SQL_SQLITE = """
    SELECT id, buyer_ref, agent_id, reap_enrollment_id, status, reap_status,
           hosted_url, hosted_url_expires_at, hosted_url_expiry_invalid, card_network, card_last4,
           created_at, updated_at,
           CASE WHEN hosted_url_expires_at IS NOT NULL
                THEN CASE WHEN hosted_url_expires_at <= CURRENT_TIMESTAMP THEN 1 ELSE 0 END
                WHEN hosted_url IS NOT NULL
                THEN CASE WHEN created_at <= datetime('now', :session_window)
                          THEN 1 ELSE 0 END
                ELSE 0 END AS hosted_url_expired
      FROM reap_agentic_enrollments
     WHERE buyer_ref = :buyer_ref AND status = 'pending'
     ORDER BY created_at ASC, id ASC
"""

_UPDATE_PENDING_ENROLLMENT_SQL = """
    UPDATE reap_agentic_enrollments
       SET agent_id = COALESCE(:agent_id, agent_id),
           reap_enrollment_id = COALESCE(:reap_enrollment_id, reap_enrollment_id),
           reap_status = COALESCE(:reap_status, reap_status),
           hosted_url = COALESCE(:hosted_url, hosted_url),
           hosted_url_expires_at = COALESCE(:hosted_url_expires_at, hosted_url_expires_at),
           hosted_url_expiry_invalid = COALESCE(:hosted_url_expiry_invalid, hosted_url_expiry_invalid),
           updated_at = clock_timestamp()
     WHERE id = :id
       AND buyer_ref = :buyer_ref
       AND status = 'pending'
    RETURNING *
"""

_UPDATE_PENDING_ENROLLMENT_SQL_SQLITE = """
    UPDATE reap_agentic_enrollments
       SET agent_id = COALESCE(:agent_id, agent_id),
           reap_enrollment_id = COALESCE(:reap_enrollment_id, reap_enrollment_id),
           reap_status = COALESCE(:reap_status, reap_status),
           hosted_url = COALESCE(:hosted_url, hosted_url),
           hosted_url_expires_at = COALESCE(:hosted_url_expires_at, hosted_url_expires_at),
           hosted_url_expiry_invalid = COALESCE(:hosted_url_expiry_invalid, hosted_url_expiry_invalid),
           updated_at = CURRENT_TIMESTAMP
     WHERE id = :id
       AND buyer_ref = :buyer_ref
       AND status = 'pending'
    RETURNING *
"""

_SELECT_PURCHASE_LEASE_SQL = """
    SELECT 1
      FROM reap_agentic_purchases
     WHERE id = :purchase_id
       AND buyer_ref = :buyer_ref
       AND claimed_by = :worker_id
       AND state IN ('resolving', 'needs_enrollment')
"""

_UPDATE_PENDING_ENROLLMENT_FENCED_SQL = """
    WITH locked_purchase AS MATERIALIZED (
        SELECT id
          FROM reap_agentic_purchases
         WHERE id = :purchase_id
           AND buyer_ref = :buyer_ref
           AND claimed_by = :worker_id
           AND state IN ('resolving', 'needs_enrollment')
           FOR UPDATE
    )
    UPDATE reap_agentic_enrollments AS e
       SET agent_id = COALESCE(:agent_id, e.agent_id),
           reap_enrollment_id = COALESCE(:reap_enrollment_id, e.reap_enrollment_id),
           reap_status = COALESCE(:reap_status, e.reap_status),
           hosted_url = COALESCE(:hosted_url, e.hosted_url),
           hosted_url_expires_at = COALESCE(:hosted_url_expires_at, e.hosted_url_expires_at),
           hosted_url_expiry_invalid = COALESCE(:hosted_url_expiry_invalid, e.hosted_url_expiry_invalid),
           updated_at = clock_timestamp()
      FROM locked_purchase
     WHERE e.id = :id
       AND e.buyer_ref = :buyer_ref
       AND e.status = 'pending'
    RETURNING e.*
"""

_UPDATE_PENDING_ENROLLMENT_FENCED_SQL_SQLITE = """
    UPDATE reap_agentic_enrollments
       SET agent_id = COALESCE(:agent_id, agent_id),
           reap_enrollment_id = COALESCE(:reap_enrollment_id, reap_enrollment_id),
           reap_status = COALESCE(:reap_status, reap_status),
           hosted_url = COALESCE(:hosted_url, hosted_url),
           hosted_url_expires_at = COALESCE(:hosted_url_expires_at, hosted_url_expires_at),
           hosted_url_expiry_invalid = COALESCE(:hosted_url_expiry_invalid, hosted_url_expiry_invalid),
           updated_at = CURRENT_TIMESTAMP
     WHERE id = :id
       AND buyer_ref = :buyer_ref
       AND status = 'pending'
       AND EXISTS (
           SELECT 1 FROM reap_agentic_purchases
            WHERE id = :purchase_id
              AND buyer_ref = :buyer_ref
              AND claimed_by = :worker_id
              AND state IN ('resolving', 'needs_enrollment')
       )
    RETURNING *
"""

_INSERT_PENDING_ENROLLMENT_SQL = """
    INSERT INTO reap_agentic_enrollments (
        id, buyer_ref, agent_id, reap_enrollment_id, status, reap_status,
        hosted_url, hosted_url_expires_at, hosted_url_expiry_invalid
    ) VALUES (
        :id, :buyer_ref, :agent_id, :reap_enrollment_id, 'pending', :reap_status,
        :hosted_url, :hosted_url_expires_at, COALESCE(:hosted_url_expiry_invalid, FALSE)
    )
    RETURNING *
"""

_INSERT_PENDING_ENROLLMENT_FENCED_SQL = """
    WITH locked_purchase AS MATERIALIZED (
        SELECT id
          FROM reap_agentic_purchases
         WHERE id = :purchase_id
           AND buyer_ref = :buyer_ref
           AND claimed_by = :worker_id
           AND state IN ('resolving', 'needs_enrollment')
           FOR UPDATE
    )
    INSERT INTO reap_agentic_enrollments (
        id, buyer_ref, agent_id, reap_enrollment_id, status, reap_status,
        hosted_url, hosted_url_expires_at, hosted_url_expiry_invalid
    )
    SELECT CAST(:id AS VARCHAR(64)),
           CAST(:buyer_ref AS VARCHAR(128)),
           CAST(:agent_id AS VARCHAR(128)),
           CAST(:reap_enrollment_id AS VARCHAR(128)),
           'pending',
           CAST(:reap_status AS VARCHAR(64)),
           CAST(:hosted_url AS TEXT),
           CAST(:hosted_url_expires_at AS TIMESTAMPTZ),
           COALESCE(CAST(:hosted_url_expiry_invalid AS BOOLEAN), FALSE)
      FROM locked_purchase
    RETURNING *
"""

_INSERT_PENDING_ENROLLMENT_FENCED_SQL_SQLITE = """
    INSERT INTO reap_agentic_enrollments (
        id, buyer_ref, agent_id, reap_enrollment_id, status, reap_status,
        hosted_url, hosted_url_expires_at, hosted_url_expiry_invalid
    )
    SELECT :id, :buyer_ref, :agent_id, :reap_enrollment_id, 'pending', :reap_status,
           :hosted_url, :hosted_url_expires_at, COALESCE(:hosted_url_expiry_invalid, FALSE)
     WHERE EXISTS (
         SELECT 1 FROM reap_agentic_purchases
          WHERE id = :purchase_id
            AND buyer_ref = :buyer_ref
            AND claimed_by = :worker_id
            AND state IN ('resolving', 'needs_enrollment')
     )
    RETURNING *
"""

# THE DEMOTION — statement (a). Every OTHER active row for this buyer goes 'dead'. NOT in a
# transaction (see `mark_enrollment_active` for why this module cannot hold one on this driver),
# and NOT before the promotion: it runs only once the unique index has proved the target is
# activatable. Without it a buyer who re-enrols has two active cards and "which card did
# this buyer authorize?" has no answer — the purchase path would pick one arbitrarily. The
# partial unique index uq_reap_agentic_enrollments_one_active is the belt to this brace; on an
# engine or a database where that index is absent, this statement is the only thing holding the
# invariant.
#
# THE SUBSELECT IS GATED ON THE TARGET BEING ACTIVATABLE, and that gate is the fix for a real
# defect: `mark_enrollment_active(<id of a dead row>)` used to demote the buyer's live
# enrollment and THEN fail to promote the dead one, leaving the buyer with no active card at all
# — a worse state than the one they started in, reached by a call that answered None as though
# nothing had happened. With `AND status IN ('pending', 'active')` inside the subselect, a
# non-activatable target yields NULL, `buyer_ref = NULL` matches nothing, and the demotion is a
# no-op. The promotion below then also matches nothing, so the whole call is inert.
#
# 'active' is in that list as well as 'pending' so that re-activating the row that is ALREADY
# active stays idempotent (a redelivered webhook must not be punished); `id <> :id` keeps such a
# call from demoting its own target.
_DEMOTE_OTHER_ACTIVE_SQL = """
    UPDATE reap_agentic_enrollments
       SET status = 'dead',
           updated_at = clock_timestamp()
     WHERE status = 'active'
       AND id <> :id
       AND buyer_ref = (
           SELECT buyer_ref FROM reap_agentic_enrollments
            WHERE id = :id AND status IN ('pending', 'active')
       )
    RETURNING id
"""

_DEMOTE_OTHER_ACTIVE_SQL_SQLITE = """
    UPDATE reap_agentic_enrollments
       SET status = 'dead',
           updated_at = CURRENT_TIMESTAMP
     WHERE status = 'active'
       AND id <> :id
       AND buyer_ref = (
           SELECT buyer_ref FROM reap_agentic_enrollments
            WHERE id = :id AND status IN ('pending', 'active')
       )
    RETURNING id
"""

# STATEMENT (b). `status IN ('pending', 'active')` is a real guard, not a formality: without it,
# `mark_enrollment_active(<id of a DEAD row>)` RESURRECTS A REVOKED CARD. That is the whole
# reason `mark_enrollment_dead` exists, undone by a retry of an activation that should have
# stopped. 'active' is in the list so a redelivered webhook re-activating the row that is
# already active is idempotent rather than punished.
#
# tests/test_reap_agentic_ledger.py::test_activating_a_dead_row_with_no_competitor_stays_dead is
# what kills its removal. The older test could not: it had a competing active row, so deleting
# this conjunct still produced None — via the unique index, through the except, for entirely the
# wrong reason. A guard whose test passes for the wrong reason is not a tested guard.
_ACTIVATE_ENROLLMENT_SQL = """
    UPDATE reap_agentic_enrollments
       SET status = 'active',
           reap_enrollment_id = COALESCE(:reap_enrollment_id, reap_enrollment_id),
           reap_status = COALESCE(:reap_status, reap_status),
           card_network = COALESCE(:card_network, card_network),
           card_last4 = COALESCE(:card_last4, card_last4),
           hosted_url = NULL,
           hosted_url_expires_at = NULL,
           hosted_url_expiry_invalid = FALSE,
           updated_at = clock_timestamp()
     WHERE id = :id
       AND status IN ('pending', 'active')
    RETURNING *
"""

_ACTIVATE_ENROLLMENT_SQL_SQLITE = """
    UPDATE reap_agentic_enrollments
       SET status = 'active',
           reap_enrollment_id = COALESCE(:reap_enrollment_id, reap_enrollment_id),
           reap_status = COALESCE(:reap_status, reap_status),
           card_network = COALESCE(:card_network, card_network),
           card_last4 = COALESCE(:card_last4, card_last4),
           hosted_url = NULL,
           hosted_url_expires_at = NULL,
           hosted_url_expiry_invalid = FALSE,
           updated_at = CURRENT_TIMESTAMP
     WHERE id = :id
       AND status IN ('pending', 'active')
    RETURNING *
"""

_MARK_ENROLLMENT_DEAD_SQL = """
    UPDATE reap_agentic_enrollments
       SET status = 'dead',
           reap_status = COALESCE(:reap_status, reap_status),
           hosted_url = NULL,
           hosted_url_expires_at = NULL,
           hosted_url_expiry_invalid = FALSE,
           updated_at = clock_timestamp()
     WHERE id = :id
       AND status <> 'dead'
    RETURNING *
"""

_MARK_ENROLLMENT_DEAD_SQL_SQLITE = """
    UPDATE reap_agentic_enrollments
       SET status = 'dead',
           reap_status = COALESCE(:reap_status, reap_status),
           hosted_url = NULL,
           hosted_url_expires_at = NULL,
           hosted_url_expiry_invalid = FALSE,
           updated_at = CURRENT_TIMESTAMP
     WHERE id = :id
       AND status <> 'dead'
    RETURNING *
"""

_SELECT_ACTIVE_ENROLLMENT_SQL = """
    SELECT * FROM reap_agentic_enrollments
     WHERE buyer_ref = :buyer_ref AND status = 'active'
     ORDER BY updated_at DESC, id DESC
     LIMIT 1
"""

# ── the two plain enrollment reads ───────────────────────────────────────────────────────────
#
# WHY THEY EXIST. Until now the ONLY enrollment read on this module was
# `get_active_enrollment(buyer_ref)`, and a purchase sitting in 'needs_enrollment' has by
# definition no ACTIVE enrollment — so the poller could not recover the partner's enrollment id
# for the row it was polling. services/reap_agentic_purchase.py (PR #2204) works around that
# today by calling `upsert_pending_enrollment(enrollment_id=…)` purely to get the row back, and
# says so in its own docstring: a WRITE used as a read. It bumps `updated_at`, and if the row
# stopped being pending in between it MINTS A FRESH PENDING ROW rather than returning the one
# asked for. These two reads retire that.
#
# AN EXPLICIT COLUMN LIST, NOT `SELECT *`, AND THAT IS THE POINT OF THE `_internal` PAIR. The
# enrollment table is small and none of it is card data beyond the network name and last four
# digits — but `agent_id` and `reap_status` are ours and upstream's respectively, and neither
# has a caller. A projection that names what it hands out is a projection whose growth is a
# deliberate edit, which is the same argument PUBLIC_PURCHASE_COLUMNS makes for purchases. `id`
# IS included although the by-id caller already holds it: it is the handle
# `get_enrollment_by_reap_id`'s caller needs to reach `mark_enrollment_active` /
# `mark_enrollment_dead`, and a read that cannot be acted on is not worth having.
#
# card_last4 IS IN THE PROJECTION and that is not a leak: four digits and a network name are
# exactly what migration 224 permits this table to hold, and they exist to be displayed. Nothing
# else from the partner's payload is here to hand out.
# The column list is written out in BOTH statements rather than built from one shared constant:
# an f-string or a `.format()` here would make these two statements invisible to
# tests/test_repo_sql_prepare_postgres.py, which is property 5 in the module header and the
# #1588 shape this file avoids everywhere else. A test asserts the two projections are identical.
_SELECT_ENROLLMENT_BY_ID_SQL = """
    SELECT id, buyer_ref, reap_enrollment_id, status, hosted_url, hosted_url_expires_at,
           card_network, card_last4, created_at, hosted_url_expiry_invalid
      FROM reap_agentic_enrollments
     WHERE id = :id
"""

# Reap's id is UNIQUE WHEN PRESENT (uq_reap_agentic_enrollments_reap_id), so this matches at most
# one row — no ORDER BY and no LIMIT, because there is nothing to choose between and a LIMIT here
# would quietly paper over a missing index on a database that lost it.
#
# A NULL argument matches NOTHING, by the same `NULL = NULL is NULL` property the ownership
# conjuncts rely on: every PENDING row has a NULL `reap_enrollment_id`, and a lookup that
# wildcarded on None would hand back an arbitrary one of them.
_SELECT_ENROLLMENT_BY_REAP_ID_SQL = """
    SELECT id, buyer_ref, reap_enrollment_id, status, hosted_url, hosted_url_expires_at,
           card_network, card_last4, created_at, hosted_url_expiry_invalid
      FROM reap_agentic_enrollments
     WHERE reap_enrollment_id = :reap_enrollment_id
"""


#: Reap's hosted-session lifetime, in seconds: how long an enrollment's hosted link lives when
#: Reap does not say. Measured, not assumed: every enrollment `nextAction.expiresAt` seen on
#: staging (2026-09-30, 04:05 and 11:21 attempts) was created + 15 min, the same 15 min the
#: approval page carries (see APPROVAL_WINDOW_LAPSED in the service), and
#: `services.reap_agentic_client.create_enrollment` states the same "about fifteen minutes". Used
#: ONLY for a link that arrived WITHOUT an expiry — a recorded `expiresAt` always wins.
HOSTED_SESSION_SECONDS = 900


class PendingEnrollmentExpired(RuntimeError):
    """`upsert_pending_enrollment` found a pending enrollment for the buyer whose hosted link is
    already DEAD. It refuses to hand that row back as "the" attempt.

    WHY A RAISE AND NOT A FRESH ROW. The only safe thing to do with a pending row whose link has
    expired depends on what REAP says about it, and this module never talks to Reap: on staging
    2026-09-30 exactly such a row was ACTIVE at Reap (the buyer finished; Reap flipped it 9 s
    after the link's expiry). Retiring it here would orphan a live card authorization; handing it
    back replays the dead link (the attempt id is the row id, so `create_enrollment` returns the
    SAME enrollment and its dead page); minting a second pending row breaks "one pending per
    buyer". So the caller must RECONCILE first — read Reap, then `mark_enrollment_active` or
    `mark_enrollment_dead` — and call again. `enrollment_id` names the row to reconcile.
    """

    def __init__(self, enrollment_id: str):
        super().__init__(
            f"pending enrollment {enrollment_id} has an expired hosted link; reconcile it with "
            "Reap (mark it active or dead) before minting another attempt"
        )
        self.enrollment_id = enrollment_id


class EnrollmentIdConflict(RuntimeError):
    """Reap handed back an enrollment id that ANOTHER row of ours already holds.

    `uq_reap_agentic_enrollments_reap_id` (migration 224) refused the write. Found by the review
    of #2483 (P1-1): retiring a pending row keeps its `reap_enrollment_id`, so a fresh mint whose
    create answer carries THAT id (Reap de-duplicating by owner, or an open session for the
    owner) raised a raw IntegrityError out of `advance` on every poll, for every later purchase
    of that buyer, until the attempt ceiling. Now it is this, named, and it carries what the
    caller needs to decide:

        enrollment_id  the row we were writing (our attempt); None when the write was an INSERT
        holder         the row that already holds the partner id, in the by-reap-id projection
    """

    def __init__(self, enrollment_id: Optional[str], holder: Dict[str, Any]):
        super().__init__(
            f"reap enrollment id is already held by enrollment {holder.get('id')} "
            f"(status {holder.get('status')}); not written onto {enrollment_id}"
        )
        self.enrollment_id = enrollment_id
        self.holder = holder


class EnrollmentAttemptUnavailable(RuntimeError):
    """The named attempt is no longer pending for this buyer. Never mint around it."""


class EnrollmentClaimLost(RuntimeError):
    """The fenced enrollment write saw no live lease for `(purchase_id, worker_id)`."""

    def __init__(self, purchase_id: str):
        super().__init__(
            f"purchase {purchase_id} is no longer held by this worker in an enrollable state"
        )
        self.purchase_id = purchase_id


class PendingEnrollmentTaken(RuntimeError):
    """An INSERT that carried a partner's answer was refused by
    `uq_reap_agentic_enrollments_one_pending`: another pending row for this buyer exists
    (`winner_id`). Raised rather than returning the winner, because returning it would silently
    drop the partner id and link the caller asked to store. A caller that carries NO partner
    fields is handed the winner instead (that is the ordinary two-purchases-one-buyer race)."""

    def __init__(self, winner_id: str):
        super().__init__(f"the buyer already has pending enrollment {winner_id}")
        self.winner_id = winner_id


async def get_pending_enrollments(buyer_ref: str) -> List[Dict[str, Any]]:
    """EVERY pending enrollment of the buyer, OLDEST FIRST. A READ; it writes nothing.

    Each row carries `hosted_url_expired` (bool, SERVER clock; see the note on the statement for
    the no-expiry rule) next to `id, buyer_ref, agent_id, reap_enrollment_id, status,
    reap_status, hosted_url, hosted_url_expires_at, card_network, card_last4, created_at,
    updated_at` — the whole row, as the `SELECT *` this replaced returned. It is what the
    purchase service reads before it mints an enrollment: a pending row that already has a
    `reap_enrollment_id` has been handed to a buyer, and the buyer may have FINISHED it, so it
    is reconciled with Reap rather than replayed or abandoned. Normally zero or one row; more
    only on a database without migration 252's index (see the statement).

    Exported for the same reason `get_active_enrollment` is: it is keyed on `buyer_ref`, which we
    minted and which a caller has already proved is theirs.
    """
    ref = _require_lookup_id(buyer_ref, "buyer_ref")
    if IS_POSTGRES:
        rows = await database.fetch_all(
            _SELECT_PENDING_ENROLLMENTS_SQL,
            {"buyer_ref": ref, "session_seconds": HOSTED_SESSION_SECONDS},
        )
    else:
        rows = await database.fetch_all(
            _SELECT_PENDING_ENROLLMENTS_SQL_SQLITE,
            {"buyer_ref": ref, "session_window": f"-{HOSTED_SESSION_SECONDS} seconds"},
        )
    out = []
    for row in rows:
        item = _enrollment(row)
        if item is not None:
            item["hosted_url_expired"] = bool(item.get("hosted_url_expired"))
            out.append(item)
    return out


async def get_pending_enrollment(buyer_ref: str) -> Optional[Dict[str, Any]]:
    """The buyer's OLDEST pending enrollment, or None — `get_pending_enrollments(buyer_ref)[0]`.

    Oldest, deterministically, not "newest": see `get_pending_enrollments`. A caller that must
    not miss a second pending row (the purchase service) reads the list.
    """
    rows = await get_pending_enrollments(buyer_ref)
    return rows[0] if rows else None


async def _holder_of(reap_enrollment_id: Optional[str]) -> Optional[Dict[str, Any]]:
    if not reap_enrollment_id:
        return None
    return _enrollment(
        await database.fetch_one(
            _SELECT_ENROLLMENT_BY_REAP_ID_SQL, {"reap_enrollment_id": reap_enrollment_id}
        )
    )


async def _has_purchase_lease(
    *, purchase_id: str, buyer_ref: str, worker_id: str
) -> bool:
    row = await database.fetch_one(
        _SELECT_PURCHASE_LEASE_SQL,
        {"purchase_id": purchase_id, "buyer_ref": buyer_ref, "worker_id": worker_id},
    )
    return row is not None


async def upsert_pending_enrollment(
    *,
    buyer_ref: str,
    agent_id: Optional[str] = None,
    reap_enrollment_id: Optional[str] = None,
    reap_status: Optional[str] = None,
    hosted_url: Optional[str] = None,
    hosted_url_expires_at: Optional[datetime] = None,
    enrollment_id: Optional[str] = None,
    hosted_url_expiry_invalid: Optional[bool] = None,
    purchase_id: Optional[str] = None,
    worker_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Mint or refresh the buyer's PENDING enrollment.

    Upsert rather than insert so a buyer has AT MOST ONE pending row: a second call for the same
    buyer finds the pending row and refreshes it rather than minting another. Existing 'active'
    and 'dead' rows are untouched — this only ever refreshes a pending one.

    When `purchase_id` and `worker_id` are provided (both required together), every write carries
    an authoritative `EXISTS (...)` holder fence requiring `claimed_by = :worker_id` on that
    buyer's purchase row in `('resolving', 'needs_enrollment')`, and raises `EnrollmentClaimLost`
    if lease ownership was lost.

    ── WITHOUT `enrollment_id`: "WHICH ATTEMPT IS THIS?" ───────────────────────────────────

    The row returned is the ATTEMPT: its id is the `attempt_id` the partner's idempotency key is
    built from, so returning an existing row means "replay that attempt". That is right for a
    row whose create never came back (a lost response is recovered by the replay) and for a
    row whose hosted link is still live. It is WRONG for a row whose link has already expired —
    the replay hands back the same dead page (staging 2026-09-30, purchases B and C). So when the
    buyer's pending row has `hosted_url_expires_at` in the past (SERVER clock), this RAISES
    `PendingEnrollmentExpired` instead of returning it. See that class for why neither minting a
    second row nor retiring this one is safe here. A pending row with NO expiry recorded is
    returned as before: nothing says its link is dead.

    With several pending rows (a database without migration 252's index), the OLDEST is the
    attempt, and ANY dead link among them raises — see `_the_attempt`.

    ── WITH `enrollment_id`: "WRITE WHAT THE PARTNER SAID ONTO THIS ATTEMPT" ───────────────

    No expiry check — the caller already holds the attempt and is recording the create's answer.

    ── THE TWO UNIQUE INDEXES, AND WHAT EACH REFUSAL BECOMES ────────────────────────────────

    uq_reap_agentic_enrollments_reap_id     the partner id is already on ANOTHER row of ours
                                            -> `EnrollmentIdConflict` (with that row). Never a
                                            raw driver error (review of #2483, P1-1).
    uq_reap_agentic_enrollments_one_pending the buyer already has a pending row (a concurrent
                                            mint won) -> the WINNER is returned when this call
                                            carried no partner fields (the ordinary race: both
                                            purchases then share one attempt), else
                                            `PendingEnrollmentTaken`.
    """
    if not (buyer_ref or "").strip():
        raise ValueError("buyer_ref is required")
    if (purchase_id is None) != (worker_id is None):
        raise ValueError("purchase_id and worker_id must be provided together")
    fenced = purchase_id is not None
    fence_params: Dict[str, Any] = {}
    if fenced:
        assert purchase_id is not None and worker_id is not None
        purchase_id = _require_lookup_id(purchase_id, "purchase_id")
        worker_id = _require_worker_id(worker_id, "worker_id")
        fence_params = {"purchase_id": purchase_id, "worker_id": worker_id}
    named_attempt = enrollment_id is not None
    if hosted_url_expiry_invalid is not None and type(hosted_url_expiry_invalid) is not bool:
        raise ValueError("hosted_url_expiry_invalid must be boolean")
    updates = {
        "agent_id": agent_id,
        "buyer_ref": buyer_ref,
        "hosted_url_expiry_invalid": hosted_url_expiry_invalid,
        "reap_enrollment_id": reap_enrollment_id,
        "reap_status": reap_status,
        "hosted_url": hosted_url,
        "hosted_url_expires_at": _bind_dt(hosted_url_expires_at),
    }
    if enrollment_id is None:
        if fenced and not await _has_purchase_lease(
            purchase_id=purchase_id, buyer_ref=buyer_ref, worker_id=worker_id
        ):
            raise EnrollmentClaimLost(purchase_id)
        existing = await _the_attempt(buyer_ref)
        enrollment_id = str(existing["id"]) if existing is not None else None
    if enrollment_id is not None:
        try:
            if fenced:
                if IS_POSTGRES:
                    updated = await database.fetch_one(
                        _UPDATE_PENDING_ENROLLMENT_FENCED_SQL,
                        {**updates, **fence_params, "id": enrollment_id},
                    )
                else:
                    updated = await database.fetch_one(
                        _UPDATE_PENDING_ENROLLMENT_FENCED_SQL_SQLITE,
                        {**updates, **fence_params, "id": enrollment_id},
                    )
            elif IS_POSTGRES:
                updated = await database.fetch_one(
                    _UPDATE_PENDING_ENROLLMENT_SQL, {**updates, "id": enrollment_id}
                )
            else:
                updated = await database.fetch_one(
                    _UPDATE_PENDING_ENROLLMENT_SQL_SQLITE, {**updates, "id": enrollment_id}
                )
        except Exception as exc:  # noqa: BLE001 — narrowed immediately
            # The UPDATE does not change `status` or `buyer_ref`, so the only unique index it
            # can trip is the partner-id one. Named, not raw — see EnrollmentIdConflict.
            if not _is_unique_violation(exc):
                raise
            holder = await _holder_of(reap_enrollment_id)
            if holder is None or str(holder.get("id")) == enrollment_id:
                raise
            raise EnrollmentIdConflict(enrollment_id, holder) from exc
        if updated is None and fenced and not await _has_purchase_lease(
            purchase_id=purchase_id, buyer_ref=buyer_ref, worker_id=worker_id
        ):
            raise EnrollmentClaimLost(purchase_id)
        if updated is None and named_attempt:
            raise EnrollmentAttemptUnavailable(enrollment_id)
        # None means the row stopped being pending between the read and the write (the buyer
        # finished enrolling). Fall through and mint a fresh pending row rather than resurrect
        # an active one.
        if updated is not None:
            result = _enrollment(updated)
            assert result is not None
            return result
    try:
        if fenced:
            if IS_POSTGRES:
                row = await database.fetch_one(
                    _INSERT_PENDING_ENROLLMENT_FENCED_SQL,
                    {**updates, **fence_params, "id": new_enrollment_id(), "buyer_ref": buyer_ref},
                )
            else:
                row = await database.fetch_one(
                    _INSERT_PENDING_ENROLLMENT_FENCED_SQL_SQLITE,
                    {**updates, **fence_params, "id": new_enrollment_id(), "buyer_ref": buyer_ref},
                )
        else:
            row = await database.fetch_one(
                _INSERT_PENDING_ENROLLMENT_SQL,
                {**updates, "id": new_enrollment_id(), "buyer_ref": buyer_ref},
            )
    except Exception as exc:  # noqa: BLE001 — narrowed immediately
        if not _is_unique_violation(exc):
            raise
        holder = await _holder_of(reap_enrollment_id)
        if holder is not None:
            raise EnrollmentIdConflict(None, holder) from exc
        # `uq_reap_agentic_enrollments_one_pending` (migration 252): another writer minted this
        # buyer's pending row between our read and this INSERT — two purchases of one buyer in
        # one tick. RE-READ AND USE THE WINNER, under the same expiry guard as the read above,
        # so both purchases share one attempt (and Reap's idempotency, one enrollment and one
        # link) instead of the buyer getting two.
        winner = await _the_attempt(buyer_ref)
        if winner is None:
            raise
        if any(value is not None for key, value in updates.items() if key not in {"agent_id", "buyer_ref"}):
            raise PendingEnrollmentTaken(str(winner["id"])) from exc
        return winner
    if row is None and fenced:
        raise EnrollmentClaimLost(purchase_id)
    created = _enrollment(row)
    if created is None:  # pragma: no cover
        raise RuntimeError("enrollment insert returned no row")
    return created


_SET_ENROLLMENT_EXPIRY_PROVENANCE_SQL = """
    UPDATE reap_agentic_enrollments
       SET hosted_url_expiry_invalid = :invalid,
           hosted_url = COALESCE(:hosted_url, hosted_url),
           hosted_url_expires_at = COALESCE(:expires, hosted_url_expires_at)
     WHERE id = :enrollment_id AND buyer_ref = :buyer_ref AND status = 'pending'
       AND EXISTS (SELECT 1 FROM reap_agentic_purchases
                    WHERE id = :purchase_id AND buyer_ref = :buyer_ref AND claimed_by = :worker_id
                      AND state IN ('resolving','needs_enrollment'))
    RETURNING *
"""


async def record_enrollment_expiry_provenance(
    *, enrollment_id: str, buyer_ref: str, purchase_id: str, worker_id: str,
    invalid: bool, expires: Optional[datetime] = None, hosted_url: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Persist malformed-expiry uncertainty or a valid provider correction under a live lease.

    Does not touch created_at or updated_at: only provenance changes, never the attempt clock.
    """
    _require_worker_id(worker_id, "worker_id")
    if type(invalid) is not bool:
        raise ValueError("invalid must be boolean")
    return _enrollment(await database.fetch_one(
        _SET_ENROLLMENT_EXPIRY_PROVENANCE_SQL,
        {"enrollment_id": enrollment_id, "buyer_ref": buyer_ref, "purchase_id": purchase_id,
         "worker_id": worker_id, "invalid": invalid, "expires": _bind_dt(expires), "hosted_url": hosted_url},
    ))


_REFRESH_ENROLLMENT_PURCHASE_ACTION_SQL = """
    UPDATE reap_agentic_purchases
       SET hosted_url = :hosted_url, hosted_url_expires_at = :expires
     WHERE id = :purchase_id AND buyer_ref = :buyer_ref AND claimed_by = :worker_id
       AND state = 'needs_enrollment' AND enrollment_id = :enrollment_id
    RETURNING *
"""


async def refresh_enrollment_purchase_action(
    *, purchase_id: str, enrollment_id: str, buyer_ref: str, worker_id: str,
    hosted_url: str, expires: datetime,
):
    """Publish an allowlisted authoritative refresh without changing the attempt/state clock."""
    _require_worker_id(worker_id, "worker_id")
    return _purchase(await database.fetch_one(
        _REFRESH_ENROLLMENT_PURCHASE_ACTION_SQL,
        {"purchase_id": purchase_id, "enrollment_id": enrollment_id, "buyer_ref": buyer_ref,
         "worker_id": worker_id, "hosted_url": hosted_url, "expires": _bind_dt(expires)},
    ))


async def _the_attempt(buyer_ref: str) -> Optional[Dict[str, Any]]:
    """Which existing pending row IS the buyer's attempt, or None. The OLDEST, deterministically;
    and none at all if ANY pending row's link is already dead — that row must be reconciled with
    Reap first (see PendingEnrollmentExpired), whichever of them we would otherwise have picked."""
    pendings = await get_pending_enrollments(buyer_ref)
    for pending in pendings:
        if pending["hosted_url_expired"]:
            raise PendingEnrollmentExpired(str(pending["id"]))
    if not pendings:
        return None
    # The full row, as the UPDATE's RETURNING * would give it — without the computed flag.
    winner = dict(pendings[0])
    winner.pop("hosted_url_expired", None)
    return winner


async def mark_enrollment_active(
    enrollment_id: str,
    *,
    reap_enrollment_id: Optional[str] = None,
    reap_status: Optional[str] = None,
    card_network: Optional[str] = None,
    card_last4: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Promote an enrollment to 'active', demoting any other active row for the same buyer.

    Returns None when the target is not activatable — it is 'dead', or it does not exist, or
    another activation for the same buyer won a concurrent race. When the target was never
    activatable the buyer's existing active enrollment is left alone; see the window note below
    for the one case where it is not, which is narrow and no longer unrecoverable.

    ── NO TRANSACTION. TWO AUTOCOMMIT STATEMENTS. ───────────────────────────────────────────

    This used to hold the module's only `database.transaction()`, and an earlier version of this
    docstring argued that it had to. That argument was WRONG, and it was wrong in the specific
    way this repo has been bitten before: databases==0.7.0 scopes its connection by ContextVar,
    so tasks launched with `asyncio.gather` on the app's SHARED `database` object end up inside
    each other's transaction. Measured on real Postgres, deterministically, 5 runs out of 5:

        two DIFFERENT buyers — one task raises TransactionEndedOutOfOrder and ITS WRITE IS
            ROLLED BACK; the other raises NoActiveSQLTransactionError for a write that DID
            commit. Two unrelated buyers, and one of them loses an enrollment they completed.
        the SAME buyer, two pending rows — one raises, the other returns None, and NEITHER is
            activated. A buyer who enrolled ends up with no active card and no error anyone
            could act on.

    A transaction that behaves like that is not protection, so it is gone. What replaces it is
    two statements, each safe to interleave and idempotent to retry:

        (a) demote the buyer's OTHER active rows, gated on the target being activatable;
        (b) activate the target, `WHERE id = :id AND status IN ('pending', 'active')`.

    ── (b) RUNS FIRST, AND THAT ORDER IS THE FIX FOR A REAL DEFECT ──────────────────────────

    Running (a) first meant demoting the buyer's live enrollment before knowing whether the
    promotion could succeed. A concurrent `mark_enrollment_dead(target)` landing in between left
    BOTH rows dead — the buyer with ZERO active enrollments — and no retry heals it, because the
    target is now permanently unactivatable. Verified by the reviewer, and reproduced here on
    both dialects before this reordering.

    So: try (b) first. Three outcomes, and none of them can strand the buyer.

        (b) returns a row   — done. Nothing was demoted because nothing needed to be.
        (b) returns None    — the target was not activatable ('dead', or gone). NOTHING IS
                              DEMOTED. The live enrollment is untouched, which is the property
                              the old order could not offer.
        (b) raises UNIQUE   — the index refused because another row for this buyer is active,
                              which ALSO proves the target itself is activatable. Demoting is
                              now known to be safe: run (a), then (b) once more.

    The demotion therefore never happens unless the promotion is about to succeed.

    ── THE REMAINING WINDOW, STATED HONESTLY ────────────────────────────────────────────────

    It is not zero. Between the demotion and the retry of (b) the buyer momentarily has no
    active enrollment, and if the process dies there, a retry of the SAME activation completes
    it ((a) is then a no-op and (b) accepts 'pending'). What no longer happens is the
    unrecoverable case: the live row is not demoted on behalf of a target that turns out to be
    dead. The buyer never sees TWO active rows in any ordering, because the partial unique index
    makes two impossible.

    A caller that reads `get_active_enrollment` inside the window sees None and does what it does
    for any un-enrolled buyer — re-read, or start enrollment.

    THE UNIQUE-VIOLATION CATCH WRAPS EXACTLY THE (b) CALLS — they are the only statements here
    that can raise one, and with no transaction in play there is nothing else in scope to roll
    back or accidentally commit. Every other lost race in this module answers None, and so does
    this one: a caller handed a raw driver exception cannot tell "you lost" from "the database is
    broken".

    card_last4 is the ONLY digits of the card that may be stored, and card_network the only other
    card attribute. Nothing else from Reap's payload belongs in this table.
    """
    if card_last4 is not None and (len(card_last4) != 4 or not card_last4.isdigit()):
        raise ValueError("card_last4 must be exactly four digits, or None")

    values = {
        "id": enrollment_id,
        "reap_enrollment_id": reap_enrollment_id,
        "reap_status": reap_status,
        "card_network": card_network,
        "card_last4": card_last4,
    }

    async def _activate():
        """Statement (b). The ONLY statement here that can hit the partial unique index."""
        if IS_POSTGRES:
            return await database.fetch_one(_ACTIVATE_ENROLLMENT_SQL, values)
        return await database.fetch_one(_ACTIVATE_ENROLLMENT_SQL_SQLITE, values)

    async def _demote():
        """Statement (a). Gated on the target being activatable, so a dead or missing target
        demotes nothing even if it somehow reaches here."""
        if IS_POSTGRES:
            await database.fetch_all(_DEMOTE_OTHER_ACTIVE_SQL, {"id": enrollment_id})
        else:
            await database.fetch_all(_DEMOTE_OTHER_ACTIVE_SQL_SQLITE, {"id": enrollment_id})

    # (b) FIRST. See the docstring: demoting before knowing whether the promotion can succeed is
    # what left a buyer with zero active enrollments when the target died in between.
    try:
        row = await _activate()
    except Exception as exc:  # noqa: BLE001 — narrowed immediately
        if not _is_unique_violation(exc):
            raise
        # The index refused because ANOTHER row for this buyer is active — which also means the
        # target IS activatable, so demoting is now known to be safe. Demote, then try once more.
        await _demote()
        try:
            row = await _activate()
        except Exception as retry_exc:  # noqa: BLE001
            if _is_unique_violation(retry_exc):
                # A third party activated something else in the gap. Lost race: None, like every
                # other lost race here.
                return None
            raise
    return _enrollment(row)


async def mark_enrollment_dead(
    enrollment_id: str, *, reap_status: Optional[str] = None
) -> Optional[Dict[str, Any]]:
    """Retire an enrollment. None when it was already dead — idempotent, not an error."""
    values = {"id": enrollment_id, "reap_status": reap_status}
    if IS_POSTGRES:
        return _enrollment(await database.fetch_one(_MARK_ENROLLMENT_DEAD_SQL, values))
    return _enrollment(await database.fetch_one(_MARK_ENROLLMENT_DEAD_SQL_SQLITE, values))


async def get_active_enrollment(buyer_ref: str) -> Optional[Dict[str, Any]]:
    """The read every purchase makes before it quotes. At most one row can match — see
    uq_reap_agentic_enrollments_one_active and `mark_enrollment_active`."""
    return _enrollment(
        await database.fetch_one(_SELECT_ACTIVE_ENROLLMENT_SQL, {"buyer_ref": buyer_ref})
    )


async def get_enrollment_internal(enrollment_id: str) -> Optional[Dict[str, Any]]:
    """Read ONE enrollment by OUR id, whatever its status. None when there is no such row.

    THE READ THE POLLER NEEDED AND DID NOT HAVE. A purchase in 'needs_enrollment' points at a
    PENDING enrollment, which `get_active_enrollment` cannot see by definition, so recovering the
    partner's id for that row meant calling `upsert_pending_enrollment` — a write — and wearing
    its side effects (a bumped `updated_at`, and a freshly minted stray pending row whenever the
    target had stopped being pending). This is that read, and it writes nothing.

    NAMED `_internal` AND ABSENT FROM `__all__`, for the SAME reason as `get_purchase_internal`:
    it is UNSCOPED. There is no ownership conjunct here — the enrollment table has none to apply,
    it is keyed on `buyer_ref` — so anything agent-facing must scope the read itself, from the
    purchase row it already proved the caller owns. The suffix is what makes the wrong call look
    wrong at the call site.

    Returns the projection named in `_SELECT_ENROLLMENT_BY_ID_SQL`, not the whole row.

    THE ID MUST BE A NON-EMPTY STRING, refused here rather than at the driver — the same rule
    `_require_worker_id` states and for the same measured reason: a non-string id produces a
    DIFFERENT wrong answer per engine. `123` matched nothing on SQLite (a quiet None, read as
    "no such enrollment" by a caller who then fails the purchase for the wrong reason) and raised
    a raw asyncpg DataError naming a parameter index on Postgres. One ValueError naming the
    argument beats both.
    """
    return _enrollment(
        await database.fetch_one(
            _SELECT_ENROLLMENT_BY_ID_SQL,
            {"id": _require_lookup_id(enrollment_id, "enrollment_id")},
        )
    )


# THE BUYER IDENTITY A CART-LINK PURCHASE MUST ALREADY HAVE (#2219's table, migrations 226/227).
# Read by the opaque ref the purchase row carries, through `uq_reap_agentic_buyer_refs_ref`.
_SELECT_BUYER_REF_CONSENT_SQL = """
    SELECT reap_buyer_ref, consent_version
      FROM reap_agentic_buyer_refs
     WHERE reap_buyer_ref = :reap_buyer_ref
"""


async def get_buyer_ref_consent(reap_buyer_ref: str) -> Optional[Dict[str, Any]]:
    """`{reap_buyer_ref, consent_version}` for a MINTED buyer identity, or None when this ref was
    never minted. A READ; the minting and the consent write belong to routes/agent_commerce_reap
    (`_buyer_id_for`, `_reap_buyer_ref`, `_record_consent`) and nowhere else.

    Raises on a database error (a schema missing migrations 226/227): the caller fails closed.
    """
    ref = _require_lookup_id(reap_buyer_ref, "reap_buyer_ref")
    row = await database.fetch_one(_SELECT_BUYER_REF_CONSENT_SQL, {"reap_buyer_ref": ref})
    return dict(row) if row is not None else None


async def get_enrollment_by_reap_id(reap_enrollment_id: str) -> Optional[Dict[str, Any]]:
    """Read ONE enrollment by REAP's id. None when nothing matches.

    THE WEBHOOK'S READ. A partner callback names the enrollment by THEIR id and nothing else, so
    without this the receiver has no way to find our row and act on it — and the natural
    workaround, scanning for it, is a table scan on the one lookup that happens per callback.

    At most one row can match: `uq_reap_agentic_enrollments_reap_id` is unique where the id is
    present, which is also the index this read uses. A None argument matches NOTHING rather than
    every pending row — see the note on the statement.

    ── THE CALLER MUST HAVE AUTHENTICATED THIS ID ─────────────────────────────────────────

    UNSCOPED, like `get_enrollment_internal`, and ABSENT FROM `__all__` for a reason that is
    about the ROW rather than the name: what comes back carries `hosted_url`, a live page on
    which a card can be enrolled, and the key it is looked up by comes from OUTSIDE this system.
    `get_active_enrollment` is exported although it is unscoped too, because it is keyed on
    `buyer_ref` — a value we minted, which a caller has already proved is theirs. A partner's
    enrollment id has proved nothing on its own.

    So: use this with an id from a VERIFIED webhook (signature checked) or from a row we already
    own. Never with one taken from a request. Nothing here can enforce that — the precondition is
    the caller's, and this paragraph is where it is written down.

    Same projection as `get_enrollment_internal`.
    """
    return _enrollment(
        await database.fetch_one(
            _SELECT_ENROLLMENT_BY_REAP_ID_SQL,
            {
                "reap_enrollment_id": _require_lookup_id(
                    reap_enrollment_id, "reap_enrollment_id"
                )
            },
        )
    )


# ── WP4c: retiring a buyer identity this rail no longer owns ─────────────────────────────────
#
# THE SITUATION, in one sentence: `routes/buyer_api._upsert_buyer_identity_link` REPOINTS an
# `(agent_id, hash(agent_user_ref))` link from one `buyer_id` to another, and everything this
# rail hangs off the OLD buyer id — its `reap_agentic_buyer_refs` row, and every enrollment on
# that row's `reap_buyer_ref` — becomes unreachable the instant that happens. `_buyer_id_for`
# mints a `u_<16hex>` buyer id on an agent's first purchase; the human behind it later signs in
# through the hosted checkout, and the link now names their real account. Nothing joins the two.
#
# WHAT "UNREACHABLE" COSTS, and it is not nothing. The stranded enrollment row keeps
# `status = 'active'`, holding `card_network`, `card_last4` and a `hosted_url`. It is a live
# card authorization at Reap that our side has silently stopped tracking. Before this function
# the runbook's answer was an operator SQL sweep; that sweep is still in
# docs/runbooks/reap_agentic_purchase.md, now as an AUDIT rather than as the containment.

_RETIRE_REASON_RE = re.compile(r"^[a-z0-9_:.-]{1,64}\Z")


@dataclass(frozen=True)
class RetireReport:
    """What one retirement did. INTS ONLY, and that is the whole design of this type.

    The caller is `routes/buyer_api`, on the hosted checkout's save path, and the only thing it
    does with this is write two numbers into a log line. Handing back ids — the buyer id, the
    refs, the enrollment ids — would put a durable buyer identifier and an opaque partner-facing
    reference one `logger.info("%s", report)` away from an access log. There is no caller that
    needs them and no way to leak a count.

    FROZEN because these are a measurement of something that already happened.
    """

    refs_retired: int
    enrollments_marked_dead: int


# The buyer's refs. `reap_agentic_buyer_refs.buyer_id` is the PRIMARY KEY, so this returns at
# most one row today — it is written as a set because the DELETE below is keyed on the PAIR, and
# a read that assumed "exactly one" would have to be rewritten the day that key widens.
_SELECT_BUYER_REFS_FOR_BUYER_SQL = """
    SELECT reap_buyer_ref
      FROM reap_agentic_buyer_refs
     WHERE buyer_id = :buyer_id
"""

# Every enrollment on one ref that is not already dead. `status <> 'dead'` rather than
# `status = 'active'`: a PENDING row carries a live `hosted_url` — a page on which a card can
# still be enrolled — so retiring only the active one would leave the reachable half behind.
_SELECT_LIVE_ENROLLMENTS_FOR_REF_SQL = """
    SELECT id
      FROM reap_agentic_enrollments
     WHERE buyer_ref = :buyer_ref
       AND status <> 'dead'
"""

# KEYED ON THE PAIR, not on the buyer id alone. Between the SELECT above and this statement the
# row may have been repointed to a different ref by a concurrent path; deleting by buyer_id
# would then delete a ref this call never looked at and never retired the enrollments of.
_DELETE_BUYER_REF_SQL = """
    DELETE FROM reap_agentic_buyer_refs
     WHERE buyer_id = :buyer_id
       AND reap_buyer_ref = :reap_buyer_ref
"""


async def retire_buyer_refs_for_buyer(buyer_id: str, *, reason: str) -> RetireReport:
    """Retire this rail's state for a buyer id that no longer owns its agent link.

    For every `reap_agentic_buyer_refs` row of `buyer_id`: mark every non-dead enrollment on that
    row's `reap_buyer_ref` dead with `reap_status = reason`, then DELETE the refs row.

    ── THE ORDER IS THE CRASH RECOVERY, AND IT IS WHY THERE IS NO TRANSACTION ───────────────

    No `database.transaction()`. The `databases` 0.7.0 rule this repo has been bitten by twice
    (see reference_databases_transaction_statements_bypass_the_query_lock) is that transaction
    statements share one connection across child tasks and bypass the query lock, so wrapping
    this would turn a concurrent write elsewhere into a silently lost one. What replaces it is an
    ORDER in which every prefix of the work is a state the next call heals:

      enrollments dead FIRST — a crash here leaves the refs row present, so the next call finds
                               it again, marks the remaining ones (the already-dead ones are
                               no-ops) and finishes the job.
      refs row deleted LAST  — a crash after it would mean the enrollments were already dead,
                               because they were dealt with before it.

    The one order that is NOT safe is the reverse: deleting the refs row first loses the only
    handle on the enrollments, and they stay `active` forever with nothing pointing at them.

    ── IDEMPOTENT, AND THE COUNTS SAY SO ───────────────────────────────────────────────────

    A second call returns `RetireReport(0, 0)`: the refs row is gone, so there is nothing to
    read and nothing to delete. That is the property the caller relies on, because the caller is
    a hook on a route that a buyer can hit twice in a second.

    ── WHY THE REFS ROW IS DELETED AND NOT LEFT ────────────────────────────────────────────

    The runbook USED to say "leave the row alone — it is the consent record". That was written
    when nothing retired it, and it is reversed here on the owner's decision (2026-09-22): a
    consent tag on a buyer id that no agent link names is not a record anybody can find — the
    runbook's own audit query defines the orphan as exactly that row — and leaving it keeps a
    `reap_buyer_ref` alive under `uq_reap_agentic_buyer_refs_ref` for an identity that will never
    transact again. The real account's next purchase mints a fresh ref and records a fresh
    consent through `_reap_buyer_ref`, so the live buyer is never left without one.

    WHAT THIS DOES NOT COST, SINCE MIGRATION 233: the consent evidence. Every purchase carries
    its own `consent_version` / `consented_at` — the tag that was in force when THAT purchase was
    opened — and this function does not touch `reap_agentic_purchases` at all. The refs row's
    pair is only the LATEST consent, kept for re-use on the next purchase and for
    `services.reap_agentic_purchase._require_cart_link_consent` to check a minted identity
    against; deleting it retires a current-state record, not the evidence.

    (Until 233 it WAS the cost, and this docstring, docs/runbooks/reap_agentic_purchase.md and
    docs/reap_agentic_routes.md all said so. That is what 233 exists to fix.)

    The purchases themselves survive untouched in every other respect too — they are owned by
    `(agent_id, agent_user_ref_hash)` on the purchase row, which the repoint does not change, so
    purchase history stays readable by the agent that made it.

    ── ARGUMENTS ───────────────────────────────────────────────────────────────────────────

    `reason` is written into `reap_agentic_enrollments.reap_status`, a `VARCHAR(64)`, and is
    validated against the same lowercase vocabulary `_require_error_code` enforces on
    `last_error_code`. It is REFUSED rather than folded or truncated for the same reason: a
    truncated reason names a different reason, and this column is what an operator reads to find
    out why a card stopped being honoured.

    Raises `ValueError` on a bad `buyer_id` or a bad `reason`. Raises whatever the driver raises
    on a database error — this function does not decide whether its caller can survive a failure,
    and the one caller that cannot (the hosted checkout hook) wraps it itself.
    """
    wanted = _require_lookup_id(buyer_id, "buyer_id")
    if not isinstance(reason, str) or not _RETIRE_REASON_RE.match(reason):
        raise ValueError(
            f"reason must match {_RETIRE_REASON_RE.pattern} (lowercase, at most 64 characters), "
            f"got {reason!r}"
        )

    rows = await database.fetch_all(_SELECT_BUYER_REFS_FOR_BUYER_SQL, {"buyer_id": wanted})
    refs = [
        ref
        for ref in (str(dict(row).get("reap_buyer_ref") or "").strip() for row in rows or [])
        if ref
    ]

    refs_retired = 0
    enrollments_marked_dead = 0
    for ref in refs:
        live = await database.fetch_all(
            _SELECT_LIVE_ENROLLMENTS_FOR_REF_SQL, {"buyer_ref": ref}
        )
        for enrollment_row in live or []:
            enrollment_id = str(dict(enrollment_row).get("id") or "").strip()
            if not enrollment_id:
                continue
            # REUSED, NOT REIMPLEMENTED. `mark_enrollment_dead` is the one writer of
            # `status = 'dead'`: it clears `hosted_url` in the same statement (the live card page
            # is the point of the exercise), carries its own `status <> 'dead'` conjunct so a row
            # somebody else retired in the gap is a None rather than a second write, and is
            # dialect-split already. A hand-written UPDATE here would be a second spelling of the
            # rail's retirement semantics.
            if await mark_enrollment_dead(enrollment_id, reap_status=reason) is not None:
                enrollments_marked_dead += 1
        await database.execute(
            _DELETE_BUYER_REF_SQL, {"buyer_id": wanted, "reap_buyer_ref": ref}
        )
        # COUNTED FROM WHAT WAS READ AND THEN DELETED, not from a driver rowcount. `databases`
        # 0.7.0 does not give a usable rowcount for `execute()` on both dialects (the repo has a
        # reference note on exactly that), so a count derived from one would be a number that is
        # right on SQLite and absent on Postgres. This counts the refs this call took
        # responsibility for, which is what the log line means.
        refs_retired += 1

    return RetireReport(
        refs_retired=refs_retired, enrollments_marked_dead=enrollments_marked_dead
    )


# ── the variant lane's merchant set (WP6) ───────────────────────────────────────────────────

#: The sentinel that distinguishes the MERCHANT row of `reap_agentic_eligibility` from an
#: OVERRIDE row. `''`, not NULL: see db/migrations/226_reap_agentic_routes.sql for why a NULL
#: behaves differently on the two dialects and a value does not.
#:
#: ONE DEFINITION, TWO READERS. `routes/agent_commerce_reap._MERCHANT_ROW` is this constant, and
#: `list_enabled_merchant_markets` below is the SET form of the same predicate. They were two
#: separate expressions until a reviewer measured a merchant the route ACCEPTS that the
#: purchasability sweep never VISITED: the sweep also required `variant_key = ''`, which the
#: route does not, so an eligibility row typed with a variant key was purchasable-by-the-route
#: and invisible-to-the-sweep. A gate whose population is narrower than the thing it gates is
#: not a gate. Keep these two in step, or a merchant slips through again.
ELIGIBILITY_MERCHANT_ROW = ""

MERCHANT_ELIGIBILITY_SQL = """
    SELECT merchant_domain, product_key, variant_key, market_country, enabled,
           accept_variant_labels, also_accept_domains
      FROM reap_agentic_eligibility
     WHERE CASE WHEN lower(merchant_domain) LIKE 'www.%'
                THEN substr(lower(merchant_domain), 5)
                ELSE lower(merchant_domain) END = :merchant_domain
       AND market_country = :market_country
       AND product_key IN (:merchant_row, :product_key)
"""


async def merchant_disabled(merchant_domain: str, market_country: str) -> bool:
    """Same canonical merchant veto on web and before worker sends."""
    rows = await database.fetch_all(
        MERCHANT_ELIGIBILITY_SQL,
        {
            "merchant_domain": merchant_domain,
            "market_country": market_country,
            "merchant_row": ELIGIBILITY_MERCHANT_ROW,
            "product_key": ELIGIBILITY_MERCHANT_ROW,
        },
    )
    return any(
        str(dict(r).get("product_key") or "") == ELIGIBILITY_MERCHANT_ROW and not bool(dict(r).get("enabled"))
        for r in rows
    )


#: Every (domain, market) the variant lane MAY admit — a SUPERSET of the route's decision, and
#: deliberately so. It shares the route's row predicate (`product_key = ''` marks the merchant
#: row, `enabled` is read from that row, NOTHING is said about `variant_key` — an override row's
#: variant key is not part of merchant identity), but the route is stricter in two ways this set
#: does not model: it matches domains canonically and refuses a merchant whose `www.`/apex twin
#: row is disabled. So a merchant here can still be refused by the route; a merchant the route
#: admits is always here, which is the direction a gate's population has to err in.
_ENABLED_MERCHANT_MARKETS_SQL = """
SELECT DISTINCT merchant_domain, market_country
  FROM reap_agentic_eligibility
 WHERE product_key = :merchant_row
   AND enabled = TRUE
"""


async def list_enabled_merchant_markets(*, strict: bool = False) -> List[Dict[str, Any]]:
    """The variant lane's merchant x market set, as `[{"merchant_domain", "market_country"}]`.

    Fails SOFT (empty list) when the table is absent — a SQLite dev database or a partially
    migrated environment contributes nothing rather than ending a caller's sweep.

    `strict=True` RAISES instead. An empty list and an unreadable table are different answers,
    and a caller that must report the difference (the purchasability sweep's Cloud Run job exits
    non-zero on an unreadable population) cannot recover it from the soft form.
    """
    try:
        rows = await database.fetch_all(
            _ENABLED_MERCHANT_MARKETS_SQL, {"merchant_row": ELIGIBILITY_MERCHANT_ROW}
        )
    except Exception:  # noqa: BLE001 - see the docstring
        if strict:
            raise
        return []
    return [dict(r) for r in rows]
