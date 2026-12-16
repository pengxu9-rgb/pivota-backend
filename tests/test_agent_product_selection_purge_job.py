"""jobs/agent_product_selection_purge.py: the ledger's 72-hour promise, run by the scheduler (be#3145 review nit a)."""

from __future__ import annotations

import pytest

import jobs.agent_product_selection_purge as job
import routes.admin_scheduler_jobs as admin
import services.audit_scheduler as sched
from db import agent_product_selections as ledger
from tests.test_agent_product_selections_db import isolated_db  # noqa: F401

OWNER = "d" * 64


async def _open(ref, *, now, expires_at):
    kind, row = await ledger.open_or_get(
        agent_id="agent_0123456789abcdef", agent_user_ref_hash=OWNER, client_reference=ref,
        gateway_user_ref="usr_fixtureFixture01", merchant_domain="shop.example.com",
        product_url="https://shop.example.com/products/gloss", suggested_variant_id=None, now=now, expires_at=expires_at)
    assert kind == "created"
    return row


async def test_the_run_purges_what_the_ledger_promises_and_nothing_else(isolated_db, monkeypatch):
    monkeypatch.delenv(job.DISABLED_ENV, raising=False)
    now = 2_000_000_000
    monkeypatch.setattr(job.time, "time", lambda: now)
    old_expiry, fresh_expiry = now - ledger.RETENTION_SECONDS - 1, now - ledger.RETENTION_SECONDS + 3600
    old = await _open("old", now=old_expiry - 3600, expires_at=old_expiry)
    fresh = await _open("fresh", now=fresh_expiry - 3600, expires_at=fresh_expiry)
    assert await job.run_agent_product_selection_purge() == {"deleted": 1, "cleared": 0}
    assert await ledger.read(selection_id=old["selection_id"], agent_id=old["agent_id"]) is None
    assert await ledger.read(selection_id=fresh["selection_id"], agent_id=fresh["agent_id"]) is not None


@pytest.mark.parametrize("value", ["1", "true", "ON", "yes"])
async def test_the_off_switch(isolated_db, monkeypatch, value):
    monkeypatch.setenv(job.DISABLED_ENV, value)
    assert await job.run_agent_product_selection_purge() == {"skipped": "disabled"}


async def test_no_table_no_touch(isolated_db, monkeypatch):
    monkeypatch.delenv(job.DISABLED_ENV, raising=False)
    await ledger.database.execute(f"DROP TABLE {ledger.TABLE}")
    assert await job.run_agent_product_selection_purge() == {"skipped": "no_table"}


async def test_the_scheduler_registers_it_on_a_cron(monkeypatch):
    class Recorder:
        def __init__(self):
            self.added = []

        def add_job(self, func, *a, **k):
            self.added.append((k.get("id"), a, k, func))

        def start(self):
            pass

        def get_jobs(self):
            return []

    for k in ("AUDIT_WORKER_ENABLED", "RAILWAY_ENVIRONMENT", "SCHEDULER_JOB_ALLOWLIST"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("RAILWAY_SERVICE_NAME", "web")
    monkeypatch.setattr(sched, "_SCHEDULER", None)
    rec = Recorder()
    monkeypatch.setattr("apscheduler.schedulers.asyncio.AsyncIOScheduler", lambda *a, **k: rec)
    await sched.start_scheduler()
    (args, kwargs, fn), = [(a, k, f) for jid, a, k, f in rec.added if jid == job.JOB_ID]
    assert args == ("cron",) and kwargs["minute"] == "6,21,51,56"
    assert kwargs["max_instances"] == 1 and kwargs["coalesce"] is True
    # every start, late ones included, stays outside the :26-:44 DDL window
    assert kwargs["misfire_grace_time"] == 240
    late = {(int(m) * 60 + s) // 60 for m in kwargs["minute"].split(",") for s in range(kwargs["misfire_grace_time"] + 1)}
    assert not {m % 60 for m in late} & set(range(26, 45))
    assert getattr(fn, "__wrapped_job_id__", None) == job.JOB_ID
    assert sched._JOB_RUN_DEADLINES[job.JOB_ID] == 120
    assert job.JOB_ID in admin._RUNNABLE_JOB_IDS
