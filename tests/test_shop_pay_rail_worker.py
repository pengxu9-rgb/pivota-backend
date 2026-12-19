"""The Shop Pay rail's worker and its one complete_checkout sender (ADR-036 D2, D3), on SQLite.

The store is a fake UCP door (an httpx MockTransport behind shop_pay_complete's client): every call it gets is kept,
so each test checks what was sent, how many times, with which key and token, and what was never sent. The ledger's
new writes run on Postgres in tests/test_shop_pay_rail_worker_postgres.py.
"""
from __future__ import annotations

import asyncio
import ast
import base64
import json
import logging
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from db.database import IS_POSTGRES, database  # noqa: E402
from db.schema_guard import ensure_required_schema_light  # noqa: E402
import db.shop_pay_rail_ledger as ledger  # noqa: E402
import jobs.shop_pay_rail_purchase_poll as job  # noqa: E402
from services.payment_orchestration import router  # noqa: E402
from services.payment_orchestration import shop_pay_complete as store  # noqa: E402
from services.payment_orchestration import shop_pay_login as login  # noqa: E402
from services.payment_orchestration import shop_pay_rail_worker as worker  # noqa: E402

pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="the SQLite arm; Postgres is the _postgres file")

ROOT = Path(__file__).resolve().parents[1]
AGENT = "agent_shoppay_worker_test"
OWNER = "c" * 64
STORE = "brand.example"
WORKER = "sp-test-worker-1"
BUYER_TOKEN = "buyer-linked-token-for-tests"
CHECKOUT_ID = "gid://shopify/Checkout/test-1"
INSTRUMENT = "spw_instr_test1"
LABEL = "Shop Pay · Visa •••• 4242"
STREET = "1 Test Street"


def _key_ring() -> str:
    return "k1:" + base64.urlsafe_b64encode(b"\x09" * 32).rstrip(b"=").decode()


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv(login.TOKEN_KEYS_ENV, _key_ring())
    monkeypatch.setenv(store.SENDER_ENABLED_ENV, "on")
    monkeypatch.delenv(store.KILL_SWITCH_ENV, raising=False)
    monkeypatch.setenv(store.MAX_TOTAL_ENV, "USD:10000")
    monkeypatch.setenv(router.SHOP_PAY_RAIL_ENABLED_ENV, "on")
    monkeypatch.setenv(router.SHOP_PAY_RAIL_PILOT_AGENT_IDS_ENV, AGENT)
    monkeypatch.delenv(router.SHOP_PAY_RAIL_MARKETS_ENV, raising=False)
    monkeypatch.delenv(router.SHOP_PAY_RAIL_MERCHANTS_ENV, raising=False)
    monkeypatch.setenv(job.SHOP_PAY_RAIL_WORKER_ENABLED_ENV, "on")
    monkeypatch.setattr(store, "_resolve_public", lambda host: asyncio.sleep(0, result=["192.0.2.10"]))


@pytest.fixture(autouse=True)
async def _db():
    if not database.is_connected:
        await database.connect()
    for table in ("shop_pay_purchases", "shop_pay_rail_worker_heartbeat", "shop_pay_rail_stops"):
        await database.execute(f"DROP TABLE IF EXISTS {table}")
    await ensure_required_schema_light()
    yield


def checkout(**over):
    doc = {
        "ucp": {"status": "success", "payment_handlers": {"dev.shopify.shop_pay": [{"id": "shop_pay"}]}},
        "id": CHECKOUT_ID, "status": "ready_for_complete", "currency": "USD",
        "line_items": [{"id": "line-1", "item": {"id": "gid://shopify/ProductVariant/4242"}, "quantity": 1}],
        "totals": [{"type": "subtotal", "amount": 1999}, {"type": "fulfillment", "amount": 500},
                   {"type": "tax", "amount": 100}, {"type": "total", "amount": 2599}],
        "fulfillment": {"methods": [{"type": "shipping", "destinations": [{
            "id": "d1", "first_name": "Test", "last_name": "Buyer", "street_address": STREET,
            "address_locality": "Testville", "address_region": "CA", "postal_code": "90001",
            "address_country": "US"}]}]},
        "payment": {"instruments": [{"id": INSTRUMENT, "handler_id": "shop_pay", "type": "shop_pay",
                                     "selected": True, "display": {"description": "Visa •••• 4242"}}]},
    }
    doc.update(over)
    return doc


def _rpc(payload):
    return {"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": payload}}


def _refusal(*codes):
    text = json.dumps({"ucp": {"status": "error"}, "messages": [{"type": "error", "code": c} for c in codes]})
    return {"jsonrpc": "2.0", "id": 1, "result": {"isError": True, "content": [{"type": "text", "text": text}]}}


class FakeStore:
    """The store's UCP door. Each answer is a payload, RPC dict, HTTP response or exception."""

    def __init__(self):
        self.calls = []
        #: tool -> a redirect status the store's apex door answers with (to its www sibling), which then answers.
        self.redirect = {}
        self.answers = {"create_checkout": checkout(), "get_checkout": checkout(),
                        "complete_checkout": checkout(status="completed", order={
                            "id": "gid://shopify/Order/77", "permalink_url": f"https://{STORE}/orders/77"})}

    def tools(self):
        return [c["tool"] for c in self.calls]

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host in (STORE, f"www.{STORE}") and request.url.path == "/api/ucp/mcp"
        assert request.method == "POST"
        body = json.loads(request.content)
        tool = body["params"]["name"]
        self.calls.append({"tool": tool, "args": body["params"]["arguments"], "headers": dict(request.headers),
                           "host": request.url.host})
        if request.url.host == STORE and tool in self.redirect:
            return httpx.Response(self.redirect[tool], headers={"location": f"https://www.{STORE}/api/ucp/mcp"},
                                  stream=httpx.ByteStream(b""))
        answer = self.answers[tool]
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, httpx.Response):
            return answer
        rpc = answer if "jsonrpc" in answer else _rpc(answer)
        return httpx.Response(200, headers={"content-type": "application/json"},
                              stream=httpx.ByteStream(json.dumps(rpc).encode()))


