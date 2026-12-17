"""Migration 333 (agent_purchase_access + its checks) for tests on either engine."""
from __future__ import annotations

from pathlib import Path

from db.database import IS_POSTGRES, database

ACCESS = Path(__file__).parents[1] / "db/migrations/333_agent_purchase_access.sql.disabled"
ACCESS_DOWN = Path(__file__).parents[1] / "db/migrations/down/333_agent_purchase_access_down.sql"


def one_part(path):
    from db.sql_migrations import split_parts

    [(_name, mode, statements)] = split_parts(path.read_text())
    assert mode == "transaction"
    return statements


async def apply_333(path=ACCESS):
    """333 as its one-off applies it on Postgres; SQLite takes its two CREATE TABLEs in SQLite's spelling."""
    statements = one_part(path)
    if IS_POSTGRES:
        async with database.transaction():
            for statement in statements:
                await database.execute(statement)
        return
    for create in [s for s in statements if "CREATE TABLE" in s]:
        await database.execute(create.replace("public.", "").replace("pg_catalog.now()", "CURRENT_TIMESTAMP")
                               .replace("::text", ""))


async def reset_333():
    """Both tables present and empty."""
    await apply_333()
    await database.execute("DELETE FROM agent_purchase_access_checks")
    await database.execute("DELETE FROM agent_purchase_access")


async def drop_333():
    await database.execute("DROP TABLE IF EXISTS agent_purchase_access_checks")
    await database.execute("DROP TABLE IF EXISTS agent_purchase_access")
