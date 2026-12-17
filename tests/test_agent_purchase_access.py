"""Partner self-service go-live (migration 333): the table, the purchase gates that read it, and the job that fills it.

Through the real producers: the job runs over agents, portal memberships (db.auth_identity.upsert_membership) and
issuers (validated by db.agent_identity_issuers.normalize_registration, stored in the table's columns: its writer's
SQL is Postgres-only) written by their own writers; the JWKS is read through the
purchase-time verifier's fetch with only the network (pinned_fetch.fetch) replaced; the gates are the real
router.pilot_agents / agenpaz_eligibility.approved / _sandbox_link_agents over rows the real store wrote. What is
replaced: the sandbox's signed readiness call (a network call to another project) and, on SQLite, the sandbox link
lookup (its SQL is Postgres-only, migration 313).

One source for both engines: tests/test_agent_purchase_access_postgres.py runs it on Postgres.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from db import agent_purchase_access as store
from db.agent_purchase_access import CheckResult
from db.database import IS_POSTGRES, database
from services.payment_orchestration import purchase_access
from tests.agent_purchase_access_fixtures import reset_333

AGENT = "agent_golive_0001"
OTHER = "agent_golive_0002"
STAFF = "ops@pivota.test"
NOW = datetime(2026, 12, 17, 9, 0, tzinfo=timezone.utc)

ALL_OK = [CheckResult(n, "ok") for n in store.CHECKS[store.PRODUCTION]]
SANDBOX_OK = [CheckResult(n, "ok") for n in store.CHECKS[store.SANDBOX]]


def _with(results, name, reason):
    return [CheckResult(r.name, reason) if r.name == name else r for r in results]


@pytest.fixture(autouse=True)
async def _db(monkeypatch):
    if not database.is_connected:
        await database.connect()
    for name in (purchase_access.READ_ENABLED_ENV, "A2A_RAIL_PILOT_AGENT_IDS", "AGENPAZ_DYNAMIC_PURCHASE_AGENT_IDS",
                 "AGENT_PURCHASE_LINK_PILOT_AGENT_IDS", "PIVOTA_ENV"):
        monkeypatch.delenv(name, raising=False)
    purchase_access.reset_for_tests()
    await reset_333()
    try:
        yield
    finally:
        purchase_access.reset_for_tests()
        if IS_POSTGRES:
            await database.disconnect()


# --- the store: who may move a status where --------------------------------------------------------------------


async def test_production_all_passing_is_in_review_never_approved():
    assert await store.record_checks(AGENT, store.PRODUCTION, ALL_OK, now=NOW) == store.READY_FOR_REVIEW
    row = await store.get(AGENT, store.PRODUCTION)
    assert row["approved_by"] is None and row["approved_at"] is None
    assert [c["name"] for c in row["checks"]] == list(store.CHECKS[store.PRODUCTION])
    assert all(c["passed"] and c["reason"] == "ok" for c in row["checks"])
    assert await store.approved_agent_ids(store.PRODUCTION) == []


async def test_a_failing_check_moves_a_ready_agent_back_and_records_its_reason():
    await store.record_checks(AGENT, store.PRODUCTION, ALL_OK, now=NOW)
    status = await store.record_checks(AGENT, store.PRODUCTION,
                                       _with(ALL_OK, store.ISSUER_REGISTERED, "jwks_unreachable"), now=NOW)
    assert status == store.NOT_READY
    checks = {c["name"]: c for c in (await store.get(AGENT, store.PRODUCTION))["checks"]}
    assert checks[store.ISSUER_REGISTERED] == {**checks[store.ISSUER_REGISTERED], "passed": False,
                                               "reason": "jwks_unreachable"}


async def test_a_run_must_record_every_check_of_its_environment_once():
    with pytest.raises(ValueError):
        await store.record_checks(AGENT, store.PRODUCTION, ALL_OK[:3], now=NOW)
    with pytest.raises(ValueError):
        await store.record_checks(AGENT, store.SANDBOX, ALL_OK, now=NOW)
    with pytest.raises(ValueError):
        CheckResult(store.AGENT_ACTIVE_KEY, "https://jwks.example/keys")  # a code, never a value


async def test_staff_approve_needs_every_check_passing_on_a_fresh_run():
    with pytest.raises(store.NotFound):
        await store.approve(AGENT, by=STAFF, now=NOW)
    await store.record_checks(AGENT, store.PRODUCTION, _with(ALL_OK, store.SANDBOX_PURCHASE_COMPLETED,
                                                             "no_completed_purchase"), now=NOW)
    with pytest.raises(store.NotReady):
        await store.approve(AGENT, by=STAFF, now=NOW)
    await store.record_checks(AGENT, store.PRODUCTION, ALL_OK, now=NOW)
    with pytest.raises(store.NotReady):  # the run is older than a day
        await store.approve(AGENT, by=STAFF, now=NOW + store.APPROVE_MAX_CHECK_AGE + timedelta(minutes=1))
    with pytest.raises(ValueError):  # a staff decision names the staff login, never the job
        await store.approve(AGENT, by=store.AUTO_SANDBOX, now=NOW)
    row = await store.approve(AGENT, by=" Ops@Pivota.test ", now=NOW + timedelta(hours=1))
    assert (row["status"], row["approved_by"]) == (store.APPROVED, STAFF)
    assert row["approved_at"] == NOW + timedelta(hours=1)
    again = await store.approve(AGENT, by="someone.else@pivota.test", now=NOW + timedelta(hours=2))
    assert (again["approved_by"], again["approved_at"]) == (STAFF, NOW + timedelta(hours=1))  # the first is kept
    assert await store.approved_agent_ids(store.PRODUCTION) == [AGENT]


async def test_the_job_never_moves_a_staff_decision():
    await store.record_checks(AGENT, store.PRODUCTION, ALL_OK, now=NOW)
    await store.approve(AGENT, by=STAFF, now=NOW)
    failing = _with(ALL_OK, store.ISSUER_REGISTERED, "jwks_unreachable")
    assert await store.record_checks(AGENT, store.PRODUCTION, failing, now=NOW) == store.APPROVED
    row = await store.suspend(AGENT, by=STAFF, now=NOW + timedelta(minutes=5))
    assert (row["status"], row["suspended_by"]) == (store.SUSPENDED, STAFF)
    assert await store.record_checks(AGENT, store.PRODUCTION, ALL_OK, now=NOW) == store.SUSPENDED
    assert await store.approved_agent_ids(store.PRODUCTION) == []
    # Re-approval is the same staff action, on passing checks.
    assert (await store.approve(AGENT, by=STAFF, now=NOW + timedelta(minutes=10)))["status"] == store.APPROVED
    with pytest.raises(store.NotFound):
        await store.suspend(OTHER, by=STAFF, now=NOW)


async def test_the_table_refuses_an_automatic_production_approval():
    await store.record_checks(AGENT, store.PRODUCTION, ALL_OK, now=NOW)
    with pytest.raises(Exception) as caught:
        await database.execute(
            "UPDATE agent_purchase_access SET status = 'approved', approved_by = 'auto:sandbox', approved_at = :now "
            "WHERE agent_id = :agent_id AND environment = 'production'", {"agent_id": AGENT, "now": NOW})
    assert "check" in type(caught.value).__name__.lower() or "constraint" in str(caught.value).lower()
    assert (await store.get(AGENT, store.PRODUCTION))["status"] == store.READY_FOR_REVIEW


async def test_the_sandbox_approves_a_ready_agent_itself_and_takes_back_only_its_own_approval():
    assert await store.record_checks(AGENT, store.SANDBOX, SANDBOX_OK, now=NOW) == store.APPROVED
    row = await store.get(AGENT, store.SANDBOX)
    assert (row["approved_by"], row["approved_at"]) == (store.AUTO_SANDBOX, NOW)
    failing = _with(SANDBOX_OK, store.ISSUER_REGISTERED, "no_issuer")
    assert await store.record_checks(AGENT, store.SANDBOX, failing, now=NOW) == store.NOT_READY
    assert (await store.get(AGENT, store.SANDBOX))["approved_by"] is None
    await store.record_checks(AGENT, store.SANDBOX, SANDBOX_OK, now=NOW)
    await database.execute(
        "UPDATE agent_purchase_access SET status = 'suspended', suspended_by = :by, suspended_at = :now "
        "WHERE agent_id = :agent_id AND environment = 'sandbox'", {"by": STAFF, "now": NOW, "agent_id": AGENT})
    assert await store.record_checks(AGENT, store.SANDBOX, SANDBOX_OK, now=NOW) == store.SUSPENDED
    assert await store.record_checks(AGENT, store.SANDBOX, failing, now=NOW) == store.SUSPENDED


# --- the gates: env lists stay, the table adds -----------------------------------------------------------------


async def _approved_in_production(agent_id=AGENT):
    await store.record_checks(agent_id, store.PRODUCTION, ALL_OK, now=datetime.now(timezone.utc))
    await store.approve(agent_id, by=STAFF)


async def test_a_table_approval_opens_both_production_gates_only_with_the_read_switch_on(monkeypatch):
    from services.payment_orchestration import agenpaz_eligibility as agenpaz
    from services.payment_orchestration import router

    await _approved_in_production()
    await purchase_access.ensure_fresh()  # off: reads nothing
    assert AGENT not in router.pilot_agents() and not agenpaz.approved(AGENT)
    monkeypatch.setenv(purchase_access.READ_ENABLED_ENV, "true")
    assert AGENT not in router.pilot_agents(), "no snapshot yet: nothing but the env lists"
    await purchase_access.ensure_fresh()
    assert AGENT in router.pilot_agents() and agenpaz.approved(AGENT)
    assert OTHER not in router.pilot_agents() and not agenpaz.approved(OTHER)
    # The env lists stay the emergency override, as before.
    monkeypatch.setenv("A2A_RAIL_PILOT_AGENT_IDS", OTHER)
    monkeypatch.setenv("AGENPAZ_DYNAMIC_PURCHASE_AGENT_IDS", OTHER)
    assert {AGENT, OTHER} <= router.pilot_agents() and agenpaz.approved(OTHER) and agenpaz.approved(AGENT)
    # The read switch is the table's kill switch: off, only the env lists answer, at once.
    monkeypatch.setenv(purchase_access.READ_ENABLED_ENV, "off")
    assert AGENT not in router.pilot_agents() and not agenpaz.approved(AGENT) and agenpaz.approved(OTHER)


async def test_a_suspension_reaches_the_gates_at_the_next_refresh_and_an_old_snapshot_fails_closed(monkeypatch):
    from services.payment_orchestration import router

    monkeypatch.setenv(purchase_access.READ_ENABLED_ENV, "1")
    await _approved_in_production()
    clock = [1000.0]
    monkeypatch.setattr(purchase_access.time, "monotonic", lambda: clock[0])
    await purchase_access.ensure_fresh()
    assert AGENT in router.pilot_agents()
    await store.suspend(AGENT, by=STAFF)
    clock[0] += purchase_access.REFRESH_SECONDS - 1
    await purchase_access.ensure_fresh()  # still fresh: no read
    assert AGENT in router.pilot_agents()
    clock[0] += 2
    await purchase_access.ensure_fresh()
    assert AGENT not in router.pilot_agents()
    await store.approve(AGENT, by=STAFF)
    clock[0] += purchase_access.REFRESH_SECONDS + 1
    await purchase_access.ensure_fresh()
    assert AGENT in router.pilot_agents()

    async def broken():
        raise RuntimeError("database gone")

    monkeypatch.setattr(purchase_access, "_read", broken)
    clock[0] += purchase_access.REFRESH_SECONDS + 1
    await purchase_access.ensure_fresh()  # never raises; keeps the old snapshot while it is young enough
    assert AGENT in router.pilot_agents()
    clock[0] += purchase_access.MAX_AGE_SECONDS
    assert AGENT not in router.pilot_agents(), "a snapshot past its age is empty: fail closed to the env lists"


async def test_each_environment_reads_only_its_own_rows(monkeypatch):
    from routes import agent_commerce_purchases as door
    from services.payment_orchestration import router

    monkeypatch.setenv(purchase_access.READ_ENABLED_ENV, "1")
    await _approved_in_production(AGENT)
    await store.record_checks(OTHER, store.SANDBOX, SANDBOX_OK, now=NOW)
    await purchase_access.ensure_fresh()
    assert AGENT in router.pilot_agents() and OTHER not in router.pilot_agents()
    assert door._sandbox_link_agents() == frozenset(), "production never reads a sandbox approval"
    purchase_access.reset_for_tests()
    monkeypatch.setenv("PIVOTA_ENV", "sandbox")
    await purchase_access.ensure_fresh()
    assert door._sandbox_link_agents() == {OTHER}
    assert AGENT not in router.pilot_agents(), "the sandbox never reads a production approval"
    monkeypatch.setenv("AGENT_PURCHASE_LINK_PILOT_AGENT_IDS", "agent_listed")
    assert door._sandbox_link_agents() == {OTHER, "agent_listed"}


async def test_without_the_table_the_gates_are_the_env_lists(monkeypatch):
    from services.payment_orchestration import router
    from tests.agent_purchase_access_fixtures import drop_333

    monkeypatch.setenv(purchase_access.READ_ENABLED_ENV, "1")
    monkeypatch.setenv("A2A_RAIL_PILOT_AGENT_IDS", OTHER)
    await drop_333()
    await purchase_access.ensure_fresh()
    assert router.pilot_agents() == {OTHER}


# --- the job, over what the real writers wrote ------------------------------------------------------------------


JWKS = {"keys": [{"kty": "EC", "crv": "P-256", "kid": "k1", "x": "AAAA", "y": "BBBB"}]}


class FakeSandbox:
    """The sandbox's signed readiness answer (a call to another project), per sandbox agent."""

    def __init__(self):
        self.ready = {}
        self.calls = []
        self.fail = False

    async def readiness_get(self, *, sub, agent_id):
        from services import sandbox_provision_client as sandbox

        self.calls.append((sub, agent_id))
        if self.fail:
            raise sandbox.SandboxProvisionError(sandbox.SANDBOX_UNAVAILABLE)
        issuer, purchase = self.ready.get(agent_id, (False, False))
        return sandbox.Readiness(issuer_registered=issuer, test_purchase_completed=purchase)


