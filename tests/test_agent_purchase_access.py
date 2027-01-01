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
from tests.agent_purchase_access_fixtures import agents_table, put_agent, reset_333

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
                 "AGENT_PURCHASE_LINK_PILOT_AGENT_IDS", "PIVOTA_ENV", "AGENT_STARTER_CAPS_ENABLED"):
        monkeypatch.delenv(name, raising=False)
    purchase_access.reset_for_tests()
    await reset_333()
    # list_rows and the notices name the agent from `agents` (production's table; a gate database may have it).
    await agents_table()
    try:
        yield
    finally:
        purchase_access.reset_for_tests()
        if IS_POSTGRES:
            await database.disconnect()


# --- the store: who may move a status where --------------------------------------------------------------------


async def _history(agent_id=AGENT, environment=store.PRODUCTION):
    return [(e["event"], e["actor"], e["reason"]) for e in reversed(await store.events(agent_id, environment))]


async def test_production_all_passing_is_approved_automatically_and_recorded_once():
    assert await store.record_checks(AGENT, store.PRODUCTION, ALL_OK, now=NOW) == store.APPROVED
    row = await store.get(AGENT, store.PRODUCTION)
    assert (row["approved_by"], row["approved_at"]) == ("auto:checks", NOW)
    assert [c["name"] for c in row["checks"]] == list(store.CHECKS[store.PRODUCTION])
    assert all(c["passed"] and c["reason"] == "ok" for c in row["checks"])
    assert await store.approved_agent_ids(store.PRODUCTION) == [AGENT]
    assert await store.approved_agents(store.PRODUCTION) == {AGENT: True}, "a new approval starts with caps"
    assert await store.record_checks(AGENT, store.PRODUCTION, ALL_OK, now=NOW + timedelta(minutes=15)) == store.APPROVED
    assert await _history() == [("approved", "auto:checks", "checks_passed")], "one event per change, none per run"


# --- partner terms: the fifth check ------------------------------------------------------------------------------


REAL_V1 = "terms-2027-01"
REAL_V2 = "terms-2027-02"


@pytest.fixture
async def terms(monkeypatch):
    """Two real-looking versions beside the placeholder, and owners through the real membership writer."""
    from services import agent_partner_terms as partner_terms
    from tests.agent_purchase_access_fixtures import make_owner, owner_tables

    monkeypatch.setitem(partner_terms.TEXTS, REAL_V1, "Partner terms, first edition (test text).\n")
    monkeypatch.setitem(partner_terms.TEXTS, REAL_V2, "Partner terms, second edition (test text).\n")
    monkeypatch.delenv(partner_terms.VERSION_ENV, raising=False)
    await owner_tables()

    class T:
        pass

    t = T()
    t.module = partner_terms
    t.owner = await make_owner(AGENT, "owner-golive-0001@partner.test")
    t.stranger = await make_owner(OTHER, "owner-golive-0002@partner.test")

    def use(version):
        monkeypatch.setenv(partner_terms.VERSION_ENV, version)
        return partner_terms.current()

    t.use = use
    return t


async def _accept(agent_id, identity_id, version_terms):
    await store.record_acceptance(agent_id, identity_id, version_terms.version, version_terms.text_sha256,
                                  "Example Partner Ltd")


async def test_a_placeholder_never_satisfies_production_even_when_accepted(terms):
    from jobs import agent_purchase_access_check as job

    current = terms.module.current()
    assert (current.version, current.placeholder) == ("placeholder-2026-12-17", True), "the default is the placeholder"
    await _accept(AGENT, terms.owner, current)  # recorded, so the flow can be tried end to end ...
    check = await job.check_owner_terms(AGENT)
    assert (check.name, check.reason) == (store.OWNER_TERMS_ACCEPTED, "terms_placeholder")  # ... and opens nothing
    results = _with(ALL_OK, store.OWNER_TERMS_ACCEPTED, check.reason)
    assert await store.record_checks(AGENT, store.PRODUCTION, results, now=NOW) == store.NOT_READY
    assert await store.approved_agent_ids(store.PRODUCTION) == [] and await _history() == []
    terms.use("terms-not-in-this-build")  # a version with no text here is not offered either
    assert (await job.check_owner_terms(AGENT)).reason == "terms_placeholder"


async def test_only_a_current_owners_acceptance_of_exactly_these_terms_counts(terms, monkeypatch):
    from jobs import agent_purchase_access_check as job
    from tests.agent_purchase_access_fixtures import make_owner

    v1 = terms.use(REAL_V1)
    assert (await job.check_owner_terms(AGENT)).reason == "terms_not_accepted"
    await _accept(AGENT, terms.stranger, v1)  # another agent's owner: not this agent's
    await store.record_acceptance(AGENT, terms.owner, REAL_V1, "0" * 64, "Example Partner Ltd")  # other text, same version
    await _accept(AGENT, terms.owner, terms.module.current().__class__(REAL_V2, "x", terms.module.sha256("x")))
    assert (await job.check_owner_terms(AGENT)).reason == "terms_not_accepted"
    await _accept(AGENT, terms.owner, v1)
    assert (await job.check_owner_terms(AGENT)).reason == "ok"
    await make_owner(AGENT, "owner-golive-0001@partner.test", status="revoked")  # the owner lost the agent
    assert (await job.check_owner_terms(AGENT)).reason == "no_owner"
    with pytest.raises(ValueError):
        await store.record_acceptance(AGENT, terms.owner, REAL_V1, "not-a-hash", "Example Partner Ltd")
    with pytest.raises(ValueError):
        await store.record_acceptance(AGENT, "", REAL_V1, v1.text_sha256, "Example Partner Ltd")
    for name in ("", "   ", "x" * 201, "Example\nPartner", "Example\u202ePartner", "Example\u200bPartner", None):
        with pytest.raises(ValueError):
            await store.record_acceptance(AGENT, terms.owner, REAL_V1, v1.text_sha256, name)
    # N4: the same owner accepting the same terms for the same business again writes nothing; the first row stands.
    count = "SELECT COUNT(*) FROM agent_terms_acceptances"
    before = await database.fetch_val(count)
    again = await store.record_acceptance(AGENT, terms.owner, REAL_V1, v1.text_sha256, "Example Partner Ltd",
                                          now=NOW + timedelta(days=9))
    assert again["repeat"] is True and again["accepted_at"] != NOW + timedelta(days=9)
    assert await database.fetch_val(count) == before
    other = await store.record_acceptance(AGENT, terms.owner, REAL_V1, v1.text_sha256, "Example Partner Holdings Ltd")
    assert other["repeat"] is False and await database.fetch_val(count) == before + 1, "another business: a new row"


async def test_a_new_terms_version_takes_a_live_agent_back_to_not_ready_with_an_event_and_a_notice(terms):
    from jobs import agent_purchase_access_check as job
    from services import agent_go_live_notify as notify

    v1 = terms.use(REAL_V1)
    await _accept(AGENT, terms.owner, v1)
    run = _with(ALL_OK, store.OWNER_TERMS_ACCEPTED, (await job.check_owner_terms(AGENT)).reason)
    assert await store.record_checks(AGENT, store.PRODUCTION, run, now=NOW) == store.APPROVED
    await store.lift_caps(AGENT, now=NOW + timedelta(days=3))
    terms.use(REAL_V2)
    check = await job.check_owner_terms(AGENT)
    assert check.reason == "terms_not_accepted", "a new version voids the old acceptance"
    run = _with(ALL_OK, store.OWNER_TERMS_ACCEPTED, check.reason)
    assert await store.record_checks(AGENT, store.PRODUCTION, run, now=NOW + timedelta(days=4)) == store.NOT_READY
    row = await store.get(AGENT, store.PRODUCTION)
    assert (row["approved_by"], row["caps_lifted_at"]) == (None, NOW + timedelta(days=3)), "its caps lift is kept"
    assert (await _history())[-1] == ("unapproved", "auto:checks", "terms_changed")
    notice = notify.build_notice((await store.pending_notices(store.PRODUCTION))[-1], store.PRODUCTION)
    assert notice["event"] == "agent.go_live.unapproved" and notice["reason"] == "terms_changed"
    # Another failing check never un-approves production: only the terms do.
    await _accept(AGENT, terms.owner, terms.module.current())
    assert await store.record_checks(AGENT, store.PRODUCTION, ALL_OK, now=NOW + timedelta(days=5)) == store.APPROVED
    failing = _with(ALL_OK, store.ISSUER_REGISTERED, "jwks_unreachable")
    assert await store.record_checks(AGENT, store.PRODUCTION, failing, now=NOW + timedelta(days=6)) == store.APPROVED


