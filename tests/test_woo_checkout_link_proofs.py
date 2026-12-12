"""db/woo_checkout_link_proofs.py -- the stored WooCommerce checkout-link proof table (migration 315).

Dialect-agnostic: runs on the suite's SQLite here, and on Postgres through
tests/test_woo_checkout_link_proofs_postgres.py, which star-imports this module.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path

import pytest

import db.woo_checkout_link_proofs as proofs
from db.database import database

_MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "db" / "migrations"
_MIGRATION = _MIGRATIONS_DIR / "315_woo_checkout_link_proofs.sql"
_DOWN = _MIGRATIONS_DIR / "down" / "315_woo_checkout_link_proofs_down.sql"

#: What SQLite and Postgres say when a CONSTRAINT refused the row, so a bind error cannot pass for one.
_CONSTRAINT = r"(?i)constraint|null value"

_INSERT = """
INSERT INTO woo_checkout_link_proofs
       (product_key, sku_key, shop_host, woo_product_id, product_type, verdict, price_minor, currency,
        card_available, checked_at)
VALUES (:product_key, :sku_key, :shop_host, :woo_product_id, :product_type, :verdict, :price_minor, :currency,
        :card_available, :checked_at)
"""

#: A mirror product_key at its longest shape (the enrichment table's 214 characters).
LONG_PK = "ext:" + "w" * 200 + "::0a1b2c3d"


def _row(**over):
    row = {
        "product_key": "ext:wclp-test-linen-tote::0a1b2c3d",
        "sku_key": "ext:wclp-test-linen-tote::0a1b2c3d::canonical",
        "shop_host": "shop.example",
        "woo_product_id": "4711",
        "product_type": "simple",
        "verdict": "ELIGIBLE",
        "price_minor": 2075,
        "currency": "USD",
        "card_available": True,
        "checked_at": datetime(2026, 12, 10, 5, 0, tzinfo=timezone.utc),
    }
    row.update(over)
    return row


def _statement_body(sql: str) -> str:
    lines = [line.split("--", 1)[0] for line in sql.splitlines()]
    return " ".join(" ".join(lines).split()).rstrip(";").strip()


def test_the_self_heal_statement_is_the_migrations_statement():
    migration = _statement_body(_MIGRATION.read_text(encoding="utf-8"))
    assert migration.startswith("CREATE TABLE IF NOT EXISTS public.woo_checkout_link_proofs (")
    assert _statement_body(proofs._CREATE_POSTGRES) == migration
    if proofs.IS_POSTGRES:
        from db.schema_guard import guarded_statements

        assert proofs._DDL_STATEMENTS == guarded_statements([proofs._CREATE_POSTGRES], postgres=True)
    else:
        assert proofs._DDL_STATEMENTS == [proofs._CREATE_SQLITE]


def test_the_sqlite_build_differs_from_postgres_only_in_the_currency_regex_and_the_schema():
    pg, lite = proofs._CREATE_POSTGRES, proofs._CREATE_SQLITE
    assert pg.count(proofs.POSTGRES_CURRENCY_CHECK) == 1 and pg.count("public.") == 1 and lite != pg
    assert lite.replace(proofs.SQLITE_CURRENCY_CHECK, proofs.POSTGRES_CURRENCY_CHECK).replace(
        f"EXISTS {proofs.TABLE} (", f"EXISTS public.{proofs.TABLE} (") == pg


def test_every_name_in_the_migration_and_its_down_is_schema_qualified():
    for path in (_MIGRATION, _DOWN):
        body = _statement_body(path.read_text(encoding="utf-8"))
        assert re.findall(r"\b(?:public\.)?woo_checkout_link_proofs\b", body) == ["public.woo_checkout_link_proofs"]


def test_the_eligible_verdict_is_the_preflights():
    from services.woo_checkout_link_preflight import Verdict

    assert proofs.VERDICT_ELIGIBLE == Verdict.ELIGIBLE.value
    assert f"verdict <> '{Verdict.ELIGIBLE.value}'" in _statement_body(_MIGRATION.read_text(encoding="utf-8"))


def test_the_proven_product_types_are_the_preflights():
    from routes.agent_commerce_woo_cart import PROOF_PRODUCT_TYPES
    from services.woo_checkout_link_preflight import SUPPORTED_PRODUCT_TYPES

    migration = _statement_body(_MIGRATION.read_text(encoding="utf-8"))
    listed = re.search(r"product_type IN \(([^)]*)\)", migration).group(1)
    assert {v.strip().strip("'") for v in listed.split(",")} == set(SUPPORTED_PRODUCT_TYPES) == set(PROOF_PRODUCT_TYPES)


def test_the_migration_is_additive_and_the_down_drops_only_this_table():
    body = _statement_body(_MIGRATION.read_text(encoding="utf-8"))
    assert not re.search(r"\b(ALTER|DROP|DELETE|UPDATE|INSERT|TRUNCATE)\b", body, re.I)
    assert _statement_body(_DOWN.read_text(encoding="utf-8")) == "DROP TABLE IF EXISTS public.woo_checkout_link_proofs"


def test_no_later_migration_touches_the_table():
    """A later migration that ALTERs this table must join the parity build in the _postgres twin."""
    later = sorted(
        p.name for p in _MIGRATIONS_DIR.glob("*.sql")
        if int(re.match(r"\d+", p.name).group(0)) > 315 and proofs.TABLE in p.read_text(encoding="utf-8")
    )
    assert later == [], f"extend tests/test_woo_checkout_link_proofs_postgres.py for {later}"


@pytest.fixture
async def proof_db():
    was_connected = database.is_connected
    if not was_connected:
        await database.connect()
    await database.execute(f"DROP TABLE IF EXISTS {proofs.TABLE}")
    proofs._reset_for_tests()
    assert await proofs.ensure_table()
    yield
    await database.execute(f"DROP TABLE IF EXISTS {proofs.TABLE}")
    proofs._reset_for_tests()
    if not was_connected and database.is_connected:
        await database.disconnect()


async def test_ensure_table_is_idempotent_and_memoized(proof_db):
    assert await proofs.ensure_table()
    proofs._reset_for_tests()
    assert await proofs.ensure_table()


async def test_a_full_proof_round_trips_with_a_long_key(proof_db):
    sku_key = LONG_PK + "::canonical"
    await database.execute(_INSERT, _row(product_key=LONG_PK, sku_key=sku_key))
    [got] = await proofs.fetch_proofs(LONG_PK)
    assert (got["product_key"], got["sku_key"], got["woo_product_id"], got["verdict"]) == (
        LONG_PK, sku_key, "4711", "ELIGIBLE")
    assert (got["price_minor"], got["currency"], got["product_type"]) == (2075, "USD", "simple")
    assert got["card_available"] is True and got["checked_at"] is not None  # a bool on both dialects
    assert set(got) == {"product_key", "sku_key", "shop_host", "woo_product_id", "product_type", "verdict",
                        "price_minor", "currency", "card_available", "checked_at"}


async def test_the_key_is_product_and_sku_and_the_read_is_one_products_in_sku_order(proof_db):
    await database.execute(_INSERT, _row(sku_key="b"))
    with pytest.raises(Exception, match=_CONSTRAINT):
        await database.execute(_INSERT, _row(sku_key="b", woo_product_id="4712"))
    await database.execute(_INSERT, _row(sku_key="a", woo_product_id="4712"))
    await database.execute(_INSERT, _row(product_key="another", sku_key="c"))
    assert [p["sku_key"] for p in await proofs.fetch_proofs(_row()["product_key"])] == ["a", "b"]


async def test_the_read_stops_one_past_the_cap(proof_db):
    for i in range(proofs.MAX_PROOFS_PER_PRODUCT + 3):
        await database.execute(_INSERT, _row(sku_key=f"s{i:03d}"))
    assert len(await proofs.fetch_proofs(_row()["product_key"])) == proofs.MAX_PROOFS_PER_PRODUCT + 1


async def test_no_proof_reads_as_an_empty_list(proof_db):
    assert await proofs.fetch_proofs("nothing-here") == []


@pytest.mark.parametrize("missing", ["price_minor", "currency", "card_available", "product_type"])
async def test_an_eligible_proof_must_carry_its_evidence(proof_db, missing):
    with pytest.raises(Exception, match=_CONSTRAINT):
        await database.execute(_INSERT, _row(**{missing: None}))


@pytest.mark.parametrize("over", [
    {"price_minor": 0}, {"card_available": False}, {"product_type": "variable"}, {"product_type": "grouped"},
], ids=["price-0", "no-card", "variable", "grouped"])
async def test_an_eligible_proof_is_a_priced_card_buyable_single_product(proof_db, over):
    with pytest.raises(Exception, match=_CONSTRAINT):
        await database.execute(_INSERT, _row(**over))


async def test_a_refusal_may_carry_no_evidence(proof_db):
    await database.execute(_INSERT, _row(
        verdict="CARD_PAYMENT_UNVERIFIED", price_minor=None, currency=None, card_available=None,
        product_type=None))
    await database.execute(_INSERT, _row(sku_key="x", verdict="PRICE_DRIFT", price_minor=0, card_available=False))
    assert {p["verdict"] for p in await proofs.fetch_proofs(_row()["product_key"])} == {
        "CARD_PAYMENT_UNVERIFIED", "PRICE_DRIFT"}


@pytest.mark.parametrize("over", [
    {"currency": "usd"}, {"currency": "US"}, {"currency": "USDT"}, {"currency": "U$D"}, {"currency": ""},
    {"currency": "usd", "verdict": "PRICE_DRIFT"},
    {"price_minor": -1}, {"price_minor": -1, "verdict": "PRICE_DRIFT"},
    {"woo_product_id": ""}, {"woo_product_id": "1" * 21}, {"woo_product_id": "0"}, {"woo_product_id": "0471"},
    {"woo_product_id": "47a1"}, {"woo_product_id": " 4711"}, {"woo_product_id": "-4711"},
    {"woo_product_id": "4711", "shop_host": ""}, {"woo_product_id": "12", "shop_host": "h" * 256},
    {"woo_product_id": "47a1", "verdict": "PRICE_DRIFT"},
    {"shop_host": None}, {"woo_product_id": None}, {"verdict": None}, {"checked_at": None},
    {"product_key": None}, {"sku_key": None},
])
async def test_the_table_refuses_a_malformed_row(proof_db, over):
    with pytest.raises(Exception, match=_CONSTRAINT):
        await database.execute(_INSERT, _row(**over))


async def test_a_real_eligible_row_is_usable_by_the_real_reader(proof_db):
    """THE CONTRACT: what the table returns is what the loader's rule accepts, on this dialect (SQLite returns
    0/1 and text times; the reader normalises both)."""
    from datetime import timedelta

    from routes.agent_commerce_woo_cart import proof_usable

    checked = datetime.now(timezone.utc) - timedelta(hours=1)
    await database.execute(_INSERT, _row(checked_at=checked))
    [got] = await proofs.fetch_proofs(_row()["product_key"])
    assert proof_usable(got, merchant_host="shop.example", currency="USD", now=datetime.now(timezone.utc),
                        product_key=_row()["product_key"])


async def test_a_real_card_false_row_reads_false(proof_db):
    await database.execute(_INSERT, _row(verdict="NO_CARD_PAYMENT", card_available=False))
    [got] = await proofs.fetch_proofs(_row()["product_key"])
    assert got["card_available"] is False


# ── the writer (jobs/woo_checkout_link_proof.py) ─────────────────────────────────────────────


async def test_the_presence_check_never_builds_the_table(proof_db):
    assert await proofs.table_present() is True
    await database.execute(f"DROP TABLE {proofs.TABLE}")
    proofs._reset_for_tests()
    assert await proofs.table_present() is False
    assert await proofs.table_present() is False  # a read only: still absent after asking twice


async def test_the_writer_inserts_then_replaces_the_whole_proof(proof_db):
    await proofs.upsert_proof(**_row())
    later = datetime(2026, 12, 11, 5, 0, tzinfo=timezone.utc)
    await proofs.upsert_proof(**_row(verdict="PRICE_DRIFT", price_minor=2399, card_available=None,
                                     woo_product_id="4712", checked_at=later))
    [got] = await proofs.fetch_proofs(_row()["product_key"])
    assert (got["verdict"], got["price_minor"], got["card_available"], got["woo_product_id"]) == (
        "PRICE_DRIFT", 2399, None, "4712")
    assert "2026-12-11" in str(got["checked_at"])
    assert await database.fetch_val(f"SELECT count(*) FROM {proofs.TABLE}") == 1


async def test_a_written_eligible_proof_is_usable_by_the_real_reader(proof_db):
    from datetime import timedelta

    from routes.agent_commerce_woo_cart import proof_usable

    await proofs.upsert_proof(**_row(checked_at=datetime.now(timezone.utc) - timedelta(minutes=5)))
    [got] = await proofs.fetch_proofs(_row()["product_key"])
    assert proof_usable(got, merchant_host="shop.example", currency="USD", now=datetime.now(timezone.utc),
                        product_key=_row()["product_key"])


async def test_the_writer_never_builds_the_table(proof_db):
    await database.execute(f"DROP TABLE {proofs.TABLE}")
    proofs._reset_for_tests()
    with pytest.raises(Exception):
        await proofs.upsert_proof(**_row())
    assert await proofs.table_present() is False


@pytest.mark.parametrize("over,field", [
    ({"product_key": ""}, "product_key"), ({"sku_key": " x"}, "sku_key"), ({"shop_host": ""}, "shop_host"),
    ({"shop_host": "a" * 256}, "shop_host"), ({"woo_product_id": "0471"}, "woo_product_id"),
    ({"woo_product_id": 4711}, "woo_product_id"), ({"woo_product_id": "1" * 21}, "woo_product_id"),
    ({"verdict": "eligible"}, "verdict"), ({"price_minor": -1}, "price_minor"), ({"price_minor": True}, "price_minor"),
    ({"price_minor": 20.75}, "price_minor"), ({"currency": "usd"}, "currency"), ({"card_available": 1}, "card_available"),
    ({"product_type": ""}, "product_type"), ({"checked_at": datetime(2026, 12, 10)}, "checked_at"),
    ({"price_minor": 0}, "eligible_without_evidence"), ({"price_minor": None}, "eligible_without_evidence"),
    ({"currency": None}, "eligible_without_evidence"), ({"card_available": False}, "eligible_without_evidence"),
    ({"product_type": "variable"}, "eligible_without_evidence"),
])
def test_the_writer_refuses_a_bad_row_before_the_database(over, field):
    with pytest.raises(ValueError, match=f"woo proof row: {field}$"):
        proofs.proof_row(**_row(**over))


def test_the_writer_stores_utc():
    from datetime import timedelta

    row = proofs.proof_row(**_row(checked_at=datetime(2026, 12, 10, 13, 0, tzinfo=timezone(timedelta(hours=8)))))
    assert row["checked_at"] == datetime(2026, 12, 10, 5, 0, tzinfo=timezone.utc)
    assert row["checked_at"].utcoffset() == timedelta(0)


def test_a_refusal_row_needs_no_evidence():
    row = proofs.proof_row(**_row(verdict="SLUG_NOT_FOUND", product_type=None, price_minor=None, currency=None,
                                  card_available=None))
    assert row["verdict"] == "SLUG_NOT_FOUND"
