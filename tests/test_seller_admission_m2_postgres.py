"""Migration 307 (ADR-033 phase 1 P3: the exclusion mark on stored rows) on the PRODUCTION dialect.

Picked up by .github/workflows/postgres-dialect-gate.yml through the `tests/test_*_postgres.py` glob. It builds a
PRIVATE database (created here and dropped here, never the shared gate database: the trigger and the new column
must not reach the other gate files' tables), with the locale of DATABASE_URL's database, from the models and every
migration in version order (303 included; 307 left out), plus the gateway's mig 057 seed trigger (its own file when
a PIVOTA-Agent checkout sits beside this repo, else the replica below). Then it applies 307 PART BY PART, as the
one-off does (db.sql_migrations.split_parts), and holds:

  * the parts: VALIDATE and CREATE INDEX CONCURRENTLY each run as their own step, CONCURRENTLY outside any
    transaction (and it fails inside one); NOT VALID until its VALIDATE part; the index partial and valid;
  * the trigger: mark on insert; set and clear on a re-pointed domain; a cleared mark put back while its record
    stands; no firing on a heartbeat-only update (and the trigger's column list is the key columns exactly);
    `marking` off returns at once (a row function that raises is never reached), as does "no live exclusion";
  * two overlapping exclusions, one lifted: the row is marked by the other; lifting clears only that record's marks;
  * the keys: the seed market from its currency, never its `market` column, and the frozen SQL agreeing with the
    code; an offer's brand from its product row; an affiliate tracking host never the domain; the merchant-id
    fallback; the code copy (services/seller_admission/row_keys.py) equal to the SQL copy on ROW_KEY_CASES;
  * the brand re-mark queue enqueues (on a changed brand, and on a product inserted after its offer; only with
    marking on and a live exclusion) and the job drains it;
  * the record's covered merchant ids never change while it is live;
  * the sandbox export plans the three tables with 307 applied, the mark dropped;
  * the back-mark job on Postgres agrees with the trigger, row for row, and every statement of it prepares;
  * the record update rules; the trigger fires last of the BEFORE row triggers (081, 138, 246, 260, gateway 057);
  * the down file reverts 307, after which 303's down file applies;
  * a real writer (catalog_enrichment_agent.apply.apply_ingest_plan) writes rows the trigger marks;
  * the trigger's cost on the ingestion seed upsert, the enrichment offer upsert and catalog_sync's offer update:
    against no trigger, marking off adds exactly one read of the settings row per firing and no other read (counted
    per table in one transaction, never by clock); marking on reads seller_admissions too;
  * the same writes TIMED by wall clock live in tests/bench_seller_admission_m2_timing.py, a benchmark the gate never
    collects: shared CI runners are too noisy for a per-row bound of a millisecond (2026-12-17, run 50087914197:
    marking off measured slower than marking on for one shape), and the gate fails on any skipped test.

    DATABASE_URL=postgresql://postgres@localhost:5432/pivota_seller_admission_m2_test \\
        .venv/bin/python -m pytest tests/test_seller_admission_m2_postgres.py

THIS MODULE MUST NOT IMPORT `main` (the gate runs every `*_postgres.py` in one process).
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import pkgutil
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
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
_M303 = _REPO / "db/migrations/303_seller_admissions.sql"
_M303_DOWN = _REPO / "db/migrations/down/303_seller_admissions_down.sql"
_M307 = _REPO / "db/migrations/307_seller_exclusion_mark.sql.disabled"
_M307_DOWN = _REPO / "db/migrations/down/307_seller_exclusion_mark_down.sql"
_M304_DOWN = _REPO / "db/migrations/down/304_seller_admissions_agent_rows_down.sql"
_PRIVATE_DB = f"seller_adm_m2_{os.getpid()}_test"
_TABLES = ("external_product_seeds", "catalog_offers", "catalog_products")
_KEY = {"external_product_seeds": "id", "catalog_offers": "offer_id", "catalog_products": "product_key"}
DOMAIN = "examplestore.test"
OTHER = "otherstore.test"
BRAND = "Brand Alpha"
OTHER_BRAND = "Brand Beta"

#: The gateway's mig 057 trigger on seeds (PIVOTA-Agent src/db/migrations/057_eps_search_text_column.sql), reduced
#: to its shape: BEFORE INSERT OR UPDATE OF the address and seed_data columns, writing only search_text.
_GATEWAY_057_REPLICA = (
    "ALTER TABLE external_product_seeds ADD COLUMN IF NOT EXISTS search_text text NOT NULL DEFAULT ''",
    """CREATE OR REPLACE FUNCTION external_product_seeds_search_text_sync() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  NEW.search_text := lower(concat_ws(E'\\n', coalesce(NEW.title, ''), coalesce(NEW.domain, ''),
                                     coalesce(NEW.canonical_url, ''), coalesce(NEW.destination_url, '')));
  RETURN NEW;
END;
$$""",
    "DROP TRIGGER IF EXISTS trg_eps_search_text_sync ON external_product_seeds",
    "CREATE TRIGGER trg_eps_search_text_sync BEFORE INSERT OR UPDATE OF title, domain, canonical_url, "
    "destination_url, seed_data ON external_product_seeds FOR EACH ROW "
    "EXECUTE FUNCTION external_product_seeds_search_text_sync()",
)


def _private_url() -> str:
    from urllib.parse import urlsplit, urlunsplit

    parts = urlsplit(DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://"))
    return urlunsplit(parts._replace(path=f"/{_PRIVATE_DB}"))


def _version_key(path: Path) -> list:
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", path.name)]


def _gateway_057() -> Optional[Path]:
    if os.getenv("SELLER_ADMISSION_M2_GATEWAY_057") == "replica":  # as CI, which has no gateway checkout
        return None
    for root in (_REPO.parent, _REPO.parent.parent):
        candidate = root / "PIVOTA-Agent" / "src" / "db" / "migrations" / "057_eps_search_text_column.sql"
        if candidate.exists():
            return candidate
    return None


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


def _apply_part(raw, mode: str, statements: List[str]) -> None:
    """One part as the one-off runs it: a transaction, or statement by statement outside one."""
    if mode == "transaction":
        raw.autocommit = False
        try:
            with raw.cursor() as cur:
                for statement in statements:
                    cur.execute(statement)
            raw.commit()
        except Exception:
            raw.rollback()
            raise
        finally:
            raw.autocommit = True
    else:
        for statement in statements:
            with raw.cursor() as cur:
                cur.execute(statement)


_RUNNER = _REPO / "scripts/ops/apply_parted_migration.py"


def _runner():
    """scripts/ops/apply_parted_migration.py, the one-off that applies 307 and its down file."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("apply_parted_migration", _RUNNER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


#: Every runner call is bounded twice, so a runner that ignored a part's mode (its SET LOCALs then no-ops) cannot hang
#: this module: the connection's own session lock_timeout and statement_timeout (libpq `options`), and a wall clock
#: on the thread it runs in.
_RUNNER_SESSION_OPTIONS = "-c lock_timeout=20s -c statement_timeout=120s"
_RUNNER_WALL_SECONDS = 90


def _with_options(url: str, options: str) -> str:
    from urllib.parse import quote

    return f"{url}{'&' if '?' in url else '?'}options={quote(options)}"


def _run_runner(url: str, *args: str, role: Optional[str] = None, destroy_marks: bool = False):
    """(exit code, printed lines, the DONE summary) of one runner invocation, bounded (see above). `role`: the
    session runs as that role (libpq `options` -c role=...), as an applying role without some grant option would."""
    from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout

    options = _RUNNER_SESSION_OPTIONS + (f" -c role={role}" if role else "")
    if destroy_marks:  # 307's down file refuses to drop marks unless the session says so
        options += " -c pivota.destroy_seller_exclusion_marks=yes"
    lines: List[str] = []
    pool = ThreadPoolExecutor(max_workers=1)
    future = pool.submit(_runner().run, list(args), out=lines.append, url=_with_options(url, options))
    try:
        code = future.result(timeout=_RUNNER_WALL_SECONDS)
    except FutureTimeout:
        raise AssertionError(f"the runner did not finish in {_RUNNER_WALL_SECONDS} s: " + "\n".join(lines))
    finally:
        pool.shutdown(wait=False)
    done = json.loads(lines[-1].split(" ", 1)[1])
    return code, lines, done


def _apply_307(url: str) -> None:
    code, lines, done = _run_runner(url, str(_M307), "--apply")
    assert code == 0 and done["status"] == "applied", "\n".join(lines)


def _m304() -> Optional[Path]:
    """Migration 304 (another session's ALTER of seller_admissions; applied 303 -> 304 -> 307): this repo's file once
    it is merged, else a copy named by SELLER_ADMISSION_M2_MIGRATION_304, else None (its columns are then added
    here, without its rules, so 304's UPDATE shapes still run)."""
    in_repo = sorted((_REPO / "db" / "migrations").glob("304_*.sql"))
    if in_repo:
        return in_repo[0]
    named = os.getenv("SELLER_ADMISSION_M2_MIGRATION_304")
    return Path(named) if named else None


def _apply_304(raw) -> None:
    m304 = _m304()
    if m304 is not None:
        _run_raw(raw, m304.read_text("utf-8"))
        return
    for statement in _M304_COLUMNS_FALLBACK:
        _run_raw(raw, statement)


_M304_COLUMNS_FALLBACK = (
    "ALTER TABLE seller_admissions ADD COLUMN IF NOT EXISTS origin TEXT NOT NULL DEFAULT 'person'",
    "ALTER TABLE seller_admissions ADD COLUMN IF NOT EXISTS checks_stage TEXT",
    "ALTER TABLE seller_admissions ADD COLUMN IF NOT EXISTS held_at TIMESTAMPTZ",
    "ALTER TABLE seller_admissions ADD COLUMN IF NOT EXISTS held_by TEXT",
    "ALTER TABLE seller_admissions ADD COLUMN IF NOT EXISTS held_reason TEXT",
    "ALTER TABLE seller_admissions ADD COLUMN IF NOT EXISTS decision_token_sha256 TEXT",
)


def _part(name: str) -> List[str]:
    from db.sql_migrations import split_parts

    [statements] = [ss for n, _, ss in split_parts(_M307.read_text("utf-8")) if n == name]
    return statements


def _apply_file_in_one_transaction(raw, path: Path) -> None:
    from db.sql_migrations import split_statements

    _apply_part(raw, "transaction", split_statements(path.read_text("utf-8")))


class _Private:
    def __init__(self, url: str, gateway_057: str, locale: str, m304: str) -> None:
        self.url = url
        self.gateway_057 = gateway_057
        self.locale = locale
        self.m304 = m304

    def raw(self):
        import psycopg2

        conn = psycopg2.connect(self.url)
        conn.autocommit = True
        conn.set_client_encoding("UTF8")
        return conn


@pytest.fixture(scope="module")
def private():
    """The private database: models, every migration but 307 in version order, the gateway's 057; then 307."""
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
            paths += [Path(p) for p in list_hand_applied_migration_files(str(_REPO)) if Path(p) != _M307]
            for path in sorted(paths, key=_version_key):
                try:
                    _run_raw(raw, path.read_text("utf-8"))
                except Exception:  # noqa: BLE001 - as the prepare gate: a file that cannot apply costs coverage
                    pass
            gateway = _gateway_057()
            if gateway is not None:
                _run_raw(raw, gateway.read_text("utf-8"))
            else:
                for statement in _GATEWAY_057_REPLICA:
                    _run_raw(raw, statement)
            with raw.cursor() as cur:
                cur.execute("SELECT to_regclass('seller_admissions') IS NOT NULL, "
                            "to_regclass('external_product_seeds') IS NOT NULL")
                assert cur.fetchone() == (True, True), "migration 303 or the seeds table did not build"
            m304 = _m304()
            if m304 is None or m304.parent != _REPO / "db" / "migrations":
                _apply_304(raw)  # 303 -> 304 -> 307, as production applies them
            with raw.cursor() as cur:
                cur.execute("SELECT count(*) FROM pg_trigger WHERE tgname = 'seller_admissions_guard_update'")
                m304_state = ("real 304 (%s)" % m304.name) if cur.fetchone()[0] == 1 else "304 columns only (fallback)"
        finally:
            raw.close()
        _apply_307(url)
        yield _Private(url, "real" if gateway is not None else "replica", f"{collate}/{ctype}", m304_state)
    finally:
        try:
            with admin.cursor() as cur:
                cur.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                            "WHERE datname = %s AND pid <> pg_backend_pid()", (_PRIVATE_DB,))
                cur.execute(f'DROP DATABASE IF EXISTS "{_PRIVATE_DB}"')
        finally:
            admin.close()


async def _reset(db) -> None:
    for table in ("catalog_offers", "external_product_seeds", "catalog_products", "seller_exclusion_remark_queue",
                  "seller_exclusion_backmark_runs"):
        await db.execute(f"DELETE FROM {table}")
    await db.execute("ALTER TABLE seller_admissions DISABLE TRIGGER USER")
    try:
        await db.execute("DELETE FROM seller_admissions")
    finally:
        await db.execute("ALTER TABLE seller_admissions ENABLE TRIGGER USER")
    await db.execute("UPDATE seller_admission_settings SET marking = TRUE")


@pytest.fixture
async def pg(private):
    from databases import Database

    db = Database(private.url)
    await db.connect()
    try:
        await _reset(db)
        yield db
    finally:
        await db.disconnect()


# ── rows, from the real writers' statements ──────────────────────────────────────────────────────────────────


def _binds(sql: str) -> List[str]:
    return sorted(set(re.findall(r"(?<![:\w]):(\w+)", sql)))


def _bound(sql: str, row: Dict[str, Any]) -> Dict[str, Any]:
    out = {}
    for name in _binds(sql):
        value = row.get(name)
        out[name] = json.dumps(value) if isinstance(value, (dict, list)) else value
    return out


def _plan(domain: str = DOMAIN, brand: str = BRAND, name: Optional[str] = None, currency: str = "USD"):
    """An ingest plan exactly as the enrichment agent builds one (ingestion.ingest_validated_record)."""
    from services.catalog_enrichment_agent.ingestion import ingest_validated_record

    name = name or f"Item {uuid.uuid4().hex[:8]}"
    slug = name.lower().replace(" ", "-")
    return ingest_validated_record({
        "pdp": {"brand": brand, "product_name": name, "category_path": "beauty/makeup/lip/lipstick",
                "currency": currency, "source_domain": domain},
        "offers": [{"merchant_inferred": "Example Store", "destination_url": f"https://www.{domain}/products/{slug}",
                    "canonical_url": f"https://www.{domain}/products/{slug}",
                    "image_url": f"https://www.{domain}/img/{slug}.jpg", "price": 12.0, "in_stock": True,
                    "validated_at": "2026-11-20T10:00:00Z"}],
    })


