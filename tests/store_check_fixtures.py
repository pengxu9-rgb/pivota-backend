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


EVIDENCE = Path(__file__).parents[1] / "db/migrations/318_a2a_shopify_link_evidence.sql.disabled"


async def add_evidence(purchase_id, host, handle, variant, *, key="fixture_key", seller="merch_fixture"):
    """A purchase's live evidence row (migration 318), as shopify_link_evidence.save writes it: the page and variant
    the worker names an item signal by (db/agenpaz_store_verdicts.item_ref)."""
    exists = await database.fetch_val(
        "SELECT to_regclass('public.a2a_shopify_link_evidence') IS NOT NULL" if IS_POSTGRES
        else "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='a2a_shopify_link_evidence'")
    if not exists:
        statements = one_part(EVIDENCE)
        if IS_POSTGRES:
            async with database.transaction():
                for statement in statements:
                    await database.execute(statement)
        else:
            [create] = [s for s in statements if "CREATE TABLE" in s]
            await database.execute(create.replace("public.", ""))
    await database.execute("DELETE FROM a2a_shopify_link_evidence WHERE purchase_id=:p", {"p": purchase_id})
    await database.execute(
        """INSERT INTO a2a_shopify_link_evidence
              (purchase_id, product_key, store_id, merchant_id, merchant_domain, shop_domain, click_id, product_id,
               handle, variant_id, quantity, unit_minor, available, vendor, observed_at)
           VALUES (:p, :key, 'store_fixture', :seller, :host, :host, :click, :variant, :handle, :variant, 1,
                   1450, 1, 'Brand', :observed)""",
        {"p": purchase_id, "key": key, "seller": seller, "host": host, "handle": handle, "variant": variant,
         "click": "clk_" + "".join(c for c in str(purchase_id) if c.isalnum())[-40:], "observed": 1700000000})


OUTCOMES = Path(__file__).parents[1] / "db/migrations/332_agenpaz_order_outcomes.sql.disabled"
OUTCOMES_DOWN = Path(__file__).parents[1] / "db/migrations/down/332_agenpaz_order_outcomes_down.sql"


async def apply_332(path=OUTCOMES):
    """332 as its one-off applies it on Postgres, part by part in each part's mode (part 2 is CONCURRENTLY, outside
    any transaction); SQLite takes the table and both indexes in SQLite's spelling (no CONCURRENTLY there)."""
    from db.sql_migrations import split_parts

    parts = split_parts(path.read_text())
    if IS_POSTGRES:
        for _name, mode, statements in parts:
            if mode == "transaction":
                async with database.transaction():
                    for statement in statements:
                        await database.execute(statement)
            else:
                for statement in statements:
                    await database.execute(statement)
                # As the parted runner ends an autocommit part: the part's own plain SETs end with it.
                await database.execute("RESET lock_timeout")
                await database.execute("RESET statement_timeout")
        return
    for _name, _mode, statements in parts:
        for statement in statements:
            if statement.lstrip().startswith(("CREATE TABLE", "CREATE INDEX")):
                await database.execute(statement.replace("public.", "").replace("pg_catalog.now()", "CURRENT_TIMESTAMP")
                                       .replace("::text", "").replace(" CONCURRENTLY", ""))
