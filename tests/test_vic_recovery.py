"""The recovery job (jobs/vic_recovery) end to end on the hosted path, with no buyer present: the real lifecycle,
ledger (322), broker + journal (324) and Token API client; only the provider is faked (tests/test_evonet_vic_hosted
answers as the testing host did on 2026-12-16). The job reads; it never claims, writes or revokes."""
from __future__ import annotations

import json
import secrets

import pytest

import jobs.vic_recovery as job
from db import vic_provider_journal as store
from services.payment_orchestration import evonet_vic as adapter, evonet_vic_token_client as tokens
from services.payment_orchestration import vic_broker, vic_hosted, vic_lifecycle as vic
from services.payment_orchestration.vic_provider import Request
from tests.test_evonet_vic import trial  # noqa: F401
from tests.test_accounts_saved_card_review import case, ev, isolated_db  # noqa: F401
from tests.test_evonet_vic_hosted import _PATH, _granted, hosted, service  # noqa: F401
from tests.test_vic_approval import vic_keys  # noqa: F401
from tests.test_vic_review_binding import _second_review, visa  # noqa: F401


class Log:
    def __init__(self):
        self.lines = []

    def info(self, fmt, *args):
        self.lines.append(("info", fmt % args))

    def error(self, fmt, *args):
        self.lines.append(("error", fmt % args))


@pytest.fixture
def run(monkeypatch, case):  # noqa: F811
    """Run the job as if `later` seconds had passed since the rows were written."""
    log = Log()
    monkeypatch.setattr(job, "pivota_logger", log)
    monkeypatch.setattr(job.money_alerts, "logger", log)
    monkeypatch.setenv(job.ENABLED_ENV, "1")

    async def go(later=job.SETTLE_S + 5):
        real = job.time.time
        monkeypatch.setattr(job, "_now", lambda: int(real()) + later)
        return await job.run_vic_recovery()

    go.log = log
    return go


def _writes(evonet):
    return [c.url.path.removeprefix(_PATH) for c in evonet.calls if c.method == "POST"]


async def _lost_draw(case, visa, hosted):  # noqa: F811
    first, scope, signed, evonet = hosted
    await _granted(case, visa, hosted)
    second, _ = await _second_review(case, first)
    evonet.mode["draw"] = "lost"
    drawn = await service(case).submit(**second, approval=await signed(second, "draw"))
    assert drawn.status == "unknown"
    return drawn


async def _status(case, operation_id):
    return await case.db.fetch_val("SELECT status FROM vic_operations WHERE operation_id = :o", {"o": operation_id})


async def test_off_by_default_and_reads_nothing(case, visa, hosted, monkeypatch):
    first, scope, signed, evonet = hosted
    drawn = await _lost_draw(case, visa, hosted)
    calls = len(evonet.calls)
    monkeypatch.delenv(job.ENABLED_ENV, raising=False)
    assert await job.run_vic_recovery() == {"skipped": "disabled"}
    monkeypatch.setenv(job.ENABLED_ENV, "true")
    assert await job.run_vic_recovery() == {"skipped": "disabled"}
    assert len(evonet.calls) == calls and await _status(case, drawn.operation_id) == "unknown"


async def test_a_lost_draw_answer_is_settled_without_the_buyer(case, visa, hosted, run):
    first, scope, signed, evonet = hosted
    drawn = await _lost_draw(case, visa, hosted)
    before = _writes(evonet)
    result = await run()
    assert result["read"] == {"issued": 1} and await _status(case, drawn.operation_id) == "issued"
    assert _writes(evonet) == before  # reads only: the draw is never resent
    assert result["stale_unknown"] == 0 and result["unresolved"] == 0
    assert not any(level == "error" for level, _ in run.log.lines)
    text = json.dumps(run.log.lines)
    assert drawn.operation_id not in text and "ptk_" not in text and "vau_" not in text
    # A second run has nothing left to read.
    assert (await run())["read"] == {}


async def test_a_passkey_finished_without_coming_back_is_issued(case, visa, hosted, run):
    first, scope, signed, evonet = hosted
    initial = await service(case).submit(**visa, approval=await signed(visa, "create"))
    assert initial.status == "challenge"
    assert (await run())["read"] == {"challenge": 1}  # not done yet: the challenge and its hold stay
    root, = evonet.tokens
    evonet.activate(root)
    assert (await run())["read"] == {"issued": 1}
    assert await _status(case, initial.operation_id) == "issued" and _writes(evonet) == ["/create"]