async def _write_plan_rows(db, plan) -> Dict[str, str]:
    """The plan's product, offer and seed rows through apply's own upserts (_PDP_, _OFFER_, _SEED_UPSERT_SQL)."""
    import services.catalog_enrichment_agent.apply as apply_mod

    await db.execute(apply_mod._PDP_UPSERT_SQL, _bound(apply_mod._PDP_UPSERT_SQL, plan["pdp"]))
    offer = plan["offers"][0]
    await db.execute(apply_mod._OFFER_UPSERT_SQL, _bound(apply_mod._OFFER_UPSERT_SQL, offer))
    seed = dict(plan["seeds"][0], seller_ref=None, seed_kind=None)
    await db.execute(apply_mod._SEED_UPSERT_SQL, _bound(apply_mod._SEED_UPSERT_SQL, seed))
    return {"catalog_products": plan["pdp"]["product_key"], "catalog_offers": offer["offer_id"],
            "external_product_seeds": seed["id"]}


async def _mark(db, table: str, key: str) -> Optional[int]:
    return await db.fetch_val(f"SELECT excluded_by_admission_id FROM {table} WHERE {_KEY[table]} = :k", {"k": key})


async def _marks(db, keys: Dict[str, str]) -> Dict[str, Optional[int]]:
    return {table: await _mark(db, table, key) for table, key in keys.items()}


async def _record(db, domain: str = DOMAIN, brand: str = "*", *, merchants=None, market: str = "*") -> int:
    return int(await db.fetch_val(
        "INSERT INTO seller_admissions (selling_domain, brand_key, market, tier, covered_merchant_ids, origin) "
        "VALUES (:d, :b, :m, 'excluded', CAST(:c AS TEXT[]), 'person') RETURNING id",
        {"d": domain, "b": brand, "m": market, "c": merchants or []}))


async def _lift(db, rid: int) -> None:
    await db.execute("UPDATE seller_admissions SET withdrawn_at = CURRENT_TIMESTAMP, withdrawn_by = 'reviewer', "
                     "withdraw_reason = 'lifted' WHERE id = :id", {"id": rid})


async def _marking(db, on: bool) -> None:
    await db.execute("UPDATE seller_admission_settings SET marking = :on", {"on": on})


class _NoPoke:
    def __init__(self):
        self.calls = []

    async def __call__(self, keys):
        self.calls.append(list(keys))
        return {}


async def _no_sleep(_s):
    return None


async def _backmark(db, rid: int, **kw):
    from services.seller_admission import backmark

    kw.setdefault("poke", _NoPoke())
    kw.setdefault("sleep", _no_sleep)
    return await backmark.run_backmark(rid, apply=True, db=db, **kw)


# ── the parts ────────────────────────────────────────────────────────────────────────────────────────────────


def test_validate_and_concurrently_are_separate_steps_and_each_runs_where_it_must(private):
    from db.sql_migrations import split_parts

    parts = split_parts(_M307.read_text("utf-8"))
    names = [name for name, _, _ in parts]
    assert names == ["1a-seeds-column", "1b-offers-column", "1c-products-column", "2a-seeds-validate",
                     "2b-offers-validate", "2c-products-validate", "3a-seeds-index", "3b-offers-index",
                     "3c-products-index", "4-functions", "5-grants", "6-triggers", "7-verify"]
    for name, mode, statements in parts:
        body = " ".join(statements)
        validates = len(re.findall(r"\bVALIDATE CONSTRAINT\b", body))
        concurrently = len(re.findall(r"\bCONCURRENTLY\b", body))
        if "validate" in name:
            assert mode == "transaction" and validates == 1 and concurrently == 0, name
        elif "index" in name:
            assert mode == "autocommit" and concurrently == 1 and len(statements) == 1, name
        else:
            assert validates == 0 and concurrently == 0, name
        if mode == "transaction" and name not in ("4-functions", "7-verify"):
            assert re.sub(r"--[^\n]*\n", "", statements[0]).strip() == "SET LOCAL lock_timeout = '3s'", name

    raw = private.raw()
    try:
        code, lines, _ = _run_runner(private.url, str(_M307_DOWN), "--apply", destroy_marks=True)
        assert code == 0, "\n".join(lines)
        by_name = {name: (mode, statements) for name, mode, statements in parts}
        _apply_part(raw, *by_name["1a-seeds-column"])
        with raw.cursor() as cur:
            cur.execute("SELECT convalidated FROM pg_constraint "
                        "WHERE conname = 'fk_external_product_seeds_excluded_by_admission'")
            assert cur.fetchone() == (False,), "NOT VALID until its own VALIDATE part"
        # CONCURRENTLY inside a transaction is refused: the part must run outside one.
        with pytest.raises(Exception) as caught:
            _apply_part(raw, "transaction", by_name["3a-seeds-index"][1])
        assert "cannot run inside a transaction block" in str(caught.value)
        _apply_part(raw, *by_name["2a-seeds-validate"])
        with raw.cursor() as cur:
            cur.execute("SELECT convalidated FROM pg_constraint "
                        "WHERE conname = 'fk_external_product_seeds_excluded_by_admission'")
            assert cur.fetchone() == (True,)
        _apply_307(private.url)  # the rest, in order; the parts already applied apply again as no-ops
        _apply_307(private.url)
        with raw.cursor() as cur:
            cur.execute(
                "SELECT c.relname, i.indisvalid, pg_get_expr(i.indpred, i.indrelid) FROM pg_index i "
                "JOIN pg_class c ON c.oid = i.indexrelid WHERE c.relname LIKE 'ix_%_excluded_by_admission' "
                "ORDER BY 1")
            assert cur.fetchall() == [
                ("ix_catalog_offers_excluded_by_admission", True, "(excluded_by_admission_id IS NOT NULL)"),
                ("ix_catalog_products_excluded_by_admission", True, "(excluded_by_admission_id IS NOT NULL)"),
                ("ix_external_product_seeds_excluded_by_admission", True, "(excluded_by_admission_id IS NOT NULL)"),
            ]
            cur.execute("SELECT conname, convalidated, confdeltype FROM pg_constraint "
                        "WHERE conname LIKE 'fk_%_excluded_by_admission' ORDER BY 1")
            assert cur.fetchall() == [
                ("fk_catalog_offers_excluded_by_admission", True, "r"),
                ("fk_catalog_products_excluded_by_admission", True, "r"),
                ("fk_external_product_seeds_excluded_by_admission", True, "r"),
            ]
    finally:
        raw.close()


def test_the_down_file_reverts_it_and_then_304s_and_303s_down_apply(private):
    raw = private.raw()
    try:
        code, lines, _ = _run_runner(private.url, str(_M307_DOWN), "--apply")
        assert code == 0, "\n".join(lines)
        with raw.cursor() as cur:
            cur.execute("SELECT count(*) FROM information_schema.columns WHERE column_name = 'excluded_by_admission_id'")
            assert cur.fetchone() == (0,)
            cur.execute("SELECT count(*) FROM pg_proc WHERE proname LIKE 'seller_exclusion%'")
            assert cur.fetchone() == (1,), "only 303's seller_exclusion_for_row is left"
            cur.execute("SELECT count(*) FROM pg_trigger WHERE tgname LIKE 'zz_seller_exclusion%'")
            assert cur.fetchone() == (0,)
            cur.execute("SELECT count(*) FROM pg_trigger WHERE tgname LIKE 'seller_admissions_guard_%'")
            assert cur.fetchone() == (2,), "304's record rules are 304's: 307's down file leaves them"
            cur.execute("SELECT to_regclass('seller_exclusion_remark_queue'), "
                        "to_regclass('seller_exclusion_backmark_runs')")
            assert cur.fetchone() == (None, None)
        assert _run_runner(private.url, str(_M307_DOWN), "--apply")[0] == 0  # a second run is a no-op
        _apply_file_in_one_transaction(raw, _M304_DOWN)  # 307 first, then 304, then 303
        _apply_file_in_one_transaction(raw, _M303_DOWN)  # nothing references seller_admissions any more
        with raw.cursor() as cur:
            cur.execute("SELECT to_regclass('seller_admissions')")
            assert cur.fetchone() == (None,)
    finally:
        _apply_file_in_one_transaction(raw, _M303)
        _apply_304(raw)
        raw.close()
        _apply_307(private.url)


# ── the trigger ──────────────────────────────────────────────────────────────────────────────────────────────


async def test_a_row_is_marked_on_insert_through_the_real_upserts(pg):
    rid = await _record(pg)
    keys = await _write_plan_rows(pg, _plan())
    assert await _marks(pg, keys) == {t: rid for t in keys}
    other = await _write_plan_rows(pg, _plan(domain=OTHER))
    assert await _marks(pg, other) == {t: None for t in other}


async def test_a_re_pointed_row_is_cleared_and_marked_again(pg):
    rid = await _record(pg)
    keys = await _write_plan_rows(pg, _plan())
    seed, offer, product = (keys["external_product_seeds"], keys["catalog_offers"], keys["catalog_products"])
    await pg.execute("UPDATE external_product_seeds SET domain = :d, canonical_url = :u, destination_url = :u "
                     "WHERE id = :k", {"d": OTHER, "u": f"https://{OTHER}/p", "k": seed})
    await pg.execute("UPDATE catalog_offers SET source_domain = :d WHERE offer_id = :k", {"d": OTHER, "k": offer})
    await pg.execute("UPDATE catalog_products SET source_domain = :d WHERE product_key = :k",
                     {"d": OTHER, "k": product})
    assert await _marks(pg, keys) == {t: None for t in keys}
    await pg.execute("UPDATE external_product_seeds SET domain = :d WHERE id = :k", {"d": f"www.{DOMAIN}.", "k": seed})
    await pg.execute("UPDATE catalog_offers SET source_domain = :d WHERE offer_id = :k",
                     {"d": f"https://{DOMAIN}:443/", "k": offer})
    await pg.execute("UPDATE catalog_products SET source_domain = :d WHERE product_key = :k",
                     {"d": f"shop.{DOMAIN}", "k": product})
    assert await _marks(pg, keys) == {t: rid for t in keys}


async def test_a_cleared_mark_is_put_back_while_its_record_stands(pg):
    rid = await _record(pg)
    keys = await _write_plan_rows(pg, _plan())
    for table, key in keys.items():
        await pg.execute(f"UPDATE {table} SET excluded_by_admission_id = NULL WHERE {_KEY[table]} = :k", {"k": key})
    assert await _marks(pg, keys) == {t: rid for t in keys}


async def test_a_heartbeat_only_update_does_not_fire(pg):
    rid = await _record(pg)
    keys = await _write_plan_rows(pg, _plan())
    await _lift(pg, rid)  # had the trigger fired, it would clear the mark
    await pg.execute("UPDATE external_product_seeds SET last_crawled_at = now(), last_crawl_attempt_at = now(), "
                     "updated_at = now(), status = 'active' WHERE id = :k", {"k": keys["external_product_seeds"]})
    await pg.execute("UPDATE catalog_offers SET updated_at = now(), availability = 'in_stock', list_price = 13 "
                     "WHERE offer_id = :k", {"k": keys["catalog_offers"]})
    await pg.execute("UPDATE catalog_products SET updated_at = now(), title = 'Renamed' WHERE product_key = :k",
                     {"k": keys["catalog_products"]})
    assert await _marks(pg, keys) == {t: rid for t in keys}
    await pg.execute("UPDATE external_product_seeds SET domain = domain WHERE id = :k",
                     {"k": keys["external_product_seeds"]})
    assert await _mark(pg, "external_product_seeds", keys["external_product_seeds"]) is None


async def test_the_trigger_watches_the_key_columns_exactly(pg):
    rows = await pg.fetch_all(
        "SELECT c.relname AS t, t.tgname AS name, "
        "ARRAY(SELECT a.attname FROM unnest(t.tgattr) AS k(n) JOIN pg_attribute a "
        "      ON a.attrelid = t.tgrelid AND a.attnum = k.n ORDER BY a.attname) AS cols, "
        "(t.tgtype & 2) <> 0 AS before, (t.tgtype & 4) <> 0 AS on_insert, (t.tgtype & 16) <> 0 AS on_update "
        "FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
        "WHERE t.tgname LIKE 'zz_seller_exclusion%' ORDER BY 1, 2")
    got = {(r["t"], r["name"]): (sorted(r["cols"]), r["before"], r["on_insert"], r["on_update"]) for r in rows}
    assert got == {
        ("catalog_offers", "zz_seller_exclusion_mark"): (
            sorted(["source_domain", "offer_payload", "currency", "product_key", "merchant_id",
                    "excluded_by_admission_id"]), True, True, True),
        ("catalog_products", "zz_seller_exclusion_mark"): (
            sorted(["source_domain", "brand", "merchant_id", "excluded_by_admission_id"]), True, True, True),
        ("catalog_products", "zz_seller_exclusion_remark_enqueue"): (["brand"], False, False, True),
        ("catalog_products", "zz_seller_exclusion_remark_enqueue_insert"): ([], False, True, False),
        ("external_product_seeds", "zz_seller_exclusion_mark"): (
            sorted(["domain", "canonical_url", "destination_url", "seed_data", "price_currency", "seller_ref",
                    "excluded_by_admission_id"]), True, True, True),
    }


async def test_marking_off_returns_at_once(pg, private):
    """Off, the trigger reads the setting and returns: a row function that raises is never reached. The same with
    marking on and no live exclusion. With marking on and one live, it is reached."""
    rid = await _record(pg)
    await _marking(pg, False)
    keys = await _write_plan_rows(pg, _plan())
    assert await _marks(pg, keys) == {t: None for t in keys}
    raw = private.raw()
    try:
        with raw.cursor() as cur:
            for fn, args in (
                ("seller_exclusion_for_seed", "p_domain text, p_canonical_url text, p_destination_url text, "
                                              "p_seed_data jsonb, p_price_currency text, p_seller_ref text"),
                ("seller_exclusion_for_offer", "p_source_domain text, p_offer_payload jsonb, p_currency text, "
                                               "p_product_key text, p_merchant_id text"),
                ("seller_exclusion_for_product", "p_source_domain text, p_brand text, p_merchant_id text"),
            ):
                cur.execute(f"CREATE OR REPLACE FUNCTION {fn}({args}) RETURNS bigint LANGUAGE plpgsql AS "
                            "$fn$ BEGIN RAISE EXCEPTION 'reached the row function'; END $fn$")
        await _write_plan_rows(pg, _plan())  # marking off: never reached
        await _marking(pg, True)
        await _lift(pg, rid)
        await _write_plan_rows(pg, _plan())  # marking on, no live exclusion: never reached
        await _record(pg)
        with pytest.raises(Exception) as caught:
            await _write_plan_rows(pg, _plan())
        assert "reached the row function" in str(caught.value)
    finally:
        _apply_part(raw, "transaction", _part("4-functions"))
        raw.close()


