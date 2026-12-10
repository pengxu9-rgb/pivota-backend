"""Migration 310 (ADR-033 phase 1 P6: an excluded seller's product rows are never served) on the PRODUCTION dialect.

Picked up by .github/workflows/postgres-dialect-gate.yml through the `tests/test_*_postgres.py` glob. It builds a
PRIVATE database (created here and dropped here, never the shared gate database: the trigger must not reach the other
gate files' tables), with the locale of DATABASE_URL's database, from the models and every migration in version order
(303 and 304 included; 307 and 310 left out), then applies 307 and 310 with their one-off runner
(scripts/ops/apply_parted_migration.py), part by part. Then it holds:

  * the contract with BOTH writers of catalog_row_trust, each by its own statement: the gateway's UPSERT_SQL
    (PIVOTA-Agent src/services/catalogRowTrustUpserter.js, copied below verbatim and pinned by sha to gateway main
    98e1c4d94; compared with that commit when a PIVOTA-Agent checkout sits beside this repo) and the backend's
    _UPSERT_SQL (services/catalog_row_trust_upserter.py), plus the backend's real writer on a real product row:
      - guard in force: the first upsert of an excluded seller's row writes blocked / quarantined with
        SELLER_EXCLUDED once;
      - an identical second upsert updates nothing (the row's xmin and codes unchanged): the upsert's own WHERE
        compares against EXCLUDED, which holds the row as the trigger left it;
      - guard switched off: the next upsert releases the row to what the policy computed;
      - a row the policy computed 'blocked' for its own reason is left exactly as written;
      - a subject with no exclusion, and a subject that is not a product, are left exactly as written;
      - no settings row counts as in force;
  * the preview (preview_serving_decisions) says 'blocked' exactly when the next upsert would write it, also when
    the backend connects as a role that owns nothing and may not call the rule (it reads seller_exclusion_trust_preview);
  * catalog_row_trust carries one trigger, this one, and its definition is the one part 5 verifies; set ENABLE REPLICA
    it is live for neither the preview nor the writes, set ENABLE ALWAYS for both;
  * COPY, a multi-row INSERT ... SELECT and UPDATE ... FROM all fire it;
  * part 1 refuses without the settings row;
  * the guard runs as its owner: a role given writes on catalog_row_trust after the apply needs nothing more, and
    cannot call the rule itself; a session's temp tables cannot stand in for the rule's tables;
  * guard_missing() is empty, and names each break (not SECURITY DEFINER, unpinned, callable by PUBLIC);
  * the rule's column dependencies refuse 307's down file and dropping 303's settings while 310 stands;
  * the down file refuses while the guard is switched on, then reverts 310; facing a transaction that holds settings it
    gives up within 0.5 s, changing nothing, and the writer goes on; a second apply is a no-op.

    DATABASE_URL=postgresql://postgres@localhost:5432/postgres \\
        .venv/bin/python -m pytest tests/test_seller_exclusion_trust_guard_postgres.py

THIS MODULE MUST NOT IMPORT `main` (the gate runs every `*_postgres.py` in one process).
"""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import pkgutil
import re
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://")

pytestmark = pytest.mark.skipif(
    not _IS_PG,
    reason="needs a Postgres DATABASE_URL: this is the production-dialect gate; see the module docstring",
)

_REPO = Path(__file__).resolve().parents[1]
_M307 = _REPO / "db/migrations/307_seller_exclusion_mark.sql.disabled"
_M307_DOWN = _REPO / "db/migrations/down/307_seller_exclusion_mark_down.sql"
_M310 = _REPO / "db/migrations/310_seller_exclusion_trust_guard.sql.disabled"
_M310_DOWN = _REPO / "db/migrations/down/310_seller_exclusion_trust_guard_down.sql"
_RUNNER = _REPO / "scripts/ops/apply_parted_migration.py"
_PRIVATE_DB = f"seller_excl_trust_{os.getpid()}_test"
DOMAIN = "examplestore.test"
OTHER = "otherstore.test"

#: The gateway's writer, verbatim: PIVOTA-Agent src/services/catalogRowTrustUpserter.js `const UPSERT_SQL` at gateway
#: main 98e1c4d94 (the template literal's content, between the backticks).
GATEWAY_COMMIT = "98e1c4d94"
GATEWAY_UPSERT_SQL_SHA256 = "c552307e5dbac629ae9b1fc2d90f7e237cb3ee91be34a11052ba999d98596c02"
GATEWAY_UPSERT_SQL = """
  INSERT INTO catalog_row_trust (
    subject_type, subject_key,
    product_key, source_listing_ref, content_key, source_id, source_domain,
    source_lifecycle_state, source_last_checked_at,
    identity_status, identity_confidence,
    matched_product_key, matched_content_key, matched_sellable_item_group_id,
    freshness_state, last_verified_at, verification_source,
    serving_decision, serving_reason_codes,
    manual_override_id, policy_version, updated_at
  ) VALUES (
    $1, $2,
    $3, $4, $5, $6, $7,
    $8, $9,
    $10, $11,
    $12, $13, $14,
    $15, $16, $17,
    $18, $19,
    $20, $21, now()
  )
  ON CONFLICT (subject_type, subject_key) DO UPDATE SET
    product_key = EXCLUDED.product_key,
    source_listing_ref = EXCLUDED.source_listing_ref,
    content_key = EXCLUDED.content_key,
    source_id = EXCLUDED.source_id,
    source_domain = EXCLUDED.source_domain,
    source_lifecycle_state = EXCLUDED.source_lifecycle_state,
    source_last_checked_at = EXCLUDED.source_last_checked_at,
    identity_status = EXCLUDED.identity_status,
    identity_confidence = EXCLUDED.identity_confidence,
    matched_product_key = EXCLUDED.matched_product_key,
    matched_content_key = EXCLUDED.matched_content_key,
    matched_sellable_item_group_id = EXCLUDED.matched_sellable_item_group_id,
    freshness_state = EXCLUDED.freshness_state,
    last_verified_at = EXCLUDED.last_verified_at,
    verification_source = EXCLUDED.verification_source,
    serving_decision = EXCLUDED.serving_decision,
    serving_reason_codes = EXCLUDED.serving_reason_codes,
    manual_override_id = EXCLUDED.manual_override_id,
    policy_version = EXCLUDED.policy_version,
    updated_at = now()
  WHERE catalog_row_trust.policy_version <> EXCLUDED.policy_version
     OR catalog_row_trust.serving_decision <> EXCLUDED.serving_decision
     OR catalog_row_trust.serving_reason_codes <> EXCLUDED.serving_reason_codes
     OR catalog_row_trust.source_lifecycle_state <> EXCLUDED.source_lifecycle_state
     OR catalog_row_trust.identity_status <> EXCLUDED.identity_status
"""