@pytest.fixture
async def world(monkeypatch):
    """Agents, portal memberships and issuers through their own writers; the network replaced."""
    from sqlalchemy import create_engine

    import db.auth_identity as identity
    from db import agent_identity_issuers as issuers
    from db import sandbox_agent_links as links
    from db.database import sync_url
    from services import pinned_fetch
    from services import sandbox_provision_client as sandbox

    if IS_POSTGRES:
        pytest.skip("the job's fixtures build SQLite tables; Postgres runs the migration and the store")
    engine = create_engine(sync_url)
    try:
        for table in (identity.auth_identities, identity.auth_memberships):
            table.drop(engine, checkfirst=True)
            table.create(engine)
    finally:
        engine.dispose()
    await database.execute("DROP TABLE IF EXISTS agents")
    await database.execute(
        "CREATE TABLE agents (agent_id VARCHAR(50) PRIMARY KEY, agent_name TEXT, owner_email TEXT, is_active BOOLEAN,"
        " api_key TEXT, api_key_hash TEXT, created_at TEXT)")
    # The issuers table's own DDL is Postgres-only (TEXT[], BIGSERIAL): its SQLite spelling, the same columns.
    await database.execute("DROP TABLE IF EXISTS agent_identity_issuers")
    await database.execute(
        "CREATE TABLE agent_identity_issuers (id INTEGER PRIMARY KEY AUTOINCREMENT, agent_id TEXT NOT NULL,"
        " issuer TEXT NOT NULL, jwks_uri TEXT NOT NULL, audience TEXT NOT NULL, algs TEXT, authorized_party TEXT,"
        " required_scopes TEXT, status TEXT NOT NULL DEFAULT 'active', last_jwks_ok_at TEXT,"
        " created_at TEXT DEFAULT CURRENT_TIMESTAMP, updated_at TEXT DEFAULT CURRENT_TIMESTAMP)")

    fetched = []
    unreachable = set()

    async def fetch(url, *, refuse_prod_targets, deadline=None, max_bytes=None):
        fetched.append((url, refuse_prod_targets))
        if url in unreachable:
            raise pinned_fetch.PinnedFetchRefused("error")
        return json.dumps(JWKS).encode()

    monkeypatch.setattr(pinned_fetch, "fetch", fetch)
    fake = FakeSandbox()
    monkeypatch.setattr(sandbox, "client_from_env", lambda env=None: fake)
    linked = {}

    async def active_link_for_app(prod_agent_id, *, db=None):
        return linked.get(prod_agent_id)

    monkeypatch.setattr(links, "active_link_for_app", active_link_for_app)

    class World:
        pass

    w = World()
    w.fetched, w.unreachable, w.sandbox, w.linked = fetched, unreachable, fake, linked

    async def agent(agent_id, *, member=True, active=True, key="hash_live", issuer=True):
        await database.execute(
            "INSERT INTO agents (agent_id, agent_name, owner_email, is_active, api_key, api_key_hash) "
            "VALUES (:a, :n, :e, :act, NULL, :k)",
            {"a": agent_id, "n": "App " + agent_id[-4:], "e": f"{agent_id}@partner.test", "act": active, "k": key})
        if member:
            await identity.upsert_membership(email=f"{agent_id}@partner.test", membership_type="agent",
                                             role="owner", entity_id=agent_id)
        if issuer:
            reg = issuers.normalize_registration(
                {"issuer": f"https://id.partner.example/{agent_id}", "audience": "pivota",
                 "jwks_uri": f"https://id.partner.example/{agent_id}/jwks.json"}, resolve_host=False)
            # As the registration route stores it (the shape its validator returns), active.
            await database.execute(
                "INSERT INTO agent_identity_issuers (agent_id, issuer, jwks_uri, audience, algs, status) "
                "VALUES (:a, :i, :j, :aud, :algs, 'active')",
                {"a": agent_id, "i": reg.issuer, "j": reg.jwks_uri, "aud": reg.audience, "algs": json.dumps(reg.algs)})

    w.agent = agent
    yield w


