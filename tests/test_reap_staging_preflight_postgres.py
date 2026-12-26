"""scripts/ops/reap_staging_preflight.py on a real Postgres, over the schema this repo builds.

Builds a private database (metadata, main.py's startup DDL, every migration, the services' own DDL), puts one
row with a value in EVERY marked column into it, and drives the real `main`: the census must name every
column, the scrub must clear every one that may change, and nothing held may move.
"""

from __future__ import annotations

import importlib.util
import os
import re
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, List, Sequence
from urllib.parse import urlsplit, urlunsplit

import pytest
import pytest_asyncio

from tests.sandbox_test_addresses import STAGING_DB_IP

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
pytestmark = [
    pytest.mark.skipif(
        not DATABASE_URL.startswith(("postgresql://", "postgres://")),
        reason="needs a Postgres DATABASE_URL — production-dialect gate",
    ),
]
#: One loop, so one connection: planning 141 wide tables for the first time costs a connection about as much as
#: everything a test then does with them. On each async test rather than in `pytestmark`: some tests are not async.
on_one_loop = pytest.mark.asyncio(loop_scope="module")

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "ops" / "reap_staging_preflight.py"
_spec = importlib.util.spec_from_file_location("reap_staging_preflight_pg", SCRIPT)
P = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(P)

BUYER = "BUYERSECRET"
GATE_DB = f"staging_preflight_{os.getpid()}_test"


def _url(name: str) -> str:
    return urlunsplit(urlsplit(DATABASE_URL.replace("+asyncpg", ""))._replace(path=f"/{name}"))


def _build_schema(url: str) -> None:
    import ast
    import importlib
    import pkgutil
    import re

    import psycopg2
    from sqlalchemy import create_engine

    import test_repo_sql_prepare_postgres as gate

    for mod in pkgutil.iter_modules([str(REPO / "db")]):
        if mod.name != "migrations":
            try:
                importlib.import_module(f"db.{mod.name}")
            except Exception:  # noqa: BLE001 — a module that will not import owns no tables
                pass
    from db.database import metadata

    engine = create_engine(url, future=True)
    metadata.create_all(engine, checkfirst=True)
    engine.dispose()
    raw = psycopg2.connect(url)
    raw.autocommit = True
    raw.set_client_encoding("UTF8")

    def attempt(sql: str) -> None:
        with raw.cursor() as cur:
            try:
                cur.execute(sql)
            except psycopg2.Error:
                pass  # costs coverage here; the static test reads the DDL text itself

    for ddl in gate._startup_ddl():
        attempt(ddl)
    gate._apply_migrations(raw)
    create = re.compile(r"\s*CREATE TABLE IF NOT EXISTS", re.I)
    for path in sorted(p for d in ("services", "mvp", "readiness", "routes") for p in (REPO / d).rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and create.match(node.value):
                if "AUTOINCREMENT" not in node.value.upper():
                    attempt(node.value)
    # The gateway's money ledger lives in the same database (its migration 052).
    attempt("CREATE TABLE commerce_kv (ns text NOT NULL, k text NOT NULL, v jsonb NOT NULL, expires_at timestamptz, "
            "created_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (ns, k))")
    # `users` allows staff roles only, so here none of its rows could be a buyer's: try one that is.
    attempt("ALTER TABLE users DROP CONSTRAINT users_role_check")
    raw.close()


#: What the built schema has and the registry does not. One test fails on it and says what to do; for the rest of
#: the module it is taken as listed, so that one missing line is one failure and not all of them.
UNLISTED: List[str] = []


def _list_the_unlisted(url: str) -> None:
    import asyncio

    import asyncpg

    async def read():
        conn = await asyncpg.connect(url)
        try:
            return await P.live_schema(conn)
        finally:
            await conn.close()

    schema = asyncio.run(read())
    UNLISTED.extend(P.unknown(schema, P.REGISTRY))
    for name in UNLISTED:
        kind, _, what = name.partition(" ")
        table, _, column = what.partition(".")
        if kind == "table":
            P.REGISTRY[table] = {c: None for c in schema[table]}
        else:
            P.REGISTRY[table][column] = None


#: The tables with a foreign key, and the cleared columns that are part of one, read before the keys are dropped.
FK_TABLES: set = set()
FK_MARKED: List[str] = []


def _drop_foreign_keys(url: str) -> None:
    """A test row has no parents, and Postgres re-checks the key of a row its own transaction inserted. Which
    marked columns a key really covers is recorded first."""
    import psycopg2

    raw = psycopg2.connect(url)
    raw.autocommit = True
    with raw.cursor() as cur:
        cur.execute("SELECT c.conrelid::regclass::text, c.conname, a.attname, c.confrelid::regclass::text, f.attname "
                    "FROM pg_constraint c JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey) "
                    "JOIN pg_attribute f ON f.attrelid = c.confrelid AND f.attnum = ANY (c.confkey) "
                    "WHERE c.contype = 'f'")
        rows = cur.fetchall()
        assert len(rows) > 50, len(rows)
        FK_TABLES.update(row[0] for row in rows)
        for table, _, column, parent, parent_column in rows:
            for t, c in ((table, column), (parent, parent_column)):
                mark = P.REGISTRY.get(t, {}).get(c)
                if mark is not None and not mark.held:
                    FK_MARKED.append(f"{t}.{c}")
        for table, name in {(r[0], r[1]) for r in rows}:
            cur.execute(f'ALTER TABLE {table} DROP CONSTRAINT "{name}"')
    raw.close()


@pytest.fixture(scope="module")
def gate_db():
    import psycopg2

    admin = psycopg2.connect(_url(urlsplit(DATABASE_URL).path.lstrip("/")))
    admin.autocommit = True
    with admin.cursor() as cur:
        cur.execute(f'DROP DATABASE IF EXISTS "{GATE_DB}"')
        cur.execute(f'CREATE DATABASE "{GATE_DB}"')
    try:
        _build_schema(_url(GATE_DB))
        _drop_foreign_keys(_url(GATE_DB))
        _list_the_unlisted(_url(GATE_DB))
        yield GATE_DB
    finally:
        with admin.cursor() as cur:
            cur.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                        "WHERE datname = %s AND pid <> pg_backend_pid()", (GATE_DB,))
            cur.execute(f'DROP DATABASE IF EXISTS "{GATE_DB}"')
        admin.close()


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def warm(gate_db):
    """The module's one long-lived connection. Its statement cache takes the sweep's long statements too."""
    import asyncpg

    conn = await asyncpg.connect(_url(gate_db), max_cacheable_statement_size=0, statement_cache_size=2000)
    yield conn
    await conn.close()


@pytest_asyncio.fixture(loop_scope="module")
async def db(warm):
    """That connection in a transaction that is rolled back: DDL included, so every test starts from the same
    schema. `main` runs on this connection, where its own transaction is a savepoint."""
    tx = warm.transaction()
    await tx.start()
    try:
        yield warm
    finally:
        await tx.rollback()


def _two_databases() -> str:
    """The tool's own statement, over two databases: measuring every one a developer's server has takes longer
    than the rest of a test."""
    sql = P._LIVE_DATABASES.replace(" ORDER BY 1", f" WHERE datname IN ('{GATE_DB}', 'postgres') ORDER BY 1")
    assert sql != P._LIVE_DATABASES
    return sql


async def _staging() -> str:
    return "pivota-staging"


class _Shared:
    """What `main` is handed: the test's connection. A failed read is undone, as it is outside a transaction."""

    def __init__(self, conn, known_only, real_marker=False):
        self.conn = conn
        self.known_only = known_only
        self.real_marker = real_marker

    async def fetch(self, sql, *args):
        if sql == P._LIVE_DATABASES and not self.known_only:
            return [{"name": "pivota", "bytes": 1}]  # the test server's databases come and go with other runs
        return await self.conn.fetch(_two_databases() if sql == P._LIVE_DATABASES else sql, *args)

    async def fetchval(self, sql, *args):
        if "pg_roles" in sql and not self.real_marker:
            return 1  # a role belongs to the whole server, which tests share: proven on its own, below
        return await self.conn.fetchval(sql, *args)

    async def execute(self, sql, *args):
        if sql.startswith("SET SESSION CHARACTERISTICS"):
            return "SET"  # proven on its own connection, below
        return await self.conn.execute(sql, *args)

    def transaction(self, **_kw):
        return self.conn.transaction()  # a savepoint: the isolation is proven on separate connections, below

    async def close(self, timeout=None):
        await self.conn.execute("RESET ROLE; RESET row_security")


_STAGING_ENV = {"PIVOTA_ENV": "staging",
                "DATABASE_URL": "postgresql://u:pw" + chr(64) + f"{STAGING_DB_IP}:5432/{GATE_DB}",
                "EXPECTED_DB_PRIVATE_HOST": STAGING_DB_IP, "EXPECTED_DB_NAME": GATE_DB}


@contextmanager
def _only(*tables: str):
    """Count and clear these tables only: a test about one table does not need the other 140. The catalog, the live
    rows, the holds, the locks and everything else of the program run whole. No tables: all of them."""
    real = P.make_plans
    if tables:
        P.make_plans = lambda *a, **k: [plan for plan in real(*a, **k) if plan.table in tables]
    try:
        yield
    finally:
        P.make_plans = real


async def _run(conn, *argv: str, only: Sequence[str] = (), role: str = "", known_only: bool = False, real_marker: bool = False):
    lines: List[str] = []

    async def connect(**_kw):
        if role:
            await conn.execute(f'SET ROLE "{role}"')
        return _Shared(conn, known_only, real_marker)

    with _only(*only):
        code = await P.main(list(argv), _STAGING_ENV, connect=connect, expected_db=GATE_DB,
                            project_id=_staging, out=lines.append)
    return code, lines