async def test_a_failing_check_records_its_reason_and_a_live_production_agent_stays_live():
    status = await store.record_checks(AGENT, store.PRODUCTION,
                                       _with(ALL_OK, store.ISSUER_REGISTERED, "jwks_unreachable"), now=NOW)
    assert status == store.NOT_READY
    checks = {c["name"]: c for c in (await store.get(AGENT, store.PRODUCTION))["checks"]}
    assert checks[store.ISSUER_REGISTERED] == {**checks[store.ISSUER_REGISTERED], "passed": False,
                                               "reason": "jwks_unreachable"}
    await store.record_checks(AGENT, store.PRODUCTION, ALL_OK, now=NOW)
    failing = _with(ALL_OK, store.ISSUER_REGISTERED, "jwks_unreachable")
    assert await store.record_checks(AGENT, store.PRODUCTION, failing, now=NOW) == store.APPROVED
    assert await _history() == [("approved", "auto:checks", "checks_passed")]


CHANCE = "agent_e20b4b3d56563d4f"
CHANCE_OK = [CheckResult(name, "ok") for name in ("agent_active_key", "issuer_registered", "owner_terms_accepted")]


async def test_only_chance_in_production_can_submit_three_checks(monkeypatch):
    monkeypatch.setenv("K_SERVICE", "worker")
    monkeypatch.delenv("RAILWAY_ENVIRONMENT", raising=False)
    monkeypatch.delenv("RAILWAY_ENVIRONMENT_NAME", raising=False)
    for platform in ("", "prod-typo", "staging", "sandbox", "test"):
        monkeypatch.setenv("PIVOTA_ENV", platform)
        with pytest.raises(ValueError):
            await store.record_checks(CHANCE, store.PRODUCTION, CHANCE_OK)
    monkeypatch.setenv("PIVOTA_ENV", "production")
    for agent in (OTHER, CHANCE.upper(), CHANCE + "0", CHANCE[:-1] + "e", "Chance AI"):
        with pytest.raises(ValueError):
            await store.record_checks(agent, store.PRODUCTION, CHANCE_OK)
    for invalid in (CHANCE_OK[:-1], CHANCE_OK + CHANCE_OK[:1], ALL_OK, SANDBOX_OK):
        with pytest.raises(ValueError):
            await store.record_checks(CHANCE, store.PRODUCTION, invalid)
    assert await store.record_checks(CHANCE, store.SANDBOX, SANDBOX_OK) == store.APPROVED
    assert await store.approved_agents(store.PRODUCTION) == {}


async def test_chance_needs_all_remaining_checks_and_is_subject_to_caps_and_suspension(monkeypatch):
    from services import agent_go_live_notify
    from services.payment_orchestration import agenpaz_eligibility, starter_caps

    monkeypatch.setenv("PIVOTA_ENV", "production")
    monkeypatch.setenv(purchase_access.READ_ENABLED_ENV, "1")
    monkeypatch.setenv(starter_caps.ENABLED_ENV, "1")
    for name, reason in ((store.AGENT_ACTIVE_KEY, "no_live_key"), (store.ISSUER_REGISTERED, "jwks_unreachable"),
                         (store.OWNER_TERMS_ACCEPTED, "check_failed"), (store.OWNER_TERMS_ACCEPTED, "no_owner"),
                         (store.OWNER_TERMS_ACCEPTED, "terms_placeholder")):
        assert await store.record_checks(CHANCE, store.PRODUCTION, _with(CHANCE_OK, name, reason)) == store.NOT_READY
    assert await _history(CHANCE) == []
    assert await store.record_checks(CHANCE, store.PRODUCTION, CHANCE_OK) == store.APPROVED
    await purchase_access.ensure_fresh()
    assert agenpaz_eligibility.approved(CHANCE) and starter_caps.applies(CHANCE)
    [event] = await store.events(CHANCE, store.PRODUCTION)
    assert event["actor"] == "auto:checks" and event["detail"] == "sandbox_waived=2"
    notice = agent_go_live_notify.build_notice({**event, "agent_id": CHANCE}, store.PRODUCTION)
    assert "sandbox checks waived" in notice["text"] and notice["counts"] is None
    await store.suspend(CHANCE, by=STAFF)
    assert await store.record_checks(CHANCE, store.PRODUCTION, CHANCE_OK) == store.SUSPENDED
    purchase_access.reset_for_tests()
    await purchase_access.ensure_fresh()
    assert not agenpaz_eligibility.approved(CHANCE)


async def test_chance_skips_sandbox_io_and_still_requires_current_owner_terms(world, monkeypatch):
    from services import agent_partner_terms as terms
    from tests.agent_purchase_access_fixtures import make_owner

    job = _on(monkeypatch)
    await world.agent(CHANCE)
    await world.agent(OTHER, key="second_live_key")
    owner = await make_owner(CHANCE, f"{CHANCE}@partner.test")
    monkeypatch.setenv("PIVOTA_ENV", "production")
    monkeypatch.setenv(terms.VERSION_ENV, terms.TERMS_2026_12_18_VERSION)
    calls = []
    original = job.check_sandbox

    async def observed(agent_id):
        calls.append(agent_id)
        return await original(agent_id)

    monkeypatch.setattr(job, "check_sandbox", observed)
    await job.run_agent_purchase_access_check()
    status, checks = (await _statuses())[CHANCE]
    assert status == "not_ready" and checks == {"agent_active_key": "ok", "issuer_registered": "ok",
                                                "owner_terms_accepted": "terms_not_accepted"}
    await _accept(CHANCE, owner, terms.current())
    await job.run_agent_purchase_access_check()
    assert await store.approved_agent_ids(store.PRODUCTION) == [CHANCE]
    monkeypatch.setenv(terms.VERSION_ENV, terms.TERMS_2026_12_17_VERSION)
    await job.run_agent_purchase_access_check()
    assert (await _statuses())[CHANCE][0] == "not_ready"
    assert (await _history(CHANCE))[-1] == ("unapproved", "auto:checks", "terms_changed")
    assert calls == [OTHER] * 3


async def test_a_run_must_record_every_check_of_its_environment_once():
    with pytest.raises(ValueError):
        await store.record_checks(AGENT, store.PRODUCTION, ALL_OK[:4], now=NOW)
    with pytest.raises(ValueError):
        await store.record_checks(AGENT, store.SANDBOX, ALL_OK, now=NOW)
    with pytest.raises(ValueError):
        CheckResult(store.AGENT_ACTIVE_KEY, "https://jwks.example/keys")  # a code, never a value


async def test_a_suspension_by_staff_or_signal_holds_until_staff_lift_it_and_the_job_re_approves():
    await store.record_checks(AGENT, store.PRODUCTION, ALL_OK, now=NOW)
    row = await store.suspend(AGENT, by=" Ops@Pivota.test ", now=NOW + timedelta(minutes=5))
    assert (row["status"], row["suspended_by"], row["suspend_reason"]) == (store.SUSPENDED, STAFF, "staff")
    again = await store.suspend(AGENT, by=store.AUTO_SIGNALS, reason="refusal_spike", now=NOW + timedelta(hours=1))
    assert (again["suspended_by"], again["suspend_reason"]) == (STAFF, "staff"), "the first suspension is kept"
    assert await store.record_checks(AGENT, store.PRODUCTION, ALL_OK, now=NOW) == store.SUSPENDED
    assert await store.approved_agent_ids(store.PRODUCTION) == []
    lifted = await store.lift_suspension(AGENT, by="Lead@Pivota.test", now=NOW + timedelta(hours=2))
    assert (lifted["status"], lifted["suspended_by"], lifted["approved_by"]) == (store.NOT_READY, None, None)
    with pytest.raises(store.NotSuspended):
        await store.lift_suspension(AGENT, by="lead@pivota.test")
    assert await store.record_checks(AGENT, store.PRODUCTION, ALL_OK, now=NOW + timedelta(hours=3)) == store.APPROVED
    await store.suspend(AGENT, by=store.AUTO_SIGNALS, reason="outcome_unknown_spike", now=NOW + timedelta(hours=4))
    assert await _history() == [
        ("approved", "auto:checks", "checks_passed"), ("suspended", STAFF, "staff"),
        ("suspension_lifted", "lead@pivota.test", "staff"), ("approved", "auto:checks", "checks_passed"),
        ("suspended", "auto:signals", "outcome_unknown_spike")]
    with pytest.raises(store.NotFound):
        await store.suspend(OTHER, by=STAFF, now=NOW)
    for by, reason in ((STAFF, "refusal_spike"), (store.AUTO_SIGNALS, "staff"), ("auto:checks", "staff"),
                       (STAFF, "made_up")):
        with pytest.raises(ValueError):
            await store.suspend(AGENT, by=by, reason=reason)
    with pytest.raises(ValueError):  # a lift names the staff login, never the job
        await store.lift_suspension(AGENT, by=store.AUTO_SIGNALS)


