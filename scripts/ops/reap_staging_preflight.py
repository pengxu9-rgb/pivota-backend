"""STAGING buyer-data pre-flight: count, and (with --apply) scrub, production buyers' data in STAGING.

Staging's database is a RESTORED COPY of production. Every buyer in production when the copy was taken is in
staging too: contact, card display data, hosted page links, request fingerprints. Purchases that were live
are live there as well, and an armed staging poller would claim one and talk to a rail about a real buyer.
docs/runbooks/reap_agentic_purchase.md ("Staging pre-flight") requires this BEFORE REAP_AGENTIC_ENABLED=1
on staging, and again after EVERY staging restore. A staging run that opens Reap's hosted pages directly
needs AGENPAS_CONSENT_GATE off (default), or a consent recorded per step through AgenPas first
(docs/agent_purchases_routes.md).

    census          read-only. exit 0 = CLEAR, 3 = STOP (anything named below was found).
    scrub           dry run: the census, plus what --apply would change. Writes nothing.
    scrub --apply   end the live rows and clear the buyer columns, ALL in ONE transaction that holds locks on
                    every table it knows, then refresh the statistics and re-count. Prints row counts only.
                    Deletes nothing. IT EMPTIES STAGING'S OWN BUYER ROWS TOO: the owner decides, every time.

WHAT MAKES IT STOP, each one NAMED on its own line:
    * UNKNOWN      a live table or column that REGISTRY (below) does not list. A new table cannot be missed:
                   the registry lists every table and column, marked or not, and is compared with the live
                   catalog. `scrub --apply` writes NOTHING while anything is unknown.
    * MISSING      a rail table is not there: this is not the database the registry describes.
    * live         a row a worker on staging would act on by itself, or a login or token that still works, of
                   the kinds listed in WORK below, and not HELD. It is not a claim about other kinds.
    * buyer data   a marked column with a value in it (contact, card, link, fingerprint, secret, personal data,
                   free payload). Which columns are marked is a judgement in REGISTRY; a wrong one is a miss.
    * HELD         a value or row this program must not change. Counted, named, never written: append-only
                   records, the request-key and idempotency stores (commerce_kv included), every row whose payment
                   is not known to be over, and every row that belongs to one. Holding any of these, the database is NOT clean and the exit code says so, after a
                   scrub as well.
    * STALE        planner statistics (of a column, an index, or extended) quoting a value no row has any more.
    * UNREADABLE   a table that could not be counted.
    * NOT COVERED  another database on the server (name and size), or a large object: outside what this
                   program can read, and possibly a second copy of buyers' data.

THE TARGET CHECK RUNS FIRST AND ABORTS (exit 2) BEFORE ANY QUERY THAT READS OR WRITES REAP ROWS
unless ALL of these hold — any doubt is an abort:
    * PIVOTA_ENV is exactly `staging` (no whitespace, no case-folding);
    * the job env names the target: EXPECTED_DB_PRIVATE_HOST is an IP address in its normalized text
      (staging's Cloud SQL private IP) and EXPECTED_DB_NAME is exactly staging's database name (EXPECTED_DB).
      The repo is public, so the address is not written here; the one-off job mounts both by secret NAME
      (docs/runbooks/reap_agentic_purchase.md). Run in prod's project by mistake (PIVOTA_ENV=staging still comes
      from ENV_VARS), it mounts prod's, whose database name is not EXPECTED_DB, the URL must match them, and the
      metadata server answers another project: each of these aborts;
    * the DATABASE_URL names ONE host, exactly EXPECTED_DB_PRIVATE_HOST (any other spelling of the address is
      refused), and that database, and carries no query parameter but sslmode. The URL itself is NOT handed
      to the driver: host, port, user, password and database are, each by name, so nothing else in it
      can redirect the connection or change the session (its search_path included);
    * the URL's port, if it has one, is the server's own;
    * the platform's metadata server answers that this job runs in the staging project (STAGING_PROJECT).
      No answer, or any other, is an abort, so the program runs in a job of that project and nowhere else;
    * the server answers current_database() with exactly staging's database name (EXPECTED_DB), never one of
      the form pivota_<digits> (production's live one); it has staging's marker role (STAGING_MARKER_ROLE);
      and it is not a replica. The name alone proves nothing: production's instance still has an old database
      named `pivota`.
What Cloud SQL reports as inet_server_addr() for a private-IP connection is not verified, so it is not compared:
a check that might never pass is a check operators learn to edit out.
scripts/ops/run_oneoff_job.sh DEFAULTS TO PRODUCTION (PROJECT=pivota-prod, prod's DATABASE_URL,
PIVOTA_ENV=production). An operator who drops the PROJECT/ENV_VARS overrides lands here with
prod's URL and prod's env, and this check is what stops a scrub from refusing every live
production purchase — including ones mid-payment.

Self-contained on purpose (stdlib + asyncpg, no repo imports, and no at-sign anywhere in this file): it is
run as an inline program through run_oneoff_job.sh, before it is in any deployed image. With the registry
it is too long to pass as one plain argument (Linux allows 128 KiB), so pack_inline_program.py compresses it:

    PROJECT=pivota-staging \\
    ENV_VARS=PIVOTA_ENV=staging TASK_TIMEOUT=3600s \\
    SECRETS=DATABASE_URL=<staging worker's DATABASE_URL secret>:latest,EXPECTED_DB_PRIVATE_HOST=EXPECTED_DB_PRIVATE_HOST:latest,EXPECTED_DB_NAME=EXPECTED_DB_NAME:latest \\
      scripts/ops/run_oneoff_job.sh -c "$(python3 scripts/ops/pack_inline_program.py scripts/ops/reap_staging_preflight.py)" census

NOTHING TAKEN FROM THE URL OR THE ENVIRONMENT IS EVER PRINTED, and nothing the server said: once they matched,
the host is printed as the setting it matched and the database as the constant above, then table and column names
and counts. Every error, on
every path, ends in one fixed line: the error's TYPE, and whether anything was written. The three answers are
"nothing was written", "COMMITTED" and "UNKNOWN whether it committed" (the connection was lost, or the run was
stopped, while the COMMIT was on its way). Exit 2, or 3 when the scrub itself refused before its COMMIT; run
`census` next. No line at all means the process was killed outright: that is UNKNOWN too.
"""

from __future__ import annotations

import asyncio
import ipaddress
import os
import signal
import sys
from typing import Any, Awaitable, Callable, Dict, List, Mapping, NamedTuple, Optional, Sequence, Tuple
from urllib.parse import parse_qsl, unquote, urlparse

#: The job-env settings that name the target: staging's Cloud SQL private IP and database name. The repo is public,
#: so the address is not written here; the job mounts both by secret NAME. Nothing on the command line reaches them.
EXPECTED_HOST_ENV = "EXPECTED_DB_PRIVATE_HOST"
EXPECTED_DB_ENV = "EXPECTED_DB_NAME"
#: Staging's database name: EXPECTED_DB_NAME must be exactly this (it is not sensitive).
EXPECTED_DB = "pivota"
EXPECTED_ENV = "staging"

#: A role with this name, that cannot log in, exists on staging's SERVER and nowhere else. A role belongs to the
#: server, not to a database: a restored dump cannot bring it, dropping and recreating the database cannot lose it,
#: and any login can see it. It is created once, by hand, behind its own go (runbook); until then everything here
#: aborts. An instance-level restore of another environment's backup takes it away, which is an abort as well.
STAGING_MARKER_ROLE = "pivota_env_staging"
#: The project this job runs in, as the platform itself answers it. No flag, variable or URL of ours says it.
STAGING_PROJECT = "pivota-staging"
#: The link-local address, not its name: no resolver, hosts file or resolver variable has a say in who answers.
METADATA_ADDRESS = "169.254.169.254"
METADATA_PATH = "/computeMetadata/v1/project/project-id"
#: For the whole question: connecting, asking and reading the answer.
METADATA_TIMEOUT_SECONDS = 10
#: The server's own port. A pooler on another one would not keep this session's settings.
EXPECTED_PORT = 5432

EXIT_OK = 0
EXIT_ABORT = 2
EXIT_STOP = 3

#: Set by this program on its own session; DB_STATEMENT_TIMEOUT_SECONDS and its kind are the app's and are not
#: read. search_path names the system catalog and `public` only, with the temp schema last.
SESSION = {
    "search_path": "pg_catalog, public, pg_temp",
    "statement_timeout": "300000",
    "lock_timeout": "10000",
    "idle_in_transaction_session_timeout": "120000",
    "application_name": "staging_buyer_data_preflight",
}
CONNECT_TIMEOUT_SECONDS = 30
COMMAND_TIMEOUT_SECONDS = 310

def _rowcount(status: str) -> int:
    """asyncpg's execute() returns the command tag, e.g. 'UPDATE 3'."""
    try:
        return int(str(status).rsplit(" ", 1)[-1])
    except ValueError:
        return -1


#: Every state and status word this program knows. Any other is printed as "(other)": a status column can hold
#: whatever somebody put there.
KNOWN_WORDS = frozenset("""
abandoned active approved authorized awaiting_approval awaiting_authorization awaiting_checkout awaiting_payment
cancelled canceled captured checkout_created closed completed completing confirmed created declined delivered done due
error exhausted expired failed handed_off handed_over in_progress issued label_issued lost manual_pending
needs_enrollment needs_payment_method needs_reconnect needs_response not_ready_for_payment open opened
ops_acknowledged order_created paid paying payment_failed pending processed processing queued quoting refused
ready_for_payment received refund_pending refunded rejected requested requires_action requires_capture
requires_confirmation requires_payment_method resolved resolving return_received retrying revoked running sent
settled skipped started state_synced succeeded success synced under_review unknown unknown_outcome unpaid voided won
""".split())


def _word(value: Any) -> str:
    """A state or status as printed: only a word this program knows."""
    return str(value) if str(value) in KNOWN_WORDS else "(other)"


def _name(value: Any) -> str:
    """A table, column or database name as printed: one line, no control or odd character."""
    return "".join(c if c.isascii() and (c.isalnum() or c in "_.$-") else "?" for c in str(value))[:130]


# --- where this is -----------------------------------------------------------------------------


class Target(NamedTuple):
    host: str
    port: int
    user: str
    password: str
    ssl: str


_SSL_MODES = ("require", "verify-ca", "verify-full")


def _is_normalized_ip(text: str) -> bool:
    """An IP address in its normalized text (no leading zero, no hex, no short form), so that comparing it with a
    URL's host stays an exact string compare."""
    try:
        return str(ipaddress.ip_address(text)) == text
    except ValueError:
        return False


def read_target(
    url: str, env: Mapping[str, str], *, expected_db: str = EXPECTED_DB,
) -> Tuple[Optional[Target], List[str]]:
    """The connection's parts, or the reasons to abort BEFORE connecting at all.

    No reason quotes the URL or the environment: a misparsed URL can have the password in any part of it."""
    problems: List[str] = []
    # EXACT, like PIVOTA_ENV: the address in its one normalized spelling, the name as it is.
    expected_host = env.get(EXPECTED_HOST_ENV) or ""
    if not _is_normalized_ip(expected_host):
        problems.append(EXPECTED_HOST_ENV + " is not set to an IP address in its normalized text")
        expected_host = ""
    if (env.get(EXPECTED_DB_ENV) or "") != expected_db:
        problems.append(EXPECTED_DB_ENV + " is not staging's database name")
    # EXACT: no strip, no case-folding. ' staging', 'staging ', 'STAGING', 'staging2' and
    # 'staging-old' are all refused. run_oneoff_job.sh passes ENV_VARS verbatim, so the only way
    # to a near-miss is someone typing one, and a near-miss is not a statement that this is staging.
    if (env.get("PIVOTA_ENV") or "") != EXPECTED_ENV:
        problems.append("PIVOTA_ENV is not exactly 'staging'")
    if any(c.isspace() or ord(c) < 32 for c in url):
        return None, problems + ["DATABASE_URL has a space or control character in it"]
    try:
        parsed = urlparse(url)
        if "," in parsed.netloc.rpartition(chr(64))[2]:
            return None, problems + ["DATABASE_URL names more than one host"]
        host, port = (parsed.hostname or "").lower(), parsed.port
        user, password = unquote(parsed.username or ""), unquote(parsed.password or "")
        pairs = parse_qsl(parsed.query, keep_blank_values=True)
    except ValueError:
        return None, problems + ["DATABASE_URL cannot be read as a URL (is every special character encoded?)"]
    if parsed.scheme not in ("postgresql", "postgres", "postgresql+asyncpg"):
        problems.append("DATABASE_URL is not a postgresql URL")
    if parsed.netloc.count(chr(64)) != 1:
        problems.append("DATABASE_URL does not have exactly one at-sign")
    if not expected_host or host != expected_host:
        problems.append("DATABASE_URL host is not " + EXPECTED_HOST_ENV)
    if parsed.path != "/" + expected_db:
        problems.append("DATABASE_URL database is not staging's")
    if parsed.fragment:
        problems.append("DATABASE_URL has a fragment")
    if port not in (None, EXPECTED_PORT):
        problems.append("DATABASE_URL port is not the server's own")
    if not user:
        problems.append("DATABASE_URL names no user")
    ssl = "require"
    for key, value in pairs:
        # An allow-list: host, hostaddr, service, options, search_path and every other key is refused.
        if key != "sslmode" or value not in _SSL_MODES:
            problems.append("DATABASE_URL query has something other than an sslmode this program allows")
            break
        ssl = value
    if problems:
        return None, problems
    return Target(expected_host, EXPECTED_PORT, user, password, ssl), []


async def read_project_id() -> str:
    """The metadata server's project id, asked over one plain connection: no resolver, no proxy, no redirect, one
    limit on the whole of it, and it ends at once when the job is told to stop. "" for any answer but a clean one."""
    async def ask() -> str:
        reader, writer = await asyncio.open_connection(METADATA_ADDRESS, 80, limit=8192)
        try:
            writer.write(("GET " + METADATA_PATH + " HTTP/1.0\r\nHost: " + METADATA_ADDRESS
                          + "\r\nMetadata-Flavor: Google\r\nConnection: close\r\n\r\n").encode("ascii"))
            await writer.drain()
            head = (await reader.readuntil(b"\r\n\r\n")).decode("ascii").split("\r\n")
            status = head[0].split(" ")
            headers = [(name.strip().lower(), value.strip())
                       for name, _, value in (line.partition(":") for line in head[1:] if line)]
            # The platform marks its own answers; anything else that happens to listen there does not.
            if (status[0] not in ("HTTP/1.0", "HTTP/1.1") or status[1:2] != ["200"]
                    or [v for n, v in headers if n == "metadata-flavor"] != ["Google"]
                    or any(n == "transfer-encoding" for n, _ in headers)):
                return ""
            length = [v for n, v in headers if n == "content-length"]
            if len(length) != 1 or not length[0].isdigit() or not 0 < int(length[0]) <= 200:
                return ""
            body = await reader.readexactly(int(length[0]))
            # A length shorter than what was sent is not a clean answer: the rest could be the real one.
            if await reader.read(1):
                return ""
            return body.decode("ascii")
        finally:
            writer.close()

    return await asyncio.wait_for(ask(), METADATA_TIMEOUT_SECONDS)


def prod_form(name: Any) -> bool:
    """pivota_<digits>...: how production's live database, and every --new-db restore, is named."""
    return str(name).startswith("pivota_") and str(name)[7:8].isdigit()


async def server_problems(conn: Any, *, expected_db: str = EXPECTED_DB) -> List[str]:
    """Reasons the database we reached is not staging's. Empty list = proceed. ALL of it must hold: production's
    instance still has an old database named like staging's, so the name alone proves nothing."""
    try:
        name = await conn.fetchval("SELECT current_database()")
        if prod_form(name):
            return ["current_database() has the form of production's live database"]
        if name != expected_db:
            return ["current_database() is not staging's"]
        if await conn.fetchval("SELECT count(*) FROM pg_catalog.pg_roles WHERE rolname = $1 AND NOT rolcanlogin",
                               STAGING_MARKER_ROLE) != 1:
            return ["this server does not have staging's marker role"]
        # A replica would answer a census with old rows.
        if await conn.fetchval("SELECT pg_is_in_recovery()") is not False:
            return ["the server is a replica"]
    except Exception as exc:  # noqa: BLE001 — cannot tell where we are: that is an abort
        return [f"could not read what this server is ({type(exc).__name__})"]
    return []


# --- rows where money may be moving ------------------------------------------------------------

#: Only the rail's own answer (or an operator's close-declined, with evidence) may end these, and the rail's own
#: expiry sweep skips them for the same reason (db/a2a_rail_ledger.py `_EXPIRE_SQL`).
_A2A_HELD = (
    "(state = 'paying' OR (state NOT IN ('completed', 'failed', 'refused', 'expired') "
    "AND (pending_write IS NOT NULL OR COALESCE(last_error_code, '') LIKE '%money_result_seen%')))"
)
#: A purchase that is not over, unless it is in a state before any dispatch and carries no evidence of one: what the
#: rail's own sweeps leave alone is held here too (db/reap_agentic_ledger.py: a 'quoting' row without version-1
#: tracking "may have" dispatched, and services/reap_agentic_purchase.py parks a row whose checkout may exist under
#: one of two codes). The version is compared on its own, not through COALESCE, so that SQLite compares it as the
#: column's type.
_REAP_PRE_DISPATCH = (
    "state IN ('resolving', 'needs_enrollment', 'quoting', 'awaiting_approval') "
    "AND reap_checkout_id IS NULL AND checkout_dispatch_key IS NULL AND reap_order_id IS NULL "
    "AND (state NOT IN ('quoting', 'awaiting_approval') "
    "OR (dispatch_tracking_version IS NOT NULL AND dispatch_tracking_version = 1)) "
    "AND (last_error_code IS NULL "
    "OR last_error_code NOT IN ('checkout_dispatch_unresolved', 'checkout_created_hosted_url_refused'))"
)
_REAP_HELD = "(state NOT IN ('completed', 'failed', 'refused', 'expired') AND NOT (" + _REAP_PRE_DISPATCH + "))"
#: The contact is the one thing the A2A rail's own purge clears in ANY state, so it is cleared on held rail rows
#: too. Nothing else of a held row is written.
_HELD_CONTACT = {
    "a2a_rail_purchases": ("buyer_email", "shipping_address"),
    "reap_agentic_purchases": ("buyer_email", "shipping_address"),
}

#: A payment is over in these words. Any other word, an unknown one or none included, may still be moving.
_PAID_OVER = (
    "('paid', 'succeeded', 'success', 'completed', 'settled', 'refunded', 'partially_refunded', 'cancelled', "
    "'canceled', 'failed', 'payment_failed', 'expired', 'voided', 'authorization_voided', 'no_payment_required')"
)


class RowHold(NamedTuple):
    """A table's own rule: a row where it is not known to be FALSE is held."""

    predicate: str
    state: str
    reason: str


class Link(NamedTuple):
    """A row of `child` names a row of `parent`: child.`columns` = parent.`keys`, pair by pair, as text, none of them
    NULL or ''. `down`: a held parent holds every row that names it. `up`: a held row holds the row it names."""

    child: str
    columns: Tuple[str, ...]
    parent: str
    keys: Tuple[str, ...]
    down: bool = True
    up: bool = True


def _not_over(column: str = "status", over: str = _PAID_OVER) -> str:
    return "LOWER(COALESCE(" + column + ", '')) NOT IN " + over


_STARTED = "a payment was started and its end is not recorded"
_PART_OF = "it belongs to a row that is held"
_ROW_IS_HELD = "its row is held, see the HELD ... rows lines"
_NO_PARENT = "the table it names is not in this database, so nothing says that row is not held"
_RAIL_OVER = "('completed', 'failed', 'refused', 'expired')"

#: table -> its own rule for the rows that are HELD whole: a payment that is not over. What these rows name, and what
#: names them, is held with them (LINKS). Nothing in this program writes a held row, the rails' contact apart: not the
#: clearing, and not the ending of live rows.
ROW_HOLDS: Dict[str, RowHold] = {
    "a2a_rail_purchases": RowHold(
        _A2A_HELD, "state", "money may be moving: only the rail's answer or an operator close ends it"),
    "reap_agentic_purchases": RowHold(
        _REAP_HELD, "state", "money may be moving: only the rail's answer or an operator close ends it"),
    "acp_checkout_sessions": RowHold(
        "(COALESCE(status, '') = 'completing' OR (capture_attempt IS NOT NULL AND capture_attempt > 0 "
        "AND COALESCE(status, '') NOT IN ('completed', 'canceled', 'cancelled')))", "status",
        "a capture was started and its end is not recorded"),
    # A cart nobody has paid from yet is not a payment; anything past that, or any word not listed, is.
    "checkout_sessions": RowHold(
        "(" + _not_over() + " AND (payment_token IS NOT NULL OR COALESCE(status, '') NOT IN "
        "('created', 'not_ready_for_payment', 'ready_for_payment')))", "status", _STARTED),
    # Written by a session store outside this repo: its words are not known here, so any word that is not a known
    # end of a payment holds the row.
    "ucp_checkout_sessions": RowHold("(" + _not_over() + ")", "status", _STARTED),
    "readiness_checkout_sessions": RowHold(
        "(" + _not_over("status", "('order_created', 'state_synced', 'canceled', 'cancelled', 'expired', 'failed')")
        + ")", "status", _STARTED),
    "agent_issued_cards": RowHold(
        "(COALESCE(status, '') NOT IN ('revoked', 'exhausted', 'expired', 'failed'))", "status", "a live issued card"),
    "orders": RowHold(
        "(" + _not_over("payment_status") + " AND (payment_intent_id IS NOT NULL OR "
        "LOWER(COALESCE(payment_status, '')) NOT IN ('', 'unpaid', 'pending', 'awaiting_payment', "
        "'awaiting_checkout')))", "payment_status", _STARTED),
    "payments": RowHold("(" + _not_over() + ")", "status", _STARTED),
    "payment_attempts": RowHold("(" + _not_over() + ")", "status", _STARTED),
    "transactions": RowHold("(" + _not_over() + ")", "status", _STARTED),
    "ap2_transactions": RowHold("(" + _not_over() + ")", "status", _STARTED),
    "x402_transactions": RowHold("(" + _not_over() + ")", "status", _STARTED),
    "stripe_events": RowHold(
        "(" + _not_over("status", "('processed', 'ignored')") + ")", "status", "a payment event nobody has finished"),
    "webhook_events": RowHold(
        "(" + _not_over("status", "('processed', 'ignored')") + ")", "status", "a payment event nobody has finished"),
    "refund_records": RowHold("(" + _not_over() + ")", "status", "a refund is not finished"),
    "refund_retry_queue": RowHold(
        "(retry_count IS NULL OR max_retries IS NULL OR retry_count < max_retries)", "'due'",
        "a refund that will be tried again at the payment provider"),
    "after_sales_cases": RowHold(
        "(" + _not_over("status", "('closed', 'completed', 'refunded', 'rejected', 'cancelled', 'canceled')") + ")",
        "status", "a return or refund that is not finished"),
    "return_records": RowHold(
        "(" + _not_over("status", "('closed', 'cancelled', 'canceled')") + ")", "status", "a return that is not finished"),
    "dispute_records": RowHold(
        "(" + _not_over("status", "('won', 'lost', 'closed')") + ")", "status", "a dispute that is not decided"),
    # No word of a booking says what became of its deposit.
    "service_bookings": RowHold("(deposit_payment_intent IS NOT NULL)", "status", "a deposit was taken"),
    # The journal stamp is written before Pivota's one complete_checkout is sent (db/shop_pay_rail_ledger): from
    # then until the store's answer is recorded, money may be moving.
    "shop_pay_purchases": RowHold(
        "(complete_started_at IS NOT NULL AND state NOT IN ('completed', 'failed'))", "state",
        "a completion was sent and its result is not known"),
    "shop_checkouts": RowHold(
        "(completion_attempted_at IS NOT NULL AND COALESCE(outcome, '') NOT IN ('completed', 'canceled', 'declined'))",
        "outcome", "a completion was attempted and its result is not known"),
}

