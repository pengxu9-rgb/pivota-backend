"""Migration 343 (store_support_contacts) for tests on either engine."""
from pathlib import Path
from typing import Any, Dict, Optional

from db.database import IS_POSTGRES, database
from tests.store_check_fixtures import one_part

ROOT = Path(__file__).resolve().parent.parent
UP = ROOT / "db/migrations/343_store_support_contacts.sql.disabled"
DOWN = ROOT / "db/migrations/down/343_store_support_contacts_down.sql"
DROP = "DROP TABLE IF EXISTS store_support_contacts"
COLUMNS = ("store_host", "email", "email_domain", "email_role", "email_page", "page_url", "checked_at", "tried_at",
           "outcome", "withheld_at")


async def apply_343() -> None:
    """343 as its one-off applies it on Postgres; SQLite takes its CREATE TABLE in SQLite's spelling."""
    statements = one_part(UP)
    if IS_POSTGRES:
        async with database.transaction():
            for statement in statements:
                await database.execute(statement)
    else:
        [create] = [s for s in statements if "CREATE TABLE" in s]
        await database.execute(create.replace("public.", "").replace("::text", ""))


async def row(host: str) -> Optional[Dict[str, Any]]:
    found = await database.fetch_one(f"SELECT {', '.join(COLUMNS)} FROM store_support_contacts WHERE store_host = :h", {"h": host})
    return None if found is None else {c: found[c] for c in COLUMNS}


async def age(host: str, days: float, *columns: str) -> None:
    """As if the named times were `days` earlier than they are."""
    for column in columns:
        value = (f"{column} - make_interval(secs => {days * 86400})" if IS_POSTGRES
                 else f"datetime({column}, '-{int(days * 86400)} seconds')")
        await database.execute(f"UPDATE store_support_contacts SET {column} = {value} WHERE store_host = :h", {"h": host})


async def check_lately(job: Any) -> None:
    """Which purchases `--after-orders` counts, on temporary tables with the columns it reads. They hide the real ones on
    this connection only, and go with the transaction."""
    rails = ("a2a_rail_purchases", "reap_agentic_purchases")
    kind, ago = (("TIMESTAMPTZ", "now() - make_interval(secs => {})") if IS_POSTGRES
                 else ("TIMESTAMP", "datetime('now', '-{} seconds')"))
    day = 86400
    async with database.transaction(force_rollback=True):
        for rail in rails:
            await database.execute(f"CREATE TEMP TABLE {rail} (merchant_domain TEXT, state TEXT, terminal_at {kind})")
        for rail, store, state, ended in (
                (0, "now.example", "completed", 5), (0, "now.example", "completed", 60), (1, "now.example", "completed", 5),
                (1, "sixdays.example", "completed", 6.9 * day), (0, "eightdays.example", "completed", 7.1 * day),
                (0, "failed.example", "failed", 5), (1, "open.example", "processing", None), (0, None, "completed", 5)):
            when = "NULL" if ended is None else ago.format(int(ended))
            await database.execute(f"INSERT INTO {rails[rail]} VALUES (:d, :s, {when})", {"d": store, "s": state})
        assert sorted(await job._ordered_at(True)) == ["now.example", "sixdays.example"]
        assert sorted(await job._ordered_at()) == ["eightdays.example", "now.example", "sixdays.example"]