async def test_the_table_refuses_any_approver_but_the_automatic_one_of_its_environment():
    await store.record_checks(AGENT, store.PRODUCTION, _with(ALL_OK, store.OWNER_TERMS_ACCEPTED,
                                                             "terms_placeholder"), now=NOW)
    for approver in (STAFF, "auto:sandbox"):
        with pytest.raises(Exception) as caught:
            await database.execute(
                "UPDATE agent_purchase_access SET status = 'approved', approved_by = :by, approved_at = :now "
                "WHERE agent_id = :agent_id AND environment = 'production'",
                {"agent_id": AGENT, "now": NOW, "by": approver})
        assert "check" in type(caught.value).__name__.lower() or "constraint" in str(caught.value).lower()
    assert (await store.get(AGENT, store.PRODUCTION))["status"] == store.NOT_READY


async def test_the_sandbox_approves_a_ready_agent_itself_and_takes_it_back_when_a_check_fails():
    assert await store.record_checks(AGENT, store.SANDBOX, SANDBOX_OK, now=NOW) == store.APPROVED
    row = await store.get(AGENT, store.SANDBOX)
    assert (row["approved_by"], row["approved_at"]) == (store.AUTO_SANDBOX, NOW)
    failing = _with(SANDBOX_OK, store.ISSUER_REGISTERED, "no_issuer")
    assert await store.record_checks(AGENT, store.SANDBOX, failing, now=NOW) == store.NOT_READY
    assert (await store.get(AGENT, store.SANDBOX))["approved_by"] is None
    await store.record_checks(AGENT, store.SANDBOX, SANDBOX_OK, now=NOW)
    await store.suspend(AGENT, store.SANDBOX, by=STAFF, now=NOW)
    assert await store.record_checks(AGENT, store.SANDBOX, SANDBOX_OK, now=NOW) == store.SUSPENDED
    assert await store.record_checks(AGENT, store.SANDBOX, failing, now=NOW) == store.SUSPENDED
    assert [e for e, _a, _r in await _history(AGENT, store.SANDBOX)] == [
        "approved", "unapproved", "approved", "suspended"]


async def test_caps_lift_once_on_an_approved_agent_and_notices_follow_a_cursor():
    assert not await store.lift_caps(AGENT, now=NOW), "no row"
    await store.record_checks(AGENT, store.PRODUCTION, ALL_OK, now=NOW)
    assert await store.lift_caps(AGENT, now=NOW + timedelta(days=1))
    assert not await store.lift_caps(AGENT, now=NOW + timedelta(days=2))
    assert await store.approved_agents(store.PRODUCTION) == {AGENT: False}
    pending = await store.pending_notices(store.PRODUCTION)
    assert [(e["agent_id"], e["event"]) for e in pending] == [(AGENT, "approved"), (AGENT, "caps_lifted")]
    await store.mark_notified(AGENT, store.PRODUCTION, pending[0]["event_id"])
    assert [e["event"] for e in await store.pending_notices(store.PRODUCTION)] == ["caps_lifted"]
    await store.mark_notified(AGENT, store.PRODUCTION, pending[0]["event_id"])  # never moves back
    await store.mark_notified(AGENT, store.PRODUCTION, pending[1]["event_id"])
    assert await store.pending_notices(store.PRODUCTION) == []


# --- the gates: env lists stay, the table adds -----------------------------------------------------------------


async def _approved_in_production(agent_id=AGENT):
    assert await store.record_checks(agent_id, store.PRODUCTION, ALL_OK,
                                     now=datetime.now(timezone.utc)) == store.APPROVED


async def _refresh():
    """ensure_fresh, the background refresh it started, then the NEXT request's ensure_fresh: each request's gates
    read the view its own ensure_fresh pinned, so the snapshot a refresh leaves is read by the request after it."""
    await purchase_access.ensure_fresh()
    if purchase_access._task is not None:
        await purchase_access._task
    await purchase_access.ensure_fresh()


async def test_a_table_approval_opens_both_production_gates_only_with_the_read_switch_on(monkeypatch):
    from services.payment_orchestration import agenpaz_eligibility as agenpaz
    from services.payment_orchestration import router

    await _approved_in_production()
    await _refresh()  # off: reads nothing
    assert AGENT not in router.pilot_agents() and not agenpaz.approved(AGENT)
    monkeypatch.setenv(purchase_access.READ_ENABLED_ENV, "true")
    assert AGENT not in router.pilot_agents(), "no snapshot yet: nothing but the env lists"
    await _refresh()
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
    monkeypatch.setattr(purchase_access, "_clock", lambda: clock[0])
    await _refresh()
    assert AGENT in router.pilot_agents()
    await store.suspend(AGENT, by=STAFF)
    clock[0] += purchase_access.REFRESH_SECONDS - 1
    await _refresh()  # still fresh: no read
    assert AGENT in router.pilot_agents()
    clock[0] += 2
    await _refresh()
    assert AGENT not in router.pilot_agents()
    await store.lift_suspension(AGENT, by=STAFF)
    await _approved_in_production()
    clock[0] += purchase_access.REFRESH_SECONDS + 1
    await _refresh()
    assert AGENT in router.pilot_agents()

    async def broken():
        raise RuntimeError("database gone")

    monkeypatch.setattr(purchase_access, "_read", broken)
    clock[0] += purchase_access.REFRESH_SECONDS + 1
    await _refresh()  # never raises; keeps the old snapshot while it is young enough
    assert AGENT in router.pilot_agents()
    clock[0] += purchase_access.MAX_AGE_SECONDS
    await purchase_access.ensure_fresh()  # the next request
    assert AGENT not in router.pilot_agents(), "a snapshot past its age is empty: fail closed to the env lists"


async def test_a_slow_read_never_holds_a_request_that_has_a_usable_snapshot(monkeypatch):
    """Controller condition 5: the refresh is one background task with a server-side statement timeout; a request
    with a usable snapshot never waits for it, and one with none waits at most READ_WAIT_SECONDS."""
    import asyncio

    from services.payment_orchestration import router

    monkeypatch.setenv(purchase_access.READ_ENABLED_ENV, "1")
    await _approved_in_production()
    clock = [1000.0]
    monkeypatch.setattr(purchase_access, "_clock", lambda: clock[0])
    await _refresh()
    release = asyncio.Event()
    reads = []

    async def slow():
        reads.append(1)
        await release.wait()
        return {}

    monkeypatch.setattr(purchase_access, "_read", slow)
    clock[0] += purchase_access.REFRESH_SECONDS + 1
    await asyncio.wait_for(purchase_access.ensure_fresh(), 0.5)  # returns at once: the snapshot is usable
    await asyncio.wait_for(purchase_access.ensure_fresh(), 0.5)
    await asyncio.sleep(0)
    assert reads == [1], "one refresh in flight per process"
    assert AGENT in router.pilot_agents()
    clock[0] += purchase_access.MAX_AGE_SECONDS
    monkeypatch.setattr(purchase_access, "READ_WAIT_SECONDS", 0.05)
    await asyncio.wait_for(purchase_access.ensure_fresh(), 0.5)  # no usable snapshot: a bounded wait, no raise
    await purchase_access.ensure_fresh()  # wait_for ran it in a task of its own: this request's own call pins
    assert AGENT not in router.pilot_agents()
    release.set()
    await purchase_access._task
    assert reads == [1]


async def test_the_refresh_bounds_its_read_on_the_server(monkeypatch):
    """The read runs in a transaction whose statement_timeout the server enforces (never a client cancel)."""
    import inspect

    source = inspect.getsource(purchase_access._read)
    assert "SET LOCAL statement_timeout" in source and "database.transaction()" in source
    assert "wait_for(asyncio.shield(" in inspect.getsource(purchase_access._ensure_fresh)
    assert "_own_task(_refresh())" in inspect.getsource(purchase_access._ensure_fresh)
    assert "context=contextvars.Context()" in inspect.getsource(purchase_access._own_task)


