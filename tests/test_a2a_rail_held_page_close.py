"""A human's close of a purchase held because the request for ANOTHER card page left no recorded answer (close-held-wait on a
row that still has its page, migration 341). The held rows are the real worker's. SQLite here;
tests/test_a2a_rail_held_page_close_postgres.py runs the same tests on Postgres."""

from __future__ import annotations

import itertools
import re
from datetime import datetime, timezone
from pathlib import Path

import pytest

import db.a2a_rail_ledger as ledger
from db.database import IS_POSTGRES, database
from services.payment_orchestration import a2a_rail, a2a_rail_held_wait_close as close, a2a_rail_worker as worker
from tests import test_a2a_rail_held_wait_close as h, test_a2a_rail_worker as w
from tests.test_a2a_rail_worker import _db, retry_on, token_step_on  # noqa: F401 - fixtures

pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="the SQLite arm; Postgres runs them from the _postgres file")
_REPO = Path(__file__).resolve().parents[1]
MIGRATION = _REPO / "db/migrations/341_a2a_held_card_page_close.sql.disabled"
DOWN = _REPO / "db/migrations/down/341_a2a_held_card_page_close_down.sql"
VIEW, ADD = "payment.method-view#submit", "payment.method-add#submit"
HELD = worker.HELD_WAIT
TABLE = ledger.HELD_WAIT_CLOSE_AUDIT_TABLE
#: Every code a held card page can carry: the schedule's count, the Agent Pay mark, the tries' mark.
PAGE_CODES = [f"bound_sent:{n}{agentpay}{mark}:{HELD}" for n, agentpay, mark in itertools.product(
    range(10), ("", ":agentpay"), ("", *(f":{m}{k}" for m in ("ask", "retry") for k in range(1, 10))))]
BAD_CODES = [
    f"bound_sent:10:{HELD}", f"bound_sent:x:{HELD}", f"bound_sent::{HELD}", f"bound_sent:0:ask0:{HELD}", f"bound_sent:0:ask10:{HELD}",
    f"bound_sent:0:retry:{HELD}", f"bound_sent:0:ask1:agentpay:{HELD}", f"bound_sent:0:ask1:retry1:{HELD}", f"x{HELD}", f"{HELD}:x",
    f"bound_sent:0:ask1:{HELD}:x", f"{HELD}\n", f"bound_sent:0:ask1:{HELD}\n", "bound_sent:0:ask1:worker_error", "bound_sent:0:ask1",
    "bound_sent:0:ask1:outcome_unknown", "bound_sent:0:ask1:money_result_seen", f"bound_sent:0:ask1:money_result_seen:{HELD}",
    f"paid_sent:0:visa:{HELD}", "worker_error", "",
]


async def apply_341():
    """What the gated one-off does on Postgres (the file's one part, in one transaction); on SQLite, the table it leaves."""
    if IS_POSTGRES:
        from tests.shopify_live_link_cases import _one_part
        async with database.transaction():
            for statement in _one_part(MIGRATION):
                await database.execute(statement)
        return
    [row] = await database.fetch_all("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = :t", {"t": TABLE})
    codes = ", ".join(f"'{c}'" for c in sorted(h._CODES_308) + PAGE_CODES)
    create, n = re.subn(r"CHECK \(from_code IN \(.*?\)\)", lambda _: (
        f"CONSTRAINT {ledger.HELD_PAGE_CLOSE_AUDIT_CHECK} CHECK (from_code IN ({codes}))"), row["sql"], flags=re.S)
    assert n == 1
    await database.execute(f"DROP TABLE {TABLE}")
    await database.execute(create)
    for statement in h._SQLITE_TRIGGERS_308:
        await database.execute(statement)


@pytest.fixture(autouse=True)
async def _audit(_db, monkeypatch):
    await database.execute(f"DROP TABLE IF EXISTS {TABLE}")
    await h._apply_migration_308()
    await apply_341()
    monkeypatch.setenv(close.ENABLED_ENV, "1")
    monkeypatch.setenv("PIVOTA_ENV", "staging")
    monkeypatch.setenv(a2a_rail.A2A_RAIL_BASE_URL_ENV, w.BASE)
    monkeypatch.setenv(worker.CARD_RETRY_ENABLED_ENV, "1")
    yield