@pytest.fixture
def fake(monkeypatch):
    shop = FakeStore()
    real = httpx.AsyncClient

    def client(**kwargs):
        assert kwargs.get("trust_env") is False and kwargs.get("follow_redirects") is False
        kw = kwargs
        return real(transport=httpx.MockTransport(shop.handler), **{k: v for k, v in kw.items() if not (k == "transport" and type(v).__name__ == "_PinnedTransport")})

    monkeypatch.setattr(store, "httpx", SimpleNamespace(AsyncClient=client))
    return shop


async def _row(pid):
    return await ledger.get_purchase_internal(pid)


async def _due(pid):
    await database.execute("UPDATE shop_pay_purchases SET next_poll_at = '2000-01-01 00:00:00' WHERE id = :id",
                           {"id": pid})


async def _tick():
    return await worker.run_tick(WORKER)


async def _open(**over):
    values = dict(agent_id=AGENT, agent_user_ref_hash=OWNER, merchant_domain=STORE,
                  checkout_url=f"https://{STORE}/cart/4242:1", market="US", currency="USD", our_price_minor=1999)
    values.update(over)
    return (await ledger.create_purchase(**values))["id"]


async def _signed_in(pid, *, expires_in=3600):
    sealed = login.token_cipher().encrypt(BUYER_TOKEN, aad=login.token_aad(pid, AGENT, OWNER))
    later = datetime.now(timezone.utc) + timedelta(seconds=expires_in)
    assert await ledger.record_buyer_token(pid, AGENT, OWNER, ciphertext=sealed, expires_at=later)


async def _to_awaiting_pay(fake, **over):
    pid = await _open(**over)
    assert (await _tick()) == {"awaiting_shop_login": 1}
    await _signed_in(pid)
    assert (await _tick()) == {"building_checkout": 1}
    assert (await _tick()) == {"awaiting_pay": 1}
    return pid


async def _tap(pid, payload=None, **over):
    view = store.read_checkout(payload or checkout())
    values = dict(total_minor=view.total_minor, currency="USD", instrument_label=view.instrument.label,
                  checkout_fingerprint=store.fingerprint(view), terms_version="v1")
    values.update(over)
    assert await ledger.record_pay_confirm(pid, AGENT, OWNER, **values)


# ── the whole path ───────────────────────────────────────────────────────────────────────────

async def test_one_purchase_goes_from_sign_in_to_one_complete(fake, caplog):
    caplog.set_level(logging.DEBUG)
    pid = await _to_awaiting_pay(fake)
    row = await _row(pid)
    assert row["state"] == "awaiting_pay" and row["buyer_action_kind"] == "pay_confirm"
    assert row["buyer_action_url"] is None
    assert row["store_checkout_id"] == CHECKOUT_ID and row["store_total_minor"] == 2599
    assert (row["store_shipping_minor"], row["store_tax_minor"]) == (500, 100)
    assert fake.tools() == ["create_checkout"]
    create = fake.calls[0]
    assert create["args"]["meta"]["idempotency-key"] == f"pvt-{pid}-create"
    assert create["headers"]["authorization"] == f"Bearer {BUYER_TOKEN}"
    assert create["args"]["checkout"]["line_items"] == [
        {"item": {"id": "gid://shopify/ProductVariant/4242"}, "quantity": 1}]
    assert set(create["args"]["checkout"]) == {"line_items", "attribution"}  # no payment, no buyer contact

    await _tap(pid)
    await _due(pid)
    assert (await _tick()) == {"completed": 1}
    assert fake.tools() == ["create_checkout", "get_checkout", "complete_checkout"]
    complete = fake.calls[-1]
    assert complete["args"]["meta"]["idempotency-key"] == f"pvt-{pid}-complete"
    assert complete["headers"]["authorization"] == f"Bearer {BUYER_TOKEN}"
    assert complete["args"]["id"] == CHECKOUT_ID
    assert complete["args"]["checkout"] == {"payment": {"instruments": [
        {"id": INSTRUMENT, "handler_id": "shop_pay", "type": "shop_pay", "selected": True}]}}
    row = await _row(pid)
    assert row["state"] == "completed" and row["complete_started_at"] is not None
    assert row["merchant_order_id"] == "gid://shopify/Order/77"
    assert row["merchant_order_status_url"] == f"https://{STORE}/orders/77"
    assert row["buyer_token_ciphertext"] is None and row["buyer_token_expires_at"] is None
    logged = caplog.text
    assert BUYER_TOKEN not in logged and STREET not in logged


async def test_a_completed_purchase_is_never_sent_again(fake):
    pid = await _to_awaiting_pay(fake)
    await _tap(pid)
    await _due(pid)
    await _tick()
    for _ in range(3):
        await database.execute("UPDATE shop_pay_purchases SET next_poll_at = '2000-01-01 00:00:00'")
        assert await _tick() == {}
    assert fake.tools().count("complete_checkout") == 1


# ── nothing is sent unless every rule holds ──────────────────────────────────────────────────