#: Values a CHECK needs, and for a row nothing would act on and no hold covers, by (table, column). Everything
#: else is generated from the column's type.
VALUES: Dict[Any, Any] = {
    ("product_reviews", "source_type"): "'buyer'",
    ("reap_agentic_purchases", "item_source"): "'cart_link'",
    ("reap_checkout_dispatch_resolution_audit", "decision_seq"): "1",
    ("reap_checkout_dispatch_resolution_audit", "reap_checkout_id"): "'co_1'",
    ("reap_checkout_dispatch_resolution_audit", "checkout_id_source"): "'journal_observed'",
    ("reap_checkout_dispatch_resolution_audit", "resolved_state"): "'awaiting_approval'",
    ("a2a_rail_purchases", "state"): "'completed'", ("reap_agentic_purchases", "state"): "'completed'",
    # A live row, so the token the filler writes is allowed (an ended row holds none) and the scrub ends it first.
    # Named, since 316's terminal CHECK also lists states and the first word of a list would be 'completed'.
    ("shop_pay_purchases", "state"): "'opened'",
    ("reap_agentic_enrollments", "status"): "'dead'",
    # 320's CHECK wants a grant's interval to end after it starts.
    ("offer_graph_grants", "valid_until"): "now() + interval '1 day'",
    # 322 keeps a credential on an issued operation or a challenge on a waiting one, never both.
    ("vic_authorizations", "state"): "'active'", ("vic_authorizations", "currency"): "'USD'",
    ("vic_authorizations", "expires_at"): "1000", ("vic_authorizations", "limit_minor"): "5000",
    ("vic_authorizations", "consent_digest"): "md5(random()::text) || md5(random()::text)",
    ("vic_operations", "amount_minor"): "2500",
    ("vic_operations", "kind"): "'draw'", ("vic_operations", "status"): "'issued'",
    ("vic_operations", "review_expires_at"): "100", ("vic_operations", "challenge_ref"): "NULL",
    # 324: a verified draw's row. A draw names its root and reference, holds no grant/challenge alias or link.
    ("vic_provider_journal", "kind"): "'draw'", ("vic_provider_journal", "state"): "'verified'",
    ("vic_provider_journal", "observed"): "'ACTIVE'", ("vic_provider_journal", "grant_alias"): "NULL",
    ("vic_provider_journal", "challenge_alias"): "NULL", ("vic_provider_journal", "challenge_cipher"): "NULL",
    ("vic_provider_journal", "challenge_expires_at"): "NULL", ("vic_provider_journal", "pending_seen_at"): "NULL",
    ("vic_provider_journal", "passkey_seen_at"): "NULL",
    ("acp_checkout_sessions", "status"): "'completed'", ("acp_delegate_allowances", "used"): "true",
    ("agent_issued_cards", "status"): "'revoked'", ("agent_purchase_events", "status"): "'handed_over'",
    ("agent_webhook_deliveries", "status"): "'delivered'", ("authorization_tokens", "used_at"): "now()",
    ("card_rail_outcomes", "outcome"): "'failed'", ("card_rail_outcomes", "failure_reason"): "NULL",
    ("delegate_tokens", "used"): "true", ("mandates", "status"): "'revoked'",
    ("merchant_order_sync_jobs", "status"): "'done'", ("merchant_webhook_deliveries", "status"): "'delivered'",
    ("orders", "payment_status"): "'paid'", ("payment_attempts", "status"): "'succeeded'",
    ("payments", "status"): "'succeeded'", ("refund_records", "status"): "'completed'",
    ("refund_retry_queue", "retry_count"): "3", ("refund_retry_queue", "max_retries"): "3",
    ("reviews_invitation_send_jobs", "status"): "'sent'", ("webhook_outbox", "status"): "'completed'",
    # 327: fixed-width ids and keys, an approval that is all six facts, a store placed only with its limit and that
    # limit's proof, and a proof of one kind the check admits.
    ("agent_product_baskets", "basket_id"): "'bsk_' || substr(md5(random()::text), 1, 24)",
    ("agent_product_baskets", "agent_user_ref_hash"): "md5(random()::text) || md5(random()::text)",
    ("agent_product_baskets", "line_set_digest"): "md5(random()::text) || md5(random()::text)",
    ("agent_product_baskets", "display_hash"): "md5(random()::text) || md5(random()::text)",
    ("agent_product_baskets", "phase"): "'finished'", ("agent_product_baskets", "version"): "1",
    ("agent_product_baskets", "store_count"): "1", ("agent_product_baskets", "approved_at"): "1",
    ("agent_product_baskets", "approval_expires_at"): "1801", ("agent_product_baskets", "total_limit_minor"): "4160",
    ("agent_product_baskets", "consent_version"): "'agenpaz-basket-v1'", ("agent_product_baskets", "created_at"): "1",
    ("agent_product_baskets", "updated_at"): "1", ("agent_product_baskets", "expires_at"): "301",
    ("agent_product_basket_stores", "idempotency_key"): "'bpk_' || substr(md5(random()::text) || md5(random()::text), 1, 36)",
    ("agent_product_basket_stores", "purchase_id"): "'ap_' || substr(md5(random()::text), 1, 24)",
    ("agent_product_basket_stores", "store_no"): "1", ("agent_product_basket_stores", "state"): "'placed'",
    ("agent_product_basket_stores", "version"): "1", ("agent_product_basket_stores", "limit_minor"): "2240",
    ("agent_product_basket_stores", "limit_approved_at"): "1", ("agent_product_basket_stores", "updated_at"): "1",
    ("agent_product_basket_stores", "reason"): "NULL", ("agent_product_basket_stores", "asked_minor"): "NULL",
    ("agent_product_basket_stores", "limit_presence_ref"): "'vpk_' || substr(md5(random()::text), 1, 24)",
    ("agent_product_basket_proofs", "presence_ref"): "'vpk_' || substr(md5(random()::text), 1, 24)",
    ("agent_product_basket_proofs", "basket_id"): "'bsk_' || substr(md5(random()::text), 1, 24)",
    ("agent_product_basket_proofs", "store_no"): "1", ("agent_product_basket_proofs", "kind"): "'card_passkey'",
    ("agent_product_basket_proofs", "limit_minor"): "4160", ("agent_product_basket_proofs", "created_at"): "1",
    # 325: fixed-width ids, an approval that is all four facts, and a purchase id only on a started/closed row.
    ("agent_product_selections", "selection_id"): "'sel_' || substr(md5(random()::text), 1, 24)",
    ("agent_product_selections", "agent_user_ref_hash"): "md5(random()::text) || md5(random()::text)",
    ("agent_product_selections", "display_hash"): "md5(random()::text) || md5(random()::text)",
    ("agent_product_selections", "idempotency_key"): "'psk_' || substr(md5(random()::text) || md5(random()::text), 1, 36)",
    ("agent_product_selections", "purchase_id"): "'pp_' || substr(md5(random()::text), 1, 24)",
    ("agent_product_selections", "phase"): "'closed'", ("agent_product_selections", "version"): "1",
    ("agent_product_selections", "approved_at"): "1", ("agent_product_selections", "approved_variant_id"): "'101'",
    ("agent_product_selections", "approved_unit_minor"): "2800", ("agent_product_selections", "created_at"): "1",
    ("agent_product_selections", "updated_at"): "1", ("agent_product_selections", "expires_at"): "301",
    # 321 requires expiry after issue, and no decision time on a pending review.
    ("saved_card_reviews", "issued_at"): "1", ("saved_card_reviews", "expires_at"): "301",
    ("saved_card_reviews", "currency"): "'USD'", ("saved_card_reviews", "status"): "'pending'",
    ("shop_login_otps", "consumed_at"): "now()", ("x402_transactions", "status"): "'settled'",
    ("shop_account_links", "status"): "'revoked'", ("shop_account_links", "revoked_at"): "now()",
    ("shop_account_links", "refresh_token_ct"): "NULL", ("shop_account_links", "claimed_sub_hash"): "NULL",
    ("shop_link_attempts", "state_hash"): "NULL", ("shop_link_attempts", "code_verifier_ct"): "NULL",
    ("shop_link_attempts", "nonce_hash"): "NULL", ("shop_link_attempts", "consumed_at"): "now()",
    ("shop_link_attempts", "expires_at"): "now() + interval '1 hour'", ("shop_checkouts", "outcome"): "'canceled'",
    ("employee_shopify_orders", "shopify_order_id"): "'123'", ("employee_shopify_orders", "store_id"): "'st_1'",
    ("employee_shopify_orders", "line_items"): f"""'[{{"name": "{BUYER}"}}]'""",
    ("password_reset_tokens", "portal"): "'customer'", ("users", "role"): "'customer'",
    ("ap2_transactions", "status"): "'refunded'", ("transactions", "status"): "'paid'",
    ("stripe_events", "status"): "'processed'", ("webhook_events", "status"): "'processed'",
    ("checkout_sessions", "status"): "'completed'", ("readiness_checkout_sessions", "status"): "'state_synced'",
    ("after_sales_cases", "status"): "'closed'", ("return_records", "status"): "'closed'",
    ("dispute_records", "status"): "'won'", ("catalog_sync_events", "status"): "'processed'", ("password_reset_tokens", "used"): "true",
    ("buyer_save_challenges", "redeemed_at"): "now()",
    # Migration 308's CHECKs: hex hashes (the file's one UNIQUE), an operator handle, an https origin.
    # Its from_code CHECK is 341's pattern, which gives no word to copy: a real code.
    ("a2a_rail_held_wait_close_audit", "from_code"): "'bound_sent:0:ask1:outcome_unknown:worker_error'",
    ("a2a_rail_held_wait_close_audit", "evidence_file_sha256"): "md5(random()::text) || md5(random()::text)",
    ("a2a_rail_held_wait_close_audit", "evidence_sha256"): "md5(random()::text) || md5(random()::text)",
    ("a2a_rail_held_wait_close_audit", "operator_ref"): "'op-' || substr(md5(random()::text), 1, 8)",
    ("a2a_rail_held_wait_close_audit", "provider_origin"): "'https://provider.example'",
    # Migration 340's CHECKs: an ending whole (state, code and its attestations), a total inside the approved one.
    ("a2a_rail_held_order_finish_audit", "evidence_file_sha256"): "md5(random()::text) || md5(random()::text)",
    ("a2a_rail_held_order_finish_audit", "evidence_sha256"): "md5(random()::text) || md5(random()::text)",
    ("a2a_rail_held_order_finish_audit", "operator_ref"): "'op-' || substr(md5(random()::text), 1, 8)",
    ("a2a_rail_held_order_finish_audit", "provider_origin"): "'https://provider.example'",
    ("a2a_rail_held_order_finish_audit", "resolved_state"): "'completed'",
    ("a2a_rail_held_order_finish_audit", "resolution_code"): "'operator_confirmed_paid'",
    ("a2a_rail_held_order_finish_audit", "attests_right_item"): "true",
    ("a2a_rail_held_order_finish_audit", "attests_paid"): "true",
    ("a2a_rail_held_order_finish_audit", "attests_refunded_in_full"): "false",
    ("a2a_rail_held_order_finish_audit", "store_domain"): "'store.example'",
    ("a2a_rail_held_order_finish_audit", "store_order_number"): "substr(md5(random()::text), 1, 12)",
    ("a2a_rail_held_order_finish_audit", "order_total_minor"): "2198",
    ("a2a_rail_held_order_finish_audit", "approved_total_minor"): "2500",
    ("a2a_rail_held_order_finish_audit", "currency"): "'USD'",
    ("mcp_open_discovery_clients", "client_id"): "'mcpd_' || md5(random()::text)",
    ("mcp_open_discovery_clients", "client_secret_hash"): "repeat('a',64)",
    ("mcp_open_discovery_clients", "token_endpoint_auth_method"): "'client_secret_post'",
    ("mcp_open_discovery_clients", "redirect_uris"): """'["https://client.example/callback"]'""",
    ("mcp_oauth_admission", "entry_id"): "DEFAULT",
    ("mcp_open_discovery_quotas", "quota_id"): "DEFAULT",
    ("mcp_open_discovery_quotas", "bucket"): "md5(random()::text) || md5(random()::text)",
    ("mcp_open_discovery_quotas", "hits"): "1",
    # 337: shipment rows require typed purchase IDs, 64-hex digests and nonempty JSON arrays.
    # Keep the buyer marker inside the arrays so a leaked held value still fails the census.
    ("agenpaz_shipment_bindings", "purchase_id"): "'pp_' || substr(md5(random()::text), 1, 24)",
    ("agenpaz_shipment_bindings", "rail_purchase_id"): "'ap_' || substr(md5(random()::text), 1, 24)",
    ("agenpaz_shipment_bindings", "external_digest"): "md5(random()::text) || md5(random()::text)",
    ("agenpaz_shipment_bindings", "manifest"): f"""'[{{"key": "{BUYER}", "units": 1}}]'""",
    ("agenpaz_shipment_events", "event_digest"): "md5(random()::text) || md5(random()::text)",
    ("agenpaz_shipment_events", "packages"): f"""'[{{"carrier": "{BUYER}"}}]'""",
}


async def _fill(conn, table: str, **override: Any) -> None:
    """One row with a value in every marked column. Triggers and foreign keys are off for the INSERT only."""
    columns = await conn.fetch(
        "SELECT a.attname AS name, t.typname::text AS typ, t.typcategory::text AS cat, a.attnotnull AS nn, "
        "a.atthasdef AS def, a.atttypmod AS mod, a.attgenerated::text AS gen FROM pg_attribute a "
        "JOIN pg_type t ON t.oid = a.atttypid "
        "WHERE a.attrelid = to_regclass($1) AND a.attnum > 0 AND NOT a.attisdropped",
        f'public."{table}"')
    marks = P.REGISTRY[table]
    # A column a CHECK limits to a list of words, or to one word, gets the first of them.
    words: Dict[str, str] = {}
    for row in await conn.fetch(
            "SELECT pg_get_constraintdef(oid) AS d FROM pg_constraint WHERE contype = 'c' "
            "AND conrelid = to_regclass($1)", f'public."{table}"'):
        found = re.match(r"CHECK \(+(\w+)\)*(?:::text)?\)* (?:= ANY \(+ARRAY\[|= )'([^']*)'", row["d"])
        if found:
            words[found.group(1)] = f"'{found.group(2)}'"
    names, exprs = [], []
    for c in columns:
        marked = marks[c["name"]] is not None
        given = override.get(c["name"], VALUES.get((table, c["name"]), words.get(c["name"])))
        if c["gen"] or (given is None and not marked and (not c["nn"] or c["def"])):
            continue
        if given is None:
            if c["typ"] in ("json", "jsonb"):
                given = f"""'{{"email": "{BUYER}"}}'"""
            elif c["typ"] == "uuid":
                given = f"'{uuid.uuid4()}'"
            elif c["typ"] == "inet":
                given = "'203.0.113.9'"
            elif c["cat"] == "A":
                given = f"ARRAY['{BUYER}']::text[]"
            elif c["cat"] == "S":
                length = c["mod"] - 4 if c["mod"] > 4 else 64
                text = (BUYER + uuid.uuid4().hex * 2)[:length] if length >= 8 else uuid.uuid4().hex[:length]
                given = f"'{text}'"
            elif c["cat"] == "N":
                given = "1"
            elif c["cat"] == "B":
                given = "true"
            elif c["cat"] == "D":
                given = "now()"
            else:
                raise AssertionError((table, c["name"], c["typ"]))
        names.append('"' + c["name"] + '"')
        exprs.append(given)
    async with conn.transaction():
        await conn.execute("SET LOCAL session_replication_role = replica")
        await conn.execute(f'INSERT INTO public."{table}" ({", ".join(names)}) VALUES ({", ".join(exprs)})')
        # SET LOCAL outlives a savepoint: without this the triggers would stay off while the tool runs.
        await conn.execute("SET LOCAL session_replication_role = origin")


async def _marked_tables(conn):
    schema = await P.live_schema(conn)
    return [t for t in sorted(P.REGISTRY) if t in schema and any(P.REGISTRY[t].values())]


#: The gateway's own migrations build these; not in this repo's schema.
GATEWAY_ONLY = {"gateway_caller_limit_counters", "aurora_dupe_kb", "aurora_product_intel_kb", "aurora_travel_context_kb",
                "aurora_budget_preference_events"}
HELD = sorted(set(P.HOLD_REASONS) - GATEWAY_ONLY)
WHOLE_HOLD = set(P.HOLD_REASONS) - P.PARTIAL_HOLD
AUDIT = "a2a_rail_manual_resolution_audit"
KEYS = "reap_agentic_purchase_keys"


async def _fill_all(conn, *, held: bool = True, rows: int = 2) -> List[str]:
    """`rows` rows a table: a constant written to a unique column only collides with a second row."""
    tables = [t for t in await _marked_tables(conn) if held or t not in P.HOLD_REASONS]
    for table in tables:
        for _ in range(rows):
            await _fill(conn, table)
    return tables