async def test_no_live_exclusion_clears_a_mark_left_by_a_withdrawn_record(pg):
    rid = await _record(pg)
    keys = await _write_plan_rows(pg, _plan())
    await _lift(pg, rid)
    await pg.execute("UPDATE catalog_products SET brand = brand WHERE product_key = :k", {"k": keys["catalog_products"]})
    assert await _mark(pg, "catalog_products", keys["catalog_products"]) is None


async def test_two_overlapping_exclusions_one_lifted_leave_the_row_marked_by_the_other(pg):
    every_brand = await _record(pg, brand="*")
    one_brand = await _record(pg, brand="brand alpha")
    keys = await _write_plan_rows(pg, _plan())
    assert await _marks(pg, keys) == {t: every_brand for t in keys}, "the lowest id first"
    await _lift(pg, every_brand)
    summary = await _backmark(pg, every_brand)
    assert summary["pass"] == "clear" and summary["status"] == "done"
    assert await _marks(pg, keys) == {t: one_brand for t in keys}


async def test_lifting_clears_only_that_records_marks(pg):
    first = await _record(pg, domain=DOMAIN)
    second = await _record(pg, domain=OTHER)
    mine = await _write_plan_rows(pg, _plan(domain=DOMAIN))
    theirs = await _write_plan_rows(pg, _plan(domain=OTHER))
    await _lift(pg, first)
    await _lift(pg, second)  # withdrawn too, but its own clear has not run
    await _marking(pg, False)  # so no write can re-mark under the test
    await _marking(pg, True)
    summary = await _backmark(pg, first)
    assert summary["rows_changed"] == 3
    assert await _marks(pg, mine) == {t: None for t in mine}
    assert await _marks(pg, theirs) == {t: second for t in theirs}


# ── the keys ─────────────────────────────────────────────────────────────────────────────────────────────────


async def test_the_seed_market_is_its_currencys_never_its_market_column(pg, private):
    """Phase 1 refuses an exclusion for one market, so this test lifts that CHECK for itself (and puts it back) to
    show the seed's market is read from its currency: a 'US'-partition seed priced in SGD is an SG row."""
    raw = private.raw()
    try:
        with raw.cursor() as cur:
            cur.execute("ALTER TABLE seller_admissions DROP CONSTRAINT ck_seller_admissions_excluded_every_market")
        sg = await _record(pg, market="SG")
        sgd = _plan(currency="SGD")
        usd = _plan(currency="USD")
        assert sgd["seeds"][0]["market"] == usd["seeds"][0]["market"], "one storage partition for both"
        keys_sgd = await _write_plan_rows(pg, sgd)
        keys_usd = await _write_plan_rows(pg, usd)
        assert await _mark(pg, "external_product_seeds", keys_sgd["external_product_seeds"]) == sg
        assert await _mark(pg, "external_product_seeds", keys_usd["external_product_seeds"]) is None
        assert await _mark(pg, "catalog_offers", keys_sgd["catalog_offers"]) == sg, "the offer's from its currency"
        assert await _mark(pg, "catalog_offers", keys_usd["catalog_offers"]) is None
        await pg.execute("UPDATE external_product_seeds SET market = 'SG' WHERE id = :k",
                         {"k": keys_usd["external_product_seeds"]})
        await pg.execute("UPDATE external_product_seeds SET seed_data = seed_data WHERE id = :k",
                         {"k": keys_usd["external_product_seeds"]})
        assert await _mark(pg, "external_product_seeds", keys_usd["external_product_seeds"]) is None
    finally:
        await _reset(pg)  # the one-market record goes before the CHECK comes back
        with raw.cursor() as cur:
            cur.execute("ALTER TABLE seller_admissions ADD CONSTRAINT ck_seller_admissions_excluded_every_market "
                        "CHECK (tier <> 'excluded' OR market = '*')")
        raw.close()


async def test_an_offers_brand_is_its_products(pg):
    alpha = await _record(pg, brand="brand alpha")
    alpha_keys = await _write_plan_rows(pg, _plan(brand=BRAND))
    beta_keys = await _write_plan_rows(pg, _plan(brand=OTHER_BRAND))
    assert await _mark(pg, "catalog_offers", alpha_keys["catalog_offers"]) == alpha
    assert await _mark(pg, "catalog_offers", beta_keys["catalog_offers"]) is None
    # A brand written into the offer's own payload is not read: only its product's.
    await pg.execute("UPDATE catalog_offers SET offer_payload = offer_payload || '{\"brand\": \"Brand Alpha\"}' "
                     "WHERE offer_id = :k", {"k": beta_keys["catalog_offers"]})
    assert await _mark(pg, "catalog_offers", beta_keys["catalog_offers"]) is None
    assert alpha  # noqa


async def test_an_affiliate_tracking_host_is_never_the_domain_and_the_merchant_id_is_the_fallback(pg):
    tracker = await _record(pg, domain="linksynergy.com")
    keys = await _write_plan_rows(pg, _plan())
    offer = keys["catalog_offers"]
    await pg.execute(
        "UPDATE catalog_offers SET source_domain = NULL, offer_payload = CAST(:p AS jsonb) WHERE offer_id = :k",
        {"p": json.dumps({"destination_url": "https://click.linksynergy.com/deeplink?id=x&murl=https%3A%2F%2Fa.test"}),
         "k": offer})
    assert await _mark(pg, "catalog_offers", offer) is None, "the tracker is not the seller"
    merchant = await pg.fetch_val("SELECT merchant_id FROM catalog_offers WHERE offer_id = :k", {"k": offer})
    by_merchant = await _record(pg, domain="examplestore-merchant.test", merchants=[merchant])
    await pg.execute("UPDATE catalog_offers SET currency = currency WHERE offer_id = :k", {"k": offer})
    assert await _mark(pg, "catalog_offers", offer) == by_merchant
    # A seed with no registrable address is found by its seller of record.
    seed = keys["external_product_seeds"]
    await pg.execute("UPDATE external_product_seeds SET domain = NULL, canonical_url = NULL, "
                     "destination_url = 'https://192.0.2.10/p', seller_ref = :m WHERE id = :k",
                     {"m": merchant, "k": seed})
    assert await _mark(pg, "external_product_seeds", seed) == by_merchant
    assert tracker


#: Each case runs through the code copy (row_keys) and the SQL copy (migration 307), which must agree.
ROW_KEY_CASES = [
    {"cands": ["https://www.ExampleStore.test:8443/p?x=1", None], "seed_data": {"brand": "Brand Alpha"},
     "currency": "USD"},
    {"cands": ["", "examplestore.test.", "https://x.test"], "seed_data": {"brand": "", "vendor": "V"},
     "currency": " sgd "},
    {"cands": ["https://click.linksynergy.com/x", "https://shop.example.co.uk/p"], "seed_data": {"snapshot": {"brand": "S"}},
     "currency": "EUR"},
    {"cands": ["myshopify.com", "tenant.myshopify.com"], "seed_data": {"brand": 5, "vendor": ["x"], "manufacturer": "M"},
     "currency": None},
    {"cands": ["192.0.2.1", "localhost"], "seed_data": {"snapshot": "{\"brand\": \"in a string\"}"}, "currency": "JPY"},
    {"cands": ["https://www.awin1.com/c", "go.prf.hn"], "seed_data": [], "currency": "AUD"},
    {"cands": [None, None, None], "seed_data": None, "currency": "GBP"},
    {"cands": ["WWW.Other-Store.TEST"], "seed_data": {"snapshot": {"vendor": "SV", "manufacturer": "SM"}},
     "currency": "CAD", "price_currency": "CAD", "snapshot_currency": "USD"},
]


async def test_the_code_copy_agrees_with_the_sql_copy(pg):
    from services.seller_admission import row_keys

    for case in ROW_KEY_CASES:
        seed_data = case["seed_data"]
        if case.get("snapshot_currency"):
            seed_data = dict(seed_data, snapshot=dict(seed_data.get("snapshot", {}),
                                                      price_currency=case["snapshot_currency"]))
        sd = None if seed_data is None else json.dumps(seed_data)
        row = await pg.fetch_one(
            "SELECT seller_exclusion_domain_key(CAST(:c AS text[])) AS dk, "
            "seller_exclusion_seed_brand(CAST(:sd AS jsonb)) AS brand, "
            "seller_exclusion_seed_market(:cur, CAST(:sd AS jsonb)) AS seed_market, "
            "seller_exclusion_offer_market(:cur) AS offer_market, "
            "seller_exclusion_offer_payload_url(CAST(:p AS jsonb)) AS url",
            {"c": case["cands"], "sd": sd, "cur": case["currency"],
             "p": json.dumps({"destination_url": case["cands"][0]})})
        assert row["dk"] == row_keys.row_domain_key(case["cands"]), case
        assert row["brand"] == row_keys.seed_row_brand(seed_data), case
        assert row["seed_market"] == row_keys.seed_row_market(case["currency"], seed_data), case
        assert row["offer_market"] == row_keys.offer_row_market(case["currency"]), case
        assert row["url"] == row_keys.offer_payload_url({"destination_url": case["cands"][0]}), case


# ── the brand re-mark queue ──────────────────────────────────────────────────────────────────────────────────


async def test_a_changed_brand_enqueues_its_product_and_the_job_re_marks_its_offers(pg):
    from services.seller_admission import backmark

    alpha = await _record(pg, brand="brand alpha")
    keys = await _write_plan_rows(pg, _plan(brand=BRAND))
    product, offer = keys["catalog_products"], keys["catalog_offers"]
    assert await _mark(pg, "catalog_offers", offer) == alpha
    # The product's own insert enqueued it (the insert path); start this test from an empty queue.
    assert await pg.fetch_val("SELECT count(*) FROM seller_exclusion_remark_queue") == 1
    await pg.execute("DELETE FROM seller_exclusion_remark_queue")
    await pg.execute("UPDATE catalog_products SET brand = brand WHERE product_key = :k", {"k": product})
    assert await pg.fetch_val("SELECT count(*) FROM seller_exclusion_remark_queue") == 0, "an unchanged brand: no"
    await _marking(pg, False)
    await pg.execute("UPDATE catalog_products SET brand = 'Brand Gamma' WHERE product_key = :k", {"k": product})
    assert await pg.fetch_val("SELECT count(*) FROM seller_exclusion_remark_queue") == 0, "marking off: no"
    await _marking(pg, True)
    await pg.execute("UPDATE catalog_products SET brand = :b WHERE product_key = :k", {"b": OTHER_BRAND, "k": product})
    assert [r["product_key"] for r in await pg.fetch_all("SELECT product_key FROM seller_exclusion_remark_queue")] \
        == [product]
    assert await _mark(pg, "catalog_offers", offer) == alpha, "the offer keeps its mark until the queue drains"
    out = await backmark.drain_remark_queue(apply=True, db=pg, poke=_NoPoke())
    assert out == {"queued": 1, "drained": 1, "offers_changed": 1, "skipped_busy": 0, "left_in_queue": 0}
    assert await _mark(pg, "catalog_offers", offer) is None
    assert await pg.fetch_val("SELECT count(*) FROM seller_exclusion_remark_queue") == 0


async def test_a_product_inserted_after_its_offer_enqueues_and_the_drain_marks_the_offer(pg):
    """An offer written before its product was judged with no brand, so a brand-scoped exclusion missed it. The
    product's insert enqueues its key (marking on, a live exclusion) and the drain re-judges its offers."""
    import services.catalog_enrichment_agent.apply as apply_mod
    from services.seller_admission import backmark

    alpha = await _record(pg, brand="brand alpha")
    plan = _plan(brand=BRAND)
    offer = plan["offers"][0]
    await pg.execute(apply_mod._OFFER_UPSERT_SQL, _bound(apply_mod._OFFER_UPSERT_SQL, offer))
    assert await _mark(pg, "catalog_offers", offer["offer_id"]) is None, "no product yet: no brand to match"
    assert await pg.fetch_val("SELECT count(*) FROM seller_exclusion_remark_queue") == 0
    await pg.execute(apply_mod._PDP_UPSERT_SQL, _bound(apply_mod._PDP_UPSERT_SQL, plan["pdp"]))
    product = plan["pdp"]["product_key"]
    assert await _mark(pg, "catalog_products", product) == alpha
    assert [r["product_key"] for r in await pg.fetch_all("SELECT product_key FROM seller_exclusion_remark_queue")] \
        == [product]
    assert await _mark(pg, "catalog_offers", offer["offer_id"]) is None, "marked only once the drain runs"
    out = await backmark.drain_remark_queue(apply=True, db=pg, poke=_NoPoke())
    assert out == {"queued": 1, "drained": 1, "offers_changed": 1, "skipped_busy": 0, "left_in_queue": 0}
    assert await _mark(pg, "catalog_offers", offer["offer_id"]) == alpha
    assert await pg.fetch_val("SELECT count(*) FROM seller_exclusion_remark_queue") == 0
    # The insert path obeys the same conditions as the update path.
    await _marking(pg, False)
    await _write_plan_rows(pg, _plan(brand=BRAND))
    await _marking(pg, True)
    await _lift(pg, alpha)
    await _write_plan_rows(pg, _plan(brand=BRAND))
    assert await pg.fetch_val("SELECT count(*) FROM seller_exclusion_remark_queue") == 0


# ── the sandbox export ───────────────────────────────────────────────────────────────────────────────────────


