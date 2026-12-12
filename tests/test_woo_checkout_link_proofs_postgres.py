"""The WooCommerce checkout-link proof table (migration 315) on the PRODUCTION dialect.

    DATABASE_URL=postgresql://<user>@localhost:5432/pivota_<name>_dialect_check \\
        .venv/bin/python -m pytest tests/test_woo_checkout_link_proofs_postgres.py

WHAT ONLY POSTGRES CAN SHOW:
  * CATALOG PARITY. Production deploys skip db/migrations/, so `ensure_table()` IS the production
    schema once a caller exists. The two builds are compared through the catalog (columns, CHECK
    and key definitions, indexes), not by reading SQL. The schema-guard coverage gate inspects
    `ADD COLUMN` only and cannot see a missing CREATE TABLE self-heal; this file is that check.
  * The TIMESTAMPTZ / BIGINT / BOOLEAN columns and the CHECKs, as Postgres enforces them.

Every dialect-agnostic case of tests/test_woo_checkout_link_proofs.py is imported below, so the
dialect gate (which collects only `*_postgres.py`) runs them on Postgres too.

THIS MODULE MUST NOT IMPORT `main` (see tests/test_merchant_purchasability_postgres.py for why). It
drops and recreates ONLY its own table, which nothing else in the gate creates.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://")
_DBNAME = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]
# This module DROPS its table: a throwaway database only. The CI database is pivota_dialect_check.
_THROWAWAY = any(marker in _DBNAME for marker in ("dialect_check", "_test", "test_"))

pytestmark = pytest.mark.skipif(
    not (_IS_PG and _THROWAWAY),
    reason=(
        "needs a Postgres DATABASE_URL naming a THROWAWAY database (…dialect_check…, …_test, "
        "test_…) — this is the production-dialect gate; see the module docstring"
    ),
)

if _IS_PG and _THROWAWAY:
    from tests.test_woo_checkout_link_proofs import *  # noqa: F401,F403,E402
    # A star-import skips underscore names; the fixture is resolved by NAME in this module.
    from tests.test_woo_checkout_link_proofs import proof_db  # noqa: F401,E402

_MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "db" / "migrations"
_MIGRATION = _MIGRATIONS_DIR / "315_woo_checkout_link_proofs.sql"
_DOWN = _MIGRATIONS_DIR / "down" / "315_woo_checkout_link_proofs_down.sql"
_TABLE = "woo_checkout_link_proofs"


async def _connected():
    from db.database import database

    if not database.is_connected:
        await database.connect()
    return database


async def _apply_text(sql: str) -> None:
    from db.sql_migrations import split_statements

    database = await _connected()
    for statement in split_statements(sql):
        await database.execute(statement)


async def _fingerprint():
    database = await _connected()
    columns = await database.fetch_all(
        """
        SELECT column_name, data_type, is_nullable, column_default, ordinal_position
          FROM information_schema.columns
         WHERE table_schema = current_schema() AND table_name = :t
         ORDER BY ordinal_position
        """,
        {"t": _TABLE},
    )
    constraints = await database.fetch_all(
        """
        SELECT c.conname AS name, CAST(c.contype AS text) AS kind, pg_get_constraintdef(c.oid) AS def
          FROM pg_constraint c
          JOIN pg_class t ON t.oid = c.conrelid
          JOIN pg_namespace n ON n.oid = t.relnamespace
         WHERE n.nspname = current_schema() AND t.relname = :t
        """,
        {"t": _TABLE},
    )
    indexes = await database.fetch_all(
        "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = current_schema() AND tablename = :t",
        {"t": _TABLE},
    )

    def norm(text):
        return " ".join((text or "").split())

    return (
        [tuple(dict(r).values()) for r in columns],
        # Unnamed CHECKs get numbered names that may differ between builds: compare by definition.
        sorted((r["kind"], norm(r["def"])) for r in constraints),
        sorted(r["name"] for r in constraints if r["name"].startswith("ck_")),
        {r["indexname"]: norm(r["indexdef"]) for r in indexes},
    )


@pytest.fixture
async def _clean():
    """Each test runs on its own event loop, so a connection this fixture opened is closed here."""
    import db.woo_checkout_link_proofs as proofs
    from db.database import database

    was_connected = database.is_connected
    await _connected()
    await database.execute(f"DROP TABLE IF EXISTS {_TABLE}")
    proofs._reset_for_tests()
    yield proofs
    await database.execute(f"DROP TABLE IF EXISTS {_TABLE}")
    proofs._reset_for_tests()
    if not was_connected and database.is_connected:
        await database.disconnect()


async def test_the_self_heal_builds_what_migration_315_builds(_clean):
    proofs = _clean
    await _apply_text(_MIGRATION.read_text(encoding="utf-8"))
    from_migration = await _fingerprint()
    columns, constraints, names, indexes = from_migration
    assert [c[0] for c in columns] == [
        "product_key", "sku_key", "shop_host", "woo_product_id", "product_type", "verdict", "price_minor",
        "currency", "card_available", "checked_at", "created_at", "updated_at",
    ]
    types = {c[0]: c[1] for c in columns}
    assert types["product_key"] == types["sku_key"] == "text"
    assert types["checked_at"] == "timestamp with time zone"
    assert types["price_minor"] == "bigint" and types["card_available"] == "boolean"
    assert ("p", "PRIMARY KEY (product_key, sku_key)") in constraints
    assert sum(1 for kind, _ in constraints if kind == "c") == 5, constraints
    assert names == ["ck_woo_checkout_link_proofs_eligible_has_evidence"]
    assert any("'^[A-Z]{3}$'" in d for kind, d in constraints if kind == "c"), constraints
    assert list(indexes) == [f"{_TABLE}_pkey"]

    await _apply_text(_DOWN.read_text(encoding="utf-8"))
    assert (await _fingerprint())[0] == [], "the down migration removes the table"

    assert await proofs.ensure_table()
    assert await _fingerprint() == from_migration

    # And the migration re-applies over a self-healed database without error or change.
    await _apply_text(_MIGRATION.read_text(encoding="utf-8"))
    assert await _fingerprint() == from_migration


async def test_the_parity_fingerprint_sees_a_missing_check(_clean):
    """THE CONTROL: a build without the currency CHECK must not compare equal."""
    migration = _MIGRATION.read_text(encoding="utf-8")
    await _apply_text(migration)
    full = await _fingerprint()
    database = await _connected()
    await database.execute(f"DROP TABLE IF EXISTS {_TABLE}")
    narrowed = migration.replace(
        "currency        TEXT CHECK (currency IS NULL OR currency ~ '^[A-Z]{3}$'),",
        "currency        TEXT,",
    )
    assert narrowed != migration, "the control's edit no longer matches the migration text"
    await _apply_text(narrowed)
    assert (await _fingerprint())[1] != full[1]


async def test_the_migration_and_its_down_apply_under_an_empty_search_path(_clean):
    """Every name is qualified: the file builds the same table with `search_path` empty (as pg_restore runs),
    a row goes in there, and the down removes it the same way."""
    from db.sql_migrations import split_statements

    proofs = _clean
    database = await _connected()
    async with database.transaction():
        await database.execute("SET LOCAL search_path = ''")
        for statement in split_statements(_MIGRATION.read_text(encoding="utf-8")):
            await database.execute(statement)
        await database.execute(
            "INSERT INTO public.woo_checkout_link_proofs (product_key, sku_key, shop_host, woo_product_id, "
            "product_type, verdict, price_minor, currency, card_available, checked_at) VALUES "
            "('pk', 's', 'shop.example', '4711', 'simple', 'ELIGIBLE', 2075, 'USD', TRUE, now())")
    assert await database.fetch_val("SELECT count(*) FROM public.woo_checkout_link_proofs") == 1
    built = await _fingerprint()
    await database.execute("DELETE FROM public.woo_checkout_link_proofs")
    async with database.transaction():
        await database.execute("SET LOCAL search_path = ''")
        for statement in split_statements(_DOWN.read_text(encoding="utf-8")):
            await database.execute(statement)
    assert (await _fingerprint())[0] == []
    assert await proofs.ensure_table()
    assert await _fingerprint() == built


async def test_every_check_prints_the_same_after_a_restore(_clean):
    """pg_restore re-adds each CHECK from its printed text. Re-adding it here the same way must print the same text,
    or a restored copy (the sandbox, a recovery) reads as another table to the exact-shape apply kit. A BETWEEN inside
    an AND did not: the reparse flattened the parentheses."""
    proofs = _clean
    database = await _connected()
    assert await proofs.ensure_table()
    q = ("SELECT conname, pg_get_constraintdef(oid) AS def FROM pg_constraint "
         "WHERE conrelid = to_regclass(:t) AND contype = 'c' ORDER BY conname")
    built = [(r["conname"], r["def"]) for r in await database.fetch_all(q, {"t": "public." + _TABLE})]
    assert len(built) == 5
    await database.execute("DROP TABLE IF EXISTS public.kit_redeparse")
    try:
        await database.execute(f"CREATE TABLE public.kit_redeparse (LIKE public.{_TABLE})")
        for name, definition in built:
            await database.execute(f"ALTER TABLE public.kit_redeparse ADD CONSTRAINT {name} {definition}")
        again = [(r["conname"], r["def"]) for r in await database.fetch_all(q, {"t": "public.kit_redeparse"})]
    finally:
        await database.execute("DROP TABLE IF EXISTS public.kit_redeparse")
    assert again == built