async def _snapshot(conn) -> Dict[str, Any]:
    """Every row of every table, as text. One statement reads sixty tables."""
    out = {}
    # A table with no page has no row.
    tables = [r["relname"] for r in await conn.fetch(
        "SELECT relname FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind = 'r' "
        "AND pg_relation_size(oid) > 0 AND relnatts > 0 ORDER BY 1")]
    for i in range(0, len(tables), 60):
        out.update({r["t"]: r["r"] for r in await conn.fetch(" UNION ALL ".join(
            f"""SELECT '{t}' AS t, COALESCE(string_agg(CAST(x.* AS TEXT), ' ; ' ORDER BY CAST(x.* AS TEXT)), '') AS r FROM public."{t}" x"""
            for t in tables[i:i + 60]))})
    return out


def _named(lines: List[str], prefix: str) -> set:
    return {ln[len(prefix):].split()[0] for ln in lines if ln.startswith(prefix)}


def _no_values(lines: List[str]) -> None:
    joined = "\n".join(lines)
    assert BUYER not in joined and "203.0.113.9" not in joined, joined


# --- the registry knows the schema this repo builds --------------------------------------------


@on_one_loop
async def test_the_built_schema_has_nothing_the_registry_does_not_list(db):
    schema = await P.live_schema(db)
    assert len(schema) > 300, len(schema)
    assert not UNLISTED, (
        f"\n\nnot in the registry: {UNLISTED}\nAdd the line that tests/test_reap_staging_preflight_registry.py prints: "
        "python -m pytest -q tests/test_reap_staging_preflight_registry.py -k registry_lists\n")
    # ... and the rail tables the census exists for are really in the schema under test.
    for table in ("a2a_rail_purchases", "a2a_rail_buyer_refs", AUDIT, KEYS, "agent_purchases",
                  "agent_purchase_events", "agent_purchase_consents", "agent_webhook_deliveries",
                  "surface_click_events", *HELD):
        assert table in schema, table


@on_one_loop
async def test_no_cleared_column_is_part_of_a_foreign_key(db):
    # A rail's rows are written by more than one statement, and Postgres would check a key again then.
    assert FK_TABLES and not FK_TABLES & set(P.RAIL_TABLES)
    # The shop link's is cleared to NULL, which no key objects to, by the same UPDATE that revokes the link.
    assert set(FK_MARKED) <= {"shop_account_links.claimed_sub_hash"}, FK_MARKED


@on_one_loop
async def test_an_empty_database_of_that_schema_is_clear(db):
    code, lines = await _run(db, "census")
    assert code == P.EXIT_OK, lines
    assert any(ln.startswith("CLEAR") for ln in lines)


# --- every marked column is counted, and cleared or held ---------------------------------------


@on_one_loop
async def test_the_census_names_every_marked_column(db):
    tables = await _fill_all(db)
    schema = await P.live_schema(db)
    want_held, want_buyer = set(), set()
    for table in tables:
        for column, mark in P.REGISTRY[table].items():
            # An attempt's and a link's own secrets exist only on a live row: covered with those, below.
            if mark is not None and column in schema[table] and VALUES.get((table, column)) != "NULL":
                (want_held if mark.held or table in WHOLE_HOLD else want_buyer).add(f"{table}.{column}")
    before = await _snapshot(db)
    for argv in (("census",), ("scrub",)):
        code, lines = await _run(db, *argv)
        assert code == P.EXIT_STOP
        assert _named(lines, "buyer data ") == want_buyer
        assert {n for n in _named(lines, "HELD ") if "." in n} == want_held
        _no_values(lines)
    assert await _snapshot(db) == before, "census and dry run write nothing"


@on_one_loop
async def test_the_scrub_clears_every_column_it_may_and_moves_nothing_it_may_not(db):
    tables = await _fill_all(db)
    before = await _snapshot(db)
    code, lines = await _run(db, "scrub", "--apply")
    after = await _snapshot(db)
    _no_values(lines)
    assert code == P.EXIT_STOP, lines[-1]  # held values remain, so the database is not clean
    assert _named(lines[lines.index(next(ln for ln in lines if ln.startswith("scrubbed "))):], "buyer data ") == set()
    for table in before:
        assert bool(after[table]) == bool(before[table]), f"{table}: a row was deleted or added"
        if table in WHOLE_HOLD or table not in tables:
            assert after[table] == before[table], f"{table} must not change"
    schema = await P.live_schema(db)
    for table in tables:
        if table in WHOLE_HOLD:
            assert after[table], table
            continue
        for column, mark in P.REGISTRY[table].items():
            if mark is None or mark.held or column not in schema[table]:
                continue
            for row in await db.fetch(f'SELECT CAST("{column}" AS TEXT) AS v FROM public."{table}"'):
                value = row["v"]
                if table in P.SCOPE and value is not None and BUYER not in value:
                    continue  # a staff row the migrations seed
                assert value in (None, "", "{}", "[]", "scrubbed", "0" * 64) or value.startswith("scrubbed:"), (
                    table, column, value)
    assert {n for n in _named(lines, "HELD ")} >= {f"{KEYS}.request_hash", f"{AUDIT}.evidence_reference"}


@on_one_loop
async def test_without_held_rows_the_scrub_ends_clear_and_is_idempotent(db):
    await _fill_all(db, held=False)
    code, lines = await _run(db, "scrub", "--apply")
    assert code == P.EXIT_OK, lines
    assert lines[-1].startswith("CLEAR")
    once = await _snapshot(db)
    code, lines = await _run(db, "scrub", "--apply")
    assert code == P.EXIT_OK and "nothing to scrub" in lines
    assert await _snapshot(db) == once


@on_one_loop
async def test_scrub_preserves_saved_card_evidence_even_without_a_held_rail(db):
    # The review ID is the primary key. Clearing the fixed-width handles or digests
    # would also break their checks and sever the binding to what the buyer saw.
    table = "saved_card_reviews"
    await _fill(db, table)
    await _fill(db, table, status="'confirmed'", decided_at="2")
    read = "SELECT * FROM saved_card_reviews ORDER BY review_id"
    before = await db.fetch(read)
    assert {row["status"] for row in before} == {"pending", "confirmed"}
    code, lines = await _run(db, "scrub", "--apply", only=[table])
    assert code == P.EXIT_STOP, lines
    _no_values(lines)
    assert {"saved_card_reviews.review_id", "saved_card_reviews.owner_hash",
            "saved_card_reviews.card_handle", "saved_card_reviews.facts_digest"} <= _named(lines, "HELD ")
    assert await db.fetch(read) == before


@on_one_loop
async def test_a_known_table_outside_public_does_not_stop_the_scrub_and_is_not_touched(db):
    """Staging has agent_center.* tables with registry lines. scrub --apply locked them as public."schema.table" and
    aborted (2026-12-08). They are known, and never planned, locked, held or analyzed."""
    name = "agent_center.agent_center_demo_fixtures"
    columns = list(P.REGISTRY[name])
    await db.execute("CREATE SCHEMA agent_center")
    await db.execute('CREATE TABLE agent_center.agent_center_demo_fixtures ('
                     + ", ".join(f'"{c}" text' for c in columns) + ")")
    await db.execute("INSERT INTO agent_center.agent_center_demo_fixtures (" + ", ".join(f'"{c}"' for c in columns)
                     + ") VALUES (" + ", ".join(f"'{BUYER}{i}'" for i in range(len(columns))) + ")")
    before = [tuple(r) for r in await db.fetch("SELECT * FROM agent_center.agent_center_demo_fixtures")]
    await _fill(db, "orders", payment_status="'paid'")
    code, lines = await _run(db, "census")
    assert not [ln for ln in lines if ln.startswith(("UNKNOWN", "UNREADABLE"))], lines
    code, lines = await _run(db, "scrub", "--apply")
    assert code == P.EXIT_OK and lines[-1].startswith("CLEAR"), lines
    assert BUYER not in str(await db.fetchval("SELECT customer_email FROM public.orders"))  # the scrub did run
    assert [tuple(r) for r in await db.fetch("SELECT * FROM agent_center.agent_center_demo_fixtures")] == before


@pytest.mark.parametrize("table", HELD)
@on_one_loop
async def test_one_held_row_alone_is_a_stop_that_names_it(db, table):
    await _fill(db, table)
    if table in P.PARTIAL_HOLD:
        await db.execute(f"UPDATE {table} SET payload_json = '{{}}'")
    row = f"SELECT CAST(t.* AS TEXT) FROM {table} t"
    before = await db.fetchval(row)
    for argv in (("census",), ("scrub", "--apply")):
        code, lines = await _run(db, *argv, only=[table])
        assert code == P.EXIT_STOP, lines
        assert any(ln.startswith(f"HELD {table}.") and P.HOLD_REASONS[table] in ln for ln in lines), lines
        assert not any(ln.startswith("CLEAR") for ln in lines)
        _no_values(lines)
    assert await db.fetchval(row) == before


@on_one_loop
async def test_scrub_holds_the_vic_balance_and_outstanding_challenge_together(db):
    await _fill(db, "vic_authorizations", authorization_id="'va_test'", reserved_minor="2500")
    await _fill(db, "vic_operations", authorization_id="'va_test'", amount_minor="2500",
                status="'challenge'", credential_ref="NULL", challenge_ref=f"'{BUYER}'")
    tables = ("vic_authorizations", "vic_operations")
    before = await _snapshot(db)
    code, lines = await _run(db, "scrub", "--apply", only=tables)
    assert code == P.EXIT_STOP, lines
    _no_values(lines)
    assert {"vic_authorizations.authorization_ref", "vic_authorizations.consent_digest", "vic_operations.challenge_ref",
            "vic_operations.facts_digest"} <= _named(lines, "HELD ")
    after = await _snapshot(db)
    for table in tables:
        assert before[table] and after[table] == before[table]


@on_one_loop
async def test_the_audit_trigger_the_tool_relies_on_is_the_real_one(db):
    import asyncpg

    await _fill(db, AUDIT)
    with pytest.raises(asyncpg.PostgresError, match="append-only"):
        await db.execute(f"UPDATE {AUDIT} SET operator_ref = 'x'")


# --- a table or column it does not recognise ----------------------------------------------------


@pytest.mark.parametrize("ddl,name", [
    ("CREATE TABLE a_new_rail_purchases (id int, note text)", "table a_new_rail_purchases"),
    ("CREATE TABLE no_columns_at_all ()", "table no_columns_at_all"),
    ("ALTER TABLE a2a_rail_purchases ADD COLUMN buyer_phone text", "column a2a_rail_purchases.buyer_phone"),
    ("ALTER TABLE catalog_products ADD COLUMN anything integer", "column catalog_products.anything"),
    ('ALTER TABLE orders ADD COLUMN "Customer_Email" text', "column orders.Customer_Email"),
    ('CREATE TABLE "Orders" (id int)', "table Orders"),
    ("CREATE SCHEMA other; CREATE TABLE other.orders (order_id text)", "table other.orders"),
    ("CREATE MATERIALIZED VIEW buyers_mv AS SELECT customer_email FROM orders", "table buyers_mv"),
    ("CREATE UNLOGGED TABLE backup_orders_20261201 AS SELECT * FROM orders", "table backup_orders_20261201"),
    ("CREATE TABLE parted (id int) PARTITION BY RANGE (id)", "table parted"),
    ("CREATE FOREIGN DATA WRAPPER w; CREATE SERVER s FOREIGN DATA WRAPPER w; "
     "CREATE FOREIGN TABLE elsewhere (email text) SERVER s", "table elsewhere"),
])
@on_one_loop
async def test_an_unrecognised_table_or_column_is_a_stop_and_blocks_the_scrub(db, ddl, name):
    await db.execute(ddl)
    code, lines = await _run(db, "census", only=["orders"])
    assert code == P.EXIT_STOP
    assert [ln for ln in lines if ln.startswith(f"UNKNOWN {name}:")], lines
    await _fill(db, "agent_purchase_events", status="'pending'")
    code, lines = await _run(db, "scrub", "--apply", only=["orders"])
    assert code == P.EXIT_STOP and any("nothing was written" in ln for ln in lines), lines
    assert await db.fetchval("SELECT status FROM agent_purchase_events") == "pending"


@on_one_loop
async def test_a_schema_with_a_system_like_name_is_not_passed_over(db):
    """Only the real system schemas and the temporary ones are left out, by name."""
    await db.execute("SET LOCAL allow_system_table_mods = on; CREATE SCHEMA pg_hidden; "
                     "CREATE TABLE pg_hidden.buyers (email text); CREATE SCHEMA pgtemp_1; CREATE TABLE pgtemp_1.b (x int)")
    code, lines = await _run(db, "census", only=["orders"])
    assert code == P.EXIT_STOP
    for name in ("pg_hidden.buyers", "pgtemp_1.b"):
        assert any(ln.startswith(f"UNKNOWN table {name}:") for ln in lines), (name, lines)


