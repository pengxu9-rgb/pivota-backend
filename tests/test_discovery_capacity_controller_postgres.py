"""Verify that the controller can prepare and read the entire snapshot in one call."""

import json
from collections import Counter
from pathlib import Path

import pytest

from test_external_seed_serving_currency_postgres import _IS_PG, _assert_throwaway_database, _url


@pytest.mark.skipif(not _IS_PG, reason="requires disposable PostgreSQL")
@pytest.mark.asyncio
async def test_controller_snapshot_is_one_read_only_text_column():
    import asyncpg

    _assert_throwaway_database()
    sql = (Path(__file__).resolve().parents[1] / "docs" / "discovery-capacity-controller.sql").read_text()
    conn = await asyncpg.connect(_url())
    try:
        async with conn.transaction(readonly=True):
            await conn.execute("SET LOCAL statement_timeout = '2s'")
            await conn.execute("SET LOCAL lock_timeout = '250ms'")
            statement = await conn.prepare(sql)
            assert [column.type.name for column in statement.get_attributes()] == ["text"]
            rows = await statement.fetch()
    finally:
        await conn.close()

    prefix = "DISCOVERY_CAPACITY "
    assert rows and all(row[0].startswith(prefix) for row in rows)
    records = [json.loads(row[0][len(prefix):]) for row in rows]
    snapshot = records[0]
    assert snapshot["kind"] == "snapshot"
    assert snapshot["read_only"] == "on"
    assert snapshot["statement_timeout"] == "2s"
    assert snapshot["lock_timeout"] == "250ms"
    assert snapshot["expected_relation_rows"] == 6
    kinds = Counter(record["kind"] for record in records)
    assert kinds["snapshot"] == 1
    assert kinds["relation"] == 6
    assert kinds["seed_index"] == snapshot["expected_seed_index_rows"]
    assert kinds["current_db_visible_clients_excluding_probe"] == snapshot["expected_client_group_rows"]
    assert len(rows) == 7 + snapshot["expected_seed_index_rows"] + snapshot["expected_client_group_rows"]
    assert all({"query", "definition", "indexdef"}.isdisjoint(record) for record in records)