#: What part 5 compares pg_get_triggerdef against (the file's own literal, unescaped).
TRIGGER_DEF = (
    "CREATE TRIGGER zz_catalog_row_trust_exclusion_guard BEFORE INSERT OR UPDATE ON public.catalog_row_trust "
    "FOR EACH ROW WHEN (((new.subject_type = 'product'::text) AND (new.serving_decision <> 'blocked'::text))) "
    "EXECUTE FUNCTION catalog_row_trust_exclusion_guard()"
)


#: Gateway-owned tables the backend's trust join reads (the columns it names), as
#: tests/test_crawl_fresh_trust_postgres.py declares them; IF NOT EXISTS, so a model or migration that owns one wins.
_GATEWAY_JOIN_TABLES = (
    "CREATE TABLE IF NOT EXISTS retailer_ingest_jobs (id text PRIMARY KEY, domain text, brand text, options jsonb)",
    "CREATE TABLE IF NOT EXISTS content_canonical_election (content_key text PRIMARY KEY, canonical_sig_id text, "
    "basis text, elected_at timestamptz)",
    "CREATE TABLE IF NOT EXISTS pdp_identity_listing (source_listing_ref text, product_id text, merchant_id text, "
    "identity_status text, identity_confidence numeric, live_read_enabled boolean, review_required boolean, "
    "sellable_item_group_id text, product_line_id text, review_family_id text)",
    "CREATE TABLE IF NOT EXISTS pdp_identity_override (id text, source_listing_ref text, action_type text, "
    "active boolean, updated_at timestamptz, created_at timestamptz)",
    "CREATE TABLE IF NOT EXISTS merchant_stores (merchant_id text, platform text, domain text, status text, "
    "is_primary boolean, store_id text, last_sync timestamptz, updated_at timestamptz, created_at timestamptz, id text)",
)


# ── the private database ─────────────────────────────────────────────────────────────────────────────────────