async def test_each_environment_reads_only_its_own_rows(monkeypatch):
    from routes import agent_commerce_purchases as door
    from services.payment_orchestration import router

    monkeypatch.setenv(purchase_access.READ_ENABLED_ENV, "1")
    await _approved_in_production(AGENT)
    await store.record_checks(OTHER, store.SANDBOX, SANDBOX_OK, now=NOW)
    await _refresh()
    assert AGENT in router.pilot_agents() and OTHER not in router.pilot_agents()
    assert door._sandbox_link_agents() == frozenset(), "production never reads a sandbox approval"
    purchase_access.reset_for_tests()
    monkeypatch.setenv("PIVOTA_ENV", "sandbox")
    await _refresh()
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
    await _refresh()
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
    await agents_table()  # empty, in the model's own shape (a later file reuses it)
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
        await put_agent(agent_id, "App " + agent_id[-4:], owner_email=f"{agent_id}@partner.test", active=active,
                        key_hash=key)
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


def _terms_recorded(monkeypatch, job):
    """Stands in for the partner-terms record that does not exist yet (design gap 1): the check answers ok."""
    async def accepted(agent_id):
        return CheckResult(store.OWNER_TERMS_ACCEPTED, "ok")

    monkeypatch.setattr(job, "check_owner_terms", accepted)


async def test_the_job_checks_portal_owned_agents_and_approves_the_ready_one_once_terms_are_recorded(world, monkeypatch):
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
    # The terms in force are the placeholder: every other check passes, and it is NOT approved.
    assert got["agent_ready_00000001"] == ("not_ready", {**dict.fromkeys(store.CHECKS["production"], "ok"),
                                                         "owner_terms_accepted": "terms_placeholder"})
    assert got["agent_nosbx_00000002"][1]["sandbox_purchase_completed"] == "no_completed_purchase"
    assert got["agent_nokey_00000003"][1]["agent_active_key"] == "no_live_key"
    assert got["agent_off_000000004"][1]["agent_active_key"] == "agent_inactive"
    assert got["agent_noiss_00000005"][1]["issuer_registered"] == "no_issuer"
    assert got["agent_noiss_00000005"][1]["sandbox_issuer"] == "sandbox_not_set_up"
    assert await store.approved_agent_ids("production") == []
    # The JWKS was read now, in production's mode, through the verifier's fetch; the sandbox call was signed for
    # the link's portal user.
    assert ("https://id.partner.example/agent_ready_00000001/jwks.json", False) in world.fetched
    assert ("u:41", "agent_aaaaaaaaaaaaaaaa") in world.sandbox.calls

    _terms_recorded(monkeypatch, job)
    result = await job.run_agent_purchase_access_check()
    assert result.get("approved") == 1 and await store.approved_agent_ids("production") == ["agent_ready_00000001"]
    row = await store.get("agent_ready_00000001", store.PRODUCTION)
    assert row["approved_by"] == "auto:checks"


async def test_an_unreadable_jwks_or_a_silent_sandbox_is_a_reason_not_a_crash(world, monkeypatch):
    job = _on(monkeypatch)
    await world.agent("agent_ready_00000001")
    world.linked["agent_ready_00000001"] = {"user_id": 41, "sandbox_agent_id": "agent_aaaaaaaaaaaaaaaa"}
    world.unreachable.add("https://id.partner.example/agent_ready_00000001/jwks.json")
    world.sandbox.fail = True
    assert (await job.run_agent_purchase_access_check())["checked"] == 1
    _status, reasons = (await _statuses())["agent_ready_00000001"]
    assert reasons == {"agent_active_key": "ok", "issuer_registered": "jwks_unreachable",
                       "sandbox_issuer": "sandbox_unavailable", "sandbox_purchase_completed": "sandbox_unavailable",
                       "owner_terms_accepted": "terms_placeholder"}


async def test_an_approved_agent_stays_live_through_a_failing_run(world, monkeypatch):
    job = _on(monkeypatch)
    _terms_recorded(monkeypatch, job)
    await world.agent("agent_ready_00000001")
    world.linked["agent_ready_00000001"] = {"user_id": 41, "sandbox_agent_id": "agent_aaaaaaaaaaaaaaaa"}
    world.sandbox.ready = {"agent_aaaaaaaaaaaaaaaa": (True, True)}
    await job.run_agent_purchase_access_check()
    world.unreachable.add("https://id.partner.example/agent_ready_00000001/jwks.json")
    await job.run_agent_purchase_access_check()
    status, reasons = (await _statuses())["agent_ready_00000001"]
    assert status == "approved" and reasons["issuer_registered"] == "jwks_unreachable"


# --- the job's passes: signals, caps, notices, over rail rows the real ledger wrote ------------------------------


@pytest.fixture
async def rails(monkeypatch):
    """a2a_rail_purchases through its own schema heal and writer, on both engines. The worker's later writes (state,
    codes) are set directly: that is what the worker leaves on a row, and the passes read only those columns."""
    from db import a2a_rail_ledger as a2a

    await a2a.ensure_a2a_rail_schema()
    await database.execute("DELETE FROM a2a_rail_purchases")

    async def purchase(agent_id, *, state="opened", code=None, refusal=None, at, price=2000, currency="USD", qty=1):
        row = await a2a.create_purchase(
            agent_id=agent_id, agent_user_ref_hash="h" * 64, merchant_domain="shop.example",
            checkout_url="https://shop.example/cart/1:1", currency=currency, our_price_minor=price, quantity=qty,
            consent_version="terms-2026-10")
        await database.execute(
            "UPDATE a2a_rail_purchases SET state = :state, last_error_code = :code, refusal_reason = :refusal, "
            "created_at = :at WHERE id = :id",
            {"state": state, "code": code, "refusal": refusal, "at": at, "id": row["id"]})
        return row["id"]

    return purchase


async def test_signals_suspend_an_approved_agent_and_only_rows_since_its_approval_count(rails, monkeypatch):
    from jobs import agent_purchase_access_check as job

    now = datetime.now(timezone.utc).replace(microsecond=0)
    approved_at = now - timedelta(hours=3)
    for agent_id in (AGENT, OTHER, "agent_golive_0003", "agent_golive_0004"):
        await store.record_checks(agent_id, store.PRODUCTION, ALL_OK, now=approved_at)
    for _ in range(3):  # three unknown outcomes since approval: suspended
        await rails(AGENT, state="paying", code="outcome_unknown:worker_error", at=now - timedelta(hours=1))
    for _ in range(3):  # the same, but BEFORE this approval: never counts again
        await rails(OTHER, state="paying", code="outcome_unknown:worker_error", at=approved_at - timedelta(hours=1))
    for _ in range(9):  # nine excluded-seller attempts: buyers paste such links; under the threshold
        await rails("agent_golive_0003", state="refused", refusal="seller_excluded", at=now - timedelta(minutes=30))
    for _ in range(9):  # nine refusals and nine completions: under both refusal thresholds
        await rails("agent_golive_0004", state="failed", at=now - timedelta(minutes=30))
        await rails("agent_golive_0004", state="completed", at=now - timedelta(minutes=30))
    assert await job.suspend_on_signals(now=now) == 1
    got = {r["agent_id"]: (r["status"], r["suspend_reason"]) for r in await store.list_rows(store.PRODUCTION)}
    assert got == {AGENT: ("suspended", "outcome_unknown_spike"), OTHER: ("approved", None),
                   "agent_golive_0003": ("approved", None), "agent_golive_0004": ("approved", None)}
    first = (await store.events(AGENT, store.PRODUCTION))[0]
    assert (first["actor"], first["detail"]) == ("auto:signals", "rows=3 refused=0 unknown=3 excluded=0")
    await rails("agent_golive_0003", state="failed", code="seller_excluded", at=now - timedelta(minutes=5))
    await rails("agent_golive_0004", state="refused", at=now - timedelta(minutes=5))
    for _ in range(11):  # 10 excluded of 21 rows is under half: not the agent's pattern
        await rails("agent_golive_0003", state="completed", at=now - timedelta(minutes=5))
    assert await job.suspend_on_signals(now=now) == 1
    assert (await store.get("agent_golive_0004", store.PRODUCTION))["suspend_reason"] == "refusal_spike"
    assert (await store.get("agent_golive_0003", store.PRODUCTION))["status"] == "approved"
    await store.lift_suspension(AGENT, by=STAFF)


async def test_excluded_seller_attempts_suspend_only_at_ten_and_half_of_the_agents_rows(rails):
    from jobs import agent_purchase_access_check as job
    from services import agent_go_live_notify as notify

    now = datetime.now(timezone.utc).replace(microsecond=0)
    await store.record_checks(AGENT, store.PRODUCTION, ALL_OK, now=now - timedelta(hours=2))
    for _ in range(10):
        await rails(AGENT, state="refused", refusal="seller_excluded", at=now - timedelta(minutes=30))
    for _ in range(10):
        await rails(AGENT, state="completed", at=now - timedelta(minutes=30))
    assert await job.suspend_on_signals(now=now) == 1
    row = await store.get(AGENT, store.PRODUCTION)
    assert row["suspend_reason"] == "excluded_seller_attempts", "named before the refusal spike it also is"
    [notice] = [notify.build_notice(e, store.PRODUCTION) for e in await store.pending_notices(store.PRODUCTION)
                if e["event"] == "suspended"]
    assert notice["counts"] == "rows=20 refused=10 unknown=0 excluded=10"
    assert "reason excluded_seller_attempts · last 24 h: rows=20 refused=10 unknown=0 excluded=10" in notice["text"]


