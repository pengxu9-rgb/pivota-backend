"""Run the actual 345 workflow transaction against a private database on the PG dialect shard."""

from contextlib import closing
import os
from urllib.parse import urlsplit
from uuid import uuid4

import psycopg2
from psycopg2 import sql
import pytest

from scripts.ops import merchpaz_db as job

URL = os.environ.get("DATABASE_URL", "")
pytestmark = pytest.mark.skipif(not URL.startswith(("postgresql://", "postgres://")), reason="needs PostgreSQL")
BEFORE = job.MIGRATION.parent / "318_a2a_shopify_link_evidence.sql.disabled"
START = """
    CREATE TABLE public.a2a_rail_purchases (
        id varchar(40) PRIMARY KEY, state text, payment_token_id text, last_error_code text, terminal_at timestamptz
    );
    CREATE TABLE public.reap_agentic_purchases (state text);
    INSERT INTO public.a2a_rail_purchases(id, state) VALUES ('p', 'completed');
"""
EVIDENCE = """
    INSERT INTO public.a2a_shopify_link_evidence VALUES
        ('p','k','s','m','example.invalid','example.invalid','c','123','t','45',1,200,1,'vendor',1)
"""


@pytest.fixture
def db():
    target = urlsplit(URL)
    if (target.hostname not in ("127.0.0.1", "localhost", "::1") or target.query
            or not any(marker in target.path for marker in ("_test", "dialect_check"))):
        pytest.skip("requires a disposable local Postgres database")
    name = "merchpaz_test_" + uuid4().hex
    with closing(psycopg2.connect(URL)) as admin, admin.cursor() as cur:
        admin.autocommit = True
        cur.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(sql.Identifier(name)))
        try:
            with closing(psycopg2.connect(URL, dbname=name)) as conn:
                with conn, conn.cursor() as c:
                    c.execute("SELECT current_database()")
                    assert c.fetchone() == (name,)
                    c.execute(START)
                    c.execute(BEFORE.read_text())
                    c.execute(EVIDENCE)
                yield conn
        finally:
            cur.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))


def _execute(conn, statement):
    conn.set_session(readonly=False)
    with conn, conn.cursor() as cur:
        cur.execute(statement)


@pytest.mark.parametrize("wide", [False, True])
def test_actual_job_leaves_old_evidence_unmodified_and_is_not_replayed(db, wide):
    if wide:
        _execute(db, "ALTER TABLE public.a2a_shopify_link_evidence "
                     "ALTER COLUMN product_id TYPE varchar(64), ALTER COLUMN variant_id TYPE varchar(64)")
    with pytest.raises(ValueError):
        job._transaction(db, "verify")
    job._transaction(db, "migrate")
    job._transaction(db, "verify")
    assert db.readonly is True
    with db, db.cursor() as cur:
        cur.execute("SELECT * FROM public.a2a_shopify_link_evidence")
        assert cur.fetchall() == [
            ("p", "k", "s", "m", "example.invalid", "example.invalid", "c", "123", "t", "45", 1, 200, 1, "vendor", 1, None)
        ]
    with pytest.raises(ValueError):
        job._transaction(db, "migrate")
    _execute(db, "UPDATE public.a2a_shopify_link_evidence SET us_url_proof='explicit_variant_v1'")
    with pytest.raises(ValueError):
        job._transaction(db, "verify")


@pytest.mark.parametrize("unsafe", [
    "INSERT INTO public.reap_agentic_purchases VALUES ('working')",
    "UPDATE public.a2a_rail_purchases SET state=NULL",
    "UPDATE public.a2a_rail_purchases SET state='failed', payment_token_id='test', terminal_at=now()",
    "ALTER TABLE public.a2a_shopify_link_evidence ALTER COLUMN product_id TYPE varchar(64)",
    "ALTER TABLE public.a2a_shopify_link_evidence DROP CONSTRAINT a2a_shopify_link_evidence_click_id_key",
    "ALTER TABLE public.reap_agentic_purchases ENABLE ROW LEVEL SECURITY",
])
def test_drain_schema_and_visibility_required(db, unsafe):
    _execute(db, unsafe)
    with pytest.raises(ValueError):
        job._transaction(db, "migrate")


def test_postcondition_failure_reverts_the_entire_transaction(db, monkeypatch):
    inspect = job._inspect

    def fail_after_ddl(cur, statement, expected):
        result = inspect(cur, statement, expected)
        if expected == "expected":
            raise ValueError("post-check failure")
        return result

    monkeypatch.setattr(job, "_inspect", fail_after_ddl)
    with pytest.raises(ValueError, match="post-check failure"):
        job._transaction(db, "migrate")
    with db, db.cursor() as cur:
        cur.execute("SET LOCAL search_path = pg_catalog, pg_temp")
        assert inspect(cur, job.INSPECTION.read_text(), "absent") == 1
