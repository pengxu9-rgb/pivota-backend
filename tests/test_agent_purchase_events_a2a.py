"""Purchase webhook events for the A2A token rail, on SQLite.

The detector (services/payment_orchestration/purchase_events.detect) reads each rail by its own
candidate statement; tests/test_agent_purchase_events.py covers the shared machinery on Reap rows.
Here: which A2A states become events, the page conditions an action event needs, the payload, and
the parent heal that keeps a purchase whose parent row was not written from being missed.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from db.database import IS_POSTGRES, database  # noqa: E402
from db.schema_guard import ensure_required_schema_light  # noqa: E402
import db.a2a_rail_ledger as a2a_ledger  # noqa: E402
import db.agent_purchase_events as events_db  # noqa: E402
import db.agent_purchase_ledger as purchases  # noqa: E402
from services.payment_orchestration import a2a_purchase_view, purchase_events, purchase_view  # noqa: E402

pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="the SQLite arm; Postgres is tests/test_agent_purchase_events_postgres.py")

AGENT = "agent_events_a2a"
OWNER = "h" * 64
EMAIL = "ada@example.test"
STREET = "900 Brannan St"
PAGE_HOST = "pay.rail.test"
PAGE = f"https://{PAGE_HOST}/approve?t=abc"
FUTURE = "2999-01-01 00:00:00"
PAST = "2000-01-01 00:00:00"


@pytest.fixture(autouse=True)
async def _db():
    if not database.is_connected:
        await database.connect()
    for table in ("agent_purchase_events", "agent_purchases", "a2a_rail_purchases", "a2a_rail_buyer_refs",
                  "reap_agentic_purchases"):
        await database.execute(f"DROP TABLE IF EXISTS {table}")
    await ensure_required_schema_light()
    yield


@pytest.fixture(autouse=True)
def heal_clock(monkeypatch):
    """A clock the test moves, and an empty heal retry memory (it is per process)."""
    now = [1000.0]
    monkeypatch.setattr(purchases, "_clock", lambda: now[0])
    monkeypatch.setattr(purchases, "_heal_deferred_until", {})
    return now


@pytest.fixture(autouse=True)
def _page_host(monkeypatch):
    monkeypatch.setenv(a2a_purchase_view.HOSTED_HOSTS_ENV, hashlib.sha256(PAGE_HOST.encode()).hexdigest())


async def _purchase(state="opened", *, parent=True, **columns) -> str:
    """An A2A purchase in `state` (columns set directly). Returns its pp_ id, or its ap_ id with no parent."""
    ap = (await a2a_ledger.create_purchase(
        agent_id=AGENT, agent_user_ref_hash=OWNER, merchant_domain="brand.example",
        checkout_url="https://brand.example/cart/123:1?attributes[pivota_click_id]=c1",
        currency="USD", our_price_minor=4650, product_name="Glow Serum", consent_version="v1",
        buyer_email=EMAIL, shipping_address={"addressLine1": STREET, "city": "San Francisco"},
    ))["id"]
    updates = {"state": state, **columns}
    assignments = ", ".join(f"{k} = :{k}" for k in updates)
    await database.execute(f"UPDATE a2a_rail_purchases SET {assignments} WHERE id = :id", {**updates, "id": ap})
    if not parent:
        return ap
    return await purchases.ensure_a2a_parent(ap)


async def _set_code(pid: str, code: str) -> None:
    await database.execute("UPDATE a2a_rail_purchases SET last_error_code = :c WHERE id = "
                           "(SELECT rail_purchase_id FROM agent_purchases WHERE id = :p)", {"c": code, "p": pid})


def _page(kind):
    return {"buyer_action_kind": kind, "buyer_action_url": PAGE, "buyer_action_expires_at": FUTURE}


async def _events():
    rows = await database.fetch_all("SELECT * FROM agent_purchase_events ORDER BY created_at, event_id")
    out = []
    for row in rows:
        item = dict(row)
        item["payload"] = json.loads(item["payload"])
        out.append(item)
    return out


async def test_the_states_that_warrant_an_event_are_recorded_and_nothing_else():
    binding = await _purchase("needs_payment_method", **_page("card_binding"))
    approval = await _purchase("awaiting_authorization", **_page("approval"))
    done = await _purchase("completed", merchant_order_id="1001", final_total_minor=5120)
    ended = {s: await _purchase(s) for s in ("failed", "refused", "expired")}
    quiet = [await _purchase(s) for s in ("opened", "quoting", "paying")]
    counts = await purchase_events.detect()
    assert counts == {"recorded": 6}
    by_purchase = {e["purchase_id"]: e for e in await _events()}
    assert set(by_purchase) == {binding, approval, done, *ended.values()}
    assert not set(quiet) & set(by_purchase)
    assert {e["rail"] for e in by_purchase.values()} == {"a2a"}
    for pp, kind in ((binding, "card_binding"), (approval, "approval")):
        event = by_purchase[pp]
        assert event["event_type"] == "purchase.action_required"
        assert event["payload"]["next_action"] == {"type": "open_url", "kind": kind, "url": PAGE,
                                                   "expires_at": event["payload"]["next_action"]["expires_at"]}
    assert by_purchase[done]["event_type"] == "purchase.completed"
    assert by_purchase[done]["payload"]["order_reference"] == "1001"
    assert {by_purchase[pp]["event_type"] for pp in ended.values()} == {"purchase.failed"}
    assert (await purchase_events.detect()) == {}  # idempotent


@pytest.mark.parametrize("columns", [
    {},  # no page attached yet
    {"buyer_action_kind": "approval", "buyer_action_expires_at": FUTURE},  # a kind and a deadline, no URL
    {"buyer_action_kind": "card_binding", "buyer_action_url": PAGE, "buyer_action_expires_at": FUTURE},  # wrong kind
    {"buyer_action_kind": "approval", "buyer_action_url": PAGE, "buyer_action_expires_at": PAST},  # page dead
], ids=["no_page", "no_url", "kind_of_another_state", "page_expired"])
async def test_an_approval_without_its_live_page_is_not_a_candidate(columns):
    await _purchase("awaiting_authorization", **columns)
    assert (await purchase_events.detect()) == {}
    assert await _events() == []


async def test_a_page_on_a_host_the_view_refuses_is_skipped_and_rechecked(monkeypatch):
    pp = await _purchase("needs_payment_method", buyer_action_kind="card_binding",
                         buyer_action_url="https://evil.example/bind", buyer_action_expires_at=FUTURE)
    assert (await purchase_events.detect()) == {"no_action": 1}
    [row] = await _events()
    assert (row["purchase_id"], row["status"], row["skip_reason"]) == (pp, "skipped", "no_action")
    assert (await purchase_events.detect()) == {}  # not re-read every tick


async def test_the_payload_is_the_unified_body_and_carries_no_pii():
    pp = await _purchase("awaiting_authorization", **_page("approval"))
    await purchase_events.detect()
    [event] = await _events()
    parent = await purchases.get_for_owner(pp, AGENT, OWNER)
    body, problem = await purchase_view.unified_purchase(parent, agent_id=AGENT, agent_user_ref_hash=OWNER)
    assert problem is None
    assert event["payload"] == purchase_events._json_ready(body)
    member = (await database.fetch_one("SELECT member_id FROM a2a_rail_purchases"))["member_id"]
    text = json.dumps(event["payload"])
    for needle in (EMAIL, STREET, member, OWNER):
        assert needle not in text


async def test_a_purchase_whose_parent_was_never_written_is_healed_and_told_about():
    ap = await _purchase("completed", parent=False, merchant_order_id="1002")
    assert await database.fetch_one("SELECT id FROM agent_purchases") is None
    counts = await purchase_events.detect()
    assert counts == {"a2a_parent_healed": 1, "recorded": 1}
    parent = await database.fetch_one("SELECT id, rail_purchase_id FROM agent_purchases")
    assert parent["rail_purchase_id"] == ap
    [event] = await _events()
    assert (event["purchase_id"], event["event_type"]) == (parent["id"], "purchase.completed")
    assert (await purchase_events.detect()) == {}  # healed once; nothing left to heal


async def test_a_failing_heal_does_not_stop_detection(monkeypatch):
    done = await _purchase("completed", merchant_order_id="1003")

    async def broken(**_kw):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(purchases, "backfill_a2a_parents", broken)
    assert (await purchase_events.detect()) == {"recorded": 1}
    assert [e["purchase_id"] for e in await _events()] == [done]


async def test_both_rails_are_read_in_one_run():
    import db.reap_agentic_ledger as reap_ledger

    rp = (await reap_ledger.create_purchase(
        buyer_ref="bref_ada", agent_id=AGENT, agent_user_ref_hash=OWNER, merchant_domain="brand.example",
        product_key="pk_1", product_name="Glow Serum", quantity=1, currency="USD", our_price_minor=4250,
    ))["id"]
    await database.execute("UPDATE reap_agentic_purchases SET state = 'failed' WHERE id = :i", {"i": rp})
    reap_pp = await purchases.ensure_reap_parent(rp)
    a2a_pp = await _purchase("failed")
    assert (await purchase_events.detect()) == {"recorded": 2}
    assert {(e["purchase_id"], e["rail"]) for e in await _events()} == {(reap_pp, "reap"), (a2a_pp, "a2a")}


async def test_purchases_outside_the_lookback_are_not_replayed():
    await _purchase("completed", merchant_order_id="1004", state_entered_at="2000-01-01 00:00:00")
    assert (await purchase_events.detect(lookback_hours=24)) == {}


_ENTERED = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() - 600))


def test_the_candidate_states_are_exactly_the_a2a_states_that_map_to_an_event():
    from services.payment_orchestration.rails import A2A_STATE_MAP

    want = {rail for rail, unified in A2A_STATE_MAP.items() if unified in purchase_events.EVENT_FOR_STATE}
    assert want <= a2a_ledger.PURCHASE_STATES
    for sql in (events_db._A2A_CANDIDATES_SQL, events_db._A2A_CANDIDATES_SQL_SQLITE):
        listed = re.search(r"r\.state IN \(([^)]*)\)", sql).group(1)
        assert {v.strip().strip("'") for v in listed.split(",")} == want


def test_the_page_kinds_in_the_candidate_read_are_the_views():
    """The candidate read restates the view's kind-for-state rule; drift would skip or spin rows."""
    want = {(state, kind) for state, kind in a2a_purchase_view._KIND_FOR_STATE.items()
            if state in ("needs_payment_method", "awaiting_authorization")}
    for sql in (events_db._A2A_CANDIDATES_SQL, events_db._A2A_CANDIDATES_SQL_SQLITE):
        pairs = set(re.findall(r"r\.state = '(\w+)' AND r\.buyer_action_kind = '(\w+)'", sql))
        assert pairs == want