async def test_a_signal_on_an_env_listed_agent_is_recorded_and_its_notice_says_it_is_still_admitted(
        rails, monkeypatch):
    """S2: A2A_RAIL_PILOT_AGENT_IDS admits the agent whatever its row says. The suspension is still written (the status
    logic is unchanged); its event, notice and log say it has no effect while the list names the agent."""
    from jobs import agent_purchase_access_check as job
    from services import agent_go_live_notify as notify

    logged = []
    monkeypatch.setattr(job.pivota_logger, "warning", lambda msg, *args: logged.append(msg % args))
    now = datetime.now(timezone.utc).replace(microsecond=0)
    for agent_id in (AGENT, OTHER):
        await store.record_checks(agent_id, store.PRODUCTION, ALL_OK, now=now - timedelta(hours=2))
        for _ in range(3):
            await rails(agent_id, state="paying", code="outcome_unknown:worker_error", at=now - timedelta(hours=1))
    monkeypatch.setenv("A2A_RAIL_PILOT_AGENT_IDS", AGENT)
    assert await job.suspend_on_signals(now=now) == 2
    assert {a: (await store.get(a, store.PRODUCTION))["status"] for a in (AGENT, OTHER)} == {
        AGENT: "suspended", OTHER: "suspended"}
    details = {a: e["detail"] for a in (AGENT, OTHER) for e in await store.events(a, store.PRODUCTION)
               if e["event"] == "suspended"}
    assert details == {AGENT: "rows=3 refused=0 unknown=3 excluded=0 env_listed=1",
                       OTHER: "rows=3 refused=0 unknown=3 excluded=0"}
    assert all(len(d) <= 120 for d in details.values()), "the events' detail column is VARCHAR(120)"
    notices = {e["agent_id"]: notify.build_notice(e, store.PRODUCTION)
               for e in await store.pending_notices(store.PRODUCTION) if e["event"] == "suspended"}
    listed, plain = notices[AGENT], notices[OTHER]
    assert "suspended in the table, but still on the env list (A2A_RAIL_PILOT_AGENT_IDS), so it is still admitted" in (
        listed["text"])
    assert listed["still_admitted_by_env_list"] is True and listed["counts"] == "rows=3 refused=0 unknown=3 excluded=0"
    assert "still admitted" not in plain["text"] and plain["still_admitted_by_env_list"] is False
    assert [m for m in logged if "still admitted by A2A_RAIL_PILOT_AGENT_IDS" in m] == [
        f"{job.SUMMARY_PREFIX}agent suspended on signal but still admitted by A2A_RAIL_PILOT_AGENT_IDS agent={AGENT} "
        "reason=outcome_unknown_spike rows=3 refused=0 unknown=3 excluded=0"]


def test_a_partner_chosen_agent_name_cannot_mention_or_link_in_slack():
    """N5: the agent's name is the partner's own text: Slack's control characters are escaped."""
    from services import agent_go_live_notify as notify

    event = {"agent_id": AGENT, "agent_name": "<!channel> & <https://evil.example|Pivota>", "event": "approved",
             "actor": "auto:checks", "reason": "checks_passed", "detail": None}
    notice = notify.build_notice(event, store.PRODUCTION)
    assert "<!channel>" not in notice["text"] and "<https://" not in notice["text"]
    assert "&lt;!channel&gt; &amp; &lt;https://evil.example|Pivota&gt;" in notice["text"]
    assert notice["agent_name"] == "&lt;!channel&gt; &amp; &lt;https://evil.example|Pivota&gt;"


async def test_starter_caps_lift_after_enough_completed_purchases_since_approval(rails, monkeypatch):
    from jobs import agent_purchase_access_check as job

    monkeypatch.setenv("AGENT_STARTER_CAPS_LIFT_AFTER_CLEAN_ORDERS", "3")
    now = datetime.now(timezone.utc).replace(microsecond=0)
    await store.record_checks(AGENT, store.PRODUCTION, ALL_OK, now=now - timedelta(days=2))
    await rails(AGENT, state="completed", at=now - timedelta(days=3))  # before approval: not counted
    for _ in range(2):
        await rails(AGENT, state="completed", at=now - timedelta(days=1))
    await rails(AGENT, state="failed", at=now - timedelta(days=1))
    assert await job.lift_starter_caps(now=now) == 0
    await rails(AGENT, state="completed", at=now - timedelta(hours=1))
    assert await job.lift_starter_caps(now=now) == 1
    assert await store.approved_agents(store.PRODUCTION) == {AGENT: False}
    assert await job.lift_starter_caps(now=now) == 0


async def test_starter_caps_refuse_a_capped_agent_past_its_day_and_never_touch_anyone_else(rails, monkeypatch):
    from services.payment_orchestration import starter_caps
    from services.reap_agentic_purchase import PurchaseRefused

    monkeypatch.setenv(purchase_access.READ_ENABLED_ENV, "1")
    monkeypatch.setenv(starter_caps.ENABLED_ENV, "true")
    monkeypatch.setenv(starter_caps.ORDERS_ENV, "3")
    monkeypatch.setenv(starter_caps.SPEND_ENV, "USD:10000, cad:15000")
    now = datetime.now(timezone.utc).replace(microsecond=0)
    await _approved_in_production(AGENT)
    await _refresh()
    assert starter_caps.applies(AGENT) and not starter_caps.applies(OTHER)
    await starter_caps.enforce(OTHER, unit_minor=10 ** 9, quantity=9, currency="JPY")  # not capped: no read at all
    yesterday = starter_caps._day_start(now) - timedelta(minutes=1)
    for _ in range(5):  # yesterday's orders never count
        await rails(AGENT, state="completed", at=yesterday, price=9000)
    await rails(AGENT, state="refused", at=now, price=9000)  # never charged: not counted
    await rails(AGENT, state="paying", at=now, price=3000, qty=2)
    assert await starter_caps.usage_today(AGENT, "USD") == {"orders": 1, "spend_minor": 6000}
    await starter_caps.enforce(AGENT, unit_minor=4000, quantity=1, currency="usd")  # 10000: at the cap, allowed
    with pytest.raises(PurchaseRefused) as caught:
        await starter_caps.enforce(AGENT, unit_minor=2001, quantity=2, currency="USD")
    assert caught.value.args[0] == starter_caps.REFUSAL
    with pytest.raises(PurchaseRefused):  # a currency with no cap entry is refused for a capped agent
        await starter_caps.enforce(AGENT, unit_minor=1, quantity=1, currency="JPY")
    await starter_caps.enforce(AGENT, unit_minor=1000, quantity=1, currency="CAD")
    await rails(AGENT, state="completed", at=now, price=100, currency="CAD")
    await rails(AGENT, state="opened", at=now, price=100, currency="CAD")
    with pytest.raises(PurchaseRefused):  # the fourth order today, whatever the currency
        await starter_caps.enforce(AGENT, unit_minor=1, quantity=1, currency="CAD")
    monkeypatch.setenv("AGENPAZ_DYNAMIC_PURCHASE_AGENT_IDS", AGENT)  # another list: still capped (S4)
    with pytest.raises(PurchaseRefused):
        await starter_caps.enforce(AGENT, unit_minor=1, quantity=1, currency="CAD")
    monkeypatch.delenv("AGENPAZ_DYNAMIC_PURCHASE_AGENT_IDS")
    monkeypatch.setenv("A2A_RAIL_PILOT_AGENT_IDS", AGENT)  # the list that admits it to the rail by itself: not capped
    await starter_caps.enforce(AGENT, unit_minor=1, quantity=1, currency="CAD")
    monkeypatch.delenv("A2A_RAIL_PILOT_AGENT_IDS")
    with monkeypatch.context() as m:
        m.setattr(purchase_access, "current_environment", lambda: store.SANDBOX)
        assert not starter_caps.applies(AGENT), "the sandbox is never capped"
    await store.lift_caps(AGENT)
    purchase_access.reset_for_tests()
    await _refresh()
    assert not starter_caps.applies(AGENT), "lifted caps reach the gate at the next refresh"