async def _set(pid, **columns):
    await database.execute(f"UPDATE a2a_rail_purchases SET {', '.join(f'{k} = :{k}' for k in columns)} WHERE id = :pid",
                           {**columns, "pid": pid})


async def _held(monkeypatch, *, second=False, before=None, regular=False, age=h.OLD):
    """The worker's own: its card ended (`regular`: was saved as a Mastercard that cannot pay here), another page was asked for,
    the step crashed when it stored the answer, and the next tick held the purchase. `before`: the code its page had."""
    pid = await (w._second_page() if second else w._binding())
    if before is not None:
        await _set(pid, last_error_code=before)
    if regular or "agentpay" in str(before):
        monkeypatch.setenv(a2a_rail.MC_FLAG, "1")
        monkeypatch.setenv(a2a_rail.A2A_RAIL_CHECKOUT_STEP_ENABLED_ENV, "1")
    card = {**w.ACTIVE, "id": "pm_2" if second else "pm_new", "status": "FAILED"}
    if regular:
        card = {**card, "status": "ACTIVE", "payment_brand": "mastercard"}

    async def breaks(*args, **kwargs):
        raise RuntimeError("no connection")
    rail = w.Rail().on(VIEW, w._methods(card)).on(ADD, w._new_page("pm_next"))
    with monkeypatch.context() as broken:
        broken.setattr(ledger, "store_binding_page_as_holder", breaks)
        await w._tick_due(rail, pid)
    assert rail.actions() == [VIEW, ADD]
    quiet = w.Rail()
    await w._tick_due(quiet, pid)
    assert quiet.actions() == []  # held: nothing is read or sent for it any more
    await w._ago("pending_write_at", age, purchase_id=pid)
    await w._ago("state_entered_at", age + 600, purchase_id=pid)
    return pid


#: (how the worker got there, the code it left). Each is what the real worker writes.
REAL = {
    "first-try": (dict(), f"bound_sent:0:ask1:{HELD}"),
    "second-try": (dict(second=True), f"bound_sent:0:ask2:{HELD}"),
    "later-in-the-schedule": (dict(before="bound_sent:3"), f"bound_sent:3:ask1:{HELD}"),
    "agentpay-first-try": (dict(before="bound_sent:0:agentpay"), f"bound_sent:0:agentpay:ask1:{HELD}"),
    "agentpay-second-try": (dict(before="bound_sent:1:agentpay:retry1"), f"bound_sent:1:agentpay:ask2:{HELD}"),
    "regular-mastercard": (dict(regular=True), HELD),
    "regular-mastercard-later": (dict(regular=True, before="bound_sent:2"), f"bound_sent:2:{HELD}"),
    "regular-mastercard-on-a-second-page": (dict(regular=True, second=True), f"bound_sent:0:retry1:{HELD}"),
}


