"""The real migration, locks and rollback guard on a disposable dialect-gate database."""
import asyncio
import contextvars
from pathlib import Path
from urllib.parse import urlsplit

import asyncpg
import pytest
from databases import Database

from db import database, mcp_oauth_admission as admission
from db.sql_migrations import split_parts

pytestmark = pytest.mark.skipif(
    not database.IS_POSTGRES or not any(
        marker in urlsplit(database.DATABASE_URL).path for marker in ("dialect_check", "_test", "test_")),
    reason="disposable PostgreSQL database only",
)
MIGRATIONS = Path(__file__).resolve().parents[1] / "db/migrations"


async def migrate(db, *, down=False):
    name = "down/345_mcp_oauth_admission_down.sql" if down else "345_mcp_oauth_admission.sql.disabled"
    [(_, mode, statements)] = split_parts((MIGRATIONS / name).read_text())
    assert mode == "transaction"
    async with db.transaction():
        for statement in statements:
            await db.execute(statement)


async def test_concurrent_workers_cannot_share_a_consent_or_exceed_a_quota(monkeypatch):
    async with Database(database.DATABASE_URL, min_size=2, max_size=4) as db:
        monkeypatch.setattr(database, "database", db)
        exists = "SELECT to_regclass('public.mcp_oauth_admission') IS NOT NULL"
        installed = await db.fetch_val(exists)
        if installed:
            if await db.fetch_val("SELECT COUNT(*) FROM public.mcp_oauth_admission"):
                pytest.skip("requires an empty disposable admission table")
        else:
            await migrate(db)

        async def race(factory):
            # Each task starts without the parent's databases connection ContextVar.
            return await asyncio.gather(*(contextvars.Context().run(asyncio.create_task, factory())
                                          for _ in range(2)), return_exceptions=True)

        try:
            await admission.save_pending("a" * 64, 600)
            with pytest.raises(asyncpg.RaiseError, match="345 down refused"):
                await migrate(db, down=True)
            claims = await race(lambda: admission.consume_pending("a" * 64))
            assert sorted(claims) == [False, True]
            await admission.save_pending("b" * 64, -1)
            assert not await admission.consume_pending("b" * 64)
            budgets = [("register:fleet", 86400, 2), ("register:origin", 86400, 1)]
            results = await race(lambda: admission.reserve(budgets))
            assert results.count(None) == 1 and sum(isinstance(r, admission.Limited) for r in results) == 1
            assert await db.fetch_val("SELECT COUNT(*) FROM public.mcp_oauth_admission") == 2
            assert await db.fetch_val("SELECT SUM(hits) FROM public.mcp_oauth_admission") == 2
        finally:
            await db.execute("DELETE FROM public.mcp_oauth_admission")
            if not installed:
                await migrate(db, down=True)
                assert not await db.fetch_val(exists)