@pytest.mark.parametrize("code, own", [
    (None, False), ("bound_sent:0", False), ("bound_sent:2:cards_read", False), ("worker_error", False),
    ("bound_sent:0:retry1", True), ("bound_sent:3:retry2:cards_read", True), ("bound_sent:0:agentpay", False),
    ("bound_sent:2:agentpay:cards_read", False), ("bound_sent:4:agentpay:retry1:x", True),
    ("bound_sent:0:agentpay:again0", True), ("bound_sent:3:agentpay:again1:cards_read", True),
])
async def test_only_a_card_page_opened_again_has_an_event_key_of_its_own(code, own):
    """Both reads, and the key the read compares is the one it returns: written under it, the page is not offered again."""
    import calendar

    pid = await _purchase("needs_payment_method", last_error_code=code, state_entered_at=_ENTERED, **_page("card_binding"))
    stamp = calendar.timegm(time.strptime(_ENTERED, "%Y-%m-%d %H:%M:%S"))
    want = f"needs_payment_method:{stamp}" if own else "needs_payment_method"
    for wait in (False, True):
        [row] = await events_db.a2a_candidates(card_consent_wait=wait)
        assert (row["id"], row["rail_state"], row["event_key"]) == (pid, "needs_payment_method", want)
        assert len(row["event_key"]) <= 32  # the column's width
    assert (await purchase_events.detect()) == {"recorded": 1}
    assert [e["rail_state"] for e in await _events()] == [want]
    for wait in (False, True):
        assert await events_db.a2a_candidates(card_consent_wait=wait) == []


