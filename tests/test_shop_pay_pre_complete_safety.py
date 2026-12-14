"""The Shop Pay rail's safety items before SHOP_PAY_COMPLETE_ENABLED (ADR-036; the be#3096 review), on SQLite.

  H5  the runtime stop (db/shop_pay_rail_stops): read before the fresh store read, and inside the journal's own UPDATE,
      so a stop written at any moment before the begin is kept; unreadable is stopped; a completed amount other than
      the tap writes one itself; the operator script stops at once and clears only with --apply.
  H6  the held-complete alert: written by the poll job with the worker's flag OFF too, rate-limited, and read by the
      alert definition's own filter (the real line, the real filter).
  L2  the pilot fence matches a store with or without `www.`.
  L3  a store call connects only to the addresses checked for its name; a refused name or sibling makes no call; one
      call ends within its deadline.
  L4  a tick starts no step after its budget and gives the claims it did not step back at once.

Same fake store as tests/test_shop_pay_rail_worker.py (an httpx MockTransport behind the sender's client). Postgres
(migration 323, the begin's statement, dump and restore): tests/test_shop_pay_rail_stops_postgres.py.
"""
from __future__ import annotations

import asyncio
import json
import logging
import sys
import time
from pathlib import Path

import httpcore
import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from db.database import IS_POSTGRES, database  # noqa: E402
from db import shop_pay_rail_stops as stops  # noqa: E402
import db.shop_pay_rail_ledger as ledger  # noqa: E402
import jobs.shop_pay_rail_purchase_poll as job  # noqa: E402
from services import pinned_fetch  # noqa: E402
from services.payment_orchestration import router  # noqa: E402
from services.payment_orchestration import shop_pay_complete as store  # noqa: E402
from services.payment_orchestration import shop_pay_rail_worker as worker  # noqa: E402

from test_shop_pay_rail_worker import (  # noqa: E402,F401 - fixtures and helpers of the worker's own tests
    STORE, WORKER, _db, _due, _env, _open, _row, _tap, _tick, _to_awaiting_pay, checkout, fake)
from test_money_path_alerts import _hits, defs  # noqa: E402,F401 - the definitions file and its filter evaluator

pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="the SQLite arm; Postgres is the _postgres file")
#: Taken at import: the worker's `_env` fixture replaces it with a fake for every test.
_REAL_RESOLVE_PUBLIC = store._resolve_public


def _alert_lines(caplog, event):
    return [r.getMessage() for r in caplog.records
            if r.getMessage().startswith("money_alert: ") and f'"event":"{event}"' in r.getMessage()]


@pytest.fixture(autouse=True)
def _pivota_logger_to_caplog(caplog):
    """utils/money_alerts writes through the "pivota" logger, which does not propagate: hand its lines to caplog."""
    from utils.logger import logger as pivota

    pivota.addHandler(caplog.handler)
    caplog.set_level(logging.WARNING)
    yield
    pivota.removeHandler(caplog.handler)


@pytest.fixture(autouse=True)
def _alert_clock():
    job._last_held_alert.clear()
    yield
    job._last_held_alert.clear()


async def _ready_to_send(fake):
    pid = await _to_awaiting_pay(fake)
    await _tap(pid)
    await _due(pid)
    return pid


# ── H5: the stop ─────────────────────────────────────────────────────────────────────────────

async def test_an_active_stop_makes_no_store_call_and_begins_nothing(fake):
    pid = await _ready_to_send(fake)
    assert await stops.stop_completes(stop_trigger="operator", reason="drill", stopped_by="ops-a")
    calls = len(fake.calls)
    assert (await _tick()) == {"complete_stopped": 1}
    row = await _row(pid)
    assert row["state"] == "awaiting_pay" and row["complete_started_at"] is None
    assert row["last_error_code"] == "complete_stopped"
    assert len(fake.calls) == calls, "a stopped rail reads nothing from the store either"