_ORDER = ("order_id",)
_REF = ("agent_id", "agent_user_ref_hash")
#: What names what, besides "a column named order_id names an order" (`links`). Each is followed both ways unless
#: it says otherwise: a held payment holds its order, and a held order holds every row that names it. `down=False`
#: where one parent is shared by many rows that have nothing to do with each other (a buyer, an enrollment, a shop
#: login); `up=False` where the child cannot be held but through its parent.
_LINKS = (
    Link("quotes", ("consumed_order_id",), "orders", _ORDER),
    Link("payments", ("payment_intent_id",), "orders", ("payment_intent_id",)),
    Link("dispute_records", ("payment_intent_id",), "orders", ("payment_intent_id",)),
    Link("dispute_records", ("payment_intent_id",), "payments", ("payment_intent_id",)),
    Link("refund_retry_queue", ("refund_id",), "refund_records", ("refund_id",)),
    Link("commerce_interactions", ("refund_id",), "refund_records", ("refund_id",)),
    Link("agent_card_auth_decisions", ("card_id",), "agent_issued_cards", ("card_id",), up=False),
    Link("reap_webhook_events", ("card_id",), "agent_issued_cards", ("card_id",), up=False),
    Link("a2a_rail_purchases", ("member_id",), "a2a_rail_buyer_refs", ("member_id",), down=False),
    Link("a2a_rail_purchases", _REF, "buyer_identity_links", _REF, down=False),
    Link("reap_agentic_purchases", _REF, "buyer_identity_links", _REF, down=False),
    Link("reap_agentic_purchases", ("enrollment_id",), "reap_agentic_enrollments", ("id",), down=False),
    # The rail finds a buyer's active enrollment by buyer_ref, not by the purchase's enrollment_id.
    Link("reap_agentic_purchases", ("buyer_ref",), "reap_agentic_enrollments", ("buyer_ref",), down=False),
    Link("agent_purchases", ("rail_purchase_id",), "reap_agentic_purchases", ("id",), up=False),
    Link("agent_purchases", ("rail_purchase_id",), "a2a_rail_purchases", ("id",), up=False),
    Link("agent_purchases", ("rail_purchase_id",), "shop_pay_purchases", ("id",), up=False),
    Link("shop_pay_purchases", _REF, "buyer_identity_links", _REF, down=False),
    # A stop row (migration 323) names the Shop Pay purchase that tripped it, when one did.
    Link("shop_pay_rail_stops", ("purchase_id",), "shop_pay_purchases", ("id",), up=False),
    Link("agent_purchase_events", ("purchase_id",), "agent_purchases", ("id",), up=False),
    Link("agent_purchase_events", ("purchase_id",), "reap_agentic_purchases", ("id",), up=False),
    Link("agent_purchase_events", ("purchase_id",), "a2a_rail_purchases", ("id",), up=False),
    Link("agent_purchase_events", ("purchase_id",), "shop_pay_purchases", ("id",), up=False),
    Link("agent_webhook_deliveries", ("event_id",), "agent_purchase_events", ("event_id",), up=False),
    Link("partner_agent_merchant_blocks", ("purchase_id",), "agent_purchases", ("id",), up=False),
    Link("partner_agent_merchant_blocks", ("purchase_id",), "reap_agentic_purchases", ("id",), up=False),
    Link("partner_agent_merchant_blocks", ("purchase_id",), "a2a_rail_purchases", ("id",), up=False),
    Link("a2a_shopify_link_evidence", ("purchase_id",), "agent_purchases", ("id",), up=False),
    Link("a2a_shopify_link_evidence", ("purchase_id",), "reap_agentic_purchases", ("id",), up=False),
    Link("a2a_shopify_link_evidence", ("purchase_id",), "a2a_rail_purchases", ("id",), up=False),
    # What a finished AgenPaz order proved (migration 332): one row per ended A2A purchase, written after it ended.
    Link("agenpaz_order_outcomes", ("purchase_id",), "agent_purchases", ("id",), up=False),
    Link("agenpaz_order_outcomes", ("purchase_id",), "reap_agentic_purchases", ("id",), up=False),
    Link("agenpaz_order_outcomes", ("purchase_id",), "a2a_rail_purchases", ("id",), up=False),
    # A seller's proof-state order (migration 336): one row per A2A rail purchase (ap_) counted toward its trial.
    Link("seller_proof_orders", ("purchase_id",), "agent_purchases", ("id",), up=False),
    Link("seller_proof_orders", ("purchase_id",), "reap_agentic_purchases", ("id",), up=False),
    Link("seller_proof_orders", ("purchase_id",), "a2a_rail_purchases", ("id",), up=False),
    Link("acp_delegate_allowances", ("checkout_session_id",), "checkout_sessions", ("id",), up=False),
    Link("acp_delegate_allowances", ("checkout_session_id",), "acp_checkout_sessions", ("id",), up=False),
    Link("delegate_tokens", ("checkout_session_id",), "checkout_sessions", ("id",), up=False),
    Link("delegate_tokens", ("checkout_session_id",), "acp_checkout_sessions", ("id",), up=False),
    # Both ways: an outbox row is also held through its order, and then the session it names is too.
    Link("webhook_outbox", ("checkout_session_id",), "checkout_sessions", ("id",)),
    Link("webhook_outbox", ("checkout_session_id",), "acp_checkout_sessions", ("id",)),
    Link("readiness_order_sync_events", ("checkout_id",), "readiness_checkout_sessions", ("checkout_id",), up=False),
    Link("ucp_order_webhook_deliveries", ("checkout_id",), "ucp_checkout_sessions", ("id",), up=False),
    Link("service_booking_notifications_outbox", ("booking_id",), "service_bookings", ("booking_id",), up=False),
    Link("shop_checkouts", ("link_id",), "shop_account_links", ("link_id",), down=False),
)


#: A column of this name, in any table but its own, names that table's row by that key, both ways.
GENERIC = {
    "order_id": ("orders", "order_id"), "quote_id": ("quotes", "quote_id"), "payment_id": ("payments", "payment_id"),
    "intent_id": ("checkout_intents", "intent_id"), "checkout_id": ("readiness_checkout_sessions", "checkout_id"),
}


def in_public(table: str) -> bool:
    """A key of live_schema / REGISTRY that names a table of `public`. Every statement this program builds names
    `public.`, so a table outside it (keyed schema.table) is never planned, linked, held, locked or analyzed."""
    return "." not in table


def links() -> Tuple[Link, ...]:
    """_LINKS, and every GENERIC column, both ways. A table held whole is left out: nothing is written there
    whatever its rows name."""
    whole = set(HOLD_REASONS) - PARTIAL_HOLD
    written = {(link.child, link.columns, link.parent) for link in _LINKS}
    generic = tuple(Link(t, (column,), parent, (key,)) for column, (parent, key) in sorted(GENERIC.items())
                    for t, columns in sorted(REGISTRY.items())
                    if in_public(t) and column in columns and t != parent and t not in whole and (t, (column,), parent) not in written)
    return tuple(link for link in _LINKS + generic if link.child not in whole and link.parent not in whole)


#: GENERIC columns that one known schema has and another does not (staging has these, the repo's does not). Where a
#: database lacks one, no row of it names that parent, so its link is not followed and the column is not missing.
#: Every other column a link reads stays a stop when it is missing: it may have been renamed.
ONLY_IN_SOME = frozenset({("checkout_intents", "order_id")})


def links_in(schema: Mapping[str, Any]) -> Tuple[Link, ...]:
    """links() whose child is in this database, less those whose only column is one of ONLY_IN_SOME that this
    database does not have."""
    return tuple(link for link in links() if link.child in schema and not any(
        (link.child, c) in ONLY_IN_SOME and c not in schema[link.child] for c in link.columns))


def own_predicate(table: str, schema: Mapping[str, Any]) -> Optional[str]:
    """The table's own rule in this database, or None. A column is always written with its table's name: inside a
    subquery a bare one could bind to the wrong row."""
    hold = ROW_HOLDS.get(table)
    if hold is None or table not in schema:
        return None
    if table != "reap_agentic_purchases":
        return hold.predicate
    # A dispatch on record holds a purchase that is not over. With no journal, nothing proves there was none.
    evidence = "TRUE" if "reap_checkout_dispatch_events" not in schema else (
        "EXISTS (SELECT 1 FROM public.reap_checkout_dispatch_events e__ WHERE CAST(e__.purchase_id AS TEXT) = "
        "CAST(reap_agentic_purchases.id AS TEXT))")
    return "(" + hold.predicate + " OR (state NOT IN " + _RAIL_OVER + " AND " + evidence + "))"


def held_tables(schema: Mapping[str, Any]) -> List[str]:
    """Every table of this database in which a row can be held."""
    names = set(ROW_HOLDS) | {t for link in links() for t in (link.child, link.parent)}
    return sorted(t for t in names if t in schema and in_public(t))


def _is_row_id(text: Any) -> bool:
    """A ctid, `(page,item)`, or SQLite's rowid: digits and nothing else."""
    if not isinstance(text, str) or not text.isascii():
        return False
    parts = text[1:-1].split(",") if text[:1] == "(" and text[-1:] == ")" else [text]
    return len(parts) in (1, 2) and (len(parts) == 2) == (text[:1] == "(") and all(p.isdigit() for p in parts)


#: Row ids in one read of a step of the closure: they are given as ONE parameter and found by their place (a TID
#: scan), so a step costs one read of the other table, however many rows are held.
_STEP_ROWS = 100000


def rows_sql(ids: Any, alias: str = "") -> str:
    """The rows with these ids, which came from the server and are checked to be ids before they are written."""
    ids = list(ids)
    if not all(_is_row_id(i) for i in ids):
        raise ValueError("not a row id")
    ids.sort()
    if not ids:
        return "FALSE"
    return "CAST(" + (alias + "." if alias else "") + "ctid AS TEXT) IN (" + ", ".join("'" + i + "'" for i in ids) + ")"


def seed_sql(table: str, schema: Mapping[str, Any]) -> Optional[str]:
    predicate = own_predicate(table, schema)
    return None if predicate is None else (
        "SELECT CAST(ctid AS TEXT) AS r FROM public." + _ident(table) + " WHERE (" + predicate + ") IS NOT FALSE")


def _named(link: Link, alias: str) -> str:
    return " AND ".join("COALESCE(CAST(" + alias + "." + _ident(c) + " AS TEXT), '') <> ''" for c in link.columns)


def orphan_sql(link: Link) -> str:
    """The rows that name a row of a table this database does not have."""
    return "SELECT CAST(ctid AS TEXT) AS r FROM public." + _ident(link.child) + " c__ WHERE " + _named(link, "c__")


def step_sql(link: Link, down: bool) -> str:
    """The rows one step from the rows $1 names (row ids, one space between two): the children of those parents
    (`down`), or the parents those children name."""
    match = " AND ".join(
        "CAST(c__." + _ident(c) + " AS TEXT) = CAST(p__." + _ident(k) + " AS TEXT)" for c, k in zip(link.columns, link.keys))
    found, start = ("c__", "p__") if down else ("p__", "c__")
    return ("SELECT DISTINCT CAST(" + found + ".ctid AS TEXT) AS r FROM public." + _ident(link.child) + " c__ JOIN public."
            + _ident(link.parent) + " p__ ON " + match + " AND " + _named(link, "c__") + " WHERE " + start
            + ".ctid = ANY(CAST(string_to_array($1, ' ') AS tid[]))")


async def held_rows(schema: Mapping[str, Any], read: Callable[..., Awaitable[List[Any]]]) -> Dict[str, Dict[str, str]]:
    """table -> {row id: why it is held}, in this snapshot. ONE set, grown to a fixed point: a row joins it once, and
    each step starts only from the rows the step before added, so a cycle of links ends like any other path."""
    held: Dict[str, Dict[str, str]] = {t: {} for t in held_tables(schema)}
    added: Dict[str, set] = {}

    def add(table: str, rows: List[Any], why: str) -> None:
        for row in rows:
            if row["r"] not in held[table]:
                held[table][row["r"]] = why
                added.setdefault(table, set()).add(row["r"])

    for table in held:
        sql = seed_sql(table, schema)
        if sql:
            add(table, await read(table, sql), ROW_HOLDS[table].reason)
    every = list(links_in(schema))
    for link in every:
        if link.down and link.parent not in schema:
            add(link.child, await read(link.child, orphan_sql(link)), _NO_PARENT)
    every = [link for link in every if link.parent in schema]
    while added:
        step, added = added, {}
        for link in every:
            for down, start, found in ((True, link.parent, link.child), (False, link.child, link.parent)):
                if not (link.down if down else link.up) or not step.get(start):
                    continue
                ids = sorted(step[start])
                if not all(_is_row_id(i) for i in ids):
                    raise ValueError("not a row id")
                for i in range(0, len(ids), _STEP_ROWS):
                    add(found, await read(found, step_sql(link, down), " ".join(ids[i:i + _STEP_ROWS])), _PART_OF)
    return held


def held_sql(held: Optional[Mapping[str, Mapping[str, str]]], table: str) -> str:
    """The held rows of this table as SQL, "" when none is."""
    rows = (held or {}).get(table)
    return rows_sql(rows) if rows else ""


#: What the last statements of a scrub write on a held rail row: left out of its digest, which is keyed by its id
#: because that write moves it.
_CONTACT_WRITE = ("buyer_email", "shipping_address", "contact_purged_at", "updated_at")


def digest_sql(table: str, schema: Mapping[str, Any], where: str) -> str:
    """Each row's key and a digest of every value in it. `where` names the rows (as `x__`)."""
    rail = table in _HELD_CONTACT
    columns = [c for c in sorted(schema[table]) if not (rail and c in _CONTACT_WRITE)]
    text = " || '|' || ".join(
        "CASE WHEN x__." + _ident(c) + " IS NULL THEN 'n' ELSE 'v' || CAST(x__." + _ident(c) + " AS TEXT) END"
        for c in columns) or "''"
    key = "CAST(x__.id AS TEXT)" if rail else "CAST(x__.ctid AS TEXT)"
    return "SELECT " + key + " AS k, md5(" + text + ") AS d FROM public." + _ident(table) + " x__ WHERE " + where


async def held_digests(
    schema: Mapping[str, Any], held: Mapping[str, Mapping[str, str]], read: Callable[..., Awaitable[List[Any]]],
    seen: Optional[Mapping[str, Mapping[str, str]]] = None,
) -> Dict[str, Dict[str, str]]:
    """table -> {key: digest} of every held row: as the census finds them, or (`seen`) the same rows again, a held
    rail row by its id. Anything that moved or changed a held row makes the two differ."""
    found: Dict[str, Dict[str, str]] = {}
    for table, rows in held.items():
        if not rows:
            continue
        if seen is not None and table in _HELD_CONTACT:
            # Its primary key. A row without one cannot be found again, so it reads as changed: a refusal.
            ids = sorted(k for k in seen.get(table, {}) if k is not None)
            where = "CAST(x__.id AS TEXT) IN (" + ", ".join(_literal(i) for i in ids) + ")" if ids else "FALSE"
        else:
            where = rows_sql(rows, "x__")
        found[table] = {r["k"]: r["d"] for r in await read(table, digest_sql(table, schema, where))}
    return found


#: A trigger that is not BEFORE ROW, or a rule, on a table the scrub writes: it could write a held row of another
#: table, which would then no longer be where the census found it. (BEFORE ROW: tgtype has ROW = 1 and BEFORE = 2.)
_MOVES = (
    "SELECT c.relname::text AS table_name, t.tgname::text AS name, 'trigger' AS kind "
    "FROM pg_catalog.pg_trigger t JOIN pg_catalog.pg_class c ON c.oid = t.tgrelid "
    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = 'public' AND NOT t.tgisinternal AND (t.tgtype::int & 3) <> 3 AND c.relname = ANY($1::text[]) "
    "UNION ALL "
    "SELECT c.relname::text, r.rulename::text, 'rule' FROM pg_catalog.pg_rewrite r "
    "JOIN pg_catalog.pg_class c ON c.oid = r.ev_class JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = 'public' AND r.rulename <> '_RETURN' AND c.relname = ANY($1::text[]) ORDER BY 1, 2"
)


def written_tables(schema: Mapping[str, Any], plans: Sequence["Plan"]) -> List[str]:
    return sorted(t for t in ({p.table for p in plans if p.update is not None} | {w.table for w in WORK}
                              | set(RAIL_TABLES)) if t in schema and in_public(t))


def named_columns(table: str, sql: str) -> List[str]:
    """The registry's columns of `table` that `sql` names, its quoted words left out."""
    parts = sql.split("'")
    bare = " ".join(parts[0::2])
    words = "".join(c if c.isalnum() or c == "_" else " " for c in bare).split()
    return sorted({w for w in words if w in REGISTRY.get(table, {})})


def missing_columns(schema: Mapping[str, Any]) -> List[str]:
    """Every column a hold, a link or a live-row rule reads that this database does not have. (A scope's column is
    optional: without it, every row is taken for a buyer's. So is one of ONLY_IN_SOME: see links_in.)"""
    needs: List[Tuple[str, str]] = []
    present = set(links_in(schema))
    for table, hold in ROW_HOLDS.items():
        needs += [(table, c) for c in named_columns(table, hold.predicate)]
    for work in WORK:
        sets = " ".join(c + " " + v for c, v in work.sets)
        needs += [(work.table, c) for c in named_columns(work.table, work.state + " " + work.predicate + " " + sets)]
    for link in links():
        if link in present or link.child not in schema:
            needs += [(link.child, c) for c in link.columns] + [(link.parent, k) for k in link.keys]
    return sorted({t + "." + c for t, c in needs if t in schema and c not in schema[t]})


# --- rows something would act on ----------------------------------------------------------------

_SCRUBBED_BY = "'staging_preflight_scrub'"

# The terminal transition's scrub (db/reap_agentic_ledger.py `_TRANSITION_SQL`): PII, offer code and claim nulled,
# terminal_at stamped, plus the hosted approval link, which for a restored row is a LIVE Reap approval URL for a real
# production checkout. Only a purchase before any dispatch, with no evidence of one.
_SCRUB_PURCHASES = (
    "UPDATE public.reap_agentic_purchases "
    "SET state = 'refused', last_error_code = 'staging_preflight_scrub', "
    "shipping_address = NULL, buyer_email = NULL, offer_code = NULL, "
    "hosted_url = NULL, hosted_url_expires_at = NULL, "
    "claimed_by = NULL, claimed_at = NULL, next_poll_at = NULL, "
    "terminal_at = clock_timestamp(), state_entered_at = clock_timestamp(), "
    "updated_at = clock_timestamp() "
    "WHERE state IN ('resolving', 'needs_enrollment', 'quoting', 'awaiting_approval') "
    "AND reap_checkout_id IS NULL AND checkout_dispatch_key IS NULL AND reap_order_id IS NULL "
    "AND (state NOT IN ('quoting', 'awaiting_approval') "
    "OR (dispatch_tracking_version IS NOT NULL AND dispatch_tracking_version = 1)) "
    "AND (last_error_code IS NULL "
    "OR last_error_code NOT IN ('checkout_dispatch_unresolved', 'checkout_created_hosted_url_refused'))"
)
_SCRUB_ENROLLMENTS = (
    "UPDATE public.reap_agentic_enrollments "
    "SET status = 'dead', hosted_url = NULL, hosted_url_expires_at = NULL, updated_at = clock_timestamp() "
    "WHERE status IN ('pending', 'active')"
)
# The four states the rail's sweep may expire, and its two exclusions (pending_write, money_result_seen).
_SCRUB_A2A_LIVE = (
    "UPDATE public.a2a_rail_purchases "
    "SET state = 'expired', last_error_code = 'staging_preflight_scrub', "
    "buyer_action_kind = NULL, buyer_action_url = NULL, buyer_action_expires_at = NULL, "
    "buyer_email = NULL, shipping_address = NULL, contact_purged_at = clock_timestamp(), "
    "claimed_by = NULL, claimed_at = NULL, "
    "terminal_at = clock_timestamp(), state_entered_at = clock_timestamp(), updated_at = clock_timestamp() "
    "WHERE state IN ('opened', 'needs_payment_method', 'quoting', 'awaiting_authorization') "
    "AND pending_write IS NULL "
    "AND (last_error_code IS NULL OR last_error_code NOT LIKE '%money_result_seen%')"
)
# The Shop Pay rail (db/shop_pay_rail_ledger): only a row BEFORE its complete's journal stamp is ended (the ledger's
# CHECK refuses `expired` after it), with the encrypted buyer token, the buyer page and the claim cleared. A row with
# the stamp is held (ROW_HOLDS) and never written. The rows are picked by the two columns the ledger's CHECKs tie to
# the state (no terminal_at: not ended; no journal stamp: not completing), not by naming the states: one state's name
# reads, to the login-code channel pin test, as a piece of the login-code table's name.
_SCRUB_SHOP_PAY_LIVE = (
    "UPDATE public.shop_pay_purchases "
    "SET state = 'expired', last_error_code = 'staging_preflight_scrub', "
    "buyer_action_kind = NULL, buyer_action_url = NULL, buyer_action_expires_at = NULL, "
    "buyer_token_ciphertext = NULL, buyer_token_expires_at = NULL, "
    "claimed_by = NULL, claimed_at = NULL, "
    "terminal_at = clock_timestamp(), state_entered_at = clock_timestamp(), updated_at = clock_timestamp() "
    "WHERE terminal_at IS NULL AND complete_started_at IS NULL"
)
#: Transaction-local: gone at COMMIT or ROLLBACK.
_SHOP_PAY_SCRUB_SETTING = "SET LOCAL pivota.shop_pay_scrub = 'on'"
_SCRUB_A2A_CONTACT = (
    "UPDATE public.a2a_rail_purchases "
    "SET buyer_email = NULL, shipping_address = NULL, contact_purged_at = clock_timestamp(), "
    "updated_at = clock_timestamp() "
    "WHERE buyer_email IS NOT NULL OR shipping_address IS NOT NULL"
)
_SCRUB_REAP_CONTACT = (
    "UPDATE public.reap_agentic_purchases "
    "SET buyer_email = NULL, shipping_address = NULL, contact_purged_at = clock_timestamp(), "
    "updated_at = clock_timestamp() "
    "WHERE (buyer_email IS NOT NULL OR shipping_address IS NOT NULL) "
    "AND state NOT IN ('completed', 'failed', 'refused', 'expired')"
)
#: The rails' own statements: the ones that end rows run first, the contact ones last (scrub). Literals, so that the
#: repo's invariant about what may end a purchase reads them. A rail table has no foreign key, so a second UPDATE of
#: the same row is harmless there.
RAIL_STATEMENTS = (
    ("purchases", "reap_agentic_purchases", _SCRUB_PURCHASES, True),
    ("enrollments", "reap_agentic_enrollments", _SCRUB_ENROLLMENTS, True),
    ("ended a2a_rail_purchases", "a2a_rail_purchases", _SCRUB_A2A_LIVE, True),
    ("ended shop_pay_purchases", "shop_pay_purchases", _SCRUB_SHOP_PAY_LIVE, True),
    ("a2a contact cleared", "a2a_rail_purchases", _SCRUB_A2A_CONTACT, False),
    ("reap contact cleared", "reap_agentic_purchases", _SCRUB_REAP_CONTACT, False),
)
RAIL_TABLES = ("reap_agentic_purchases", "reap_agentic_enrollments", "a2a_rail_purchases", "shop_pay_purchases")


