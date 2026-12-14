"""The prod alerts for the purchase EVENTS job and the A2A rail's poller (infra/gcp/setup_monitoring.sh): five log metrics
and five policies.

THE LINES ARE THE PRODUCERS', NOT RESTATED HERE: each scenario runs the real function that writes the line (the events job's
detect and hand-over, the job itself, the A2A poller's tick and heartbeat, the scheduler runner, and the A2A transport's own
client against a fake provider), under production's logging state, through tests/test_reap_rail_alerts.worker_log. Only the
database and the provider are stubbed.

THE FILTERS ARE THE SCRIPT'S: parsed out of the shell source and evaluated (tests/test_reap_rail_alerts.matches). No cloud
writes.
"""

from __future__ import annotations

import asyncio
import re

import pytest

from test_reap_rail_alerts import (  # noqa: F401
    _entry, _filter, _threshold, matches, reap_policies, source, worker_log,
)
from test_a2a_rail_client import _card, _client, _Rail, _send, _task
from test_a2a_rail_client import _test_hosts as rail_test_hosts  # noqa: F401 - the fake provider's host allowed

import jobs.a2a_rail_purchase_poll as poll_job
import jobs.agent_purchase_events as events_job
import services.payment_orchestration.a2a_rail_worker as worker
import services.payment_orchestration.purchase_events as purchase_events
import services.scheduler_job_runner as runner

METRICS = {
    "agent_purchase_events_failing": "APE_FAILING_FILTER",
    "agent_purchase_events_abandoned": "APE_ABANDONED_FILTER",
    "agent_purchase_events_runner": "APE_RUNNER_FILTER",
    "a2a_rail_poll_failing": "A2A_POLL_FAILING_FILTER",
    "a2a_rail_money_result": "A2A_MONEY_RESULT_FILTER",
}

POLICIES = {
    "prod: purchase events job failing": ("agent_purchase_events_failing", 9, "600s"),
    "prod: purchase event given up": ("agent_purchase_events_abandoned", 0, "900s"),
    "prod: purchase events job past its deadline": ("agent_purchase_events_runner", 0, "900s"),
    "prod: A2A purchase poller failing": ("a2a_rail_poll_failing", 0, "300s"),
    "prod: A2A money-result answer": ("a2a_rail_money_result", 0, "900s"),
}


@pytest.fixture(scope="module")
def filters(source):
    return {name: _filter(source, var) for name, var in METRICS.items()}


def _counts(filters, lines):
    return {name: sum(1 for line in lines if matches(f, _entry(line))) for name, f in filters.items()}


def _only(filters, lines, metric, n=1):
    want = dict.fromkeys(METRICS, 0)
    want[metric] = n
    return _counts(filters, lines) == want


class _Boom(RuntimeError):
    pass


def _raise(*args, **kwargs):
    raise _Boom("injected")


async def _araise(*args, **kwargs):
    raise _Boom("injected")


def _returning(value):
    async def _f(*args, **kwargs):
        return value
    return _f


# ── the purchase events job ───────────────────────────────────────────────────────────────────


@pytest.fixture
def quiet_detect(monkeypatch):
    """detect() with every read answering nothing: each test breaks the one part it is about."""
    monkeypatch.setattr(purchase_events.purchases_db, "backfill_a2a_parents", _returning(0))
    monkeypatch.setattr(purchase_events.events_db, "reap_candidates", _returning([]))
    monkeypatch.setattr(purchase_events.events_db, "a2a_candidates", _returning([]))
    monkeypatch.setattr(purchase_events.purchase_consent, "gate_on", lambda: False)
    return monkeypatch


@pytest.mark.parametrize("rail", ["reap", "a2a"])
async def test_a_failed_candidate_read_feeds_the_events_failing_metric(filters, quiet_detect, rail):
    quiet_detect.setattr(purchase_events.events_db, f"{rail}_candidates", _araise)
    with worker_log() as lines:
        counts = await purchase_events.detect()
    assert counts.get(f"{rail}_read_failed") == 1
    assert _only(filters, lines, "agent_purchase_events_failing"), lines