async def test_a_stop_written_during_the_fresh_read_is_kept_by_the_begin_itself(fake, monkeypatch):
    """The race the gate's read cannot close: the stop lands after it. The journal's UPDATE reads the stop too."""
    pid = await _ready_to_send(fake)
    real_get = store.get_checkout

    async def get_then_stop(row, **kw):
        answer = await real_get(row, **kw)
        assert await stops.stop_completes(stop_trigger="operator", reason="race", stopped_by="ops-b")
        return answer

    monkeypatch.setattr(store, "get_checkout", get_then_stop)
    assert (await _tick()) == {"journal_not_written": 1}
    row = await _row(pid)
    assert row["state"] == "awaiting_pay" and row["complete_started_at"] is None
    assert "complete_checkout" not in fake.tools()


async def test_the_begin_refuses_under_a_stop_whoever_calls_it(fake):
    pid = await _ready_to_send(fake)
    await stops.stop_completes(stop_trigger="operator", reason="direct", stopped_by="ops-c")
    row = await _row(pid)
    await database.execute("UPDATE shop_pay_purchases SET claimed_by = :w WHERE id = :id", {"w": WORKER, "id": pid})
    assert await ledger.begin_complete_as_holder(pid, WORKER, checkout_fingerprint=row["pay_checkout_fingerprint"]) is None
    await stops.clear_stop(cleared_by="ops-c", clear_note="drill over")
    assert await ledger.begin_complete_as_holder(pid, WORKER, checkout_fingerprint=row["pay_checkout_fingerprint"])


async def test_a_cleared_stop_lets_the_purchase_complete(fake):
    pid = await _ready_to_send(fake)
    await stops.stop_completes(stop_trigger="operator", reason="drill", stopped_by="ops-a")
    assert (await _tick()) == {"complete_stopped": 1}
    cleared = await stops.clear_stop(cleared_by="ops-a", clear_note="checked the store, fine")
    assert cleared["cleared_by"] == "ops-a" and cleared["cleared_at"] is not None
    await _due(pid)
    assert (await _tick()) == {"completed": 1}
    assert fake.tools().count("complete_checkout") == 1


async def test_an_unreadable_stop_table_is_a_stop(fake, caplog):
    pid = await _ready_to_send(fake)
    await database.execute("DROP TABLE shop_pay_rail_stops")
    assert await stops.complete_stopped() is True
    assert (await _tick()) == {"complete_stopped": 1}
    assert "complete_checkout" not in fake.tools()
    assert (await _row(pid))["complete_started_at"] is None


async def test_a_begin_that_raises_sends_nothing(fake, monkeypatch):
    """The gate's read said not stopped, then the table went (or any database error at the begin): no journal we know
    of, so nothing is sent."""
    pid = await _ready_to_send(fake)

    async def not_stopped():
        return False

    monkeypatch.setattr(stops, "complete_stopped", not_stopped)
    await database.execute("DROP TABLE shop_pay_rail_stops")
    assert (await _tick()) == {"journal_not_written": 1}
    assert "complete_checkout" not in fake.tools()
    assert (await _row(pid))["state"] == "awaiting_pay"


async def test_the_flags_are_read_again_right_before_the_begin(fake, monkeypatch):
    pid = await _ready_to_send(fake)
    real_get = store.get_checkout

    async def get_then_kill(row, **kw):
        answer = await real_get(row, **kw)
        monkeypatch.setenv(store.KILL_SWITCH_ENV, "on")
        return answer

    monkeypatch.setattr(store, "get_checkout", get_then_kill)
    assert (await _tick()) == {"complete_sender_off": 1}
    assert "complete_checkout" not in fake.tools()
    assert (await _row(pid))["complete_started_at"] is None


