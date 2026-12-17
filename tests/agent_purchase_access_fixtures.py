"""Migration 333 (agent_purchase_access, its checks, its append-only events and the append-only partner-terms
acceptances) for tests on either engine."""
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
    """333 as its one-off applies it on Postgres; SQLite takes its CREATE TABLEs in SQLite's spelling."""
    statements = one_part(path)
    if IS_POSTGRES:
        async with database.transaction():
            for statement in statements:
                await database.execute(statement)
        return
    for create in [s for s in statements if "CREATE TABLE" in s]:
        # SQLite: an INTEGER PRIMARY KEY numbers itself, as the identity column does on Postgres.
        await database.execute(create.replace("public.", "").replace("pg_catalog.now()", "CURRENT_TIMESTAMP")
                               .replace("::text", "").replace("BIGINT GENERATED ALWAYS AS IDENTITY", "INTEGER")
                               .replace("pg_catalog.length(", "length(").replace("pg_catalog.ltrim(", "ltrim("))


async def reset_333():
    """The four tables present and empty. The append-only tables refuse DELETE, so they are rebuilt."""
    await drop_333()
    await apply_333()


async def drop_333():
    await database.execute("DROP TABLE IF EXISTS agent_terms_acceptances")
    await database.execute("DROP TABLE IF EXISTS agent_purchase_access_events")
    await database.execute("DROP TABLE IF EXISTS agent_purchase_access_checks")
    await database.execute("DROP TABLE IF EXISTS agent_purchase_access")
    if IS_POSTGRES:
        await database.execute("DROP FUNCTION IF EXISTS public.agent_purchase_access_append_only()")


async def owner_tables() -> None:
    """auth_identities and auth_memberships through their own table definitions: rebuilt on SQLite, created only if
    missing on a throwaway Postgres (never dropped there)."""
    from sqlalchemy import create_engine

    import db.auth_identity as identity
    from db.database import sync_url

    engine = create_engine(sync_url)
    try:
        for table in (identity.auth_identities, identity.auth_memberships):
            if not IS_POSTGRES:
                table.drop(engine, checkfirst=True)
            table.create(engine, checkfirst=True)
    finally:
        engine.dispose()


async def make_owner(agent_id: str, email: str, *, status: str = "active") -> str:
    """A portal owner of ``agent_id`` through the real writer (db.auth_identity.upsert_membership); its identity_id."""
    import db.auth_identity as identity

    membership = await identity.upsert_membership(email=email, membership_type="agent", role="owner",
                                                  entity_id=agent_id, status=status)
    return str(membership["identity_id"])