async def test_with_the_caps_switch_off_nothing_is_refused_and_nothing_is_read(rails, monkeypatch):
    """Peng 12-17: the caps ship OFF (AGENT_STARTER_CAPS_ENABLED). Off, a starter agent far past every cap is never
    refused, and neither check reads the database or takes the lock."""
    from services.payment_orchestration import starter_caps
    from services.reap_agentic_purchase import PurchaseRefused

    monkeypatch.setenv(purchase_access.READ_ENABLED_ENV, "1")
    monkeypatch.setenv(starter_caps.ORDERS_ENV, "1")
    now = datetime.now(timezone.utc).replace(microsecond=0)
    await _approved_in_production()
    await _refresh()
    for _ in range(3):
        await rails(AGENT, state="completed", at=now, price=10 ** 6)
    assert purchase_access.starter(AGENT), "approved, caps not lifted: a starter agent"
    for off in (None, "", "0", "false", "off", "no", "enabled"):
        if off is None:
            monkeypatch.delenv(starter_caps.ENABLED_ENV, raising=False)
        else:
            monkeypatch.setenv(starter_caps.ENABLED_ENV, off)
        assert not starter_caps.enabled() and not starter_caps.applies(AGENT), off
    reads = []

    class NoDb:
        def __getattr__(self, name):
            reads.append(name)
            raise AssertionError(f"the database was used: {name}")

    async def no_usage(*args, **kwargs):
        reads.append("usage_today")
        raise AssertionError("usage read with the switch off")

    with monkeypatch.context() as m:
        m.setattr(starter_caps, "usage_today", no_usage)
        m.setattr(starter_caps, "database", NoDb())
        for currency in ("USD", "JPY"):  # JPY has no cap entry: refused when on, nothing when off
            await starter_caps.enforce(AGENT, unit_minor=10 ** 9, quantity=9, currency=currency)
            await starter_caps.recheck_at_write(AGENT, unit_minor=10 ** 9, quantity=9, currency=currency)
    assert reads == []
    monkeypatch.setenv(starter_caps.ENABLED_ENV, "true")  # on: today's behaviour, the same agent is refused
    with pytest.raises(PurchaseRefused):
        await starter_caps.enforce(AGENT, unit_minor=1, quantity=1, currency="USD")


def test_starter_cap_settings_fall_back_to_their_defaults_never_to_no_cap(monkeypatch):
    from services.payment_orchestration import starter_caps

    for name, value in ((starter_caps.ORDERS_ENV, "0"), (starter_caps.SPEND_ENV, "usd=5"),
                        (starter_caps.LIFT_ENV, "-3")):
        monkeypatch.setenv(name, value)
    caps = starter_caps.settings()
    assert caps.orders_per_day == 10 and caps.lift_after_clean_orders == 20
    assert dict(caps.spend_per_day_minor) == {"USD": 50000, "CAD": 70000, "SGD": 70000, "AUD": 75000}