_ASKED = ["bound_sent:0:ask1", "bound_sent:1:ask2:reconciled", "bound_sent:0:ask1:outcome_unknown:worker_error",
          "bound_sent:0:agentpay:ask1", "bound_sent:4:agentpay:ask2:reconciled"]


@pytest.mark.parametrize("code", _ASKED)
async def test_a_late_run_does_not_send_the_page_that_ended_while_another_is_only_asked_for(code):
    """The page on the row was never told of, its card failed, and the next page was asked for without a readable answer."""
    pid = await _purchase("needs_payment_method", last_error_code=code, state_entered_at=_ENTERED, **_page("card_binding"))
    for wait in (False, True):
        assert await events_db.a2a_candidates(card_consent_wait=wait) == []
    assert await purchase_events.detect() == {} and await _events() == []
    # Nothing is lost: the page that opens is told, and so is the end if none does.
    await _set_code(pid, re.sub(r"ask(\d).*", r"retry\1", code))
    assert await purchase_events.detect() == {"recorded": 1}


@pytest.mark.parametrize("code", _ASKED)
@pytest.mark.parametrize("state", ["failed", "expired"])
async def test_a_purchase_that_ends_there_is_still_told(state, code):
    await _purchase(state, last_error_code=code, state_entered_at=_ENTERED)
    assert await purchase_events.detect() == {"recorded": 1}
    assert [e["event_type"] for e in await _events()] == ["purchase.failed"]