async def test_a_fresh_operation_waits_for_its_write(case, visa, hosted, run):
    first, scope, signed, evonet = hosted
    drawn = await _lost_draw(case, visa, hosted)
    calls = len(evonet.calls)
    assert (await run(later=0))["read"] == {}  # a write may still be answering
    assert len(evonet.calls) == calls and await _status(case, drawn.operation_id) == "unknown"
    assert (await run())["read"] == {"issued": 1}


async def test_an_old_challenge_is_counted_not_read(case, visa, hosted, run):
    first, scope, signed, evonet = hosted
    initial = await service(case).submit(**visa, approval=await signed(visa, "create"))
    calls = len(evonet.calls)
    result = await run(later=job.CHALLENGE_WINDOW_S + 5)
    assert result["read"] == {} and result["old_challenge"] == 1 and len(evonet.calls) == calls
    assert await _status(case, initial.operation_id) == "challenge"
    level, line = run.log.lines[-1]
    assert (level, line) == ("error", 'money_alert: {"count":1,"event":"vic_recovery_old_challenge"}')


async def test_a_hold_no_read_can_settle_is_raised_for_an_operator(case, visa, hosted, run):
    first, scope, signed, evonet = hosted
    drawn = await _lost_draw(case, visa, hosted)
    child = [t for t, v in evonet.tokens.items() if v["external_transaction_id"] != visa["purchase_id"]]
    for token_id in child:
        del evonet.tokens[token_id]  # the provider shows nothing under our reference: no proof either way
    result = await run(later=job.STALE_S + 5)
    assert result["read"] == {"unknown": 1} and result["stale_unknown"] == 1
    assert await _status(case, drawn.operation_id) == "unknown"
    assert run.log.lines[-1] == ("error", 'money_alert: {"count":1,"event":"vic_recovery_stale_unknown"}')


async def test_an_unresolved_journal_row_is_raised(case, visa, hosted, run):
    first, scope, signed, evonet = hosted
    drawn = await _lost_draw(case, visa, hosted)
    await store.unresolved(drawn.operation_id)
    result = await run()
    assert result["unresolved"] == 1 and result["read"] == {"unknown": 1}  # an unresolved row is never adopted
    assert run.log.lines[-1] == ("error", 'money_alert: {"count":1,"event":"vic_recovery_unresolved"}')
    assert await _status(case, drawn.operation_id) == "unknown"


async def test_a_bad_setting_skips_the_run_and_never_falls_back(case, visa, hosted, run, monkeypatch):
    first, scope, signed, evonet = hosted
    await _lost_draw(case, visa, hosted)
    calls = len(evonet.calls)
    monkeypatch.delenv(store.KEY_ENV)
    assert await run() == {"skipped": "config"}
    assert run.log.lines == [("error", 'money_alert: {"event":"vic_recovery_unavailable","reason":"config"}')]
    monkeypatch.setenv(store.KEY_ENV, secrets.token_hex(32))
    monkeypatch.delenv(tokens.ENABLED_ENV)
    assert await run() == {"skipped": "hosted_off"}
    assert len(evonet.calls) == calls


async def test_the_budget_defers_the_rest(case, visa, hosted, run, monkeypatch):
    first, scope, signed, evonet = hosted
    await _lost_draw(case, visa, hosted)
    monkeypatch.setattr(job, "BUDGET_S", 0)
    assert (await run())["read"] == {"deferred": 1}


async def test_the_service_reader_never_writes(case, visa, hosted):
    first, scope, signed, evonet = hosted
    root, issued = await _granted(case, visa, hosted)
    second, _ = await _second_review(case, first)
    reader = vic_hosted.service_provider()
    assert reader._cookie is None and reader._authority.read_only is True
    entry = await vic.ledger.operation(vic.ledger.Scope(*(await vic._owner(case.cookie)), scope["authorization_id"]),
                                       issued.operation_id)
    base = entry.request
    draw = Request(**{**{f: getattr(base, f) for f in base.__dataclass_fields__}, "operation": "draw",
                      "operation_id": "vop_" + "b" * 32, "authorization_ref": "vault_" + "c" * 32})
    writes = len(_writes(evonet))
    for call in (reader.create_reusable, reader.draw, reader.revoke):
        assert (await call(base if call == reader.create_reusable else draw)).status == "unknown"
    with pytest.raises(vic_broker.BrokerRefused):
        await reader._authority.claim(base)
    assert len(_writes(evonet)) == writes