async def test_one_active_stop_at_most_and_a_second_stop_keeps_the_first(fake, caplog):
    first = await stops.stop_completes(stop_trigger="operator", reason="one", stopped_by="ops-a")
    assert first and first["stop_id"].startswith("sps_")
    assert await stops.stop_completes(stop_trigger="amount_mismatch", reason="two", stopped_by="shop_pay_complete") is None
    assert (await stops.active_stop())["stop_id"] == first["stop_id"]
    assert len(_alert_lines(caplog, "shop_pay_complete_stopped")) == 1, "a stop that wrote nothing pages nothing"
    await stops.clear_stop(cleared_by="ops-a", clear_note="ok")
    assert await stops.active_stop() is None
    assert await stops.clear_stop(cleared_by="ops-a", clear_note="again") is None
    assert await stops.stop_completes(stop_trigger="operator", reason="three", stopped_by="ops-a")


@pytest.mark.parametrize("kwargs", [
    dict(stop_trigger="someone", reason="x", stopped_by="ops"),
    dict(stop_trigger="operator", reason="Has Spaces", stopped_by="ops"),
    dict(stop_trigger="operator", reason="x", stopped_by=""),
    dict(stop_trigger="operator", reason="x", stopped_by="ops", purchase_id="a2a_123"),
])
async def test_a_stop_with_a_bad_argument_is_refused_before_any_write(fake, kwargs):
    with pytest.raises(ValueError):
        await stops.stop_completes(**kwargs)
    assert await stops.active_stop() is None


@pytest.mark.parametrize("by, note", [("", "why"), ("ops", ""), ("ops", "   "), ("ops", "line\nbreak")])
async def test_a_clear_names_a_person_and_says_why(fake, by, note):
    await stops.stop_completes(stop_trigger="operator", reason="x", stopped_by="ops")
    with pytest.raises(ValueError):
        await stops.clear_stop(cleared_by=by, clear_note=note)
    assert await stops.active_stop() is not None


async def test_the_table_itself_refuses_a_clear_without_a_person(fake):
    await stops.stop_completes(stop_trigger="operator", reason="x", stopped_by="ops")
    with pytest.raises(Exception):
        await database.execute("UPDATE shop_pay_rail_stops SET cleared_at = CURRENT_TIMESTAMP")
    with pytest.raises(Exception):
        await database.execute("INSERT INTO shop_pay_rail_stops (stop_id, stop_trigger, reason, stopped_by) "
                               "VALUES ('sps_x', 'operator', 'y', 'ops')")


@pytest.mark.parametrize("over", [{"totals": [{"type": "total", "amount": 9999}]}, {"currency": "CAD"}])
async def test_a_completed_amount_other_than_the_tap_stops_every_later_purchase(fake, caplog, defs, over):
    fake.answers["complete_checkout"] = checkout(status="completed", order={"id": "gid://shopify/Order/77"}, **over)
    pid = await _ready_to_send(fake)
    assert (await _tick()) == {"completed_amount_mismatch": 1}
    active = await stops.active_stop()
    assert active["stop_trigger"] == "amount_mismatch" and active["purchase_id"] == pid
    assert active["reason"] == "completed_amount_mismatch" and active["stopped_by"] == "shop_pay_complete"
    # The real lines, read by the definitions' own filters.
    [mismatch] = _alert_lines(caplog, "shop_pay_completed_amount_mismatch")
    assert _hits(defs, "[ts] ERROR - " + mismatch) == ["shop_pay_completed_amount_mismatch"]
    assert json.loads(mismatch.split(": ", 1)[1])["purchase_id"] == pid
    [stopped] = _alert_lines(caplog, "shop_pay_complete_stopped")
    assert _hits(defs, "[ts] ERROR - " + stopped) == ["shop_pay_complete_stopped"]
    # Another checkout (one checkout per purchase): the next purchase is not begun.
    second = checkout(id="gid://shopify/Checkout/test-2")
    fake.answers["create_checkout"] = fake.answers["get_checkout"] = second
    fake.answers["complete_checkout"] = checkout(status="completed", order={"id": "gid://shopify/Order/78"})
    other = await _to_awaiting_pay(fake)
    await _tap(other, second)
    await _due(other)
    assert (await _tick()) == {"complete_stopped": 1}
    assert (await _row(other))["complete_started_at"] is None


