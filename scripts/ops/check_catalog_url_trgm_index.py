#!/usr/bin/env python3
"""READ-ONLY: is migration 306's index built AND valid? Run it after the 306 one-off, and before
OFFERS_RESOLVE_PARTNER_INPUT goes on.

    DATABASE_URL=... python scripts/ops/check_catalog_url_trgm_index.py

WHY. 306 builds idx_catalog_products_canonical_url_trgm with CREATE INDEX CONCURRENTLY. A concurrent
build that fails (a cancelled statement, a deadlock, a lost connection) does not roll back: it leaves
the index in pg_index with indisvalid = false, which the planner never uses. A rerun of 306 then SKIPS
it (IF NOT EXISTS checks the name only) and the runner records 306 as applied. So "306 ran" proves
nothing; this check is the proof. If it is not valid: DROP INDEX CONCURRENTLY
idx_catalog_products_canonical_url_trgm, run 306 again, and run this again.

It sends one SELECT, in a READ ONLY transaction with a 5 s statement_timeout, and writes nothing.
Exit 0 and `OK` when the index exists, is valid and ready; exit 1 and `NOT_VALID` otherwise. Then an
`INDEX_JSON {...}` line.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from typing import Any, Dict

INDEX_NAME = "idx_catalog_products_canonical_url_trgm"

# `to_regclass` resolves the name on the connection's search_path (NULL when there is no such index),
# so the row is always returned: present = false is a missing index, not an error.
CHECK_SQL = """
    SELECT to_regclass($1) IS NOT NULL AS present,
           coalesce(bool_and(i.indisvalid), false) AS valid,
           coalesce(bool_and(i.indisready), false) AS ready
      FROM (SELECT 1) one
      LEFT JOIN pg_index i ON i.indexrelid = to_regclass($1)
"""


async def collect(conn: Any, index_name: str = INDEX_NAME) -> Dict[str, Any]:
    """{index, present, valid, ready, ok} for `index_name`, read in one READ ONLY transaction."""
    async with conn.transaction(readonly=True):
        await conn.execute("SET LOCAL statement_timeout = '5s'")
        row = await conn.fetchrow(CHECK_SQL, index_name)
    out = {"index": index_name, "present": bool(row["present"]), "valid": bool(row["valid"]), "ready": bool(row["ready"])}
    out["ok"] = out["present"] and out["valid"] and out["ready"]
    return out


async def _main() -> int:
    import asyncpg

    dsn = os.environ["DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://")
    conn = await asyncpg.connect(dsn, server_settings={"application_name": "check_catalog_url_trgm_index"})
    try:
        result = await collect(conn)
    finally:
        await conn.close()
    print("OK" if result["ok"] else "NOT_VALID")
    print("INDEX_JSON " + json.dumps(result, separators=(",", ":")))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(_main()))