async def test_notices_go_out_oldest_first_and_a_refused_send_is_retried_next_run(monkeypatch):
    from jobs import agent_purchase_access_check as job
    from services import agent_go_live_notify as notify

    await store.record_checks(AGENT, store.PRODUCTION, ALL_OK, now=NOW)
    await store.suspend(AGENT, by=STAFF, now=NOW + timedelta(minutes=1))
    monkeypatch.delenv("AGENT_GO_LIVE_NOTIFY_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("AGENT_REGISTRATION_NOTIFY_WEBHOOK_URL", raising=False)
    assert await job.send_notices(store.PRODUCTION) == 0, "no channel: nothing sent, the history keeps it"
    monkeypatch.setenv("AGENT_REGISTRATION_NOTIFY_WEBHOOK_URL", "https://hooks.example/ops")
    sent, accept = [], [False]

    async def send(event, environment):
        sent.append(notify.build_notice(event, environment))
        return accept[0]

    monkeypatch.setattr(notify, "send", send)
    assert await job.send_notices(store.PRODUCTION) == 0 and len(sent) == 1
    accept[0] = True
    assert await job.send_notices(store.PRODUCTION) == 2
    assert [n["event"] for n in sent[1:]] == ["agent.go_live.approved", "agent.go_live.suspended"]
    assert sent[2]["actor"] == "staff" and STAFF not in json.dumps(sent), "never a staff email in a notice"
    assert "approved for purchases automatically" in sent[1]["text"] and AGENT in sent[1]["text"]
    assert await job.send_notices(store.PRODUCTION) == 0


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
    await _refresh()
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
    """Open sellers and no stored buyer data: no table has a store, seller, product, URL, consent or buyer column."""
    from tests.agent_purchase_access_fixtures import ACCESS

    import re

    columns = re.findall(r"^\s+([a-z0-9_]+) (?:VARCHAR|TIMESTAMPTZ|BOOLEAN|BIGINT)", ACCESS.read_text(), re.M)
    assert len(columns) == 34, columns  # the acceptances name a portal identity_id, never an email
    for word in ("domain", "seller", "merchant", "product", "url", "consent", "email", "phone", "buyer", "jwks"):
        assert not [c for c in columns if word in c], word


# --- controller review r3: B2, S1, S2, S3, S6 --------------------------------------------------------------------


async def test_the_refresh_reads_on_its_own_connection_never_the_requests(monkeypatch):
    """B2: `databases` keeps a request's connection in a context variable; the refresh runs in an EMPTY context, so
    its transaction and its SET LOCAL statement_timeout never land on the request's connection (a request inside a
    transaction of its own keeps it, unbounded and usable)."""
    from services.payment_orchestration import router

    monkeypatch.setenv(purchase_access.READ_ENABLED_ENV, "1")
    await _approved_in_production()
    seen = {}
    real = store.approved_agents

    async def spy(environment, *args, **kwargs):
        seen["connection"] = database.connection()
        if IS_POSTGRES:
            seen["timeout"] = await database.fetch_val("SHOW statement_timeout")
        return await real(environment, *args, **kwargs)

    monkeypatch.setattr(store, "approved_agents", spy)
    async with database.transaction():  # the request, in a transaction of its own (prepare's is one)
        request_connection = database.connection()
        before = await database.fetch_val("SHOW statement_timeout") if IS_POSTGRES else None
        await purchase_access.ensure_fresh()  # no snapshot yet: waits (bounded) for the refresh
        assert "connection" in seen and seen["connection"] is not request_connection
        if IS_POSTGRES:
            assert seen["timeout"] == "1500ms", "the refresh's own bound, on its own connection"
            assert await database.fetch_val("SHOW statement_timeout") == before, "never on the request's"
        assert await database.fetch_val("SELECT 1") == 1, "the request's transaction is untouched"
    assert AGENT in router.pilot_agents()


async def test_one_request_reads_one_view_even_across_the_age_boundary(monkeypatch):
    """S1: the A2A gate's admission and the caps' "capped?" come from the view this request's ensure_fresh pinned, so
    a snapshot ageing out between them cannot admit an agent and then skip its caps."""
    import contextvars

    from services.payment_orchestration import router, starter_caps

    monkeypatch.setenv(purchase_access.READ_ENABLED_ENV, "1")
    monkeypatch.setenv(starter_caps.ENABLED_ENV, "true")
    await _approved_in_production()
    clock = [1000.0]
    monkeypatch.setattr(purchase_access, "_clock", lambda: clock[0])
    await _refresh()
    clock[0] += purchase_access.MAX_AGE_SECONDS + 1  # ages out mid-request, between the two gates
    assert AGENT in router.pilot_agents() and starter_caps.applies(AGENT), "admitted AND capped, one view"
    unpinned = contextvars.Context()  # a caller with no ensure_fresh of its own (a job) judges at the moment
    assert unpinned.run(lambda: AGENT in router.pilot_agents() or starter_caps.applies(AGENT)) is False
    monkeypatch.setenv(purchase_access.READ_ENABLED_ENV, "off")
    assert AGENT not in router.pilot_agents() and not starter_caps.applies(AGENT), "the kill switch beats the pin"


@pytest.mark.parametrize("agent", [AGENT, CHANCE])
async def test_a_check_over_budget_is_recorded_as_check_failed_and_never_cancelled(monkeypatch, agent):
    """S2: the run records every check `check_failed` (so the agent goes to the back of the queue), and leaves the
    checks' task to finish on its own connection rather than cancelling it mid-query."""
    import asyncio

    from jobs import agent_purchase_access_check as job

    monkeypatch.setenv(job.ENABLED_ENV, "1")
    monkeypatch.setattr(job, "PER_AGENT_SECONDS", 0.05)
    monkeypatch.setenv("PIVOTA_ENV", "production")
    release, finished = asyncio.Event(), []

    async def slow(agent_id, environment):
        await release.wait()
        finished.append(agent_id)
        return ALL_OK

    async def candidates(environment):
        return [agent]

    monkeypatch.setattr(job, "checks_for", slow)
    monkeypatch.setattr(job, "_candidates", candidates)
    result = await job.run_agent_purchase_access_check()
    assert (result["timed_out"], result["checked"]) == (1, 1)
    row = await store.get(agent, store.PRODUCTION)
    assert row["status"] == store.NOT_READY and row["checked_at"] is not None
    assert len(row["checks"]) == (3 if agent == CHANCE else 5)
    assert {c["reason"] for c in row["checks"]} == {"check_failed"}
    assert len(job._STRAGGLERS) == 1 and finished == [], "not cancelled: still running"
    release.set()
    for _ in range(20):
        await asyncio.sleep(0)
    assert finished == [agent] and not job._STRAGGLERS, "it finished on its own; its result was dropped"
    assert (await store.get(agent, store.PRODUCTION))["status"] == store.NOT_READY


async def test_an_approved_agent_whose_owner_left_is_still_checked_and_goes_back_to_not_ready(terms):
    """S3: approved rows are candidates whatever their owner, and no owner un-approves (`owner_left`)."""
    from jobs import agent_purchase_access_check as job
    from tests.agent_purchase_access_fixtures import make_owner

    for agent_id in (AGENT, OTHER):
        await put_agent(agent_id)
    v1 = terms.use(REAL_V1)
    await _accept(AGENT, terms.owner, v1)
    run = _with(ALL_OK, store.OWNER_TERMS_ACCEPTED, (await job.check_owner_terms(AGENT)).reason)
    assert await store.record_checks(AGENT, store.PRODUCTION, run, now=NOW) == store.APPROVED
    await make_owner(AGENT, "owner-golive-0001@partner.test", status="revoked")
    assert AGENT in await job._candidates(store.PRODUCTION), "approved: re-checked whatever its owner"
    check = await job.check_owner_terms(AGENT)
    assert check.reason == "no_owner"
    run = _with(ALL_OK, store.OWNER_TERMS_ACCEPTED, check.reason)
    assert await store.record_checks(AGENT, store.PRODUCTION, run, now=NOW + timedelta(hours=1)) == store.NOT_READY
    assert (await _history())[-1] == ("unapproved", "auto:checks", "owner_left")
    assert AGENT not in await job._candidates(store.PRODUCTION), "no longer approved, no owner: not a candidate"


async def test_the_owner_who_accepted_leaving_while_another_owner_remains_is_named_owner_left(terms):
    """The terms did not change; the owner who accepted them left, and the owner who remains has not accepted. The agent
    goes back to not_ready as before, and the event and notice say owner_left, not terms_changed. The stored check
    reason stays terms_not_accepted (what the remaining owner must do). A version change is still terms_changed.
    Its own agent and owners, revoked at the end: a Postgres run keeps memberships between tests."""
    from jobs import agent_purchase_access_check as job
    from services import agent_go_live_notify as notify
    from tests.agent_purchase_access_fixtures import make_owner

    agent = "agent_golive_0009"
    emails = ("owner-golive-0004@partner.test", "owner-golive-0005@partner.test")

    def run_with(check):
        return [check if r.name == store.OWNER_TERMS_ACCEPTED else r for r in ALL_OK]

    first, second = [await make_owner(agent, e) for e in emails]
    try:
        v1 = terms.use(REAL_V1)
        await _accept(agent, first, v1)
        check = await job.check_owner_terms(agent)
        assert (check.reason, check.accepter_left) == ("ok", False)
        assert await store.record_checks(agent, store.PRODUCTION, run_with(check), now=NOW) == store.APPROVED
        await make_owner(agent, emails[0], status="revoked")  # the accepter left; `second` remains
        check = await job.check_owner_terms(agent)
        assert (check.reason, check.accepter_left) == ("terms_not_accepted", True)
        assert await store.record_checks(agent, store.PRODUCTION, run_with(check),
                                         now=NOW + timedelta(hours=1)) == store.NOT_READY
        assert (await _history(agent))[-1] == ("unapproved", "auto:checks", "owner_left")
        stored = {c["name"]: c["reason"] for c in (await store.get(agent, store.PRODUCTION))["checks"]}
        assert stored[store.OWNER_TERMS_ACCEPTED] == "terms_not_accepted", "what the remaining owner must do"
        [notice] = [notify.build_notice(e, store.PRODUCTION) for e in await store.pending_notices(store.PRODUCTION)
                    if e["agent_id"] == agent and e["event"] == "unapproved"]
        assert (notice["event"], notice["reason"]) == ("agent.go_live.unapproved", "owner_left")
        # The remaining owner accepts: approved again. Then a new version nobody accepted: terms_changed.
        await _accept(agent, second, v1)
        check = await job.check_owner_terms(agent)
        assert (check.reason, check.accepter_left) == ("ok", False)
        assert await store.record_checks(agent, store.PRODUCTION, run_with(check),
                                         now=NOW + timedelta(hours=2)) == store.APPROVED
        terms.use(REAL_V2)
        check = await job.check_owner_terms(agent)
        assert (check.reason, check.accepter_left) == ("terms_not_accepted", False)
        assert await store.record_checks(agent, store.PRODUCTION, run_with(check),
                                         now=NOW + timedelta(hours=3)) == store.NOT_READY
        assert (await _history(agent))[-1] == ("unapproved", "auto:checks", "terms_changed")
    finally:
        for e in emails:
            await make_owner(agent, e, status="revoked")


def test_accepter_left_belongs_only_to_a_terms_check_without_a_current_owners_acceptance():
    assert store.CheckResult(store.OWNER_TERMS_ACCEPTED, "terms_not_accepted", accepter_left=True).accepter_left
    for name, reason in ((store.OWNER_TERMS_ACCEPTED, "ok"), (store.OWNER_TERMS_ACCEPTED, "no_owner"),
                         (store.ISSUER_REGISTERED, "terms_not_accepted")):
        with pytest.raises(ValueError):
            store.CheckResult(name, reason, accepter_left=True)


async def test_the_caps_are_counted_again_at_the_write_and_bound_only_their_own_reads(rails, monkeypatch):
    """S6 (and the usage read's own statement_timeout): the recount inside the write's transaction refuses what the
    rows committed since the first check used up, and any bound it took is put back for the rest of the write."""
    from services.payment_orchestration import starter_caps
    from services.reap_agentic_purchase import PurchaseRefused

    monkeypatch.setenv(purchase_access.READ_ENABLED_ENV, "1")
    monkeypatch.setenv(starter_caps.ENABLED_ENV, "true")
    monkeypatch.setenv(starter_caps.ORDERS_ENV, "2")
    now = datetime.now(timezone.utc).replace(microsecond=0)
    await _approved_in_production()
    await _refresh()
    seen = []
    real_usage = starter_caps.usage_today

    async def usage(*args, **kwargs):
        if IS_POSTGRES:
            seen.append(await database.fetch_val("SHOW statement_timeout"))
        return await real_usage(*args, **kwargs)

    monkeypatch.setattr(starter_caps, "usage_today", usage)
    await starter_caps.enforce(AGENT, unit_minor=100, quantity=1, currency="USD")  # first check: 0 used
    await rails(AGENT, state="opened", at=now)  # meanwhile, two parallel creates committed
    await rails(AGENT, state="opened", at=now)
    async with database.transaction():
        before = (await database.fetch_val("SHOW statement_timeout"),
                  await database.fetch_val("SHOW lock_timeout")) if IS_POSTGRES else None
        with pytest.raises(PurchaseRefused) as caught:
            await starter_caps.recheck_at_write(AGENT, unit_minor=100, quantity=1, currency="USD")
        assert caught.value.args[0] == starter_caps.REFUSAL
    async with database.transaction():
        await starter_caps.recheck_at_write(OTHER, unit_minor=100, quantity=1, currency="USD")  # not capped: nothing
        if IS_POSTGRES:
            after = (await database.fetch_val("SHOW statement_timeout"), await database.fetch_val("SHOW lock_timeout"))
            assert after == before
    if IS_POSTGRES:
        assert seen == ["1500ms", "1500ms"], "each usage read under its own statement_timeout"


@pytest.mark.skipif(not IS_POSTGRES, reason="the per-agent advisory lock is Postgres's")
async def test_parallel_creates_for_one_agent_queue_on_its_lock_and_only_the_cap_opens(rails, monkeypatch):
    """S6: five buyers of one starter agent at once, cap 2: all pass the first check; at the write they queue on the
    agent's advisory lock, each recounting what the ones before it committed, and exactly two open."""
    import asyncio
    import contextvars

    from db import a2a_rail_ledger as a2a
    from services.payment_orchestration import starter_caps
    from services.reap_agentic_purchase import PurchaseRefused

    monkeypatch.setenv(purchase_access.READ_ENABLED_ENV, "1")
    monkeypatch.setenv(starter_caps.ENABLED_ENV, "true")
    monkeypatch.setenv(starter_caps.ORDERS_ENV, "2")
    await _approved_in_production()
    await _refresh()

    async def write(i):
        await starter_caps.enforce(AGENT, unit_minor=100, quantity=1, currency="USD")  # all five pass here
        await gate.wait()
        try:
            async with database.transaction():
                await starter_caps.recheck_at_write(AGENT, unit_minor=100, quantity=1, currency="USD")
                await asyncio.sleep(0.05)  # the rest of the write, the lock held
                await a2a.create_purchase(
                    agent_id=AGENT, agent_user_ref_hash="h" * 64, merchant_domain="shop.example",
                    checkout_url=f"https://shop.example/cart/{i}:1", currency="USD", our_price_minor=100, quantity=1,
                    consent_version="terms-2026-10")
            return "opened"
        except PurchaseRefused:
            return "refused"

    gate = asyncio.Event()
    loop = asyncio.get_running_loop()
    tasks = [loop.create_task(write(i), context=contextvars.Context()) for i in range(5)]  # five requests
    await asyncio.sleep(0.2)
    gate.set()
    results = await asyncio.gather(*tasks)
    assert sorted(results) == ["opened", "opened", "refused", "refused", "refused"]
    assert (await starter_caps.usage_today(AGENT, "USD"))["orders"] == 2


async def test_the_link_lanes_gate_every_basket_and_selection_open_asks_follows_the_table(monkeypatch):
    """routes/agent_commerce_purchases._link_prepare_enabled: the gate the basket door asks at create and the basket
    placing job asks again before each store opens (and the product-link lane's prepare). Approved in the table:
    open; suspended: closed at the next refresh; lifted (back to not_ready): still closed until re-approved."""
    from routes import agent_commerce_purchases as door
    from services.payment_orchestration import router

    monkeypatch.setenv(purchase_access.READ_ENABLED_ENV, "1")
    monkeypatch.setenv(door._PREPARE_ENABLED, "1")
    monkeypatch.setattr(router, "is_enabled", lambda: True)
    monkeypatch.setattr(door.purchases, "is_enabled", lambda: True)
    monkeypatch.setattr(router, "a2a_create_dials_on", lambda: True)
    await _refresh()
    assert not door._link_prepare_enabled(AGENT), "not approved: closed"
    await _approved_in_production()
    purchase_access.reset_for_tests()  # the snapshot above is still fresh: start the next one now
    await _refresh()
    assert door._link_prepare_enabled(AGENT) and not door._link_prepare_enabled(OTHER)
    await store.suspend(AGENT, by=STAFF)
    purchase_access.reset_for_tests()
    await _refresh()
    assert not door._link_prepare_enabled(AGENT), "suspended: closed"
    await store.lift_suspension(AGENT, by=STAFF)
    purchase_access.reset_for_tests()
    await _refresh()
    assert not door._link_prepare_enabled(AGENT), "lifted is not approved"


async def test_the_shadow_report_says_per_agent_and_day_what_the_caps_would_have_refused(rails, monkeypatch):
    """Peng 12-17: caps off, watch two weeks of data. services/payment_orchestration/starter_caps_report.py reads the
    rail tables only and replays the caps' own rule per agent and UTC day."""
    from services.payment_orchestration import starter_caps, starter_caps_report

    monkeypatch.setenv(starter_caps.ORDERS_ENV, "2")
    monkeypatch.setenv(starter_caps.SPEND_ENV, "USD:5000,CAD:1000")
    day = datetime(2026, 12, 18, tzinfo=timezone.utc)
    await _approved_in_production(AGENT)
    await rails(AGENT, state="completed", at=day - timedelta(minutes=5), price=9000)  # the day before: its own day
    await rails(AGENT, state="completed", at=day + timedelta(hours=1), price=2000)
    await rails(AGENT, state="refused", refusal="seller_excluded", at=day + timedelta(hours=2), price=100)
    await rails(AGENT, state="paying", at=day + timedelta(hours=3), price=1500, qty=2)  # 5000 USD: at the cap
    await rails(AGENT, state="completed", at=day + timedelta(hours=4), price=10)  # a third order: orders
    await rails(AGENT, state="opened", at=day + timedelta(hours=5), price=10, currency="JPY")  # no cap entry
    await rails(AGENT, state="completed", at=day + timedelta(hours=6), price=1200, currency="CAD")  # over CAD's cap
    await rails(OTHER, state="failed", code="checkout_declined", at=day + timedelta(hours=1), price=700)
    before = await database.fetch_val("SELECT COUNT(*) FROM a2a_rail_purchases")

    got = await starter_caps_report.report(day, day + timedelta(days=1))

    assert await database.fetch_val("SELECT COUNT(*) FROM a2a_rail_purchases") == before, "read-only"
    assert [(r["agent_id"], r["day"]) for r in got] == [(AGENT, "2026-12-18"), (OTHER, "2026-12-18")], \
        "the day before is outside the window"
    mine, other = got
    assert (mine["created"], mine["completed"]) == (6, 3)
    assert mine["spend_minor"] == {"CAD": 1200, "JPY": 10, "USD": 5010}, "item prices of rows that may charge"
    assert mine["refusals"] == {"seller_excluded": 1}
    assert mine["would_refuse"] == {"orders": 2, "spend": 0, "no_cap_currency": 1}, \
        "the 3rd and 4th charging orders (USD 10, CAD 1200) pass the count of 2; JPY has no cap"
    assert mine["would_refuse_spend_minor"] == {"CAD": 1200, "JPY": 10, "USD": 10}
    assert mine["capped_if_on"] is True
    assert (other["created"], other["completed"], other["refusals"], other["spend_minor"]) == (
        1, 0, {"checkout_declined": 1}, {})
    assert other["capped_if_on"] is False, "not approved by the table"
    monkeypatch.setenv("A2A_RAIL_PILOT_AGENT_IDS", AGENT)
    assert (await starter_caps_report.report(day, day + timedelta(days=1)))[0]["capped_if_on"] is False


async def test_go_live_worker_verifies_portal_and_bound_link(world, monkeypatch):
    from fastapi import HTTPException
    from starlette.requests import Request
    from routes.agent_go_live import worker_sandbox_readiness
    from services import go_live_readiness as bridge
    from utils import gateway_oidc_auth as oidc

    job = _on(monkeypatch)
    agent = "agent_ready_00000001"
    target = "agent_aaaaaaaaaaaaaaaa"
    world.linked[agent] = {"user_id": 41, "sandbox_agent_id": target}
    world.sandbox.ready = {target: (True, True)}
    monkeypatch.setenv("PIVOTA_ENV", "production")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "pivota-prod")
    monkeypatch.setenv("K_SERVICE", "web")
    monkeypatch.setenv("PORTAL_SANDBOX_PROVISION_ENABLED", "true")
    def request(token):
        return Request({"type": "http", "headers": [(b"authorization", b"Bearer " + token)]})

    with pytest.raises(HTTPException) as denied:
        await worker_sandbox_readiness(agent, request(b"invalid"))
    assert denied.value.status_code == 403
    assert not world.sandbox.calls

    def verify(token, *, audience, allowed):
        assert token == "test" and audience == bridge.AUDIENCE and allowed == {bridge.WORKER}
        return {"email": bridge.WORKER}

    monkeypatch.setattr(oidc, "verify_google_service_identity", verify)
    data = await worker_sandbox_readiness(agent, request(b"test"))
    assert world.sandbox.calls == [("u:41", target)]
    monkeypatch.setenv("K_SERVICE", "worker")
    monkeypatch.setattr(bridge, "_token", lambda: "test")

    async def post(self, url, *, headers):
        assert url == bridge.AUDIENCE + "/" + agent and headers == {"Authorization": "Bearer test"}
        return bridge.httpx.Response(200, json=data)

    monkeypatch.setattr(bridge.httpx.AsyncClient, "post", post)
    assert [r.reason for r in await job.check_sandbox(agent)] == ["ok", "ok"]
    for key, value in (("issuer_registered", "true"), ("sandbox_agent_id", "other")):
        with monkeypatch.context() as patch:
            patch.setitem(data, key, value)
            assert [r.reason for r in await job.check_sandbox(agent)] == ["sandbox_unavailable"] * 2
