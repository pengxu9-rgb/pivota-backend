"""db/identity_lane_memberships on the PRODUCTION dialect.

Picked up by .github/workflows/postgres-dialect-gate.yml through the `tests/test_*_postgres.py` glob.
What only Postgres can show:

  * MIGRATION 305 IS THE ONLY BUILDER. The table has no startup heal; the shared fixture builds it from
    the migration, split the way the migration runner splits it, and a second apply is a no-op.
  * PREPARE. The module's statements are planned against that schema (the ON CONFLICT target is the
    unique constraint; the DO UPDATE's WHERE; LIMIT bound).
  * The column types: no `text` column and every character column bounded, so no listing content fits.
  * The CHECKs refuse the catalog's source, an unknown status, verdict, grain or stage, and a short
    fingerprint, even to a writer that bypasses the module.
  * EVERY CASE of the dialect-agnostic suite, star-imported below.

    DATABASE_URL=postgresql://localhost:5432/pivota_lane_intake_test \\
        .venv/bin/python -m pytest tests/test_identity_lane_memberships_postgres.py

THIS MODULE MUST NOT IMPORT `main` (the gate runs every `*_postgres.py` in one process).
"""

from __future__ import annotations

import os
import re
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://")

pytestmark = pytest.mark.skipif(
    not _IS_PG,
    reason="needs a Postgres DATABASE_URL: this is the production-dialect gate; see the module docstring",
)

if _IS_PG:
    from tests.test_identity_lane_memberships import *  # noqa: F401,F403,E402
    # Underscore names a star-import skips. `_lane_db` is the fixture the shared cases resolve by name in
    # THIS module's namespace.
    from tests.test_identity_lane_memberships import (  # noqa: E402,F401
        DECLARED_COLUMNS,
        FP_A,
        TABLE,
        _DOWN,
        _MIGRATION,
        _lane_db,
        pair,
    )

_BIND = re.compile(r":([a-zA-Z_][a-zA-Z0-9_]*)")


def _statements():
    from db import identity_lane_memberships as store

    return {name: value for name, value in vars(store).items() if name.endswith("_SQL") and isinstance(value, str)}


async def test_every_statement_prepares(_lane_db):
    import asyncpg

    statements = _statements()
    assert set(statements) == {"_SELECT_STATUS_SQL", "_UPSERT_SQL", "_REVERT_SQL", "_SELECT_POINTERS_SQL"}
    conn = await asyncpg.connect(DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://"))
    failures = []
    try:
        for name, sql in sorted(statements.items()):
            order: list = []

            def positional(match):
                if match.group(1) not in order:
                    order.append(match.group(1))
                return f"${order.index(match.group(1)) + 1}"

            try:
                await conn.prepare(_BIND.sub(positional, sql))
            except Exception as exc:  # noqa: BLE001
                failures.append(f"{name}: {type(exc).__name__}: {exc}")
    finally:
        await conn.close()
    assert not failures, "\n".join(failures)


async def test_the_migration_builds_bounded_columns_only_and_applies_twice(_lane_db):
    from db.database import database
    from db.sql_migrations import split_statements

    for statement in split_statements(_MIGRATION.read_text("utf-8")):
        await database.execute(statement)  # a second apply is a no-op, not an error
    rows = await database.fetch_all(
        "SELECT column_name, data_type, character_maximum_length, is_nullable FROM information_schema.columns "
        "WHERE table_name = :t ORDER BY ordinal_position", {"t": TABLE})
    assert [r["column_name"] for r in rows] == DECLARED_COLUMNS
    types = {r["column_name"]: r["data_type"] for r in rows}
    assert "text" not in set(types.values()), types
    for r in rows:
        if r["data_type"] == "character varying":
            assert r["character_maximum_length"] is not None and r["character_maximum_length"] <= 255, dict(r)
    assert set(types.values()) == {"bigint", "character varying", "timestamp with time zone"}
    nullable = {r["column_name"] for r in rows if r["is_nullable"] == "YES"}
    assert nullable == {"reverted_at", "reverted_fingerprint", "reverted_judge_version"}
    fks = await database.fetch_val(
        "SELECT COUNT(*) FROM information_schema.table_constraints "
        "WHERE table_name = :t AND constraint_type = 'FOREIGN KEY'", {"t": TABLE})
    assert int(fks) == 0


_GOOD = {
    "anchor_kind": "product_key", "anchor_key": "ext:test:k", "seller_domain": "seller-a.invalid",
    "store_product_id": "1", "store_variant_id": "2", "market": "US", "source": "shopify_door",
    "stage": "request_judge", "verdict": "confirmed", "grain": "variant", "fields_agreed": "",
    "judge_version": "lj.v2", "matcher_model": "m", "sceptic_model": "s", "matcher_prompt_version": "p2",
    "sceptic_prompt_version": "p2", "input_fingerprint": "a" * 64, "status": "active",
}


@pytest.mark.parametrize("column,value,constraint", [
    ("source", "shopify_global_catalog", "ck_identity_lane_memberships_source"),
    ("status", "deleted", "ck_identity_lane_memberships_status"),
    ("verdict", "not_shown", "ck_identity_lane_memberships_verdict"),
    ("grain", "listing", "ck_identity_lane_memberships_grain"),
    ("stage", "stage_d", "ck_identity_lane_memberships_stage"),
    ("anchor_kind", "title", "ck_identity_lane_memberships_anchor_kind"),
    ("input_fingerprint", "a" * 10, "ck_identity_lane_memberships_fingerprint"),
])
async def test_the_checks_refuse_what_the_module_never_writes(_lane_db, column, value, constraint):
    from db.database import database

    row = {**_GOOD, column: value}
    cols = ", ".join(row)
    binds = ", ".join(f":{c}" for c in row)
    with pytest.raises(Exception) as caught:
        await database.execute(
            f"INSERT INTO {TABLE} ({cols}, created_at, last_judged_at) VALUES ({binds}, NOW(), NOW())", row)
    assert constraint in str(caught.value)


async def test_the_timestamps_are_the_servers_clock(_lane_db):
    from db import identity_lane_memberships as store
    from db.database import database

    await store.record_pair(pair())
    drift = await database.fetch_val(
        f"SELECT ABS(EXTRACT(EPOCH FROM (CURRENT_TIMESTAMP - last_judged_at))) FROM {TABLE}")
    assert float(drift) < 60


async def test_the_down_migration_drops_the_table_and_the_up_builds_it_again(_lane_db):
    from db import identity_lane_memberships as store
    from db.database import database
    from db.sql_migrations import split_statements

    await store.record_pair(pair())
    for statement in split_statements(_DOWN.read_text("utf-8")):
        await database.execute(statement)
    assert await database.fetch_val("SELECT to_regclass(:t) IS NULL", {"t": TABLE}) is True
    assert await store.record_pair(pair()) == store.STORE_ERROR
    for statement in split_statements(_MIGRATION.read_text("utf-8")):
        await database.execute(statement)
    assert await store.record_pair(pair()) == store.INSERTED