@on_one_loop
async def test_a_table_the_role_cannot_read_is_still_seen_and_is_a_stop(db):
    role = f"staging_preflight_reader_{os.getpid()}"
    await db.execute(f'CREATE ROLE "{role}"; GRANT SELECT ON ALL TABLES IN SCHEMA public TO "{role}"; '
                     "CREATE TABLE hidden_buyers (email text); "
                     f'REVOKE ALL ON orders FROM "{role}"')
    code, lines = await _run(db, "census", role=role)
    assert code == P.EXIT_STOP
    assert "UNKNOWN table hidden_buyers: not in the registry; classify it before anything is called clean" in lines
    assert any(ln.startswith("UNREADABLE orders (") for ln in lines), lines


@on_one_loop
async def test_row_security_cannot_hide_a_row_from_the_count(db):
    role = f"staging_preflight_rls_{os.getpid()}"
    await _fill(db, "orders")
    await db.execute("ALTER TABLE orders ENABLE ROW LEVEL SECURITY; "
                     f'CREATE ROLE "{role}"; GRANT SELECT ON ALL TABLES IN SCHEMA public TO "{role}"')
    code, lines = await _run(db, "census", role=role)
    assert code == P.EXIT_STOP
    assert any(ln.startswith("UNREADABLE orders (") for ln in lines), lines


@on_one_loop
async def test_a_missing_rail_table_is_a_stop(db):
    await db.execute("DROP TABLE a2a_rail_purchases CASCADE")
    await _fill(db, "orders")
    before = await db.fetchval("SELECT CAST(t.* AS TEXT) FROM orders t")
    code, lines = await _run(db, "scrub", "--apply", only=["orders"])
    assert await db.fetchval("SELECT CAST(t.* AS TEXT) FROM orders t") == before
    assert code == P.EXIT_STOP and "MISSING table a2a_rail_purchases" in lines


@on_one_loop
async def test_a_database_without_the_shop_pay_tables_is_not_a_stop(db):
    """Migration 316 is applied by its own go after the code is deployed (ADR-036), and staging is a restored copy of
    production: until then its census and scrub run as before, naming neither table."""
    assert "shop_pay_purchases" not in P.REQUIRED_TABLES
    await db.execute("DROP TABLE shop_pay_purchases, shop_pay_rail_worker_heartbeat")
    code, lines = await _run(db, "census")
    assert code == P.EXIT_OK, lines
    assert not [ln for ln in lines if "shop_pay" in ln or ln.startswith("MISSING")], lines
    await _fill(db, "a2a_rail_purchases", state="'opened'")
    code, lines = await _run(db, "scrub", "--apply")
    assert code == P.EXIT_OK, lines
    assert not [ln for ln in lines if "shop_pay" in ln], lines


@on_one_loop
async def test_another_database_and_a_large_object_are_not_covered(db):
    await db.execute("SELECT lo_from_bytea(0, 'x'::bytea)")
    other = GATE_DB  # any database whose name is not `pivota` or the server's own
    code, lines = await _run(db, "census", known_only=True)
    assert code == P.EXIT_STOP
    assert any(ln.startswith("NOT COVERED large objects 1:") for ln in lines), lines
    said = [ln for ln in lines if ln.startswith(f"NOT COVERED database {other} ")]
    assert len(said) == 1 and re.search(r" [1-9][0-9]{5,} bytes: ", said[0]), said
    assert any(re.match(r"other database postgres \d+ bytes", ln) for ln in lines), lines


@pytest.mark.parametrize("ddl,ok", [
    ("", False), ("CREATE ROLE pivota_env_staging NOLOGIN", True), ("CREATE ROLE pivota_env_staging LOGIN", False),
    ("CREATE ROLE pivota_env_production NOLOGIN", False),
])
@on_one_loop
async def test_without_the_servers_marker_role_nothing_is_read(db, ddl, ok):
    if await db.fetchval("SELECT count(*) FROM pg_roles WHERE rolname = 'pivota_env_staging'"):
        pytest.skip("this server really has the marker")
    await _fill(db, "agent_purchase_events", status="'pending'")
    if ddl:
        await db.execute(ddl)  # undone with the test's transaction
    code, lines = await _run(db, "scrub", "--apply", real_marker=True, only=["agent_purchase_events"])
    said = "ABORT: this server does not have staging's marker role" in lines
    assert said != ok and (code == P.EXIT_ABORT) == (not ok), lines
    assert (await db.fetchval("SELECT status FROM agent_purchase_events") == "pending") == (not ok)


@on_one_loop
async def test_a_login_without_rights_can_still_read_the_marker_and_the_database_list(db):
    role = f"staging_preflight_plain_{os.getpid()}"
    if not await db.fetchval("SELECT count(*) FROM pg_roles WHERE rolname = 'pivota_env_staging'"):
        await db.execute("CREATE ROLE pivota_env_staging NOLOGIN")
    await db.execute(f'CREATE ROLE "{role}"; SET ROLE "{role}"')
    assert await P.server_problems(db, expected_db=GATE_DB) == []
    assert all(r["name"] for r in await db.fetch(_two_databases()))
    await db.execute("RESET ROLE")


@on_one_loop
async def test_a_database_this_login_may_not_open_is_listed_without_a_size(db):
    role = f"staging_preflight_noconn_{os.getpid()}"
    await db.execute(f'CREATE ROLE "{role}"; REVOKE CONNECT ON DATABASE "{GATE_DB}" FROM PUBLIC; SET ROLE "{role}"')
    sizes = {r["name"]: r["bytes"] for r in await db.fetch(_two_databases())}
    await db.execute("RESET ROLE")
    assert sizes[GATE_DB] is None and sizes["postgres"] > 0


@on_one_loop
async def test_a_unique_column_whose_nulls_collide_gets_values(db):
    await db.execute("CREATE UNIQUE INDEX one_null ON surface_click_events (ip) NULLS NOT DISTINCT")
    for _ in range(2):
        await _fill(db, "surface_click_events")
    code, lines = await _run(db, "scrub", "--apply", only=["surface_click_events"])
    assert code == P.EXIT_OK, lines


# --- A2A: money rows ---------------------------------------------------------------------------

_MONEY = [
    {"state": "'paying'"},
    {"state": "'awaiting_authorization'", "pending_write": "'token.create'"},
    {"state": "'quoting'", "last_error_code": "'x_money_result_seen'"},
]


@pytest.mark.parametrize("row", _MONEY)
@on_one_loop
async def test_an_a2a_row_where_money_may_be_moving_keeps_all_but_its_contact(db, row):
    await _fill(db, "a2a_rail_purchases", **row)
    before = dict(await db.fetchrow("SELECT * FROM a2a_rail_purchases"))
    code, lines = await _run(db, "scrub", "--apply", only=["a2a_rail_purchases"])
    after = dict(await db.fetchrow("SELECT * FROM a2a_rail_purchases"))
    assert code == P.EXIT_STOP
    assert {k for k in before if before[k] != after[k]} == {
        "buyer_email", "shipping_address", "contact_purged_at", "updated_at"}
    assert after["buyer_email"] is None and after["shipping_address"] is None
    state = row["state"].strip("'")
    tail = lines[lines.index(next(ln for ln in lines if ln.startswith("scrubbed "))):]
    assert any(ln.startswith(f"HELD a2a_rail_purchases rows in state {state} 1") for ln in tail), tail
    assert any(ln.startswith("HELD a2a_rail_purchases.card_last4 1") for ln in tail), tail


@pytest.mark.parametrize("state", ["opened", "needs_payment_method", "quoting", "awaiting_authorization"])
@on_one_loop
async def test_an_a2a_row_before_any_money_is_ended_and_cleared(db, state):
    await _fill(db, "a2a_rail_purchases", state=f"'{state}'")
    code, lines = await _run(db, "scrub", "--apply", only=["a2a_rail_purchases"])
    row = dict(await db.fetchrow("SELECT * FROM a2a_rail_purchases"))
    assert code == P.EXIT_OK, lines
    assert row["state"] == "expired" and row["last_error_code"] == "staging_preflight_scrub"
    assert row["terminal_at"] is not None and row["contact_purged_at"] is not None


@on_one_loop
async def test_an_a2a_row_with_no_error_code_and_no_buyer_data_is_still_live(db):
    """`last_error_code` NULL must not turn the held predicate, and so its negation, into NULL."""
    await _fill(db, "a2a_rail_purchases", state="'opened'", **{
        c: "''" if c in ("agent_user_ref_hash", "checkout_url") else "NULL"
        for c, m in P.REGISTRY["a2a_rail_purchases"].items() if m is not None})
    code, lines = await _run(db, "census", only=["a2a_rail_purchases"])
    assert code == P.EXIT_STOP and "live a2a purchase opened 1" in lines, lines
    assert not any(ln.startswith("buyer data") for ln in lines)


@on_one_loop
async def test_two_rows_of_a_unique_column_get_two_values(db):
    for table, column in (("a2a_rail_buyer_refs", "agent_user_ref_hash"), ("buyer_identity_links", "agent_user_ref_hash")):
        await _fill(db, table, agent_id="'agent'")
        await _fill(db, table, agent_id="'agent'")
        code, lines = await _run(db, "scrub", "--apply", only=["a2a_rail_buyer_refs", "buyer_identity_links"])
        assert code == P.EXIT_OK, lines
        values = [r["v"] for r in await db.fetch(f"SELECT {column} AS v FROM {table}")]
        assert len(set(values)) == 2 and all(v.startswith("scrubbed:") for v in values), values


@on_one_loop
async def test_the_a2a_states_are_the_ledgers_own():
    from db.a2a_rail_ledger import EXPIRE_SOURCE_STATES, PURCHASE_STATES, TERMINAL_STATES

    assert set(re.findall(r"'([a-z_]+)'", re.search(r"state NOT IN \(([^)]*)\)", P._A2A_HELD).group(1))) == set(TERMINAL_STATES)
    assert set(EXPIRE_SOURCE_STATES) == set(re.search(r"state IN \(([^)]*)\)", P._SCRUB_A2A_LIVE).group(1)
                                            .replace("'", "").split(", "))
    assert set(PURCHASE_STATES) - set(TERMINAL_STATES) - set(EXPIRE_SOURCE_STATES) == {"paying"}


@on_one_loop
async def test_a_pending_event_and_a_retry_are_live_and_are_ended(db):
    await _fill(db, "agent_purchase_events", status="'pending'", claimed_by="'w'")
    await _fill(db, "agent_webhook_deliveries", status="'retrying'", next_retry_at="now()::timestamp")
    code, lines = await _run(db, "census", only=["orders"])
    assert "pending purchase event pending 1" in lines and "undelivered agent webhook retrying 1" in lines
    code, lines = await _run(db, "scrub", "--apply", only=["agent_purchase_events", "agent_webhook_deliveries"])
    assert code == P.EXIT_OK, lines
    assert tuple(await db.fetchrow("SELECT status, skip_reason, claimed_by FROM agent_purchase_events")) == (
        "abandoned", "staging_preflight_scrub", None)
    assert tuple(await db.fetchrow("SELECT status, next_retry_at FROM agent_webhook_deliveries")) == ("failed", None)


# --- one transaction, and no value in the output ------------------------------------------------


@on_one_loop
async def test_a_refused_update_rolls_everything_back_and_prints_no_value(db):
    await _fill_all(db)
    await db.execute("ALTER TABLE surface_click_events ADD CONSTRAINT no_null CHECK (ip IS NOT NULL) NOT VALID")
    before = await _snapshot(db)
    code, lines = await _run(db, "scrub", "--apply")
    assert code == P.EXIT_ABORT
    assert lines[-1] == "ABORT: table surface_click_events failed (CheckViolationError); nothing was written", lines
    _no_values(lines)
    assert await _snapshot(db) == before


@on_one_loop
async def test_a_not_null_column_in_this_database_is_cleared_to_an_empty_value(db):
    """Prod's nullability may differ from the repo's: the clear value follows the LIVE column."""
    await db.execute("ALTER TABLE orders ALTER COLUMN customer_email SET NOT NULL")
    await _fill(db, "orders")
    code, lines = await _run(db, "scrub", "--apply", only=["orders"])
    assert code == P.EXIT_OK, lines
    assert await db.fetchval("SELECT customer_email FROM orders") == ""


@on_one_loop
async def test_a_not_null_column_with_no_safe_value_writes_nothing(db):
    await db.execute("ALTER TABLE orders DROP COLUMN customer_email CASCADE; "
                     "ALTER TABLE orders ADD COLUMN customer_email bigint NOT NULL DEFAULT 5")
    await _fill(db, "agent_purchase_events", status="'pending'")
    code, lines = await _run(db, "scrub", "--apply")
    assert code == P.EXIT_STOP
    assert any("no clear value" in ln and "orders.customer_email" in ln for ln in lines), lines
    assert await db.fetchval("SELECT status FROM agent_purchase_events") == "pending"


@pytest.mark.parametrize("table,reason", [("card_rail_outcomes", "failure_reason_raw"),
                                          ("shopify_order_poc_log", "request_hash")])
@on_one_loop
async def test_the_two_rows_that_used_to_block_the_scrub_for_good(db, table, reason):
    """A failure reason a CHECK requires, and a NOT NULL UNIQUE hash on two rows."""
    for _ in range(3):
        await _fill(db, table)
    code, lines = await _run(db, "scrub", "--apply", only=[table])
    assert code == P.EXIT_OK, lines
    values = [r["v"] for r in await db.fetch(f"SELECT {reason} AS v FROM {table}")]
    assert all(v and v.startswith("scrubbed") for v in values), values