class Work(NamedTuple):
    """Rows that are live, and how a scrub ends them. Never a row that is held: that is added to the predicate."""

    label: str
    table: str
    state: str
    predicate: str
    sets: Tuple[Tuple[str, str], ...]


_NOW = "clock_timestamp()"
WORK: Tuple[Work, ...] = (
    Work("non-terminal purchase", "reap_agentic_purchases", "state",
         "state NOT IN ('completed', 'failed', 'refused', 'expired')", ()),
    Work("live enrollment", "reap_agentic_enrollments", "status", "status IN ('pending', 'active')", ()),
    Work("live a2a purchase", "a2a_rail_purchases", "state",
         "state NOT IN ('completed', 'failed', 'refused', 'expired')", ()),
    Work("live shop pay purchase", "shop_pay_purchases", "state",
         "state NOT IN ('completed', 'failed', 'refused', 'expired')", ()),
    Work("pending purchase event", "agent_purchase_events", "status", "status = 'pending'",
         (("status", "'abandoned'"), ("skip_reason", _SCRUBBED_BY), ("claimed_by", "NULL"), ("claimed_at", "NULL"))),
    Work("undelivered agent webhook", "agent_webhook_deliveries", "status",
         "status NOT IN ('delivered', 'failed')", (("status", "'failed'"), ("next_retry_at", "NULL"))),
    Work("undelivered merchant webhook", "merchant_webhook_deliveries", "status",
         "status NOT IN ('delivered', 'failed')", (("status", "'failed'"), ("next_retry_at", "NULL"))),
    # Written and sent outside this repo; its words are not known here. next_attempt_at is NOT NULL, so only the status
    # is ended.
    Work("undelivered UCP order webhook", "ucp_order_webhook_deliveries", "status",
         "COALESCE(status, '') NOT IN ('sent', 'delivered', 'failed')", (("status", "'failed'"),)),
    Work("undelivered outbox webhook", "webhook_outbox", "status",
         "status NOT IN ('completed', 'failed')", (("status", "'failed'"), ("next_attempt_at", "NULL"))),
    Work("order sync job", "merchant_order_sync_jobs", "status", "status NOT IN ('done', 'failed')",
         (("status", "'failed'"), ("claimed_by_worker", "NULL"), ("claimed_until", "NULL"))),
    # Its payload is cleared, so an event nobody has processed yet must not be processed empty.
    Work("catalog event", "catalog_sync_events", "status", "status NOT IN ('processed', 'failed')",
         (("status", "'failed'"),)),
    Work("review invitation", "reviews_invitation_send_jobs", "status",
         "status NOT IN ('sent', 'cancelled', 'error')", (("status", "'cancelled'"),)),
    Work("booking notification", "service_booking_notifications_outbox", "status",
         "status NOT IN ('sent', 'ops_acknowledged', 'failed')", (("status", "'failed'"),)),
    Work("open shop link", "shop_account_links", "status", "status <> 'revoked'",
         (("status", "'revoked'"), ("revoked_at", _NOW), ("refresh_token_ct", "NULL"), ("claimed_sub_hash", "NULL"),
          ("refresh_lease_until", "NULL"), ("status_reason", _SCRUBBED_BY))),
    Work("open shop link attempt", "shop_link_attempts", "'open'", "consumed_at IS NULL OR state_hash IS NOT NULL",
         (("consumed_at", "COALESCE(consumed_at, " + _NOW + ")"), ("state_hash", "NULL"), ("code_verifier_ct", "NULL"),
          ("nonce_hash", "NULL"), ("connect_clicked_at", "NULL"))),
    Work("open shopper session", "aurora_auth_sessions", "'open'", "revoked_at IS NULL", (("revoked_at", _NOW),)),
    Work("open shopper login code", "aurora_auth_challenges", "'open'", "consumed_at IS NULL",
         (("consumed_at", _NOW),)),
    # Codes only: the table also counts password guesses (services/signin_attempt_limit.py), and a guess is not
    # ended. Their contact is cleared all the same, whatever the channel.
    Work("open shopper login code", "shop_login_otps", "'open'", "channel IN ('email', 'sms') AND consumed_at IS NULL",
         (("consumed_at", _NOW),)),
    # epoch seconds in these two
    Work("open sign-in token", "mcp_oauth_refresh", "'open'", "revoked_at IS NULL", (("revoked_at", "1"),)),
    Work("open sign-in code", "mcp_oauth_codes", "'open'", "consumed_at IS NULL", (("consumed_at", "1"),)),
    Work("open buyer mandate", "mandates", "status", "status <> 'revoked'",
         (("status", "'revoked'"), ("revoked_at", "COALESCE(revoked_at, " + _NOW + ")"))),
    Work("unused authorization token", "authorization_tokens", "'open'", "used_at IS NULL", (("used_at", _NOW),)),
    Work("unused payment token", "delegate_tokens", "'open'", "used IS NOT TRUE",
         (("used", "TRUE"), ("used_at", _NOW))),
    Work("unused payment allowance", "acp_delegate_allowances", "'open'", "used IS NOT TRUE",
         (("used", "TRUE"), ("used_at", _NOW))),
    # The token itself is the key of the row: it is ended, not cleared.
    Work("unused password reset", "password_reset_tokens", "'open'", "used IS NOT TRUE", (("used", "TRUE"),)),
    Work("open save challenge", "buyer_save_challenges", "'open'", "redeemed_at IS NULL AND expires_at > " + _NOW,
         (("expires_at", _NOW),)),
)


def work_predicate(work: Work, schema: Mapping[str, Any], held: str = "") -> str:
    """The live rows a scrub ends: never one of `held` (SQL, "" for none)."""
    sql = "(" + work.predicate + ")"
    scope = scope_predicate(work.table, schema)
    if scope:
        sql += " AND " + scope
    return "(" + sql + (" AND NOT (" + held + ")" if held else "") + ")"


def work_census(work: Work, schema: Mapping[str, Any], held: str = "") -> str:
    return ("SELECT " + work.state + " AS state, count(*) AS n FROM public." + _ident(work.table)
            + " WHERE " + work_predicate(work, schema, held) + " GROUP BY 1 ORDER BY 1")


# --- whose rows ----------------------------------------------------------------------------------

_ONLY_STAFF = (
    "(EXISTS (SELECT 1 FROM public.auth_memberships m WHERE m.identity_id = {t}.identity_id "
    "AND m.membership_type IN ('employee', 'merchant', 'agent')) "
    "AND NOT EXISTS (SELECT 1 FROM public.auth_memberships m WHERE m.identity_id = {t}.identity_id "
    "AND COALESCE(m.membership_type, '') NOT IN ('employee', 'merchant', 'agent')))"
)
#: Tables that staff and buyers share: the rows that are a buyer's, or not clearly staff's. A shopper gets a
#: `customer` membership (db/accounts.py); someone with both kinds counts as a buyer, and so does no membership.
SCOPE = {
    "auth_identities": "NOT " + _ONLY_STAFF.format(t="auth_identities"),
    "auth_credentials": "NOT " + _ONLY_STAFF.format(t="auth_credentials"),
    "auth_identity_events": "NOT " + _ONLY_STAFF.format(t="auth_identity_events"),
    "users": "COALESCE(role, '') NOT IN ('admin', 'super_admin', 'employee', 'outsourced', 'merchant', 'agent')",
    "password_reset_tokens": "COALESCE(portal, '') NOT IN ('employee', 'merchant', 'agent')",
}
#: The column each of those reads. Not there in this database: every row is taken for a buyer's.
SCOPE_NEEDS = {"auth_identities": "identity_id", "auth_credentials": "identity_id",
               "auth_identity_events": "identity_id", "users": "role", "password_reset_tokens": "portal"}


def scope_predicate(table: str, schema: Mapping[str, Any]) -> Optional[str]:
    """A buyer's row, or not known not to be. None: every row."""
    if table not in SCOPE or SCOPE_NEEDS[table] not in schema.get(table, {}):
        return None
    return "((" + SCOPE[table] + ") IS NOT FALSE)"


# --- what the live database holds -------------------------------------------------------------

#: pg_catalog, not information_schema: the latter hides a table the role has no privilege on, and a hidden
#: table is a missed table. The outer join keeps a table with no column. Plain views hold no data of their
#: own, and no statement here can reach one: every table is named with its schema and found in this list.
#: Materialized views and foreign tables do hold or reach data, so they count as tables.
_LIVE_SCHEMA = (
    "SELECT n.nspname AS schema_name, c.relname AS table_name, a.attname AS column_name, "
    "a.attnotnull AS not_null, t.typcategory::text AS type_category, t.typname::text AS type_name, "
    "CASE WHEN t.typname IN ('varchar', 'bpchar') AND a.atttypmod > 4 THEN a.atttypmod - 4 ELSE 0 END AS max_length, "
    "COALESCE(a.attnum = ANY (i.indkey), false) AS in_key, "
    "u.attnum IS NOT NULL AS in_unique, COALESCE(u.nulls_collide, false) AS nulls_collide "
    "FROM pg_catalog.pg_class c "
    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
    "LEFT JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped "
    "LEFT JOIN pg_catalog.pg_type t ON t.oid = a.atttypid "
    "LEFT JOIN pg_catalog.pg_index i ON i.indrelid = c.oid AND i.indisprimary "
    "LEFT JOIN (SELECT x.indrelid, k.attnum, bool_or(to_jsonb(x) ->> 'indnullsnotdistinct' = 'true') AS nulls_collide "
    "FROM pg_catalog.pg_index x CROSS JOIN LATERAL unnest(x.indkey::int2[]) AS k (attnum) "
    "WHERE x.indisunique GROUP BY 1, 2) u ON u.indrelid = c.oid AND u.attnum = a.attnum "
    "WHERE c.relkind IN ('r', 'p', 'f', 'm') "
    "AND n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast') "
    "AND n.nspname !~ '^pg_(toast_)?temp_' "
    "ORDER BY 1, 2, a.attnum"
)
#: The size is null where this login may not ask for it.
_LIVE_DATABASES = (
    "SELECT datname::text AS name, CASE WHEN has_database_privilege(oid, 'CONNECT') "
    "THEN pg_database_size(oid) END AS bytes FROM pg_catalog.pg_database ORDER BY 1"
)
_LIVE_LARGE_OBJECTS = "SELECT count(*) AS n FROM pg_catalog.pg_largeobject_metadata"
#: Where the planner's statistics quote values of a marked table: its columns, the expressions of its indexes, and
#: its extended statistics. One row each, and no value in any of them.
_STATISTICS = (
    "SELECT 'column' AS kind, s.tablename::text AS table_name, s.tablename::text AS relation, s.attname::text AS name, "
    "''::text AS expression FROM pg_catalog.pg_stats s "
    "WHERE s.schemaname = 'public' AND s.tablename::text = ANY ($1::text[]) "
    "AND (s.most_common_vals IS NOT NULL OR s.histogram_bounds IS NOT NULL OR s.most_common_elems IS NOT NULL) "
    "UNION ALL "
    "SELECT 'index', t.relname::text, i.relname::text, a.attname::text, "
    "pg_get_indexdef(x.indexrelid, a.attnum::int, false) "
    "FROM pg_catalog.pg_index x JOIN pg_catalog.pg_class t ON t.oid = x.indrelid "
    "JOIN pg_catalog.pg_class i ON i.oid = x.indexrelid JOIN pg_catalog.pg_namespace n ON n.oid = t.relnamespace "
    "JOIN pg_catalog.pg_attribute a ON a.attrelid = x.indexrelid "
    "JOIN pg_catalog.pg_stats s ON s.schemaname = 'public' AND s.tablename = i.relname AND s.attname = a.attname "
    "WHERE n.nspname = 'public' AND t.relname::text = ANY ($1::text[]) AND x.indexprs IS NOT NULL "
    "AND x.indkey[a.attnum - 1] = 0 "
    "UNION ALL "
    "SELECT DISTINCT 'extended', e.tablename::text, e.statistics_name::text, '', '' FROM pg_catalog.pg_stats_ext e "
    "WHERE e.schemaname = 'public' AND e.tablename::text = ANY ($1::text[]) AND e.most_common_vals IS NOT NULL "
    "UNION ALL "
    "SELECT 'expression', e.tablename::text, e.statistics_name::text, '', e.expr::text "
    "FROM pg_catalog.pg_stats_ext_exprs e WHERE e.schemaname = 'public' AND e.tablename::text = ANY ($1::text[]) "
    "AND (e.most_common_vals IS NOT NULL OR e.histogram_bounds IS NOT NULL) "
    "ORDER BY 1, 2, 3, 4"
)
#: Values the scrub itself writes, and nothing: never a buyer's.
#: The quoted value has a name no column has: inside the subquery a column would hide it.
_WRITTEN = "(quoted__ IS NULL OR quoted__ IN ('', '{}', '[]', 'null', 'scrubbed', '" + "0" * 64 + "') OR quoted__ LIKE 'scrubbed:%')"