async def test_a_stop_that_cannot_be_written_after_a_mismatch_still_pages_and_settles(fake, caplog, monkeypatch):
    async def broken(**_kw):
        raise RuntimeError("down")

    monkeypatch.setattr(stops, "stop_completes", broken)
    fake.answers["complete_checkout"] = checkout(status="completed", order={"id": "gid://shopify/Order/77"},
                                                 currency="CAD")
    pid = await _ready_to_send(fake)
    assert (await _tick()) == {"completed_amount_mismatch": 1}
    assert (await _row(pid))["state"] == "completed"
    assert len(_alert_lines(caplog, "shop_pay_completed_amount_mismatch")) == 1


async def test_a_matching_completion_writes_no_stop(fake, caplog):
    await _ready_to_send(fake)
    assert (await _tick()) == {"completed": 1}
    assert await stops.active_stop() is None
    assert _alert_lines(caplog, "shop_pay_complete_stopped") == []


# ── H5: the operator script ──────────────────────────────────────────────────────────────────

def _script():
    import importlib.util

    path = Path(__file__).resolve().parents[1] / "scripts/ops/shop_pay_complete_stop.py"
    spec = importlib.util.spec_from_file_location("shop_pay_complete_stop", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def script(monkeypatch, capsys):
    async def noop():
        return None

    # The script connects and disconnects the app's database; the tests share it.
    monkeypatch.setattr(database, "connect", noop)
    monkeypatch.setattr(database, "disconnect", noop)
    module = _script()

    async def run(*argv):
        code = await module.run(list(argv))
        out = capsys.readouterr().out.strip().splitlines()
        report = json.loads(out[-1].split(": ", 1)[1]) if out else None
        return code, report

    return run


async def test_the_script_stops_at_once_and_clears_only_with_apply(fake, script):
    code, report = await script("status")
    assert (code, report["active"]) == (0, None)
    code, report = await script("stop", "--reason", "operator_hold", "--by", "ops-a")
    assert code == 0 and report["written"] is True and report["active"]["stopped_by"] == "ops-a"
    code, report = await script("stop", "--reason", "again", "--by", "ops-b")
    assert code == 0 and report["written"] is False and report["active"]["stopped_by"] == "ops-a"
    code, report = await script("clear", "--by", "ops-a", "--note", "looked")
    assert code == 0 and report["dry_run"] is True and report["would_clear"]["reason"] == "operator_hold"
    assert await stops.active_stop() is not None, "a dry run clears nothing"
    code, report = await script("clear", "--by", "ops-a", "--note", "looked", "--apply")
    assert code == 0 and report["cleared"]["cleared_by"] == "ops-a"
    assert await stops.active_stop() is None
    code, report = await script("clear", "--by", "ops-a", "--note", "nothing", "--apply")
    assert code == 1 and report["cleared"] is None


async def test_the_script_refuses_bad_input_and_bad_usage(fake, script):
    code, report = await script("stop", "--reason", "Bad Reason", "--by", "ops-a")
    assert code == 1 and "refused" in report
    assert await stops.active_stop() is None
    code, _ = await script("stop", "--reason", "x")
    assert code == 2


# ── H6: the held-complete alert ──────────────────────────────────────────────────────────────

async def _held(fake):
    fake.answers["complete_checkout"] = httpx.ReadTimeout("slow store")
    pid = await _ready_to_send(fake)
    assert (await _tick()) == {"complete_outcome_unknown": 1}
    assert (await _row(pid))["state"] == "completing"
    return pid


async def test_a_long_held_complete_pages_with_the_worker_off_and_at_most_once_per_window(
        fake, caplog, defs, monkeypatch):
    pid = await _held(fake)
    monkeypatch.setattr(job, "HELD_ALERT_AFTER_SECONDS", 1)
    await asyncio.sleep(2.1)  # SQLite's clock has whole seconds
    monkeypatch.delenv(job.SHOP_PAY_RAIL_WORKER_ENABLED_ENV)
    assert await job.run_shop_pay_rail_purchase_poll() == {"skipped": "disabled", "completing_held_long": 1}
    [line] = _alert_lines(caplog, "shop_pay_completing_held_long")
    assert _hits(defs, "[ts] ERROR - " + line) == ["shop_pay_completing_held_long"]
    body = json.loads(line.split(": ", 1)[1])
    assert body["held"] == 1 and body["first_purchase_id"] == pid and body["oldest_minutes"] == 0
    await job.run_shop_pay_rail_purchase_poll()
    assert len(_alert_lines(caplog, "shop_pay_completing_held_long")) == 1, "rate-limited"
    monkeypatch.setattr(job, "HELD_ALERT_EVERY_SECONDS", 0)
    await job.run_shop_pay_rail_purchase_poll()
    assert len(_alert_lines(caplog, "shop_pay_completing_held_long")) == 2


async def test_a_complete_held_for_less_than_the_limit_pages_nothing(fake, caplog):
    await _held(fake)
    assert await job.alert_long_held_completing() == 0
    assert _alert_lines(caplog, "shop_pay_completing_held_long") == []


async def test_a_read_that_fails_is_no_alert_and_no_crash(fake, caplog, monkeypatch):
    async def broken(**_kw):
        raise RuntimeError("db down")

    monkeypatch.setattr(ledger, "long_held_completing", broken)
    assert await job.alert_long_held_completing() is None
    assert _alert_lines(caplog, "shop_pay_completing_held_long") == []


async def test_the_long_held_read_counts_only_completing_rows(fake):
    await _held(fake)
    second = checkout(id="gid://shopify/Checkout/test-2")
    fake.answers["create_checkout"] = fake.answers["get_checkout"] = second
    other = await _to_awaiting_pay(fake)  # awaiting_pay, never begun
    found = await ledger.long_held_completing(older_than_seconds=1)
    assert found["held"] == 0
    await asyncio.sleep(2.1)
    found = await ledger.long_held_completing(older_than_seconds=1)
    assert found["held"] == 1 and found["first_id"] != other and found["oldest_started_at"].tzinfo is not None


# ── L2: the fence, with or without www ───────────────────────────────────────────────────────

@pytest.mark.parametrize("fence", [STORE, f"www.{STORE}", f"WWW.{STORE.upper()}", f"other.example,www.{STORE}"])
async def test_the_fence_matches_the_store_with_or_without_www(fake, monkeypatch, fence):
    pid = await _ready_to_send(fake)
    monkeypatch.setenv(router.SHOP_PAY_RAIL_MERCHANTS_ENV, fence)
    assert (await _tick()) == {"completed": 1}
    assert (await _row(pid))["state"] == "completed"


@pytest.mark.parametrize("stored, fence, refused", [
    (f"www.{STORE}", STORE, None), (STORE, f"www.{STORE}", None), (f"WWW.{STORE.upper()}", STORE, None),
    (f"shop.{STORE}", STORE, "merchant_not_in_pilot"), ("not a domain", STORE, "merchant_not_in_pilot"),
])
async def test_the_senders_fence_reads_the_stored_domain_as_one_store(fake, monkeypatch, stored, fence, refused):
    """The stored domain as the door wrote it, `www.` or not, against the fence as an operator typed it."""
    pid = await _ready_to_send(fake)
    row = {**(await _row(pid)), "claimed_by": WORKER, "merchant_domain": stored}
    monkeypatch.setenv(router.SHOP_PAY_RAIL_MERCHANTS_ENV, fence)
    assert store._gate_refusal(row, WORKER) == refused


@pytest.mark.parametrize("domain", [STORE, f"www.{STORE}", STORE.upper()])
def test_the_create_route_fence_matches_with_or_without_www(monkeypatch, domain):
    monkeypatch.setenv(router.SHOP_PAY_RAIL_CREATE_ENABLED_ENV, "on")
    monkeypatch.setenv(router.SHOP_PAY_RAIL_MERCHANTS_ENV, f"www.{STORE}")
    kwargs = dict(agent_id="agent_shoppay_worker_test", market_country="US", item_source="cart_link", currency="USD",
                  worker_alive=True)
    assert router.shop_pay_unavailable_reason(merchant_domain=domain, **kwargs) is None
    assert router.shop_pay_unavailable_reason(merchant_domain="other.example", **kwargs) == "merchant_not_in_pilot"
    assert router.shop_pay_unavailable_reason(merchant_domain="not a domain", **kwargs) == "merchant_not_in_pilot"


# ── L3: the pinned connection ────────────────────────────────────────────────────────────────

class _Inner:
    def __init__(self, refuse=()):
        self.connects = []
        self.refuse = set(refuse)

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        self.connects.append((host, port))
        if host in self.refuse:
            raise httpcore.ConnectError("refused")
        return "stream"

    async def sleep(self, seconds):
        return None


async def test_the_backend_connects_a_name_only_to_its_checked_addresses_in_order():
    backend = store._PinnedBackend({STORE: ["192.0.2.1", "192.0.2.2"]})
    backend._inner = _Inner(refuse={"192.0.2.1"})
    assert await backend.connect_tcp(STORE.upper(), 443) == "stream"
    assert backend._inner.connects == [("192.0.2.1", 443), ("192.0.2.2", 443)], "a name never reaches DNS again"
    for host, port in (("evil.example", 443), (STORE, 80)):
        with pytest.raises(httpcore.ConnectError):
            await backend.connect_tcp(host, port)
    assert len(backend._inner.connects) == 2
    with pytest.raises(httpcore.ConnectError):
        await backend.connect_unix_socket("/tmp/x")


async def test_every_store_call_goes_through_a_pinned_transport():
    transport = store._PinnedTransport({STORE: ["192.0.2.1"]})
    assert isinstance(transport._pool._network_backend, store._PinnedBackend)
    assert transport._pool._network_backend._pins == {STORE: ["192.0.2.1"]}


async def test_a_name_with_one_private_address_is_refused_and_no_call_is_made(fake, monkeypatch):
    async def resolver(host):
        return ["93.184.215.14", "10.0.0.5"]

    monkeypatch.setattr(store, "_resolve_public", _REAL_RESOLVE_PUBLIC)
    monkeypatch.setattr(pinned_fetch, "_resolve", resolver)
    assert await store._resolve_public(STORE) == []
    row = {"merchant_domain": STORE, "store_checkout_id": "c1"}
    with pytest.raises(store.StoreCallError) as err:
        await store.get_checkout(row, bearer="t")
    assert err.value.reason == "merchant_domain_not_public" and fake.calls == []


async def test_a_public_name_resolves_to_its_checked_addresses(monkeypatch):
    async def resolver(host):
        assert host == STORE
        return ["93.184.215.14", "2606:2800:21f:cb07:6820:80da:af6b:8b2c", "93.184.215.14"]

    monkeypatch.setattr(pinned_fetch, "_resolve", resolver)
    assert await pinned_fetch.resolve_public_addresses(STORE.upper()) == [
        "93.184.215.14", "2606:2800:21f:cb07:6820:80da:af6b:8b2c"]


async def test_a_hop_to_a_sibling_that_does_not_check_out_is_refused(fake, monkeypatch):
    fake.redirect["get_checkout"] = 301

    async def resolver(host):
        return ["192.0.2.10"] if host == STORE else []

    monkeypatch.setattr(store, "_resolve_public", resolver)
    with pytest.raises(store.StoreCallError) as err:
        await store.get_checkout({"merchant_domain": STORE, "store_checkout_id": "c1"}, bearer="t")
    assert err.value.reason == "http_301"
    assert [c["host"] for c in fake.calls] == [STORE], "the sibling is never called"


async def test_a_hop_pins_the_sibling_with_its_own_addresses(fake, monkeypatch):
    fake.redirect["get_checkout"] = 301
    seen = {}
    real_transport = store._PinnedTransport

    def spy(pins):
        seen["pins"] = pins
        return real_transport(pins)

    async def resolver(host):
        return {STORE: ["192.0.2.10"], f"www.{STORE}": ["192.0.2.20"]}[host]

    monkeypatch.setattr(store, "_resolve_public", resolver)
    monkeypatch.setattr(store, "_PinnedTransport", spy)
    view = store.read_checkout(await store.get_checkout({"merchant_domain": STORE, "store_checkout_id": "c1"},
                                                        bearer="t"))
    assert view.checkout_id
    assert seen["pins"] == {STORE: ["192.0.2.10"], f"www.{STORE}": ["192.0.2.20"]}


async def test_one_store_call_ends_within_its_deadline(fake, monkeypatch):
    async def hang(*_a, **_kw):
        await asyncio.sleep(30)

    monkeypatch.setattr(store, "CALL_DEADLINE_SECONDS", 0.2)
    monkeypatch.setattr(store.ucp_transport, "_read_bounded", hang)
    started = time.monotonic()
    with pytest.raises(store.StoreCallError) as err:
        await store.get_checkout({"merchant_domain": STORE, "store_checkout_id": "c1"}, bearer="t")
    assert err.value.reason == "unreachable" and time.monotonic() - started < 5


async def test_a_complete_that_hangs_past_its_deadline_is_held_unknown_never_resent(fake, monkeypatch):
    pid = await _ready_to_send(fake)
    real = store.ucp_transport._read_bounded

    async def hang_on_complete(client, method, url, **kw):
        if b"complete_checkout" in kw.get("content", b""):
            await asyncio.sleep(30)
        return await real(client, method, url, **kw)

    monkeypatch.setattr(store, "CALL_DEADLINE_SECONDS", 0.5)
    monkeypatch.setattr(store.ucp_transport, "_read_bounded", hang_on_complete)
    assert (await _tick()) == {"complete_outcome_unknown": 1}
    row = await _row(pid)
    assert row["state"] == "completing" and row["complete_started_at"] is not None


# ── L4: the tick's budget ────────────────────────────────────────────────────────────────────

async def test_a_tick_past_its_budget_steps_nothing_more_and_gives_the_claims_back(fake):
    pids = [await _open() for _ in range(3)]
    times = iter([0.0, 0.0, 1000.0])

    counts = await worker.run_tick(WORKER, budget_seconds=10, clock=lambda: next(times))
    assert counts == {"awaiting_shop_login": 1, "deferred": 2}
    rows = [await _row(pid) for pid in pids]
    assert sorted(r["state"] for r in rows) == ["awaiting_shop_login", "opened", "opened"]
    assert all(r["claimed_by"] is None for r in rows), "no claim is left to go stale"
    for pid in pids:
        await _due(pid)
    assert (await _tick()) == {"awaiting_shop_login": 2, "waiting": 1}


def test_the_budget_and_the_call_deadline_fit_inside_the_jobs_run_deadline():
    from services import audit_scheduler

    run_deadline = audit_scheduler.run_deadline_for("shop_pay_rail_purchase_poll")
    # A step started just before the budget ends: two store calls at their deadline, plus the writes.
    assert worker.TICK_STEP_BUDGET_SECONDS + 2 * store.CALL_DEADLINE_SECONDS + 30 < run_deadline
    assert worker.STALE_LEASE_SECONDS > run_deadline, "a lease is taken back only once its tick has ended"