@pytest.mark.parametrize("changes_to, then", [
    ("bound_sent:0:retry1", 1), ("bound_sent:0:agentpay:again0", 1),  # another page: told once, under its own key
    ("bound_sent:0:ask1", 0),                                  # only asked for: not told at all yet
    ("bound_sent:3:cards_read", 1),                            # the same page, polled meanwhile: told at once
])
async def test_a_page_that_changes_between_the_two_reads_is_told_once(monkeypatch, changes_to, then):
    pid = await _purchase("needs_payment_method", last_error_code="bound_sent:0", state_entered_at=_ENTERED, **_page("card_binding"))
    real, same = purchase_events.purchase_view.unified_purchase, changes_to.endswith("cards_read")

    async def changes_first(*args, **kwargs):
        await _set_code(pid, changes_to)
        return await real(*args, **kwargs)

    with monkeypatch.context() as during:
        during.setattr(purchase_events.purchase_view, "unified_purchase", changes_first)
        assert await purchase_events.detect() == ({"recorded": 1} if same else {"moved": 1})
    assert len(await _events()) == (1 if same else 0)
    for _ in range(2):
        await purchase_events.detect()
    assert len(await _events()) == then


async def test_a_card_page_opened_again_with_no_usable_link_is_recorded_as_skipped_under_its_own_key(monkeypatch):
    first = await _purchase("needs_payment_method", **_page("card_binding"))
    assert (await purchase_events.detect()) == {"recorded": 1}
    await database.execute(
        "UPDATE a2a_rail_purchases SET last_error_code = 'bound_sent:0:retry1', buyer_action_url = 'https://other.example/x'")
    assert (await purchase_events.detect()) == {"no_action": 1}
    assert (await purchase_events.detect()) == {}
    events = await _events()
    assert {e["purchase_id"] for e in events} == {first}
    assert sorted((e["status"], e["skip_reason"]) for e in events) == [("pending", None), ("skipped", "no_action")]


# ── review round 1 ───────────────────────────────────────────────────────────────────────────


async def _reap_failed() -> str:
    import db.reap_agentic_ledger as reap_ledger

    rp = (await reap_ledger.create_purchase(
        buyer_ref="bref_ada", agent_id=AGENT, agent_user_ref_hash=OWNER, merchant_domain="brand.example",
        product_key="pk_1", product_name="Glow Serum", quantity=1, currency="USD", our_price_minor=4250,
    ))["id"]
    await database.execute("UPDATE reap_agentic_purchases SET state = 'failed' WHERE id = :i", {"i": rp})
    return await purchases.ensure_reap_parent(rp)