@pytest.mark.parametrize("how", sorted(REAL))
async def test_the_worker_s_own_held_page_closes_with_its_record(monkeypatch, how):
    import jobs.a2a_rail_operator as operator
    shape, code = REAL[how]
    pid = await _held(monkeypatch, **shape)
    row = await h._raw(pid)
    assert (row["last_error_code"], row["pending_write"], row["state"]) == (code, ADD, "needs_payment_method")
    assert row["buyer_action_url"] and row["payment_method_id"]
    _, listed, _ = await h._op("list-held")
    assert [(x["id"], x["ended_by"]) for x in listed] == [(pid, operator.WAIT_COMMAND)]
    status, [preview], text = await h._op("close-held-wait", "--purchase-id", pid, *h._evidence(pid))
    assert (status, preview["reason"], preview["fence"]["held_for"]) == (0, "eligible", "another_card_page")
    assert preview["fence"]["set_but_must_be_empty"] == [] and await h._raw(pid) == row
    for secret in (row["payment_method_id"], row["buyer_action_url"], str(row["member_id"]), w.EMAIL):
        assert secret not in text
    status, out, _ = await h._apply(pid)
    assert (status, out["outcome"]) == (0, "resolved")
    ended = await h._raw(pid)
    assert (ended["state"], ended["last_error_code"]) == ("failed", "operator_confirmed_not_charged")
    gone = ("pending_write", "pending_write_at", "buyer_action_kind", "buyer_action_url", "buyer_action_expires_at", "buyer_email",
            "shipping_address", "claimed_by")
    assert [c for c in gone if ended[c] is not None] == [] and ended["terminal_at"] is not None
    record = await h._record(pid)
    assert (record["from_code"], record["from_pending_write"], record["operator_ref"]) == (code, ADD, "ops-1")
    # Ended for good: no worker touches it, and the same evidence reads as done.
    quiet = w.Rail()
    await w._tick_due(quiet, pid)
    assert quiet.actions() == [] and (await h._raw(pid))["state"] == "failed"


async def test_a_new_card_s_price_and_order_lock_do_not_stop_the_close(monkeypatch):
    """The buyer asked for a new card after the order was priced: those stay on the row, which names no token."""
    pid = await _held(monkeypatch)
    await _set(pid, quote_id="q_1", order_id="ord_1", quoted_total_minor=4650, card_new_requested_at=datetime.now(timezone.utc))
    assert (await h._apply(pid))[0] == 0
    assert (await h._raw(pid))["state"] == "failed"


MORE = {"payment_token_id": "tok_1", "final_total_minor": 1, "merchant_order_id": "m_1", "checkout_task_id": "t_1",
        "card_confirmed_at": "now", "terminal_at": "now", "order_id": "vic:ord_1"}


def test_every_column_that_must_be_empty_is_tried_and_is_in_the_write():
    assert set(MORE) - {"order_id"} == set(ledger.HELD_PAGE_MUST_BE_EMPTY)
    assert set(re.findall(r"(\w+) IS NULL", ledger._CLOSE_HELD_PAGE_SQL)) == set(MORE)
    allowed = {"payment_method_id", "buyer_action_kind", "buyer_action_url", "quote_id", "order_id", "quoted_total_minor",
               "card_new_requested_at"}
    assert set(ledger.HELD_WAIT_MUST_BE_EMPTY) - set(ledger.HELD_PAGE_MUST_BE_EMPTY) == allowed
    for sql, schema in ((ledger._CLOSE_HELD_PAGE_SQL, "public"), (ledger._CLOSE_HELD_PAGE_SQL_SQLITE, "main")):
        assert sql.count(f"UPDATE {schema}.a2a_rail_purchases") == 1


async def _sql_alone(pid, raw, code, **change):
    """The ledger's own write with the row's fence: what it does when Python would have let it through."""
    row = {**await ledger.get_held_wait_candidate(pid), "last_error_code": f"bound_sent:0:ask1:{HELD}", "pending_write": ADD}
    evidence = close.Evidence("stmt-sql", "ef" * 32, datetime.now(timezone.utc), "conversation_id", f"pvt-{pid}-ab")
    return await ledger.close_held_wait(
        pid, code="x", expected_code=code, fence={**raw, **change}, min_age_seconds=3600, page=True,
        audit=close.audit_record(row, evidence=evidence, operator="ops-1", origin=w.BASE, digest="ef" * 32))


@pytest.mark.parametrize("column", sorted(MORE))
async def test_a_token_a_checkout_an_order_or_a_confirmed_card_is_refused_by_both(monkeypatch, column):
    pid = await _held(monkeypatch)
    fence, raw = await h._fence(pid), (await ledger.get_held_wait_candidate(pid))["_raw_fence"]
    await _set(pid, **{column: datetime.now(timezone.utc) if MORE[column] == "now" else MORE[column]})
    before = await h._raw(pid)
    assert (await h._fence(pid))["set_but_must_be_empty"] == [column]
    assert (await h._apply(pid, fence=fence))[1]["reason"] == "more_than_a_card_request_on_the_row"
    assert not await _sql_alone(pid, raw, fence["code"])
    assert await h._raw(pid) == before and await h._records() == 0


