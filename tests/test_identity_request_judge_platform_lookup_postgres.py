"""The request judge's platform read against a real Postgres: the server cancels a read that runs out
of time (SET LOCAL statement_timeout), and the pooled connection comes back usable.

Runs only against a THROWAWAY database whose name says so:

    IDENTITY_REQUEST_JUDGE_PG_URL=postgresql://localhost:5432/irj_scratch_platform_lookup \\
        pytest tests/test_identity_request_judge_platform_lookup_postgres.py

It creates and drops its own table and view (catalog_products is a VIEW here, so a pg_sleep can make
the read slow). Synthetic rows only.
"""

from __future__ import annotations

import os
import time

import pytest

import db.database  # noqa: F401 - installs the repo's cancellation-safe patches on `databases`
from services import identity_request_judge as rj

PG_URL = (os.getenv("IDENTITY_REQUEST_JUDGE_PG_URL") or "").strip()
_DBNAME = PG_URL.rsplit("/", 1)[-1].split("?")[0]

pytestmark = pytest.mark.skipif(
    not PG_URL.startswith(("postgresql://", "postgres://")) or "scratch" not in _DBNAME,
    reason="needs a throwaway Postgres database named *scratch* in IDENTITY_REQUEST_JUDGE_PG_URL",
)

SLOW_VIEW = ("CREATE OR REPLACE VIEW catalog_products AS SELECT r.product_key, r.source_product_id, r.platform "
             "FROM irj_cp_rows r CROSS JOIN LATERAL pg_sleep(3)")
FAST_VIEW = ("CREATE OR REPLACE VIEW catalog_products AS SELECT r.product_key, r.source_product_id, r.platform "
             "FROM irj_cp_rows r")


@pytest.fixture()
async def pg():
    from databases import Database

    database = Database(PG_URL, min_size=1, max_size=1)  # one connection: the next query must reuse it
    await database.connect()
    try:
        await database.execute("DROP VIEW IF EXISTS catalog_products")
        await database.execute("DROP TABLE IF EXISTS irj_cp_rows")
        await database.execute("CREATE TABLE irj_cp_rows (product_key TEXT PRIMARY KEY, source_product_id TEXT, "
                               "platform TEXT NOT NULL)")
        await database.execute("INSERT INTO irj_cp_rows VALUES ('k1', 's1', 'shopify'), ('k2', 's2', 'wix')")
        yield database
    finally:
        await database.execute("DROP VIEW IF EXISTS catalog_products")
        await database.execute("DROP TABLE IF EXISTS irj_cp_rows")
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