async def test_an_unreadable_a2a_table_does_not_silence_reap_events():
    reap_pp = await _reap_failed()
    await database.execute("DROP TABLE a2a_rail_purchases")
    counts = await purchase_events.detect()
    assert counts == {"a2a_read_failed": 1, "recorded": 1}
    assert [(e["purchase_id"], e["rail"]) for e in await _events()] == [(reap_pp, "reap")]


async def test_the_job_hands_over_recorded_events_even_when_detection_fails(monkeypatch):
    import jobs.agent_purchase_events as job
    import services.agent_webhook_service as webhooks
    from services import webhook_delivery_gate

    await _reap_failed()
    await purchase_events.detect()  # one pending event, recorded before the failure below
    sent = []

    async def emit(agent_id, *, event_type, payload, request_id=None, event_id=None):
        sent.append(event_id)
        return {"status": "delivered", "delivery_id": "whd_x"}

    async def broken(**_kw):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(webhooks, "emit_agent_webhook_event", emit)
    monkeypatch.setattr(webhook_delivery_gate, "delivery_enabled", lambda *a, **k: True)
    monkeypatch.setattr(purchase_events, "detect", broken)
    monkeypatch.setenv(purchase_events.AGENT_PURCHASE_WEBHOOKS_ENABLED_ENV, "1")
    monkeypatch.setenv(purchases.AGENT_PURCHASE_LEDGER_ENABLED_ENV, "1")
    result = await job.run_agent_purchase_events()
    assert result["detected"] == {"detect_failed": 1} and result["handed"] == {"handed_over": 1}
    assert len(sent) == 1


async def test_the_heal_is_bounded_per_run(monkeypatch):
    monkeypatch.setattr(purchase_events, "HEAL_A2A_PARENTS_PER_RUN", 2)
    for _ in range(3):
        await _purchase("quoting", parent=False)
    assert (await purchase_events.detect()).get("a2a_parent_healed") == 2
    assert (await purchase_events.detect()).get("a2a_parent_healed") == 1
    assert (await purchase_events.detect()).get("a2a_parent_healed") is None


async def test_the_heal_skips_a_purchase_that_entered_its_state_before_the_lookback():
    old = await _purchase("completed", parent=False, merchant_order_id="1005")
    await database.execute("UPDATE a2a_rail_purchases SET state_entered_at = '2000-01-01 00:00:00' WHERE id = :i",
                           {"i": old})
    assert (await purchase_events.detect(lookback_hours=24)).get("a2a_parent_healed") is None
    assert await database.fetch_one("SELECT id FROM agent_purchases") is None


@pytest.mark.parametrize("created_hours_ago", [30, 100])
async def test_the_heal_reaches_every_purchase_the_detector_could_announce(created_hours_ago):
    """Bounded by the detector's own clock (`state_entered_at`), not by `created_at`: a purchase created
    before the lookback that changed state inside it is healed, and its event is recorded."""
    ap = await _purchase("completed", parent=False, merchant_order_id="1006")
    await database.execute("UPDATE a2a_rail_purchases SET created_at = datetime('now', '-' || :h || ' hours') WHERE id = :i",
                           {"h": created_hours_ago, "i": ap})
    assert await purchase_events.detect(lookback_hours=24) == {"a2a_parent_healed": 1, "recorded": 1}
    parent = await database.fetch_one("SELECT id, rail_purchase_id FROM agent_purchases")
    assert parent["rail_purchase_id"] == ap
    assert [(e["purchase_id"], e["event_type"]) for e in await _events()] == [(parent["id"], "purchase.completed")]