async def test_the_sandbox_export_plans_the_three_tables_with_307_applied(private):
    """jobs/sandbox_catalog_copy plans each table from its real columns (as the export reads them, from
    pg_attribute) with 307 applied: the mark is dropped, never copied and never the reason for a refusal. Any
    OTHER column the export would refuse here is printed (it predates 307) and taken out so the plan goes on."""
    import asyncpg

    from jobs import sandbox_catalog_copy as C

    specs = {s.name: s for s in C.CATALOG_TABLES}
    conn = await asyncpg.connect(private.url)
    others: Dict[str, List[str]] = {}
    try:
        for table in _TABLES:
            columns = await C._source_columns(conn, "public", table)
            types = await C._table_column_types(conn, "public", table)
            assert "excluded_by_admission_id" in columns, table
            while True:
                try:
                    planned = [c for c, _ in C.plan_columns(specs[table], columns, types)]
                    break
                except C.CopyRefused as exc:
                    named = re.search(r"column (\w+)", str(exc)).group(1)
                    assert named != "excluded_by_admission_id", str(exc)
                    others.setdefault(table, []).append(named)
                    columns = [c for c in columns if c != named]
            assert "excluded_by_admission_id" not in planned, table
            assert planned, table
    finally:
        await conn.close()
    print(f"\n[m2-sandbox] columns the export would refuse that predate 307: {others or 'none'}")


# ── the job agrees with the trigger ──────────────────────────────────────────────────────────────────────────


async def test_the_back_mark_sets_exactly_what_the_trigger_would(pg):
    every_brand = await _record(pg, domain=DOMAIN, brand="*")
    one_brand = await _record(pg, domain=OTHER, brand="brand beta")
    rows = []
    for plan in (_plan(), _plan(), _plan(domain=OTHER, brand=OTHER_BRAND), _plan(domain=OTHER, brand=BRAND),
                 _plan(domain="thirdstore.test")):
        rows.append(await _write_plan_rows(pg, plan))
    by_trigger = [await _marks(pg, keys) for keys in rows]
    assert {v for m in by_trigger for v in m.values()} == {every_brand, one_brand, None}
    # Stored before the records: the rows lose their marks with marking off, as if written before 307.
    await _marking(pg, False)
    for table in _TABLES:
        await pg.execute(f"UPDATE {table} SET excluded_by_admission_id = NULL")
    await _marking(pg, True)
    for rid in (every_brand, one_brand):
        summary = await _backmark(pg, rid, batch=2)
        assert summary["status"] == "done"
    assert [await _marks(pg, keys) for keys in rows] == by_trigger


async def test_the_back_mark_holds_over_the_cap_on_postgres(pg, monkeypatch):
    from services.seller_admission import backmark

    rid = await _record(pg)
    for _ in range(2):
        await _write_plan_rows(pg, _plan())
    await _marking(pg, False)
    for table in _TABLES:
        await pg.execute(f"UPDATE {table} SET excluded_by_admission_id = NULL")
    await _marking(pg, True)
    monkeypatch.setattr(backmark, "BACKMARK_CAP_ROWS", 5)  # 6 rows covered
    summary = await _backmark(pg, rid)
    assert summary["status"] == "held_over_cap" and summary["held_at"] == "count" and summary["rows_covered"] == 6
    assert await pg.fetch_val("SELECT count(*) FROM catalog_offers WHERE excluded_by_admission_id IS NOT NULL") == 0


async def test_every_postgres_statement_of_the_back_mark_prepares(pg):
    import asyncpg

    from services.seller_admission import backmark

    statements = {name: value for name, value in vars(backmark).items()
                  if isinstance(value, str) and (name.endswith("_SQL") or name.endswith("_SQL_POSTGRES"))}
    assert len(statements) >= 25
    bind = re.compile(r"(?<![:\w]):(\w+)")
    conn = await asyncpg.connect(_private_url())
    failures = []
    try:
        for name, sql in sorted(statements.items()):
            order: list = []

            def positional(match):
                if match.group(1) not in order:
                    order.append(match.group(1))
                return f"${order.index(match.group(1)) + 1}"

            try:
                await conn.prepare(bind.sub(positional, sql))
            except Exception as exc:  # noqa: BLE001
                failures.append(f"{name}: {type(exc).__name__}: {exc}")
    finally:
        await conn.close()
    assert not failures, "\n".join(failures)


# ── the record's update rules ────────────────────────────────────────────────────────────────────────────────


async def test_307_holds_no_record_rule_and_304s_keeps_a_marked_records_key(pg):
    """One rule in one place: the only update triggers on seller_admissions are 304's, and 304 refuses every change that
    would alter what an exclusion covers (with its own constraint names), the withdrawal too."""
    names = [r["tgname"] for r in await pg.fetch_all(
        "SELECT tgname FROM pg_trigger WHERE tgrelid = 'public.seller_admissions'::regclass AND NOT tgisinternal "
        "ORDER BY tgname")]
    assert {"seller_admissions_guard_insert", "seller_admissions_guard_update"} <= set(names), names
    assert not [n for n in names if "update_rules" in n or "exclusion" in n], names
    rid = await _record(pg, domain="examplestore-merchant.test", merchants=["merch_a"])
    for change in ("tier = 'established'", "selling_domain = 'otherstore.test'", "brand_key = 'brand alpha'",
                   "market = 'US'", "created_at = created_at - interval '1 day'",
                   "covered_merchant_ids = '{merch_a,merch_b}'", "covered_merchant_ids = '{}'"):
        with pytest.raises(Exception) as caught:
            await pg.execute(f"UPDATE seller_admissions SET {change} WHERE id = :id", {"id": rid})
        assert type(caught.value).__name__ == "CheckViolationError", (change, caught.value)
        assert (caught.value.constraint_name or "").startswith("seller_admissions_"), (change, caught.value)
    await _lift(pg, rid)
    with pytest.raises(Exception) as caught:
        await pg.execute("UPDATE seller_admissions SET withdrawn_at = NULL WHERE id = :id", {"id": rid})
    assert "withdrawal is final" in str(caught.value)


async def test_a_stale_brand_key_on_an_exclusion_cannot_be_moved_even_to_its_own_functions_value(private):
    """An exclusion whose stored brand key a later function would refuse (planted here with the CHECK dropped and put
    back NOT VALID, in a transaction rolled back) keeps it: an UPDATE to exactly seller_brand_key(brand_key) is refused
    by 304, by its constraint name, because a mark stands for what its record covers. The runbook says: write a new
    record under the right key."""
    import psycopg2

    raw = private.raw()
    raw.autocommit = False
    try:
        with raw.cursor() as cur:
            cur.execute("ALTER TABLE public.seller_admissions DROP CONSTRAINT ck_seller_admissions_brand_key_normal_form")
            cur.execute("INSERT INTO public.seller_admissions (selling_domain, brand_key, market, tier, origin) "
                        "VALUES ('stalestore.test', 'Brand Alpha', '*', 'excluded', 'person') RETURNING id")
            rid = cur.fetchone()[0]
            cur.execute("ALTER TABLE public.seller_admissions ADD CONSTRAINT ck_seller_admissions_brand_key_normal_form "
                        "CHECK (brand_key = '*' OR brand_key IS NOT DISTINCT FROM public.seller_brand_key(brand_key)) "
                        "NOT VALID")
            cur.execute("SELECT public.seller_brand_key(brand_key) FROM public.seller_admissions WHERE id = %s", (rid,))
            assert cur.fetchone() == ("brand alpha",), "the planted key is stale: its own function maps it elsewhere"
            cur.execute("SAVEPOINT s")
            with pytest.raises(psycopg2.Error) as caught:
                cur.execute("UPDATE public.seller_admissions SET brand_key = public.seller_brand_key(brand_key) "
                            "WHERE id = %s", (rid,))
            assert caught.value.pgcode == "23514"
            assert caught.value.diag.constraint_name == "seller_admissions_live_record_kept", caught.value
            cur.execute("ROLLBACK TO SAVEPOINT s")
    finally:
        raw.rollback()
        raw.close()


async def test_without_304s_record_rules_nothing_is_marked_and_the_apply_is_not_complete(pg, private):
    """With 304's update guard disabled, the back-mark refuses `record_rules_off` and part 7 refuses to call the apply
    complete; enabled again, both go on."""
    from services.seller_admission import backmark

    rid = await _record(pg)
    await _marking(pg, True)
    raw = private.raw()
    try:
        with raw.cursor() as cur:
            cur.execute("ALTER TABLE public.seller_admissions DISABLE TRIGGER seller_admissions_guard_update")
        assert await backmark.record_rules_in_force(pg) is False
        with pytest.raises(backmark.BackmarkRefused) as caught:
            await _backmark(pg, rid)
        assert caught.value.code == "record_rules_off"
        code, lines, _ = _run_runner(private.url, str(_M307), "--apply", "--only", "7-verify")
        assert code != 0 and any("304's record rules" in line for line in lines), "\n".join(lines)
    finally:
        with raw.cursor() as cur:
            cur.execute("ALTER TABLE public.seller_admissions ENABLE TRIGGER seller_admissions_guard_update")
        raw.close()
    assert await backmark.record_rules_in_force(pg) is True
    assert _run_runner(private.url, str(_M307), "--apply", "--only", "7-verify")[0] == 0
    await _marking(pg, False)


_AGENT_EVIDENCE = [{"check": "storefront_reachable", "source": "https://agentstore.test/", "read_at": "2026-11-29",
                    "result": "pass"}]


async def test_migration_304s_update_shapes_run_on_live_rows_with_307_applied(pg, private):
    """304's writers (another session; applied 303 -> 304 -> 307) update live rows' evidence and updated_at,
    checks_stage, expires_at and the held_* / withdrawn_* columns. 307 adds no rule of its own, so each shape 304
    allows goes through: on an agent row, and on a person's exclusion (which 304 never lets be held)."""
    agent = int(await pg.fetch_val(
        "INSERT INTO seller_admissions (selling_domain, brand_key, market, tier, origin, checks_stage, evidence, "
        "expires_at) VALUES ('agentstore.test', 'brand alpha', 'US', 'verified_retailer', 'lane_request', 'live', "
        "CAST(:e AS JSONB), CURRENT_TIMESTAMP + interval '2 hours') RETURNING id",
        {"e": json.dumps(_AGENT_EVIDENCE)}))
    person = await _record(pg, domain="personstore.test")
    later = [dict(_AGENT_EVIDENCE[0], read_at="2026-11-30")]
    # 1. evidence + updated_at
    for rid in (agent, person):
        await pg.execute("UPDATE seller_admissions SET evidence = CAST(:e AS JSONB), updated_at = clock_timestamp() "
                         "WHERE id = :id", {"e": json.dumps(later), "id": rid})
    # 2 and 3. checks_stage and expires_at: an agent row moves live -> full in the full checks (304's setting)
    async with pg.transaction():
        await pg.execute("SET LOCAL pivota.seller_admission_stage_write = 'full'")
        await pg.execute("UPDATE seller_admissions SET checks_stage = 'full', expires_at = decided_at + "
                         "interval '72 hours' WHERE id = :id", {"id": agent})
    await pg.execute("UPDATE seller_admissions SET expires_at = CURRENT_TIMESTAMP + interval '90 days' "
                     "WHERE id = :id", {"id": person})
    # 4. held_* (an agent row; an exclusion is never held, 304) then withdrawn_*
    await pg.execute("UPDATE seller_admissions SET held_at = clock_timestamp(), held_by = 'reviewer', "
                     "held_reason = 'review' WHERE id = :id", {"id": agent})
    for rid in (agent, person):
        await pg.execute("UPDATE seller_admissions SET withdrawn_at = clock_timestamp(), withdrawn_by = 'reviewer', "
                         "withdraw_reason = 'resolved', withdraw_owner_go_ref = 'go-1' WHERE id = :id", {"id": rid})
    rows = {r["id"]: dict(r) for r in await pg.fetch_all(
        "SELECT id, checks_stage, held_at, withdrawn_at, evidence FROM seller_admissions WHERE id IN (:a, :p)",
        {"a": agent, "p": person})}
    assert rows[agent]["checks_stage"] == "full"
    assert rows[agent]["held_at"] is not None and rows[person]["held_at"] is None
    assert all(r["withdrawn_at"] is not None for r in rows.values())
    print(f"\n[m2-304] {private.m304}")


# ── the grants (part 5) and the verification (part 7) ────────────────────────────────────────────────────────


async def _as_role(db, role: str, body):
    async with db.transaction():
        await db.execute(f'SET LOCAL ROLE "{role}"')
        return await body()


def _roles(raw, *names: str) -> None:
    with raw.cursor() as cur:
        for role in names:
            cur.execute(f'DROP ROLE IF EXISTS "{role}"')
            cur.execute(f'CREATE ROLE "{role}" NOLOGIN')


def _drop_roles(raw, *names: str) -> None:
    with raw.cursor() as cur:
        for role in names:
            cur.execute(f"SELECT 1 FROM pg_roles WHERE rolname = %s", (role,))
            if cur.fetchone():
                cur.execute(f'DROP OWNED BY "{role}"')
                cur.execute(f'DROP ROLE "{role}"')


_BODIES = ("seller_exclusion_mark_seed", "seller_exclusion_mark_offer", "seller_exclusion_mark_product",
           "seller_exclusion_enqueue_remark")


async def _denied(pg, role: str, query: str) -> None:
    with pytest.raises(Exception) as caught:
        await _as_role(pg, role, lambda: pg.fetch_all(query))
    assert "permission denied" in str(caught.value), (query, str(caught.value))


async def test_a_role_given_catalog_writes_after_the_apply_needs_nothing_more_and_reads_nothing_of_the_record(pg, private):
    """Review M3 and N1: a role created and given INSERT/SELECT/UPDATE on the three tables AFTER the apply writes with
    marking off and on, its rows marked and the queue written, with no part run again and NOTHING granted on the
    record, the settings or the queue (the trigger bodies are SECURITY DEFINER). It cannot read the record or the
    switch, write or read the queue, learn the list through 307's or 303's functions, or call a body itself."""
    pid = os.getpid()
    late = f"seller_m2_late_{pid}"
    raw = private.raw()
    try:
        _roles(raw, late)
        with raw.cursor() as cur:
            cur.execute(f'GRANT SELECT, INSERT, UPDATE ON external_product_seeds, catalog_offers, catalog_products '
                        f'TO "{late}"')
        await _marking(pg, False)
        keys_off = await _as_role(pg, late, lambda: _write_plan_rows(pg, _plan()))
        assert await _marks(pg, keys_off) == {t: None for t in keys_off}
        await _marking(pg, True)
        rid = await _record(pg)
        keys_on = await _as_role(pg, late, lambda: _write_plan_rows(pg, _plan()))
        assert await _marks(pg, keys_on) == {t: rid for t in keys_on}, "marked, the queue written, as the late role"
        assert await pg.fetch_val("SELECT count(*) FROM seller_exclusion_remark_queue") >= 1
        for query in ("SELECT id FROM seller_admissions", "SELECT selling_domain, brand_key FROM seller_admissions",
                      "SELECT marking FROM seller_admission_settings",
                      "SELECT product_key FROM seller_exclusion_remark_queue",
                      "INSERT INTO seller_exclusion_remark_queue (product_key, enqueued_at) VALUES ('x', now()) "
                      "RETURNING product_key",
                      "UPDATE seller_exclusion_remark_queue SET enqueued_at = now() RETURNING product_key",
                      f"SELECT seller_exclusion_for_row('{DOMAIN}', '{BRAND}', 'US', NULL)",
                      f"SELECT seller_exclusion_for_product('{DOMAIN}', '{BRAND}', NULL)"):
            await _denied(pg, late, query)
        callable_bodies = await pg.fetch_all(  # a trigger-typed call cannot even be described; ask the catalogue
            "SELECT proname FROM pg_proc WHERE proname = ANY(:b) AND has_function_privilege(:r, oid, 'EXECUTE')",
            {"b": list(_BODIES), "r": late})
        assert callable_bodies == [], [r["proname"] for r in callable_bodies]
        assert await pg.fetch_all("SELECT * FROM seller_exclusion_grants_missing()") == []
    finally:
        _drop_roles(raw, late)
        raw.close()
        await _marking(pg, False)


