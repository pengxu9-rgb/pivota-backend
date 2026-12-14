"""agents and api_keys as the sandbox database really has them, for the sandbox one-off writers' Postgres
tests (register_gateway_service_agent, register_partner_agent).

The sandbox schema is prod's, and prod's agents table is the app's model (db/agents.py) PLUS what the
migrations added on top: migration 018's agents_agent_type_check (only 'basic' or 'premium') and its
DEFAULT 'basic'. A table built from the model alone has no CHECK, so a writer inserting any other
agent_type passes there and fails on the real database. So: the model's CREATE TABLE, then 018 run
from its own file, in a schema of its own (the shared test database's public.agents is the model's,
and sibling test files insert agent types 018 refuses).

api_keys: the DDL routes/agent_keys.py ensures (the same columns, NOT NULLs and UNIQUE(key_hash)).
"""

from __future__ import annotations

from pathlib import Path

MIGRATION_018 = Path(__file__).resolve().parents[1] / "db" / "migrations" / "018_agent_tier_constraints.sql"

API_KEYS_DDL = """
    CREATE TABLE %s.api_keys (
        id SERIAL PRIMARY KEY,
        agent_id VARCHAR(255) NOT NULL,
        name VARCHAR(255) NOT NULL,
        key_hash VARCHAR(255) NOT NULL,
        key_prefix VARCHAR(20) NOT NULL,
        status VARCHAR(50) DEFAULT 'active',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        last_used TIMESTAMP,
        usage_count INTEGER DEFAULT 0,
        UNIQUE(key_hash)
    )
"""


def _q(ident: str) -> str:
    return '"%s"' % ident.replace('"', '""')


async def build(conn, schema: str) -> None:
    """(Re)create ``schema`` holding prod-shaped agents and api_keys. asyncpg connection."""
    from sqlalchemy import MetaData
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.schema import CreateIndex, CreateTable

    import db.agents as agents_db

    table = agents_db.agents.to_metadata(MetaData(), schema=schema)
    await conn.execute("DROP SCHEMA IF EXISTS %s CASCADE" % _q(schema))
    await conn.execute("CREATE SCHEMA %s" % _q(schema))
    await conn.execute(str(CreateTable(table).compile(dialect=postgresql.dialect())))
    for index in table.indexes:
        await conn.execute(str(CreateIndex(index).compile(dialect=postgresql.dialect())))
    await conn.execute(API_KEYS_DDL % _q(schema))
    # 018 names the table unqualified: run it with this schema first on the path, in one transaction.
    async with conn.transaction():
        await conn.execute("SET LOCAL search_path TO %s, pg_catalog" % _q(schema))
        await conn.execute(MIGRATION_018.read_text())


async def drop(conn, schema: str) -> None:
    await conn.execute("DROP SCHEMA IF EXISTS %s CASCADE" % _q(schema))


async def agent_type_check(conn, schema: str) -> str:
    """The CHECK's definition as the database holds it ('' when absent)."""
    return await conn.fetchval(
        "SELECT pg_catalog.pg_get_constraintdef(c.oid) FROM pg_catalog.pg_constraint c "
        "JOIN pg_catalog.pg_class t ON t.oid = c.conrelid JOIN pg_catalog.pg_namespace n ON n.oid = t.relnamespace "
        "WHERE n.nspname = $1 AND t.relname = 'agents' AND c.conname = 'agents_agent_type_check'", schema) or ""