@on_one_loop
async def test_every_marked_column_a_check_names_is_one_somebody_looked_at(db):
    """NULL can break a CHECK. A new one here: decide how the column is cleared, then list it."""
    rows = await db.fetch(
        "SELECT x.conrelid::regclass::text AS t, a.attname AS c FROM pg_constraint x JOIN pg_attribute a "
        "ON a.attrelid = x.conrelid AND a.attnum = ANY (x.conkey) WHERE x.contype = 'c'")
    found = {f"{r['t']}.{r['c']}" for r in rows
             if (m := P.REGISTRY.get(r["t"], {}).get(r["c"])) is not None and not m.held}
    assert found == {
        # Revoked callbacks become [], credentials become NULL and quota keys receive unique scrub markers.
        "mcp_open_discovery_clients.client_secret_hash", "mcp_open_discovery_clients.redirect_uris",
        "mcp_open_discovery_quotas.bucket",
        "card_rail_outcomes.failure_reason_raw", "employee_shopify_orders.line_items",
        "reap_agentic_enrollments.card_last4", "reap_agentic_purchases.cart_url",
        "shop_account_links.claimed_sub_hash", "shop_account_links.refresh_token_ct",
        "shop_account_links.shop_sub_hash", "shop_checkouts.mandate_hash", "shop_checkouts.order_ref_hash",
        "shop_link_attempts.code_verifier_ct", "shop_link_attempts.nonce_hash", "shop_link_attempts.state_hash",
        # Its CHECK binds `completing` rows only, and those are held: a cleared row is never one.
        "shop_pay_purchases.store_checkout_id",
        # NULL is what its CHECK asks of an ended row.
        "shop_pay_purchases.buyer_token_ciphertext",
    }, found


@on_one_loop
async def test_live_shop_links_and_attempts_end_within_their_own_checks(db):
    sub = "'" + "a" * 64 + "'"
    await _fill(db, "shop_account_links", status="'active'", revoked_at="NULL", refresh_token_ct="'" + BUYER + "'",
                shop_sub_hash=sub, claimed_sub_hash=sub)
    await _fill(db, "shop_link_attempts", consumed_at="NULL", state_hash=sub, code_verifier_ct="'" + BUYER + "'",
                nonce_hash=sub, connect_clicked_at="now()")
    await _fill(db, "shop_checkouts", outcome="'completed'", mandate_hash=sub, order_ref_hash=sub,
                completion_attempted_at="now()")
    code, lines = await _run(db, "census", only=["orders"])
    assert "open shop link active 1" in lines and "open shop link attempt open 1" in lines
    code, lines = await _run(db, "scrub", "--apply", only=["shop_account_links", "shop_link_attempts", "shop_checkouts"])
    assert code == P.EXIT_OK, lines
    assert tuple(await db.fetchrow("SELECT status, refresh_token_ct, claimed_sub_hash, shop_sub_hash "
                                   "FROM shop_account_links")) == ("revoked", None, None, "0" * 64)
    assert await db.fetchval("SELECT code_verifier_ct FROM shop_link_attempts") is None


@on_one_loop
async def test_live_shop_pay_purchases_end_within_their_own_checks_and_a_sent_complete_is_held(db):
    await _fill(db, "shop_pay_purchases", id="'sp_live'", state="'awaiting_pay'", terminal_at="NULL",
                complete_started_at="NULL", buyer_token_ciphertext="'" + BUYER + "'")
    await _fill(db, "shop_pay_purchases", id="'sp_over'", state="'completed'", complete_started_at="now()",
                terminal_at="now()", buyer_token_ciphertext="NULL")
    code, lines = await _run(db, "scrub", "--apply", only=["shop_pay_purchases"])
    assert code == P.EXIT_OK, lines
    live = await db.fetchrow("SELECT state, buyer_token_ciphertext, buyer_action_url, terminal_at FROM "
                             "shop_pay_purchases WHERE id = 'sp_live'")
    assert (live["state"], live["buyer_token_ciphertext"], live["buyer_action_url"]) == ("expired", None, None)
    assert live["terminal_at"] is not None
    assert await db.fetchval("SELECT store_checkout_id FROM shop_pay_purchases WHERE id = 'sp_over'") is None

    await _fill(db, "shop_pay_purchases", id="'sp_sent'", state="'completing'", complete_started_at="now()",
                terminal_at="NULL", pay_confirmed_at="now()", pay_checkout_fingerprint="'fp'", pay_total_minor="1",
                pay_currency="'USD'")
    before = await db.fetchrow("SELECT * FROM shop_pay_purchases WHERE id = 'sp_sent'")
    code, lines = await _run(db, "scrub", "--apply", only=["shop_pay_purchases"])
    assert code == P.EXIT_STOP
    assert any(ln.startswith("HELD shop_pay_purchases") for ln in lines), lines
    assert await db.fetchrow("SELECT * FROM shop_pay_purchases WHERE id = 'sp_sent'") == before


@on_one_loop
async def test_every_statement_of_the_program_runs_on_the_real_schema(db):
    schema = await P.live_schema(db)
    ran = 0
    for work in P.WORK:
        if work.table in schema:
            await db.fetch(P.work_census(work, schema))
            ran += 1
    assert ran >= 15, ran
    # Every statement of the closure: each table's own rule, each link both ways, and a missing table's children.
    for table in P.held_tables(schema):
        if P.seed_sql(table, schema):
            await db.fetch(P.seed_sql(table, schema))
    links = [link for link in P.links_in(schema) if link.parent in schema]
    assert len(links) > 50
    for link in links:
        await db.fetch(P.step_sql(link, True), "(0,1) (0,2)")
        await db.fetch(P.step_sql(link, False), "(0,1)")
        await db.fetch(P.orphan_sql(link))
    held = {t: {"(0,1)": "x"} for t in P.held_tables(schema)}
    for what, table, sql, ends in P.RAIL_STATEMENTS:
        await db.execute(sql + (" AND NOT (" + P.held_sql(held, table) + ")" if ends else ""))
    written = [p for p in P.make_plans(schema, held) if p.update]
    for plan in written:
        await db.execute(plan.update)
        for sql, _ in P.count_sql(plan):
            await db.fetch(sql)
    assert len(written) > 90 and {w.table for w in P.WORK if w.sets and w.table in schema} <= {p.table for p in written}


_MONEY_ROWS = [
    ("orders", {"payment_status": "'processing'"}), ("orders", {"payment_status": "'odd'"}),
    ("payments", {"status": "'pending'"}), ("payment_attempts", {"status": "'processing'"}),
    ("transactions", {"status": "'pending'"}), ("transactions", {"status": "NULL"}),
    ("ap2_transactions", {"status": "'authorized'"}), ("ap2_transactions", {"status": "'captured'"}),
    ("x402_transactions", {"status": "'authorized'"}), ("stripe_events", {"status": "'pending'"}),
    ("stripe_events", {"status": "'failed'"}), ("webhook_events", {"status": "'pending'"}),
    ("checkout_sessions", {"status": "'in_progress'"}), ("readiness_checkout_sessions", {"status": "'checkout_created'"}),
    ("after_sales_cases", {"status": "'requested'"}), ("return_records", {"status": "'open'"}),
    ("dispute_records", {"status": "'needs_response'"}),
    ("refund_records", {"status": "'pending'"}), ("refund_retry_queue", {"retry_count": "0"}),
    ("agent_issued_cards", {"status": "'issued'"}), ("acp_checkout_sessions", {"status": "'completing'"}),
    ("shop_checkouts", {"outcome": "'unknown_outcome'", "completion_attempted_at": "now()"}),
]


@on_one_loop
async def test_rows_with_money_under_way_are_not_written(db):
    """Every one of them at once, beside a row of the same table that is over, which is cleared."""
    tables = sorted({table for table, _ in _MONEY_ROWS})
    for table, row in _MONEY_ROWS:
        await _fill(db, table, **row)
    schema = await P.live_schema(db)
    before = {t: {r["x"] for r in await db.fetch(f"SELECT CAST(x.* AS TEXT) AS x FROM {t} x")} for t in tables}
    for table in tables:
        await _fill(db, table)
    code, lines = await _run(db, "scrub", "--apply", only=tables)
    assert code == P.EXIT_STOP, lines
    for table in tables:
        after = {r["x"] for r in await db.fetch(f"SELECT CAST(x.* AS TEXT) AS x FROM {table} x")}
        assert before[table] <= after and len(after) == len(before[table]) + 1, table
        (cleared,) = after - before[table]
        marked = [c for c, m in P.REGISTRY[table].items() if m is not None and c in schema[table]]
        assert any(ln.startswith(f"HELD {table} rows in state") for ln in lines), (table, lines)
        for column in marked:
            n = await db.fetchval(f'SELECT count(*) FROM {table} WHERE CAST("{column}" AS TEXT) LIKE $1', f"%{BUYER}%")
            assert n <= len(before[table]), (table, column, "the finished row was not cleared")


@on_one_loop
async def test_reap_purchases_where_money_may_be_moving_keep_all_but_their_contact(db):
    rows = [
        {"state": "'processing'", "checkout_dispatch_key": "'k'", "reap_checkout_id": "'c'"}, {"state": "'processing'"},
        {"state": "'quoting'", "checkout_dispatch_key": "'k'"}, {"state": "'awaiting_approval'"},
        {"state": "'awaiting_approval'", "dispatch_tracking_version": "1", "reap_checkout_id": "'c2'"},
    ]
    for i, row in enumerate(rows):
        await _fill(db, "reap_agentic_purchases", id=f"'p{i}'", **row)
    read = "SELECT * FROM reap_agentic_purchases ORDER BY id"
    before = [dict(r) for r in await db.fetch(read)]
    code, lines = await _run(db, "scrub", "--apply", only=["reap_agentic_purchases"])
    after = [dict(r) for r in await db.fetch(read)]
    assert code == P.EXIT_STOP and len(after) == len(rows), lines
    for one, other in zip(before, after):
        assert {k for k in one if one[k] != other[k]} == {
            "buyer_email", "shipping_address", "contact_purged_at", "updated_at"}, one["id"]
        assert other["hosted_url"]
    tail = lines[lines.index(next(ln for ln in lines if ln.startswith("scrubbed "))):]
    assert any(ln.startswith(f"HELD reap_agentic_purchases.hosted_url {len(rows)} ") for ln in tail), tail


@on_one_loop
async def test_reap_purchases_before_any_dispatch_are_refused_and_cleared(db):
    rows = [
        {"state": "'resolving'"}, {"state": "'needs_enrollment'"}, {"state": "'quoting'", "dispatch_tracking_version": "1"},
        {"state": "'awaiting_approval'", "dispatch_tracking_version": "1"},
    ]
    for row in rows:
        await _fill(db, "reap_agentic_purchases", **row)
    code, lines = await _run(db, "scrub", "--apply", only=["reap_agentic_purchases"])
    assert code == P.EXIT_OK, lines
    for after in await db.fetch("SELECT * FROM reap_agentic_purchases"):
        assert (after["state"], after["hosted_url"], after["buyer_email"]) == ("refused", None, None)


#: A free order and its pending sync job beside a held family: the scrub then has something to write, so it runs, and
#: what it must leave alone is tried under a real write.
def _held_part(table: str) -> str:
    """The table as one text, the free rows left out."""
    free = " WHERE x.order_id IS DISTINCT FROM 'o_free'" if table in ("orders", "merchant_order_sync_jobs") else ""
    return f"SELECT CAST(x.* AS TEXT) FROM {table} x" + free


async def _free_row(db) -> None:
    await _fill(db, "orders", order_id="'o_free'", payment_status="'paid'")
    await _fill(db, "merchant_order_sync_jobs", order_id="'o_free'", status="'pending'")


async def _free_row_was_written(db) -> bool:
    return (await db.fetchval("SELECT status FROM merchant_order_sync_jobs WHERE order_id = 'o_free'") == "failed"
            and BUYER not in str(await db.fetchval("SELECT customer_email FROM orders WHERE order_id = 'o_free'")))


def _rail_rule(sql: str, pattern: str) -> str:
    found = re.search(pattern, sql)
    assert found, pattern
    return found.group(0)


@on_one_loop
async def test_the_shop_pay_scrub_ends_exactly_the_rows_before_the_journal_stamp(db):
    """One row in every Shop Pay state (each as the ledger's CHECKs allow it). The statement ALONE, in a transaction
    rolled back: it ends the four states before a complete and touches no completing or ended row (the ledger's
    CHECK and guard would refuse those writes and fail the whole scrub)."""
    import db.shop_pay_rail_ledger as ledger

    stamp = {"complete_started_at": "now()", "store_checkout_id": None, "pay_confirmed_at": "now()",
             "pay_checkout_fingerprint": "'" + "f" * 64 + "'", "pay_total_minor": "100", "pay_currency": "'USD'"}
    ended = {"terminal_at": "now()", "buyer_token_ciphertext": "NULL", "buyer_token_expires_at": "NULL"}
    grid = {
        "opened": {}, "awaiting_shop_login": {}, "building_checkout": {}, "awaiting_pay": {},
        "completing": dict(stamp, terminal_at="NULL"),
        "completed": dict(stamp, **ended), "failed_after_stamp": dict(stamp, **ended),
        "failed": ended, "refused": ended, "expired": ended,
    }
    for i, (name, extra) in enumerate(grid.items()):
        row = {k: (f"'gid_{i}'" if v is None else v) for k, v in extra.items()}
        if "complete_started_at" not in row:
            row.update(complete_started_at="NULL", store_checkout_id="NULL")
        if "terminal_at" not in row:
            row["terminal_at"] = "NULL"
        await _fill(db, "shop_pay_purchases", id=f"'sp_{i:024x}'", state=f"'{name.replace('_after_stamp', '')}'", **row)
    tx = db.transaction()
    await tx.start()
    try:
        touched = sorted(r["id"] for r in await db.fetch(P._SCRUB_SHOP_PAY_LIVE + " RETURNING id"))
    finally:
        await tx.rollback()
    live = [f"sp_{i:024x}" for i, name in enumerate(grid) if name in (
        "opened", "awaiting_shop_login", "building_checkout", "awaiting_pay")]
    assert touched == live
    # The four are exactly the ledger's states that are neither ended nor completing.
    assert {n for n in grid if f"sp_{list(grid).index(n):024x}" in touched} == (
        ledger.PURCHASE_STATES - ledger.TERMINAL_STATES - {"completing"})


