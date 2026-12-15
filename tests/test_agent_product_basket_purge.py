"""jobs/agent_product_basket_purge.py and the scheduler wiring of both basket jobs (ADR-035 D7): the purge runs over
the real ledger, stops on its off switch, skips before migration 327; both jobs are registered on the worker as crons
with deadlines and run-now, and the placing job is pausable."""

import pytest

import jobs.agent_product_basket_purge as job
from db import agent_product_baskets as ledger
from tests.test_agent_product_baskets_db import _approved, _created, isolated_db  # noqa: F401


async def test_a_run_purges_over_the_real_ledger(isolated_db, monkeypatch):
    monkeypatch.delenv(job.DISABLED_ENV, raising=False)
    unused = await _created()
    approved = await _approved(client_reference="approved")
    monkeypatch.setattr(job.time, "time", lambda: unused["expires_at"] + ledger.RETENTION_SECONDS + 1)
    assert await job.run_agent_product_basket_purge() == {"deleted": 1, "cleared": 0}
    assert await ledger.read(basket_id=unused["basket_id"], agent_id=unused["agent_id"]) is None
    kept = await ledger.read(basket_id=approved["basket_id"], agent_id=approved["agent_id"])
    assert kept is not None and kept["data"] is not None, "a basket still approved keeps its snapshot until it finishes"
    assert await job.run_agent_product_basket_purge() == {"deleted": 0, "cleared": 0}


@pytest.mark.parametrize("value", ["1", "true", "on", "yes", " TRUE "])
async def test_the_off_switch_stops_it(isolated_db, monkeypatch, value):
    monkeypatch.setenv(job.DISABLED_ENV, value)
    assert await job.run_agent_product_basket_purge() == {"skipped": "disabled"}


async def test_it_skips_before_migration_327(isolated_db, monkeypatch):
    monkeypatch.delenv(job.DISABLED_ENV, raising=False)

    async def absent():
        return False

    monkeypatch.setattr(job, "_installed", absent)
    assert await job.run_agent_product_basket_purge() == {"skipped": "not_installed"}


class _Recorder:
    def __init__(self, *a, **k):
        self.added = []

    def add_job(self, func, *a, **k):
        self.added.append((k.get("id"), a, k, func))

    def start(self):
        pass

    def get_jobs(self):
        return []


@pytest.mark.parametrize("job_id, minute, deadline, pausable", [
    ("agent_product_basket_purge", "13,43", 120, False),
    ("agent_product_basket_place", "*", 50, True),
])
async def test_registered_on_the_worker_as_a_cron_with_a_deadline_and_run_now(monkeypatch, job_id, minute, deadline,
                                                                             pausable):
    import routes.admin_scheduler_jobs as admin
    import services.audit_scheduler as sched

    for k in ("AUDIT_WORKER_ENABLED", "RAILWAY_SERVICE_NAME", "RAILWAY_ENVIRONMENT", "SCHEDULER_JOB_ALLOWLIST"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("RAILWAY_SERVICE_NAME", "web")
    monkeypatch.setattr(sched, "_SCHEDULER", None)
    rec = _Recorder()
    monkeypatch.setattr("apscheduler.schedulers.asyncio.AsyncIOScheduler", lambda *a, **k: rec)
    await sched.start_scheduler()
    assert sched._BOOT_ERROR is None, sched._BOOT_ERROR
    found = [(a, k, fn) for jid, a, k, fn in rec.added if jid == job_id]
    assert len(found) == 1, [jid for jid, *_ in rec.added]
    args, kwargs, fn = found[0]
    assert args == ("cron",) and kwargs["minute"] == minute
    assert kwargs["max_instances"] == 1 and kwargs["coalesce"] is True
    assert getattr(fn, "__wrapped_job_id__", None) == job_id
    assert sched._JOB_RUN_DEADLINES[job_id] == deadline
    assert job_id in admin._RUNNABLE_JOB_IDS
    assert (job_id in admin._MANAGEABLE_JOB_IDS) is pausable