def _on(monkeypatch):
    from jobs import agent_purchase_access_check as job

    monkeypatch.setenv(job.ENABLED_ENV, "true")
    return job


async def _statuses(environment=store.PRODUCTION):
    return {r["agent_id"]: (r["status"], {c["name"]: c["reason"] for c in r["checks"]})
            for r in await store.list_rows(environment)}


async def test_the_job_is_off_by_default_and_skips_until_333_is_applied(monkeypatch):
    from jobs import agent_purchase_access_check as job
    from tests.agent_purchase_access_fixtures import drop_333

    monkeypatch.delenv(job.ENABLED_ENV, raising=False)
    assert await job.run_agent_purchase_access_check() == {"skipped": "disabled"}
    monkeypatch.setenv(job.ENABLED_ENV, "1")
    await drop_333()
    assert await job.run_agent_purchase_access_check() == {"skipped": "no_table"}


async def test_the_job_checks_portal_owned_agents_and_moves_the_ready_one_to_review_only(world, monkeypatch):
    job = _on(monkeypatch)
    await world.agent("agent_ready_00000001")
    await world.agent("agent_nosbx_00000002")
    await world.agent("agent_nokey_00000003", key=None)
    await world.agent("agent_off_000000004", active=False)
    await world.agent("agent_noiss_00000005", issuer=False)
    await world.agent("agent_staff_00000006", member=False)  # made by staff, no portal owner: not listed
    world.linked["agent_ready_00000001"] = {"user_id": 41, "sandbox_agent_id": "agent_aaaaaaaaaaaaaaaa"}
    world.linked["agent_nosbx_00000002"] = {"user_id": 42, "sandbox_agent_id": "agent_bbbbbbbbbbbbbbbb"}
    world.sandbox.ready = {"agent_aaaaaaaaaaaaaaaa": (True, True), "agent_bbbbbbbbbbbbbbbb": (True, False)}

    result = await job.run_agent_purchase_access_check()
    assert result["environment"] == "production" and result["checked"] == 5 and result["errors"] == 0
    got = await _statuses()
    assert set(got) == {"agent_ready_00000001", "agent_nosbx_00000002", "agent_nokey_00000003",
                        "agent_off_000000004", "agent_noiss_00000005"}
    assert got["agent_ready_00000001"] == ("ready_for_review", dict.fromkeys(store.CHECKS["production"], "ok"))
    assert got["agent_nosbx_00000002"][0] == "not_ready"
    assert got["agent_nosbx_00000002"][1]["sandbox_purchase_completed"] == "no_completed_purchase"
    assert got["agent_nokey_00000003"][1]["agent_active_key"] == "no_live_key"
    assert got["agent_off_000000004"][1]["agent_active_key"] == "agent_inactive"
    assert got["agent_noiss_00000005"][1]["issuer_registered"] == "no_issuer"
    assert got["agent_noiss_00000005"][1]["sandbox_issuer"] == "sandbox_not_set_up"
    assert result.get("approved", 0) == 0 and await store.approved_agent_ids("production") == []
    # The JWKS was read now, in production's mode, through the verifier's fetch; the sandbox call was signed for
    # the link's portal user.
    assert ("https://id.partner.example/agent_ready_00000001/jwks.json", False) in world.fetched
    assert ("u:41", "agent_aaaaaaaaaaaaaaaa") in world.sandbox.calls