@on_one_loop
async def test_the_scrub_ends_no_reap_row_the_rails_own_sweeps_leave_alone(db):
    """Read from the rail, not copied: what its exhaustion sweep and its lapse exclude, what it counts as a checkout
    that may exist, and the two codes it parks such a row under. The statement ALONE is judged, not behind the hold."""
    import db.reap_agentic_ledger as ledger

    rules = [
        _rail_rule(ledger._FAIL_EXHAUSTED_SQL, r"NOT \(state = 'quoting' AND COALESCE\(dispatch_tracking_version,0\) <> 1\)"),
        _rail_rule(ledger._LAPSE_CONTACT_REENTRY_SQL, r"\(state <> 'quoting' OR dispatch_tracking_version = 1\)"),
        "NOT (" + ledger._COUNT_CHECKOUT_NEEDS_HUMAN_SQL.split("WHERE", 1)[1] + ")",
    ]
    source = (REPO / "services/reap_agentic_purchase.py").read_text(encoding="utf-8")
    codes = re.findall(r'^CHECKOUT_(?:DISPATCH_UNRESOLVED|CREATED_HOSTED_URL_REFUSED) = "(\w+)"$', source, re.M)
    assert len(codes) == 2
    rules.append("COALESCE(last_error_code, '') NOT IN (" + ", ".join(f"'{c}'" for c in codes) + ")")
    states = ("resolving", "needs_enrollment", "quoting", "awaiting_approval", "processing")
    grid = [(s, v, c, k) for s in states for v in ("NULL", "0", "1", "2") for c in ["NULL", "'other'"] + [f"'{c}'" for c in codes]
            for k in ("NULL", "'c'")]
    for i, (state, version, code, checkout) in enumerate(grid):
        await _fill(db, "reap_agentic_purchases", id=f"'g{i}'", state=f"'{state}'", dispatch_tracking_version=version,
                    last_error_code=code, reap_checkout_id=checkout if checkout == "NULL" else f"'c{i}'",
                    checkout_dispatch_key="NULL", reap_order_id="NULL")
    tx = db.transaction()
    await tx.start()
    try:
        ended = [r["id"] for r in await db.fetch(P._SCRUB_PURCHASES + " RETURNING id")]
    finally:
        await tx.rollback()
    assert len(ended) == 2 * 4 * 2 + 2 * 2, len(ended)  # resolving and needs_enrollment any version, the rest version 1
    bad = await db.fetch("SELECT id FROM reap_agentic_purchases WHERE id = ANY($1::text[]) AND NOT ("
                         + " AND ".join("(" + r + ") IS TRUE" for r in rules) + ")", ended)
    assert not bad, [r["id"] for r in bad]
    # The hold is the same line: a row is ended exactly when it is not held.
    held = {r["id"] for r in await db.fetch(f"SELECT id FROM reap_agentic_purchases WHERE ({P._REAP_HELD}) IS NOT FALSE")}
    assert held.isdisjoint(ended) and len(held) + len(ended) == len(grid)


@on_one_loop
async def test_the_acp_window_holds_the_order_and_everything_that_names_it(db):
    """The normal case of every ACP capture (services/acp_checkout_session_service.py, `_persist_order_id`): the
    order id is on the session BEFORE the charge, the order says 'pending' and has no intent."""
    await _fill(db, "orders", order_id="'o1'", payment_status="'pending'", payment_intent_id="NULL")
    await _fill(db, "acp_checkout_sessions", id="'s1'", order_id="'o1'", status="'completing'", capture_attempt="1")
    family = {
        "merchant_order_sync_jobs": {"order_id": "'o1'", "status": "'pending'"},
        "checkout_decisions": {"order_id": "'o1'"},
        "delegate_tokens": {"checkout_session_id": "'s1'", "used": "false"},
        "readiness_checkout_sessions": {"checkout_id": "'c1'", "order_id": "'o1'", "status": "'order_created'"},
        "readiness_order_sync_events": {"checkout_id": "'c1'"},
    }
    for table, row in family.items():
        await _fill(db, table, **row)
    tables = ["orders", "acp_checkout_sessions", *family]
    before = {t: await db.fetchval(f"SELECT CAST(x.* AS TEXT) FROM {t} x") for t in tables}
    await _free_row(db)
    code, lines = await _run(db, "scrub", "--apply", only=tables)
    assert code == P.EXIT_STOP, lines
    assert await _free_row_was_written(db), lines
    for table in tables:
        assert await db.fetchval(_held_part(table)) == before[table], table
    assert any(ln.startswith("HELD orders rows in state pending 1 row") for ln in lines), lines


@on_one_loop
async def test_what_belongs_to_held_money_is_not_written(db):
    """The whole family of three held rows, on the real types: every child is live and keeps every byte."""
    uid = "'11111111-1111-1111-1111-111111111111'"
    await _fill(db, "orders", order_id="'o1'", payment_status="'processing'")
    await _fill(db, "acp_checkout_sessions", id="'s1'", status="'completing'")
    await _fill(db, "reap_agentic_purchases", id="'p1'", state="'processing'", enrollment_id="'e1'")
    await _fill(db, "shop_checkouts", link_id="'l1'", outcome="'unknown_outcome'", completion_attempted_at="now()",
                mandate_hash="'" + "a" * 64 + "'")
    family = {
        "merchant_order_sync_jobs": {"order_id": "'o1'", "status": "'pending'"},
        "reviews_invitation_send_jobs": {"order_id": "'o1'", "status": "'pending'"},
        "order_events": {"order_id": "'o1'"}, "payments": {"order_id": "'o1'"}, "payment_attempts": {"order_id": "'o1'"},
        "webhook_outbox": {"order_id": "'o1'", "checkout_session_id": "NULL", "status": "'pending'"},
        "acp_delegate_allowances": {"checkout_session_id": "'s1'", "used": "false"},
        "delegate_tokens": {"checkout_session_id": "'s1'", "used": "false"},
        "reap_agentic_enrollments": {"id": "'e1'", "status": "'active'"},
        "agent_purchases": {"id": "'pp1'", "rail": "'reap'", "rail_purchase_id": "'p1'"},
        "agent_purchase_events": {"event_id": "'ev1'", "purchase_id": "'pp1'", "status": "'pending'"},
        "agent_webhook_deliveries": {"event_id": "'ev1'", "status": "'retrying'"},
        "shop_account_links": {"link_id": "'l1'", "status": "'active'", "revoked_at": "NULL",
                               "refresh_token_ct": "'x'", "claimed_sub_hash": "'" + "b" * 64 + "'",
                               "shop_sub_hash": "'" + "b" * 64 + "'"},
    }
    assert uid
    for table, row in family.items():
        await _fill(db, table, **row)
    before = {t: await db.fetchval(f"SELECT CAST(x.* AS TEXT) FROM {t} x") for t in family}
    await _free_row(db)
    code, lines = await _run(db, "scrub", "--apply", only=list(family) + ["orders"])
    assert code == P.EXIT_STOP
    assert await _free_row_was_written(db), lines
    for table in family:
        assert await db.fetchval(_held_part(table)) == before[table], table
        assert any(ln.startswith(f"HELD {table} rows in state") for ln in lines), (table, lines)


# --- planner statistics -------------------------------------------------------------------------------

_MAIL = "SELECT COALESCE(most_common_vals::text, '') || COALESCE(histogram_bounds::text, '') FROM pg_stats "


@on_one_loop
async def test_the_statistics_are_refreshed_and_stale_ones_are_a_stop(db):
    for _ in range(30):
        await _fill(db, "orders", customer_email="'" + BUYER + "'")
    await db.execute("ANALYZE orders")
    stats = _MAIL + "WHERE tablename = 'orders' AND attname = 'customer_email'"
    assert BUYER in await db.fetchval(stats)
    code, lines = await _run(db, "scrub", "--apply", only=["orders"])
    assert code == P.EXIT_OK, lines
    assert BUYER not in (await db.fetchval(stats) or "")


@pytest.mark.parametrize("what,ddl,value", [
    ("the common values", "", "'jane' || (g % 5)"),
    ("the histogram alone", "", "'jane' || g"),
    ("an index on an expression", "CREATE INDEX stale_e ON shop_login_otps (lower(email_normalized))", "'JANE' || (g % 5)"),
    ("extended statistics", "CREATE STATISTICS stale_x (mcv) ON email_normalized, ip_address FROM shop_login_otps",
     "'jane' || (g % 5)"),
    ("extended statistics on an expression", "CREATE STATISTICS stale_y ON (upper(email_normalized)) FROM shop_login_otps",
     "'jane' || (g % 5)"),
])
@on_one_loop
async def test_a_value_the_statistics_quote_and_no_row_has_is_a_stop(db, what, ddl, value):
    """An earlier scrub that lost its ANALYZE: the values are gone from the table, not from the statistics."""
    if ddl:
        await db.execute(ddl)
    await db.execute(
        "INSERT INTO shop_login_otps (id, channel, email_normalized, otp_code, ip_address, created_at, expires_at, "
        f"consumed_at, attempt_count, max_attempts) SELECT g, 'email', {value}, '', '10.9.8.' || (g % 3), now(), now(), "
        "now(), 0, 5 FROM generate_series(1, 300) g")
    await db.execute("ANALYZE shop_login_otps")
    await db.execute("UPDATE shop_login_otps SET email_normalized = NULL, ip_address = NULL")
    if ddl:
        # Only that one kind is left to see: the column's own are refreshed.
        await db.execute("ANALYZE shop_login_otps (email_normalized, ip_address)") if "INDEX" in ddl else None
    code, lines = await _run(db, "census", only=["shop_login_otps"])
    assert code == P.EXIT_STOP and any(ln.startswith("STALE statistics of shop_login_otps:") for ln in lines), (what, lines)
    _no_values(lines)
    code, lines = await _run(db, "scrub", "--apply", only=["shop_login_otps"])
    assert code == P.EXIT_OK, (what, lines)


@pytest.mark.parametrize("kind", ["column", "index", "extended", "expression"])
@on_one_loop
async def test_each_kind_of_statistic_is_judged_by_itself(db, kind):
    """The four are set up together; only the statement for `kind` is run."""
    await db.execute("CREATE INDEX stale_e ON shop_login_otps (lower(email_normalized)); "
                     "CREATE STATISTICS stale_x (mcv) ON email_normalized, ip_address FROM shop_login_otps; "
                     "CREATE STATISTICS stale_y ON (upper(email_normalized)) FROM shop_login_otps")
    await db.execute(
        "INSERT INTO shop_login_otps (id, channel, email_normalized, otp_code, ip_address, created_at, expires_at, "
        "attempt_count, max_attempts) SELECT g, 'email', 'Jane' || (g % 5), '', '10.9.8.' || (g % 3), now(), now(), 0, 5 "
        "FROM generate_series(1, 300) g")
    schema = await P.live_schema(db)

    async def stale():
        found = [r for r in await db.fetch(P._STATISTICS, ["shop_login_otps"]) if r["kind"] == kind]
        asked = [P.stale_statistics_sql(r, schema, P.REGISTRY) for r in found]
        return [await db.fetchval(sql) for sql in asked if sql]

    await db.execute("ANALYZE shop_login_otps")
    assert (answers := await stale()) and not any(answers), "every value is still in the table"
    await db.execute("UPDATE shop_login_otps SET email_normalized = NULL WHERE id <= 290")
    await db.execute("UPDATE shop_login_otps SET ip_address = NULL")
    assert any(await stale()) == (kind in ("column", "extended")), "the address has left the table, the mail has not"
    await db.execute("UPDATE shop_login_otps SET email_normalized = NULL")
    assert any(await stale())
    await db.execute("ANALYZE shop_login_otps")
    assert not any(await stale())