@pytest.mark.parametrize("code", [c for c in BAD_CODES if "\n" not in c and c])
async def test_a_money_answer_or_any_other_code_is_refused(monkeypatch, code):
    pid = await _held(monkeypatch)
    fence = await h._fence(pid)
    await _set(pid, last_error_code=code)
    before = await h._raw(pid)
    assert (await h._preview(pid))[1] == "not_a_held_wait"
    assert (await h._apply(pid, fence={**fence, "code": code}))[1]["reason"] == "not_a_held_wait"
    assert close.may_close(before) is False and await h._raw(pid) == before and await h._records() == 0


@pytest.mark.parametrize("change", [{"buyer_action_url": None}, {"buyer_action_kind": None}, {"buyer_action_kind": "approval"},
                                    {"payment_method_id": None}])
async def test_a_row_without_its_whole_page_is_refused_by_both(monkeypatch, change):
    pid = await _held(monkeypatch)
    fence, raw = await h._fence(pid), (await ledger.get_held_wait_candidate(pid))["_raw_fence"]
    await _set(pid, **change)
    before = await h._raw(pid)
    assert (await h._apply(pid, fence=fence))[1]["reason"] == "no_card_page_on_the_row"
    assert not await _sql_alone(pid, raw, fence["code"])
    assert await h._raw(pid) == before


@pytest.mark.parametrize("write", [None, "payment.method-add-required-card#bound", "payment.token-setup#submit"])
async def test_only_the_card_request_is_closed(monkeypatch, write):
    pid = await _held(monkeypatch)
    await _set(pid, pending_write=write)
    before = await h._raw(pid)
    assert (await h._preview(pid))[1] == "not_a_card_request"
    raw = (await ledger.get_held_wait_candidate(pid))["_raw_fence"]
    assert not await _sql_alone(pid, raw, before["last_error_code"])
    assert await h._raw(pid) == before


async def test_each_sql_fence_holds_without_the_python(monkeypatch):
    pid = await _held(monkeypatch)
    raw, code = (await ledger.get_held_wait_candidate(pid))["_raw_fence"], (await h._raw(pid))["last_error_code"]
    before = await h._raw(pid)
    other = datetime(2026, 1, 1, tzinfo=timezone.utc)
    for field, value in (("payment_method_id", "pm_other"), ("pending_write", "x"), ("state_entered_at", other), ("pending_write_at", other)):
        value = value if IS_POSTGRES or isinstance(value, str) else str(value)
        assert not await _sql_alone(pid, raw, code, **{field: value}), field
    assert not await _sql_alone(pid, raw, f"bound_sent:0:ask2:{HELD}")
    for state in ("opened", "quoting", "paying", "failed"):
        await _set(pid, state=state)
        assert not await _sql_alone(pid, raw, code), state
    await _set(pid, state="needs_payment_method")
    assert await h._raw(pid) == before and await h._records() == 0
    assert await _sql_alone(pid, raw, code)


async def test_a_page_stored_between_the_decision_and_the_write_is_not_closed(monkeypatch):
    pid = await _held(monkeypatch)
    fence, real = await h._fence(pid), ledger.get_held_wait_candidate

    async def then_moves(purchase_id):
        row = await real(purchase_id)
        await _set(pid, payment_method_id="pm_next")
        return row
    monkeypatch.setattr(ledger, "get_held_wait_candidate", then_moves)
    status, [out], _ = await h._op("close-held-wait", "--purchase-id", pid, *h._evidence(pid), "--apply", "--operator", "ops-1",
                                   "--expect-env", "staging", *h._expected(fence))
    assert (status, out["reason"]) == (3, "fence_lost") and (await h._raw(pid))["state"] == "needs_payment_method"


