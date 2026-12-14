"""scripts/ops/index_eligible_recall_counts.py on the production dialect: the real citable-lane SQL and
the real search, the READ ONLY transaction, read-only pooled connections, the database-name pin, and
a savepoint per call (a call that fails does not abort the run).

    DATABASE_URL=postgresql://127.0.0.1:5432/<tag>_test python3.11 -m pytest tests/test_index_eligible_recall_counts_postgres.py

Schema: the citation read-surfaces gate's (the shared model plus its lightweight DDL). Rows are written
before the pool is made read-only, and removed at teardown. Never point this at prod.
"""

from __future__ import annotations

import asyncio
import contextvars
import importlib.util
import os
from pathlib import Path

import pytest

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://")

pytestmark = pytest.mark.skipif(not _IS_PG, reason="needs a Postgres DATABASE_URL -- see the module docstring")

_REPO = Path(__file__).resolve().parent.parent
_SAFE_DB_MARKERS = ("dialect_check", "_test", "test_")
PK = "pk_recall_count_probe"
CK = "ck_recall_count_probe"
QUERY = "zephyrine"


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, _REPO / rel)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


counts = _load("index_eligible_recall_counts", "scripts/ops/index_eligible_recall_counts.py")


def _dbname():
    return DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]


@pytest.fixture(scope="module")
def seeded():
    if not any(m in _dbname() for m in _SAFE_DB_MARKERS):
        pytest.skip("DATABASE_URL does not name a test database")
    import db.catalog  # noqa: F401  (registers Tables on the shared MetaData)
    import services.pivot_query_service  # noqa: F401
    from sqlalchemy import create_engine, text

    from db.database import metadata

    gate = _load("citation_read_surfaces_gate", "tests/test_citation_read_surfaces_postgres.py")
    engine = create_engine(DATABASE_URL)
    metadata.create_all(engine, checkfirst=True)
    with engine.begin() as conn:
        for chunk in gate._LIGHTWEIGHT_DDL.split(";"):
            statement = chunk.strip()
            if not statement or all(not line.strip() or line.strip().startswith("--") for line in statement.splitlines()):
                continue
            conn.execute(text(statement))
    cleanup = [
        "DELETE FROM index_pipeline_state WHERE content_key = :ck",
        "DELETE FROM catalog_products WHERE product_key = :pk",
        "CREATE TABLE IF NOT EXISTS recall_count_write_probe (id int)",
    ]
    with engine.begin() as conn:
        for sql in cleanup:
            conn.execute(text(sql), {"ck": CK, "pk": PK})
        # A citable-only product: index-eligible, live, published, with no SKU and no offer.
        conn.execute(text(
            "INSERT INTO catalog_products (product_key, content_key, merchant_id, platform, source_product_id,"
            " title, source_system, sync_status, pdp_lifecycle_stage)"
            " VALUES (:pk, :ck, 'm_recall_probe', 'shopify', 'src_recall_probe', 'Zephyrine Probe Cream',"
            " 'shopify', 'live', 'published')"), {"pk": PK, "ck": CK})
        conn.execute(text(
            "INSERT INTO index_pipeline_state (content_key, serving_eligible, index_eligible) VALUES (:ck, TRUE, TRUE)"),
            {"ck": CK})
    yield engine
    with engine.begin() as conn:
        conn.execute(text(cleanup[0]), {"ck": CK})
        conn.execute(text(cleanup[1]), {"pk": PK})
        conn.execute(text("DROP TABLE IF EXISTS recall_count_write_probe"))
    engine.dispose()


@pytest.fixture()
async def ro_database(seeded):
    """The app's own `database`, made read-only the way the script makes it, then put back."""
    from db.database import database

    options = database._backend._options
    saved = dict(options.get("server_settings") or {}) if "server_settings" in options else None
    counts.make_pool_read_only(database)
    await database.connect()
    try:
        yield database
    finally:
        await database.disconnect()
        if saved is None:
            options.pop("server_settings", None)
        else:
            options["server_settings"] = saved


def _collect():
    lines = []

    def emit(line, flush=True):
        lines.append(line)

    return lines, emit


@pytest.mark.asyncio
async def test_the_real_lane_adds_the_citable_row_on_every_inform_surface_and_writes_nothing(ro_database, monkeypatch):
    monkeypatch.delenv(counts.FLAG, raising=False)
    lines, emit = _collect()
    summary = await counts.run(ro_database, [QUERY], env="staging", expect_db=_dbname(), emit=emit)

    assert lines[0].startswith("GATE_OPEN ") and lines[-1] == "DONE"
    assert summary["citation_search"]["citable_total"] == 1
    for surface in ("pivot_query", "agent_search"):
        assert summary[surface]["citable_total"] == 1, (surface, lines)
        assert summary[surface]["errors"] == 0 and summary[surface]["lane_failures"] == 0
    query_line = next(line for line in lines if line.startswith("QUERY "))
    assert '"off_citable": 0' in query_line
    assert counts.FLAG not in os.environ  # put back as it was


@pytest.mark.asyncio
async def test_a_write_inside_a_surface_is_refused_and_the_next_surface_still_runs(ro_database, monkeypatch):
    from services import pivot_query_service as pqs

    async def writes(**_):
        await ro_database.execute("INSERT INTO recall_count_write_probe (id) VALUES (1)")
        return []

    monkeypatch.setattr(pqs, "_fetch_citable_canonical_rows", writes)
    lines, emit = _collect()
    summary = await counts.run(ro_database, [QUERY], env="staging", expect_db=_dbname(), emit=emit)
    assert summary["citation_search"]["errors"] == 1
    assert "ReadOnlySQLTransaction" in next(line for line in lines if line.startswith("QUERY "))
    # The search's own lane is the same patched function, and the search swallows its failure: counted.
    assert summary["pivot_query"]["errors"] == 0 and summary["pivot_query"]["lane_failures"] == 1
    assert summary["agent_search"]["errors"] == 0 and summary["agent_search"]["lane_failures"] == 1  # per call, not running


@pytest.mark.asyncio
async def test_a_connection_outside_the_run_cannot_write_either(ro_database):
    async def outside():
        await ro_database.execute("INSERT INTO recall_count_write_probe (id) VALUES (1)")

    task = asyncio.create_task(outside(), context=contextvars.Context())
    with pytest.raises(Exception, match="read-only"):
        await task


@pytest.mark.asyncio
async def test_another_database_closes_the_gate_before_any_search(ro_database, monkeypatch):
    from services import pivot_query_service as pqs

    async def never(*_, **__):
        raise AssertionError("searched")

    monkeypatch.setattr(pqs, "search_pivot_catalog", never)
    monkeypatch.setattr(pqs, "_fetch_citable_canonical_rows", never)
    lines, emit = _collect()
    with pytest.raises(counts.GateClosed, match="EXPECT_DB"):
        await counts.run(ro_database, [QUERY], env="production", expect_db=_dbname() + "_other", emit=emit)
    assert lines == []


@pytest.mark.asyncio
async def test_a_pool_that_was_not_made_read_only_closes_the_gate(seeded):
    from db.database import database

    await database.connect()
    try:
        lines, emit = _collect()
        with pytest.raises(counts.GateClosed, match="pooled connections"):
            await counts.run(database, [QUERY], env="staging", expect_db=_dbname(), emit=emit)
        assert lines == []
    finally:
        await database.disconnect()