@on_one_loop
async def test_the_elements_of_an_array_are_statistics_too(db):
    await db.execute("ALTER TABLE surface_click_events ALTER COLUMN ip TYPE text[] USING NULL")
    await db.execute("INSERT INTO surface_click_events (click_id, surface, ip, impression_count, click_count) "
                     "SELECT 'c' || g, 's', ARRAY['jane' || (g % 5), 'x' || g], 0, 0 FROM generate_series(1, 300) g")
    await db.execute("ANALYZE surface_click_events")
    assert await db.fetchval("SELECT most_common_elems IS NOT NULL FROM pg_stats "
                             "WHERE tablename = 'surface_click_events' AND attname = 'ip'")
    schema = await P.live_schema(db)
    (row,) = [r for r in await db.fetch(P._STATISTICS, ["surface_click_events"]) if r["name"] == "ip"]
    sql = P.stale_statistics_sql(row, schema, P.REGISTRY)
    # Elements alone: the whole-value statistics are not what answers here.
    only = "SELECT EXISTS (" + sql.split(" OR EXISTS (", 1)[1].rsplit(") AS stale", 1)[0] + ") AS stale"
    assert not await db.fetchval(only)
    await db.execute("UPDATE surface_click_events SET ip = NULL")
    assert await db.fetchval(only)


@pytest.mark.parametrize("column", ["v", "k", "name", "quoted", "place", "r", "s", "kind"])
@on_one_loop
async def test_a_columns_name_does_not_hide_the_quoted_value(db, monkeypatch, column):
    await db.execute(f'CREATE TABLE odd_names ("{column}" text)')
    await db.execute("INSERT INTO odd_names SELECT 'jane' || (g % 5) FROM generate_series(1, 300) g")
    await db.execute("ANALYZE odd_names")
    monkeypatch.setitem(P.REGISTRY, "odd_names", {column: P.Mark(False, "x", "")})
    schema = await P.live_schema(db)
    (row,) = await db.fetch(P._STATISTICS, ["odd_names"])
    sql = P.stale_statistics_sql(row, schema, P.REGISTRY)
    assert not await db.fetchval(sql)
    # To another value, not to NULL: a row compared with itself would be equal to it.
    await db.execute(f'UPDATE odd_names SET "{column}" = $$other$$')
    assert await db.fetchval(sql)


@on_one_loop
async def test_a_held_tables_statistics_are_refreshed_too(db):
    """Nothing in it is written, but a value can leave it another way: a key expires."""
    await db.execute("INSERT INTO commerce_kv (ns, k, v) SELECT 'n', 'jane' || (g % 5) || repeat('x', g % 2) || g, "
                     "jsonb_build_object('a', g % 5) FROM generate_series(1, 300) g")
    await db.execute("ANALYZE commerce_kv")
    await db.execute("DELETE FROM commerce_kv WHERE k LIKE 'jane1%'")
    code, lines = await _run(db, "census", only=["commerce_kv"])
    assert any(ln.startswith("STALE statistics of commerce_kv:") for ln in lines), lines
    code, lines = await _run(db, "scrub", "--apply", only=["commerce_kv"])
    tail = lines[lines.index(next(ln for ln in lines if ln.startswith("scrubbed "))):]
    assert code == P.EXIT_STOP and not any(ln.startswith("STALE") for ln in tail), tail


def test_no_column_of_the_registry_has_the_quoted_values_name():
    assert not [t for t, columns in P.REGISTRY.items() if "quoted__" in columns]


@on_one_loop
async def test_staff_values_in_a_shared_table_are_not_stale(db):
    """A column staff and buyers share keeps quoting staff. Only a value no row has any more is a stop."""
    await db.execute("INSERT INTO auth_memberships (membership_id, identity_id, membership_type, role, status, entity_id) "
                     "SELECT 'm' || g, 'i' || g, 'employee', 'x', 'active', 'x' FROM generate_series(1, 100) g")
    await db.execute("INSERT INTO auth_identities (identity_id, email, email_normalized, status) SELECT 'i' || g, "
                     "'staff' || g, 'staff' || g, 'active' FROM generate_series(1, 100) g")
    await db.execute("ANALYZE auth_identities")
    code, lines = await _run(db, "census", only=["auth_identities"])
    assert code == P.EXIT_OK, lines
    assert "staff" in await db.fetchval(_MAIL + "WHERE tablename = 'auth_identities' AND attname = 'email_normalized'")


@on_one_loop
async def test_the_sentinel_is_not_clean_in_a_column_that_is_never_set_to_it(db):
    await _fill(db, "orders", customer_email="'scrubbed'")
    code, lines = await _run(db, "census", only=["orders"])
    assert code == P.EXIT_STOP and any(ln.startswith("buyer data orders.customer_email 1") for ln in lines)


# --- separate connections: races, locks, COMMIT, and what is said when one of them fails ------------


@pytest_asyncio.fixture(loop_scope="module")
async def real(gate_db):
    """A connection that commits. What a test writes or alters, it takes back: a list of statements."""
    import asyncpg

    conn = await asyncpg.connect(_url(gate_db))
    undo: List[str] = []
    try:
        yield conn, undo
    finally:
        for statement in undo:
            await conn.execute(statement)
        await conn.close()


async def _real_main(*argv: str, before=None, session=None, only: Sequence[str] = ("orders", "surface_click_events")):
    """The real `main` on real connections. `before` maps a statement's first words to a coroutine run just
    before it; `session` overrides the session settings."""
    import asyncpg

    lines: List[str] = []
    settings = {}

    async def connect(**kw):
        settings.update(kw)
        parts = urlsplit(_url(GATE_DB))
        conn = await asyncpg.connect(_url(GATE_DB), server_settings={**kw["server_settings"], **(session or {})},
                                     command_timeout=kw["command_timeout"], timeout=kw["timeout"])
        assert parts.path == "/" + kw["database"]

        class Wrapped:
            def __init__(self):
                self.seen = []

            async def _hook(self, sql):
                for start, act in (before or {}).items():
                    if sql.startswith(start):
                        await act(conn)

            async def fetch(self, sql, *args):
                if sql == P._LIVE_DATABASES:
                    return [{"name": "pivota", "bytes": 1}]
                await self._hook(sql)
                return await conn.fetch(sql, *args)

            async def execute(self, sql, *args):
                await self._hook(sql)
                return await conn.execute(sql, *args)

            async def fetchval(self, sql, *args):
                return 1 if "pg_roles" in sql else await conn.fetchval(sql, *args)

            def transaction(self, **kw):
                tx = conn.transaction(**kw)
                commit = tx.commit

                class Tx:
                    start, rollback = tx.start, tx.rollback
                    __aenter__, __aexit__ = None, None

                    async def commit(_self):
                        for start, act in (before or {}).items():
                            if start == "COMMIT" and not kw:
                                await act(conn)
                        await commit()

                if kw or not conn.is_in_transaction():
                    return Tx()
                return tx

            async def close(self, timeout=None):
                await conn.close(timeout=timeout)

        return Wrapped()

    with _only(*only):
        code = await P.main(list(argv), _STAGING_ENV, connect=connect, expected_db=GATE_DB,
                            project_id=_staging, out=lines.append)
    _no_values(lines)
    assert not any("Traceback" in ln or "DETAIL" in ln for ln in lines)
    return code, lines


@on_one_loop
async def test_the_census_session_is_read_only_on_the_server(real):
    seen = []

    async def write(conn):
        try:
            async with conn.transaction():
                await conn.execute("UPDATE public.orders SET order_id = order_id")
        except Exception as exc:  # noqa: BLE001
            seen.append(type(exc).__name__)

    for argv in (["census"], ["scrub"]):
        seen.clear()
        await _real_main(*argv, before={"SELECT state AS state, count(*) AS n FROM public.\"reap_agentic_purchases\"": write})
        assert set(seen) == {"ReadOnlySQLTransactionError"}


@on_one_loop
async def test_a_deferred_constraint_at_commit_prints_no_value_and_says_nothing_was_written(real):
    """A deferred foreign key (its triggers are the server's own, so a scrub runs) refuses the COMMIT, and its
    DETAIL quotes the old email."""
    conn, undo = real
    undo += ["ALTER TABLE affiliate_programs DROP CONSTRAINT IF EXISTS refers_email",
             "ALTER TABLE orders DROP CONSTRAINT IF EXISTS orders_email_once", "DELETE FROM affiliate_programs",
             "DELETE FROM orders"]
    await _fill(conn, "orders")
    await conn.execute(
        "ALTER TABLE orders ADD CONSTRAINT orders_email_once UNIQUE (customer_email); "
        "INSERT INTO affiliate_programs (id, network, advertiser_id, merchant_name, notes) "
        "SELECT 1, 'other', 'a', 'm', customer_email FROM orders; "
        "ALTER TABLE affiliate_programs ADD CONSTRAINT refers_email FOREIGN KEY (notes) "
        "REFERENCES orders (customer_email) DEFERRABLE INITIALLY DEFERRED")
    code, lines = await _real_main("scrub", "--apply")
    assert (code, lines[-1]) == (P.EXIT_ABORT, "ABORT: COMMIT failed (ForeignKeyViolationError); nothing was written")
    assert await conn.fetchval("SELECT customer_email LIKE $1 FROM orders", BUYER + "%")


#: Something that writes another table when a table the scrub writes is written: open mandates are ended, and orders
#: sort after mandates, so a held order moves before its own table's UPDATE.
_TOUCH = ("CREATE FUNCTION touch_orders() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
          "UPDATE public.orders SET updated_at = now(); RETURN NULL; END $$")


@pytest.mark.parametrize("plant,named", [
    ("CREATE TRIGGER touch_orders AFTER UPDATE ON mandates FOR EACH STATEMENT EXECUTE FUNCTION touch_orders()",
     "REFUSES trigger mandates.touch_orders:"),
    ("CREATE TRIGGER touch_orders AFTER UPDATE ON mandates FOR EACH ROW EXECUTE FUNCTION touch_orders()",
     "REFUSES trigger mandates.touch_orders:"),
    ("CREATE RULE touch_orders AS ON UPDATE TO mandates DO ALSO UPDATE public.orders SET updated_at = now()",
     "REFUSES rule mandates.touch_orders:"),
])
@on_one_loop
async def test_a_trigger_or_rule_that_could_move_a_held_row_is_refused_and_named(db, plant, named):
    await db.execute(_TOUCH)
    await db.execute(plant)
    await _fill(db, "orders", order_id="'oD'", payment_status="'processing'")
    await _fill(db, "mandates", status="'active'")
    before = {t: await db.fetchval(f"SELECT CAST(x.* AS TEXT) FROM {t} x") for t in ("orders", "mandates")}
    code, lines = await _run(db, "scrub", "--apply", only=["orders", "mandates"])
    assert code == P.EXIT_STOP and any(ln.startswith(named) for ln in lines), lines
    assert lines[-1] == "ABORT: a trigger or rule on a table it writes must be gone first; nothing was written", lines
    assert {t: await db.fetchval(f"SELECT CAST(x.* AS TEXT) FROM {t} x") for t in ("orders", "mandates")} == before


@on_one_loop
async def test_a_held_row_moved_by_what_the_trigger_check_lets_through_rolls_the_scrub_back(db):
    """A BEFORE ROW trigger is allowed (every updated_at trigger is one), and this one writes another table: the held
    order moves before its own table's UPDATE, and the check of the held rows finds it."""
    await db.execute(_TOUCH.replace("RETURN NULL", "RETURN NEW"))
    await db.execute("CREATE TRIGGER touch_orders BEFORE UPDATE ON mandates FOR EACH ROW EXECUTE FUNCTION touch_orders()")
    await _fill(db, "orders", order_id="'oD'", payment_status="'processing'")
    await _fill(db, "mandates", status="'active'")
    email = await db.fetchval("SELECT customer_email FROM orders")
    code, lines = await _run(db, "scrub", "--apply", only=["orders", "mandates"])
    assert code == P.EXIT_STOP, lines
    assert lines[-1] == "ABORT: a held row moved or changed during the scrub: orders; nothing was written", lines
    assert await db.fetchval("SELECT customer_email FROM orders") == email
    assert await db.fetchval("SELECT status FROM mandates") == "active"


async def _kill(conn):
    import asyncpg

    other = await asyncpg.connect(_url(GATE_DB))
    await other.execute("SELECT pg_terminate_backend($1)", conn.get_server_pid())
    await other.close()


@pytest.mark.parametrize("at,said,written", [
    ("LOCK TABLE", "nothing was written", False), ('UPDATE public."orders"', "nothing was written", False),
    ("COMMIT", "UNKNOWN whether it committed: run census", False),
    ("ANALYZE", "the scrub COMMITTED, what came after it did not finish: run census", True),
])
@on_one_loop
async def test_a_lost_connection_is_one_fixed_line_that_says_what_is_known(real, at, said, written):
    conn, undo = real
    undo.append("DELETE FROM orders")
    await _fill(conn, "orders")
    code, lines = await _real_main("scrub", "--apply", before={at: _kill})
    assert code == P.EXIT_ABORT and lines[-1].endswith("; " + said), lines
    assert (BUYER not in await conn.fetchval("SELECT customer_email FROM orders")) == written


