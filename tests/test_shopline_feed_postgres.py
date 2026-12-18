"""Migration 335 (the granted-feed copy, public.ucp_feed_*) and the feed lane's database tests, on real Postgres.

What only Postgres shows: that 335, as its gated one-off applies it, runs twice, holds under an empty search_path and
refuses tables of another shape with nothing changed; that the down file drops everything and refuses outside READ
COMMITTED; that a real pg_dump and pg_restore brings the four tables back as they were; and that the lane (batched
staging, the pointer flip, batched deletes, withdrawals, shadow mode) does what tests/test_shopline_feed.py says,
whose database tests run here on the applied file. The Parquet case is left to that file: pyarrow is not in
requirements.txt, and a skip fails this gate.

    DATABASE_URL=postgresql://postgres@localhost:5432/shopline_feed_test \\
        python -m pytest tests/test_shopline_feed_postgres.py

THIS MODULE MUST NOT IMPORT `main` (the gate runs every test_*_postgres.py in one process).
"""

from __future__ import annotations

import inspect as _inspect
import os
import subprocess

import pytest

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://")
_SAFE_DB_MARKERS = ("_test", "dialect_check")
_DBNAME = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]
pytestmark = pytest.mark.skipif(
    not _IS_PG or not any(m in _DBNAME for m in _SAFE_DB_MARKERS),
    reason="needs a throwaway Postgres DATABASE_URL",
)

from tests import test_shopline_feed as _feed  # noqa: E402
from tests import test_shopline_feed_direct as _direct  # noqa: E402
from tests.test_shopline_feed import DOWN, MIGRATION, Partner, apply, drop_tables, dsn, key, q  # noqa: E402,F401

# The lane's database tests: every test of that file that takes the `dsn` fixture, except the Parquet one.
for _name, _fn in [*vars(_feed).items(), *vars(_direct).items()]:
    if (
        _name.startswith("test_")
        and callable(_fn)
        and "dsn" in _inspect.signature(_fn).parameters
        and "parquet" not in _name
    ):
        globals()[_name] = _fn
assert "test_dual_route_copy_and_signed_paths" in globals()
assert "test_full_cycle" in globals(), "the lane's database tests are found by their parameter"

_SHAPE_SQL = {
    "columns": """
        SELECT table_name || '.' || column_name AS k,
               concat_ws(' | ', data_type, is_nullable, column_default) AS v
          FROM information_schema.columns
         WHERE table_schema = 'public' AND table_name LIKE 'ucp\\_feed\\_%'""",
    "constraints": """
        SELECT k.conname AS k, pg_catalog.pg_get_constraintdef(k.oid) AS v
          FROM pg_catalog.pg_constraint k JOIN pg_catalog.pg_class c ON c.oid = k.conrelid
          JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
         WHERE n.nspname = 'public' AND c.relname LIKE 'ucp\\_feed\\_%'""",
    "indexes": """
        SELECT indexname AS k, indexdef AS v FROM pg_catalog.pg_indexes
         WHERE schemaname = 'public' AND tablename LIKE 'ucp\\_feed\\_%'""",
}


def _shape(url):
    return {part: dict(q(url, sql)) for part, sql in _SHAPE_SQL.items()}


def test_335_runs_twice_and_holds_under_an_empty_search_path(dsn):
    built = _shape(dsn)
    assert (len(built["columns"]), len(built["constraints"]), len(built["indexes"])) == (44, 20, 5), {
        k: len(v) for k, v in built.items()}
    code, printed = apply(MIGRATION, dsn)
    assert code == 0, printed
    assert _shape(dsn) == built
    drop_tables(dsn)
    code, printed = apply(MIGRATION, dsn, options="-c search_path=")
    assert code == 0, printed
    assert _shape(dsn) == built


@pytest.mark.parametrize("ddl", [
    "CREATE TABLE public.ucp_feed_polls (source text PRIMARY KEY)",
    "ALTER TABLE public.ucp_feed_records DROP CONSTRAINT ck_ucp_feed_records_body",
    "ALTER TABLE public.ucp_feed_snapshots ADD COLUMN extra text",
    "DROP INDEX public.ix_ucp_feed_records_merchant; "
    "CREATE INDEX ix_ucp_feed_records_merchant ON public.ucp_feed_records (merchant_id)",
])
def test_335_refuses_tables_of_another_shape_and_changes_nothing(dsn, ddl):
    if ddl.startswith("CREATE TABLE"):
        drop_tables(dsn)
    q(dsn, ddl)
    before = _shape(dsn)
    code, printed = apply(MIGRATION, dsn)
    assert code != 0 and "335 refused" in printed, printed
    assert _shape(dsn) == before