async def test_the_consent_wait_read_falling_back_feeds_the_events_failing_metric(filters, quiet_detect):
    calls = []

    async def a2a_candidates(*, lookback_hours, limit, card_consent_wait=False):
        calls.append(card_consent_wait)
        if card_consent_wait:
            raise _Boom("injected")
        return []

    quiet_detect.setattr(purchase_events.purchase_consent, "gate_on", lambda: True)
    quiet_detect.setattr(purchase_events.events_db, "a2a_candidates", a2a_candidates)
    with worker_log() as lines:
        await purchase_events.detect()
    assert calls == [True, False]
    assert _only(filters, lines, "agent_purchase_events_failing"), lines


async def test_a_purchase_whose_judgement_raises_feeds_the_events_failing_metric(filters, quiet_detect):
    quiet_detect.setattr(purchase_events.events_db, "reap_candidates", _returning([{"id": "rp_" + "1" * 24}]))
    quiet_detect.setattr(purchase_events, "_detect_one", _araise)
    with worker_log() as lines:
        counts = await purchase_events.detect()
    assert counts.get("error") == 1
    assert _only(filters, lines, "agent_purchase_events_failing"), lines


async def test_a_failed_parent_heal_feeds_the_events_failing_metric(filters, quiet_detect):
    quiet_detect.setattr(purchase_events.purchases_db, "backfill_a2a_parents", _araise)
    with worker_log() as lines:
        await purchase_events.detect()
    assert _only(filters, lines, "agent_purchase_events_failing"), lines


async def test_the_whole_detect_raising_in_the_job_feeds_the_events_failing_metric(filters, monkeypatch):
    monkeypatch.setattr(events_job.purchase_events, "is_enabled", lambda: True)
    monkeypatch.setattr(events_job.agent_purchase_ledger, "is_enabled", lambda: True)
    monkeypatch.setattr(events_job.purchase_events, "detect", _araise)
    monkeypatch.setattr(events_job.purchase_events, "hand_over", _returning({}))
    with worker_log() as lines:
        out = await events_job.run_agent_purchase_events()
    assert out["detected"] == {"detect_failed": 1}
    assert _only(filters, lines, "agent_purchase_events_failing"), lines


async def test_a_healthy_events_tick_feeds_no_metric(filters, quiet_detect):
    quiet_detect.setattr(events_job.purchase_events, "is_enabled", lambda: True)
    quiet_detect.setattr(events_job.agent_purchase_ledger, "is_enabled", lambda: True)
    quiet_detect.setattr(events_job.purchase_events, "hand_over", _returning({"handed_over": 2}))
    with worker_log() as lines:
        await events_job.run_agent_purchase_events()
    assert _counts(filters, lines) == dict.fromkeys(METRICS, 0), lines


def test_the_failing_policy_needs_ten_lines_and_one_tick_of_each_kind_is_not_enough(filters):
    """A tick is 30 s by default: one bad tick writes one or two lines; ten in ten minutes is about five minutes of failing."""
    policy = reap_policies()["prod: purchase events job failing"]
    t = _threshold(policy)
    assert t["thresholdValue"] == 9 and t["comparison"] == "COMPARISON_GT"
    assert t["aggregations"][0]["alignmentPeriod"] == "600s" and t["aggregations"][0]["perSeriesAligner"] == "ALIGN_SUM"


async def _hand_over_line(monkeypatch, status):
    from services import agent_webhook_service

    monkeypatch.setattr(purchase_events.purchase_consent, "gate_stored_payload", _returning({"x": 1}))
    monkeypatch.setattr(agent_webhook_service, "emit_agent_webhook_event", _araise)
    monkeypatch.setattr(purchase_events.events_db, "release", _returning(status))
    event = {"event_id": "evt_" + "2" * 24, "agent_id": "agent_x", "event_type": "purchase.completed", "payload": {}}
    with worker_log() as lines:
        outcome = await purchase_events._hand_one(event, worker="alert-test", max_attempts=10)
    return outcome, lines