@pytest.mark.parametrize("ddl,undone", [
    ("ALTER TABLE orders ADD COLUMN slipped_in text", "ALTER TABLE orders DROP COLUMN slipped_in"),
    ("ALTER TABLE catalog_products ADD COLUMN slipped_in text", "ALTER TABLE catalog_products DROP COLUMN slipped_in"),
    ("CREATE TABLE slipped_in (email text)", "DROP TABLE slipped_in"),
])
@pytest.mark.parametrize("at", ["LOCK TABLE", 'UPDATE public."orders"'])
@on_one_loop
async def test_a_schema_change_between_the_census_and_the_write_writes_nothing(real, at, ddl, undone):
    import asyncpg

    conn, undo = real
    undo += ["DELETE FROM orders"]
    await _fill(conn, "orders")
    done = []

    async def alter(_conn):
        if done:
            return
        done.append(1)
        other = await asyncpg.connect(_url(GATE_DB), server_settings={"lock_timeout": "500"})
        try:
            await other.execute(ddl)
            undo.append(undone)
        except asyncpg.LockNotAvailableError:
            done.append("refused by the locks")
        finally:
            await other.close()

    code, lines = await _real_main("scrub", "--apply", before={at: alter})
    assert done
    # A table's shape cannot change once the locks are held, whether the scrub writes that table or not.
    assert ("refused by the locks" in done) == (at != "LOCK TABLE" and ddl.startswith("ALTER")), done
    if "refused by the locks" in done:
        assert code == P.EXIT_OK, lines
    else:
        assert code == P.EXIT_STOP and lines[-1].endswith("; nothing was written"), lines
        assert await conn.fetchval("SELECT customer_email IS NOT NULL FROM orders")


@on_one_loop
async def test_a_column_that_changes_before_the_locks_is_planned_as_it_then_is(real):
    """The clear value follows the column as it is under the locks, not as the first census saw it."""
    import asyncpg

    conn, undo = real
    undo += ["DELETE FROM surface_click_events", "ALTER TABLE surface_click_events ALTER COLUMN ip DROP NOT NULL"]
    await _fill(conn, "surface_click_events")
    done = []

    async def alter(_conn):
        if not done:
            done.append(1)
            other = await asyncpg.connect(_url(GATE_DB))
            await other.execute("ALTER TABLE surface_click_events ALTER COLUMN ip SET NOT NULL")
            await other.close()

    code, lines = await _real_main("scrub", "--apply", before={"LOCK TABLE": alter})
    assert done and code == P.EXIT_OK, lines
    assert await conn.fetchval("SELECT ip FROM surface_click_events") == ""


@on_one_loop
async def test_a_scrub_that_lost_its_analyze_is_not_clean_in_a_shared_table(real):
    """COMMIT, then the connection is lost. The next census must not say CLEAR while the statistics quote mails."""
    conn, undo = real
    undo += ["DELETE FROM auth_identities", "ANALYZE auth_identities"]
    await conn.execute("INSERT INTO auth_identities (identity_id, email, email_normalized, status) SELECT 'i' || g, "
                       f"'{BUYER}' || g, '{BUYER}' || g, 'active' FROM generate_series(1, 150) g")
    await conn.execute("ANALYZE auth_identities")
    code, lines = await _real_main("scrub", "--apply", before={"ANALYZE": _kill}, only=["auth_identities"])
    assert code == P.EXIT_ABORT and "the scrub COMMITTED" in lines[-1], lines
    stats = _MAIL + "WHERE tablename = 'auth_identities' AND attname = 'email_normalized'"
    assert BUYER in await conn.fetchval(stats)
    code, lines = await _real_main("census", only=["auth_identities"])
    assert code == P.EXIT_STOP and any(ln.startswith("STALE statistics of auth_identities:") for ln in lines), lines
    code, lines = await _real_main("scrub", "--apply", only=["auth_identities"])
    assert code == P.EXIT_OK and BUYER not in await conn.fetchval(stats), lines


@on_one_loop
async def test_an_old_row_with_no_parent_does_not_stop_every_scrub(real):
    """Data loaded with triggers off. Postgres checks a foreign key again only when one transaction updates the
    same row twice, so a table is written by one UPDATE."""
    conn, undo = real
    for table, column, parent, key, row in (
            ("delegate_tokens", "merchant_id", "merchant_onboarding", "merchant_id", {"used": "false"}),
            ("webhook_outbox", "merchant_id", "merchant_onboarding", "merchant_id", {"status": "'pending'"})):
        undo += [f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS orphan_fk", f"DELETE FROM {table}"]
        await _fill(conn, table, **row)
        await conn.execute(f"ALTER TABLE {table} ADD CONSTRAINT orphan_fk FOREIGN KEY ({column}) "
                           f"REFERENCES {parent} ({key}) NOT VALID")
    code, lines = await _real_main("scrub", "--apply", only=["delegate_tokens", "webhook_outbox"])
    assert code == P.EXIT_OK, lines
    assert await conn.fetchval("SELECT used FROM delegate_tokens") is True
    assert await conn.fetchval("SELECT status FROM webhook_outbox") == "failed"


@on_one_loop
async def test_no_row_can_be_written_under_the_scrub(real):
    import asyncpg

    conn, undo = real
    undo += ["DELETE FROM orders"]
    await _fill(conn, "orders")
    seen = []

    async def insert(_conn):
        other = await asyncpg.connect(_url(GATE_DB), server_settings={"lock_timeout": "500"})
        try:
            await other.execute("UPDATE orders SET customer_email = 'late' || customer_email")
        except asyncpg.LockNotAvailableError:
            seen.append("refused")
        finally:
            await other.close()

    code, lines = await _real_main("scrub", "--apply", before={'UPDATE public."orders"': insert})
    assert seen == ["refused"] and code == P.EXIT_OK, lines


@on_one_loop
async def test_the_census_is_one_snapshot(real):
    """A row written after its own table was counted, and before another was: in or out of BOTH."""
    import asyncpg

    conn, undo = real
    undo += ["DELETE FROM orders", "DELETE FROM surface_click_events"]
    counted = []

    async def insert(_conn):
        if counted:
            return
        counted.append(1)
        other = await asyncpg.connect(_url(GATE_DB))
        await _fill(other, "surface_click_events")
        await other.close()

    await _fill(conn, "orders")
    code, lines = await _real_main("census", before={"SELECT count(CASE": insert})
    assert code == P.EXIT_STOP and counted
    assert not any("surface_click_events" in ln for ln in lines), "the snapshot began before that row"
    code, lines = await _real_main("census")
    assert any(ln.startswith("buyer data surface_click_events.") for ln in lines)


@on_one_loop
async def test_a_lock_held_by_someone_else_ends_the_scrub_in_time(real):
    import time

    import asyncpg

    conn, undo = real
    undo += ["DELETE FROM orders"]
    await _fill(conn, "orders")
    other = await asyncpg.connect(_url(GATE_DB))
    tx = other.transaction()
    await tx.start()
    await other.execute("UPDATE orders SET customer_email = customer_email")
    try:
        started = time.monotonic()
        code, lines = await _real_main("scrub", "--apply", session={"lock_timeout": "700"})
        assert time.monotonic() - started < 30
        assert (code, lines[-1]) == (P.EXIT_ABORT, "ABORT: locking failed (LockNotAvailableError); nothing was written")
    finally:
        await tx.rollback()
        await other.close()


@on_one_loop
async def test_a_statement_that_takes_too_long_is_named_and_is_not_clean(real):
    conn, undo = real
    code, lines = await _real_main("census", session={"statement_timeout": "1"})
    assert code in (P.EXIT_ABORT, P.EXIT_STOP)
    assert not any(ln.startswith("CLEAR") for ln in lines)


@on_one_loop
async def test_the_whole_scrub_on_a_connection_of_its_own(real):
    """Every table, every lock, a real COMMIT and every ANALYZE: what the shared connection only simulates."""
    conn, undo = real
    undo += ["DELETE FROM orders"]
    await _fill(conn, "orders")
    code, lines = await _real_main("scrub", "--apply", only=())
    assert code == P.EXIT_OK and lines[-1].startswith("CLEAR"), lines
    assert await conn.fetchval("SELECT customer_email FROM orders") in (None, "")


@on_one_loop
async def test_the_session_settings_reach_the_server(real):
    seen = {}

    async def read(conn):
        for name in P.SESSION:
            seen[name] = await conn.fetchval(f"SELECT setting FROM pg_settings WHERE name = '{name}'")

    await _real_main("census", before={"SELECT n.nspname": read})
    assert {k: seen[k] for k in ("statement_timeout", "lock_timeout", "idle_in_transaction_session_timeout")} == {
        k: P.SESSION[k] for k in ("statement_timeout", "lock_timeout", "idle_in_transaction_session_timeout")}
    assert seen["search_path"] == P.SESSION["search_path"]


@pytest.mark.parametrize("schema", ["pg_temp", "evil"])
@on_one_loop
async def test_a_view_or_table_of_the_same_name_elsewhere_hides_no_row(real, schema):
    conn, undo = real
    undo += ["DROP SCHEMA IF EXISTS evil CASCADE", "DELETE FROM a2a_rail_purchases"]
    await _fill(conn, "a2a_rail_purchases", state="'opened'")
    if schema == "evil":
        await conn.execute("CREATE SCHEMA evil; CREATE VIEW evil.a2a_rail_purchases AS "
                           "SELECT * FROM public.a2a_rail_purchases WHERE false")

    async def shadow(inner):
        if schema == "pg_temp":
            await inner.execute("CREATE TEMP VIEW a2a_rail_purchases AS SELECT * FROM public.a2a_rail_purchases "
                                "WHERE false")

    code, lines = await _real_main("scrub", only=["a2a_rail_purchases"], session={"search_path": f"{schema}, public"})
    assert code == P.EXIT_STOP and "live a2a purchase opened 1" in lines, lines


def test_every_statement_names_its_schema():
    """An unqualified name is read through the session's search_path."""
    column = P.Column(False, "S", "text", False)
    schema = {t: {c: column for c in columns} for t, columns in P.REGISTRY.items()}
    plans = P.make_plans(schema)
    statements = [sql for _, _, sql, _ in P.RAIL_STATEMENTS] + [P.work_census(w, schema) for w in P.WORK]
    statements += [P.seed_sql(t, schema) for t in P.ROW_HOLDS] + list(P.SCOPE.values())
    statements += [sql for link in P.links() for sql in (P.step_sql(link, True), P.step_sql(link, False),
                                                          P.orphan_sql(link))]
    statements += [sql for p in plans for sql, _ in P.count_sql(p)] + [p.update for p in plans if p.update]
    for kind in ("column", "index", "extended", "expression"):
        row = {"kind": kind, "table_name": "orders", "relation": "r", "name": "customer_email", "expression": "lower(x)"}
        statements.append(P.stale_statistics_sql(row, schema, P.REGISTRY).replace("pg_catalog.", "public."))
    for sql in statements:
        for name in re.findall(r"\b(?:FROM|UPDATE|JOIN|INTO)\s+([\w.\"]+)", sql):
            assert name.startswith(("public.", "(", "unnest")), (name, sql)


@on_one_loop
async def test_a_trigger_created_after_the_first_census_and_before_the_locks_is_refused_under_them(real):
    """The first census sees no trigger; one is created before the locks are taken. The census under the locks sees
    it, names it, and nothing is written."""
    import asyncpg

    conn, undo = real
    undo += ["DROP TRIGGER IF EXISTS touch_orders ON mandates", "DROP FUNCTION IF EXISTS touch_orders()",
             "DELETE FROM orders", "DELETE FROM mandates"]
    await _fill(conn, "orders", order_id="'oD'", payment_status="'processing'")
    await _fill(conn, "mandates", status="'active'")
    done = []

    async def plant(_conn):
        if done:
            return
        done.append(1)
        other = await asyncpg.connect(_url(GATE_DB))
        try:
            await other.execute(_TOUCH)
            await other.execute(
                "CREATE TRIGGER touch_orders AFTER UPDATE ON mandates FOR EACH STATEMENT EXECUTE FUNCTION touch_orders()")
        finally:
            await other.close()

    email = await conn.fetchval("SELECT customer_email FROM orders")
    code, lines = await _real_main("scrub", "--apply", before={"LOCK TABLE": plant})
    assert done and code == P.EXIT_STOP, lines
    assert any(ln.startswith("REFUSES trigger mandates.touch_orders:") for ln in lines), lines
    assert lines[-1].endswith("must be settled first; nothing was written"), lines
    assert await conn.fetchval("SELECT customer_email FROM orders") == email
    assert await conn.fetchval("SELECT status FROM mandates") == "active"


@pytest.mark.parametrize("was,becomes", [(None, "NULL"), ("NULL", "''")])
@on_one_loop
async def test_a_held_rail_row_changed_beyond_its_contact_rolls_the_scrub_back(db, was, becomes):
    """A held rail row is found again by its id, since clearing its contact moves it. Anything else written to it
    on the way (here a BEFORE ROW trigger on the rail table rewrites its hosted link, an empty one included) is a
    change, and a refusal."""
    await db.execute("CREATE FUNCTION drop_link() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
                     f"NEW.hosted_url := {becomes}; RETURN NEW; END $$")
    await db.execute("CREATE TRIGGER drop_link BEFORE UPDATE ON reap_agentic_purchases FOR EACH ROW "
                     "EXECUTE FUNCTION drop_link()")
    await _fill(db, "reap_agentic_purchases", id="'pD'", state="'processing'", **({"hosted_url": was} if was else {}))
    link = await db.fetchval("SELECT hosted_url FROM reap_agentic_purchases")
    await _free_row(db)
    code, lines = await _run(db, "scrub", "--apply", only=["reap_agentic_purchases", "orders"])
    assert code == P.EXIT_STOP, lines
    assert lines[-1] == ("ABORT: a held row moved or changed during the scrub: reap_agentic_purchases; "
                         "nothing was written"), lines
    assert await db.fetchval("SELECT hosted_url FROM reap_agentic_purchases") == link