async def test_an_unreadable_jwks_or_a_silent_sandbox_is_a_reason_not_a_crash(world, monkeypatch):
    job = _on(monkeypatch)
    await world.agent("agent_ready_00000001")
    world.linked["agent_ready_00000001"] = {"user_id": 41, "sandbox_agent_id": "agent_aaaaaaaaaaaaaaaa"}
    world.unreachable.add("https://id.partner.example/agent_ready_00000001/jwks.json")
    world.sandbox.fail = True
    assert (await job.run_agent_purchase_access_check())["checked"] == 1
    _status, reasons = (await _statuses())["agent_ready_00000001"]
    assert reasons == {"agent_active_key": "ok", "issuer_registered": "jwks_unreachable",
                       "sandbox_issuer": "sandbox_unavailable", "sandbox_purchase_completed": "sandbox_unavailable"}


async def test_a_staff_approved_agent_stays_live_through_a_failing_run(world, monkeypatch):
    job = _on(monkeypatch)
    await world.agent("agent_ready_00000001")
    world.linked["agent_ready_00000001"] = {"user_id": 41, "sandbox_agent_id": "agent_aaaaaaaaaaaaaaaa"}
    world.sandbox.ready = {"agent_aaaaaaaaaaaaaaaa": (True, True)}
    await job.run_agent_purchase_access_check()
    await store.approve("agent_ready_00000001", by=STAFF)
    world.unreachable.add("https://id.partner.example/agent_ready_00000001/jwks.json")
    await job.run_agent_purchase_access_check()
    status, reasons = (await _statuses())["agent_ready_00000001"]
    assert status == "approved" and reasons["issuer_registered"] == "jwks_unreachable"


