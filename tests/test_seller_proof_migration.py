"""Migration 336. The PostgreSQL twin runs these same constraints on the hand-applied SQL."""

import re
import sqlite3
from pathlib import Path

import pytest

from db.sql_migrations import split_parts

_ROOT = Path(__file__).resolve().parents[1] / "db" / "migrations"
UP = _ROOT / "336_seller_proof_state.sql.disabled"
DOWN = _ROOT / "down" / "336_seller_proof_state_down.sql"


def test_each_direction_is_one_transaction_and_down_is_a_single_statement():
    [(_, mode, statements)] = split_parts(UP.read_text())
    assert mode == "transaction" and statements[-1].startswith("DO $index$")
    [(_, mode, [statement])] = split_parts(DOWN.read_text())
    assert mode == "transaction" and statement.startswith("DO $down$")


@pytest.fixture
def proof_db():
    """Use the actual DDL, spelling the PostgreSQL defaults, functions and regex operator for SQLite."""
    conn = sqlite3.connect(":memory:")
    conn.create_function("regexp", 2, lambda pattern, value: bool(re.search(pattern, value or "")))
    try:
        for sql in split_parts(UP.read_text())[0][2]:
            if sql.startswith("CREATE "):
                conn.execute(sql.replace("public.", "").replace("pg_catalog.now()", "CURRENT_TIMESTAMP")
                             .replace("pg_catalog.", "").replace("btrim(", "trim(")
                             .replace("BIGSERIAL", "INTEGER").replace(" ~ ", " REGEXP "))
        yield conn.cursor(), sqlite3.IntegrityError
    finally:
        conn.close()


def test_one_open_trial_per_domain_and_market(proof_db):
    cur, rejected = proof_db
    insert = ("INSERT INTO seller_proof_orders (purchase_id, canonical_domain, market, trial_open) "
              "VALUES ('ap_{:024x}', 'store.example', '{}', true)")
    cur.execute(insert.format(1, "US"))
    cur.execute(insert.format(2, "CA"))
    with pytest.raises(rejected):
        cur.execute(insert.format(3, "US"))
    cur.execute("UPDATE seller_proof_orders SET trial_open = false WHERE market = 'US'")
    cur.execute(insert.format(3, "US"))


@pytest.mark.parametrize("sql", [
    "INSERT INTO seller_proof_state (canonical_domain, market, state) VALUES ('store.example', 'US', 'blocked')",
    "INSERT INTO seller_proof_orders (purchase_id, canonical_domain, market, trial_open, settled_at) "
    "VALUES ('ap_0123456789abcdef01234567', 'store.example', 'US', true, CURRENT_TIMESTAMP)",
    "INSERT INTO seller_proof_lifts (canonical_domain, market, blocked_code, reason, lifted_by) "
    "VALUES ('store.example', 'US', 'pulled', 'short', 'admin_1')",
])
def test_check_constraints_reject_invalid_rows(proof_db, sql):
    cur, rejected = proof_db
    with pytest.raises(rejected):
        cur.execute(sql)