def test_only_the_read_only_broker_may_go_without_a_buyer(monkeypatch):
    client = tokens.TokenClient.__new__(tokens.TokenClient)
    with pytest.raises(ValueError):
        adapter.EvonetVIC(cookie=None, authority=vic_broker.Broker(cookie="c", client=client), transport=client)
    assert adapter.EvonetVIC(cookie=None, authority=vic_broker.Broker.service(client), transport=client)
    assert repr(vic_broker.Broker.service(client)) == "Broker(<service>)"


def test_registered_read_only_and_allowed_to_run_now():
    from routes import admin_scheduler_jobs
    from services import audit_scheduler

    assert audit_scheduler.run_deadline_for("vic_recovery") == 300
    assert job.BUDGET_S + 3 * 20 <= 300
    assert "vic_recovery" in str(vars(admin_scheduler_jobs))


async def test_no_run_starts_or_lasts_into_the_ddl_window(monkeypatch):
    """Registered at :01/:06/:11/:16/:46/:51/:56 with a 240 s misfire grace: no start, late ones included, falls on
    :26-:44, and the latest a run can end (start + grace + its 300 s deadline) is before :26 (be#3157's window)."""
    from services import audit_scheduler as sched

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
    (args, kwargs), = [(a, k) for jid, a, k, f in rec.added if jid == "vic_recovery"]
    assert args == ("cron",) and kwargs["minute"] == "1,6,11,16,46,51,56"
    assert kwargs["max_instances"] == 1 and kwargs["coalesce"] is True and kwargs["misfire_grace_time"] == 240
    window = set(range(26 * 60, 45 * 60))  # seconds into the hour, :26:00 to :44:59
    deadline = int(sched.run_deadline_for("vic_recovery"))
    assert deadline == 300
    for minute in (int(m) for m in kwargs["minute"].split(",")):
        starts = {minute * 60 + s for s in range(kwargs["misfire_grace_time"] + 1)}
        assert not {s % 3600 for s in starts} & window, minute
        # the run itself (up to its deadline) never reaches into the window either
        assert not {(s + d) % 3600 for s in starts for d in range(deadline + 1)} & window, minute


async def test_a_sending_operation_is_read_only_once_its_grant_is_frozen(case, visa, hosted, run):
    first, scope, signed, evonet = hosted
    drawn = await _lost_draw(case, visa, hosted)
    await case.db.execute("UPDATE vic_operations SET status = 'sending' WHERE operation_id = :o",
                          {"o": drawn.operation_id})
    calls = len(evonet.calls)
    assert (await run())["read"] == {}  # a live claim's pre-send window is never read
    owner = vic.ledger.Scope(*(await vic._owner(case.cookie)), scope["authorization_id"])
    assert (await vic.Lifecycle(vic_hosted.service_provider()).recover_unattended(
        owner, drawn.operation_id)).status == "unknown"
    assert len(evonet.calls) == calls and await _status(case, drawn.operation_id) == "sending"


async def test_a_settled_operation_is_never_read_again(case, visa, hosted):
    first, scope, signed, evonet = hosted
    root, issued = await _granted(case, visa, hosted)
    calls = len(evonet.calls)
    owner = vic.ledger.Scope(*(await vic._owner(case.cookie)), scope["authorization_id"])
    outcome = await vic.Lifecycle(vic_hosted.service_provider()).recover_unattended(owner, issued.operation_id)
    assert outcome.status == "issued" and len(evonet.calls) == calls


async def test_an_expired_passkey_link_is_deleted(case, visa, hosted, run, monkeypatch):
    first, scope, signed, evonet = hosted
    initial = await service(case).submit(**visa, approval=await signed(visa, "create"))
    assert (await store.row(initial.operation_id))["challenge_cipher"] is not None
    real = store._now
    monkeypatch.setattr(store, "_now", lambda: real() + store.CHALLENGE_SECONDS + 5)
    assert (await run())["purged_links"] == 1
    assert (await store.row(initial.operation_id))["challenge_cipher"] is None


async def test_the_service_broker_refuses_a_claim_before_reading_anything(monkeypatch):
    client = tokens.TokenClient.__new__(tokens.TokenClient)

    async def touched(*_a, **_k):
        raise AssertionError("the journal was read")

    monkeypatch.setattr(store, "operation", touched)
    with pytest.raises(vic_broker.BrokerRefused):
        await vic_broker.Broker.service(client).claim(object())