async def test_an_event_given_up_on_pages_alone(filters, monkeypatch):
    outcome, lines = await _hand_over_line(monkeypatch, "abandoned")
    assert outcome == "abandoned"
    assert _only(filters, lines, "agent_purchase_events_abandoned"), lines


async def test_an_event_released_for_a_retry_does_not(filters, monkeypatch):
    outcome, lines = await _hand_over_line(monkeypatch, "pending")
    assert outcome == "released"
    assert any("hand-over failed" in line for line in lines), lines
    assert _counts(filters, lines) == dict.fromkeys(METRICS, 0), lines


async def _deadline_lines(job_id):
    async def _wedged():
        await asyncio.sleep(30)

    with worker_log() as lines:
        with pytest.raises(runner.JobDeadlineExceeded):
            await runner.run_isolated(job_id, _wedged, deadline_seconds=0.05, cancel_grace_seconds=1.0)
    return lines


@pytest.mark.parametrize("job_id, metric", [("agent_purchase_events", "agent_purchase_events_runner"),
                                            ("a2a_rail_purchase_poll", "a2a_rail_poll_failing")])
async def test_a_run_past_its_deadline_pages_for_its_own_job(filters, monkeypatch, job_id, metric):
    monkeypatch.setattr(runner, "_REGISTRY", {})
    lines = await _deadline_lines(job_id)
    assert _only(filters, lines, metric), lines


async def test_another_jobs_deadline_does_not(filters, monkeypatch):
    monkeypatch.setattr(runner, "_REGISTRY", {})
    lines = await _deadline_lines("reap_agentic_purchase_poll")
    assert lines and _counts(filters, lines) == dict.fromkeys(METRICS, 0), lines


@pytest.mark.parametrize("job_id", ["agent_purchase_events", "a2a_rail_purchase_poll"])
async def test_a_deploy_cancelling_a_run_in_flight_does_not_page(filters, monkeypatch, job_id):
    """Every deploy that lands mid-run cancels the WRAPPER; the runner's zombie line then names the job and says
    `wrapper cancelled`. That is not a failure of the job, for either filter."""
    monkeypatch.setattr(runner, "_REGISTRY", {})

    async def _running():
        await asyncio.sleep(30)

    with worker_log() as lines:
        wrapper = asyncio.ensure_future(
            runner.run_isolated(job_id, _running, deadline_seconds=30, cancel_grace_seconds=0.05))
        await asyncio.sleep(0.05)
        wrapper.cancel()
        with pytest.raises(asyncio.CancelledError):
            await wrapper
        await asyncio.sleep(0.15)  # past the grace: the run has unwound
    mine = [line for line in lines if f"scheduler job '{job_id}'" in line]
    assert mine and all("wrapper cancelled" in line for line in mine), lines
    assert _counts(filters, lines) == dict.fromkeys(METRICS, 0), lines


# ── the A2A poller ────────────────────────────────────────────────────────────────────────────


@pytest.fixture
def quiet_tick(monkeypatch):
    """run_tick with the sweeps, the orphan pass and the claim answering nothing (the database is not under test)."""
    monkeypatch.setattr(worker.ledger, "requeue_stale_claims", _returning(0))
    monkeypatch.setattr(worker.a2a_expiry, "expire_overdue_purchases", _returning(0))
    monkeypatch.setattr(worker.ledger, "purge_stale_contact", _returning(0))
    monkeypatch.setattr(worker, "void_orphan_tokens", _returning({}))
    monkeypatch.setattr(worker.ledger, "claim_due_purchases", _returning([]))
    return monkeypatch


