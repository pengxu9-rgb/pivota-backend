"""The request judge's platform read against a real Postgres: the server cancels a read that runs out
of time (SET LOCAL statement_timeout), and the pooled connection comes back usable.

Collected by the Postgres dialect gate, like every *_postgres.py file:

    DATABASE_URL=postgresql://postgres:postgres@localhost:5432/pivota_dialect_check \\
        pytest tests/test_identity_request_judge_platform_lookup_postgres.py

Everything it creates lives in its OWN schema (dropped with CASCADE afterwards), and its one pooled
connection puts that schema first on its search_path (a connection setting). So its `catalog_products` VIEW (a pg_sleep can
make the read slow) shadows the real table for this connection only, and the gate database's own
catalog_products table is never touched. Synthetic rows only.
"""

from __future__ import annotations

import os
import time

import pytest

import db.database  # noqa: F401 - installs the repo's cancellation-safe patches on `databases`
from services import identity_request_judge as rj

PG_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = PG_URL.startswith(("postgresql://", "postgres://"))
_SAFE_DB_MARKERS = ("dialect_check", "_test", "test_", "localhost/pivota_dialect", "scratch")
_DBNAME = PG_URL.rsplit("/", 1)[-1].split("?")[0]

# The gate's convention: run only on a throwaway Postgres database.
pytestmark = pytest.mark.skipif(
    not _IS_PG or not any(m in _DBNAME or m in PG_URL for m in _SAFE_DB_MARKERS),
    reason="needs a throwaway Postgres DATABASE_URL",
)

SCHEMA = f"irj_platform_lookup_{os.getpid()}"

SLOW_VIEW = (f"CREATE OR REPLACE VIEW {SCHEMA}.catalog_products AS SELECT r.product_key, r.source_product_id, r.platform "
             f"FROM {SCHEMA}.irj_cp_rows r CROSS JOIN LATERAL pg_sleep(3)")
FAST_VIEW = (f"CREATE OR REPLACE VIEW {SCHEMA}.catalog_products AS SELECT r.product_key, r.source_product_id, r.platform "
             f"FROM {SCHEMA}.irj_cp_rows r")


@pytest.fixture()
async def pg():
    from databases import Database

    # One connection, so the next query must reuse it. Our schema comes first on ITS search_path, set as a
    # connection setting: the pool resets session state (a plain SET) whenever a connection is released.
    database = Database(PG_URL, min_size=1, max_size=1, server_settings={"search_path": f"{SCHEMA}, public"})
    await database.connect()
    try:
        await database.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        await database.execute(f"CREATE SCHEMA {SCHEMA}")
        await database.execute(f"CREATE TABLE {SCHEMA}.irj_cp_rows (product_key TEXT PRIMARY KEY, "
                               "source_product_id TEXT, platform TEXT NOT NULL)")
        await database.execute(f"INSERT INTO {SCHEMA}.irj_cp_rows VALUES ('k1', 's1', 'shopify'), "
                               "('k2', 's2', 'wix')")
        yield database
    finally:
        await database.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        await database.disconnect()


async def test_a_read_past_its_time_is_cancelled_by_the_server_and_the_connection_is_reusable(pg):
    await pg.execute(SLOW_VIEW)
    started = time.monotonic()
    with pytest.raises(rj.PlatformLookupTimeout) as caught:
        await rj.lookup_stored_platforms(["k1", "s2"], db=pg, deadline=time.monotonic() + 0.2)
    elapsed = time.monotonic() - started
    assert elapsed < 1.5  # the view sleeps 3 s: the server stopped it, near the 200 ms bound
    assert getattr(caught.value.__cause__, "sqlstate", None) == "57014"  # Postgres's own cancel

    # the pool's only connection came back usable, and nothing of ours is still running
    assert await pg.fetch_val("SELECT 1") == 1
    still = await pg.fetch_val("SELECT count(*) FROM pg_stat_activity WHERE pid <> pg_backend_pid() "
                               "AND state = 'active' AND query LIKE '%catalog_products%'")
    assert still == 0
    # the transaction's SET LOCAL ended with it: the session has no statement_timeout left behind
    assert await pg.fetch_val("SHOW statement_timeout") == "0"


async def test_a_read_with_time_left_answers_from_the_stored_platform(pg):
    await pg.execute(FAST_VIEW)
    got = await rj.lookup_stored_platforms(["k1", "s2", "k9"], db=pg, deadline=time.monotonic() + 2.0)
    assert got == {"k1": "shopify", "s2": "not_shopify"}
    assert await pg.fetch_val("SHOW statement_timeout") == "0"


async def test_no_time_left_sends_nothing(pg):
    await pg.execute(FAST_VIEW)
    with pytest.raises(rj.PlatformLookupTimeout):
        await rj.lookup_stored_platforms(["k1"], db=pg, deadline=time.monotonic() - 1)
    assert await pg.fetch_val("SELECT 1") == 1