async def test_a_column_level_writer_and_an_offer_writer_without_products_write_as_they_are(pg, private):
    """A role with INSERT on some COLUMNS of the seeds, and a role that writes offers but cannot read catalog_products
    (the offer trigger reads an offer's brand there): both write and are marked, with nothing granted to them, and the
    offer writer still reads nothing of catalog_products (no column is PUBLIC's)."""
    import services.catalog_enrichment_agent.apply as apply_mod

    pid = os.getpid()
    columns, offers = f"seller_m2_col_{pid}", f"seller_m2_off_{pid}"
    raw = private.raw()
    try:
        _roles(raw, columns, offers)
        with raw.cursor() as cur:
            cur.execute(f'GRANT INSERT (id, market, destination_url, domain, price_currency, seed_data) '
                        f'ON external_product_seeds TO "{columns}"')
            cur.execute(f'GRANT SELECT, INSERT, UPDATE ON catalog_offers TO "{offers}"')
        await _marking(pg, True)
        rid = await _record(pg)
        plan = _plan()

        async def seed_insert():
            await pg.execute("INSERT INTO external_product_seeds (id, market, destination_url, domain, price_currency, "
                             "seed_data) VALUES (:i, 'US', :u, :d, 'USD', CAST(:s AS JSONB))",
                             {"i": f"m2col-{uuid.uuid4().hex[:8]}", "u": f"https://{DOMAIN}/p", "d": DOMAIN,
                              "s": json.dumps({"brand": BRAND})})

        async def offer_upsert():
            await pg.execute(apply_mod._OFFER_UPSERT_SQL, _bound(apply_mod._OFFER_UPSERT_SQL, plan["offers"][0]))

        await _as_role(pg, columns, seed_insert)
        await _as_role(pg, offers, offer_upsert)
        assert await _mark(pg, "catalog_offers", plan["offers"][0]["offer_id"]) == rid, "every brand: no product needed"
        assert await pg.fetch_val("SELECT count(*) FROM external_product_seeds WHERE excluded_by_admission_id = :r",
                                  {"r": rid}) == 1
        for query in ("SELECT title FROM catalog_products", "SELECT product_key, brand FROM catalog_products"):
            await _denied(pg, offers, query)
    finally:
        _drop_roles(raw, columns, offers)
        raw.close()
        await _marking(pg, False)


async def test_a_hostile_writer_path_and_temp_tables_cannot_steer_a_definer_body(pg, private):
    """N1: a low-privilege writer puts temp tables named like the record, the switch and the queue first on its path
    (PUBLIC may create temp tables). The definer bodies still read the real record and switch and write the real queue:
    its rows are marked, its decoy queue stays empty, and its decoys never see a row written as the owner."""
    pid = os.getpid()
    hostile = f"seller_m2_hostile_{pid}"
    raw = private.raw()
    try:
        _roles(raw, hostile)
        with raw.cursor() as cur:
            cur.execute(f'GRANT SELECT, INSERT, UPDATE ON external_product_seeds, catalog_offers, catalog_products '
                        f'TO "{hostile}"')
        rid = await _record(pg)
        await _marking(pg, True)

        async def body():
            await pg.execute("SET LOCAL search_path = pg_temp, public")
            await pg.execute("CREATE TEMP TABLE seller_admissions (id int8, tier text, withdrawn_at timestamptz, "
                             "selling_domain text, brand_key text, market text, covered_merchant_ids text[]) "
                             "ON COMMIT DROP")
            await pg.execute("CREATE TEMP TABLE seller_admission_settings (id boolean, marking boolean) "
                             "ON COMMIT DROP")
            await pg.execute("INSERT INTO pg_temp.seller_admission_settings VALUES (true, false)")
            await pg.execute("CREATE TEMP TABLE seller_exclusion_remark_queue (product_key text PRIMARY KEY, "
                             "enqueued_at timestamptz) ON COMMIT DROP")
            keys = await _write_plan_rows(pg, _plan())
            decoy = await pg.fetch_val("SELECT count(*) FROM pg_temp.seller_exclusion_remark_queue")
            return keys, decoy

        keys, decoy = await _as_role(pg, hostile, body)
        assert decoy == 0
        assert await _marks(pg, keys) == {t: rid for t in keys}
        assert await pg.fetch_val("SELECT count(*) FROM public.seller_exclusion_remark_queue") >= 1
    finally:
        _drop_roles(raw, hostile)
        raw.close()
        await _marking(pg, False)


async def test_a_body_made_invoker_or_given_to_public_is_listed_and_parts_4_and_5_put_it_back(pg, private):
    """A body altered to SECURITY INVOKER, or given back to PUBLIC: the list names each, part 7 refuses, and parts 4
    (CREATE OR REPLACE says SECURITY DEFINER again) and 5 (takes PUBLIC's EXECUTE again) put it right."""
    raw = private.raw()
    try:
        with raw.cursor() as cur:
            cur.execute("ALTER FUNCTION public.seller_exclusion_mark_seed() SECURITY INVOKER")
            cur.execute("GRANT EXECUTE ON FUNCTION public.seller_exclusion_enqueue_remark() TO PUBLIC")
        missing = {(r["object_name"], r["privilege"])
                   for r in await pg.fetch_all("SELECT * FROM seller_exclusion_grants_missing()")}
        assert missing == {("public.seller_exclusion_mark_seed()", "SECURITY DEFINER"),
                           ("public.seller_exclusion_enqueue_remark()", "PUBLIC may call it")}, missing
        code, lines, done = _run_runner(private.url, str(_M307), "--apply", "--only", "7-verify")
        assert code == 1 and "cannot run as their owner" in done["error"], lines
        code, lines, _ = _run_runner(private.url, str(_M307), "--apply", "--only", "4-functions",
                                     "--only", "5-grants", "--only", "7-verify")
        assert code == 0, lines
        assert await pg.fetch_all("SELECT * FROM seller_exclusion_grants_missing()") == []
    finally:
        raw.close()


async def test_part_5_stops_the_apply_when_a_bodys_owner_lacks_a_privilege(pg, private):
    """The offer body is owned by a role that cannot read catalog_products (it reads an offer's brand there). Part 5
    must fail, naming the owner and the privilege, before part 6 creates any trigger that would then fail a writer."""
    pid = os.getpid()
    owner = f"seller_m2_owner_{pid}"
    raw = private.raw()
    try:
        _roles(raw, owner)
        with raw.cursor() as cur:
            cur.execute(f'GRANT SELECT ON seller_admissions, seller_admission_settings TO "{owner}"')
            cur.execute(f'GRANT SELECT, INSERT, UPDATE ON seller_exclusion_remark_queue TO "{owner}"')
            cur.execute(f'ALTER FUNCTION public.seller_exclusion_mark_offer() OWNER TO "{owner}"')
            for statement in _part("6-triggers"):  # back to between parts 4 and 5: no trigger yet
                if statement.lstrip().startswith("DROP TRIGGER"):
                    cur.execute(statement)
            cur.execute("SELECT count(*) FROM pg_trigger WHERE tgname LIKE 'zz_seller_exclusion%'")
            assert cur.fetchone() == (0,)
        code, lines, done = _run_runner(private.url, str(_M307), "--apply", "--from-part", "5-grants")
        assert code == 1 and done["failed_part"] == "5-grants", lines
        assert f"{owner}: catalog_products SELECT" in done["error"], done["error"]
        with raw.cursor() as cur:
            cur.execute("SELECT count(*) FROM pg_trigger WHERE tgname LIKE 'zz_seller_exclusion%'")
            assert cur.fetchone() == (0,), "part 6 never ran"
    finally:
        with raw.cursor() as cur:
            cur.execute("ALTER FUNCTION public.seller_exclusion_mark_offer() OWNER TO CURRENT_USER")
        _drop_roles(raw, owner)
        code, lines, _ = _run_runner(private.url, str(_M307), "--apply", "--from-part", "5-grants")
        raw.close()
        assert code == 0, lines
        code, lines, _ = _run_runner(private.url, str(_M307), "--apply", "--from-part", "5-grants")
        assert code == 0, lines


# ── the runner ───────────────────────────────────────────────────────────────────────────────────────────────


def test_the_runner_is_a_dry_run_by_default_and_honours_each_parts_mode():
    runner = _runner()
    lines: List[str] = []
    assert runner.run([str(_M307)], out=lines.append, url="postgresql://nowhere.invalid/none") == 0
    done = json.loads(lines[-1].split(" ", 1)[1])
    assert done["status"] == "dry_run" and done["parts"][-1] == "7-verify" and done["parts"][0] == "1a-seeds-column"
    sets = {line.split(":")[0]: line for line in lines if line.startswith("PART ")}
    assert "SET LOCAL lock_timeout = '3s'" in sets["PART 1b-offers-column transaction"]
    assert "SET LOCAL statement_timeout = 0" in sets["PART 2a-seeds-validate transaction"], "no short VALIDATE timeout"
    assert "SET LOCAL statement_timeout = '60s'" in sets["PART 1b-offers-column transaction"]
    assert "SET statement_timeout = 0" in sets["PART 3a-seeds-index autocommit"]
    assert runner.part_settings("transaction", ["ALTER TABLE t VALIDATE CONSTRAINT c"], lock_timeout="3s",
                                statement_timeout="60s")[1] == "SET LOCAL statement_timeout = 0"
    bad: List[str] = []
    assert runner.run([str(_M307), "--from-part", "9-nothing"], out=bad.append) == 2


def test_the_runner_stops_at_a_failed_part_and_resumes_from_it(private):
    """Part 1b's ACCESS EXCLUSIVE is queued behind an open reader: its lock_timeout ends the wait, the part rolls
    back, the parts before it stay, and the run resumes from the failed part to a passing verification."""
    import time

    raw = private.raw()
    blocker = private.raw()
    try:
        assert _run_runner(private.url, str(_M307_DOWN), "--apply", destroy_marks=True)[0] == 0
        blocker.autocommit = False
        with blocker.cursor() as cur:
            cur.execute("LOCK TABLE catalog_offers IN ACCESS SHARE MODE")
        start = time.perf_counter()
        code, lines, done = _run_runner(private.url, str(_M307), "--apply")
        elapsed = time.perf_counter() - start
        assert code == 1 and done["failed_part"] == "1b-offers-column", lines
        assert done["parts"] == ["1a-seeds-column"] and "--from-part 1b-offers-column" in done["resume"]
        # The part's own SET LOCAL lock_timeout (3 s) ended the wait, inside its transaction: not the session's 20 s,
        # which is all that would bound it if the part ran as autocommit statements (SET LOCAL a no-op there).
        assert elapsed < 8, f"the part's own lock_timeout did not bound the wait ({elapsed:.1f} s)"
        with raw.cursor() as cur:
            cur.execute("SELECT table_name FROM information_schema.columns "
                        "WHERE column_name = 'excluded_by_admission_id' ORDER BY 1")
            assert [r[0] for r in cur.fetchall()] == ["external_product_seeds"], "1a stays, 1b rolled back"
        blocker.rollback()
        code, lines, done = _run_runner(private.url, str(_M307), "--apply", "--from-part", "1b-offers-column")
        assert code == 0 and done["parts"][0] == "1b-offers-column" and done["parts"][-1] == "7-verify", lines
    finally:
        blocker.rollback()
        blocker.close()
        raw.close()
        _apply_307(private.url)


def test_the_verification_part_refuses_an_invalid_index(private):
    raw = private.raw()
    try:
        with raw.cursor() as cur:
            cur.execute("UPDATE pg_index SET indisvalid = false WHERE indexrelid = "
                        "'ix_catalog_offers_excluded_by_admission'::regclass")
        code, _, done = _run_runner(private.url, str(_M307), "--apply", "--only", "7-verify")
        assert code == 1 and "ix_catalog_offers_excluded_by_admission" in done["error"]
    finally:
        with raw.cursor() as cur:
            cur.execute("UPDATE pg_index SET indisvalid = true WHERE indexrelid = "
                        "'ix_catalog_offers_excluded_by_admission'::regclass")
        raw.close()
    assert _run_runner(private.url, str(_M307), "--apply", "--only", "7-verify")[0] == 0


# ── the drain never waits for a writer ───────────────────────────────────────────────────────────────────────


