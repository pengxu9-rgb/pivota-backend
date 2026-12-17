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


async def agents_table() -> None:
    """`agents` from its own model (db/agents.py) when it is missing. Never a cut-down copy: every file in a run
    shares the SQLite database, and a later file's `CREATE TABLE IF NOT EXISTS agents` keeps whatever shape is left
    here (the 12-17 folder scan: 58 failures in test_agent_internal_commerce_purchases.py, no `agent_type`)."""
    from sqlalchemy.dialects import postgresql, sqlite
    from sqlalchemy.schema import CreateIndex, CreateTable

    import db.agents as agents_db

    dialect = postgresql.dialect() if IS_POSTGRES else sqlite.dialect()
    await database.execute(str(CreateTable(agents_db.agents, if_not_exists=True).compile(dialect=dialect)))
    # `unique=True, index=True` columns (agent_id, api_key) are unique INDEXES, not table constraints.
    for index in sorted(agents_db.agents.indexes, key=lambda i: i.name):
        await database.execute(str(CreateIndex(index, if_not_exists=True).compile(dialect=dialect)))


async def put_agent(agent_id: str, name: str | None = None, *, owner_email: str | None = None, active: bool = True,
                    key_hash: str | None = "0" * 64) -> None:
    """One `agents` row with the model's required columns; a row already there is kept. `key_hash=None`: an agent
    with no API key at all (both key columns empty: the model's NOT NULL, and `api_key` is unique)."""
    await database.execute(
        "INSERT INTO agents (agent_id, agent_name, agent_type, api_key, api_key_hash, owner_email, is_active) "
        "VALUES (:a, :n, 'custom', :k, :h, :e, :act) ON CONFLICT (agent_id) DO NOTHING",
        {"a": agent_id, "n": name or agent_id, "k": f"redacted:{agent_id}" if key_hash else "", "h": key_hash or "",
         "e": owner_email, "act": active})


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