async def test_the_sandbox_job_approves_its_ready_agents_for_url_purchases(world, monkeypatch):
    from routes import agent_commerce_purchases as door

    job = _on(monkeypatch)
    monkeypatch.setenv("PIVOTA_ENV", "sandbox")
    await database.execute("DROP TABLE IF EXISTS sandbox_agent_owners")
    await database.execute("CREATE TABLE sandbox_agent_owners (agent_id VARCHAR(50) PRIMARY KEY, owner_ref TEXT)")
    for agent_id in ("agent_1111111111111111", "agent_2222222222222222"):
        await database.execute("INSERT INTO sandbox_agent_owners (agent_id, owner_ref) VALUES (:a, 'u:7')",
                               {"a": agent_id})
    await world.agent("agent_1111111111111111", member=False)
    await world.agent("agent_2222222222222222", member=False, issuer=False)
    await world.agent("agent_3333333333333333", member=False)  # hand-made: no provision owner, not listed
    result = await job.run_agent_purchase_access_check()
    assert result["environment"] == "sandbox" and result["checked"] == 2
    got = await _statuses(store.SANDBOX)
    assert got == {"agent_1111111111111111": ("approved", {"agent_active_key": "ok", "issuer_registered": "ok"}),
                   "agent_2222222222222222": ("not_ready", {"agent_active_key": "ok", "issuer_registered": "no_issuer"})}
    assert world.sandbox.calls == [] and all(mode is True for _url, mode in world.fetched)
    monkeypatch.setenv(purchase_access.READ_ENABLED_ENV, "1")
    await purchase_access.ensure_fresh()
    assert door._sandbox_link_agents() == {"agent_1111111111111111"}


