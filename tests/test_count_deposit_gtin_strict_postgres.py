"""scripts/ops/count_deposit_gtin_strict.run on POSTGRES: its batch query, keyset paging, read-only
transaction and the optional catalog_row_trust read, on real tables (the identity-merge Postgres file's
scratch schema: throwaway database only, dropped at teardown).

    DATABASE_URL=postgresql://localhost/pivota_dialect_check \\
        .venv/bin/python -m pytest tests/test_count_deposit_gtin_strict_postgres.py
"""
from __future__ import annotations

import pytest

from scripts.ops import count_deposit_gtin_strict as count
from services.catalog_identity import make_content_key
from tests.test_identity_merge_hardening_postgres import (  # noqa: F401 (db, conn: the fixtures)
    _MIGRATIONS, _apply_sql, _row, conn, db, pytestmark,
)

BRAND, GTIN = "Example Brand", "0012345678905"


async def _cluster(db, *, trust: bool):
    folded = make_content_key(BRAND, "Example Tint", GTIN)
    family_conf = make_content_key(BRAND, "Example Balm")
    family = make_content_key(BRAND, "Example Gloss")
    no_gtin = make_content_key(BRAND, "Example Mask")
    await _row(db, "ext:retailer:a", "merch_obs_a", folded, title="Example Tint", brand=BRAND)
    await _row(db, "ext:retailer:b", "merch_obs_b", family_conf, title="Example Balm", brand=BRAND)
    await _row(db, "ext:retailer:c", "merch_obs_c", family, title="Example Gloss", brand=BRAND)
    await _row(db, "ext:retailer:d", "merch_obs_d", no_gtin, title="Example Mask", brand=BRAND)
    for ck, title, gtin in ((folded, "Example Tint", GTIN), (family_conf, "Example Balm", GTIN),
                            (family, "Example Gloss", GTIN), (no_gtin, "Example Mask", None)):
        await db.execute("INSERT INTO agent_pdp_view (content_key, title, gtin13) VALUES (:ck, :t, :g)",
                         {"ck": ck, "t": title, "g": gtin})
    if trust:
        await _apply_sql(db, _MIGRATIONS / "136_catalog_row_trust.sql")


async def _trust_row(db, conn):
    """One catalog_row_trust row for listing b, its CHECKed enum columns filled from the constraint's own list."""
    cols = {}
    for col in ("source_lifecycle_state", "identity_status", "freshness_state", "serving_decision"):
        defn = await conn.fetchval(
            "SELECT pg_get_constraintdef(c.oid) FROM pg_constraint c JOIN pg_class t ON t.oid = c.conrelid"
            " WHERE t.relname = 'catalog_row_trust' AND c.contype = 'c' AND pg_get_constraintdef(c.oid) LIKE $1"
            " LIMIT 1", f"%{col}%")
        cols[col] = defn.split("'")[1]
    await db.execute(
        "INSERT INTO catalog_row_trust (subject_type, subject_key, product_key, source_lifecycle_state,"
        " identity_status, freshness_state, serving_decision, policy_version, identity_confidence)"
        " VALUES ('product', 'ext:retailer:b', 'ext:retailer:b', :s, :i, :f, :d, 'p1', 0.950)",
        {"s": cols["source_lifecycle_state"], "i": cols["identity_status"], "f": cols["freshness_state"],
         "d": cols["serving_decision"]})


@pytest.mark.parametrize("batch", [1, 2000])
async def test_the_count_reads_in_batches_and_sorts_each_row_on_postgres(db, conn, monkeypatch, batch):  # noqa: F811
    monkeypatch.setenv("DB_STATEMENT_TIMEOUT_SECONDS", "30")
    await _cluster(db, trust=True)
    await _trust_row(db, conn)
    out = await count.run(conn, batch=batch)
    assert out["trust_table_present"] is True
    assert (out["rows_read"], out["batches"]) == (3, 3 if batch == 1 else 1), "the no-barcode row is not read"
    assert (out["gtin_basis_today"], out["stays_gtin"], out["loses_gtin_total"]) == (3, 1, 2)
    assert out["loses_gtin"] == {"identity_high_conf": 1, "reviewed": 0, "unresolved": 1}
    assert out["loses_gtin_still_depositable"] == 1
    assert await conn.fetchval("SELECT count(*) FROM catalog_products") == 4, "nothing written"


async def test_without_the_trust_table_every_lost_gtin_is_unresolved_on_postgres(db, conn, monkeypatch):  # noqa: F811
    monkeypatch.setenv("DB_STATEMENT_TIMEOUT_SECONDS", "30")
    await _cluster(db, trust=False)
    out = await count.run(conn)
    assert out["trust_table_present"] is False
    assert out["loses_gtin"] == {"identity_high_conf": 0, "reviewed": 0, "unresolved": 2}


async def test_no_statement_timeout_closes_the_gate_on_postgres(db, conn, monkeypatch):  # noqa: F811
    monkeypatch.delenv("DB_STATEMENT_TIMEOUT_SECONDS", raising=False)
    with pytest.raises(count.GateClosed, match="statement timeout"):
        await count.run(conn)