async def test_the_drain_skips_a_product_a_live_writer_holds_instead_of_waiting(pg, private):
    """Two connections. A writer holds the product's queue row (its brand change re-enqueued it) and will write the
    product's offers next: the drain must not lock the offers and then wait on the queue row (that order
    deadlocked). Then a writer holding an offer first: the drain skips that product too."""
    from services.seller_admission import backmark

    alpha = await _record(pg, brand="brand alpha")
    keys = await _write_plan_rows(pg, _plan(brand=BRAND))
    product, offer = keys["catalog_products"], keys["catalog_offers"]
    assert await pg.fetch_val("SELECT count(*) FROM seller_exclusion_remark_queue") == 1
    writer = private.raw()
    writer.autocommit = False
    try:
        with writer.cursor() as cur:
            cur.execute("SET lock_timeout = '10s'")
            cur.execute("UPDATE catalog_products SET brand = 'Brand Beta' WHERE product_key = %s", (product,))
        out = await asyncio.wait_for(backmark.drain_remark_queue(apply=True, db=pg), timeout=8)
        assert out["drained"] == 0 and out["left_in_queue"] == 1, out
        with writer.cursor() as cur:
            cur.execute("UPDATE catalog_offers SET currency = currency WHERE product_key = %s", (product,))
        writer.commit()
        # The other order: the writer holds an offer first. The drain does not wait for it at all (NOWAIT), not
        # even for its own lock_timeout: a bounded wall time, well under the 3 s a wait would take.
        with writer.cursor() as cur:
            cur.execute("UPDATE catalog_offers SET availability = availability WHERE offer_id = %s", (offer,))
        start = time.perf_counter()
        out = await asyncio.wait_for(backmark.drain_remark_queue(apply=True, db=pg), timeout=8)
        assert time.perf_counter() - start < 1.5, "the drain waited for the writer's lock"
        assert out["drained"] == 0 and out["skipped_busy"] == 1 and out["left_in_queue"] == 1, out
        writer.commit()
    finally:
        writer.rollback()
        writer.close()
    out = await backmark.drain_remark_queue(apply=True, db=pg)
    assert out["drained"] == 1 and out["left_in_queue"] == 0
    assert await _mark(pg, "catalog_offers", offer) is None, "Brand Beta: the brand-alpha record no longer covers it"
    assert alpha


# ── the mark pass: stale marks and the running cap ───────────────────────────────────────────────────────────


async def test_the_mark_pass_clears_a_stale_mark_left_while_marking_was_off(pg):
    rid = await _record(pg)
    keys = await _write_plan_rows(pg, _plan())
    seed = keys["external_product_seeds"]
    await _marking(pg, False)
    await pg.execute("UPDATE external_product_seeds SET domain = :d, canonical_url = :u, destination_url = :u "
                     "WHERE id = :k", {"d": OTHER, "u": f"https://{OTHER}/p", "k": seed})
    assert await _mark(pg, "external_product_seeds", seed) == rid, "no trigger kept the mark"
    await _marking(pg, True)
    summary = await _backmark(pg, rid)
    assert summary["pass"] == "mark" and summary["status"] == "done"
    assert summary["tables"]["external_product_seeds"]["cleared"] == 1
    assert await _mark(pg, "external_product_seeds", seed) is None
    assert await _mark(pg, "catalog_offers", keys["catalog_offers"]) == rid


async def test_a_batch_that_would_cross_the_cap_is_rolled_back_on_postgres(pg, monkeypatch):
    from services.seller_admission import backmark

    rid = await _record(pg)
    for _ in range(3):
        await _write_plan_rows(pg, _plan())
    await _marking(pg, False)
    for table in _TABLES:
        await pg.execute(f"UPDATE {table} SET excluded_by_admission_id = NULL")
    await _marking(pg, True)
    real_count = backmark.count_backmark

    async def stale_count(*a, **k):  # the offers and products arrived after the count
        counts = await real_count(*a, **k)
        for table in ("catalog_offers", "catalog_products"):
            counts[table] = backmark._zero()
        return counts

    monkeypatch.setattr(backmark, "count_backmark", stale_count)
    monkeypatch.setattr(backmark, "BACKMARK_CAP_ROWS", 4)  # 3 seeds fit; the offer batch of 2 would make 5
    summary = await _backmark(pg, rid, batch=2)
    assert summary["status"] == "held_over_cap" and summary["held_at"] == "catalog_offers", summary
    marked = await pg.fetch_val("SELECT (SELECT count(*) FROM external_product_seeds WHERE excluded_by_admission_id "
                                "= :r) + (SELECT count(*) FROM catalog_offers WHERE excluded_by_admission_id = :r)",
                                {"r": rid})
    assert marked == 3, "the seeds were marked; the offer batch that crossed was rolled back"
    status = await pg.fetch_val("SELECT status FROM seller_exclusion_backmark_runs WHERE admission_id = :r "
                                "AND table_name = 'catalog_offers'", {"r": rid})
    assert status == "held_over_cap"


# ── 303's length guards, through 307's database ────────────────────────────────────────────────────────────────