async def test_a_step_that_raises_pages_as_poller_failing(filters, quiet_tick):
    row = {"id": "ap_" + "3" * 24, "state": "opened", "last_error_code": None}
    quiet_tick.setattr(worker.ledger, "claim_due_purchases", _returning([row]))
    quiet_tick.setattr(worker, "step", _araise)
    quiet_tick.setattr(worker.ledger, "get_purchase_internal", _returning(dict(row)))
    quiet_tick.setattr(worker.ledger, "release_claim", _returning(None))
    with worker_log() as lines:
        counts = await worker.run_tick(object(), "alert-test")
    assert counts == {"error": 1}
    assert _only(filters, lines, "a2a_rail_poll_failing"), lines


@pytest.mark.parametrize("part", ["expire_overdue_purchases", "purge_stale_contact", "requeue_stale_claims", "orphans"])
async def test_a_failed_sweep_or_orphan_pass_pages_as_poller_failing(filters, quiet_tick, part):
    if part == "orphans":
        quiet_tick.setattr(worker, "void_orphan_tokens", _araise)
    elif part == "expire_overdue_purchases":
        quiet_tick.setattr(worker.a2a_expiry, part, _araise)
    else:
        quiet_tick.setattr(worker.ledger, part, _araise)
    with worker_log() as lines:
        await worker.run_tick(object(), "alert-test")
    assert _only(filters, lines, "a2a_rail_poll_failing"), lines


@pytest.fixture
def armed_poll(monkeypatch):
    monkeypatch.setattr(poll_job, "is_enabled", lambda: True)
    monkeypatch.setattr(poll_job, "_get_client", lambda: object())
    monkeypatch.setattr(poll_job.a2a_ledger, "record_worker_heartbeat", _returning(None))
    monkeypatch.setattr(poll_job.vic_order, "from_env", lambda: None)
    monkeypatch.setattr(poll_job.a2a_rail_worker, "run_tick", _returning({}))
    return monkeypatch


async def test_a_failed_heartbeat_pages_as_poller_failing(filters, armed_poll):
    armed_poll.setattr(poll_job.a2a_ledger, "record_worker_heartbeat", _araise)
    with worker_log() as lines:
        await poll_job.run_a2a_rail_purchase_poll()
    assert _only(filters, lines, "a2a_rail_poll_failing"), lines


@pytest.mark.parametrize("counts", [{"completed": 1}, {"error": 1, "completed": 2}, {"checkout_held": 1}])
async def test_the_pollers_counts_line_feeds_no_metric(filters, armed_poll, counts):
    """The counts line is a WARNING on every non-quiet tick; an `error` in it is already the step's own line."""
    armed_poll.setattr(poll_job.a2a_rail_worker, "run_tick", _returning(counts))
    with worker_log() as lines:
        await poll_job.run_a2a_rail_purchase_poll()
    assert any(line.startswith("a2a_rail_purchase_poll: {") or "a2a_rail_purchase_poll: {" in line for line in lines), lines
    assert _counts(filters, lines) == dict.fromkeys(METRICS, 0), lines


# ── the transport's money-result line ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("component, action", [("payment.pay-result", "payment.await#poll"),
                                               ("payment.card-result", "payment.method-view#submit"),
                                               ("payment.charge-token-result", "checkout.await#poll")])
async def test_a_money_result_answer_pages_once_from_the_transports_own_line(filters, rail_test_hosts, component, action):
    comp, act = action.split("#")
    body = _task(_card(component, {"chargeNo": "c1", "status": "SUCCEEDED"}))
    with worker_log() as lines:
        result = await _send(_client(_Rail(body)), comp, act)
    assert result.kind == "money_result" and not result.ok
    assert _only(filters, lines, "a2a_rail_money_result"), lines


