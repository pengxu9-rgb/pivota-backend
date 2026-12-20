"""The generic lease worker must never undo a possible external write."""
import os
from urllib.parse import urlsplit

import pytest


@pytest.mark.asyncio
async def test_search_state_survives_generic_lease_recovery_and_completion():
    url = os.getenv("DATABASE_URL", "")
    target = urlsplit(url)
    if (target.scheme not in ("postgresql", "postgres")
            or target.hostname not in ("localhost", "127.0.0.1", "::1", None)
            or not any(marker in target.path for marker in ("dialect_check", "_test", "test_"))):
        pytest.skip("requires an isolated local test database")

    from databases import Database
    from db.commerce_index_publication_jobs import claim_next_publication_job, complete_publication_job

    async with Database(url, min_size=1, max_size=1) as db, db.transaction(force_rollback=True):
        await db.execute("SET LOCAL search_path=pg_temp")
        await db.execute("""CREATE TEMP TABLE commerce_index_publication_jobs(
            job_id text PRIMARY KEY, change_id text, merchant_id text, target text,
            scope_json jsonb, status text, attempts integer DEFAULT 1, claimed_by text,
            claimed_at timestamptz, lease_until timestamptz, published_at timestamptz,
            error_message text, created_at timestamptz DEFAULT now(), updated_at timestamptz)""")
        await db.execute("""INSERT INTO commerce_index_publication_jobs
            (job_id,target,status,claimed_by,lease_until,error_message) VALUES
            ('a','search_index','processing','writer',now()-interval '1 day','possibly-written'),
            ('b','checkout_validation','pending',NULL,NULL,NULL)""")
        assert await claim_next_publication_job(target="search_index", worker_id="other", db=db) is None
        for error in (None, "retry later"):
            assert not await complete_publication_job(job_id="a", worker_id="writer", db=db, error_message=error)
        row = await db.fetch_one("SELECT status,error_message,attempts FROM commerce_index_publication_jobs WHERE job_id='a'")
        assert (row["status"], row["error_message"], row["attempts"]) == ("processing", "possibly-written", 1)
        ordinary = await claim_next_publication_job(target="checkout_validation", worker_id="other", db=db)
        assert ordinary["job_id"] == "b"
        assert await complete_publication_job(job_id="b", worker_id="other", db=db)