async def test_without_335_the_lane_refuses_and_writes_nothing(dsn, key):
    from services.ucp_feed.sync import sync
    from services.ucp_feed.transport import FeedError

    drop_tables(dsn)
    p = Partner()
    with pytest.raises(FeedError, match="feed_tables_missing"):
        await sync(dsn, p.cfg, mode="on", request=p.get)
    assert not p.calls


async def test_335_down_drops_the_copy_and_reruns_clean(dsn, key):
    from services.ucp_feed.sync import sync

    p = Partner()
    await sync(dsn, p.cfg, mode="on", request=p.get)
    code, printed = apply(DOWN, dsn)
    assert code == 0, printed
    for table in ("ucp_feed_polls", "ucp_feed_snapshots", "ucp_feed_records", "ucp_feed_merchants"):
        assert q(dsn, f"SELECT to_regclass('public.{table}') IS NULL")[0][0], table
    assert apply(DOWN, dsn)[0] == 0, "the down file on absent tables changes nothing and succeeds"
    assert apply(MIGRATION, dsn)[0] == 0


def test_335_down_refuses_outside_read_committed(dsn):
    code, printed = apply(DOWN, dsn, options="-c default_transaction_isolation=repeatable\\ read")
    assert code != 0 and "335 down refused: run it in READ COMMITTED" in printed, printed
    assert q(dsn, "SELECT to_regclass('public.ucp_feed_polls') IS NOT NULL")[0][0]


async def test_335_survives_a_real_pg_dump_and_pg_restore(dsn, key):
    import psycopg2

    from services.ucp_feed.sync import sync
    from tests.test_a2a_rail_held_wait_close_postgres import _pg_bin

    p = Partner()
    await sync(dsn, p.cfg, mode="on", request=p.get)
    before = _shape(dsn)
    counts = q(dsn, "SELECT (SELECT count(*) FROM public.ucp_feed_records), "
                    "(SELECT count(*) FROM public.ucp_feed_merchants)")[0]
    server = int(q(dsn, "SHOW server_version_num")[0][0]) // 10000
    bin_dir = _pg_bin(server)
    if bin_dir is None:
        pytest.skip(f"needs pg_dump and pg_restore of the server's major ({server}); set PG_BIN_DIR")
    base, _, name = dsn.rpartition("/")
    name = name.split("?")[0]
    dst = f"{name}_335dst"
    admin = psycopg2.connect(f"{base}/postgres")
    admin.autocommit = True
    try:
        with admin.cursor() as c:
            c.execute(f'DROP DATABASE IF EXISTS "{dst}"')
            c.execute(f'CREATE DATABASE "{dst}"')
        tables = [a for t in ("ucp_feed_polls", "ucp_feed_snapshots", "ucp_feed_records", "ucp_feed_merchants")
                  for a in ("-t", f"public.{t}")]
        blob = subprocess.run([os.path.join(bin_dir, "pg_dump"), "-Fc", "--no-owner", "--no-privileges", *tables,
                               f"{base}/{name}"], capture_output=True, check=True).stdout
        done = subprocess.run([os.path.join(bin_dir, "pg_restore"), "--exit-on-error", "--no-owner",
                               "--no-privileges", "-d", f"{base}/{dst}"], input=blob, capture_output=True)
        assert done.returncode == 0, done.stderr.decode()[-2000:]
        restored = f"{base}/{dst}"
        assert _shape(restored) == before
        assert q(restored, "SELECT (SELECT count(*) FROM public.ucp_feed_records), "
                           "(SELECT count(*) FROM public.ucp_feed_merchants)")[0] == counts
        # The restored copy refuses what the original refuses, and 335 recognises it as its own shape.
        code, printed = apply(MIGRATION, restored, options="-c search_path=")
        assert code == 0, printed
    finally:
        with admin.cursor() as c:
            c.execute(f'DROP DATABASE IF EXISTS "{dst}"')
        admin.close()