async def test_the_adapter_never_routes_a_write_without_a_buyer(case, visa, hosted):
    first, scope, signed, evonet = hosted
    root, issued = await _granted(case, visa, hosted)
    reader = vic_hosted.service_provider()
    claims = []

    async def claim(request):
        claims.append(request)
        raise vic_broker.BrokerRefused

    reader._authority.claim = claim
    owner = vic.ledger.Scope(*(await vic._owner(case.cookie)), scope["authorization_id"])
    base = (await vic.ledger.operation(owner, issued.operation_id)).request
    assert (await reader.create_reusable(base)).status == "unknown"
    assert claims == []


async def test_the_alert_filters_count_exactly_what_the_job_writes(case, visa, hosted, monkeypatch):
    """The real producer through production's logging state; each metric filter of the definitions file, evaluated
    whole (tests/test_reap_rail_alerts.matches), counts its own lines and nothing else."""
    from pathlib import Path

    from test_reap_rail_alerts import matches, worker_log

    first, scope, signed, evonet = hosted
    drawn = await _lost_draw(case, visa, hosted)
    child = [t for t, v in evonet.tokens.items() if v["external_transaction_id"] != visa["purchase_id"]]
    for token_id in child:
        del evonet.tokens[token_id]
    await store.unresolved(drawn.operation_id)
    monkeypatch.setenv(job.ENABLED_ENV, "1")
    real = job.time.time
    monkeypatch.setattr(job, "_now", lambda: int(real()) + job.STALE_S + 5)
    with worker_log() as lines:
        await job.run_vic_recovery()
    monkeypatch.delenv(store.KEY_ENV)
    with worker_log() as broken:
        assert await job.run_vic_recovery() == {"skipped": "config"}

    defs = json.loads((Path(__file__).resolve().parents[1] / "infra/gcp/monitoring/money_path_alerts.json").read_text())
    metrics = {m["name"]: m["filter"] for m in defs["log_metrics"] if m["name"].startswith("vic_recovery_")}

    def hits(text):
        entry = {"resource.type": "cloud_run_revision", "resource.labels.service_name": "worker", "textPayload": text}
        return sorted(name for name, f in metrics.items() if matches(f, entry))

    assert sorted(h for line in lines for h in hits(line)) == [
        "vic_recovery_heartbeat", "vic_recovery_stale_unknown", "vic_recovery_unresolved"]
    assert [h for line in broken for h in hits(line)] == ["vic_recovery_unavailable"]  # and no heartbeat
    text = "\n".join(lines + broken)
    assert drawn.operation_id not in text and "ptk_" not in text and "pvm_" not in text and "vau_" not in text


async def test_day_one_switches_on_with_no_grants_read_nothing_and_page_nothing(hosted, monkeypatch):
    """The prod turn-on: client, remediation and recovery on; writes and both issuing switches off; an empty
    ledger. The run makes no provider call and writes only its summary (the heartbeat), never a money alert."""
    from test_reap_rail_alerts import worker_log

    first, scope, signed, evonet = hosted
    await vic.ledger.database.execute("DELETE FROM vic_provider_journal")
    for table in ("vic_operations", "vic_authorizations"):
        await vic.ledger.database.execute(f"DELETE FROM {table}")
    for name in (adapter.HOSTED_WRITES, "AGENPAS_VIC_REUSE_ENABLED", "AGENPAS_PSA_REVIEW_ENABLED"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(vic.REMEDIATION_ENABLED, "1")
    monkeypatch.setenv(job.ENABLED_ENV, "1")
    calls = len(evonet.calls)
    with worker_log() as lines:
        result = await job.run_vic_recovery()
    assert result == {"read": {}, "purged_links": 0, "stale_unknown": 0, "old_challenge": 0, "unresolved": 0}
    assert len(evonet.calls) == calls
    assert [line for line in lines if "vic_recovery" in line or "money_alert" in line] == [
        line for line in lines if line.endswith(
            'vic_recovery: {"old_challenge":0,"purged_links":0,"read":{},"stale_unknown":0,"unresolved":0}')]
    assert len([line for line in lines if "vic_recovery: {" in line]) == 1
    assert not any("money_alert" in line for line in lines)