async def test_a_refused_a2a_page_is_rechecked_and_a_republished_page_becomes_the_event():
    pp = await _purchase("awaiting_authorization", buyer_action_kind="approval",
                         buyer_action_url="https://evil.example/approve", buyer_action_expires_at=FUTURE)
    assert (await purchase_events.detect()) == {"no_action": 1}
    [row] = await _events()
    first_id = row["event_id"]
    age = "UPDATE agent_purchase_events SET checked_at = datetime('now', '-600 seconds')"
    await database.execute(age)
    assert (await purchase_events.detect()) == {"no_action": 1}  # re-checked, still refused
    ap = (await database.fetch_one("SELECT rail_purchase_id FROM agent_purchases WHERE id = :p", {"p": pp}))[0]
    await database.execute("UPDATE a2a_rail_purchases SET buyer_action_url = :u WHERE id = :i", {"u": PAGE, "i": ap})
    await database.execute(age)
    assert (await purchase_events.detect()) == {"recorded": 1}
    [row] = await _events()
    assert (row["status"], row["event_id"], row["payload"]["next_action"]["url"]) == ("pending", first_id, PAGE)


# ── the heal, row by row ─────────────────────────────────────────────────────────────────────


async def _set_ago(ap: str, column: str, hours: int) -> None:
    await database.execute(f"UPDATE a2a_rail_purchases SET {column} = datetime('now', '-' || :h || ' hours') WHERE id = :i",
                           {"h": hours, "i": ap})


async def test_a_row_whose_parent_cannot_be_written_does_not_stop_the_heal_of_the_rest(monkeypatch, caplog, heal_clock):
    bad = await _purchase("completed", parent=False, merchant_order_id="2001")
    good = await _purchase("completed", parent=False, merchant_order_id="2002")
    await _set_ago(bad, "state_entered_at", 2)  # oldest first: the bad row is healed first
    real = purchases.ensure_a2a_parent

    async def flaky(rail_purchase_id, **kw):
        if rail_purchase_id == bad:
            raise RuntimeError("constraint violation")
        return await real(rail_purchase_id, **kw)

    monkeypatch.setattr(purchases, "ensure_a2a_parent", flaky)
    with caplog.at_level(logging.WARNING, logger=purchases.__name__):
        counts = await purchase_events.detect()
    assert counts == {"a2a_parent_healed": 1, "a2a_parent_heal_failed": 1, "recorded": 1}
    [parent] = await database.fetch_all("SELECT rail_purchase_id FROM agent_purchases")
    assert parent["rail_purchase_id"] == good
    [warning] = [r for r in caplog.records if "a2a parent heal failed" in r.getMessage()]
    assert bad in warning.getMessage() and "RuntimeError" in warning.getMessage()
    # Left alone (and counted) while it waits to retry; healed once the wait is over.
    monkeypatch.setattr(purchases, "ensure_a2a_parent", real)
    assert (await purchase_events.detect()) == {"a2a_parent_heal_deferred": 1}
    heal_clock[0] += purchases.HEAL_RETRY_AFTER_SECONDS
    assert (await purchase_events.detect()) == {"a2a_parent_healed": 1, "recorded": 1}


async def test_a_row_that_keeps_failing_does_not_hold_up_the_heal_budget(monkeypatch):
    monkeypatch.setattr(purchase_events, "HEAL_A2A_PARENTS_PER_RUN", 1)
    bad = await _purchase("quoting", parent=False)
    good = await _purchase("quoting", parent=False)
    await _set_ago(bad, "state_entered_at", 2)  # oldest first
    real = purchases.ensure_a2a_parent

    async def flaky(rail_purchase_id, **kw):
        if rail_purchase_id == bad:
            raise RuntimeError("constraint violation")
        return await real(rail_purchase_id, **kw)

    monkeypatch.setattr(purchases, "ensure_a2a_parent", flaky)
    assert (await purchase_events.detect()) == {"a2a_parent_heal_failed": 1}
    assert (await purchase_events.detect()) == {"a2a_parent_healed": 1, "a2a_parent_heal_deferred": 1}
    [parent] = await database.fetch_all("SELECT rail_purchase_id FROM agent_purchases")
    assert parent["rail_purchase_id"] == good


