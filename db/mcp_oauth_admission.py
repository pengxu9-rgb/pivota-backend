"""Expiring request budgets and pending consent decisions, shared by every AS instance.

Installed separately by migration 345. Never fall back to a per-process store.
"""
from __future__ import annotations


class Limited(Exception):
    def __init__(self, retry_after: int):
        self.retry_after = retry_after


def _sql(db, statement):
    # Only disposable SQLite fixtures lack the public schema and Postgres clock.
    if db.url.dialect == "sqlite":
        return statement.replace("public.", "").replace("FOR UPDATE SKIP LOCKED", "").replace(
            "FLOOR(EXTRACT(epoch FROM clock_timestamp()))", "CAST(strftime('%s', 'now') AS INTEGER)")
    return statement


async def _now(db):
    return int(await db.fetch_val(_sql(db, "SELECT FLOOR(EXTRACT(epoch FROM clock_timestamp()))")))


async def reserve(budgets):
    """Charge all (key, seconds, maximum) windows or none, in fleet-first order."""
    from db.database import database as db

    async with db.transaction():
        if db.url.dialect != "sqlite":
            await db.execute("SET LOCAL lock_timeout = '500ms'")
            await db.execute("SET LOCAL statement_timeout = '1s'")
        now = await _now(db)
        for key, seconds, maximum in budgets:
            until = now + seconds - now % seconds
            row = await db.fetch_one(_sql(db, """
                INSERT INTO public.mcp_oauth_admission AS q (bucket, expires_at, hits)
                VALUES (:key, :until, 1)
                ON CONFLICT (bucket) DO UPDATE SET
                    expires_at = excluded.expires_at,
                    hits = CASE WHEN q.expires_at = excluded.expires_at THEN q.hits + 1 ELSE 1 END
                WHERE q.expires_at < excluded.expires_at
                   OR (q.expires_at = excluded.expires_at AND q.hits < :maximum)
                RETURNING hits
            """), {"key": key, "until": until, "maximum": maximum})
            if row is None:
                raise Limited(until - now)

        # Bound each pass and check expiry again after any competing renewal.
        await db.execute(_sql(db, """
            DELETE FROM public.mcp_oauth_admission WHERE expires_at <= :now AND entry_id IN (
                SELECT entry_id FROM public.mcp_oauth_admission WHERE expires_at <= :now
                ORDER BY expires_at, entry_id LIMIT 16 FOR UPDATE SKIP LOCKED
            )
        """), {"now": now})


async def save_pending(digest, ttl):
    from db.database import database as db

    await db.execute(_sql(db, """
        INSERT INTO public.mcp_oauth_admission (bucket, expires_at, hits)
        VALUES (:key, CAST(FLOOR(EXTRACT(epoch FROM clock_timestamp())) AS BIGINT) + CAST(:ttl AS BIGINT), 0)
    """), {"key": "consent:" + digest, "ttl": ttl})


async def consume_pending(digest):
    """Only one approval or denial can remove this pending form, even across processes."""
    from db.database import database as db

    row = await db.fetch_one(_sql(db, """
        DELETE FROM public.mcp_oauth_admission
        WHERE bucket = :key AND hits = 0 AND expires_at > FLOOR(EXTRACT(epoch FROM clock_timestamp()))
        RETURNING entry_id
    """), {"key": "consent:" + digest})
    return row is not None