async def test_an_ordinary_answer_feeds_no_metric(filters, rail_test_hosts):
    body = _task(_card("payment.method-list", {"methods": []}, ("add-method",), kind="list"))
    with worker_log() as lines:
        result = await _send(_client(_Rail(body)), "payment.method-view", "submit")
    assert result.kind == "cards"
    assert _counts(filters, lines) == dict.fromkeys(METRICS, 0), lines


# ── neighbours, the resource clauses and the policies ─────────────────────────────────────────

_NEIGHBOURS = [
    # The held-checkout alert's own line: paged by "prod: A2A checkout held for a human", not here.
    "a2a_rail_worker: checkout held for a human purchase=ap_x code=checkout_payment_reached_declined",
    # The worker's line after a money-result answer on a card read: the transport's line already counted that answer.
    "a2a_rail_worker: money-result card on a card read purchase=ap_x; parked for a human",
    "agent_purchase_events: release failed event=evt_x error_type=ConnectionError",
    "agent_purchase_events: lease lost after send event=evt_x",
    "agent_purchase_events: detected={'completed': 1} handed={'handed_over': 1}",
    "agent_purchase_events: hand-over failed event=evt_x error_type=TimeoutError now=pending",
    "a2a_rail: token exchange failed error_type=ConnectError",
    'Job "run_agent_purchase_events (trigger: interval[0:00:30], next run at: 2026-12-07 09:40:18 UTC)" raised an exception',
    "scheduler job 'agent_purchase_events': run ABANDONED as a zombie (wrapper cancelled while the run was in flight)",
]


@pytest.mark.parametrize("line", _NEIGHBOURS, ids=[f"n{i}" for i in range(len(_NEIGHBOURS))])
def test_a_neighbouring_line_feeds_no_metric(filters, line):
    assert _counts(filters, [line]) == dict.fromkeys(METRICS, 0)


def test_every_filter_reads_the_worker_service_only(filters):
    lines = {
        "agent_purchase_events_failing": "agent_purchase_events: reap candidate read failed error_type=X",
        "agent_purchase_events_abandoned": "agent_purchase_events: hand-over failed event=e error_type=X now=abandoned",
        "agent_purchase_events_runner": "scheduler job 'agent_purchase_events' exceeded its 300s run deadline; run cancelled cleanly.",
        "a2a_rail_poll_failing": "a2a_rail_worker: step failed purchase=ap_x error_type=X",
        "a2a_rail_money_result": "a2a_rail: a money-result card came back on payment.await#poll; nothing may act on this answer",
    }
    for metric, line in lines.items():
        assert matches(filters[metric], _entry(line)), metric
        assert not matches(filters[metric], _entry(line, service="web")), metric
        assert not matches(filters[metric], _entry(line, resource_type="cloud_run_job")), metric


def test_each_metric_is_created_by_the_script_and_its_policy_reads_it(source):
    policies = reap_policies()
    for name, (metric, threshold, period) in POLICIES.items():
        assert f"upsert_log_metric {metric} " in source, metric
        assert re.search(rf'^upsert_on_new_metric "{re.escape(name)}" "\$\(policy ', source, re.M), name
        t = _threshold(policies[name])
        assert t["filter"] == f'metric.type="logging.googleapis.com/user/{metric}" AND resource.type="cloud_run_revision"'
        assert t["duration"] == "0s" and t["thresholdValue"] == threshold and t["comparison"] == "COMPARISON_GT", name
        assert t["aggregations"][0]["alignmentPeriod"] == period, name
        assert policies[name]["notificationChannels"] == ["projects/p/notificationChannels/1"]


def test_no_policy_text_carries_an_id_or_a_secret():
    policies = reap_policies()
    for name in POLICIES:
        doc = policies[name]["documentation"]["content"]
        assert "docs/agent_purchases_routes.md" in doc, name
        assert not re.search(r"\b(ap|pp|rp|evt)_[0-9a-f]{8,}", doc), name
        for secret in ("API_KEY", "CONTEXT_SECRET", "DATABASE_URL", "agent-dev", "http"):
            assert secret not in doc, (name, secret)
