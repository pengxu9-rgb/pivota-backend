"""READ-ONLY prod count for CONTENT_KEY_DEPOSIT_GTIN_STRICT (ADR-032 M11 item 2, review finding F4).

The deposit gate (services.catalog_identity.resolve_deposit_content_key) gives the `gtin` basis to any
stored content_key once a barcode is present. With the flag on, it needs the key to be the barcode-folded
form make_content_key(brand, title, gtin); any other key falls through to the identity / reviewed /
unresolved rules, which is exactly the gate's answer with no barcode. This counts, over the rows the
audit deposit reads (catalog_products joined to agent_pdp_view.gtin13 by content_key, with
MAX(catalog_row_trust.identity_confidence), as services.audit_evidence_builder._resolve_content_keys
does), how many have the `gtin` basis today and what each would get with the flag on.

Writes nothing: one READ ONLY transaction, a statement timeout from DB_STATEMENT_TIMEOUT_SECONDS,
keyset batches of BATCH rows. Prints counts only: never a row, key, brand, title or barcode.
No at-sign anywhere in this file: run_oneoff_job.sh picks its --args delimiter from a fixed set.

Launch (controller, through the one-off gate, after it is merged and LIVE):
  ENV_VARS=PIVOTA_ENV=production,DB_STATEMENT_TIMEOUT_SECONDS=30,DB_COMMAND_TIMEOUT_SECONDS=600 \\
    COMMAND=python ARGS=scripts/ops/count_deposit_gtin_strict.py bash scripts/ops/run_oneoff_job.sh

Output: `GATE_OPEN` once every precondition holds (production env, the flag not set, a read-only
transaction, the tables present), then one `CENSUS {json}` line, then `CENSUS_DONE`. A failed
precondition prints `GATE_CLOSED <reason>` and exits 3 before a single counting query.
"""

import asyncio
import json
import os
import sys
from typing import Any, Dict, Iterable, Mapping

# `python scripts/ops/<this>.py` puts scripts/ops/ on sys.path; /app is the image's repo root.
try:
    _REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
except NameError:
    _REPO_ROOT = "/app"
sys.path.insert(0, _REPO_ROOT)

BATCH = 2000
STRICT_FLAG = "CONTENT_KEY_DEPOSIT_GTIN_STRICT"

BATCH_SQL = """
SELECT cp.product_key, cp.brand, cp.title, cp.content_key, v.gtin13,
       {conf} AS identity_confidence
FROM catalog_products cp
JOIN agent_pdp_view v ON v.content_key = cp.content_key
WHERE cp.content_key IS NOT NULL AND v.gtin13 IS NOT NULL AND cp.product_key > $1
ORDER BY cp.product_key
LIMIT $2
"""
CONF_FROM_TRUST = ("(SELECT MAX(t.identity_confidence) FROM catalog_row_trust t "
                   "WHERE t.product_key = cp.product_key)")


class GateClosed(Exception):
    pass


def new_tally() -> Dict[str, Any]:
    return {"rows_read": 0, "batches": 0, "not_gtin_basis_today": 0, "gtin_basis_today": 0,
            "stays_gtin": 0, "loses_gtin": {"identity_high_conf": 0, "reviewed": 0, "unresolved": 0},
            "loses_gtin_total": 0, "loses_gtin_still_depositable": 0}


def tally_rows(t: Dict[str, Any], rows: Iterable[Mapping[str, Any]]) -> Dict[str, Any]:
    """Add rows to the tally: the gate's basis today, and with the flag on. Pure."""
    from services.catalog_identity import DEPOSIT_BASIS_GTIN, make_content_key, resolve_deposit_content_key

    for r in rows:
        t["rows_read"] += 1
        conf = r.get("identity_confidence")
        conf = float(conf) if conf is not None else None
        args = dict(brand=r.get("brand"), title=r.get("title"), existing_content_key=r.get("content_key"),
                    identity_confidence=conf)
        today = resolve_deposit_content_key(gtin=r.get("gtin13"), **args)
        if today.basis != DEPOSIT_BASIS_GTIN:
            t["not_gtin_basis_today"] += 1
            continue
        t["gtin_basis_today"] += 1
        if today.content_key == make_content_key(r.get("brand"), r.get("title"), r.get("gtin13")):
            t["stays_gtin"] += 1
            continue
        strict = resolve_deposit_content_key(gtin=None, **args)  # the flag-on fall-through
        t["loses_gtin"][strict.basis] = t["loses_gtin"].get(strict.basis, 0) + 1
        t["loses_gtin_total"] += 1
        t["loses_gtin_still_depositable"] += int(strict.is_depositable)
    return t


async def run(conn, *, batch: int = BATCH) -> Dict[str, Any]:
    """The count on an open asyncpg connection, inside its own read-only transaction."""
    tr = conn.transaction(readonly=True)
    await tr.start()
    try:
        timeout_s = float(os.getenv("DB_STATEMENT_TIMEOUT_SECONDS") or 0)
        if timeout_s <= 0:
            raise GateClosed("DB_STATEMENT_TIMEOUT_SECONDS unset: refusing to run without a statement timeout")
        await conn.execute("SET LOCAL statement_timeout = " + str(int(timeout_s * 1000)))
        if await conn.fetchval("SHOW transaction_read_only") != "on":
            raise GateClosed("transaction is not read-only")
        present = await conn.fetchrow(
            "SELECT to_regclass('catalog_products') IS NOT NULL AS products,"
            " to_regclass('agent_pdp_view') IS NOT NULL AS view,"
            " to_regclass('catalog_row_trust') IS NOT NULL AS trust")
        for need in ("products", "view"):
            if not present[need]:
                raise GateClosed("table missing: " + need)
        print("GATE_OPEN", flush=True)
        sql = BATCH_SQL.format(conf=CONF_FROM_TRUST if present["trust"] else "NULL::numeric")
        t, after = new_tally(), ""
        t["trust_table_present"] = bool(present["trust"])
        while True:
            rows = await conn.fetch(sql, after, batch)
            if not rows:
                break
            t["batches"] += 1
            tally_rows(t, (dict(r) for r in rows))
            after = rows[-1]["product_key"]
            if len(rows) < batch:
                break
        return t
    finally:
        await tr.rollback()


async def main() -> int:
    import asyncpg

    try:
        if os.getenv("PIVOTA_ENV") != "production":
            raise GateClosed("PIVOTA_ENV is not production")
        if (os.getenv(STRICT_FLAG) or "").strip():
            raise GateClosed(STRICT_FLAG + " is set: the count compares the gate with the flag off")
        url = (os.getenv("DATABASE_URL") or "").replace("postgresql+asyncpg://", "postgresql://")
        if not url:
            raise GateClosed("DATABASE_URL missing")
        conn = await asyncpg.connect(url, command_timeout=float(os.getenv("DB_COMMAND_TIMEOUT_SECONDS") or 600))
        try:
            out = await run(conn)
        finally:
            await conn.close()
    except GateClosed as exc:
        print("GATE_CLOSED " + str(exc), flush=True)
        return 3
    print("CENSUS " + json.dumps(out, sort_keys=True), flush=True)
    print("CENSUS_DONE", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