@pytest.mark.parametrize("setup, code", [
    (lambda m: m.delenv(store.SENDER_ENABLED_ENV), "complete_sender_off"),
    (lambda m: m.setenv(store.KILL_SWITCH_ENV, "on"), "complete_sender_off"),
    (lambda m: m.delenv(router.SHOP_PAY_RAIL_ENABLED_ENV), "shop_pay_rail_disabled"),
    (lambda m: m.setenv(store.MAX_TOTAL_ENV, "CAD:10000"), "complete_cap_unset"),
    (lambda m: m.setenv(router.SHOP_PAY_RAIL_PILOT_AGENT_IDS_ENV, "someone_else"), "agent_not_in_pilot"),
    (lambda m: m.setenv(router.SHOP_PAY_RAIL_MARKETS_ENV, "CA"), "market_unsupported"),
    (lambda m: m.setenv(router.SHOP_PAY_RAIL_MERCHANTS_ENV, "other.example"), "merchant_not_in_pilot"),
])
async def test_a_gate_that_does_not_hold_sends_nothing(fake, monkeypatch, setup, code):
    pid = await _to_awaiting_pay(fake)
    await _tap(pid)
    setup(monkeypatch)
    await _due(pid)
    assert (await _tick()) == {code: 1}
    row = await _row(pid)
    assert row["state"] == "awaiting_pay" and row["complete_started_at"] is None and row["last_error_code"] == code
    assert "complete_checkout" not in fake.tools()


async def test_no_pay_tap_no_send(fake):
    pid = await _to_awaiting_pay(fake)
    await _due(pid)
    assert (await _tick()) == {"waiting": 1}
    assert fake.tools() == ["create_checkout"]


@pytest.mark.parametrize("change", [
    {"totals": [{"type": "subtotal", "amount": 1999}, {"type": "fulfillment", "amount": 700},
                {"type": "tax", "amount": 100}, {"type": "total", "amount": 2799}]},
    {"currency": "CAD"},
    {"id": "gid://shopify/Checkout/another"},
    {"status": "incomplete", "currency": "CAD"},
    {"status": "incomplete", "order": {"id": "gid://shopify/Order/77"}},
    {"status": "complete_in_progress"},
    {"payment": {"instruments": [{"id": "spw_instr_other", "handler_id": "shop_pay", "type": "shop_pay",
                                  "selected": True, "display": {"description": "Visa •••• 4242"}}]}},
    {"fulfillment": {"methods": [{"type": "shipping", "destinations": [{
        "id": "d2", "street_address": "2 Other Street", "address_country": "US"}]}]}},
])
async def test_a_checkout_that_changed_after_the_tap_is_not_completed(fake, change):
    pid = await _to_awaiting_pay(fake)
    await _tap(pid)
    fake.answers["get_checkout"] = checkout(**change)
    await _due(pid)
    assert (await _tick()) == {"checkout_changed": 1}
    row = await _row(pid)
    assert row["state"] == "awaiting_pay" and row["complete_started_at"] is None
    assert row["pay_confirmed_at"] is None
    assert "complete_checkout" not in fake.tools()


async def test_status_alone_does_not_require_a_second_tap(fake):
    pid = await _to_awaiting_pay(fake)
    await _tap(pid)
    tapped = await _row(pid)
    fake.answers["get_checkout"] = checkout(status="incomplete")
    await _due(pid)
    assert await _tick() == {"checkout_not_ready": 1}
    row = await _row(pid)
    assert row["pay_confirmed_at"] == tapped["pay_confirmed_at"]
    assert row["complete_started_at"] is None and "complete_checkout" not in fake.tools()
    fake.answers["get_checkout"] = checkout()
    await _due(pid)
    assert await _tick() == {"completed": 1}
    assert fake.tools().count("complete_checkout") == 1


async def test_a_tap_on_another_label_or_total_is_not_completed(fake):
    pid = await _to_awaiting_pay(fake)
    await _tap(pid, instrument_label="Shop Pay · Mastercard •••• 1111")
    await _due(pid)
    assert (await _tick()) == {"checkout_changed": 1}
    await _tap(pid, total_minor=2598)
    await _due(pid)
    assert (await _tick()) == {"checkout_changed": 1}
    assert "complete_checkout" not in fake.tools()


async def test_a_total_over_the_cap_is_not_completed_even_after_the_tap(fake, monkeypatch):
    pid = await _to_awaiting_pay(fake)
    await _tap(pid)
    monkeypatch.setenv(store.MAX_TOTAL_ENV, "USD:2598")
    await _due(pid)
    assert (await _tick()) == {"checkout_changed": 1}
    assert "complete_checkout" not in fake.tools()


async def test_a_failed_pre_read_sends_nothing(fake):
    pid = await _to_awaiting_pay(fake)
    await _tap(pid)
    fake.answers["get_checkout"] = httpx.ReadTimeout("slow")
    await _due(pid)
    assert (await _tick()) == {"pre_complete_read_unreachable": 1}
    assert (await _row(pid))["complete_started_at"] is None
    assert "complete_checkout" not in fake.tools()


async def test_only_the_complete_pass_sends_complete_checkout(fake):
    with pytest.raises(store.StoreCallError) as err:
        await store._post(STORE, "complete_checkout", {"id": CHECKOUT_ID}, bearer=BUYER_TOKEN)
    assert err.value.reason == "complete_not_allowed_here"
    with pytest.raises(store.StoreCallError):
        await store._post(STORE, "complete_checkout", {"id": CHECKOUT_ID}, bearer=BUYER_TOKEN, _complete=object())
    with pytest.raises(store.StoreCallError) as err:
        await store._post(STORE, "cancel_checkout", {"id": CHECKOUT_ID}, bearer=BUYER_TOKEN)
    assert err.value.reason == "tool_not_allowed"
    assert fake.calls == []