def _private_url() -> str:
    from urllib.parse import urlsplit, urlunsplit

    parts = urlsplit(DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://"))
    return urlunsplit(parts._replace(path=f"/{_PRIVATE_DB}"))


def _version_key(path: Path) -> list:
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", path.name)]


def _run_raw(raw, sql: str) -> None:
    from psycopg2 import extensions

    cursor = raw.cursor()
    try:
        cursor.execute(sql)
    finally:
        cursor.close()
        if raw.info.transaction_status != extensions.TRANSACTION_STATUS_IDLE:
            reset = raw.cursor()
            try:
                reset.execute("ROLLBACK")
            finally:
                reset.close()


def _runner():
    import importlib.util

    spec = importlib.util.spec_from_file_location("apply_parted_migration", _RUNNER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _with_options(url: str, options: str) -> str:
    from urllib.parse import quote

    return f"{url}{'&' if '?' in url else '?'}options={quote(options)}"


def _run_runner(url: str, *args: str, options: str = ""):
    """(exit code, printed lines, the DONE summary) of one runner invocation, bounded by the session's own timeouts
    and a wall clock."""
    from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout

    lines: List[str] = []
    pool = ThreadPoolExecutor(max_workers=1)
    session = "-c lock_timeout=20s -c statement_timeout=120s" + (" " + options if options else "")
    future = pool.submit(_runner().run, list(args), out=lines.append, url=_with_options(url, session))
    try:
        code = future.result(timeout=90)
    except FutureTimeout:
        raise AssertionError("the runner did not finish in 90 s: " + "\n".join(lines))
    finally:
        pool.shutdown(wait=False)
    done = json.loads(lines[-1].split(" ", 1)[1])
    return code, lines, done


def _apply(url: str, path: Path) -> None:
    code, lines, done = _run_runner(url, str(path), "--apply")
    assert code == 0 and done["status"] == "applied", "\n".join(lines)


class _Private:
    def __init__(self, url: str) -> None:
        self.url = url

    def raw(self):
        import psycopg2

        conn = psycopg2.connect(self.url)
        conn.autocommit = True
        conn.set_client_encoding("UTF8")
        return conn


@pytest.fixture(scope="module")
def private():
    """Models, every migration but 307 and 310 in version order; then 307 and 310 by their runner."""
    import psycopg2
    from sqlalchemy import create_engine

    import db  # noqa: F401
    for mod in pkgutil.iter_modules([str(_REPO / "db")]):
        if mod.name != "migrations":
            try:
                importlib.import_module(f"db.{mod.name}")
            except Exception:  # noqa: BLE001 - a module that will not import owns no tables
                pass
    from db.database import metadata
    from db.sql_migrations import list_hand_applied_migration_files

    admin = psycopg2.connect(DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://"))
    admin.autocommit = True
    try:
        with admin.cursor() as cur:
            cur.execute("SELECT datcollate, datctype FROM pg_database WHERE datname = current_database()")
            collate, ctype = cur.fetchone()
            cur.execute(f'DROP DATABASE IF EXISTS "{_PRIVATE_DB}"')
            cur.execute(f'CREATE DATABASE "{_PRIVATE_DB}" TEMPLATE template0 ENCODING \'UTF8\' '
                        f'LC_COLLATE %s LC_CTYPE %s', (collate, ctype))
    except psycopg2.Error as exc:
        admin.close()
        pytest.fail(f"could not create the private database {_PRIVATE_DB!r}: {exc} (this gate needs CREATEDB)")
    url = _private_url()
    try:
        engine = create_engine(url, future=True)
        metadata.create_all(engine, checkfirst=True)
        engine.dispose()
        raw = psycopg2.connect(url)
        raw.autocommit = True
        raw.set_client_encoding("UTF8")
        try:
            paths = list((_REPO / "db" / "migrations").glob("*.sql"))
            paths += [Path(p) for p in list_hand_applied_migration_files(str(_REPO)) if Path(p) not in (_M307, _M310)]
            for path in sorted(paths, key=_version_key):
                try:
                    _run_raw(raw, path.read_text("utf-8"))
                except Exception:  # noqa: BLE001 - as the prepare gate: a file that cannot apply costs coverage
                    pass
            for statement in _GATEWAY_JOIN_TABLES:
                _run_raw(raw, statement)
            with raw.cursor() as cur:
                cur.execute("SELECT to_regclass('seller_admissions') IS NOT NULL, "
                            "to_regclass('catalog_row_trust') IS NOT NULL, "
                            "EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'seller_admissions_guard_update')")
                assert cur.fetchone() == (True, True, True), "303, 304 or catalog_row_trust did not build"
        finally:
            raw.close()
        _apply(url, _M307)
        _apply(url, _M310)
        yield _Private(url)
    finally:
        try:
            with admin.cursor() as cur:
                cur.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                            "WHERE datname = %s AND pid <> pg_backend_pid()", (_PRIVATE_DB,))
                cur.execute(f'DROP DATABASE IF EXISTS "{_PRIVATE_DB}"')
        finally:
            admin.close()


@pytest.fixture
def raw(private):
    conn = private.raw()
    try:
        _reset(conn)
        yield conn
    finally:
        conn.close()


@pytest.fixture
async def pg(private):
    from databases import Database

    conn = private.raw()
    try:
        _reset(conn)
    finally:
        conn.close()
    db = Database(private.url)
    await db.connect()
    try:
        yield db
    finally:
        await db.disconnect()


def _reset(raw) -> None:
    with raw.cursor() as cur:
        for table in ("catalog_row_trust", "catalog_offers", "external_product_seeds", "catalog_products",
                      "index_pipeline_state", "seller_exclusion_remark_queue"):
            cur.execute(f"DELETE FROM {table}")
        cur.execute("ALTER TABLE seller_admissions DISABLE TRIGGER USER")
        try:
            cur.execute("DELETE FROM seller_admissions")
        finally:
            cur.execute("ALTER TABLE seller_admissions ENABLE TRIGGER USER")
        cur.execute("UPDATE seller_admission_settings SET marking = TRUE, trust_exclusion_on_since = now()")


# ── rows ─────────────────────────────────────────────────────────────────────────────────────────────────────


def _q(raw, sql: str, params: Any = None) -> List[tuple]:
    with raw.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall() if cur.description else []


def _one(raw, sql: str, params: Any = None) -> Any:
    rows = _q(raw, sql, params)
    assert len(rows) == 1, rows
    return rows[0][0] if len(rows[0]) == 1 else rows[0]


def _guard(raw, on: bool) -> None:
    _q(raw, "UPDATE seller_admission_settings SET trust_exclusion_on_since = "
            + ("now()" if on else "NULL"))


def _exclude(raw, domain: str = DOMAIN) -> int:
    return int(_one(raw, "INSERT INTO seller_admissions (selling_domain, brand_key, market, tier, "
                         "covered_merchant_ids, origin) VALUES (%s, '*', '*', 'excluded', '{}', 'person') RETURNING id",
                    (domain,)))


def _product(raw, pk: str, domain: str = DOMAIN) -> Optional[int]:
    """A product row (307's trigger marks it when its domain is excluded); returns its mark."""
    _q(raw, "INSERT INTO catalog_products (product_key, merchant_id, platform, source_product_id, title, "
            "content_key, catalog_track, sync_status, source_system, source_domain) "
            "VALUES (%s, 'merch_obs_0123456789abcdef', 'external_seed', %s, 'fixture', %s, 'external_referral', "
            "'live', 'external_product_seeds_mirror_v1', %s)",
       (pk, f"slug_{pk}", f"ck_{pk}", domain))
    return _one(raw, "SELECT excluded_by_admission_id FROM catalog_products WHERE product_key = %s", (pk,))


def _trust(pk: str, *, decision: str = "public", codes=("PUBLIC_PASSTHROUGH",), lifecycle: str = "active",
           subject_type: str = "product") -> Dict[str, Any]:
    """A computed trust row as both writers hold it: the policy's own output, its verdict set by the case."""
    from services.catalog_trust_policy import derive_trust

    trust = dict(derive_trust({"subject_type": subject_type, "subject_key": pk, "product_key": pk}))
    trust.update(serving_decision=decision, serving_reason_codes=list(codes), source_lifecycle_state=lifecycle)
    return trust


def _params(trust: Dict[str, Any]) -> Dict[str, Any]:
    from services.catalog_row_trust_upserter import _trust_to_params

    return _trust_to_params(trust)


@contextmanager
def _gateway(raw):
    """The gateway's statement, prepared as node-postgres sends it ($1..$21 typed by the INSERT's columns)."""
    with raw.cursor() as cur:
        cur.execute("PREPARE gw_upsert AS " + GATEWAY_UPSERT_SQL)
    try:
        yield
    finally:
        with raw.cursor() as cur:
            cur.execute("DEALLOCATE gw_upsert")


def _gw_upsert(raw, trust: Dict[str, Any]) -> int:
    """One gateway upsert; its row count (0 when the upsert's WHERE found nothing to change)."""
    values = list(_params(trust).values())  # trustToParams' order is the column list's
    assert len(values) == 21
    with raw.cursor() as cur:
        cur.execute("EXECUTE gw_upsert (" + ", ".join(["%s"] * 21) + ")", values)
        return cur.rowcount


def _stored(raw, pk: str, subject_type: str = "product"):
    """(decision, codes, lifecycle, xmin) of the stored row."""
    return _one(raw, "SELECT serving_decision, serving_reason_codes, source_lifecycle_state, CAST(xmin AS text) "
                     "FROM catalog_row_trust WHERE subject_type = %s AND subject_key = %s", (subject_type, pk))


BLOCKED_CODES = ["PUBLIC_PASSTHROUGH", "SELLER_EXCLUDED"]


# ── the gateway's statement is the one copied here ───────────────────────────────────────────────────────────


def test_the_copied_gateway_statement_is_pinned():
    # The comparison with a PIVOTA-Agent checkout is in tests/test_seller_exclusion_trust_guard_gateway_copy.py: it
    # skips where no checkout sits beside this repo (CI), and a skip fails this Postgres gate.
    assert hashlib.sha256(GATEWAY_UPSERT_SQL.encode("utf-8")).hexdigest() == GATEWAY_UPSERT_SQL_SHA256


def test_the_backends_statement_writes_the_same_columns_as_the_gateways():
    from services.catalog_row_trust_upserter import _UPSERT_SQL

    def norm(sql: str) -> str:
        return re.sub(r"\s+", " ", sql).strip()

    gateway = norm(GATEWAY_UPSERT_SQL)
    for n, name in reversed(list(enumerate(_params(_trust("k")), start=1))):
        gateway = gateway.replace(f"${n}", f":{name}")
    assert norm(_UPSERT_SQL) == gateway, "the twins' upserts differ: the contract below covers both only while equal"


# ── the contract: the gateway's statement ────────────────────────────────────────────────────────────────────


def test_gateway_in_force_blocks_once_and_a_second_identical_upsert_changes_nothing(raw):
    rid = _exclude(raw)
    assert _product(raw, "pk_excl") == rid
    with _gateway(raw):
        assert _gw_upsert(raw, _trust("pk_excl")) == 1
        decision, codes, lifecycle, xmin = _stored(raw, "pk_excl")
        assert (decision, codes, lifecycle) == ("blocked", BLOCKED_CODES, "quarantined")
        assert _gw_upsert(raw, _trust("pk_excl")) == 0
        assert _stored(raw, "pk_excl") == (decision, codes, lifecycle, xmin)


def test_gateway_guard_off_releases_the_row_on_its_next_upsert(raw):
    _exclude(raw)
    assert _product(raw, "pk_excl") is not None
    with _gateway(raw):
        _gw_upsert(raw, _trust("pk_excl"))
        assert _stored(raw, "pk_excl")[0] == "blocked"
        _guard(raw, False)
        assert _gw_upsert(raw, _trust("pk_excl")) == 1
        assert _stored(raw, "pk_excl")[:3] == ("public", ["PUBLIC_PASSTHROUGH"], "active")
        _guard(raw, True)  # and on again: the next upsert blocks it again
        assert _gw_upsert(raw, _trust("pk_excl")) == 1
        assert _stored(raw, "pk_excl")[:3] == ("blocked", BLOCKED_CODES, "quarantined")


def test_gateway_a_row_blocked_for_its_own_reason_is_left_as_written(raw):
    _exclude(raw)
    assert _product(raw, "pk_excl") is not None
    own = _trust("pk_excl", decision="blocked", codes=("INDEX_NOT_SERVING_ELIGIBLE",))
    with _gateway(raw):
        assert _gw_upsert(raw, own) == 1
        assert _stored(raw, "pk_excl")[:3] == ("blocked", ["INDEX_NOT_SERVING_ELIGIBLE"], "active")
        assert _gw_upsert(raw, own) == 0


def test_gateway_no_exclusion_and_not_a_product_are_left_as_written(raw):
    _exclude(raw)
    assert _product(raw, "pk_free", domain=OTHER) is None
    assert _product(raw, "pk_excl") is not None
    with _gateway(raw):
        assert _gw_upsert(raw, _trust("pk_free")) == 1
        assert _stored(raw, "pk_free")[:3] == ("public", ["PUBLIC_PASSTHROUGH"], "active")
        shadow = _trust("pk_free", decision="shadow", codes=("IDENTITY_REVIEW_REQUIRED_LIVE_READ",))
        assert _gw_upsert(raw, shadow) == 1
        assert _stored(raw, "pk_free")[:3] == ("shadow", ["IDENTITY_REVIEW_REQUIRED_LIVE_READ"], "active")
        # A subject that is not a product, keyed like the excluded product: the trigger's WHEN never fires.
        assert _gw_upsert(raw, _trust("pk_excl", subject_type="offer")) == 1
        assert _stored(raw, "pk_excl", "offer")[:3] == ("public", ["PUBLIC_PASSTHROUGH"], "active")


def test_a_hand_typed_update_back_to_public_is_blocked_again_with_the_code_once(raw):
    _exclude(raw)
    assert _product(raw, "pk_excl") is not None
    with _gateway(raw):
        _gw_upsert(raw, _trust("pk_excl"))
    _q(raw, "UPDATE catalog_row_trust SET serving_decision = 'public', source_lifecycle_state = 'active' "
            "WHERE subject_key = 'pk_excl'")
    assert _stored(raw, "pk_excl")[:3] == ("blocked", BLOCKED_CODES, "quarantined")


def test_no_settings_row_counts_as_in_force(raw):
    _exclude(raw)
    assert _product(raw, "pk_excl") is not None
    _guard(raw, False)
    raw.autocommit = False
    try:
        with raw.cursor() as cur:
            cur.execute("ALTER TABLE seller_admission_settings DISABLE TRIGGER USER")  # 303 refuses deletes
            cur.execute("DELETE FROM seller_admission_settings")
            assert cur.rowcount == 1
            cur.execute("PREPARE gw_upsert AS " + GATEWAY_UPSERT_SQL)
            cur.execute("EXECUTE gw_upsert (" + ", ".join(["%s"] * 21) + ")", list(_params(_trust("pk_excl")).values()))
            cur.execute("SELECT serving_decision, serving_reason_codes FROM catalog_row_trust "
                        "WHERE subject_key = 'pk_excl'")
            assert cur.fetchone() == ("blocked", BLOCKED_CODES)
    finally:
        raw.rollback()
        raw.autocommit = True
    assert _one(raw, "SELECT count(*) FROM seller_admission_settings") == 1


def test_a_lifted_exclusion_releases_on_the_next_upsert(raw):
    rid = _exclude(raw)
    assert _product(raw, "pk_excl") == rid
    with _gateway(raw):
        _gw_upsert(raw, _trust("pk_excl"))
        assert _stored(raw, "pk_excl")[0] == "blocked"
        _q(raw, "UPDATE seller_admissions SET withdrawn_at = now(), withdrawn_by = 'reviewer', "
                "withdraw_reason = 'lifted' WHERE id = %s", (rid,))
        _q(raw, "UPDATE catalog_products SET excluded_by_admission_id = NULL WHERE product_key = 'pk_excl'")
        assert _one(raw, "SELECT excluded_by_admission_id FROM catalog_products WHERE product_key = 'pk_excl'") is None
        assert _gw_upsert(raw, _trust("pk_excl")) == 1
        assert _stored(raw, "pk_excl")[:3] == ("public", ["PUBLIC_PASSTHROUGH"], "active")


# ── the contract: the backend's statement and its real writer ────────────────────────────────────────────────


async def test_backend_statement_in_force_blocks_once_and_a_second_identical_upsert_changes_nothing(pg, private):
    from services.catalog_row_trust_upserter import _UPSERT_SQL

    raw = private.raw()
    try:
        _exclude(raw)
        assert _product(raw, "pk_excl") is not None
        await pg.execute(_UPSERT_SQL, _params(_trust("pk_excl")))
        first = _stored(raw, "pk_excl")
        assert first[:3] == ("blocked", BLOCKED_CODES, "quarantined")
        await pg.execute(_UPSERT_SQL, _params(_trust("pk_excl")))
        assert _stored(raw, "pk_excl") == first
        _guard(raw, False)
        await pg.execute(_UPSERT_SQL, _params(_trust("pk_excl")))
        assert _stored(raw, "pk_excl")[:3] == ("public", ["PUBLIC_PASSTHROUGH"], "active")
        own = _trust("pk_excl", decision="blocked", codes=("INDEX_NOT_SERVING_ELIGIBLE",))
        _guard(raw, True)
        await pg.execute(_UPSERT_SQL, _params(own))
        assert _stored(raw, "pk_excl")[:3] == ("blocked", ["INDEX_NOT_SERVING_ELIGIBLE"], "active")
    finally:
        raw.close()


async def test_backend_real_writer_and_the_preview_agree_with_the_trigger(pg, private):
    """upsert_catalog_row_trust on real product rows, and preview_serving_decisions asked first: 'blocked' exactly
    for the excluded seller's row while the guard is on, the policy's own verdict otherwise."""
    from services.catalog_row_trust_upserter import preview_serving_decisions, upsert_catalog_row_trust

    raw = private.raw()
    try:
        _exclude(raw)
        assert _product(raw, "pk_excl") is not None
        assert _product(raw, "pk_free", domain=OTHER) is None
        for pk in ("pk_excl", "pk_free"):
            _q(raw, "INSERT INTO index_pipeline_state (content_key, serving_eligible) VALUES (%s, TRUE)", (f"ck_{pk}",))
            _q(raw, "INSERT INTO catalog_offers (offer_id, sku_key, product_key, merchant_id, list_price, "
                    "merchant_effective_price, currency, market, source_system, offer_payload, availability) "
                    "VALUES (%s, %s, %s, 'merch_obs_0123456789abcdef', 20.0, 20.0, 'USD', 'US', "
                    "'external_product_seeds_mirror_v1', '{\"declared_market\": \"US\"}', 'in_stock')",
               (f"offer_{pk}", f"{pk}::canonical", pk))
        _guard(raw, False)
        policy = await preview_serving_decisions(db=pg, product_keys=["pk_excl", "pk_free"])
        assert policy["pk_excl"] == policy["pk_free"] != "blocked", policy  # the cases below need a non-blocked row
        _guard(raw, True)
        preview = await preview_serving_decisions(db=pg, product_keys=["pk_excl", "pk_free"])
        assert preview == {"pk_excl": "blocked", "pk_free": policy["pk_free"]}
        for pk in ("pk_excl", "pk_free"):
            assert await upsert_catalog_row_trust(db=pg, product_key=pk) is True
        assert _stored(raw, "pk_excl")[0] == "blocked"
        assert "SELLER_EXCLUDED" in _stored(raw, "pk_excl")[1]
        assert _stored(raw, "pk_free")[0] == policy["pk_free"]
        assert "SELLER_EXCLUDED" not in _stored(raw, "pk_free")[1]
        _guard(raw, False)
        assert await preview_serving_decisions(db=pg, product_keys=["pk_excl"]) == {"pk_excl": policy["pk_excl"]}
        assert await upsert_catalog_row_trust(db=pg, product_key="pk_excl") is True
        assert _stored(raw, "pk_excl")[0] == policy["pk_excl"]
        # A disabled trigger: the preview no longer asks the rule, as the upsert no longer runs it.
        _guard(raw, True)
        _q(raw, "ALTER TABLE catalog_row_trust DISABLE TRIGGER zz_catalog_row_trust_exclusion_guard")
        try:
            assert await preview_serving_decisions(db=pg, product_keys=["pk_excl"]) == {"pk_excl": policy["pk_excl"]}
        finally:
            _q(raw, "ALTER TABLE catalog_row_trust ENABLE TRIGGER zz_catalog_row_trust_exclusion_guard")
    finally:
        raw.close()


# ── the trigger, its owner and its checks ────────────────────────────────────────────────────────────────────


def test_catalog_row_trust_carries_this_one_trigger_and_part_5s_definition(raw):
    """No other trigger on catalog_row_trust, here or in the gateway at 98e1c4d94 (its migrations create none): this
    BEFORE trigger has the last word on serving_decision."""
    rows = _q(raw, "SELECT tgname, pg_get_triggerdef(oid) FROM pg_trigger "
                   "WHERE tgrelid = 'public.catalog_row_trust'::regclass AND NOT tgisinternal")
    assert rows == [("zz_catalog_row_trust_exclusion_guard", TRIGGER_DEF)]
    assert _q(raw, "SELECT * FROM public.seller_exclusion_trust_guard_missing()") == []
    # The definition part 5 holds, under the search_path part 5 sets.
    _q(raw, "SET search_path = pg_catalog, public, pg_temp")
    try:
        assert _one(raw, "SELECT pg_get_triggerdef(oid) FROM pg_trigger "
                         "WHERE tgname = 'zz_catalog_row_trust_exclusion_guard'") == TRIGGER_DEF
    finally:
        _q(raw, "RESET search_path")
    assert "IF v_defs IS DISTINCT FROM ARRAY['" + TRIGGER_DEF.replace("'", "''") + "']" in _M310.read_text("utf-8")


@pytest.mark.parametrize("brk, expected", [
    ("ALTER FUNCTION public.seller_exclusion_trust_blocks(text) SECURITY INVOKER", "SECURITY DEFINER"),
    ("ALTER FUNCTION public.catalog_row_trust_exclusion_guard() SECURITY INVOKER", "SECURITY DEFINER"),
    ("ALTER FUNCTION public.seller_exclusion_trust_blocks(text) RESET search_path", "pinned"),
    ("ALTER FUNCTION public.catalog_row_trust_exclusion_guard() RESET row_security", "pinned"),
    ("GRANT EXECUTE ON FUNCTION public.seller_exclusion_trust_blocks(text) TO PUBLIC", "PUBLIC may call it"),
    ("GRANT EXECUTE ON FUNCTION public.catalog_row_trust_exclusion_guard() TO PUBLIC", "PUBLIC may call it"),
    ("DROP FUNCTION public.seller_exclusion_trust_blocks(text) CASCADE", "missing"),
    ("ALTER FUNCTION public.seller_exclusion_trust_preview(text[]) SECURITY INVOKER", "SECURITY DEFINER"),
    ("ALTER FUNCTION public.seller_exclusion_trust_preview(text[]) RESET search_path", "pinned"),
    ("REVOKE EXECUTE ON FUNCTION public.seller_exclusion_trust_preview(text[]) FROM PUBLIC", "PUBLIC may not call it"),
    ("DROP FUNCTION public.seller_exclusion_trust_preview(text[])", "missing"),
])
def test_guard_missing_names_each_break(raw, brk, expected):
    raw.autocommit = False
    try:
        with raw.cursor() as cur:
            cur.execute(brk)
            cur.execute("SELECT privilege FROM public.seller_exclusion_trust_guard_missing()")
            assert expected in [r[0] for r in cur.fetchall()]
    finally:
        raw.rollback()
        raw.autocommit = True
    assert _q(raw, "SELECT * FROM public.seller_exclusion_trust_guard_missing()") == []


def _login_url(url: str, role: str, password: str) -> str:
    from urllib.parse import quote, urlsplit, urlunsplit

    parts = urlsplit(url)
    host = parts.hostname or ""
    netloc = f"{quote(role)}:{quote(password)}@{host}" + (f":{parts.port}" if parts.port else "")
    return urlunsplit(parts._replace(netloc=netloc))


async def test_the_preview_runs_as_a_role_that_owns_nothing(private):
    """The backend may connect as any role: the preview reads through seller_exclusion_trust_preview (definer,
    PUBLIC may call it), never the rule, so a role with only SELECT on the tables the policy join reads gets the
    guard's answer."""
    import secrets

    from databases import Database

    from services.catalog_row_trust_upserter import preview_serving_decisions

    raw = private.raw()
    password = secrets.token_hex(16)
    try:
        _reset(raw)
        _exclude(raw)
        assert _product(raw, "pk_excl") is not None
        assert _product(raw, "pk_free", domain=OTHER) is None
        for pk in ("pk_excl", "pk_free"):
            _q(raw, "INSERT INTO index_pipeline_state (content_key, serving_eligible) VALUES (%s, TRUE)", (f"ck_{pk}",))
            _q(raw, "INSERT INTO catalog_offers (offer_id, sku_key, product_key, merchant_id, list_price, "
                    "merchant_effective_price, currency, market, source_system, offer_payload, availability) "
                    "VALUES (%s, %s, %s, 'merch_obs_0123456789abcdef', 20.0, 20.0, 'USD', 'US', "
                    "'external_product_seeds_mirror_v1', '{\"declared_market\": \"US\"}', 'in_stock')",
               (f"offer_{pk}", f"{pk}::canonical", pk))
        _q(raw, "DROP ROLE IF EXISTS trust_reader")
        _q(raw, "CREATE ROLE trust_reader LOGIN PASSWORD %s", (password,))
        _q(raw, "GRANT USAGE ON SCHEMA public TO trust_reader")
        _q(raw, "GRANT SELECT ON ALL TABLES IN SCHEMA public TO trust_reader")
        _q(raw, "REVOKE SELECT ON seller_admission_settings FROM trust_reader")  # nothing of the switch's
        reader = Database(_login_url(private.url, "trust_reader", password))
        await reader.connect()
        try:
            assert await reader.fetch_val("SELECT current_user") == "trust_reader"
            assert await reader.fetch_val("SELECT has_function_privilege('public.seller_exclusion_trust_blocks(text)', "
                                          "'EXECUTE')") is False
            preview = await preview_serving_decisions(db=reader, product_keys=["pk_excl", "pk_free"])
            assert preview["pk_excl"] == "blocked" and preview["pk_free"] != "blocked", preview
            _guard(raw, False)
            off = await preview_serving_decisions(db=reader, product_keys=["pk_excl", "pk_free"])
            assert off["pk_excl"] == off["pk_free"] == preview["pk_free"], off
        finally:
            await reader.disconnect()
    finally:
        _q(raw, "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = 'trust_reader'")
        _q(raw, "REVOKE ALL ON ALL TABLES IN SCHEMA public FROM trust_reader")
        _q(raw, "REVOKE ALL ON SCHEMA public FROM trust_reader")
        _q(raw, "DROP ROLE IF EXISTS trust_reader")
        raw.close()


async def test_a_trigger_set_enable_replica_is_not_live_for_the_preview_or_the_writes(pg, private):
    from services.catalog_row_trust_upserter import _seller_exclusion_trust_blocked_keys

    raw = private.raw()
    try:
        _exclude(raw)
        assert _product(raw, "pk_excl") is not None
        assert await _seller_exclusion_trust_blocked_keys(pg, ["pk_excl"]) == ["pk_excl"]
        for state in ("REPLICA", "ALWAYS"):
            _q(raw, f"ALTER TABLE catalog_row_trust ENABLE {state} TRIGGER zz_catalog_row_trust_exclusion_guard")
            try:
                blocked = await _seller_exclusion_trust_blocked_keys(pg, ["pk_excl"])
                with _gateway(raw):
                    _gw_upsert(raw, _trust("pk_excl"))
                stored = _stored(raw, "pk_excl")[0]
                _q(raw, "DELETE FROM catalog_row_trust")
            finally:
                _q(raw, "ALTER TABLE catalog_row_trust ENABLE TRIGGER zz_catalog_row_trust_exclusion_guard")
            if state == "REPLICA":  # fires only under session_replication_role = replica: not live
                assert (blocked, stored) == ([], "public")
            else:  # 'A' fires always: live
                assert (blocked, stored) == (["pk_excl"], "blocked")
    finally:
        raw.close()


def test_copy_multi_row_insert_select_and_update_from_all_fire_it(raw):
    _exclude(raw)
    for pk in ("pk_c", "pk_i1", "pk_i2", "pk_u"):
        assert _product(raw, pk) is not None
    t = _trust("pk_c")
    fixed = (t["identity_status"], t["freshness_state"], t["policy_version"])
    cols = ("subject_type, subject_key, product_key, serving_decision, serving_reason_codes, source_lifecycle_state, "
            "identity_status, freshness_state, policy_version")
    with raw.cursor() as cur:
        import io

        cur.copy_expert(f"COPY catalog_row_trust ({cols}) FROM STDIN",
                        io.StringIO("product\tpk_c\tpk_c\tpublic\t{PUBLIC_PASSTHROUGH}\tactive\t%s\t%s\t%s\n" % fixed))
        cur.execute(f"INSERT INTO catalog_row_trust ({cols}) SELECT 'product', k, k, 'public', "
                    "ARRAY['PUBLIC_PASSTHROUGH'], 'active', %s, %s, %s "
                    "FROM unnest(ARRAY['pk_i1', 'pk_i2', 'pk_u']) AS k", fixed)
    _guard(raw, False)
    _q(raw, "UPDATE catalog_row_trust SET serving_decision = 'public', serving_reason_codes = ARRAY['PUBLIC_PASSTHROUGH'], "
            "source_lifecycle_state = 'active' WHERE subject_key = 'pk_u'")
    assert _stored(raw, "pk_u")[0] == "public"
    _guard(raw, True)
    _q(raw, "UPDATE catalog_row_trust t SET serving_decision = 'public' FROM catalog_products p "
            "WHERE p.product_key = t.subject_key AND t.subject_key = 'pk_u'")
    for pk in ("pk_c", "pk_i1", "pk_i2", "pk_u"):
        assert _stored(raw, pk)[:3] == ("blocked", BLOCKED_CODES, "quarantined"), pk


def test_the_preview_stays_callable_by_public_under_default_privileges_that_withhold_execute(raw):
    """Part 3 grants EXECUTE on the preview to PUBLIC explicitly: where ALTER DEFAULT PRIVILEGES takes EXECUTE from new
    functions, parts 2 and 3 still leave the preview callable (and part 3 passes)."""
    from db.sql_migrations import split_parts

    parts = {n: ss for n, _, ss in split_parts(_M310.read_text("utf-8"))}
    raw.autocommit = False
    try:
        with raw.cursor() as cur:
            cur.execute("ALTER DEFAULT PRIVILEGES REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC")
            cur.execute("DROP FUNCTION public.seller_exclusion_trust_preview(text[])")
            for name in ("2-functions", "3-grants"):
                for statement in parts[name]:
                    cur.execute(statement)
            cur.execute("SELECT has_function_privilege('public', 'public.seller_exclusion_trust_preview(text[])', "
                        "'EXECUTE')")
            assert cur.fetchone() == (True,)
            cur.execute("SELECT * FROM public.seller_exclusion_trust_guard_missing()")
            assert cur.fetchall() == []
    finally:
        raw.rollback()
        raw.autocommit = True
    assert _q(raw, "SELECT * FROM public.seller_exclusion_trust_guard_missing()") == []


def test_part_4_reruns_behind_a_reader_and_reenables_a_replica_trigger(raw, private):
    """A rerun of part 4 while the trigger exists: it takes no lock a reader of catalog_row_trust holds against it (a
    DROP TRIGGER would wait for ACCESS EXCLUSIVE), and a trigger left at ENABLE REPLICA comes back enabled (origin)."""
    from db.sql_migrations import split_parts

    [statements] = [ss for n, _, ss in split_parts(_M310.read_text("utf-8")) if n == "4-trigger"]
    _q(raw, "ALTER TABLE catalog_row_trust ENABLE REPLICA TRIGGER zz_catalog_row_trust_exclusion_guard")
    reader = private.raw()
    reader.autocommit = False
    try:
        with reader.cursor() as cur:
            cur.execute("SELECT count(*) FROM catalog_row_trust")  # ACCESS SHARE until rollback
            raw.autocommit = False
            try:
                with raw.cursor() as rcur:
                    rcur.execute("SET LOCAL lock_timeout = '500ms'")
                    for statement in statements:
                        rcur.execute(statement)  # the part's own SET LOCAL lock_timeout = '3s' comes first
                raw.commit()
            finally:
                raw.rollback()
                raw.autocommit = True
    finally:
        reader.rollback()
        reader.close()
    assert _q(raw, "SELECT tgenabled::text, pg_get_triggerdef(oid) FROM pg_trigger "
                   "WHERE tgname = 'zz_catalog_row_trust_exclusion_guard'") == [("O", TRIGGER_DEF)]
    assert _q(raw, "SELECT * FROM public.seller_exclusion_trust_guard_missing()") == []


def test_part_1_refuses_without_the_settings_row(raw):
    import psycopg2

    from db.sql_migrations import split_parts

    [statements] = [ss for n, _, ss in split_parts(_M310.read_text("utf-8")) if n == "1-settings-column"]
    raw.autocommit = False
    try:
        with raw.cursor() as cur:
            cur.execute("ALTER TABLE seller_admission_settings DISABLE TRIGGER USER")  # 303 refuses deletes
            cur.execute("DELETE FROM seller_admission_settings")
            with pytest.raises(psycopg2.errors.RaiseException, match="seller_admission_settings has no row"):
                for statement in statements:
                    cur.execute(statement)
    finally:
        raw.rollback()
        raw.autocommit = True
    assert _one(raw, "SELECT count(*) FROM seller_admission_settings") == 1


def test_the_down_file_gives_up_rather_than_deadlock_a_writer_holding_settings(raw, private):
    """A transaction that read settings (307's triggers do, on any catalog write) and will write catalog_row_trust next:
    the down run, holding catalog_row_trust, waits half of deadlock_timeout for settings and gives up, changing nothing,
    before the deadlock check could cancel the writer. Run with deadlock_timeout lowered to 300 ms, so a fixed 0.5 s
    wait would be slower than the check."""
    import time

    import psycopg2

    _guard(raw, False)
    writer = private.raw()
    writer.autocommit = False
    try:
        with writer.cursor() as cur:
            cur.execute("SELECT marking FROM seller_admission_settings WHERE id")
            _q(raw, "SET deadlock_timeout = '300ms'")
            started = time.monotonic()
            try:
                with pytest.raises(psycopg2.errors.LockNotAvailable):
                    _run_raw(raw, _M310_DOWN.read_text("utf-8"))
                elapsed = time.monotonic() - started
            finally:
                _q(raw, "RESET deadlock_timeout")
            assert 0.1 <= elapsed < 0.45, elapsed  # 150 ms, not a fixed 500 ms
            values = list(_params(_trust("pk_w")).values())
            cur.execute("PREPARE gw_upsert AS " + GATEWAY_UPSERT_SQL)
            cur.execute("EXECUTE gw_upsert (" + ", ".join(["%s"] * 21) + ")", values)
            assert cur.rowcount == 1
        writer.commit()
    finally:
        writer.rollback()
        writer.close()
    assert _one(raw, "SELECT count(*) FROM pg_trigger WHERE tgname = 'zz_catalog_row_trust_exclusion_guard'") == 1
    assert _q(raw, "SELECT * FROM public.seller_exclusion_trust_guard_missing()") == []


def _role(raw, name: str) -> None:
    _q(raw, f"DROP ROLE IF EXISTS {name}")
    _q(raw, f"CREATE ROLE {name} NOLOGIN")


def test_a_role_given_writes_after_the_apply_is_guarded_and_cannot_call_the_rule(raw):
    import psycopg2

    _exclude(raw)
    assert _product(raw, "pk_excl") is not None
    _role(raw, "trust_late_writer")
    try:
        _q(raw, "GRANT USAGE ON SCHEMA public TO trust_late_writer")
        _q(raw, "GRANT SELECT, INSERT, UPDATE ON catalog_row_trust TO trust_late_writer")
        with _gateway(raw):
            _q(raw, "SET ROLE trust_late_writer")
            try:
                assert _gw_upsert(raw, _trust("pk_excl")) == 1
                with pytest.raises(psycopg2.errors.InsufficientPrivilege):
                    _q(raw, "SELECT public.seller_exclusion_trust_blocks('pk_excl')")
                with pytest.raises(psycopg2.errors.InsufficientPrivilege):
                    _q(raw, "SELECT 1 FROM seller_admission_settings")
            finally:
                _q(raw, "RESET ROLE")
        assert _stored(raw, "pk_excl")[:3] == ("blocked", BLOCKED_CODES, "quarantined")
    finally:
        _q(raw, "REVOKE ALL ON catalog_row_trust FROM trust_late_writer")
        _q(raw, "REVOKE ALL ON SCHEMA public FROM trust_late_writer")
        _q(raw, "DROP ROLE trust_late_writer")


def test_a_sessions_temp_tables_cannot_stand_in_for_the_rules_tables(raw):
    _exclude(raw)
    assert _product(raw, "pk_excl") is not None
    _q(raw, "CREATE TEMP TABLE seller_admission_settings (id boolean, trust_exclusion_on_since timestamptz)")
    _q(raw, "INSERT INTO seller_admission_settings VALUES (TRUE, NULL)")  # "off", if the rule read it
    _q(raw, "CREATE TEMP TABLE catalog_products (product_key text, excluded_by_admission_id bigint)")
    _q(raw, "SET search_path = pg_temp, public, pg_catalog")
    try:
        with _gateway(raw):
            _gw_upsert(raw, _trust("pk_excl"))
    finally:
        _q(raw, "RESET search_path")
        _q(raw, "DROP TABLE pg_temp.seller_admission_settings, pg_temp.catalog_products")
    assert _stored(raw, "pk_excl")[:3] == ("blocked", BLOCKED_CODES, "quarantined")


def test_the_rule_holds_its_columns_against_307s_down_and_dropping_303s_settings(raw, private):
    import psycopg2

    code, lines, done = _run_runner(private.url, str(_M307_DOWN), "--apply",
                                    options="-c pivota.destroy_seller_exclusion_marks=yes")
    assert code != 0, "\n".join(lines)
    assert "excluded_by_admission_id" in "\n".join(lines) or "depend" in "\n".join(lines), "\n".join(lines)
    assert _one(raw, "SELECT count(*) FROM information_schema.columns "
                     "WHERE table_name = 'catalog_products' AND column_name = 'excluded_by_admission_id'") == 1
    # 307's down stopped at a part; put back what its earlier parts reverted before going on.
    _apply(private.url, _M307)
    raw.autocommit = False
    try:
        with raw.cursor() as cur:
            with pytest.raises(psycopg2.errors.DependentObjectsStillExist):
                cur.execute("ALTER TABLE seller_admission_settings DROP COLUMN trust_exclusion_on_since")
    finally:
        raw.rollback()
        raw.autocommit = True
    assert _q(raw, "SELECT * FROM public.seller_exclusion_trust_guard_missing()") == []


def test_a_second_apply_is_a_no_op(raw, private):
    _apply(private.url, _M310)
    assert _q(raw, "SELECT tgname FROM pg_trigger WHERE tgrelid = 'public.catalog_row_trust'::regclass "
                   "AND NOT tgisinternal") == [("zz_catalog_row_trust_exclusion_guard",)]
    assert _q(raw, "SELECT * FROM public.seller_exclusion_trust_guard_missing()") == []


def test_the_down_file_refuses_while_switched_on_then_reverts_310(raw, private):
    import psycopg2

    down = _M310_DOWN.read_text("utf-8")
    _guard(raw, True)
    with pytest.raises(psycopg2.Error, match="trust_exclusion_on_since"):
        _run_raw(raw, down)
    assert _one(raw, "SELECT count(*) FROM pg_trigger WHERE tgname = 'zz_catalog_row_trust_exclusion_guard'") == 1
    _guard(raw, False)
    try:
        _run_raw(raw, down)
        assert _one(raw, "SELECT count(*) FROM pg_trigger WHERE tgname = 'zz_catalog_row_trust_exclusion_guard'") == 0
        assert _one(raw, "SELECT count(*) FROM pg_proc WHERE proname IN ('seller_exclusion_trust_blocks', "
                         "'catalog_row_trust_exclusion_guard', 'seller_exclusion_trust_guard_missing', "
                         "'seller_exclusion_trust_preview')") == 0
        assert _one(raw, "SELECT count(*) FROM information_schema.columns "
                         "WHERE column_name = 'trust_exclusion_on_since'") == 0
        # With 310 gone, an excluded seller's row is written as computed.
        _exclude(raw)
        assert _product(raw, "pk_excl") is not None
        with _gateway(raw):
            _gw_upsert(raw, _trust("pk_excl"))
        assert _stored(raw, "pk_excl")[:3] == ("public", ["PUBLIC_PASSTHROUGH"], "active")
    finally:
        _apply(private.url, _M310)
    assert _q(raw, "SELECT * FROM public.seller_exclusion_trust_guard_missing()") == []
