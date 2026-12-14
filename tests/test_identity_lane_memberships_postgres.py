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
  * RACES: a not_shown racing a first confirm, on two connections, ends reverted or is labelled as what
    happened; a revert is never lost silently.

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
        ANCHOR,
        CAUSE_COLUMNS,
        DECLARED_COLUMNS,
        JUDGE_ORDER_COLUMNS,
        FP_A,
        FP_B,
        TABLE,
        _DOWN,
        _MIGRATION,
        _directory_db,
        _lane_db,
        _row,
        disagreed,
        pair,
        veto,
    )

_BIND = re.compile(r":([a-zA-Z_][a-zA-Z0-9_]*)")


def _statements():
    from db import identity_lane_memberships as store

    return {name: value for name, value in vars(store).items() if name.endswith("_SQL") and isinstance(value, str)}


async def test_every_statement_prepares(_lane_db):
    import asyncpg

    statements = _statements()
    assert set(statements) == {"_SELECT_STATUS_SQL", "_UPSERT_SQL", "_VETO_SQL", "_REVERT_SQL",
                               "_SELECT_POINTERS_SQL", "_SELECT_BLOCKED_SQL", "_DIRECTORY_SQL"}
    conn = await asyncpg.connect(DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://"))
    failures = []
    try:
        for name, sql in sorted(statements.items()):
            # The directory read plans against two tables other migrations own; prepared when they exist
            # here (tests/test_repo_sql_prepare_postgres.py plans it against the full schema).
            if name == "_DIRECTORY_SQL" and not await conn.fetchval(
                    "SELECT to_regclass('tierb_cart_link_eligibility') IS NOT NULL "
                    "AND to_regclass('merchant_purchasability') IS NOT NULL"):
                continue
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
    assert set(types.values()) == {"bigint", "integer", "character varying", "timestamp with time zone"}
    nullable = {r["column_name"] for r in rows if r["is_nullable"] == "YES"}
    assert nullable == {"verdict", "grain", "previous_verdict", "previous_judged_at", "reverted_at", *CAUSE_COLUMNS,
                        *JUDGE_ORDER_COLUMNS}
    fks = await database.fetch_val(
        "SELECT COUNT(*) FROM information_schema.table_constraints "
        "WHERE table_name = :t AND constraint_type = 'FOREIGN KEY'", {"t": TABLE})
    assert int(fks) == 0


_GOOD = {
    "anchor_kind": "product_key", "anchor_key": "ext:test:k", "seller_domain": "seller-a.invalid",
    "store_product_id": "1", "store_variant_id": "2", "market": "US", "source": "shopify_door",
    "found_by": "door_search", "stage": "request_judge", "verdict": "confirmed", "grain": "variant",
    "fields_agreed": "", "judge_version": "lj.v2", "matcher_model": "m", "sceptic_model": "s",
    "matcher_prompt_version": "p2", "sceptic_prompt_version": "p2", "input_fingerprint": "a" * 64,
    "status": "active", "first_verdict": "confirmed",
}
_CAUSE = {"reverted_reason": "veto", "reverted_fingerprint": "b" * 64, "reverted_judge_version": "lj.v2",
          "reverted_matcher_model": "m", "reverted_sceptic_model": "s", "reverted_matcher_prompt_version": "p2",
          "reverted_sceptic_prompt_version": "p2"}


@pytest.mark.parametrize("over,constraint", [
    ({"source": "shopify_global_catalog"}, "ck_identity_lane_memberships_source"),
    ({"found_by": "crawl"}, "ck_identity_lane_memberships_found_by"),
    ({"status": "deleted"}, "ck_identity_lane_memberships_status"),
    ({"verdict": "not_shown"}, "ck_identity_lane_memberships_verdict"),
    ({"grain": "listing"}, "ck_identity_lane_memberships_grain"),
    ({"stage": "stage_d"}, "ck_identity_lane_memberships_stage"),
    ({"anchor_kind": "title"}, "ck_identity_lane_memberships_anchor_kind"),
    ({"input_fingerprint": "a" * 10}, "ck_identity_lane_memberships_fingerprint"),
    ({"first_verdict": "maybe"}, "ck_identity_lane_memberships_first_verdict"),
    ({"previous_verdict": "maybe"}, "ck_identity_lane_memberships_previous_verdict"),
    ({"status": "reverted", **_CAUSE, "reverted_reason": "not_run"}, "ck_identity_lane_memberships_reverted_reason"),
    # A NULL verdict is a row born reverted, and nothing else.
    ({"verdict": None}, "ck_identity_lane_memberships_born_reverted"),
    ({"verdict": None, "grain": None, "status": "reverted", **_CAUSE}, "ck_identity_lane_memberships_born_reverted"),
    ({"verdict": None, "grain": None, "status": "reverted", "first_verdict": "not_shown", "judgements": 2, **_CAUSE},
     "ck_identity_lane_memberships_born_reverted"),
    # A reverted row carries its whole cause.
    ({"status": "reverted"}, "ck_identity_lane_memberships_cause"),
    ({"status": "reverted", **_CAUSE, "reverted_sceptic_prompt_version": None}, "ck_identity_lane_memberships_cause"),
])
async def test_the_checks_refuse_what_the_module_never_writes(_lane_db, over, constraint):
    from db.database import database

    row = {**_GOOD, **over}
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


async def test_a_born_reverted_row_passes_the_checks(_lane_db):
    from db.database import database

    row = {**_GOOD, "verdict": None, "grain": None, "status": "reverted", "first_verdict": "not_shown",
           "judgements": 1, **_CAUSE}
    cols = ", ".join(row)
    binds = ", ".join(f":{c}" for c in row)
    await database.execute(
        f"INSERT INTO {TABLE} ({cols}, created_at, last_judged_at) VALUES ({binds}, NOW(), NOW())", row)


# ── races, on two connections ────────────────────────────────────────────────────────────────


async def _race(first, second):
    import asyncio

    from db import identity_lane_memberships as store

    return await asyncio.gather(store.record_pair(first), store.record_pair(second))


async def test_a_veto_racing_a_first_confirm_always_ends_reverted(_lane_db):
    from db import identity_lane_memberships as store

    for i in range(25):
        key = {"seller_domain": f"seller-{i}.invalid"}
        confirm, vetoed = (pair(**key), veto(**key)) if i % 2 else (veto(**key), pair(**key))
        outcomes = await _race(confirm, vetoed)
        got = dict(zip(("confirm", "veto") if i % 2 else ("veto", "confirm"), outcomes))
        row = await _row(pair(**key))
        assert row["status"] == "reverted", (i, got)
        # Either order, labelled as it happened.
        assert (got["confirm"], got["veto"]) in {(store.INSERTED, store.REVERTED_OUTCOME),
                                                 (store.BLOCKED_REVERTED, store.INSERTED_REVERTED)}, (i, got)


async def test_a_disagreement_racing_a_first_confirm_is_never_lost_silently(_lane_db):
    from db import identity_lane_memberships as store

    for i in range(25):
        key = {"seller_domain": f"seller-{i}.invalid"}
        confirm_out, revert_out = await _race(pair(**key), disagreed(input_fingerprint=FP_B, **key))
        status = (await _row(pair(**key)))["status"]
        assert confirm_out == store.INSERTED, (i, confirm_out)
        # Reverted, or it truly found no row and said so (the confirm came after it).
        assert (revert_out, status) in {(store.REVERTED_OUTCOME, "reverted"),
                                        (store.NOT_SHOWN_NO_ROW, "active")}, (i, revert_out, status)


async def test_a_veto_racing_a_reactivating_confirm_is_labelled_as_it_happened(_lane_db):
    from db import identity_lane_memberships as store

    for i in range(15):
        key = {"seller_domain": f"seller-{i}.invalid"}
        await store.record_pair(pair(**key))
        await store.record_pair(disagreed(input_fingerprint=FP_B, **key))
        back = pair(input_fingerprint="c" * 64, judge_version="lj.v3", **key)
        again = veto(input_fingerprint="d" * 64, **key)
        back_out, veto_out = await _race(back, again)
        status = (await _row(pair(**key)))["status"]
        assert back_out == store.REACTIVATED, (i, back_out)
        assert (veto_out, status) in {(store.REVERTED_OUTCOME, "reverted"),
                                      (store.ALREADY_REVERTED, "active")}, (i, veto_out, status)


async def test_the_directory_read_prepares_once_its_tables_exist(_directory_db):
    import asyncpg

    from db import identity_lane_memberships as store

    order: list = []

    def positional(match):
        if match.group(1) not in order:
            order.append(match.group(1))
        return f"${order.index(match.group(1)) + 1}"

    conn = await asyncpg.connect(DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        await conn.prepare(_BIND.sub(positional, store._DIRECTORY_SQL))
    finally:
        await conn.close()