def _literal(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def stale_statistics_sql(
    row: Mapping[str, Any], schema: Mapping[str, Mapping[str, Column]],
    registry: Mapping[str, Mapping[str, Optional[Mark]]],
) -> Optional[str]:
    """Is there a value in these statistics that no row of the table has? One row, one boolean: the values are
    compared on the server and are not part of the answer. None when they cannot quote a marked column."""
    table, kind = row["table_name"], row["kind"]
    marks, here = registry.get(table, {}), "public." + _ident(table)

    def gone(value_sql: str) -> str:
        return ("NOT " + _WRITTEN + " AND NOT EXISTS (SELECT 1 FROM " + here + " r WHERE CAST(" + value_sql
                + " AS TEXT) = quoted__)")

    if kind == "column":
        name = row["name"]
        if name not in schema.get(table, {}) or not marks.get(name):
            return None
        where = " WHERE s.schemaname = 'public' AND s.tablename = " + _literal(table) + " AND s.attname = " + _literal(name)
        plain = gone("r." + _ident(name))
        # An element of an array is not a value of the column: it counts while the column has nothing in it.
        elements = ("NOT " + _WRITTEN + " AND NOT EXISTS (SELECT 1 FROM " + here + " r WHERE r." + _ident(name)
                    + " IS NOT NULL AND CAST(r." + _ident(name) + " AS TEXT) NOT IN ('', '{}', '[]'))")
        return (
            "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_stats s, unnest("
            "COALESCE(s.most_common_vals::text::text[], '{}') || COALESCE(s.histogram_bounds::text::text[], '{}')) AS quoted__"
            + where + " AND " + plain + ") OR EXISTS (SELECT 1 FROM pg_catalog.pg_stats s, "
            "unnest(COALESCE(s.most_common_elems::text::text[], '{}')) AS quoted__" + where + " AND " + elements + ") AS stale")
    if kind == "extended":
        cases = [
            "(c.name = " + _literal(name) + " AND " + gone("r." + _ident(name)) + ")"
            for name, mark in marks.items() if mark and name in schema.get(table, {})]
        if not cases:
            return None
        return (
            "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_stats_ext e, "
            "LATERAL unnest(e.most_common_vals::text[]) WITH ORDINALITY AS m (quoted__, place), "
            "LATERAL (SELECT (e.attnames || COALESCE(e.exprs, '{}')::name[])"
            "[(m.place - 1) % (cardinality(e.attnames) + COALESCE(cardinality(e.exprs), 0)) + 1]::text AS name) c "
            "WHERE e.schemaname = 'public' AND e.tablename = " + _literal(table) + " AND e.statistics_name = "
            + _literal(row["relation"]) + " AND (" + " OR ".join(cases) + ")) AS stale")
    # An expression, as the server writes it: it names its columns without the table.
    expression = gone("(" + row["expression"] + ")")
    source = "pg_catalog.pg_stats" if kind == "index" else "pg_catalog.pg_stats_ext_exprs"
    where = ("s.tablename = " + _literal(row["relation"]) + " AND s.attname = " + _literal(row["name"])
             if kind == "index" else "s.tablename = " + _literal(table) + " AND s.statistics_name = "
             + _literal(row["relation"]) + " AND s.expr = " + _literal(row["expression"]))
    return (
        "SELECT EXISTS (SELECT 1 FROM " + source + " s, unnest("
        "COALESCE(s.most_common_vals::text::text[], '{}') || COALESCE(s.histogram_bounds::text::text[], '{}')) AS quoted__ "
        "WHERE s.schemaname = 'public' AND " + where + " AND " + expression + ") AS stale")


#: Databases that are not a copy of `pivota`. Any other one on the server (infra/gcp/restore_to_cloudsql.sh
#: --new-db leaves pivota_<stamp> ones) may be a second, unscrubbed copy that this connection cannot read.
KNOWN_DATABASES = frozenset({EXPECTED_DB, "postgres", "template0", "template1", "cloudsqladmin", "pci_kb"})

#: A database without these is not the one the registry describes: STOP, never CLEAR.
REQUIRED_TABLES = (
    "reap_agentic_purchases", "reap_agentic_enrollments", "reap_agentic_purchase_keys", "a2a_rail_purchases",
)

KINDS = {"c": "contact", "k": "card", "l": "link", "f": "fingerprint", "t": "secret", "p": "personal", "x": "payload"}
_HOWS = ("", "s", "h", "a")

#: Why a HELD table must not change. Every table with a `!` mark has a reason here, and no other table does.
HOLD_REASONS = {
    "agenpaz_shipment_bindings": "protected purchase, merchant order and parcel binding",
    "agenpaz_shipment_events": "immutable package evidence for a bound buyer order",
    "agenpaz_tracking_outbox": "purchase-linked notification revisions must never be sent on staging",
    "aurora_budget_preference_events": "a CHECK allows no empty tier",
    "aurora_dupe_kb": "what a shopper typed or pasted is the primary key",
    "aurora_product_intel_kb": "what a shopper typed or pasted is the primary key",
    "aurora_travel_context_kb": "where a shopper is going is the primary key",
    "a2a_rail_held_order_finish_audit": "append-only by trigger",
    "a2a_rail_held_wait_close_audit": "append-only by trigger",
    "a2a_rail_manual_resolution_audit": "append-only by trigger",
    "agent_product_basket_proofs": "the buyer's passkey proof behind each store's limit; clearing it could place without one",
    "agent_product_basket_stores": "each store's open key replays its one purchase; clearing it could open a second",
    "agent_product_baskets": "the buyer's one approval of every store's limit; clearing it could place without one",
    "agent_product_selections": "the open key replays the buyer's one purchase; clearing it could open a second",
    "agent_purchase_consents": "insert-only record of what the buyer accepted",
    "buyer_review_idempotency_keys": "a request-key store: the key is what stops a second one",
    "commerce_kv": "the gateway's money ledger: orders, idempotency, quote claims and confirmations",
    "employee_audit_logs": "audit record: it holds copies of whole rows, reviews included",
    "funnel_events": "append-only",
    "gateway_caller_limit_counters": "the caller is in the primary key",
    "idempotency_keys": "a request-key store: the key is what stops a second one",
    "mvp_events": "append-only, hash chained",
    "mvp_idempotency_keys": "a request-key store: the key is what stops a second one",
    "offer_checkout_bindings": "immutable scoped reference from the chosen offer to its winning payment rail",
    "offer_intents": "buyer alias and request are part of the primary key shared by choices and observations",
    "offer_observations": "buyer and request are part of the key and seller actions refer to one another",
    "offer_payment_adjustments": "immutable cumulative refund evidence tied to the canonical receipt",
    "offer_payment_facts": "immutable submission and receipt evidence used for reconciliation",
    "pcs_audit_logs": "append-only, hash chained",
    "pcs_evidence_packs": "immutable by version, signed",
    "pcs_order_facts": "append-only, hash chained",
    "pcs_shopify_webhook_events": "the payload's hash is a link of a hash chain",
    "reap_agentic_purchase_keys": "rows are never deleted: the key is what stops a second purchase (only the request hash is spent after retention)",
    "reap_checkout_dispatch_events": "append-only by trigger",
    "reap_checkout_dispatch_resolution_audit": "append-only audit",
    "reap_checkout_manual_resolution_audit": "append-only audit",
    "reap_unopened_attempt_retirements": "kept for the lifetime of the request keys",
    "saved_card_reviews": "one decision per purchase, bound to the buyer, card and exact reviewed facts",
    "shop_account_claims": "the claim is the primary key, and is what stops a second account linking the login",
    "vic_authorizations": "a reusable spending authorization and its balance must stay bound to the buyer",
    "vic_operations": "replay and reconciliation evidence for the authorization and each draw",
    "vic_provider_journal": "the provider token each operation was answered with, pinned for reconciliation",
}
#: Tables where only the `!` columns are held and the rest is cleared. The app itself rewrites this payload
#: in place for a GDPR request (routes/webhook_routes.py), and leaves the hash beside it.
PARTIAL_HOLD = frozenset({"pcs_shopify_webhook_events"})

SENTINEL = "scrubbed"


class Mark(NamedTuple):
    """What a registry column may hold, and what may be done about it."""

    held: bool
    kind: str  # a KINDS letter
    how: str  # a _HOWS letter


class Column(NamedTuple):
    not_null: bool
    category: str
    type_name: str
    in_key: bool
    in_unique: bool = False
    nulls_collide: bool = False
    max_length: int = 0  # 0: no limit


class Count(NamedTuple):
    column: str
    kind: str
    held: str  # the reason, or "" for a value that may be cleared
    predicate: str
    rows: str = ""  # "" every row, "free" the rows not held, "held" the held ones


class Plan(NamedTuple):
    """The SQL for one table. `update` is None when nothing in it may be written. `held`: its held rows as SQL."""

    table: str
    counts: Tuple[Count, ...]
    update: Optional[str]
    held: str = ""


def parse_registry(text: str) -> Dict[str, Dict[str, Optional[Mark]]]:
    """`table: col col=c col!f ...`, one line a table. An unreadable or repeated entry raises."""
    registry: Dict[str, Dict[str, Optional[Mark]]] = {}
    for line in text.strip().splitlines():
        table, _, rest = line.partition(": ")
        if not rest or table in registry:
            raise ValueError("registry line is unreadable or repeated: " + table)
        columns: Dict[str, Optional[Mark]] = {}
        for token in rest.split():
            name, sign, mark = token, "", ""
            for candidate in ("=", "!"):
                if candidate in token:
                    name, sign, mark = token.partition(candidate)
                    break
            if not name or name in columns or (sign and (mark[:1] not in KINDS or mark[1:] not in _HOWS)):
                raise ValueError("registry column is unreadable or repeated: " + table + "." + token)
            columns[name] = Mark(sign == "!", mark[:1], mark[1:]) if sign else None
        if "." in table and any(columns.values()):
            # Every statement here names `public`: a mark on another schema's table could never be counted or cleared.
            raise ValueError("a table outside public cannot hold a mark: " + table)
        registry[table] = columns
    return registry


def _ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


class NoPlan(Exception):
    """A marked column has no value that is safe to write. The message is a table and column name."""


def _clear_value(table: str, name: str, mark: Mark, columns: Mapping[str, Column]) -> str:
    """The SQL value a marked column is cleared to, from its LIVE nullability, type and unique indexes."""
    column = columns[name]
    if column.in_key:
        raise NoPlan("a primary key column cannot be cleared: " + table + "." + name)
    needs_value = column.not_null or column.nulls_collide or mark.how in ("s", "h")
    if not needs_value and mark.how != "a":
        return "NULL"
    if column.type_name in ("json", "jsonb"):
        if column.in_unique:
            raise NoPlan("no clear value for a UNIQUE column of this type: " + table + "." + name)
        return "'[]'" if mark.how == "a" else "'{}'"
    if mark.how == "a" and not needs_value:
        return "NULL"
    if column.category != "S":
        raise NoPlan("no clear value for a NOT NULL column of this type: " + table + "." + name)
    if column.in_unique:
        key = [c for c, info in columns.items() if info.in_key]
        if len(key) != 1 or mark.how == "h":
            raise NoPlan("a unique column needs a one-column primary key: " + table + "." + name)
        # A hash, so its length is known: the key itself may not fit. Sixteen hex digits are the least used.
        room = min(32, (column.max_length or 99) - len(SENTINEL) - 1)
        if room < 16:
            raise NoPlan("no room for a unique clear value: " + table + "." + name)
        return ("'" + SENTINEL + ":' || substr(md5(COALESCE(CAST(" + _ident(key[0]) + " AS TEXT), '')), 1, "
                + str(room) + ")")
    if mark.how in ("s", "h"):
        value = SENTINEL if mark.how == "s" else "0" * 64
        if 0 < column.max_length < len(value):
            raise NoPlan("no room for the clear value: " + table + "." + name)
        return "'" + value + "'"
    return "''"


def _filled(name: str, clear: str) -> str:
    """True when the column holds something other than nothing, or other than what the scrub writes there.

    Where the scrub writes NULL or '', the sentinel's own text counts as a value."""
    text = "CAST(" + _ident(name) + " AS TEXT)"
    sql = _ident(name) + " IS NOT NULL AND " + text + " NOT IN ('', '{}', '[]', 'null')"
    if clear not in ("NULL", "''", "'{}'", "'[]'"):
        sql += " AND " + text + " <> " + clear
    return "(" + sql + ")"


def plan_table(
    table: str, marks: Mapping[str, Optional[Mark]], schema: Mapping[str, Mapping[str, Column]],
    held: Optional[Mapping[str, Mapping[str, str]]] = None,
) -> Optional[Plan]:
    """None when there is nothing to count and nothing to write in this table of this database. One UPDATE ends the
    table's live rows and clears its marked columns: Postgres checks the foreign key of a row again when the same
    transaction updates it twice, and one old orphan would then stop every scrub. `held` (held_rows) is named once,
    in its WHERE: a held row is not written at all."""
    columns = schema[table]
    present = [(name, mark) for name, mark in marks.items() if mark is not None and name in columns]
    works = [w for w in WORK if w.table == table and w.sets]
    if not present and not works:
        return None
    reason = HOLD_REASONS.get(table, "")
    counts = [Count(name, mark.kind, reason or "held", _filled(name, "NULL"))
              for name, mark in present if mark.held]
    if counts and table not in PARTIAL_HOLD:
        # ONE held column holds the whole table: no UPDATE is ever built for it.
        return Plan(table, tuple(counts), None)
    rows, scope = held_sql(held, table), scope_predicate(table, schema)
    limit = " AND " + scope if scope else ""
    values: Dict[str, List[Tuple[str, str]]] = {}
    touched: List[str] = []
    for work in works:
        condition = work_predicate(work, schema)
        touched.append(condition)
        for name, value in work.sets:
            values.setdefault(name, []).append((condition, value))
    for name, mark in present:
        if mark.held:
            continue
        clear = _clear_value(table, name, mark, columns)
        is_filled = _filled(name, clear) + limit
        if rows and name not in _HELD_CONTACT.get(table, ()):
            counts.append(Count(name, mark.kind, "", is_filled, "free"))
            counts.append(Count(name, mark.kind, _ROW_IS_HELD, is_filled, "held"))
        else:
            counts.append(Count(name, mark.kind, "", is_filled))
        condition = "(" + is_filled + ")"
        touched.append(condition)
        values.setdefault(name, []).append((condition, clear))
    if not touched:
        return Plan(table, tuple(counts), None, rows)
    sets = [
        _ident(name) + " = CASE" + "".join(" WHEN " + when + " THEN " + then for when, then in cases)
        + " ELSE " + _ident(name) + " END" for name, cases in values.items()]
    return Plan(table, tuple(counts),
                "UPDATE public." + _ident(table) + " SET " + ", ".join(sets) + " WHERE (" + " OR ".join(touched) + ")"
                + (" AND NOT (" + rows + ")" if rows else ""), rows)


def count_sql(plan: Plan) -> List[Tuple[str, List[int]]]:
    """One read for each kind of row a count is about, with the indexes of the counts it answers."""
    reads = []
    for rows, where in (("", ""), ("free", " WHERE NOT (" + plan.held + ")"), ("held", " WHERE " + plan.held)):
        which = [i for i, count in enumerate(plan.counts) if count.rows == rows]
        if which:
            reads.append(("SELECT " + ", ".join(
                "count(CASE WHEN " + plan.counts[i].predicate + " THEN 1 END) AS n" + str(i) for i in which
            ) + " FROM public." + _ident(plan.table) + where, which))
    return reads


async def live_schema(conn: Any) -> Dict[str, Dict[str, Column]]:
    """Every table in every schema. A table outside `public` is keyed schema.table: it is recognised only by a
    registry line of that exact name, and such a line may hold no mark (parse_registry), because every statement
    this program builds names `public`. So it is counted as known, and never counted, cleared or held."""
    schema: Dict[str, Dict[str, Column]] = {}
    for row in await conn.fetch(_LIVE_SCHEMA):
        table = row["table_name"] if row["schema_name"] == "public" else (
            row["schema_name"] + "." + row["table_name"])
        columns = schema.setdefault(table, {})
        if row["column_name"] is not None:
            columns[row["column_name"]] = Column(
                bool(row["not_null"]), row["type_category"], row["type_name"], bool(row["in_key"]),
                bool(row["in_unique"]), bool(row["nulls_collide"]), int(row["max_length"]))
    return schema


def unknown(schema: Mapping[str, Mapping[str, Any]], registry: Mapping[str, Mapping[str, Any]]) -> List[str]:
    """Every live table and column the registry does not list, by name."""
    found: List[str] = []
    for table in sorted(schema):
        if table not in registry:
            found.append("table " + table)
            continue
        found += ["column " + table + "." + c for c in sorted(schema[table]) if c not in registry[table]]
    return found


def make_plans(
    schema: Mapping[str, Mapping[str, Column]], held: Optional[Mapping[str, Mapping[str, str]]] = None,
) -> List[Plan]:
    plans = [plan_table(t, marks, schema, held) for t, marks in sorted(REGISTRY.items())
             if t in schema and in_public(t)]
    return [plan for plan in plans if plan is not None]


async def census(conn: Any) -> Dict[str, Any]:
    """Counts only. Reads the catalog first: a statement never names a table that is not there.

    The caller opens the transaction. Each read is a savepoint in it, so one failed read is reported and the
    rest of the census is still one snapshot."""
    schema = await live_schema(conn)
    result: Dict[str, Any] = {
        "schema": schema, "unknown": unknown(schema, REGISTRY),
        "missing": [t for t in REQUIRED_TABLES if t not in schema],
        "live": [], "buyer": [], "held": [], "stale": [], "unreadable": [], "held_rows": {}, "held_digest": {},
        "moves": [],
        "not_covered": [], "other_databases": [],
    }

    async def read(what: str, sql: str, *args: Any) -> List[Any]:
        try:
            async with conn.transaction():
                return list(await conn.fetch(sql, *args))
        except Exception as exc:  # noqa: BLE001 — not counted is not clean: named, and a STOP
            result["unreadable"].append(what + " (" + type(exc).__name__ + ")")
            return []

    result["unreadable"] += ["column " + c + ": a rule of this program reads it, and this database does not have it"
                             for c in missing_columns(schema)]
    # First: which rows are held. Every count below is of the rows that are, or of those that are not.
    held = result["held_rows"] = await held_rows(schema, read)
    result["held_digest"] = await held_digests(schema, held, read)
    for work in WORK:
        if work.table in schema:
            result["live"] += [(work.label, r["state"], r["n"])
                               for r in await read(work.table, work_census(work, schema, held_sql(held, work.table)))]
    for table, rows in held.items():
        for why in sorted(set(rows.values())):
            state = ROW_HOLDS[table].state if table in ROW_HOLDS else next(
                (c for c in ("status", "state") if c in schema[table]), "'part'")
            found = await read(table, "SELECT " + state + " AS state, count(*) AS n FROM public." + _ident(table)
                               + " WHERE " + rows_sql([r for r, w in rows.items() if w == why]) + " GROUP BY 1 ORDER BY 1")
            result["held"] += [(table + " rows in state " + _word(r["state"]), r["n"], "row", why) for r in found]
    try:
        plans = make_plans(schema, held)
    except NoPlan as exc:  # our own text: a table and column name, never a value
        plans = []
        result["unreadable"].append("no plan: " + str(exc))
    result["moves"] = [(r["kind"], r["table_name"], r["name"])
                       for r in await read("pg_trigger", _MOVES, written_tables(schema, plans))]
    for plan in plans:
        answers: Dict[int, int] = {}
        for sql, which in count_sql(plan):
            rows = await read(plan.table, sql)
            answers.update({i: rows[0]["n" + str(i)] for i in which} if rows else {})
        for i, count in enumerate(plan.counts):
            n = answers.get(i, 0)
            if not n:
                continue
            name = plan.table + "." + count.column
            if count.held:
                result["held"].append((name, n, KINDS[count.kind], count.held))
            else:
                result["buyer"].append((name, n, KINDS[count.kind]))
    marked = {table for table, marks in REGISTRY.items() if any(marks.values())}
    for r in await read("pg_stats", _STATISTICS, sorted(marked)):
        # Every value the statistics quote must still be in the table. Where staff and buyers share a column, or a
        # row is held, some may; one that no row has any more is what a scrub left behind.
        what = "statistics of " + r["table_name"]
        sql = stale_statistics_sql(r, schema, REGISTRY)
        if sql is not None and [x for x in await read(what, sql) if x["stale"]]:
            result["stale"].append(r["table_name"])
    result["stale"] = sorted(set(result["stale"]))
    for r in await read("pg_database", _LIVE_DATABASES):
        said = "database " + _name(r["name"]) + " " + (
            "size unknown" if r["bytes"] is None else str(r["bytes"]) + " bytes")
        if r["name"] not in KNOWN_DATABASES:
            result["not_covered"].append(said)
        elif r["name"] != EXPECTED_DB:
            result["other_databases"].append(said)
    for r in await read("pg_largeobject_metadata", _LIVE_LARGE_OBJECTS):
        if r["n"]:
            result["not_covered"].append("large objects " + str(r["n"]))
    return result


async def snapshot_census(conn: Any) -> Dict[str, Any]:
    """The census in ONE read-only snapshot: no row can slip past between two counts."""
    tx = conn.transaction(isolation="repeatable_read", readonly=True)
    await tx.start()
    try:
        return await census(conn)
    finally:
        await tx.rollback()


#: The parts of a census that mean STOP. ANY of them: a clean verdict needs every one empty.
_STOPPERS = ("unknown", "missing", "live", "buyer", "held", "stale", "unreadable",
             "not_covered")
#: The parts that mean `scrub --apply` writes nothing.
_BLOCKERS = ("unknown", "missing", "unreadable")


def is_clear(result: Mapping[str, Any]) -> bool:
    return not any(result[key] for key in _STOPPERS)


def scrubbable(result: Mapping[str, Any]) -> bool:
    """There is something a scrub may change."""
    return any(result[key] for key in ("live", "buyer", "stale"))


def _print_census(result: Mapping[str, Any], out: Callable[[str], None]) -> bool:
    for name in result["unknown"]:
        kind, _, what = name.partition(" ")
        out(f"UNKNOWN {kind} {_name(what)}: not in the registry; classify it before anything is called clean")
    for table in result["missing"]:
        out(f"MISSING table {table}")
    for label, state, n in result["live"]:
        out(f"{label} {_word(state)} {n}")
    for name, n, kind in result["buyer"]:
        out(f"buyer data {name} {n} {kind}")
    for name, n, kind, reason in result["held"]:
        out(f"HELD {name} {n} {kind}: must not change ({reason})")
    for name in result["stale"]:
        out(f"STALE statistics of {_name(name)}: the planner still quotes a value that no row has any more")
    for what in result["unreadable"]:
        out(f"UNREADABLE {what}")
    for kind, table, name in result["moves"]:
        out(f"REFUSES {kind} {_name(table)}.{_name(name)}: it runs on a table a scrub writes and could move a held "
            "row; scrub --apply writes nothing while it is there")
    for what in result["not_covered"]:
        out(f"NOT COVERED {what}: this program cannot read it")
    for what in result["other_databases"]:
        out(f"other {what}: known by name, not read")
    leftover = sum(1 for what in result["not_covered"] if what.startswith("database "))
    out(f"databases left over on this server: {leftover}")
    out(f"tables {len(result['schema'])} in the database, {len(REGISTRY)} in the registry")
    stop = not is_clear(result)
    if not stop:
        out("CLEAR: no row of the kinds this program counts as live, no value in a marked column, "
            "every table and column recognised")
    elif result["live"]:
        out("STOP: live rows present")
    else:
        out("STOP: not clean, see the lines above")
    return stop


# --- the scrub ------------------------------------------------------------------------------------


class Refused(Exception):
    """The scrub stopped itself before COMMIT. The message is fixed text and names."""


class Progress:
    """What can be said about the write if the program dies right now."""

    NOTHING = "nothing was written"
    UNKNOWN = "UNKNOWN whether it committed: run census"
    COMMITTED = "the scrub COMMITTED, what came after it did not finish: run census"

    def __init__(self) -> None:
        self.step = "start"
        self.written = self.NOTHING


def _commit_was_refused(exc: BaseException) -> bool:
    """The server answered COMMIT with an integrity or rollback error, so it rolled back. Anything else, a lost
    connection, a timeout or a stopped run, leaves the result unknown. 40003 means unknown by definition."""
    code = str(getattr(exc, "sqlstate", "") or "")
    return code[:2] in ("23", "40", "P0") and code != "40003"


def lock_statements(schema: Mapping[str, Mapping[str, Any]], plans: Sequence[Plan]) -> List[str]:
    """Nobody else writes a table this writes or a hold reads, and nobody changes the shape of any table, until
    COMMIT: the held rows are found once, under these locks, and named by their place in the table."""
    written = ({p.table for p in plans if p.update is not None} | {w.table for w in WORK} | set(RAIL_TABLES)
               | set(held_tables(schema)) | {"reap_checkout_dispatch_events"})
    names = sorted(t for t in schema if t in REGISTRY and in_public(t))

    def lock(tables: List[str], mode: str) -> List[str]:
        return ["LOCK TABLE " + ", ".join("ONLY public." + _ident(t) for t in tables) + " IN " + mode + " MODE"
                ] if tables else []

    return (lock([t for t in names if t in written], "SHARE ROW EXCLUSIVE")
            + lock([t for t in names if t not in written], "ACCESS SHARE"))


async def scrub(conn: Any, out: Callable[[str], None], progress: Progress) -> List[str]:
    """Every UPDATE in ONE transaction: either all of it is written or none is. No DELETE, no TRUNCATE.

    The catalog is read inside the transaction, under the locks, before the first write and again before
    COMMIT. Returns the tables that may hold old statistics."""
    progress.step = "opening the transaction"
    tx = conn.transaction()
    await tx.start()
    try:
        progress.step = "locking"
        schema = await live_schema(conn)
        for statement in lock_statements(schema, make_plans(schema)):
            await conn.execute(statement)
        # Read again under the locks: whatever appeared or changed before they were held is in this one, and an
        # unknown table or column in it is a refusal.
        progress.step = "the census under the locks"
        before = await census(conn)
        if any(before[key] for key in _BLOCKERS) or before["moves"]:
            _print_census(before, out)
            raise Refused("unknown, missing or unreadable tables, triggers and rules must be settled first")
        schema, held = before["schema"], before["held_rows"]
        plans = make_plans(schema, held)
        counts: Dict[str, int] = {}
        # The Shop Pay guard lets this transaction, and only one that says so, clear the store checkout of an ended
        # purchase a complete was sent for (db.shop_pay_rail_ledger.SCRUB_CLEARS_CHECKOUTS_SETTING). Only where the
        # table is: a database without it is not told about it.
        if "shop_pay_purchases" in schema:
            await conn.execute(_SHOP_PAY_SCRUB_SETTING)

        async def run(what: str, table: str, sql: str) -> None:
            if table in schema:
                progress.step = "table " + table
                counts[what] = _rowcount(await conn.execute(sql))

        for what, table, sql, ends in RAIL_STATEMENTS:
            # A row that is held is not ended.
            if ends:
                rows = held_sql(held, table)
                await run(what, table, sql + (" AND NOT (" + rows + ")" if rows else ""))
        for plan in plans:
            if plan.update is not None:
                await run("table " + plan.table, plan.table, plan.update)
        # LAST: a held rail row's contact is cleared all the same, and an UPDATE moves a row, so no statement after
        # this one could find a held row by its place any more.
        for what, table, sql, ends in RAIL_STATEMENTS:
            if not ends:
                await run(what, table, sql)
        # Every held row must still be what the census under the locks found, where it found it: a write this
        # program cannot see (a trigger, a rule, a cascade) is refused, not committed.
        progress.step = "the check of the held rows"

        async def again(_what: str, sql: str, *args: Any) -> List[Any]:
            return list(await conn.fetch(sql, *args))

        now = await held_digests(schema, held, again, before["held_digest"])
        changed = sorted(t for t in set(now) | set(before["held_digest"])
                         if now.get(t) != before["held_digest"].get(t))
        if changed:
            raise Refused("a held row moved or changed during the scrub: " + ", ".join(_name(t) for t in changed))
        progress.step = "the last schema check"
        if await live_schema(conn) != schema:
            raise Refused("the schema changed during the scrub")
    except BaseException:
        try:
            await tx.rollback()
        except Exception:  # noqa: BLE001 — the connection is gone, and the server rolls back by itself
            pass
        raise
    progress.step, progress.written = "COMMIT", Progress.UNKNOWN
    try:
        await tx.commit()
    except BaseException as exc:
        if _commit_was_refused(exc):
            progress.written = Progress.NOTHING
        raise
    progress.written = Progress.COMMITTED
    out(f"scrubbed purchases {counts.get('purchases', 0)} enrollments {counts.get('enrollments', 0)}")
    for what, n in counts.items():
        if what not in ("purchases", "enrollments") and n:
            out(f"scrubbed {what} {n}")
    # Held tables too: their statistics can quote a value that left them another way.
    return sorted({plan.table for plan in plans} | (set(RAIL_TABLES) & set(schema)))


async def main(
    argv: Sequence[str],
    env: Optional[Mapping[str, str]] = None,
    *,
    connect: Optional[Callable[..., Awaitable[Any]]] = None,
    expected_db: str = EXPECTED_DB,
    project_id: Callable[[], Awaitable[str]] = read_project_id,
    out: Callable[[str], None] = print,
) -> int:
    """`expected_db` / `project_id` exist for tests only; nothing on the command line or in the environment reaches
    them. The host comes from the job env (EXPECTED_DB_PRIVATE_HOST). Every error ends here, in one fixed line."""
    progress = Progress()
    try:
        return await _main(argv, os.environ if env is None else env, connect, expected_db, project_id, out, progress)
    except Refused as exc:
        out(f"ABORT: {exc}; nothing was written")
        return EXIT_STOP
    except BaseException as exc:  # noqa: BLE001 — a traceback could quote a row, a key or the URL
        out(f"ABORT: {progress.step} failed ({type(exc).__name__}); {progress.written}")
        return EXIT_ABORT


async def _main(argv, env, connect, expected_db, project_id, out, progress) -> int:  # type: ignore[no-untyped-def]
    args = list(argv)
    if args[:1] not in (["census"], ["scrub"]) or len(args) > 2 or (
        len(args) == 2 and args != ["scrub", "--apply"]
    ):
        out("usage: census | scrub [--apply]")
        return EXIT_ABORT
    apply = args == ["scrub", "--apply"]

    progress.step = "reading DATABASE_URL"
    url = env.get("DATABASE_URL") or ""
    if not url:
        out("ABORT: DATABASE_URL is not set")
        return EXIT_ABORT
    target, problems = read_target(url, env, expected_db=expected_db)
    if target is None:
        for problem in problems:
            out(f"ABORT: {problem}")
        out("ABORT: this is not staging's database; nothing was read or written")
        return EXIT_ABORT
    # Before anything is connected to: an error here, or no answer, is an abort like any other.
    progress.step = "asking the metadata server which project this is"
    if await project_id() != STAGING_PROJECT:
        out("ABORT: this job does not run in the staging project")
        out("ABORT: nothing was read or written")
        return EXIT_ABORT
    out(f"project {STAGING_PROJECT} db host = {EXPECTED_HOST_ENV} db name {expected_db}")

    progress.step = "connecting"
    if connect is None:
        import asyncpg

        connect = asyncpg.connect
    # By name, never the URL: nothing in it can steer this connection anywhere but the host checked above.
    conn = await connect(
        host=target.host, port=target.port, user=target.user, password=target.password, database=expected_db,
        ssl=target.ssl, timeout=CONNECT_TIMEOUT_SECONDS, command_timeout=COMMAND_TIMEOUT_SECONDS,
        server_settings=dict(SESSION))
    try:
        progress.step = "the server check"
        problems = await server_problems(conn, expected_db=expected_db)
        if problems:
            for problem in problems:
                out(f"ABORT: {problem}")
            out("ABORT: this is not staging's database; nothing was read or written")
            return EXIT_ABORT

        progress.step = "the session settings"
        if not apply:
            # Read-only for the whole session: census and dry run cannot write by construction.
            await conn.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY")
        # A row security policy must fail a count, not shrink it.
        await conn.execute("SET row_security = off")
        progress.step = "the census"
        before = await snapshot_census(conn)
        stop = _print_census(before, out)
        if not apply:
            if args[0] == "scrub" and scrubbable(before):
                out("dry run: re-run with `scrub --apply` to end the live rows and clear the buyer data above; "
                    "HELD, UNKNOWN, UNREADABLE and NOT COVERED lines stay")
            return EXIT_STOP if stop else EXIT_OK
        if any(before[key] for key in _BLOCKERS):
            raise Refused("unknown, missing or unreadable tables must be settled first")
        if before["moves"] and scrubbable(before):
            raise Refused("a trigger or rule on a table it writes must be gone first")
        if not scrubbable(before):
            out("nothing to scrub")
            return EXIT_STOP if stop else EXIT_OK
        tables = await scrub(conn, out, progress)
        for table in tables or []:
            # The old values are also in the planner's statistics until this runs.
            progress.step = "ANALYZE of " + table
            await conn.execute("ANALYZE public." + _ident(table))
        progress.step = "the census after the scrub"
        return EXIT_STOP if _print_census(await snapshot_census(conn), out) else EXIT_OK
    finally:
        try:
            await conn.close(timeout=10)
        except Exception:  # noqa: BLE001 — the verdict is already decided
            pass


# --- THE REGISTRY -----------------------------------------------------------------------------
#
# HOW TO ADD A TABLE OR COLUMN (one line, this file, this block, kept sorted by table):
#
#   new table      my_table: id merchant_id status created_at
#   new column     add its name to the end of its table's line
#
# That is all, unless the column can hold a buyer's data. Then put a mark after its name:
#
#   col=c   contact (email, phone, name, address, IP, user agent)          cleared
#   col=k   card display data, or a card or payment method reference       cleared
#   col=l   a page, checkout, order status, code or file link              cleared
#   col=f   a hash of a request, or a reference made from the buyer's own  cleared
#   col=t   a password hash, token or other secret of the buyer's          cleared
#   col=p   something personal about the buyer (health, preferences)       cleared
#   col=x   JSON or free text that can hold any of the above               cleared
#   col!f   HELD: counted, named, never written, and neither is the rest of its table (PARTIAL_HOLD excepted).
#           Give the table a reason in HOLD_REASONS.
#
# Cleared means NULL, or '{}' / '' where the column is NOT NULL, or scrubbed:<hash of the primary key> where it is also
# UNIQUE (read from the live catalog, not from here). When NULL would break a CHECK, one letter more says what
# is written instead: `s` the word scrubbed, `h` 64 zeros, `a` an empty JSON array. A marked column is also
# pinned in tests/test_reap_staging_preflight_registry.py (MARKS).
#
# Unmarked means: looked at, and it cannot hold those. Merchants, employees, partners and agent developers are
# not buyers; where they share a table with buyers, SCOPE says which rows are whose.
#
# A payment, refund, capture or deposit whose end is not recorded: a rule in ROW_HOLDS. A column that names another
# table's row (an order_id names an order by itself): a Link in _LINKS, so that what is held is held with it.
#
# THE GATEWAY'S TABLES ARE NOT BUILT IN THIS REPO'S CI. A new gateway table or column fails no test here: whoever adds
# it to the gateway adds its line here too, in the same week, or the first census after a restore names it UNKNOWN
# and refuses to scrub anything until it is.
_REGISTRY_TEXT = """
_scrub_bak_runs_20260716: run_id merchant_id requested_at completed_at status product_keys verdict_labels visibility_score_avg attribution_score_avg category_visibility_score_avg audited_via_pivota_canonical report_jsonb error_message stage stage_updated_at partial_result_jsonb error_jsonb cost_summary_jsonb idempotency_key cancelled_at requested_by_user_id subject_type claimed_by_worker claimed_until content_keys content_key_basis
_scrub_bak_tasks_20260716: task_id merchant_id parent_audit_run_id source_executor_run_id lever severity title body status assigned_to_agent assigned_to_human evidence_jsonb created_at updated_at completed_at dismissed_reason superseded_by_task_id parent_task_id
a2a_rail_buyer_refs: member_id agent_id agent_user_ref_hash=f created_at
a2a_rail_contact_purge_heartbeat: id ran_at
a2a_rail_held_order_finish_audit: purchase_id from_state from_code from_state_entered_at from_pending_write resolved_state resolution_code attests_right_item attests_paid attests_refunded_in_full operator_ref evidence_source evidence_reference!f evidence_file_sha256 evidence_observed_at store_domain store_order_number order_total_minor approved_total_minor currency lookup_outcome provider_origin evidence_sha256 recorded_at
a2a_rail_held_wait_close_audit: purchase_id from_state from_code from_state_entered_at from_pending_write from_pending_write_at resolved_state resolution_code provider_status operator_ref evidence_source evidence_reference!f evidence_file_sha256 evidence_observed_at provider_reference_kind attests_no_authorization attests_no_charge attests_no_merchant_order provider_origin evidence_sha256 recorded_at
a2a_rail_manual_resolution_audit: purchase_id from_state from_code from_state_entered_at resolved_state resolution_code provider_status operator_ref evidence_source evidence_reference!f evidence_file_sha256 evidence_observed_at provider_reference_kind provider_reference!f attests_no_authorization attests_no_merchant_order lookup_ran lookup_agreed provider_origin evidence_sha256 recorded_at
a2a_rail_purchases: id member_id agent_id agent_user_ref_hash=f state merchant_domain checkout_url=l product_key product_name variant_title quantity currency our_price_minor consent_version consented_at hosted_terms_version stated_payment_method payment_method_id=k payment_token_id=k quote_id order_id quoted_total_minor final_total_minor shipping_minor tax_minor buyer_action_kind buyer_action_url=l buyer_action_expires_at merchant_order_id merchant_order_status_url=l refusal_reason last_error_code pending_write pending_write_at attempts next_poll_at claimed_by claimed_at buyer_email=c shipping_address=c contact_purged_at created_at updated_at state_entered_at terminal_at checkout_task_id ceiling_source checkout_lookups card_network=k card_last4=k card_method_id=k card_options=k card_confirmed_at card_new_requested_at payment_mode agenpaz_seller_id
a2a_rail_worker_heartbeat: id ticked_at
a2a_shopify_link_evidence: purchase_id product_key store_id merchant_id merchant_domain shop_domain click_id product_id handle variant_id quantity unit_minor available vendor observed_at store_discount_minor us_url_proof
a9_4_backfill_checkpoint: phase ref_id observed_id previous_value status updated_at
a9_4_barekey_restore_snapshot: seed_id current_apk restore_apk applied_at captured_at
acp_checkout_sessions: id merchant_id agent_id platform status buyer=c items=xa fulfillment_address=c quote=x metadata=x currency total_cents order_id completion=x idempotency_key capture_attempt psp_idempotency_key created_at updated_at completed_at expires_at
acp_delegate_allowances: token_id checkout_session_id merchant_id max_amount currency reason=x expires_at used used_at used_by_session created_at
action_plan_items: action_id audit_run_id merchant_id product_key parent_finding_id severity lever title body owner kpi_to_track expected_outcome phase depends_on materialized_task_id idempotency_key created_at
affiliate_program_events: id program_id actor action before_state after_state reason created_at
affiliate_programs: id network advertiser_id merchant_name merchant_domains status software_publishers_allowed revenue_share_allowed publisher_id_links_live commission_rate_bp rate_note return_window_days applied_at decided_at live_at notes created_by updated_by created_at updated_at
after_sales_cases: id case_id order_id merchant_id agent_id agent_user_ref=f buyer_ref=f case_type resolution=x reason_code reason_text=x requested_refund_amount currency_order currency_charge line_items_json=xa amount_breakdown_json status label_url=l audit_log=x idempotency_key created_at updated_at
agenpaz_order_outcomes: purchase_id agent_id outcome outcome_code ordered_at ended_at store_host shop_domain seller_id platform product_key product_id product_path variant_id item_ref product_title variant_title brand market_country currency unit_minor quantity paid_total_minor read_at skip_reason written_at
agenpaz_shipment_bindings: purchase_id!f rail_purchase_id!f authority store_host source_kind external_digest!f units placed_at manifest!x last_seq processed_seq highest_seq revision last_checked_at revoked_at
agenpaz_shipment_events: purchase_id!f seq event_digest!f observed_at packages!x correction backfill subscribed
agenpaz_tracking_outbox: purchase_id!f revision event_id created_at
agenpaz_store_verdicts: store_host market_country verdict source reason product_ref checked_at
agent_alerts: id alert_id agent_id alert_type severity message metadata resolved resolved_at resolved_by created_at
agent_api_keys: id agent_id key_id key_hash key_prefix scopes ip_whitelist is_active created_at expires_at last_used_at last_rotated_at created_by
agent_purchase_access: agent_id environment status checked_at approved_by approved_at suspended_by suspended_at suspend_reason caps_lifted_at notified_event_id created_at updated_at
agent_purchase_access_checks: agent_id environment check_name passed reason checked_at
agent_purchase_access_events: event_id agent_id environment event actor reason detail at
agent_terms_acceptances: acceptance_id agent_id identity_id terms_version text_sha256 accepted_at business_legal_name
agent_beneficiaries: id agent_id method currency account_holder_name iban swift_bic bank_name bank_country account_number routing_number account_number_last4 iban_preview allow_share_with_merchants verify_status verified_at metadata created_at updated_at
agent_card_auth_decisions: event_id card_id issuer_card_ref=k decision reason reason_code amount_minor currency channel merchant_name merchant_city merchant_country mcc merchant_verified latency_ms created_at
agent_card_merchant_descriptors: id merchant_domain name_norm country city_norm source seen_count first_seen_at last_seen_at
agent_center.agent_center_checkout_verification_diagnoses: id merchant_id store_id scan_target_id issue_id fixture_id production_validation_run_id product_entity_id agent_type provider status idempotency_key workflow_type event_type billing_mode billing_status quantity environment preset cleanup_status readiness_level payload created_at updated_at deleted_at completed_at expires_at
agent_center.agent_center_demo_fixtures: id merchant_id store_id scan_target_id issue_id fixture_id production_validation_run_id product_entity_id agent_type provider status idempotency_key workflow_type event_type billing_mode billing_status quantity environment preset cleanup_status readiness_level payload created_at updated_at deleted_at completed_at expires_at
agent_center.agent_center_gmv_assurance_snapshots: id merchant_id store_id scan_target_id issue_id fixture_id production_validation_run_id product_entity_id agent_type provider status idempotency_key workflow_type event_type billing_mode billing_status quantity environment preset cleanup_status readiness_level payload created_at updated_at deleted_at completed_at expires_at
agent_center.agent_center_issue_resolution_plans: id merchant_id store_id scan_target_id issue_id fixture_id production_validation_run_id product_entity_id agent_type provider status idempotency_key workflow_type event_type billing_mode billing_status quantity environment preset cleanup_status readiness_level payload created_at updated_at deleted_at completed_at expires_at
agent_center.agent_center_issues: id merchant_id store_id scan_target_id issue_id fixture_id production_validation_run_id product_entity_id agent_type provider status idempotency_key workflow_type event_type billing_mode billing_status quantity environment preset cleanup_status readiness_level payload created_at updated_at deleted_at completed_at expires_at
agent_center.agent_center_merchant_stores: id merchant_id store_id scan_target_id issue_id fixture_id production_validation_run_id product_entity_id agent_type provider status idempotency_key workflow_type event_type billing_mode billing_status quantity environment preset cleanup_status readiness_level payload created_at updated_at deleted_at completed_at expires_at
agent_center.agent_center_offer_execution_diagnoses: id merchant_id store_id scan_target_id issue_id fixture_id production_validation_run_id product_entity_id agent_type provider status idempotency_key workflow_type event_type billing_mode billing_status quantity environment preset cleanup_status readiness_level payload created_at updated_at deleted_at completed_at expires_at
agent_center.agent_center_product_understanding_diagnoses: id merchant_id store_id scan_target_id issue_id fixture_id production_validation_run_id product_entity_id agent_type provider status idempotency_key workflow_type event_type billing_mode billing_status quantity environment preset cleanup_status readiness_level payload created_at updated_at deleted_at completed_at expires_at
agent_center.agent_center_production_validation_runs: id merchant_id store_id scan_target_id issue_id fixture_id production_validation_run_id product_entity_id agent_type provider status idempotency_key workflow_type event_type billing_mode billing_status quantity environment preset cleanup_status readiness_level payload created_at updated_at deleted_at completed_at expires_at
agent_center.agent_center_scan_targets: id merchant_id store_id scan_target_id issue_id fixture_id production_validation_run_id product_entity_id agent_type provider status idempotency_key workflow_type event_type billing_mode billing_status quantity environment preset cleanup_status readiness_level payload created_at updated_at deleted_at completed_at expires_at
agent_center.agent_center_usage_events: id merchant_id store_id scan_target_id issue_id fixture_id production_validation_run_id product_entity_id agent_type provider status idempotency_key workflow_type event_type billing_mode billing_status quantity environment preset cleanup_status readiness_level payload created_at updated_at deleted_at completed_at expires_at
agent_center_demo_fixtures: id fixture_id preset environment cleanup_status status payload ttl_minutes expires_at created_at updated_at
agent_center_issue_resolution_plans: id issue_id merchant_id store_id scan_target_id blocker_type source_agent status owner_type payload created_at updated_at deleted_at
agent_center_issues: id merchant_id store_id scan_target_id issue_type severity status product_entity_id payload created_at updated_at deleted_at
agent_center_merchant_stores: id merchant_id store_id status payload created_at updated_at deleted_at
agent_center_production_validation_runs: id status environment merchant_id store_id scan_target_id product_entity_id payload created_at updated_at completed_at deleted_at
agent_center_scan_targets: id merchant_id store_id scan_mode status payload started_at finished_at created_at updated_at deleted_at
agent_center_usage_events: id idempotency_key merchant_id store_id scan_target_id issue_id agent_type workflow_type event_type provider scan_mode billing_mode billing_status quantity payload created_at
agent_consents: consent_id agent_id user_id scope status nonce_counter spending_limit spent_amount created_at expires_at revoked_at metadata=x
agent_decision_candidates: candidate_id decision_id content_key catalog_offer_id rank_position eligibility_flags created_at
agent_decision_events: decision_id merchant_id brand_id surface channel agent_context=x attribution_model attribution_window_seconds created_at protocol
agent_decision_funnel_links: link_id decision_id funnel_event_id exposure_id checkout_decision_id content_key catalog_offer_id commerce_attribution_edge_id merchant_id attribution_model attribution_window_seconds created_at protocol
agent_exposure_events: exposure_id decision_id content_key catalog_offer_id exposure_position slot created_at
agent_identity_issuers: id agent_id issuer jwks_uri audience algs authorized_party required_scopes status last_jwks_ok_at created_at updated_at
agent_integration_logs: action_type agent_id created_at error_message=x execution_time_ms id request_data=x response_data=x status target_entity
agent_issued_cards: card_id agent_id recommendation_id merchant_domain checkout_id quote_total_minor amount_cap_minor currency quote_snapshot=x issuer issuer_card_ref=k reveal_handle=l status single_use expires_at failure_reason created_at updated_at last_auth_at auth_count settled_amount_minor
agent_merchants: agent_id merchant_id connected_at permissions
agent_metrics: id agent_id timestamp avg_response_time_ms success_rate error_rate queries_per_min total_queries_count period_minutes last_seen_at collected_at
agent_oauth_clients: id issuer client_id agent_id registered_by note created_at disabled_at
agent_observed_url_offers: brand canonical_url currency gtin14 in_stock market_country observed_at platform product_title product_url sku store_host unit_minor updated_at variant_id variant_title
agent_payout_history: action agent_id created_at id ip_address new_value old_value payout_method performed_by user_agent
agent_payout_links: payout_id revenue_id amount
agent_payout_settings: agent_id auto_payout_enabled backup_payout_method business_legal_name business_registration_number business_type check_mailing_address check_recipient_name created_at crypto_network crypto_preferred_stablecoin crypto_verified crypto_wallet_address currency_conversion_accepted hold_payouts id intl_account_currency intl_bank_account_holder_name intl_bank_address intl_bank_country intl_bank_name intl_bank_verified intl_iban intl_intermediary_bank_info intl_swift_bic kyc_documents kyc_status last_payout_date minimum_payout_amount payout_frequency paypal_email paypal_verified paypal_verified_at preferred_currency primary_payout_method rejection_reason stripe_account_id stripe_capabilities stripe_connected_at stripe_country stripe_onboarding_complete stripe_payouts_enabled tax_country tax_id_number_encrypted tax_id_type total_paid_out total_payouts_count updated_at us_bank_account_holder_name us_bank_account_number_encrypted us_bank_account_type us_bank_name us_bank_routing_number_encrypted us_bank_verification_method us_bank_verified verification_notes verification_status verified_at verified_by w8_form_url w8_submitted_at w9_form_url w9_submitted_at wire_account_number_encrypted wire_bank_address wire_bank_name wire_beneficiary_address wire_beneficiary_name wire_iban wire_reference_required wire_routing_number wire_swift_code
agent_payouts: id merchant_id agent_id amount currency status payout_reference file_url method provider external_id period_start period_end metadata uploaded_at confirmed_at created_at updated_at payee_type payee_id comp_config_version snapshot_id billing_run_id subsidy_cap_remaining_cents clawback_amount_cents
agent_pdp_view: content_key pivota_signature_id product_group_id brand title description bullet_points usage_scenarios image_url image_urls currency price_min price_max offer_count offers variants variants_count gtin13 category_path taxonomy_tags breadcrumb pdp_lifecycle_stage sync_status primary_merchant_id material material_source material_confidence care care_source care_confidence size_guide size_guide_source size_guide_confidence evidence_profile required_disclaimers rating_value rating_count market_prices market_prices_refreshed_at refreshed_at refreshed_by_proposal_id refresh_source seller_count
agent_pdp_view_unbuildable_reap_audit: audit_id content_key pivota_signature_id reason run_id refresh_source funnel_link_count funnel_link_ids row_snapshot deleted_at restored_at attempts next_attempt_at
agent_performance_stats: id agent_id period_start period_end total_requests success_count fail_count success_rate avg_latency_ms total_gmv total_orders updated_at
agent_policies: agent_id max_requests_per_minute max_error_rate status created_at updated_at
agent_product_events: id created_at agent_id session_id=f event_type endpoint query=x merchant_id platform platform_product_id ranking_score position quality_content_score quality_model_readiness
agent_product_metrics_daily: id date merchant_id platform platform_product_id impressions clicks purchases ctr cvr last_event_at created_at updated_at
agent_protocols: id agent_id protocol_name version status last_verified_at created_at updated_at last_tested_at protocol_config test_result
agent_product_basket_proofs: basket_id!f created_at kind limit_minor presence_ref!f store_no
agent_product_basket_stores: asked_minor basket_id!f idempotency_key!f limit_approved_at limit_minor limit_presence_ref!f merchant_domain purchase_id!f reason state store_no updated_at version
agent_product_baskets: agent_id agent_user_ref_hash!f approval_expires_at approved_at basket_id!f client_reference!x consent_version created_at data!x display_hash!f expires_at gateway_user_ref!f line_set_digest!f phase store_count total_limit_minor updated_at version
agent_product_selections: agent_id agent_user_ref_hash!f approved_at approved_unit_minor approved_variant_id client_reference!x created_at data!x display_hash!f expires_at gateway_user_ref!f idempotency_key!f merchant_domain offer_expires_at phase product_url!l purchase_id!f selection_id!f suggested_variant_id updated_at version
agent_purchase_consents: id purchase_id rail rail_purchase_id!f agent_id step approval_epoch terms_version privacy_version terms_url privacy_url evidence rail_buyer_ref!f offer_issued_at accepted_at
agent_purchase_events: event_id purchase_id agent_id rail rail_state unified_state event_type payload=x status attempts claimed_by claimed_at delivery_id delivery_status skip_reason created_at handed_over_at checked_at
agent_purchases: id rail executor rail_purchase_id agent_id agent_user_ref_hash=f routing_plan=x created_at
agent_ranking_log: id created_at agent_id endpoint query=x merchant_id platform platform_product_id ranking_score relevance_score quality_content_score quality_model_readiness quality_conversion_potential features=x
agent_revenue_expectations: agent_type auto_accept_offers expected_commission_rate last_updated_by min_acceptable_rate notes active_period_end active_period_start agent_id created_at created_by currency id is_active max_transaction_amount merchant_id metadata min_transaction_amount split_ratio updated_at
agent_revenue_logs: id tx_id routing_log_id agent_id merchant_id psp_used transaction_amount agent_earned_amount split_ratio_applied currency settlement_status settlement_batch_id settled_at metadata created_at matching_log_id
agent_revenue_policies: id agent_id merchant_id split_ratio currency min_transaction_amount max_transaction_amount active_period_start active_period_end is_active created_by metadata created_at updated_at
agent_settlements: agent_id calculation_details commission_rate_applied created_at id merchant_id notes payout_date payout_fee payout_method payout_net_amount payout_reference payout_transaction_id settlement_amount settlement_id settlement_period_end settlement_period_start status total_revenue total_transactions updated_at
agent_share_ledger: id billing_run_item_id rollup_id agent_id merchant_id currency entry_kind amount_minor billed_minor share_bp rate_id target_minor basis partner_settled_minor merchant_billed_minor partner_cut_minor created_at
agent_share_rates: id agent_id share_bp effective_from effective_to created_by note created_at
agent_usage_logs: id agent_id caller_id source_channel source_family query_source protocol_name commerce_surface llm_provider llm_model endpoint method merchant_id request_id ip_address=c user_agent=c status_code response_time_ms error_message=x order_id order_amount timestamp
agent_wallets: wallet_id agent_id network address custodian custodian_account_id status verified_at created_at updated_at metadata
agent_webhook_configs: id agent_id enabled destination_url subscribed_events signing_secret pending_signing_secret pending_secret_activates_at secret_revealed_at last_test_at last_test_status migration_source created_at updated_at
agent_webhook_deliveries: id delivery_id agent_id event_id event_type status http_status attempt_count latency_ms created_at delivered_at next_retry_at request_id destination_url payload=x request_headers=x response_body=x last_error=x
agent_webhook_managed_inbox_events: id delivery_id agent_id event_id event_type signature_valid received_at source_ip=c user_agent=c request_headers=x payload=x raw_body=x
agents: id agent_id agent_name agent_type description api_key api_key_hash is_active allowed_merchants rate_limit daily_quota total_requests total_orders total_gmv success_rate owner_email webhook_url metadata created_at updated_at last_used_at routing_override_enabled public_key x402_enabled did buyer_display_name revenue_sharing_enabled email
aggregated_outcomes: subject_type subject_key window_key transacted_count paid_count refunded_count refund_rate gmv_cents aov_cents currency sample_size min_sample_met computed_at
amazon_feeds: id merchant_id feed_type feed_id feed_document_id submission_data=x submission_result=x status processing_status related_orders=x submitted_at started_processing_at completed_at created_at updated_at
ap2_transactions: id routing_log_id transaction_id order_id agent_id merchant_id status ap2_request=x ap2_response=x psp_used amount currency created_at updated_at
ap2_trusted_issuers: id agent_id issuer_did status created_at revoked_at metadata
api_call_events: id event_type merchant_id user_type endpoint request_params=x response_status cache_hit response_time_ms product_ids order_id created_at
api_keys: id agent_id name key_hash key_prefix status created_at last_used usage_count
audit_basis: basis_id audit_run_id merchant_id methodology_version providers_and_models prompt_set_id selected_set_id tier_mix official_domains primary_destination_version market language currency created_at
audit_logs: log_id user_id user_email=c action resource ip_address=c status created_at
audit_share_tokens: token run_id merchant_id created_at expires_at revoked_at
aurora_account_experiment_logs: id user_id event_type event_data=x event_ts request_id trace_id created_at
aurora_account_profiles: user_id skin_type=p sensitivity=p barrier_status=p goals=p region=p budget_tier=p current_routine=x contraindications=x lang_pref created_at updated_at deleted_at last_analysis=x last_analysis_at last_analysis_lang itinerary=x travel_plan=x travel_plans=x safety_prompt_state=x chat_context=x age_band=p pregnancy_status=p pregnancy_due_date=p lactation_status=p high_risk_medications=x active_routine_id
aurora_account_skin_logs: id user_id log_date redness acne hydration notes=x target_product=p sensation=p created_at updated_at routine_id
aurora_activity_details: activity_id detail_kind detail_json=x created_at
aurora_activity_events: id activity_id aurora_uid user_id event_type payload=x deeplink=l source occurred_at_ms created_at
aurora_auth_challenges: challenge_id email=c code_hash=t expires_at attempts created_at consumed_at
aurora_auth_sessions: token_hash user_id expires_at created_at last_seen_at revoked_at
aurora_budget_preference_events: id identity_key!f aurora_uid user_id tier!p price currency source_event product_id created_at
aurora_dupe_kb: kb_key!x original!x dupes comparables verified verified_at verified_by source source_meta!x created_at updated_at
aurora_identity_links: aurora_uid user_id created_at last_seen_at
aurora_ingredient_plans: plan_id artifact_id aurora_uid user_id plan_json=x intensity created_at
aurora_ingredient_research_kb: kb_key query_norm=x lang status provider error_code ingredient_profile_json=x source_meta updated_at expires_at kb_layer variant_key revision
aurora_product_intel_kb: kb_key!l analysis!x source source_meta!x last_success_at last_error created_at updated_at
aurora_reco_runs: reco_run_id artifact_id plan_id aurora_uid user_id request_context_json=x reco_json=x overall_confidence created_at
aurora_routine_versions: routine_id version_id aurora_uid user_id label=x intensity status am_steps=x pm_steps=x areas=x audit=x created_at
aurora_skin_diagnosis_artifacts: artifact_id aurora_uid user_id session_id artifact_json=x confidence_score confidence_level source_mix created_at
aurora_skin_logs: id aurora_uid log_date redness acne hydration notes=x target_product=p sensation=p created_at updated_at routine_id
aurora_skin_shadow_verify_runs: id aurora_uid user_id source provider prompt_version input_hash=f verdict_json=x meta_json=x created_at
aurora_travel_context_kb: kb_key!p destination_norm!p month_bucket lang climate_delta_profile adaptive_actions product_type_recos local_brand_candidates confidence quality_flags source_meta last_success_at expires_at created_at updated_at
aurora_user_experiment_logs: id aurora_uid event_type event_data=x event_ts request_id trace_id created_at
aurora_user_profiles: aurora_uid skin_type=p sensitivity=p barrier_status=p goals=p region=p budget_tier=p current_routine=x contraindications=x lang_pref created_at updated_at deleted_at last_analysis=x last_analysis_at last_analysis_lang itinerary=x travel_plan=x travel_plans=x safety_prompt_state=x chat_context=x age_band=p pregnancy_status=p pregnancy_due_date=p lactation_status=p high_risk_medications=x active_routine_id
aurora_users: user_id email=c created_at updated_at deleted_at password_salt=t password_hash=t password_alg password_params=x password_updated_at password_failed_attempts password_locked_until
auth_credentials: identity_id password_hash=t source created_at updated_at
auth_identities: identity_id email=c email_normalized=c full_name=c status created_at updated_at
auth_identity_events: event_id identity_id email_normalized=c event_type details=x created_at
auth_memberships: membership_id identity_id membership_type role status entity_id permissions source created_at updated_at
authorization_tokens: id mandate_id intent_id token_hash=t scope_json=x amount currency expires_at created_at used_at
beauty_compatibility_rules: compatibility_rule_id product_key sku_key merchant_id rule_type subject_ingredients_json related_ingredients_json verdict rationale evidence_refs_json created_at updated_at
beauty_content_assets: asset_id product_key sku_key merchant_id asset_type title url thumbnail_url sort_order metadata_json created_at updated_at
beauty_product_profiles: product_key merchant_id taxonomy_json concerns_json claims_json routine_phase benefits_json profile_payload evidence_profile required_disclaimers created_at updated_at
beauty_shades: shade_id sku_key product_key merchant_id shade_code shade_name shade_family undertone finish swatch_refs_json media_refs_json created_at updated_at
beauty_sku_ingredients: sku_key product_key merchant_id raw_inci normalized_ingredients_json active_ingredients_json concentration_notes_json allergen_flags_json evidence_refs_json source_system created_at updated_at
beauty_usage_guides: guide_id product_key sku_key merchant_id how_to_use_text steps_json frequency time_of_day application_order warnings_json evidence_refs_json created_at updated_at
billing_run_items: id billing_run_id merchant_id source_type source_id stripe_invoice_item_id stripe_invoice_id amount_cents description created_at finalized_at voided_at
billing_runs: id period_start period_end idempotency_key status started_at completed_at error created_at updated_at
brand_attestation_evidence: id merchant_id product_key content_key evidence_ref evidence_kind grading_status submitted_at graded_at graded_by notes
brand_claims: claim_id merchant_id brand_domain content_key claim_method verification_status challenge_token proof_ref verified_at created_at created_by_user_id
brand_display_names: raw_name display_name confidence source resolved_at
buyer_addresses: id buyer_id recipient_name=c line1=c line2=c city=c region=c postal_code=c country=c phone=c is_default created_at updated_at
buyer_agent_links: id buyer_id agent_id agent_scoped_buyer_ref=f created_at last_used_at
buyer_audit_logs: id buyer_id agent_id action details=x ip_address=c user_agent=c created_at
buyer_identity_links: id agent_id agent_user_ref_hash=f buyer_id created_at updated_at last_seen_at
buyer_ref_aliases: id agent_id source_ref=f target_ref=f created_at updated_at
buyer_review_idempotency_keys: id merchant_id idempotency_key_hash!f request_hash!f review_id created_at
buyer_review_ownership: review_id token_jti_hash created_at
buyer_review_submission_jtis: id merchant_id jti_hash expires_at created_at
buyer_review_user_subject: id user_id subject_type subject_id order_id review_id created_at
buyer_save_challenges: save_token_hash intent_id order_id checkout_token_hash=t client_nonce_hash=t save_email save_address created_at expires_at redeemed_at redeemed_buyer_id
canonical_category: id slug parent_id level status replaced_by_id default_image_url default_priority created_at updated_at
canonical_inventory_snapshots: id canonical_product_id canonical_variant_id merchant_id quantity availability observed_at source stale source_payload_hash created_at
canonical_offers: canonical_offer_id canonical_product_id canonical_variant_id merchant_id currency amount compare_at_amount availability orderable checkout_url source_payload_hash source_recorded_at created_at updated_at
canonical_product_sources: id canonical_product_id canonical_variant_id merchant_id platform platform_product_id platform_variant_id source_type source_name source_recorded_at payload_hash raw_payload is_primary created_at
canonical_products: canonical_product_id merchant_id platform platform_product_id title description brand category default_image_url status orderable currency visible_attributes ingredient_ids standard_product_data source_payload_hash source_recorded_at expires_at created_at updated_at
canonical_variants: canonical_variant_id canonical_product_id merchant_id platform platform_product_id platform_variant_id title sku barcode currency option_values visible_option_labels image_url standard_variant_data source_payload_hash source_recorded_at created_at updated_at
card_rail_outcomes: recommendation_id recommendation_set_id trace_id click_id agent_id merchant_domain product_key variant_id rail quoted_item_total quoted_grand_total quoted_currency quoted_at spec_expires_at actual_item_total actual_grand_total actual_currency outcome failure_reason failure_reason_raw=xs latency_ms auth_outcome reported_by occurred_at created_at updated_at
catalog_destination_liveness: product_key canonical_url host destination_verdict destination_http_status destination_failure_streak destination_corroborated_dead_at destination_checked_at last_attempt_at created_at updated_at
catalog_field_facts: fact_id entity_type entity_id field_family field_key source_system source_ref value_json observed_at fresh_until confidence review_state created_at updated_at
catalog_incentive_rules: rule_id incentive_id merchant_id rule_type scope_json conditions_json schedule_json human_rule created_at updated_at
catalog_inventory_snapshots: id offer_id sku_key merchant_id inventory_quantity availability source_system source_ref observed_at
catalog_merchants: merchant_id merchant_name primary_platform status indexable source_system source_ref metadata_json audit_schedule last_full_sync_at created_at updated_at
catalog_offer_incentive_links: link_id offer_id incentive_id merchant_id relationship_type priority created_at
catalog_offers: offer_id sku_key product_key merchant_id catalog_track truth_tier readiness_tier offer_mode channel offer_type market is_first_party why_buy_direct availability inventory_quantity currency list_price merchant_effective_price estimated_best_price price_confidence source_system source_ref source_domain offer_payload suppression_reason suppressed_at suppression_metadata created_at updated_at price_checked_at excluded_by_admission_id
catalog_onboard_queue: id kind dedup_key payload priority status attempts max_attempts source result_jsonb error claimed_at created_at updated_at
catalog_payment_incentives: incentive_id merchant_id incentive_type funding_source payment_method_type card_network issuer_name wallet_type installment_provider label benefit_kind benefit_value benefit_currency market eligibility_confidence source_system source_ref status starts_at ends_at metadata_json created_at updated_at
catalog_price_snapshots: id offer_id sku_key merchant_id currency list_price merchant_effective_price estimated_best_price source_system source_ref observed_at
catalog_products: product_key merchant_id platform source_product_id catalog_track truth_tier readiness_tier source_system source_ref source_domain suppression_reason suppressed_at suppression_metadata title description brand product_type category category_path category_label category_confidence category_label_source category_kind resolved_vertical llm_attributes seller_ref seed_kind canonical_url image_url product_payload freshness_json tags price_tier use_case_tags lifestyle_tags demographic pdp_scope pdp_scope_source pdp_scope_set_at pdp_lifecycle_stage pivota_signature_id pivota_canonical_url pivota_signature_minted_at content_key gtin claim_state last_seen_in_sync_at sync_status material material_source material_confidence care care_source care_confidence size_guide size_guide_source size_guide_confidence rating_value rating_count content_changed_at created_at updated_at pdp_will_render pdp_will_render_computed_at name_norm own_name_norm recall_doc recall_market recall_tool recall_availability recall_doc_updated_at excluded_by_admission_id
catalog_promotions: channels_json code config_json created_at end_at label merchant_id method name promotion_class promotion_id scope_json source_promotion_id source_system start_at truth_tier updated_at
catalog_quote_snapshots: quote_snapshot_id quote_id merchant_id offer_id sku_key product_key currency list_price merchant_effective_price estimated_best_price exact_quote_price incentives_json quote_payload_json=x expires_at created_at
catalog_row_trust: subject_type subject_key product_key source_listing_ref content_key source_id source_domain source_lifecycle_state source_last_checked_at identity_status identity_confidence matched_product_key matched_content_key matched_sellable_item_group_id freshness_state last_verified_at verification_source serving_decision serving_reason_codes manual_override_id policy_version updated_at
catalog_skus: sku_key product_key merchant_id platform source_product_id source_variant_id source_domain suppression_reason suppressed_at suppression_metadata sku barcode title currency image_url visible_attributes visible_option_labels ingredient_ids sku_payload readiness_tier created_at updated_at
catalog_source_quarantine: quarantine_id match_type match_value state reason expires_at created_by created_at revoked_at revoked_by metadata
catalog_sync_events: event_id merchant_id connector event_type topic status payload_json=x source_ref error_message=x occurred_at processed_at created_at updated_at
catalog_sync_jobs: job_id merchant_id connector mode scope_json status requested_by stats_json error_message started_at completed_at created_at updated_at
category_localization: category_id locale display_name synonyms created_at updated_at
category_taxonomy: path label is_leaf alias_of note updated_at
channel_partners: id legal_name contact_email archetype stripe_connect_account_id connect_account_type commission_config_json status created_at updated_at term_start_date term_months term_auto_renew per_brand_tail_months churn_clawback_days nonpayment_clawback_days per_brand_subsidy_cap_cents gmv_take_rate_bp active_rate_scope gmv_take_definition prepaid_credits_supported monthly_overage_supported
checkout_decisions: checkout_decision_id decision_id order_id merchant_id content_key catalog_offer_id purchase_route quote_context=x psp_context=x created_at protocol
checkout_intents: intent_id agent_id buyer_ref=f agent_user_ref=f expires_at prefill=c requested_scopes checkout_token_hash=t prefill_read_count prefill_last_read_at linked_buyer_id used_at created_at updated_at order_id
checkout_preflight_observations: observation_id created_at source run_id mode outcome would_block reason merchant_id product_key sku_key offer_id live_status in_stock price_verified quoted_price quoted_currency live_price live_currency latency_ms detail
checkout_sessions: id merchant_id platform status buyer=c items=xa fulfillment_address=c fulfillment_option_id quote=x payment_provider payment_token=k order_id order_permalink_url=l created_at updated_at completed_at expires_at metadata=x
citation_action_outcomes: outcome_id action_id provider probed_at brand_cited source_cited merchant_cited_runs raw_jsonb
citation_actions: action_id target_id merchant_id sku_key action_type draft_content draft_model draft_credits status posted_url posted_at next_check_at check_count idempotency_key created_at updated_at
citation_observations: observation_id audit_run_id merchant_id content_key product_key provider query axis query_class cited_host host_type citation_role first_party is_competitor evidence_url content_key_basis destination_rank is_primary_destination observed_at idempotency_key
citation_probe_cache: cache_key provider scan_mode result_jsonb created_at
citation_read_log: read_id endpoint requested_id content_key query=x intent=x status result_count agent client_ip=c observed_at
citation_scan_runs: scan_run_id merchant_id provider sku_key runs merchant_cited_runs visibility_score channel_mix_jsonb gap_count created_at content_key
citation_targets: target_id merchant_id sku_key provider channel source_host source_label subreddit question_text merchant_brand merchant_host cited_in_runs engagement_jsonb status target_key first_seen updated_at content_key
commerce_attribution_edges: edge_id merchant_id interaction_id click_id order_id surface commerce_surface canonical_product_id canonical_variant_id prompt_cluster source_channel source_family query_source agent_id protocol_name llm_provider llm_model caller_id latest_refund_id refund_ids refund_count refunded_amount checkout_started_at latest_refund_at metadata=x state converted_at gross_attributed_gmv_cents currency external_order_id source created_at updated_at channel_partner_id take_rate_applied_bp refund_amount_cents refunded_at net_attributed_gmv_cents gmv_channel third_party_platform third_party_platform_fee_pct dispute_amount_cents
commerce_index_checkout_validation_requests: request_id change_id merchant_id entity_type entity_id field_path status validation_policy source_evidence_json created_at updated_at
commerce_index_field_changes: change_id source_id merchant_id entity_type entity_id field_path source_system source_ref previous_fingerprint value_fingerprint confidence observed_at fresh_until review_required reason created_at
commerce_index_insight_refresh_requests: request_id change_id merchant_id entity_type entity_id field_path status review_policy source_evidence_json created_at updated_at
commerce_index_merchant_after_sales_facts: fact_id merchant_id fact_kind market_code policy_url source_url source_system source_ref evidence_json value_json confidence observed_at fresh_until review_required superseded_at created_at updated_at
commerce_index_merchant_after_sales_publications: publication_id fact_id merchant_id target status projection_json created_at updated_at
commerce_index_publication_jobs: job_id change_id merchant_id target status scope_json attempts claimed_by claimed_at lease_until error_message published_at created_at updated_at
commerce_index_search_memberships: source_ref document_id updated_at
commerce_index_sources: source_id merchant_id provider integration_layer source_kind status consent_ref capabilities_json refresh_policy_json source_config_json last_success_at created_at updated_at
commerce_interaction_events: event_id interaction_id merchant_id platform store_id surface event_type occurred_at canonical_product_id canonical_variant_id trace_id brief_id session_id=f visitor_id=f cart_id payment_id order_ref source upstream_idempotency_key actor_type actor_id write_path authority agent_identity_confidence synthetic payload=x created_at
commerce_interactions: interaction_id merchant_id platform store_id surface commerce_surface prompt_id result_id click_id recovery_key cart_id quote_id checkout_id payment_id order_id order_ref refund_id return_id canonical_product_id canonical_variant_id trace_id brief_id session_id=f visitor_id=f buyer_id source_channel source_family query_source agent_id protocol_name llm_provider llm_model caller_id latest_event_type status metadata=x first_occurred_at last_occurred_at created_at updated_at
commerce_kv: ns k!f v!x expires_at created_at
commissions: id order_id merchant_id agent_id amount currency type created_at metadata=x commission_id rate matched
competitor_audit_runs: run_id parent_audit_run_id competitor_brand competitor_domain requested_at completed_at status product_keys verdict_labels visibility_score_avg attribution_score_avg category_visibility_score_avg report_jsonb error_message stage stage_updated_at partial_result_jsonb error_jsonb cost_summary_jsonb idempotency_key cancelled_at claimed_by_worker claimed_until
connector_credentials: id merchant_id connector credential_label credentials_encrypted is_valid last_validation_result last_validated_at last_used_at created_at updated_at
consent_audit_logs: log_id consent_id action admin_user agent_id details=x created_at
content_canonical_election: content_key canonical_sig_id election_reason elected_at updated_at
conversion_click_claims: click_id claimed_by external_order_id claimed_at
cps_commission_entries: agent_id agent_share_bp agent_share_minor approved_at basis_minor basis_status commission_minor confirmed_by created_at currency deal_id entry_id rate_bp reversed_at reversed_reason sold_at source_kind source_ref stage store_domain terms_id window_ends_at
cps_deal_domains: deal_id domain held_from released_at
cps_deal_events: actor at deal_id domain event_id kind terms_id
cps_deal_terms: agent_share_bp base_rate_bp basis category_rates deal_id invoice_currency payment_due_days proposed_at proposed_by return_window_days terms_id
cps_deal_terms_decisions: decided_at decided_by decision proposed_by terms_id
cps_deals: contract_signed_on created_at created_by created_xid deal_id display_name merchant_id status updated_at
crawl_egress_pacer: bucket next_free_epoch leases updated_at
creator_category_override: creator_id category_id pinned hidden display_name_override image_override priority_boost updated_by reason updated_at
creator_looks: look_id creator_id content_id title tagged_product_ids style_tags key_items created_at updated_at
creator_picks: creator_id product_id rank note tags updated_at
creator_profiles: creator_id creator_name tone_style updated_at
credit_ledger: id merchant_id operation_type operation_id credits_delta balance_after occurred_at reservation_id source_payment_intent_id metadata created_at source_type
credit_reservations: id merchant_id operation_type operation_id credits_held status reserved_at finalized_at expires_at created_at updated_at metadata
deal_code_refusals: refusal_hash reason refused_at
deal_lane_optout: seller_id reason requested_at recorded_by created_at
deal_lane_stops: stop_id market stop_trigger detail created_at cleared_at cleared_by clear_note
deal_network_links: link_row_id deal_id variant_id market program_id tracking_link tracking_generated_at tracking_expires_at coded_link coded_generated_at coded_expires_at created_at updated_at
deal_program_permission_hosts: program_id host created_at
deal_program_permissions: program_id network membership_status permission_source permission_ref permission_dated confirmed_at confirmed_by reconfirm_by terms_changed_at note created_at updated_at
deal_verify_host_daily_carts: host utc_day carts updated_at
delegate_tokens: token_id checkout_session_id merchant_id max_amount currency reason payment_method=k billing_address=c risk_signals=x metadata=x used used_at used_by_session created_at expires_at
discovered_creators: creator_id display_name platform platform_url category_tags audience_size_band recent_coverage contact_method contact_url sample_brief_template source last_verified_at created_at updated_at
dispute_records: id merchant_id source source_dispute_id order_id platform_order_id payment_intent_id charge_id currency amount reason=x status_raw status evidence_due_by opened_at closed_at raw_payload=x created_at updated_at
domain_extractor_baselines: domain baseline_coverage current_coverage sample_size alert_state regression_details scorecard_version last_scored_at baseline_set_at created_at
employee_audit_logs: id actor_employee_id actor_email action target_type target_id reason!x before_json!x after_json!x created_at
employee_external_seed_import_tasks: id status market tool mode created_by_employee_id created_count updated_count errors seed_ids stats error created_at updated_at finished_at
employee_pci_kb_scope_reviews: sku_key decision notes reviewed_by_employee_id reviewed_at external_seed_id brand product_name scope_decision scope_reason source_ref canonical_url market created_at updated_at
employee_product_primary_offers: product_key offer_id offer_type created_by_employee_id created_at updated_at
employee_shopify_orders: merchant_id store_id domain shopify_order_id name=x test payment_status fulfillment_status currency subtotal shipping total line_items=xa shopify_created_at shopify_updated_at synced_at synced_by_employee_id
employees: employee_id name email password role department status created_at last_login permissions
enrichment_cart_variant_proofs: product_key sku_key shop_host handle shopify_product_id variant_id live_variant_count available live_price_minor currency source checked_at outcome created_at updated_at variant_title
evidence_artifact: artifact_id product_key merchant_id kind source url_or_blob_ref captured_at extracted_claim_keys
evidence_items: evidence_id audit_run_id merchant_id product_key content_key probe_run_id execution_route_id evidence_type evidence_level payload_jsonb confidence idempotency_key expires_at created_at
execution_routes: execution_route_id normalized_domain route_kind endpoint_normalized merchant_id claimed_at profile_fingerprint last_audit_run_id first_detected_at last_verified_at expires_at is_active created_at updated_at
executor_runs: run_id agent_name merchant_id parent_audit_run_id requested_at completed_at status evidence_jsonb error_message stage stage_updated_at claimed_by_worker claimed_until retry_count max_retries error_jsonb payload_jsonb idempotency_key
external_conversion_poll_state: merchant_id last_polled_at last_run_at last_closed_count updated_at
external_identities: id merchant_id source_system external_user_id=f author_fingerprint=f display_name=c status created_at updated_at
external_offer_snapshots: id market canonical_url url_hash domain title brand image_url price_amount price_currency availability evidence last_checked_at override_title override_brand override_image_url override_price_amount override_price_currency created_at updated_at
external_offers_cache: market offer_id canonical_url=l payload_json=x updated_at
external_product_seeds: id external_product_id market tool utm_template partner_type disclosure_text destination_url canonical_url domain title image_url price_amount price_currency availability seed_data status notes created_by_employee_id attached_product_key attached_variant_id created_at updated_at content_lock seller_ref seed_kind destination_checked_at destination_http_status destination_verdict destination_failure_streak last_crawled_at last_crawl_attempt_at destination_corroborated_dead_at last_page_read_at destination_dead_404_since search_text excluded_by_admission_id
external_seed_audit_findings: id audit_run_id seed_id domain market canonical_url anomaly_type severity evidence recommended_action auto_fixable last_extracted_at created_at
external_seed_audit_runs: audit_run_id stage market filters scanned_count flagged_rows findings_total summary created_at
external_seed_corrections: correction_id seed_id audit_run_id correction_type status auto_applied before_payload after_payload applied_at error created_at
external_seed_image_assets: id external_product_id external_seed_id original_url cached_url source_url source_host status reason_codes sha256 content_type bytes width height fetched_at fetch_method created_at updated_at
external_seed_image_cache_jobs: id status mode filters result error attempts requested_by locked_at started_at completed_at created_at updated_at
external_seed_machine_reviews: request_id seed_id review_version policy_version evidence_digest reviewer_identity outcome decision active_review_version created_at
funnel_events: event_id merchant_id product_key source_channel stage occurred_at attribution_jsonb!x
gateway_caller_limit_counters: caller_key!f window_start instance_id requests in_flight updated_at
gateway_caller_limit_salts: day salt created_at
gmv_attribution_daily: id date merchant_id agent_id channel_partner_id gross_attributed_gmv_cents refund_amount_cents net_attributed_gmv_cents take_rate_bp take_amount_cents protocol_name created_at updated_at
gmv_invoice_credits: id billing_run_item_id billing_run_id rollup_id merchant_id channel_partner_id billed_day stripe_invoice_id currency amount_cents billed_cents correct_take_cents committed_before_cents take_rate_bp gross_cents refund_cents status status_reason approved_by approved_at cancelled_by cancelled_at issue_attempts stripe_credit_note_id stripe_credit_kind issued_by issued_at last_error partner_status partner_snapshot_id partner_clawback_cents partner_decided_at created_at updated_at
governance_actions_log: id action_id agent_id action_type triggered_by executed_by action_payload status reason created_at executed_at
gsc_oauth_tokens: merchant_id refresh_token_enc access_token_enc access_token_expires_at granted_scopes granted_at authorized_site_url last_refresh_ok_at last_refresh_error revoked_at
gsc_url_submissions: merchant_id url last_status last_status_at submitted_at indexed_at error_message source_audit_run_id
id_bridge: id bridge_key_type bridge_key subject_kind product_group_id merchant_id product_id created_at updated_at
idempotency_keys: idempotency_key endpoint request_method request_path request_body_hash!f response_status response_body!x response_headers!x checkout_session_id order_id created_at expires_at
identity_lane_memberships: id anchor_kind anchor_key seller_domain store_product_id store_variant_id market source found_by stage verdict grain fields_agreed judge_version matcher_model sceptic_model matcher_prompt_version sceptic_prompt_version input_fingerprint status first_verdict judgements previous_verdict previous_judged_at created_at last_judged_at reverted_at reverted_reason reverted_fingerprint reverted_judge_version reverted_judge_prefix reverted_judge_seq reverted_matcher_model reverted_sceptic_model reverted_matcher_prompt_version reverted_sceptic_prompt_version
identity_resolution_events: id proposal_id action run_id detail created_at
identity_resolution_proposals: proposal_id proposal_key kind strategy resolver_version merchant_id content_key subject_product_keys keeper_product_key member_fingerprint confidence evidence status run_id decided_by created_at decided_at applied_at
import_batches: id merchant_id source_system status created_by_employee_id reviews_file_path=l media_zip_path=l report_json=x created_at updated_at
import_items: id batch_id merchant_id source_system external_review_id=f external_user_id=f payload_json=x match_product_key match_sku_key match_confidence group_id group_confidence dedupe_key status error_reason=x created_at updated_at
index_pipeline_state: content_key pivota_signature_id merchant_id pipeline_stage blocker_code blocker_detail serving_eligible content_quality_score model_readiness_score conversion_potential_score quality_rules_version quality_scored_at extraction_content_hash extractor_version last_extracted_at seed_audit_status identity_resolved product_group_id has_image has_price description_length consolidation_version last_consolidated_at created_at index_eligible readiness_tier
intake_identity_events: id door action matcher merchant_id product_key content_key product_group_id evidence created_at
invoice_disputes: id invoice_id merchant_id disputed_edge_ids_jsonb reason status opened_at resolved_at resolution_notes created_at updated_at disputed_line_items_jsonb
invoices: id merchant_id billing_period_start billing_period_end stripe_invoice_id total_cents status due_date finalized_at disputed_at created_at updated_at paid_at billing_run_id stripe_customer_id refunded_cents
kyb_documents: id merchant_id document_type file_name file_path file_size uploaded_at verified verified_at verified_by
layer1_bundle_samples_us: id session_id market locale preference_mode created_at bundle_json=x
layer1_face_profile_samples_us: id session_id source market locale created_at face_profile_json=x
layer1_similarity_report_samples_us: id session_id market locale preference_mode created_at ref_face_profile_sample_id user_face_profile_sample_id similarity_report_json=x
llm_probe_runs: probe_run_id provider scan_mode merchant_id audit_run_id latency_ms input_tokens output_tokens cost_usd status error_message completed_at model request_payload_jsonb response_jsonb
look_replicator_jobs: job_id share_id=l status progress market locale reference_image_url=l selfie_image_url=l undertone=p result_json=x error_code error_message=x created_at updated_at tryon_image_url=l user_id
look_replicator_users: user_id email=c password_hash=t created_at updated_at
mandates: id buyer_id agent_id status constraints_json=x created_at expires_at revoked_at
mcp_open_discovery_clients: client_id client_secret_hash=t redirect_uris=la token_endpoint_auth_method client_name=x created_at disabled_at
mcp_open_discovery_grants: grant_id account_ref=f client_id
mcp_open_discovery_quotas: quota_id bucket=f window_id hits
mcp_oauth_admission: entry_id bucket=f expires_at hits
mcp_oauth_clients: client_id client_secret_hash redirect_uris token_endpoint_auth_method client_name created_at
mcp_oauth_codes: code_hash client_id redirect_uri code_challenge scope resource subject expires_at consumed_at created_at
mcp_oauth_consents: subject client_id scope created_at
mcp_oauth_refresh: token_hash client_id subject resource scope expires_at revoked_at created_at
media_assets: id public_id review_id type url=l file_path=l width height file_hash status created_at
merchant_agent_checkout_facts: merchant_domain checked_at last_outcome last_code ucp_checkout_at acp_checkout_at negative_at ucp_version source
merchant_agent_checkout_request_facts: acp_checkout_at checked_at last_code last_outcome merchant_domain negative_at source ucp_checkout_at ucp_version
merchant_analytics: id merchant_id total_products products_accessed avg_product_access total_api_calls cache_hit_rate avg_response_time_ms total_orders successful_orders failed_orders conversion_rate total_payments successful_payments failed_payments payment_success_rate total_revenue window_start window_end updated_at created_at
merchant_audit_runs: run_id merchant_id requested_at completed_at status product_keys verdict_labels visibility_score_avg attribution_score_avg category_visibility_score_avg audited_via_pivota_canonical content_keys content_key_basis merchant_claimed_at report_jsonb error_message stage stage_updated_at partial_result_jsonb error_jsonb cost_summary_jsonb idempotency_key cancelled_at requested_by_user_id subject_type claimed_by_worker claimed_until
merchant_category_mapping: id merchant_id merchant_category_key path_raw path_norm canonical_category_id confidence source model_version updated_by updated_at evidence
merchant_collector_token_policy: store_id merchant_id min_token_version updated_at
merchant_collector_tokens: jti merchant_id store_id token_type token_version store_token_version allowed_origins issued_at expires_at revoked_at revoked_reason superseded_by issued_by created_at
merchant_commerce_readiness_state: merchant_id primary_platform active_psp foundation_status discover_status signals_status execute_status foundation_blockers discover_blockers signals_blockers execute_blockers surfaced_exposure_supported first_store_connected_at first_catalog_synced_at first_discover_ready_at days_to_discover_ready observed_at metadata created_at updated_at
merchant_commission_offers: agent_type created_at created_by currency id is_active max_order_amount merchant_id min_order_amount notes offered_commission_rate updated_at valid_from valid_until
merchant_credit_adjustments: merchant_id previous_version reason credits_before credits_after previous_plan_tier previous_allowance_period created_at
merchant_credit_balance: merchant_id plan_tier updated_at version credits usd_cogs_internal allowance_credits allowance_period_start purchased_credits overage_pending_credits overage_charged_credits overage_blocked_until_payment overage_last_payment_intent_id overage_last_failed_at audit_credits execution_credits prompt_credits
merchant_credits: id merchant_id balance tier_allowance period_start auto_topup_enabled auto_topup_threshold auto_topup_amount_credits last_updated created_at
merchant_domain_attestations: merchant_id domain attested_by review_ref evidence attested_at revoked_at
merchant_domains: id merchant_id host port scheme updated_at created_at note updated_by
merchant_llm_operations: merchant_id operation_key operation_type result_jsonb usage_jsonb credits created_at
merchant_metering_controls: policy_version enabled updated_at
merchant_official_domains: merchant_id domain source verification_status liveness_status last_checked_at is_primary created_at updated_at
merchant_onboarding: id merchant_id business_name store_url operating_mode website region signup_source contact_email contact_phone auto_approved approval_confidence full_kyb_deadline status psp_connected psp_type psp_sandbox_key mcp_connected mcp_platform mcp_shop_domain mcp_access_token api_key api_key_hash kyc_documents rejection_reason created_at updated_at verified_at psp_connected_at apm_enabled apm_cadence_days apm_scope_jsonb apm_configured_at apm_last_run_at x402_enabled is_test platform_profile
merchant_order_sync_jobs: job_id order_id merchant_id op dedupe_key payload=x status attempts max_attempts claimed_by_worker claimed_until next_attempt_at last_error=x progress created_at updated_at completed_at
merchant_pdp_contributions: id pdp_id product_key merchant_id module_key payload notes status reviewed_by_actor_type reviewed_by_actor_id review_decision review_notes created_at updated_at
merchant_portal_preferences: merchant_id email_orders email_payments email_inventory email_weekly portal_language executor_auto_execute created_at updated_at
merchant_product_overlay: overlay_id product_key content_key module_key field_key value_jsonb provenance source_version_id approval_status approved_by approved_at created_at updated_at
merchant_psps: psp_id merchant_id provider name api_key account_id secret_key environment provider_config validation_status validation_error last_validated_at capabilities status connected_at created_at
merchant_purchasability: merchant_domain market_country vantage checked_at verdict card_available payment_methods landed_price_minor landed_currency expected_price_minor price_drift_minor variant_id evidence consecutive_failures positive_until
merchant_purchasability_cart_mint_scans: scan_id scanned_at complete reason seeds_scanned cart_seeds elapsed_ms hosts
merchant_readiness_source_data_decisions: merchant_id reason_code platform platform_product_id decision_state created_at updated_at
merchant_security_policies: merchant_id require_ucp_request_signature note updated_at updated_by
merchant_stores: store_id merchant_id platform name domain api_key status connected_at last_sync product_count is_primary order_writeback_status order_writeback_enabled_at order_writeback_canary_order_id order_writeback_last_canary_order_id order_writeback_last_verified_at order_writeback_last_error created_at realtime_enabled api_endpoint query_ttl_seconds support_email content_writeback_status content_writeback_enabled_at content_writeback_canary_product_id content_writeback_last_canary_product_id content_writeback_last_written_at content_writeback_last_error upstream_probe_at upstream_probe_status upstream_probe_http_status upstream_probe_failures
merchant_tasks: task_id merchant_id parent_audit_run_id recovery_key source_executor_run_id parent_task_id lever severity title body status assigned_to_agent assigned_to_human evidence_jsonb created_at updated_at completed_at dismissed_reason superseded_by_task_id
merchant_ucp_keys: id merchant_id purpose alg key_id secret_encrypted is_active note updated_by updated_at created_at
merchant_wallets: wallet_id merchant_id network address custodian custodian_account_id status verified_at created_at updated_at metadata
merchant_webhook_configs: id merchant_id enabled destination_url subscribed_events signing_secret last_test_at last_test_status created_at updated_at
merchant_webhook_deliveries: id delivery_id merchant_id event_id event_type status http_status attempt_count latency_ms created_at delivered_at next_retry_at request_id destination_url payload=x request_headers=x response_body=x last_error=x
merchants: id business_name legal_name platform store_url contact_email contact_phone business_type country expected_monthly_volume description status verification_status volume_processed created_at updated_at approved_by approved_at stripe_customer_id subscription_id current_tier credits_balance current_period_credit_used promo_period_until billing_anchor_day
missing_catalog_products: id normalized_query=x query_sample=x lang hints=x first_seen_at last_seen_at seen_count last_caller last_session_id=f last_reason candidate_title=x candidate_url=l candidate_source reject_reason rule_id
monthly_brand_statements: id merchant_id calendar_month subscription_plan_id tier_name subscription_revenue_usd_cents credits_consumed bundled_credits_consumed overage_credits overage_revenue_usd_cents gmv_usd_cents gmv_personal_usd_cents gmv_third_party_usd_cents pivota_gmv_take_usd_cents total_revenue_usd_cents total_cogs_usd_cents pivota_gross_margin_usd_cents status frozen_at invoiced_at overage_invoice_id metadata created_at updated_at
mvp_events: id event_id schema_version event_type merchant_id occurred_at received_at geo_json!x surface adapter risk_tier idempotency_key payload_json!x payload_sha256!f prev_chain_hash chain_hash
mvp_idempotency_keys: id scope idem_key!f value_json!x created_at
mvp_recommendation_packs: pack_id merchant_id status created_at updated_at pack_json=x validation_json
niche_query_recurrence: normalized_query merchant_id runs first_seen_at last_seen_at
niche_target_outcomes: id merchant_id normalized_query ownership_state opportunity_score open_lane audit_run_id seen_at content_key
nonce_tracker: nonce agent_id consent_id used_at expires_at request_path
observed_store_offer_verifications: deal_id variant_id canonical_variant_id state verified_at expires_at verified_via authorized_by ref_quantity ref_unit_price ref_compare_at_price ref_subtotal ref_discount_amount ref_currency ref_automatic_discounts failure_reason created_at updated_at
observed_store_offers: deal_id deal_key seller_id market code platform_rule_ref program_id kind value currency min_subtotal new_customer_only once_per_customer segment_limited usage_limited eligibility_known scope_kind scope_refs starts_at ends_at source source_url observed_at terms_text orders_seen orders_applied last_order_at created_at updated_at
offer_checkout_bindings: action_id!f agent_id channel created_at currency market merchant_domain owner_hash!f platform product_key quantity rail rail_purchase_id!f request_id!f route_decision!x snapshot_id!f unit_minor variant_id
offer_graph_grants: agent_id evidence_ref merchant_domain valid_from valid_until
offer_intents: agent_id channel created_at decision_id!f entry_mode identity_basis is_test market owner_hash!f provider request_id!f
offer_observations: action_id!f agent_id channel choice_action_id!f created_at currency event merchant_ref offer_ref owner_hash!f price_minor prior_action_id!f product_ref provider quantity rank request_id!f variant_ref
offer_payment_adjustments: observed_at rail rail_purchase_id!f receipt_key!f refunded_minor
offer_payment_facts: amount_minor currency executor fact occurred_at provider rail rail_purchase_id!f receipt_key!f submission_key!f
operation_cost_config: id operation_type base_cost_credits tier_multipliers_json version effective_from effective_until status created_at updated_at
ops_category_override: category_id pinned hidden display_name_override image_override priority_boost updated_by reason updated_at
order_events: id event_type merchant_id order_id product_ids total_amount currency payment_method status error_message=x metadata=x created_at
order_quote_claims: agent_id quote_id order_id created_at
orders: order_id merchant_id store_id psp_id customer_name=c customer_email=c shipping_address=c items=xa subtotal discount_total shipping_fee tax total total_refunded currency status payment_status payment_method fulfillment_status payment_intent_id payment_method_id=k client_secret=k psp_used shopify_order_id tracking_number=l carrier created_at updated_at paid_at shipped_at delivered_at cancelled_at agent_id agent_session_id=f metadata=x buyer_id intent_id agent_user_ref=f agent_scoped_buyer_ref=f is_deleted tracking_url=l amount
outbound_click_events: id created_at market tool rule_id job_id session_id=f sku_id brand category area kind dest_domain destination_url=l context=x user_agent=c ip=c
outbound_link_allowed_domains: id market domain status notes created_by created_at updated_at
outbound_link_rules: id market tool scope scope_id destination_url purchase_enabled_override priority partner_type disclosure_text utm_template tags notes start_at end_at status created_by approved_by published_at created_at updated_at
outcome_samples_jp: job_id market locale preference_mode sample_json=x rating created_at updated_at
outcome_samples_us: job_id market locale preference_mode sample_json=x rating created_at updated_at
partner_agent_merchant_blocks: id rail merchant_domain kind source purchase_id recorded_by observed_at cleared_at cleared_basis cleared_by cleared_evidence
partner_attribution: id merchant_id channel_partner_id registered_at signed_at activated_at attribution_window_until status created_at updated_at
partner_balance: id channel_partner_id balance_cents last_updated created_at
partner_balance_ledger: id channel_partner_id event_type amount_cents balance_after occurred_at source_snapshot_id metadata created_at
partner_cohort_targets: id channel_partner_id label target_brand_count window_months window_start_date bonus_cents status achieved_at paid_at created_at updated_at
partner_contacts: id channel_partner_id contact_name contact_role contact_email cc_emails internal_notes internal_notes_updated_by internal_notes_updated_at created_at updated_at
partner_invite_tokens: id channel_partner_id token_hash token_prefix expires_at status issued_by notes consumed_at consumed_by_merchant_id revoked_at revoked_by revoked_reason created_at updated_at use_count max_uses
partner_rate_schedules: id channel_partner_id scope stream brand_year rate_bp effective_from effective_to notes created_at
partner_send_log: id channel_partner_id settlement_file_id template_id to_email cc_emails subject body_text sent_by sent_at provider_message_id send_status send_error created_at
partner_settlement_completions: billing_run_id partner_ids engine completed_at
partner_subsidy_ledger: id channel_partner_id merchant_id kind amount_cents reference_id notes issued_by issued_at metadata created_at
password_reset_tokens: token user_email=c expires_at used created_at portal
payment_attempts: id attempt_id order_id route_id agent_id psp_name attempt_number status response_time_ms error_code error_message=x amount currency payment_method metadata=x created_at completed_at
payment_grant_issuers: id issuer jwks_uri audience algs authorized_party methods expected_vct status registered_by last_jwks_ok_at created_at updated_at
payment_router_config: id merchant_id psp_type psp_credentials routing_priority enabled created_at updated_at
payment_routes: id route_id agent_id merchant_id psp_priority routing_strategy is_active max_retries timeout_ms metadata created_at updated_at deprecated migrated_to_policy_id
payments: payment_id order_id payment_intent_id amount currency psp_type status idempotency_key agent_id created_at updated_at metadata=x
payout_method_availability: country_code created_at currency enabled fee_fixed fee_percentage id is_available max_amount min_amount notes payout_method processing_days
payout_transactions: agent_id amount completed_at created_at currency error_code error_message external_status external_transaction_id failed_at id initiated_at max_retries metadata net_amount notes payout_fee payout_id payout_method reconciled reconciled_at reconciled_by retry_count settlement_id status updated_at
pcs_audit_logs: id merchant_id actor_type actor_ref action occurred_at payload_json!x payload_sha256!f prev_chain_hash chain_hash
pcs_evidence_packs: id merchant_id order_id dispute_ref pack_type pack_version status generated_at frozen_at manifest_json!x manifest_sha256 signature assets_json!x
pcs_merchant_capabilities: merchant_id shopify_api_version scopes_json has_shopify_payments has_returns_api last_checked_at
pcs_order_facts: id merchant_id stream_id order_id fact_id fact_type occurred_at received_at source topic source_event_id dedupe_key payload_json!x payload_sha256!f chain_hash
pcs_orders_current: merchant_id order_id current_state_json=x last_fact_occurred_at last_reduced_at last_dedupe_key
pcs_reducer_checkpoints: merchant_id stream_id reducer_name checkpoint_json updated_at
pcs_shop_policies: id merchant_id policy_type url title body_html updated_at hash_sha256 fetched_at
pcs_shopify_webhook_events: id merchant_id shop_domain topic webhook_id idempotency_key signature_verified received_at occurred_at payload_json=x payload_sha256!f prev_chain_hash chain_hash
pdp_audit_log: id pdp_id module_key action actor_type actor_id details created_at
pdp_gallery_assets: id pdp_id filename content_type byte_size data created_by_actor_type created_by_actor_id created_at
pdp_identity_listing: source_listing_ref merchant_id product_id source_kind source_tier live_read_enabled sellable_item_group_id product_line_id review_family_id identity_status identity_confidence matched_by_rule match_basis strong_identity soft_identity variant_axes source_payload review_summary official_url official_domain brand_norm title_norm title_core_norm review_required review_reason_codes created_at updated_at
pdp_identity_override: id source_listing_ref action_type payload created_by active created_at updated_at
pdp_identity_review_queue: id source_listing_ref candidate_listing_ref queue_type status reason_codes evidence proposed_sellable_item_group_id proposed_product_line_id review_notes created_at updated_at
pdp_module_versions: id pdp_id module_key stage version status payload source_refs review_actor_type review_actor_id review_model review_decision review_confidence review_rubric risk_level requires_human generated_by generation_ref created_by_employee_id created_at published_at superseded_at
pdp_review_tasks: id pdp_id module_key version_id status assignee_actor_id assignee_role priority qa_sample checklist policy_labels decision_tree_path escalation_reason override_reason review_duration_ms created_at updated_at resolved_at
pdp_subject_index: pdp_id subject_type subject_ref market product_group_id external_product_id representative_product_key title image_url seller_count external_only status created_at updated_at
pg_singleton_backfill_checkpoint: product_key product_group_id status updated_at
photo_uploads: upload_id agent_id user_id consented consented_at status qc_status qc_advice=x qc_details=x bucket object_key=l content_type byte_size created_at updated_at expires_at deleted_at
pivota_sql_migrations: name sha256 applied_at
platform_import_reports: id merchant_id report_type original_filename=x file_size_bytes rows_total raw_content=x storage_type s3_key=l import_task_id created_at created_by
platform_import_tasks: id merchant_id source_type connector status counts error saga_id attempt next_run_at created_at updated_at
platform_orders: id merchant_id platform order_id order_item_id data=x import_task_id created_at updated_at fulfillment_status shipment_data=x fulfilled_at
product_beauty_attributes: product_key product_form product_form_source product_form_confidence category_leaf category_leaf_source category_leaf_confidence target_area target_area_source target_area_confidence shade_or_color_family shade_or_color_family_source shade_or_color_family_confidence scent_family scent_family_source scent_family_confidence spf_or_otc_flag spf_or_otc_flag_source spf_or_otc_flag_confidence skin_concern skin_concern_source skin_concern_confidence claim_risk_level claim_risk_level_source claim_risk_level_confidence extractor_version raw_extraction audit_status audit_notes extracted_at created_at updated_at sig_id
product_enrichment: merchant_id platform platform_product_id geo_code title_override summary_short description_markdown bullet_points usage_scenarios audience_tags topic_tags regulatory_disclaimer_local extra_images llm_readability_score llm_safety_flags updated_by_employee_id updated_by_email created_at updated_at
product_evidence: product_key geo_code merchant_id claims review_state required_disclaimers created_at updated_at
product_group_members: product_group_id merchant_id platform platform_product_id is_primary created_at updated_at match_tier confidence evidence resolver_version resolved_at
product_quality_backfill_jobs: job_id merchant_id platform status requested_by requested_at started_at finished_at total_candidates processed skipped failed force_refresh missing_only errors_sample
product_quality_snapshot: id merchant_id platform platform_product_id geo_code product_id snapshot_date content_quality_score model_readiness_score conversion_potential_score rules_version model_version details created_at
product_reviews: id product_key sku_key merchant_id platform platform_product_id variant_id group_id author_user_id source_type source_system external_review_id dedupe_key verification rating title=x body=x body_redacted=x redaction=x editor_note=x media_count risk_flags=x status created_at updated_at _tmp_noop
product_to_service_taxonomy: mapping_id product_category_path service_types confidence source reviewed_by reviewed_at active notes metadata created_at updated_at
products_cache: id merchant_id platform platform_product_id product_data cache_status cached_at expires_at ttl_seconds access_count last_accessed_at
products_cache_embeddings_fallback: merchant_id product_id provider model dim embedding content_hash updated_at
prospect_products: prospect_brand prospect_domain url title vendor product_type discovery_source raw_extracted discovered_at last_audit_run_id last_audited_at claimed_at claimed_by_merchant_id
protocol_definitions: id protocol_name version specification endpoints required_fields validation_rules status created_at updated_at
protocol_events: id event_id agent_id protocol_name version event_type endpoint payload=x response=x status response_time_ms error_details=x created_at
provision_idempotency: agent_id created_at idempotency_key key_id op owner_ref request_sha256
provision_requests: created_at exp jti op owner_ref
psp_performance_metrics: id psp_name period_start period_minutes total_attempts successful_attempts failed_attempts timeout_attempts avg_response_time_ms p95_response_time_ms p99_response_time_ms success_rate total_amount unique_merchants unique_agents failover_count created_at
public_order_lookup_logs: id ip_address=c email_normalized=c order_id created_at
quotes: quote_id merchant_id agent_id engine engine_ref request_fingerprint=f request_json=x snapshot_json=x quote_hash_sha256=f status expires_at consumed_at consumed_order_id created_at updated_at debug_id notes=x
readiness_checkout_sessions: checkout_id merchant_id channel variant_id quantity payment_mode status continue_url=l idempotency_key order_id session_payload=x created_at updated_at
readiness_findings: finding_id audit_run_id merchant_id product_key finding_type severity payload_jsonb confidence short_summary idempotency_key created_at content_key
readiness_order_sync_events: id checkout_id event_type event_payload=x created_at
reap_agentic_buyer_refs: buyer_id reap_buyer_ref created_at consent_version consented_at
reap_agentic_eligibility: merchant_domain product_key variant_key market_country enabled accept_variant_labels also_accept_domains updated_at
reap_agentic_enrollments: id buyer_ref agent_id reap_enrollment_id status reap_status card_network=k card_last4=k hosted_url=l hosted_url_expires_at created_at updated_at hosted_url_expiry_invalid
reap_agentic_purchase_keys: agent_id agent_user_ref_hash!f idempotency_key!f purchase_id request_hash!f created_at
reap_agentic_purchases: id buyer_ref agent_id agent_user_ref_hash=f enrollment_id state state_entered_at merchant_domain product_key variant_key product_name variant_title brand category quantity currency our_price_minor click_id return_url=l reap_product_id reap_variant_id reap_quote_id reap_quote_expires_at reap_checkout_id reap_order_id quoted_total_minor final_total_minor shipping_minor tax_minor hosted_url=l hosted_url_expires_at refusal_reason queries_tried last_error_code attempts claimed_by claimed_at next_poll_at shipping_address=c buyer_email=c created_at updated_at terminal_at accept_variant_labels also_accept_domains market_country item_source cart_url=ls consent_version consented_at offer_code offer_code_outcome discount_minor tax_included dispatch_tracking_version checkout_dispatch_key contact_received_at contact_purged_at contact_revision preflight_outcome preflight_error_code preflight_checked_at preflight_items_subtotal_minor preflight_shipping_minor preflight_tax_minor preflight_tax_included preflight_total_minor live_unit_price_minor live_items_subtotal_minor live_quoted_total_minor live_price_stage price_rebound_from_minor price_rebound_to_minor price_corroboration_source price_corroborated_at stated_payment_method
reap_cart_proof_refresh_cursors: lane domain next_cursor last_status last_completed_at blocked_until crash_count updated_at
reap_checkout_dispatch_events: purchase_id dispatch_key!f event_type quote_id enrollment_id checkout_id provider_code recorded_at
reap_checkout_dispatch_resolution_audit: purchase_id dispatch_key!f outcome reap_checkout_id checkout_id_source resolved_state operator_ref evidence_source evidence_reference!f evidence_sha256 expected_updated_at evidence_observed_at provider_base_url decision_seq supersedes_outcome recorded_at
reap_checkout_manual_resolution_audit: purchase_id reap_checkout_id from_state resolved_state attribution_outcome operator_ref evidence_source evidence_reference!f evidence_sha256 expected_updated_at evidence_observed_at provider_base_url provider_status recorded_at
reap_unopened_attempt_retirements: receipt_id agent_id agent_user_ref_hash!f native_key!f cart_key!f native_request_hash!f cart_request_hash!f authority_sha256 evidence_sha256 operator_ref recorded_at
reap_webhook_events: event_id event_type card_id=k received_at
reco_employee_feedback_events: id anchor_product_id block candidate_product_id candidate_name feedback_type wrong_block_target reason_tags was_exploration_slot rank_position pipeline_version models request_id session_id=f suggestion_id llm_suggested_label llm_confidence timestamp_ms received_at created_at
reco_label_suggestions: id anchor_product_id block candidate_product_id suggested_label wrong_block_target confidence rationale_user_visible=x flags model_name prompt_version input_hash=f request_id session_id=f snapshot=x created_at updated_at
reco_recall_pool_cache: cache_key step_family lang catalog_surface planner_mode candidate_count payload refreshed_at
refund_records: refund_id order_id merchant_id amount currency reason=x source status platform_type platform_refund_id platform_sync_status psp_type psp_refund_id raw_payload=x created_by error_message=x idempotency_key created_at processed_at
refund_retry_queue: id refund_id retry_count max_retries next_retry_at last_error=x created_at updated_at
relationship_candidate_labels: id edge_id anchor_type anchor_ref anchor_snapshot candidate_product_ref candidate_snapshot relation_type display_label market vertical category_taxonomy use_case label_state score_total score_breakdown price_evidence source_refs evidence_grade why_candidate tradeoffs watchouts human_review reason_flags source_report provenance reviewed_at last_verified_at expires_at created_at updated_at prefilter_reasons review_priority
relationship_graph_anchor_attempts: anchor_ref market vertical last_attempt_at
relationship_graph_routine_runs: run_id run_kind trigger parent_run_id routine_run_id market status dry_run apply_sync apply_build apply_review cutoff selector_updated_since selector_sources selector_limit affected_count anchor_count edge_count rejected_count reviewed_count approved_count review_rejected_count applied_count serving_total_rows serving_safe_rows serving_suppressed_rows serving_suppressed_pct db_lock_requested db_lock_acquired failed_step out_dir summary_path summary generated_at completed_at created_at updated_at
relgraph_reviewed_ingredient_evidence: evidence_id identity_key product_key pivota_signature_id product_id source_product_id merchant_id platform market variant_title variant_detail_label ingredient_text formula_sha256 raw_source_sha256 source_url source_observed_at proof created_at
relgraph_reviewed_seller_evidence: evidence_id identity_key source_observed_at source_url proof created_at
report_projections: projection_id audit_run_id merchant_id audience payload_jsonb builder_version built_at
retailer_ingest_jobs: id domain brand options scope_key status priority next_run_at attempts max_attempts lease_until last_run_id status_reason source approved_by approved_at created_at updated_at
retailer_ingest_runs: id job_id stage outcome image_sha execution crawl plan checks flags applied readback error started_at finished_at
retailer_offer_identity_review: id retailer_product_key retailer_offer_id retailer_domain brand brand_core title title_core candidate_product_key candidate_content_key candidate_title jaccard_score status created_at updated_at
return_records: id merchant_id source source_return_id order_id platform_order_id status_raw status refund_status_raw items_json=xa raw_payload=x created_at updated_at
revenue_matching_logs: actual_commission_rate agent_expected_rate agent_id agent_minimum_rate id match_source match_status matched_at merchant_id merchant_offered_rate metadata order_id platform_default_used routing_log_id
review_featured: id group_id review_id rank score reason_tags generated_at is_pinned
review_group: id group_type group_key confidence status created_by created_by_employee_id featured_frozen created_at updated_at
review_group_membership: id group_id product_key sku_key merchant_id platform platform_product_id variant_id match_type evidence=x confidence status created_by created_by_employee_id created_at updated_at
review_interactions: id review_id user_id type value created_at
review_replies: id review_id replier_type replier_id body created_at
reviews_invitation_send_jobs: id merchant_id order_id send_at status attempts last_attempt_at sent_at sendgrid_message_id last_error=x created_at updated_at
reviews_invitation_shortlinks: id code=l merchant_id order_id invitation_token=l expires_at created_at
routing_logs: id merchant_id agent_id order_id considered_psps chosen_psp decision_trace merchant_rules_applied agent_rules_applied conflict_detected resolution_method execution_time_ms created_at resolved_by revenue_calculated
routing_migration_log: id migration_type old_table new_table records_migrated migration_date notes
routing_policies: id owner_type owner_id policy is_active priority created_by created_at updated_at
saved_card_reviews: agent_id card_handle!k currency decided_at expires_at facts_digest!f issued_at offer_digest!f owner_hash!f privacy_version purchase_id!f rail_purchase_id!f review_id!f session_hash!f status terms_version total_minor
sandbox_agent_links: created_at id prod_agent_id sandbox_agent_id status unlinked_at user_id
sandbox_agent_owners: agent_id created_at owner_ref
scheduler_job_slots: job_id slot_date attempts first_started_at last_started_at completed_at
schema_migrations: id applied_at
schema_seeds: id applied_at
seed_data_proposals: id seed_id external_product_id proposer source proposed_seed_data audit_summary quality_score status decision_reason field_decisions proposed_at reviewed_at merged_at notes
seller_admission_seller_clears: id selling_domain cleared_by cleared_by_email reason owner_go_ref record_ids cleared_at
seller_admission_settings: admission_mode cutoff_at id marking updated_at updated_by trust_exclusion_on_since
seller_admissions: brand_key checks_stage covered_merchant_ids created_at decided_at decision_token_sha256 evidence expires_at held_at held_by held_reason id market origin owner_go_ref reviewer selling_domain tier updated_at withdraw_owner_go_ref withdraw_reason withdrawn_at withdrawn_by
seller_exclusion_backmark_runs: admission_id last_key pass rows_changed rows_scanned started_at status table_name updated_at
seller_exclusion_remark_queue: enqueued_at product_key
seller_feedback: id merchant_id order_ref=f rating_overall dims_json=x body=x status created_at updated_at
seller_proof_lifts: id canonical_domain market blocked_code reason lifted_by lifted_at
seller_proof_orders: purchase_id canonical_domain market trial_open counted_good hold_code settled_at created_at updated_at
seller_proof_state: canonical_domain market state good_orders blocked_code blocked_at created_at updated_at
service_booking_notifications_outbox: outbox_id booking_id provider_id channel payload=x status attempt_count last_attempted_at last_error=x sent_at ops_acknowledged_at ops_acknowledged_by metadata=x created_at updated_at
service_bookings: booking_id listing_id provider_id user_id requested_slot alternate_slots=p status deposit_cents deposit_currency deposit_payment_intent=k contact_email=c contact_phone=c notes=x provider_notified_at provider_confirmed_at provider_rejected_at cancelled_at expires_at metadata=x created_at updated_at
service_listings: listing_id provider_id service_type title description price_cents currency duration_minutes requires_consult instructions status metadata created_at updated_at
service_providers: provider_id source source_external_id name display_name website_url email phone address_line1 address_line2 city region postal_code country_code geo_lat geo_lng timezone categories hours photos rating rating_count status metadata created_at updated_at
settlement_files: id channel_partner_id calendar_month generated_at subscription_share_cents credit_overage_share_cents gmv_share_cents clawback_cents net_before_carryover_cents carryover_applied_cents transfer_amount_cents carryover_forward_cents source_snapshot_ids_jsonb transfer_status stripe_transfer_id stripe_transfer_error transferred_at metadata created_at updated_at
settlement_rules: id status merchant_id platform market psp charge_currency settlement_currency psp_fee_bps psp_fee_fixed platform_fee_bps platform_fee_fixed fx_rate fx_rate_as_of fx_spread_bps notes created_by created_at updated_at
settlement_snapshots: id billing_run_id channel_partner_id snapshot_payload_jsonb computed_comp_cents subsidy_cap_remaining_at_snapshot created_at settled_at settled_via_file_id
shop_account_claims: shop_sub_hash!f pivota_account_id claimed_at
shop_account_links: link_id pivota_account_id agent_client_id shop_sub_hash=fh claimed_sub_hash=f scope refresh_token_ct=t link_generation refresh_lease_until status status_reason connected_at last_refreshed_at revoked_at updated_at
shop_browse_history_events: id user_id product_id merchant_id title price currency image_url=l description brand category product_type viewed_at created_at
shop_checkouts: checkout_id_hash pivota_account_id agent_client_id link_id shop_domain market click_id shown_totals=x contact_consent_at mandate_hash=fh completion_attempted_at outcome order_ref_hash=fh created_at updated_at
shop_link_attempts: attempt_id ticket_hash state_hash=t pivota_account_id agent_client_id code_verifier_ct=t nonce_hash=t created_at expires_at connect_clicked_at consumed_at outcome
shop_login_otps: id channel email_normalized=c phone=c otp_code=f ip_address=c created_at expires_at consumed_at attempt_count max_attempts
shop_pay_purchases: id agent_id agent_user_ref_hash=f state merchant_domain checkout_url=l product_key product_name variant_title quantity market currency our_price_minor consent_version store_checkout_id=l store_total_minor store_shipping_minor store_tax_minor pay_confirmed_at pay_total_minor pay_currency pay_instrument_label=k pay_checkout_fingerprint pay_terms_version complete_started_at buyer_action_kind buyer_action_url=l buyer_action_expires_at merchant_order_id merchant_order_status_url=l refusal_reason last_error_code buyer_token_ciphertext=t buyer_token_expires_at attempts next_poll_at claimed_by claimed_at created_at updated_at state_entered_at terminal_at
shop_pay_rail_stops: stop_id scope stop_trigger reason purchase_id stopped_by created_at cleared_at cleared_by clear_note
shop_pay_rail_worker_heartbeat: id ticked_at
shop_user_memberships: id user_id merchant_id role permissions created_at updated_at
shop_user_passwords: user_id password_hash=t created_at updated_at
shop_users: id email=c email_normalized=c phone=c primary_role is_guest created_at updated_at email_verified_at
shopify_gdpr_requests: id merchant_id shop_domain topic shopify_request=x status resolution=x received_at resolved_at
shopify_install_tokens: jti_sha256 merchant_id shop_domain created_at expires_at used_at used_request_id
shopify_oauth_states: state_sha256 merchant_id shop_domain created_at expires_at used_at install_source return_to host
shopify_order_poc_log: id onboarding_id request_hash=f platform_product_id variant_id quantity buyer_email=c shopify_order_id shopify_order_name=x shopify_order_url=l raw_order=x created_at
shopify_store_claim_tokens: jti_sha256 merchant_id shop_domain created_at expires_at used_at
shopping_briefs: brief_id schema_version agent_id vertical market locale currency raw_intent=x brief_json=x status created_at updated_at
startup_sql_migrations: filename checksum applied_at
store_support_contacts: store_host email email_domain email_role email_page page_url checked_at tried_at outcome withheld_at
stripe_events: id event_id event_type payload_jsonb=x processed_at status error=x received_at created_at updated_at
subscription_plans: id name stripe_price_id price_cents tier_level monthly_credit_allowance features_json status created_at updated_at stripe_mode
surface_click_events: click_id merchant_id interaction_id surface commerce_surface canonical_product_id canonical_variant_id prompt_cluster rule_id job_id session_id=f source_channel source_family query_source agent_id protocol_name llm_provider llm_model caller_id destination_url=l dest_domain impression_count click_count first_impression_at last_impression_at first_click_at last_click_at user_agent=c ip=c context=x issued_at discount_code discount_carried created_at updated_at
surface_listing_errors: error_id listing_id merchant_id surface listing_key error_code error_message payload created_at
surface_listing_receipts: receipt_id listing_id merchant_id surface listing_key status payload created_at
surface_listing_states: listing_id merchant_id interaction_id surface listing_key canonical_product_id canonical_variant_id status last_exported_at last_indexed_at last_tradeable_at latest_receipt_id latest_error_id metadata created_at updated_at
taxonomy_view: view_id market status created_at updated_at
taxonomy_view_category: view_id category_id visibility_override priority_override image_override display_name_override synonyms_override
tierb_cart_link_eligibility: id shop_domain market verdict retryable variant_id variant_source product_title price_text detail checkout_country checked_at last_attempt_at last_error_code verdict_changed_at previous_verdict consecutive_same created_at
transactions: id order_id merchant_id amount currency status psp psp_txn_id created_at meta=x
ucp_checkout_sessions: id merchant_id status request_json=x request_hash=f idempotency_key continue_url=l order_id created_at updated_at ui_json=x seller_name seller_domain billing_descriptor platform_profile_url order_webhook_url
ucp_feed_merchants: source feed snapshot_id merchant_id name seller_domain
ucp_feed_polls: source contract mode next_at validators last_success last_status last_counts updated_at
ucp_feed_records: source feed snapshot_id market currency merchant_id seller_domain product_id variant_ids gtins title description body prices_kept
ucp_feed_snapshots: source feed merchant_feed active snapshot_id generated_at context format manifest_hash market currency record_count skipped cleanup_ids published_at
ucp_order_webhook_deliveries: id checkout_id merchant_id webhook_url payload_json=x payload_hash=f status attempt_count next_attempt_at last_error=x created_at updated_at sent_at
ugc_question_replies: id question_id user_id body=x risk_flags=x status created_at
ugc_questions: id user_id subject_type subject_id question=x risk_flags=x status created_at
user_subscriptions: id merchant_id plan_id stripe_subscription_id status started_at current_period_start current_period_end cancel_at_period_end canceled_at created_at updated_at
users: id email=c password_hash=t full_name=c role merchant_id active created_at updated_at last_login permissions
verification_runs: verify_id audit_run_id merchant_id product_key execution_route_id verifier_id status evidence_jsonb error_message last_checked_at created_at completed_at claimed_by_worker claimed_until retry_count max_retries not_before idempotency_key
vic_authorizations: agent_id authorization_id!f authorization_ref!f card_ref!f consent_digest!f created_at currency expires_at issued_minor limit_minor merchant owner_hash!f reserved_minor state updated_at
vic_operations: amount_minor authorization_id!f challenge_ref!f created_at credential_ref!f facts_digest!f kind operation_id!f purchase_id!f rail_purchase_id!f review_expires_at review_id!f status updated_at
vic_provider_journal: authorization_id!f challenge_alias!f challenge_cipher!l challenge_expires_at created_at credential_alias!f grant_alias!f kind member_id!f method_id!f observed operation_id!f passkey_seen_at pending_seen_at provider_id reference!f root_token_id!f state token_id!f updated_at
wallet_verification_logs: log_id wallet_id verification_method result details created_at
webhook_events: id event_id event_type psp_type order_id reference=f payload=x headers=x status processed_at error_message=x signature_verified signature_header=t retry_count last_retry_at received_at created_at updated_at
webhook_outbox: id event_type payload=x webhook_url merchant_id status attempts max_attempts next_attempt_at last_attempt_at last_error=x response_status response_body=x request_id checkout_session_id order_id created_at completed_at
woo_checkout_link_proofs: card_available checked_at created_at currency price_minor product_key product_type shop_host sku_key updated_at verdict woo_product_id
writer_audit_log: id writer_name batch_id dry_run_report_hash applied_rows skipped_rows reasons actor applied_at
x402_exchange_rates: id snapshot_id base_currency rates provider created_at expires_at
x402_transactions: id transaction_id order_id agent_id merchant_id amount currency authorization_code=t wallet_network wallet_address=c tx_hash=f status created_at updated_at metadata=x product_id confirmed_at
"""

REGISTRY = parse_registry(_REGISTRY_TEXT)


async def _stoppable(argv: Sequence[str]) -> int:
    """`main`, with SIGTERM turned into a cancellation, so that a stopped job still says what it knows."""
    loop = asyncio.get_running_loop()
    # The default handlers print an exception's text.
    loop.set_exception_handler(lambda _loop, _context: None)
    task = asyncio.ensure_future(main(argv))
    loop.add_signal_handler(signal.SIGTERM, task.cancel)
    return await task


def run(argv: Sequence[str]) -> int:
    sys.unraisablehook = lambda _unraisable: None
    try:
        return asyncio.run(_stoppable(argv))
    except BaseException as exc:  # noqa: BLE001 — stopped before `main` could answer
        print(f"ABORT: stopped ({type(exc).__name__}); UNKNOWN whether anything was written: run census")
        return EXIT_ABORT


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
