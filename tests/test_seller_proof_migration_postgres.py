"""Run migration 336 through its real runner and test rollback in autocommit as well."""

import os
import time
from concurrent.futures import ThreadPoolExecutor

import psycopg2
import pytest

from scripts.ops import apply_parted_migration
from tests.test_seller_proof_migration import *  # noqa: F401,F403
from tests.test_seller_proof_migration import DOWN, UP

_URL = os.getenv("DATABASE_URL", "")
_DB = _URL.split("?", 1)[0].rsplit("/", 1)[-1]
pytestmark = pytest.mark.skipif(
    not _URL.startswith(("postgresql://", "postgres://")) or not any(s in _DB for s in ("dialect_check", "_test")),
    reason="needs a throwaway PostgreSQL database",
)
_DROP = "DROP TABLE IF EXISTS public.seller_proof_lifts, public.seller_proof_orders, public.seller_proof_state"
_STATE = "INSERT INTO public.seller_proof_state (canonical_domain, market) VALUES ('store.example','US')"


def _apply(path, *, failure=None):
    lines = []
    code = apply_parted_migration.run([str(path), "--apply"], url=_URL, out=lines.append)
    if failure:
        assert code == 1 and failure in "\n".join(lines), lines
    else:
        assert code == 0, lines


@pytest.fixture
def proof_db():
    conn = psycopg2.connect(_URL)
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute(_DROP)
            _apply(UP)
            yield cur, psycopg2.IntegrityError
            cur.execute(_DROP)
    finally:
        conn.close()


@pytest.mark.parametrize("ddl", [
    "ALTER TABLE public.seller_proof_state DROP CONSTRAINT pk_seller_proof_state, "
    "ADD CONSTRAINT pk_seller_proof_state PRIMARY KEY (canonical_domain)",
    "ALTER TABLE public.seller_proof_orders DROP CONSTRAINT ck_seller_proof_orders_hold",
    "ALTER TABLE public.seller_proof_state DROP CONSTRAINT ck_seller_proof_state_good, "
    "ADD CONSTRAINT ck_seller_proof_state_good CHECK (true)",
    "ALTER TABLE public.seller_proof_state DROP CONSTRAINT ck_seller_proof_state_good, "
    "ADD CONSTRAINT ck_seller_proof_state_good CHECK (good_orders >= 0) NOT VALID",
    *["DROP INDEX public.uq_seller_proof_orders_one_trial_open; "
      f"CREATE {kind} INDEX uq_seller_proof_orders_one_trial_open ON public.seller_proof_orders {definition}"
      for kind, definition in [("", "(canonical_domain, market) WHERE trial_open"),
                               ("UNIQUE", "(market) WHERE trial_open"),
                               ("UNIQUE", "(canonical_domain, market) WHERE counted_good")]],
])
def test_wrong_shape_rolls_back_the_whole_part(proof_db, ddl):
    cur, _ = proof_db
    cur.execute(ddl)
    cur.execute("DROP TABLE public.seller_proof_lifts")
    _apply(UP, failure="336 refused")
    cur.execute("SELECT to_regclass('public.seller_proof_lifts')")
    assert cur.fetchone() == (None,)  # Its recreation rolled back, too.


@pytest.mark.parametrize("table, insert", [
    ("state", _STATE),
    ("orders", "INSERT INTO public.seller_proof_orders (purchase_id, canonical_domain, market) "
               "VALUES ('ap_0123456789abcdef01234567','store.example','US')"),
    ("lifts", "INSERT INTO public.seller_proof_lifts (canonical_domain, market, blocked_code, reason, lifted_by) "
              "VALUES ('store.example','US','pulled','verified again','admin_1')"),
])
def test_plain_down_preserves_all_tables_if_any_contains_data(proof_db, table, insert):
    cur, _ = proof_db
    cur.execute(insert)
    with pytest.raises(psycopg2.errors.RaiseException, match="336 down refused"):
        cur.execute(DOWN.read_text())
    cur.execute(f"SELECT count(*) FROM public.seller_proof_{table}")
    assert cur.fetchone() == (1,)
    cur.execute("SELECT 'public.seller_proof_state'::regclass, 'public.seller_proof_orders'::regclass, "
                "'public.seller_proof_lifts'::regclass")


def test_repeatable_up_and_safe_down_on_empty_or_absent_tables(proof_db):
    cur, _ = proof_db
    _apply(UP)
    cur.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")
    try:
        with pytest.raises(psycopg2.errors.RaiseException, match="READ COMMITTED"):
            cur.execute(DOWN.read_text())
    finally:
        cur.execute("ROLLBACK")
    cur.execute("DROP TABLE public.seller_proof_orders")
    _apply(DOWN)
    _apply(DOWN)
    cur.execute("SELECT to_regclass('public.seller_proof_state'), to_regclass('public.seller_proof_orders'), "
                "to_regclass('public.seller_proof_lifts')")
    assert cur.fetchone() == (None, None, None)


def test_down_waits_for_a_writer_then_sees_the_committed_row(proof_db):
    cur, _ = proof_db
    writer = psycopg2.connect(_URL)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool, writer.cursor() as inserting:
            inserting.execute(_STATE)
            pid = cur.connection.get_backend_pid()
            pending = pool.submit(cur.execute, DOWN.read_text())
            try:
                deadline = time.monotonic() + 3
                while True:
                    inserting.execute("SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))", (pid,))
                    if inserting.fetchone()[0]:
                        break
                    assert time.monotonic() < deadline, "rollback did not wait for the writer"
                    time.sleep(0.01)
            finally:
                writer.commit()
            with pytest.raises(psycopg2.errors.RaiseException, match="336 down refused"):
                pending.result(timeout=5)
    finally:
        writer.close()