def test_the_complete_pass_and_the_tool_name_live_in_two_functions():
    """`_COMPLETE_PASS` is named only where it is made, checked and handed over; `complete_checkout` as a string only in
    the tool list and those two functions (docstrings aside). A new send site is a diff to this test."""
    tree = ast.parse((ROOT / "services/payment_orchestration/shop_pay_complete.py").read_text())
    names, strings = set(), set()
    for node in tree.body:
        owner = getattr(node, "name", None) or (node.targets[0].id if isinstance(node, ast.Assign)
                                                 and isinstance(node.targets[0], ast.Name) else None)
        docs = {id(d.body[0].value) for d in ast.walk(node)
                if isinstance(d, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and ast.get_docstring(d)}
        for sub in ast.walk(node):
            if isinstance(sub, ast.Name) and sub.id == "_COMPLETE_PASS":
                names.add(owner)
            if isinstance(sub, ast.Constant) and sub.value == "complete_checkout" and id(sub) not in docs:
                strings.add(owner)
    assert names == {"_COMPLETE_PASS", "_post", "_send_complete"}
    assert strings == {"_TOOLS", "_post", "_send_complete"}
    callers = {n.name for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
               and any(isinstance(c, ast.Call) and getattr(c.func, "id", None) == "_send_complete"
                       for c in ast.walk(n))}
    assert callers == {"complete_once"}


def test_no_other_module_sends_complete_checkout_for_this_rail():
    hits = [str(p.relative_to(ROOT)) for p in (ROOT / "services/payment_orchestration").glob("*.py")
            if "complete_checkout" in p.read_text() and p.name not in ("shop_pay_complete.py",)]
    for path in hits:  # a mention in prose is allowed; a call is not
        assert "_send_complete" not in (ROOT / path).read_text() and "_COMPLETE_PASS" not in (ROOT / path).read_text()


# ── after the journal: held, read, never resent ──────────────────────────────────────────────

async def test_a_complete_that_times_out_is_held_then_only_read(fake):
    pid = await _to_awaiting_pay(fake)
    await _tap(pid)
    fake.answers["complete_checkout"] = httpx.ReadTimeout("slow")
    await _due(pid)
    assert (await _tick()) == {"complete_outcome_unknown": 1}
    row = await _row(pid)
    assert row["state"] == "completing" and row["complete_started_at"] is not None
    assert row["last_error_code"] == "complete_outcome_unknown"
    fake.answers["get_checkout"] = checkout(status="complete_in_progress")
    await _due(pid)
    assert (await _tick()) == {"held_waiting_on_store": 1}
    fake.answers["get_checkout"] = checkout(status="completed", order={"id": "gid://shopify/Order/9"})
    await _due(pid)
    assert (await _tick()) == {"completed": 1}
    assert fake.tools().count("complete_checkout") == 1
    row = await _row(pid)
    assert row["state"] == "completed" and row["merchant_order_id"] == "gid://shopify/Order/9"
    assert row["merchant_order_status_url"] is None


async def test_a_journal_that_loses_its_race_sends_nothing(fake, monkeypatch):
    """The page re-taps between the sender's read and its journal write: the write finds another fingerprint and
    writes nothing, so nothing is sent."""
    pid = await _to_awaiting_pay(fake)
    await _tap(pid)
    real = ledger.begin_complete_as_holder

    async def retapped(purchase_id, worker_id, *, checkout_fingerprint, **kw):
        await database.execute("UPDATE shop_pay_purchases SET pay_checkout_fingerprint = :f", {"f": "e" * 64})
        return await real(purchase_id, worker_id, checkout_fingerprint=checkout_fingerprint, **kw)

    monkeypatch.setattr(ledger, "begin_complete_as_holder", retapped)
    await _due(pid)
    assert (await _tick()) == {"journal_not_written": 1}
    row = await _row(pid)
    assert row["state"] == "awaiting_pay" and row["complete_started_at"] is None
    assert "complete_checkout" not in fake.tools()


async def test_completed_without_an_order_id_is_held(fake):
    pid = await _to_awaiting_pay(fake)
    await _tap(pid)
    fake.answers["complete_checkout"] = checkout(status="completed")
    await _due(pid)
    assert (await _tick()) == {"held_complete_answer_unknown": 1}
    assert (await _row(pid))["state"] == "completing"


async def test_the_create_marker_is_written_once(fake):
    pid = await _open()
    await _tick()
    await _signed_in(pid)
    await _tick()
    await database.execute("UPDATE shop_pay_purchases SET claimed_by = :w, claimed_at = CURRENT_TIMESTAMP",
                           {"w": WORKER})
    assert await ledger.mark_create_sent_as_holder(pid, WORKER) is not None
    assert await ledger.mark_create_sent_as_holder(pid, WORKER) is None
    assert await ledger.mark_create_sent_as_holder(pid, "another-worker") is None


@pytest.mark.parametrize("answer", [_refusal("payment_declined"), {"jsonrpc": "2.0", "id": 1, "result": {}}])
async def test_a_refusal_or_an_odd_answer_after_the_journal_is_held_not_failed(fake, answer):
    pid = await _to_awaiting_pay(fake)
    await _tap(pid)
    fake.answers["complete_checkout"] = answer
    await _due(pid)
    counts = await _tick()
    assert set(counts) <= {"complete_refused_unproven", "complete_outcome_unknown"} and sum(counts.values()) == 1
    row = await _row(pid)
    assert row["state"] == "completing" and row["terminal_at"] is None


async def test_an_answer_we_do_not_know_is_held(fake):
    pid = await _to_awaiting_pay(fake)
    await _tap(pid)
    fake.answers["complete_checkout"] = checkout(status="something_new")
    await _due(pid)
    assert (await _tick()) == {"held_complete_answer_unknown": 1}
    assert (await _row(pid))["state"] == "completing"


async def test_a_refusal_fails_the_row_only_when_every_code_proves_nothing_was_charged(fake, monkeypatch):
    monkeypatch.setattr(store, "NOTHING_CHARGED_CODES", frozenset({"payment_declined"}))
    pid = await _to_awaiting_pay(fake)
    await _tap(pid)
    fake.answers["complete_checkout"] = _refusal("payment_declined", "something_else")
    await _due(pid)
    assert (await _tick()) == {"complete_refused_unproven": 1}
    fake.answers["create_checkout"] = fake.answers["get_checkout"] = checkout(id="gid://shopify/Checkout/test-2")
    pid2 = await _to_awaiting_pay(fake)
    await _tap(pid2, checkout(id="gid://shopify/Checkout/test-2"))
    fake.answers["complete_checkout"] = _refusal("payment_declined")
    await database.execute("UPDATE shop_pay_purchases SET next_poll_at = '2000-01-01 00:00:00' WHERE id = :id",
                           {"id": pid2})
    assert (await _tick()) == {"complete_declined": 1}
    row = await _row(pid2)
    assert row["state"] == "failed" and row["last_error_code"] == "complete_declined"


async def test_the_shipped_nothing_charged_list_is_empty():
    assert store.NOTHING_CHARGED_CODES == frozenset()


@pytest.mark.parametrize("url, kept", [
    (f"https://{STORE}/checkouts/c/1", True),
    (f"https://www.{STORE}/checkouts/c/1", True),
    ("https://shop.app/checkouts/uc/1", True),
    ("https://evil.example/checkouts/c/1", False),
    (f"http://{STORE}/checkouts/c/1", False),
    (f"https://user:pw@{STORE}/c", False),
    (f"https://{STORE}:8443/c", False),
])
async def test_a_buyer_step_opens_only_a_vetted_page(fake, url, kept):
    pid = await _to_awaiting_pay(fake)
    await _tap(pid)
    fake.answers["complete_checkout"] = checkout(status="requires_escalation", continue_url=url)
    await _due(pid)
    assert (await _tick()) == {("waiting_on_buyer_step" if kept else "held_buyer_step_unvetted"): 1}
    row = await _row(pid)
    assert row["state"] == "completing"
    assert row["buyer_action_kind"] == ("authenticate" if kept else None)
    assert row["buyer_action_url"] == (url if kept else None)


async def test_a_held_row_whose_token_ended_erases_it_and_waits(fake):
    pid = await _to_awaiting_pay(fake)
    await _tap(pid)
    fake.answers["complete_checkout"] = httpx.ReadTimeout("slow")
    await _due(pid)
    await _tick()
    await database.execute("UPDATE shop_pay_purchases SET buyer_token_expires_at = '2000-01-01 00:00:00'")
    await _due(pid)
    calls = len(fake.calls)
    assert (await _tick()) == {"held_token_gone": 1}
    row = await _row(pid)
    assert row["state"] == "completing" and row["buyer_token_ciphertext"] is None
    assert row["buyer_token_expires_at"] is None and len(fake.calls) == calls


# ── before the checkout ──────────────────────────────────────────────────────────────────────

async def test_a_create_that_may_have_gone_out_is_never_sent_again(fake, monkeypatch):
    pid = await _open()
    await _tick()
    await _signed_in(pid)
    await _tick()

    async def crash(row, *, bearer):  # the worker dies between the marker and the answer
        raise RuntimeError("worker died")

    real = store.create_checkout
    monkeypatch.setattr(store, "create_checkout", crash)
    assert (await _tick()) == {"step_failed": 1}
    row = await _row(pid)
    assert row["state"] == "building_checkout" and row["last_error_code"] == ledger.CREATE_SENT_MARKER
    monkeypatch.setattr(store, "create_checkout", real)
    await _due(pid)
    assert (await _tick()) == {"failed": 1}
    row = await _row(pid)
    assert row["state"] == "failed" and row["last_error_code"] == "create_outcome_unknown"
    assert fake.tools() == []


async def test_a_create_timeout_fails_the_purchase_and_is_not_resent(fake):
    fake.answers["create_checkout"] = httpx.ReadTimeout("slow")
    pid = await _open()
    await _tick()
    await _signed_in(pid)
    await _tick()
    assert (await _tick()) == {"failed": 1}
    row = await _row(pid)
    assert row["last_error_code"] == "create_outcome_unknown" and row["buyer_token_ciphertext"] is None
    assert fake.tools() == ["create_checkout"]


async def test_a_store_that_refuses_the_create_refuses_the_purchase(fake):
    fake.answers["create_checkout"] = _refusal("out_of_stock")
    pid = await _open()
    await _tick()
    await _signed_in(pid)
    await _tick()
    assert (await _tick()) == {"refused": 1}
    assert (await _row(pid))["refusal_reason"] == "store_refused_checkout"


async def test_a_bad_cart_link_fails_before_the_marker_and_sends_nothing(fake):
    pid = await _open(checkout_url=f"https://{STORE}/products/thing")
    await _tick()
    await _signed_in(pid)
    await _tick()
    assert (await _tick()) == {"failed": 1}
    assert (await _row(pid))["last_error_code"] == "cart_link_unreadable"
    assert fake.calls == []


async def test_a_checkout_taken_by_another_purchase_fails_this_one(fake):
    first = await _to_awaiting_pay(fake)
    pid = await _open()
    await _tick()
    await _signed_in(pid)
    await _tick()
    assert (await _tick()) == {"failed": 1}
    assert (await _row(pid))["last_error_code"] == "checkout_unstorable"
    assert (await _row(first))["store_checkout_id"] == CHECKOUT_ID


def _no_handler():
    return {"ucp": {"status": "success", "payment_handlers": {}}}


@pytest.mark.parametrize("change, code", [
    (_no_handler(), "shop_pay_not_offered"),
    ({"payment": {"instruments": [{"id": INSTRUMENT, "handler_id": "shop_pay", "type": "shop_pay",
                                   "credential": {"type": "shop_token"}}]}}, "wallet_incomplete"),
    ({"payment": {"instruments": [{"id": INSTRUMENT, "handler_id": "other", "type": "shop_pay"}]}},
     "wallet_incomplete"),
    ({"payment": {"instruments": [{"id": "a", "handler_id": "shop_pay", "type": "shop_pay"},
                                  {"id": "b", "handler_id": "shop_pay", "type": "shop_pay"}]}}, "wallet_incomplete"),
    ({"fulfillment": {"methods": []}}, "wallet_incomplete"),
    ({"fulfillment": {"methods": [{"type": "shipping", "destinations": [{"id": "d", "address_country": "CA"}]}]}},
     "shipping_market_mismatch"),
    ({"currency": "CAD"}, "currency_market_mismatch"),
    ({"status": "incomplete"}, "checkout_not_ready"),
    ({"line_items": [{"item": {"id": "gid://shopify/ProductVariant/4242"}, "quantity": 2}]},
     "checkout_lines_mismatch"),
    ({"totals": [{"type": "total", "amount": 10001}]}, "checkout_total_over_cap"),
    ({"totals": [{"type": "total", "amount": 10}, {"type": "total", "amount": 20}]}, "create_outcome_unknown"),
])
async def test_a_checkout_the_buyer_cannot_pay_is_refused_with_its_reason(fake, change, code):
    fake.answers["create_checkout"] = checkout(**change)
    pid = await _open()
    await _tick()
    await _signed_in(pid)
    await _tick()
    counts = await _tick()
    row = await _row(pid)
    assert row["state"] in ("refused", "failed") and sum(counts.values()) == 1
    assert (row["refusal_reason"] or row["last_error_code"]) == code
    assert row["buyer_token_ciphertext"] is None
    assert fake.tools() == ["create_checkout"]


async def test_two_selected_instruments_or_one_marked_selected(fake):
    two = {"payment": {"instruments": [
        {"id": "a", "handler_id": "shop_pay", "type": "shop_pay"},
        {"id": "b", "handler_id": "shop_pay", "type": "shop_pay", "selected": True}]}}
    view = store.read_checkout(checkout(**two))
    assert view.instrument and view.instrument.id == "b" and view.instrument_count == 2


async def test_the_sign_in_window_ends_the_purchase(fake):
    pid = await _open()
    await _tick()
    await database.execute("UPDATE shop_pay_purchases SET state_entered_at = '2000-01-01 00:00:00', "
                           "next_poll_at = '2000-01-01 00:00:00', created_at = CURRENT_TIMESTAMP")
    assert (await _tick()) == {"expired": 1}
    assert (await _row(pid))["last_error_code"] == "wallet_sign_in_timeout"


async def test_the_token_ending_before_the_tap_expires_the_purchase(fake):
    pid = await _to_awaiting_pay(fake)
    await database.execute("UPDATE shop_pay_purchases SET buyer_token_expires_at = :t",
                           {"t": (datetime.now(timezone.utc) + timedelta(seconds=60)).replace(tzinfo=None)})
    await _due(pid)
    assert (await _tick()) == {"expired": 1}
    row = await _row(pid)
    assert row["last_error_code"] == "wallet_session_expired" and row["buyer_token_ciphertext"] is None


async def test_the_purchase_ceiling_ends_any_row_before_the_journal(fake):
    pid = await _to_awaiting_pay(fake)
    await database.execute("UPDATE shop_pay_purchases SET created_at = '2000-01-01 00:00:00'")
    await _due(pid)
    assert (await _tick()) == {"expired": 1}
    assert (await _row(pid))["last_error_code"] == "purchase_ceiling"


async def test_the_ceiling_never_ends_a_completing_row(fake):
    pid = await _to_awaiting_pay(fake)
    await _tap(pid)
    fake.answers["complete_checkout"] = httpx.ReadTimeout("slow")
    await _due(pid)
    await _tick()
    await database.execute("UPDATE shop_pay_purchases SET created_at = '2000-01-01 00:00:00'")
    await _due(pid)
    await _tick()
    assert (await _row(pid))["state"] == "completing"


async def test_a_stale_lease_is_taken_back(fake):
    pid = await _open()
    await database.execute("UPDATE shop_pay_purchases SET claimed_by = 'dead-worker', "
                           "claimed_at = '2000-01-01 00:00:00'")
    assert (await _tick()) == {"stale_leases_reclaimed": 1, "awaiting_shop_login": 1}
    assert (await _row(pid))["claimed_by"] is None


# ── the job ──────────────────────────────────────────────────────────────────────────────────

async def test_the_job_is_dormant_until_armed_and_keyed(fake, monkeypatch):
    monkeypatch.delenv(job.SHOP_PAY_RAIL_WORKER_ENABLED_ENV)
    assert await job.run_shop_pay_rail_purchase_poll() == {"skipped": "disabled"}
    monkeypatch.setenv(job.SHOP_PAY_RAIL_WORKER_ENABLED_ENV, "on")
    monkeypatch.delenv(login.TOKEN_KEYS_ENV)
    assert await job.run_shop_pay_rail_purchase_poll() == {"skipped": "token_keys_missing"}
    assert not await ledger.worker_is_alive()
    monkeypatch.setenv(login.TOKEN_KEYS_ENV, _key_ring())
    await _open()
    assert await job.run_shop_pay_rail_purchase_poll() == {"awaiting_shop_login": 1}
    assert await ledger.worker_is_alive()


def test_the_scrub_setting_is_set_only_by_set_local_in_the_scrub():
    """The guard lets a completed purchase's checkout be cleared only under `pivota.shop_pay_scrub`: nothing but the
    staging scrub may set it, and only with SET LOCAL (one transaction)."""
    setters = []
    for path in list(ROOT.glob("**/*.py")) + list(ROOT.glob("**/*.sql*")):
        if any(part in (".git", "node_modules", ".venv", "venv") for part in path.parts) or "tests" in path.parts:
            continue
        text = path.read_text(errors="ignore")
        for match in re.finditer(r"(?i)(set\s+(?:local\s+)?|set_config\s*\(\s*')pivota\.shop_pay_scrub", text):
            setters.append((str(path.relative_to(ROOT)), match.group(1).strip().lower()))
    assert setters and all(p == "scripts/ops/reap_staging_preflight.py" for p, _ in setters), setters
    assert all(how.startswith("set local") for _, how in setters), setters


# ── the controller's review (H1-H4, L1) and the mutants it found surviving ───────────────────

@pytest.mark.parametrize("status", [301, 302, 307, 308])
async def test_complete_never_follows_a_redirect_and_is_held_unknown(fake, status):
    pid = await _to_awaiting_pay(fake)
    await _tap(pid)
    fake.redirect["complete_checkout"] = status
    await _due(pid)
    assert (await _tick()) == {"complete_outcome_unknown": 1}
    assert fake.tools().count("complete_checkout") == 1 and fake.calls[-1]["host"] == STORE
    row = await _row(pid)
    assert row["state"] == "completing" and row["last_error_code"] == "complete_outcome_unknown"


async def test_a_store_whose_door_answers_at_www_gets_its_one_complete_there(fake):
    pid = await _to_awaiting_pay(fake)
    await _tap(pid)
    fake.redirect["get_checkout"] = 301
    await _due(pid)
    assert (await _tick()) == {"completed": 1}
    completes = [c for c in fake.calls if c["tool"] == "complete_checkout"]
    assert [c["host"] for c in completes] == [f"www.{STORE}"]


@pytest.mark.parametrize("url", [f"HTTPS://{STORE}/orders/77", f"https://{STORE}/orders/77\t", f"https://{STORE}/o\n"])
async def test_an_order_page_the_ledger_would_refuse_is_dropped_never_fails_the_settle(fake, url):
    fake.answers["complete_checkout"] = checkout(status="completed", order={"id": "gid://shopify/Order/77",
                                                                            "permalink_url": url})
    pid = await _to_awaiting_pay(fake)
    await _tap(pid)
    await _due(pid)
    assert (await _tick()) == {"completed": 1}
    row = await _row(pid)
    assert row["merchant_order_id"] == "gid://shopify/Order/77" and row["merchant_order_status_url"] is None


async def test_a_buyer_step_the_ledger_would_refuse_is_held_unvetted(fake):
    fake.answers["complete_checkout"] = checkout(status="requires_escalation",
                                                 continue_url=f"HTTPS://{STORE}/challenge")
    pid = await _to_awaiting_pay(fake)
    await _tap(pid)
    await _due(pid)
    assert (await _tick()) == {"held_buyer_step_unvetted": 1}
    assert (await _row(pid))["buyer_action_url"] is None


@pytest.mark.parametrize("over", [
    {"totals": [{"type": "subtotal", "amount": 1999}, {"type": "total", "amount": 99999}]},
    {"currency": "CAD"},
])
async def test_a_completed_order_for_another_amount_is_completed_and_flagged(fake, over):
    fake.answers["complete_checkout"] = checkout(status="completed", order={"id": "gid://shopify/Order/77"}, **over)
    pid = await _to_awaiting_pay(fake)
    await _tap(pid)
    await _due(pid)
    assert (await _tick()) == {"completed_amount_mismatch": 1}
    row = await _row(pid)
    assert row["state"] == "completed" and row["last_error_code"] == "completed_amount_mismatch"
    assert row["merchant_order_id"] == "gid://shopify/Order/77"


async def test_a_completed_answer_with_no_checkout_id_is_not_settled(fake):
    answer = checkout(status="completed", order={"id": "gid://shopify/Order/77"})
    answer.pop("id")
    fake.answers["complete_checkout"] = answer
    pid = await _to_awaiting_pay(fake)
    await _tap(pid)
    await _due(pid)
    assert (await _tick()) == {"held_complete_answer_unknown": 1}
    assert (await _row(pid))["state"] == "completing"


async def test_a_stale_pay_tap_is_never_sent(fake):
    pid = await _to_awaiting_pay(fake)
    await _tap(pid)
    await database.execute("UPDATE shop_pay_purchases SET pay_confirmed_at = :t", {
        "t": (datetime.now(timezone.utc) - timedelta(seconds=store.PAY_TAP_MAX_AGE_SECONDS + 60)).strftime(
            "%Y-%m-%d %H:%M:%S")})
    await _due(pid)
    assert (await _tick()) == {"pay_tap_stale": 1}
    assert "complete_checkout" not in fake.tools() and (await _row(pid))["complete_started_at"] is None


async def test_the_begin_itself_refuses_a_stale_tap_and_another_holder(fake):
    pid = await _to_awaiting_pay(fake)
    await _tap(pid)
    fp = (await _row(pid))["pay_checkout_fingerprint"]
    await database.execute("UPDATE shop_pay_purchases SET claimed_by = :w, claimed_at = CURRENT_TIMESTAMP",
                           {"w": WORKER})
    # Another worker's begin: nothing.
    assert await ledger.begin_complete_as_holder(pid, "sp-someone-else", checkout_fingerprint=fp) is None
    # A tap older than the limit, by the database's clock: nothing.
    await database.execute("UPDATE shop_pay_purchases SET pay_confirmed_at = datetime('now', '-11 minutes')")
    assert await ledger.begin_complete_as_holder(pid, WORKER, checkout_fingerprint=fp) is None
    await database.execute("UPDATE shop_pay_purchases SET pay_confirmed_at = datetime('now', '-9 minutes')")
    assert (await ledger.begin_complete_as_holder(pid, WORKER, checkout_fingerprint=fp))["state"] == "completing"
    for bad in (0, -1, 3601, True, "600"):
        with pytest.raises(ValueError):
            await ledger.begin_complete_as_holder(pid, WORKER, checkout_fingerprint=fp, tap_max_age_seconds=bad)


@pytest.mark.parametrize("host", [f"evil{STORE}", f"{STORE}.evil.example", f"evilshop.app", "shop.app.evil.example"])
async def test_a_buyer_step_on_a_lookalike_host_is_unvetted(fake, host):
    fake.answers["complete_checkout"] = checkout(status="requires_escalation", continue_url=f"https://{host}/c")
    pid = await _to_awaiting_pay(fake)
    await _tap(pid)
    await _due(pid)
    assert (await _tick()) == {"held_buyer_step_unvetted": 1}


def test_the_fingerprint_covers_shipping_and_the_destination():
    base = store.read_checkout(checkout())
    cheaper = checkout(totals=[{"type": "subtotal", "amount": 1999}, {"type": "fulfillment", "amount": 400},
                               {"type": "tax", "amount": 100}, {"type": "total", "amount": 2599}])
    assert store.fingerprint(store.read_checkout(cheaper)) != store.fingerprint(base)
    moved = checkout()
    moved["fulfillment"]["methods"][0]["destinations"][0]["postal_code"] = "90002"
    assert store.fingerprint(store.read_checkout(moved)) != store.fingerprint(base)


async def test_an_answer_about_another_checkout_never_settles(fake):
    fake.answers["complete_checkout"] = checkout(id="gid://shopify/Checkout/other", status="completed",
                                                 order={"id": "gid://shopify/Order/77"})
    pid = await _to_awaiting_pay(fake)
    await _tap(pid)
    await _due(pid)
    assert (await _tick()) == {"held_answer_other_checkout": 1}
    row = await _row(pid)
    assert row["state"] == "completing" and row["merchant_order_id"] is None


async def test_a_fresh_claim_of_another_worker_is_not_taken_back(fake):
    pid = await _open()
    # Five minutes old: inside the worker's 10-minute lease, and past the ledger's 60-second floor (so a worker
    # threshold below five minutes would take it back).
    await database.execute("UPDATE shop_pay_purchases SET claimed_by = 'sp-other', "
                           "claimed_at = datetime('now', '-300 seconds'), next_poll_at = '2000-01-01 00:00:00'")
    assert await _tick() == {}
    assert (await _row(pid))["claimed_by"] == "sp-other"
    await database.execute("UPDATE shop_pay_purchases SET claimed_at = datetime('now', '-11 minutes')")
    assert await _tick() == {"stale_leases_reclaimed": 1, "awaiting_shop_login": 1}


async def test_a_settle_whose_write_is_lost_is_held_not_reported_completed(fake, monkeypatch):
    pid = await _to_awaiting_pay(fake)
    await _tap(pid)
    real = ledger.transition_as_holder

    async def lost(purchase_id, worker_id, *, to_state, **kw):
        if to_state == "completed":
            return None
        return await real(purchase_id, worker_id, to_state=to_state, **kw)

    monkeypatch.setattr(ledger, "transition_as_holder", lost)
    await _due(pid)
    assert (await _tick()) == {"held_settle_not_written": 1}
    row = await _row(pid)
    assert row["state"] == "completing" and row["last_error_code"] == "held_settle_not_written"


@pytest.mark.parametrize("failure", ["before", "timeout", "none", "telemetry"])
async def test_offer_observation_is_one_bound_complete_without_claiming_payment(fake, monkeypatch, failure):
    seen = []
    monkeypatch.setenv("OFFER_TRACE_ENABLED", "1")

    async def observe(db, rail, purchase, fact, at, amount, currency):
        seen.append((rail, purchase, fact))
        if failure == "telemetry":
            raise RuntimeError("telemetry outage")

    monkeypatch.setattr(store.offer_payments, "_insert", observe)
    pid = await _to_awaiting_pay(fake)
    await _tap(pid)
    await _due(pid)
    if failure == "before":
        fake.answers["get_checkout"] = httpx.ReadTimeout("read")
    if failure == "timeout":
        fake.answers["complete_checkout"] = httpx.ReadTimeout("submit")
    await _tick()
    assert seen.count(("shop_pay", pid, "dispatched")) == fake.tools().count("complete_checkout") == int(failure != "before")
    if failure == "before":
        assert seen == []
    elif failure == "timeout":
        assert seen[-1] == ("shop_pay", pid, "held")
    else:
        assert seen[-1] == ("shop_pay", pid, "rail_completed")
        assert (await _row(pid))["state"] == "completed"
    assert all(event[2] not in ("paid", "receipt_matched") for event in seen)