async def test_the_hour_the_statement_and_the_flag_are_asked_for_here_too(monkeypatch):
    pid = await _held(monkeypatch, age=3500)
    assert (await h._preview(pid))[1] == "asked_too_recently"
    await w._ago("pending_write_at", h.OLD, purchase_id=pid)
    assert (await h._preview(pid, h._evidence(pid, ref="pvt-ap_" + "0" * 24 + "-ab")))[1] == (
        "provider_reference_does_not_name_this_purchase")
    assert (await h._op("close-held-wait", "--purchase-id", pid, "--apply"))[0] == 2  # no evidence, no fence, no operator
    fence = await h._fence(pid)
    monkeypatch.setenv(close.ENABLED_ENV, "0")
    assert (await h._apply(pid, fence=fence))[1]["reason"] == "close_held_wait_disabled"
    assert (await h._raw(pid))["state"] == "needs_payment_method"


async def test_until_341_is_applied_a_held_page_is_refused_by_name(monkeypatch):
    pid = await _held(monkeypatch)
    await database.execute(f"DROP TABLE {TABLE}")
    await h._apply_migration_308()
    assert await ledger.held_wait_close_audit_ready() and not await ledger.held_page_close_audit_ready()
    before = await h._raw(pid)
    assert (await h._apply(pid))[1]["reason"] == "held_page_close_audit_not_ready"
    assert await h._raw(pid) == before and await h._records() == 0
    await apply_341()
    assert await ledger.held_page_close_audit_ready() and (await h._apply(pid))[0] == 0


async def test_the_record_s_check_and_the_close_take_exactly_the_same_codes():
    """Each code of either kind, and none of the others, by both. The real worker's (REAL) are among them."""
    good = sorted(h._CODES_308) + PAGE_CODES
    assert {code for _, code in REAL.values()} <= set(good) and max(map(len, good)) <= 64
    for code in good + BAD_CODES:
        assert bool(close._HELD_CODE_RE.match(code) or close._CARD_PAGE_CODE_RE.match(code)) is (code in good), code
    sample = [c for i, c in enumerate(PAGE_CODES) if i < 38 or i % 37 == 0] + sorted(h._CODES_308)
    for n, code in enumerate(sample):
        await h._insert_308(h._row_308(purchase_id=f"ap_{n:024d}", from_code=code, evidence_reference=f"r{n}",
                                       evidence_file_sha256=f"{n:04d}" * 16))
    for n, code in enumerate(BAD_CODES):
        with pytest.raises(Exception, match="(?i)check"):
            await h._insert_308(h._row_308(purchase_id=f"ap_{900 + n:024d}", from_code=code, evidence_reference=f"b{n}",
                                           evidence_file_sha256=f"{900 + n:04d}" * 16))
    assert await h._records() == len(sample)


def test_nothing_applies_341_by_itself():
    assert MIGRATION.name.endswith(".sql.disabled") and "schema-guard-exempt" in MIGRATION.read_text("utf-8")
    hits = [p.relative_to(_REPO).as_posix() for d in ("db", "services", "routes", "jobs", "scripts") for p in (_REPO / d).rglob("*")
            if p.is_file() and p.suffix in (".py", ".sql", ".sh", ".disabled")
            and re.search(rf"ADD CONSTRAINT\s+{ledger.HELD_PAGE_CLOSE_AUDIT_CHECK}", p.read_text("utf-8", errors="ignore"))]
    assert hits == [MIGRATION.relative_to(_REPO).as_posix()]


def test_341_and_its_down_file_are_read_by_the_runner_that_applies_them():
    from scripts.ops import apply_parted_migration as runner

    root = Path(__file__).resolve().parents[1] / "db" / "migrations"
    for name in ("341_a2a_held_card_page_close.sql.disabled", "down/341_a2a_held_card_page_close_down.sql"):
        assert runner.run([str(root / name)], out=lambda *_: None) == 0, name  # a dry run: no connection is made