async def test_the_job_checks_the_least_recently_checked_first_and_stops_starting_past_its_budget(world, monkeypatch):
    job = _on(monkeypatch)
    for i in range(3):
        await world.agent(f"agent_order_0000000{i}")
    await store.record_checks("agent_order_00000000", store.PRODUCTION, ALL_OK, now=NOW)
    ticks = iter([0.0, 0.0, job.RUN_BUDGET_SECONDS + 1, job.RUN_BUDGET_SECONDS + 2])
    result = await job.run_agent_purchase_access_check(now_monotonic=lambda: next(ticks))
    assert (result["checked"], result["not_started"]) == (1, 2)
    checked = {r["agent_id"] for r in await store.list_rows(store.PRODUCTION) if r["checked_at"] != NOW}
    assert checked == {"agent_order_00000001"}, "never-checked agents first, by id"


# --- wiring: the schedule, run-now, the sandbox guard --------------------------------------------------------


async def test_the_job_is_scheduled_outside_the_ddl_window_and_can_be_run_now(monkeypatch):
    import routes.admin_scheduler_jobs as admin
    import services.audit_scheduler as sched
    from jobs import agent_purchase_access_check as job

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
    assert args == ("cron",) and kwargs["minute"] == "2,17,47"
    assert kwargs["max_instances"] == 1 and kwargs["coalesce"] is True
    deadline = sched._JOB_RUN_DEADLINES[job.JOB_ID]
    # Every minute a run may still be running, a late start plus its whole deadline, stays outside :26-:44.
    busy = {(int(m) * 60 + s) // 60 % 60 for m in kwargs["minute"].split(",")
            for s in range(kwargs["misfire_grace_time"] + deadline + 1)}
    assert not busy & set(range(26, 45)), sorted(busy)
    assert job.RUN_BUDGET_SECONDS + job.PER_AGENT_SECONDS < deadline
    assert getattr(fn, "__wrapped_job_id__", None) == job.JOB_ID
    assert job.JOB_ID in admin._RUNNABLE_JOB_IDS


def test_the_sandbox_worker_may_run_the_job_and_turn_on_its_two_switches():
    from config import sandbox_guard as guard
    from jobs import agent_purchase_access_check as job

    assert job.JOB_ID in guard.SANDBOX_SCHEDULER_JOBS
    assert {job.ENABLED_ENV, purchase_access.READ_ENABLED_ENV} <= guard._FLAGS_ALLOWED_ON
    assert "AGENT_GO_LIVE_ROUTES_ENABLED" not in guard._FLAGS_ALLOWED_ON  # the partner's page is production's


def test_nothing_partners_are_never_asked_for_is_stored():
    """Open sellers and no stored buyer data: the table has no store, seller, product, URL, consent or buyer column."""
    from tests.agent_purchase_access_fixtures import ACCESS

    import re

    columns = re.findall(r"^\s+([a-z_]+) (?:VARCHAR|TIMESTAMPTZ|BOOLEAN)", ACCESS.read_text(), re.M)
    assert len(columns) == 16, columns
    for word in ("domain", "seller", "merchant", "product", "url", "consent", "email", "phone", "buyer", "jwks"):
        assert not [c for c in columns if word in c], word