async def test_the_registrable_domain_length_guards_in_sql(pg):
    import time

    from services.seller_admission.domain import seller_registrable_domain as code_copy

    host_253 = "x" * 249 + ".com"
    url_2048 = "https://examplestore.test/" + "p" * (2048 - len("https://examplestore.test/"))
    long_url = "https://www.examplestore.test/products/" + "p" * 500_000 + "?q=" + "@" * 1000
    long_netloc = "https://" + "u" * 1100 + "@examplestore.test:443/"  # short host, extracted over 1024
    for value in (host_253, "x" * 250 + ".com", "https://www." + host_253 + "/", url_2048, url_2048 + "p",
                  long_url, long_netloc):
        got = await pg.fetch_val("SELECT seller_registrable_domain(CAST(:v AS TEXT))", {"v": value})
        assert got == code_copy(value), value[:40]
    assert code_copy(long_url) == "examplestore.test" and code_copy(long_netloc) is None
    start = time.perf_counter()
    for size in (64_000, 500_000, 5_000_000):
        assert await pg.fetch_val("SELECT seller_registrable_domain(repeat('a', :n) || '.com')", {"n": size}) is None
        assert await pg.fetch_val("SELECT seller_registrable_domain('https://' || repeat('a.', :n) || 'com/')",
                                  {"n": size // 2}) is None
        assert await pg.fetch_val("SELECT seller_registrable_domain('https://examplestore.test/' || repeat('p', :n))",
                                  {"n": size}) == "examplestore.test", "a long URL with a short host keeps its key"
    assert time.perf_counter() - start < 3.0, "linear: no step reads past the extracted-host guard"
    cases = json.loads((_REPO / "tests/fixtures/seller_admission_key_cases_v1.json").read_text("utf-8"))["domains"]
    for case in cases:
        got = await pg.fetch_val("SELECT seller_registrable_domain(CAST(:raw AS TEXT))", {"raw": case["raw"]})
        assert got == case["registrable"], case["name"]


# ── composition ──────────────────────────────────────────────────────────────────────────────────────────────


async def test_the_mark_fires_last_of_the_before_row_triggers(pg, private):
    rows = await pg.fetch_all(
        "SELECT c.relname AS t, t.tgname AS name FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
        "WHERE NOT t.tgisinternal AND (t.tgtype & 1) <> 0 AND (t.tgtype & 2) <> 0 "
        "AND c.relname IN ('external_product_seeds', 'catalog_offers', 'catalog_products') ORDER BY 1, 2")
    by_table: Dict[str, List[str]] = {}
    for r in rows:
        by_table.setdefault(r["t"], []).append(r["name"])
    for table, names in by_table.items():
        assert names[-1] == "zz_seller_exclusion_mark", (table, names)
    # The existing triggers are there to compose with: 081, 138, 246, 260 and the gateway's 057.
    assert {"trg_enforce_seed_data_lock", "trg_eps_search_text_sync"} <= set(by_table["external_product_seeds"])
    assert "trg_catalog_offers_forget_unread_price_check" in by_table["catalog_offers"]
    assert {"trg_catalog_products_content_changed_at", "trg_catalog_products_stamp_name_norm_insert",
            "trg_catalog_products_stamp_name_norm_update"} <= set(by_table["catalog_products"])
    rid = await _record(pg)
    keys = await _write_plan_rows(pg, _plan())
    seed = await pg.fetch_one("SELECT search_text, excluded_by_admission_id FROM external_product_seeds WHERE id = :k",
                              {"k": keys["external_product_seeds"]})
    assert DOMAIN in seed["search_text"] and seed["excluded_by_admission_id"] == rid
    product = await pg.fetch_one("SELECT name_norm, excluded_by_admission_id FROM catalog_products "
                                 "WHERE product_key = :k", {"k": keys["catalog_products"]})
    assert product["name_norm"] and product["excluded_by_admission_id"] == rid
    print(f"\n[m2] gateway mig 057 trigger: {private.gateway_057}; private database locale {private.locale}")


async def test_a_real_writer_writes_rows_the_trigger_marks(pg, monkeypatch):
    """catalog_enrichment_agent.apply.apply_ingest_plan, the enrichment agent's own writer, end to end. Some of its
    helpers read the module-global database handle; every module's binding of it is pointed at the private
    database for this test only."""
    import db.database as core
    import services.catalog_enrichment_agent.apply  # noqa: F401 -- imported before the handles are swapped
    from services.catalog_enrichment_agent.apply import apply_ingest_plan

    shared = core.database
    for module in list(sys.modules.values()):
        if module is not None and getattr(module, "database", None) is shared:
            monkeypatch.setattr(module, "database", pg)

    from services.catalog_enrichment_agent.ingestion import ingest_validated_jsonl

    rid = await _record(pg)
    slug = f"item-{uuid.uuid4().hex[:8]}"
    plan = ingest_validated_jsonl([{
        "pdp": {"brand": BRAND, "product_name": f"Item {slug}", "category_path": "beauty/makeup/lip/lipstick",
                "currency": "USD", "source_domain": DOMAIN},
        "offers": [{"merchant_inferred": "Example Store", "destination_url": f"https://www.{DOMAIN}/products/{slug}",
                    "canonical_url": f"https://www.{DOMAIN}/products/{slug}",
                    "image_url": f"https://www.{DOMAIN}/img/{slug}.jpg", "price": 12.0, "in_stock": True,
                    "validated_at": "2026-11-20T10:00:00Z"}],
    }])
    counts = await apply_ingest_plan(plan, batch_label="m2-real-writer", db=pg)
    summary = json.dumps(counts, default=str, sort_keys=True)
    assert counts["pdps"] == 1 and counts["seeds"] == 1, summary
    pk = plan["pdps"][0]["product_key"]
    assert await _mark(pg, "catalog_products", pk) == rid
    offers = await pg.fetch_all("SELECT excluded_by_admission_id AS m FROM catalog_offers WHERE product_key = :k",
                                {"k": pk})
    seeds = await pg.fetch_all("SELECT excluded_by_admission_id AS m FROM external_product_seeds "
                               "WHERE attached_product_key = :k", {"k": pk})
    assert offers and {r["m"] for r in offers} == {rid}
    assert seeds and {r["m"] for r in seeds} == {rid}


# ── the trigger's cost, by counted reads (the wall-clock timing is tests/bench_seller_admission_m2_timing.py) ──


_COUNTED_ROWS = 40
_SETTINGS = "seller_admission_settings"


async def _writer_shapes(db, label: str, rows: int):
    """The writer shapes, in the order they must run: the seed upsert and the offer upsert of the enrichment apply
    (inserts, then the same rows again through their ON CONFLICT arm), and catalog_sync's SQLAlchemy offer update
    (`table.update().values(...)`, the shape its _upsert_by_pk sends). Writes each row's product first, outside any
    shape. Returns (name, write) pairs; each write sends `rows` statements."""
    import services.catalog_enrichment_agent.apply as apply_mod
    from db.catalog import catalog_offers

    plans = [_plan(name=f"Timed {label} {i}") for i in range(rows)]
    for plan in plans:
        await db.execute(apply_mod._PDP_UPSERT_SQL, _bound(apply_mod._PDP_UPSERT_SQL, plan["pdp"]))
    seeds = [_bound(apply_mod._SEED_UPSERT_SQL, dict(p["seeds"][0], seller_ref=None, seed_kind=None)) for p in plans]
    offers = [_bound(apply_mod._OFFER_UPSERT_SQL, p["offers"][0]) for p in plans]

    def upsert(sql, bound):
        async def write():
            for row in bound:
                await db.execute(sql, row)
        return write

    async def sync_update():
        for p in plans:
            o = p["offers"][0]
            await db.execute(catalog_offers.update().where(catalog_offers.c.offer_id == o["offer_id"]).values(
                source_domain=o["source_domain"], currency=o["currency"], list_price=o["list_price"],
                offer_payload=o["offer_payload"], availability=o["availability"]))

    return [("seed_upsert_insert", upsert(apply_mod._SEED_UPSERT_SQL, seeds)),
            ("seed_upsert_update", upsert(apply_mod._SEED_UPSERT_SQL, seeds)),
            ("offer_upsert_insert", upsert(apply_mod._OFFER_UPSERT_SQL, offers)),
            ("offer_upsert_update", upsert(apply_mod._OFFER_UPSERT_SQL, offers)),
            ("catalog_sync_offer_update", sync_update)]


async def _table_reads(db) -> Dict[str, int]:
    """Scans started on each user table by this backend in this transaction (sequential + index; a plan change
    between the two keeps the count). Read inside one transaction block: Postgres flushes these counters only
    when the backend is idle outside a transaction, so two reads in one block differ by exactly what ran between."""
    rows = await db.fetch_all("SELECT relname AS t, seq_scan + coalesce(idx_scan, 0) AS n "
                              "FROM pg_stat_xact_user_tables")
    return {r["t"]: int(r["n"]) for r in rows}


_MARK_FUNCTIONS = ("seller_exclusion_mark_seed", "seller_exclusion_mark_offer", "seller_exclusion_mark_product")


async def _mark_firings(db) -> int:
    """Calls of the zz_seller_exclusion_mark trigger functions in this transaction (needs track_functions on):
    the firings, counted by Postgres apart from anything the trigger body does."""
    return int(await db.fetch_val("SELECT coalesce(sum(calls), 0) FROM pg_stat_xact_user_functions "
                                  "WHERE schemaname = 'public' AND funcname = ANY(:f)", {"f": list(_MARK_FUNCTIONS)}))


async def _count_reads(db, label: str) -> Dict[str, Dict[str, Any]]:
    """Per writer shape, the reads each table took while that shape wrote _COUNTED_ROWS rows (zeros left out), and
    how many times the mark trigger fired doing it."""
    out = {}
    for name, write in await _writer_shapes(db, label, _COUNTED_ROWS):
        async with db.transaction():
            await db.execute("SET LOCAL track_functions = 'pl'")
            before, fired_before = await _table_reads(db), await _mark_firings(db)
            await write()
            after, fired_after = await _table_reads(db), await _mark_firings(db)
        out[name] = {"firings": fired_after - fired_before,
                     "reads": {t: after.get(t, 0) - before.get(t, 0) for t in set(before) | set(after)
                               if after.get(t, 0) != before.get(t, 0)}}
    return out


async def _without_then_with_the_trigger(pg, private, measure) -> Dict[str, Any]:
    """`measure(db, label)` with no trigger, with the trigger and marking off, and with marking on and one live
    exclusion that covers none of the rows (the full path runs). The trigger is put back whatever happens."""
    raw = private.raw()
    out: Dict[str, Any] = {}
    try:
        await _record(pg, domain="unrelatedstore.test")
        with raw.cursor() as cur:
            for table in _TABLES:
                cur.execute(f"DROP TRIGGER IF EXISTS zz_seller_exclusion_mark ON {table}")
        out["no_trigger"] = await measure(pg, "none")
        _apply_part(raw, "transaction", _part("6-triggers"))
        await _marking(pg, False)
        out["marking_off"] = await measure(pg, "off")
        await _marking(pg, True)
        out["marking_on"] = await measure(pg, "on")
    finally:
        _apply_part(raw, "transaction", _part("6-triggers"))
        raw.close()
    return out


async def _clear_written_rows(db) -> None:
    for table in ("catalog_offers", "external_product_seeds", "catalog_products"):
        await db.execute(f"DELETE FROM {table}")


async def test_with_marking_off_each_firing_reads_the_settings_row_and_nothing_else(pg, private):
    """307's claim for the dial-off path, held by count rather than by clock: against the same writes with no
    trigger, the trigger with marking off adds exactly one read of seller_admission_settings per firing and no read
    of any other table, for every real writer shape. Postgres counts the firings itself (the trigger function's
    calls): one per row on an insert or a plain update, two on an ON CONFLICT update (BEFORE INSERT, then BEFORE
    UPDATE OF the key columns). The control: with marking on the same firings read the settings row once each and
    seller_admissions at least once each, so the counter sees the trigger's work."""
    async def measure(db, label):
        reads = await _count_reads(db, label)
        await _clear_written_rows(db)
        return reads

    reads = await _without_then_with_the_trigger(pg, private, measure)
    assert set(reads["no_trigger"]) == set(reads["marking_off"]) == set(reads["marking_on"]) and reads["no_trigger"]
    for shape in reads["no_trigger"]:
        base, off, on = (reads[cond][shape] for cond in ("no_trigger", "marking_off", "marking_on"))
        assert base["firings"] == 0, ("the trigger was dropped for the no-trigger run", shape, reads)
        firings = off["firings"]
        assert firings >= _COUNTED_ROWS and on["firings"] == firings, ("one firing per row or more, the same with "
                                                                        "marking on", shape, reads)
        b, o, n = base["reads"], off["reads"], on["reads"]
        added_off = {t: o.get(t, 0) - b.get(t, 0) for t in set(b) | set(o) if o.get(t, 0) != b.get(t, 0)}
        assert added_off == {_SETTINGS: firings}, ("marking off: one settings read per firing, nothing else",
                                                   shape, added_off, firings, reads)
        assert n.get(_SETTINGS, 0) - b.get(_SETTINGS, 0) == firings, ("marking on: one settings read per firing",
                                                                       shape, reads)
        assert n.get("seller_admissions", 0) - b.get("seller_admissions", 0) >= firings, (
            "marking on reads seller_admissions on every firing", shape, reads)


# ── qualified names: a writer's path, temp tables, a real dump and restore ──────────────────────────────────


_PINNED = ["search_path=pg_catalog, public, pg_temp", "standard_conforming_strings=on", "row_security=off"]


async def test_every_307_function_is_public_and_pinned(pg):
    """The catalogue, not the file's text: every function 307 makes is in public and carries the three settings, so a
    body is never resolved by the caller's path, never reads its literals under the caller's quoting, and never sees a
    row-security filter; the four trigger bodies, and only they, are SECURITY DEFINER."""
    rows = await pg.fetch_all(
        "SELECT p.proname, n.nspname, p.proconfig FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
        "WHERE p.proname LIKE 'seller_exclusion%' AND p.proname <> 'seller_exclusion_for_row' ORDER BY 1")
    assert len(rows) == 14, [r["proname"] for r in rows]
    for r in rows:
        assert r["nspname"] == "public", r["proname"]
        assert list(r["proconfig"] or []) == _PINNED, r["proname"]
    definers = await pg.fetch_all("SELECT p.proname FROM pg_proc p WHERE p.proname LIKE 'seller_exclusion%' "
                                  "AND p.prosecdef ORDER BY 1")
    assert [r["proname"] for r in definers] == sorted(_BODIES), "the four trigger bodies, and only they, are definer"
    triggers = await pg.fetch_all(
        "SELECT t.tgname, n.nspname FROM pg_trigger t JOIN pg_proc p ON p.oid = t.tgfoid "
        "JOIN pg_namespace n ON n.oid = p.pronamespace WHERE t.tgname LIKE 'zz_seller_exclusion%'")
    assert len(triggers) == 5 and {r["nspname"] for r in triggers} == {"public"}


async def test_a_writer_with_its_own_path_and_temp_tables_gets_the_same_mark(pg):
    """A session whose temp tables are named like 303's (and come first on its path) still has its rows judged against
    the real record and the real switch: the decoys say marking is off and no exclusion exists."""
    rid = await _record(pg)
    await _marking(pg, True)
    async with pg.transaction():
        await pg.execute("CREATE TEMP TABLE seller_admissions (id int8, tier text, withdrawn_at timestamptz, "
                         "selling_domain text, brand_key text, market text, covered_merchant_ids text[]) "
                         "ON COMMIT DROP")
        await pg.execute("CREATE TEMP TABLE seller_admission_settings (id boolean, marking boolean) ON COMMIT DROP")
        await pg.execute("INSERT INTO pg_temp.seller_admission_settings VALUES (true, false)")
        await pg.execute("SET LOCAL search_path = pg_temp, public")
        keys = await _write_plan_rows(pg, _plan())
    assert await _marks(pg, keys) == {t: rid for t in keys}
    await _marking(pg, False)


def _dump_tools(major: int) -> Optional[str]:
    which = shutil.which("pg_dump")
    for d in ([os.environ["PG_BIN_DIR"]] if os.environ.get("PG_BIN_DIR") else []) + [
            f"/usr/lib/postgresql/{major}/bin", f"/opt/homebrew/opt/postgresql@{major}/bin",
            f"/usr/local/opt/postgresql@{major}/bin"] + ([os.path.dirname(which)] if which else []):
        tools = [os.path.join(d, t) for t in ("pg_dump", "pg_restore", "psql")]
        if all(os.path.exists(t) for t in tools) and f"(PostgreSQL) {major}." in subprocess.run(
                [tools[0], "--version"], capture_output=True, text=True, timeout=10).stdout:
            return d
    return None


@pytest.mark.parametrize("fmt", ["custom", "plain"])
async def test_a_real_dump_and_restore_keeps_the_marks_and_keeps_marking(pg, private, fmt):
    """pg_dump of the database with 303, 304 and 307 applied and rows marked, restored into an empty one: the rows keep
    their marks, the functions their pins, the trigger bodies SECURITY DEFINER and kept from PUBLIC, the triggers their
    state, and a new row in the restored database is
    marked by the restored functions (pg_restore runs the bodies under an empty search_path)."""
    import psycopg2
    from urllib.parse import urlsplit, urlunsplit

    tools = _dump_tools(int(await pg.fetch_val("SHOW server_version_num")) // 10000)
    if tools is None:
        pytest.skip("needs pg_dump, pg_restore and psql of the server's major version (PG_BIN_DIR)")
    rid = await _record(pg)
    await _marking(pg, True)
    keys = await _write_plan_rows(pg, _plan())
    assert await _marks(pg, keys) == {t: rid for t in keys}
    name = f"seller_adm_m2_restore_{fmt}_{os.getpid()}_test"
    url = urlunsplit(urlsplit(private.url)._replace(path=f"/{name}"))
    admin = psycopg2.connect(DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://"))
    admin.autocommit = True
    dump = Path(tempfile.mkdtemp()) / f"m2.{fmt}"
    try:
        with admin.cursor() as cur:
            cur.execute(f'DROP DATABASE IF EXISTS "{name}"')
            cur.execute(f'CREATE DATABASE "{name}" TEMPLATE template0 ENCODING \'UTF8\'')
        flag = "-Fc" if fmt == "custom" else "-Fp"
        done = subprocess.run([f"{tools}/pg_dump", flag, "--no-owner", "-f", str(dump), private.url],
                              capture_output=True, text=True, timeout=300)
        assert done.returncode == 0, done.stderr[-2000:]
        if fmt == "custom":
            done = subprocess.run([f"{tools}/pg_restore", "--no-owner", "--exit-on-error", "-d", url, str(dump)],
                                  capture_output=True, text=True, timeout=300)
        else:
            done = subprocess.run([f"{tools}/psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "-d", url, "-f", str(dump)],
                                  capture_output=True, text=True, timeout=300)
        assert done.returncode == 0, done.stderr[-2000:]
        conn = psycopg2.connect(url)
        conn.autocommit = True
        try:
            with conn.cursor() as cur:
                for table, key in keys.items():
                    cur.execute(f"SELECT excluded_by_admission_id FROM public.{table} WHERE {_KEY[table]} = %s",
                                (key,))
                    assert cur.fetchone() == (rid,), table
                cur.execute("SELECT count(*) FROM pg_proc WHERE proname LIKE 'seller_exclusion%%' "
                            "AND proname <> 'seller_exclusion_for_row' AND proconfig = %s", (_PINNED,))
                assert cur.fetchone() == (14,)
                cur.execute("SELECT proname FROM pg_proc WHERE proname LIKE 'seller_exclusion%%' AND prosecdef "
                            "AND NOT has_function_privilege('public', oid, 'EXECUTE') ORDER BY 1")
                assert [r[0] for r in cur.fetchall()] == sorted(_BODIES), "definer, and PUBLIC still may not call them"
                cur.execute("SELECT count(*) FROM public.seller_exclusion_grants_missing()")
                assert cur.fetchone() == (0,)
                cur.execute("SELECT tgname, tgenabled FROM pg_trigger WHERE tgname LIKE 'zz_seller_exclusion%%' "
                            "ORDER BY 1, 2")
                assert {r[1] for r in cur.fetchall()} == {"O"}
        finally:
            conn.close()
        from databases import Database

        restored = Database(url)
        await restored.connect()
        try:
            fresh = await _write_plan_rows(restored, _plan())
            assert await _marks(restored, fresh) == {t: rid for t in fresh}
        finally:
            await restored.disconnect()
    finally:
        with admin.cursor() as cur:
            cur.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s "
                        "AND pid <> pg_backend_pid()", (name,))
            cur.execute(f'DROP DATABASE IF EXISTS "{name}"')
        admin.close()
        await _marking(pg, False)


# ── the down file refuses to drop marks; the settings row is required ───────────────────────────────────────


def _columns(raw) -> List[str]:
    with raw.cursor() as cur:
        cur.execute("SELECT table_name FROM information_schema.columns WHERE table_schema = 'public' "
                    "AND column_name = 'excluded_by_admission_id' ORDER BY 1")
        return [r[0] for r in cur.fetchall()]


async def test_the_down_file_refuses_while_marking_is_on_or_a_row_is_marked(pg, private):
    """Every part refuses: with marking on, and with marking off but a row still marked. Told to destroy the marks,
    it goes. Plain psql -f without ON_ERROR_STOP, which goes on past each refusal, drops nothing either."""
    rid = await _record(pg)
    await _marking(pg, True)
    keys = await _write_plan_rows(pg, _plan())
    assert await _marks(pg, keys) == {t: rid for t in keys}
    raw = private.raw()
    try:
        code, lines, _ = _run_runner(private.url, str(_M307_DOWN), "--apply")
        assert code != 0 and any("marking is on" in line for line in lines), "\n".join(lines)
        await _marking(pg, False)
        code, lines, _ = _run_runner(private.url, str(_M307_DOWN), "--apply")
        assert code != 0 and any("are marked" in line for line in lines), "\n".join(lines)
        assert _columns(raw) == ["catalog_offers", "catalog_products", "external_product_seeds"]
        tools = _dump_tools(int(await pg.fetch_val("SHOW server_version_num")) // 10000)
        if tools is not None:
            done = subprocess.run([f"{tools}/psql", "-X", "-q", "-d", private.url, "-f", str(_M307_DOWN)],
                                  capture_output=True, text=True, timeout=120)
            assert "307 down refused" in done.stderr, done.stderr[-1000:]
            assert _columns(raw) == ["catalog_offers", "catalog_products", "external_product_seeds"]
            with raw.cursor() as cur:
                cur.execute("SELECT count(*) FROM pg_trigger WHERE tgname LIKE 'zz_seller_exclusion%'")
                assert cur.fetchone() == (5,), "plain psql went on past each refusal and dropped nothing"
        code, lines, _ = _run_runner(private.url, str(_M307_DOWN), "--apply", destroy_marks=True)
        assert code == 0, "\n".join(lines)
        assert _columns(raw) == []
        # Then the order the files were applied in, backwards: 307, 304, 303.
        with raw.cursor() as cur:
            cur.execute("SET pivota.destroy_seller_admissions = 'yes'")
        _apply_file_in_one_transaction(raw, _M304_DOWN)
        _apply_file_in_one_transaction(raw, _M303_DOWN)
        with raw.cursor() as cur:
            cur.execute("SELECT to_regclass('public.seller_admissions'), to_regclass('public.seller_admission_seller_clears')")
            assert cur.fetchone() == (None, None)
    finally:
        _apply_file_in_one_transaction(raw, _M303)
        _apply_304(raw)
        raw.close()
        _apply_307(private.url)


async def test_a_missing_settings_row_is_an_error_never_marking_off(pg, private):
    """303's switch gone: a guarded write fails by name instead of going unmarked (in a transaction rolled back)."""
    import psycopg2

    await _record(pg)
    keys = await _write_plan_rows(pg, _plan())
    raw = private.raw()
    raw.autocommit = False
    try:
        with raw.cursor() as cur:
            cur.execute("ALTER TABLE public.seller_admission_settings DISABLE TRIGGER USER")
            cur.execute("DELETE FROM public.seller_admission_settings")
            for table, key in keys.items():
                column = {"external_product_seeds": "domain"}.get(table, "source_domain")
                cur.execute("SAVEPOINT s")
                with pytest.raises(psycopg2.Error) as caught:
                    cur.execute(f"UPDATE public.{table} SET {column} = {column} WHERE {_KEY[table]} = %s", (key,))
                assert "seller_admission_settings has no row" in str(caught.value), table
                assert caught.value.pgcode == "55000", table
                cur.execute("ROLLBACK TO SAVEPOINT s")
    finally:
        raw.rollback()
        raw.close()


# ── READ COMMITTED, named: a role whose default is another level can still lift and expire ───────────────────


@pytest.mark.parametrize("level", ["repeatable read", "serializable"])
async def test_the_lift_and_the_expiry_sweep_name_read_committed_whatever_the_roles_default(private, monkeypatch, level):
    """Migration 304 refuses a withdrawal outside READ COMMITTED. With the role's default set to another level, the
    admin lift and the expiry sweep still withdraw (each names READ COMMITTED for its own statement), and the record
    is withdrawn; without the named level they were refused (record_refused_by_database)."""
    from databases import Database

    from services.seller_admission import backmark, exclusions

    raw = private.raw()
    with raw.cursor() as cur:
        cur.execute("SELECT current_user")
        role = cur.fetchone()[0]
        cur.execute(f'ALTER ROLE "{role}" SET default_transaction_isolation = %s', (level,))
    db = Database(private.url)
    await db.connect()
    try:
        assert await db.fetch_val("SHOW default_transaction_isolation") == level
        await _reset(db)
        lifted = await _record(db, domain="liftstore.test")
        expiring = int(await db.fetch_val(
            "INSERT INTO seller_admissions (selling_domain, brand_key, market, tier, origin, expires_at) "
            "VALUES ('expirestore.test', '*', '*', 'excluded', 'person', CURRENT_TIMESTAMP - interval '1 minute') "
            "RETURNING id"))
        monkeypatch.setattr(exclusions, "database", db)
        out = await exclusions.lift_exclusion(record_id=lifted, owner_go_ref="go-1", reason="lifted", actor="reviewer")
        assert out["record_id"] == lifted
        swept = await backmark.expiry_sweep(apply=True, db=db, poke=_NoPoke(), sleep=_no_sleep)
        assert expiring in swept["withdrawn"], swept
        rows = await db.fetch_all("SELECT id, withdrawn_at FROM seller_admissions WHERE id IN (:a, :b)",
                                  {"a": lifted, "b": expiring})
        assert all(r["withdrawn_at"] is not None for r in rows) and len(rows) == 2
    finally:
        await db.disconnect()
        with raw.cursor() as cur:
            cur.execute(f'ALTER ROLE "{role}" RESET default_transaction_isolation')
        raw.close()


# ── a finished pass is verified, not trusted (review H1, M1) ─────────────────────────────────────────────────


async def test_a_mark_changed_after_a_finished_pass_is_repaired_by_a_plain_apply(pg):
    """H1 scenario A: R's mark pass finishes; marking goes off and a covered row loses its mark; marking back on, the
    runbook's plain --apply (no --restart) puts it back: the verifying count walks the table again."""
    from services.seller_admission import backmark

    rid = await _record(pg)
    await _marking(pg, True)
    keys = await _write_plan_rows(pg, _plan())
    assert (await _backmark(pg, rid))["status"] == "done"
    await _marking(pg, False)
    await pg.execute("UPDATE catalog_offers SET excluded_by_admission_id = NULL WHERE offer_id = :k",
                     {"k": keys["catalog_offers"]})
    await _marking(pg, True)
    dry = await backmark.run_backmark(rid, apply=False, db=pg)
    assert dry["rows_to_set"] == 1
    again = await _backmark(pg, rid)
    assert again["status"] == "done", again
    assert again["verify"][0]["out_of_line"] == {"catalog_offers": 1} and again["verify"][-1]["out_of_line"] == {}
    assert await _marks(pg, keys) == {t: rid for t in keys}
    await _marking(pg, False)


async def test_the_sweep_retry_clears_a_mark_left_after_its_clear_pass_finished(pg):
    """H1 scenario B: an expired record's clear pass finishes; a mark of it is planted again; the next sweep finds the
    record on its `uncleared` list and clears the mark (the retry restarts the pass)."""
    from services.seller_admission import backmark

    await _marking(pg, True)
    rid = int(await pg.fetch_val(
        "INSERT INTO seller_admissions (selling_domain, brand_key, market, tier, origin, expires_at) "
        "VALUES (:d, '*', '*', 'excluded', 'person', CURRENT_TIMESTAMP + interval '1 hour') RETURNING id",
        {"d": DOMAIN}))
    keys = await _write_plan_rows(pg, _plan())
    assert await _marks(pg, keys) == {t: rid for t in keys}
    async with backmark.read_committed(pg):
        await pg.execute("UPDATE seller_admissions SET withdrawn_at = CURRENT_TIMESTAMP, withdrawn_by = 'expiry', "
                         "withdraw_reason = 'expired' WHERE id = :id", {"id": rid})
    first = await backmark.expiry_sweep(apply=True, db=pg, poke=_NoPoke(), sleep=_no_sleep)
    assert first["backmarks"][rid]["status"] == "done" and await _marks(pg, keys) == {t: None for t in keys}
    await _marking(pg, False)  # nothing maintains marks now: plant one of the withdrawn record
    await pg.execute("UPDATE catalog_products SET excluded_by_admission_id = :r WHERE product_key = :k",
                     {"r": rid, "k": keys["catalog_products"]})
    await _marking(pg, True)
    second = await backmark.expiry_sweep(apply=True, db=pg, poke=_NoPoke(), sleep=_no_sleep)
    assert rid in second["uncleared"] and second["backmarks"][rid]["status"] == "done", second
    assert await _mark(pg, "catalog_products", keys["catalog_products"]) is None
    await _marking(pg, False)


async def test_a_writer_in_flight_behind_the_walk_is_caught_by_the_verifying_count(pg, private, monkeypatch):
    """M1: a writer at REPEATABLE READ took its snapshot before R committed, so its trigger leaves its row unmarked; it
    commits only after the walk has passed (here: just before the verifying count). The count finds the row out of
    line, the table is walked again, and the row ends marked."""
    from databases import Database

    from services.seller_admission import backmark

    await _marking(pg, True)
    db2 = Database(private.url)
    await db2.connect()
    tx = None
    try:
        tx = db2.transaction(isolation="repeatable_read")
        await tx.start()
        await db2.fetch_val("SELECT count(*) FROM seller_admissions")  # the snapshot: no R in it
        rid = await _record(pg)
        keys = await _write_plan_rows(db2, _plan())  # its trigger reads the old snapshot: no record covers the row
        calls = {"n": 0}
        real = backmark.count_backmark

        async def count_then_commit(*a, **kw):
            calls["n"] += 1
            if calls["n"] == 2:  # the first verifying count: the walk is over, now the writer commits
                await tx.commit()
            return await real(*a, **kw)

        monkeypatch.setattr(backmark, "count_backmark", count_then_commit)
        summary = await _backmark(pg, rid)
        tx = None
        assert summary["status"] == "done", summary
        assert summary["verify"][0]["out_of_line"], "the row came in behind the walk"
        assert await _marks(pg, keys) == {t: rid for t in keys}
    finally:
        if tx is not None:
            await tx.rollback()
        await db2.disconnect()
        await _marking(pg, False)


async def test_the_down_file_locks_before_it_checks_bounds_its_wait_and_runs_only_at_read_committed(pg, private):
    """M2: under plain psql -f, where SET LOCAL does nothing, a part whose table a reader holds fails after its own
    3 s lock timeout instead of queueing every catalog writer behind it; nothing is dropped. A session whose default
    level is REPEATABLE READ is refused by name."""
    import time

    tools = _dump_tools(int(await pg.fetch_val("SHOW server_version_num")) // 10000)
    if tools is None:
        pytest.skip("needs psql of the server's major version (PG_BIN_DIR)")
    await _marking(pg, False)
    await pg.execute("UPDATE catalog_offers SET excluded_by_admission_id = NULL WHERE excluded_by_admission_id IS NOT NULL")
    raw = private.raw()
    blocker = private.raw()
    try:
        blocker.autocommit = False
        with blocker.cursor() as cur:
            cur.execute("LOCK TABLE public.catalog_offers IN ACCESS SHARE MODE")
        start = time.perf_counter()
        done = subprocess.run([f"{tools}/psql", "-X", "-q", "-d", private.url, "-f", str(_M307_DOWN)],
                              capture_output=True, text=True, timeout=120)
        elapsed = time.perf_counter() - start
        assert "lock timeout" in done.stderr, done.stderr[-1500:]
        assert elapsed < 20, f"the parts' own lock timeouts did not bound the wait ({elapsed:.1f} s)"
        assert _columns(raw) == ["catalog_offers", "catalog_products", "external_product_seeds"]
        with raw.cursor() as cur:
            cur.execute("SELECT count(*) FROM pg_trigger WHERE tgname LIKE 'zz_seller_exclusion%'")
            assert cur.fetchone() == (5,)
        blocker.rollback()
        env = dict(os.environ, PGOPTIONS="-c default_transaction_isolation=repeatable\\ read")
        done = subprocess.run([f"{tools}/psql", "-X", "-q", "-d", private.url, "-f", str(_M307_DOWN)],
                              capture_output=True, text=True, timeout=120, env=env)
        assert "run it at READ COMMITTED" in done.stderr, done.stderr[-1500:]
        assert _columns(raw) == ["catalog_offers", "catalog_products", "external_product_seeds"]
    finally:
        blocker.rollback()
        blocker.close()
        raw.close()


# ── review LOW 2, 4, 6 ───────────────────────────────────────────────────────────────────────────────────────


async def test_304s_record_rules_need_both_guards_whole_and_its_person_record_checks(pg, private):
    """LOW 2: the one check (seller_exclusion_record_rules_in_force) is false when the update guard watches only some
    columns, and when 304's CHECK that keeps agent rows off the exclusion tier is gone."""
    import psycopg2  # noqa: F401

    raw = private.raw()
    raw.autocommit = False
    try:
        with raw.cursor() as cur:
            cur.execute("SELECT public.seller_exclusion_record_rules_in_force()")
            assert cur.fetchone() == (True,)
            cur.execute("SAVEPOINT a")
            cur.execute("DROP TRIGGER seller_admissions_guard_update ON public.seller_admissions")
            cur.execute("CREATE TRIGGER seller_admissions_guard_update BEFORE UPDATE OF tier ON public.seller_admissions "
                        "FOR EACH ROW EXECUTE FUNCTION public.seller_admissions_guard_update()")
            cur.execute("SELECT public.seller_exclusion_record_rules_in_force()")
            assert cur.fetchone() == (False,), "an update guard on one column only"
            cur.execute("ROLLBACK TO SAVEPOINT a")
            cur.execute("ALTER TABLE public.seller_admissions DROP CONSTRAINT ck_seller_admissions_origin_agent_tier")
            cur.execute("SELECT public.seller_exclusion_record_rules_in_force()")
            assert cur.fetchone() == (False,), "304's CHECK gone"
    finally:
        raw.rollback()
        raw.close()


def test_the_verification_part_refuses_a_same_named_index_on_another_column(private):
    """LOW 6: part 7 checks the index by its table and column, not by its name alone."""
    raw = private.raw()
    try:
        with raw.cursor() as cur:
            cur.execute("DROP INDEX public.ix_catalog_offers_excluded_by_admission")
            cur.execute("CREATE INDEX ix_catalog_offers_excluded_by_admission ON public.catalog_offers (offer_id) "
                        "WHERE excluded_by_admission_id IS NOT NULL")
        code, lines, done = _run_runner(private.url, str(_M307), "--apply", "--only", "7-verify")
        assert code == 1 and "ix_catalog_offers_excluded_by_admission" in done["error"], lines
    finally:
        with raw.cursor() as cur:
            cur.execute("DROP INDEX IF EXISTS public.ix_catalog_offers_excluded_by_admission")
            cur.execute("CREATE INDEX ix_catalog_offers_excluded_by_admission ON public.catalog_offers "
                        "(excluded_by_admission_id) WHERE excluded_by_admission_id IS NOT NULL")
        raw.close()
    assert _run_runner(private.url, str(_M307), "--apply", "--only", "7-verify")[0] == 0


async def test_a_locked_row_interrupts_the_pass_by_name_and_a_rerun_finishes_it(pg, private):
    """LOW 4: a writer holding a covered row past the batch's lock timeout ends the pass `interrupted` (55P03), every
    committed batch kept; once it lets go, the same run finishes."""
    from services.seller_admission import backmark

    await _marking(pg, False)
    keys = await _write_plan_rows(pg, _plan())
    rid = await _record(pg)
    await _marking(pg, True)
    blocker = private.raw()
    blocker.autocommit = False
    try:
        with blocker.cursor() as cur:
            cur.execute("SELECT 1 FROM public.catalog_offers WHERE offer_id = %s FOR UPDATE", (keys["catalog_offers"],))
        summary = await backmark.run_backmark(rid, apply=True, db=pg, poke=_NoPoke(), sleep=_no_sleep)
        assert summary["status"] == "interrupted" and summary["interrupted_at"] == "catalog_offers", summary
        assert summary["tables"]["catalog_offers"]["sqlstate"] == "55P03"
    finally:
        blocker.rollback()
        blocker.close()
    again = await backmark.run_backmark(rid, apply=True, db=pg, poke=_NoPoke(), sleep=_no_sleep)
    assert again["status"] == "done" and await _marks(pg, keys) == {t: rid for t in keys}
    await _marking(pg, False)


async def test_the_sweep_reports_a_locked_record_and_goes_on_with_the_next(pg, private):
    """LOW 4: one expired record a writer holds is reported (its withdrawal's lock timeout, 55P03); the next expired
    record is still withdrawn and cleared; the sweep says incomplete."""
    from services.seller_admission import backmark

    await _marking(pg, True)
    ids = []
    for domain in ("lockedstore.test", "freestore.test"):
        ids.append(int(await pg.fetch_val(
            "INSERT INTO seller_admissions (selling_domain, brand_key, market, tier, origin, expires_at) "
            "VALUES (:d, '*', '*', 'excluded', 'person', CURRENT_TIMESTAMP - interval '1 minute') RETURNING id",
            {"d": domain})))
    locked, free = ids
    blocker = private.raw()
    blocker.autocommit = False
    try:
        with blocker.cursor() as cur:
            cur.execute("SELECT 1 FROM public.seller_admissions WHERE id = %s FOR UPDATE", (locked,))
        swept = await backmark.expiry_sweep(apply=True, db=pg, poke=_NoPoke(), sleep=_no_sleep)
    finally:
        blocker.rollback()
        blocker.close()
    assert swept["errors"][locked] == {"step": "withdraw", "sqlstate": "55P03"}, swept
    assert free in swept["withdrawn"] and swept["backmarks"][free]["status"] == "done"
    assert swept["status"] == "incomplete" and locked in swept["incomplete"]
    await _marking(pg, False)
