"""Migration 331 (agenpaz_store_verdicts) and the shared store budget's rows, for tests on either engine."""
from pathlib import Path

from db.database import IS_POSTGRES, database

VERDICTS = Path(__file__).parents[1] / "db/migrations/331_agenpaz_store_verdicts.sql.disabled"
VERDICTS_DOWN = Path(__file__).parents[1] / "db/migrations/down/331_agenpaz_store_verdicts_down.sql"


def one_part(path):
    from db.sql_migrations import split_parts

    [(_name, mode, statements)] = split_parts(path.read_text())
    assert mode == "transaction"
    return statements


async def apply_331(path=VERDICTS):
    """331 as its one-off applies it on Postgres; SQLite takes its CREATE TABLE in SQLite's spelling."""
    statements = one_part(path)
    if IS_POSTGRES:
        async with database.transaction():
            for statement in statements:
                await database.execute(statement)
    else:
        [create] = [s for s in statements if "CREATE TABLE" in s]
        await database.execute(create.replace("public.", "").replace("pg_catalog.now()", "CURRENT_TIMESTAMP")
                               .replace("pg_catalog.length", "length").replace("::text", ""))


async def reset_store_checks():
    """An empty shared store budget for every host and agent, and no store verdicts."""
    from db import crawl_egress_pacer

    await crawl_egress_pacer.ensure_table()
    await database.execute("DELETE FROM crawl_egress_pacer WHERE bucket LIKE 'store_check:%'")
    await apply_331()
    await database.execute("DELETE FROM agenpaz_store_verdicts")


async def verdict_rows():
    # By name: a Postgres record iterates its keys, not its values.
    columns = ("store_host", "market_country", "verdict", "source", "reason")
    return [tuple(r[c] for c in columns) for r in await database.fetch_all(
        "SELECT store_host, market_country, verdict, source, reason FROM agenpaz_store_verdicts"
        " WHERE product_ref = '' ORDER BY store_host")]


async def product_rows():
    """The product-level signals (one per item): (store_host, market_country, reason)."""
    return [(r["store_host"], r["market_country"], r["reason"]) for r in await database.fetch_all(
        "SELECT store_host, market_country, reason FROM agenpaz_store_verdicts WHERE product_ref <> ''"
        " ORDER BY store_host, product_ref")]