async def test_the_heal_gives_up_after_failures_in_a_row_and_says_so(monkeypatch, caplog):
    stop = purchases.HEAL_STOP_AFTER_FAILURES_IN_A_ROW
    for n in range(stop + 1):
        ap = await _purchase("quoting", parent=False)
        await _set_ago(ap, "state_entered_at", stop + 1 - n)

    async def broken(rail_purchase_id, **kw):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(purchases, "ensure_a2a_parent", broken)
    with caplog.at_level(logging.WARNING, logger=purchases.__name__):
        assert (await purchase_events.detect()) == {"a2a_parent_heal_failed": stop, "a2a_parent_heal_stopped": 1}
    assert len([r for r in caplog.records if r.name == purchases.__name__]) == stop + 1
    assert (await purchase_events.detect()) == {"a2a_parent_heal_failed": 1, "a2a_parent_heal_deferred": stop}


async def test_the_a2a_owner_heal_has_its_own_short_retry_memory(monkeypatch, heal_clock):
    """A list read retries a row the backfill is waiting on, and its own failures wait only
    HEAL_OWNER_RETRY_AFTER_SECONDS."""
    ap = await _purchase("quoting", parent=False)
    real = purchases.ensure_a2a_parent

    async def broken(rail_purchase_id, **kw):
        raise RuntimeError("constraint violation")

    monkeypatch.setattr(purchases, "ensure_a2a_parent", broken)
    assert (await purchase_events.detect()) == {"a2a_parent_heal_failed": 1}
    assert purchases._deferred_ids("backfill", "a2a") == {ap}
    assert purchases._deferred_ids("owner", "a2a") == frozenset()
    assert await purchases.heal_a2a_parents_for_owner(AGENT, OWNER) == 0  # tried (and failed) anyway
    assert purchases._deferred_ids("owner", "a2a") == {ap}
    monkeypatch.setattr(purchases, "ensure_a2a_parent", real)
    heal_clock[0] += purchases.HEAL_OWNER_RETRY_AFTER_SECONDS - 1
    assert await purchases.heal_a2a_parents_for_owner(AGENT, OWNER) == 0
    heal_clock[0] += 1
    assert await purchases.heal_a2a_parents_for_owner(AGENT, OWNER) == 1
    assert purchases._deferred_ids("backfill", "a2a") == {ap}  # the backfill's wait is its own


async def test_the_owner_heal_skips_a_row_it_cannot_parent_and_heals_the_rest(monkeypatch):
    older = await _purchase("quoting", parent=False)
    newer = await _purchase("quoting", parent=False)
    await _set_ago(older, "created_at", 2)
    real = purchases.ensure_a2a_parent

    async def flaky(rail_purchase_id, **kw):
        if rail_purchase_id == newer:  # newest first: tried first
            raise RuntimeError("constraint violation")
        return await real(rail_purchase_id, **kw)

    monkeypatch.setattr(purchases, "ensure_a2a_parent", flaky)
    assert await purchases.heal_a2a_parents_for_owner(AGENT, OWNER) == 1
    [parent] = await database.fetch_all("SELECT rail_purchase_id FROM agent_purchases")
    assert parent["rail_purchase_id"] == older


async def test_the_heal_takes_the_purchase_that_entered_its_state_first(monkeypatch):
    monkeypatch.setattr(purchase_events, "HEAL_A2A_PARENTS_PER_RUN", 1)
    born_first = await _purchase("quoting", parent=False)
    entered_first = await _purchase("quoting", parent=False)
    await _set_ago(born_first, "created_at", 10)
    await _set_ago(born_first, "state_entered_at", 1)
    await _set_ago(entered_first, "created_at", 6)
    await _set_ago(entered_first, "state_entered_at", 5)
    assert (await purchase_events.detect()).get("a2a_parent_healed") == 1
    [parent] = await database.fetch_all("SELECT rail_purchase_id FROM agent_purchases")
    assert parent["rail_purchase_id"] == entered_first


@pytest.mark.parametrize("entered_hours_ago,healed", [(23, True), (25, False)])
async def test_the_heal_window_is_the_lookback_exactly(entered_hours_ago, healed):
    ap = await _purchase("quoting", parent=False)
    await _set_ago(ap, "state_entered_at", entered_hours_ago)
    assert (await purchase_events.detect(lookback_hours=24)).get("a2a_parent_healed") == (1 if healed else None)
    assert (await database.fetch_one("SELECT id FROM agent_purchases") is not None) is healed
