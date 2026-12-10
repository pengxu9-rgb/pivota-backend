"""services/employee_orders.py on real Postgres: every list and detail statement runs against the schema the real
writers build, and the rows are written through those writers (the A2A and Reap ledgers, the parent ledger, the
purchase-event ledger, the hand-off recorder, the legacy order writer). Shares the agent activity report's
fixture, so the two read the same rows the same way.

    DATABASE_URL=postgresql://postgres@localhost:5432/employeeorders_test_dialect_check \\
        python -m pytest tests/test_employee_orders_postgres.py

test_portal_fixtures always builds the employee portal's Orders fixtures and checks them; with ORDERS_PORTAL_FIXTURE_DIR
set it writes them there (to regenerate the portal's copies), otherwise to a temporary folder. It never skips: the
Postgres gate refuses a skip.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from tests.test_agent_activity_report_postgres import (  # noqa: F401  (db is the shared fixture)
    OWNER,
    OWNER_2,
    PARTNER,
    _a2a_completed,
    _a2a_open,
    _claim,
    _edge,
    _handoff,
    _referral_click,
    _window,
    db,
    pytestmark,
)

_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
async def orders_tables(db):
    """The two tables the report's fixture does not build: the legacy orders table (from its model) and the
    declined-close audit (migration 296)."""
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.schema import CreateIndex, CreateTable

    from db.orders import orders
    from db.sql_migrations import split_statements

    await db.execute("DROP TABLE IF EXISTS orders CASCADE")
    await db.execute("DROP TABLE IF EXISTS a2a_rail_manual_resolution_audit CASCADE")
    dialect = postgresql.dialect()
    await db.execute(str(CreateTable(orders).compile(dialect=dialect)))
    for index in orders.indexes:
        await db.execute(str(CreateIndex(index).compile(dialect=dialect)))
    for statement in split_statements((_ROOT / "db/migrations/296_a2a_rail_manual_resolution_audit.sql").read_text()):
        await db.execute(statement)
    yield
    for table in ("orders", "a2a_rail_manual_resolution_audit"):
        try:
            await db.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
        except Exception:  # noqa: BLE001
            pass


# ── writers ──────────────────────────────────────────────────────────────────────────────────


async def _a2a_held():
    import db.a2a_rail_ledger as ledger
    from services.payment_orchestration import a2a_rail_worker as worker

    pid = (await _a2a_open())["id"]
    await _claim(pid)
    hold = sorted(worker.held_checkout_codes())[0]
    for current, step in (("opened", "quoting"), ("quoting", "awaiting_authorization")):
        assert await ledger.transition_as_holder(pid, "w1", from_states=[current], to_state=step)
    assert await ledger.transition_as_holder(pid, "w1", from_states=["awaiting_authorization"], to_state="paying",
                                             last_error_code=f"checkout:{hold}")
    await ledger.release_claim(pid, "w1")
    return pid


async def _reap_completed(final=3000, currency="JPY", domain="brand.example"):
    import db.reap_agentic_ledger as reap

    row = await reap.create_purchase(buyer_ref="buyer_orders_pg", agent_id=PARTNER, agent_user_ref_hash=OWNER,
                                     currency=currency, our_price_minor=1000, merchant_domain=domain,
                                     product_name="Cushion compact")
    for current, step in (("resolving", "quoting"), ("quoting", "awaiting_approval"),
                          ("awaiting_approval", "completed")):
        fields = {"final_total_minor": final, "reap_order_id": "reap_ord_1"} if step == "completed" else {}
        assert await reap.transition(row["id"], from_states=[current], to_state=step, **fields)
    return row["id"]


async def _reap_open(domain="brand.example"):
    """An open Reap purchase that the held rule holds (awaiting approval, its checkout unresolvable), so
    _REAP_HELD_SQL has a row to read and the held block shows it."""
    import db.reap_agentic_ledger as reap

    row = await reap.create_purchase(buyer_ref="buyer_orders_pg", agent_id=PARTNER, agent_user_ref_hash=OWNER,
                                     currency="JPY", our_price_minor=1000, merchant_domain=domain,
                                     product_name="Cushion compact")
    assert await reap.transition(row["id"], from_states=["resolving"], to_state="quoting")
    assert await reap.transition(row["id"], from_states=["quoting"], to_state="awaiting_approval",
                                 reap_checkout_id="chk_orders_pg", last_error_code="checkout_unresolvable:timeout")
    return row["id"]


async def _reap_audit(db, purchase_id):
    # The audit's one writer (services/reap_checkout_recovery.resolve_checkout_manually) needs a live provider
    # read; the row is written with that writer's own column list, as the report's Postgres test does.
    await db.execute(
        "INSERT INTO reap_checkout_manual_resolution_audit (purchase_id,reap_checkout_id,from_state,resolved_state,"
        "attribution_outcome,expected_updated_at,operator_ref,evidence_source,evidence_reference,evidence_sha256,"
        "evidence_observed_at,provider_base_url,provider_status) VALUES (:p,'chk_1','processing','completed',"
        "'edge_closed',now(),'ops_reviewer','authenticated_reap_checkout_read','ref','" + "0" * 64 + "',now(),"
        "'https://provider.test','COMPLETED')", {"p": purchase_id})


async def _reap_dispatch_event(db, purchase_id, event="started"):
    from db import reap_continuation

    await db.execute(reap_continuation._APPEND, {"id": purchase_id, "key": "dk_" + purchase_id[-8:],
                                                  "event": event, "quote": "q_1", "enrollment": "en_1",
                                                  "checkout": "chk_1", "code": None})


async def _psp_order(*, total, currency="USD", paid=True, merchant="merch_orders_pg"):
    from db import orders as legacy

    order_id = await legacy.create_order({
        "merchant_id": merchant, "customer_email": "buyer@example.test", "customer_name": "Test Buyer",
        "shipping_address": {"line1": "1 Test Street", "city": "Testville"}, "items": [],
        "subtotal": total, "total": total, "currency": currency, "psp_used": "stripe"})
    if paid:
        # What the payment webhook writes on a capture (db/orders.update_payment_status's columns).
        from db.database import database

        await database.execute("UPDATE orders SET payment_status = 'paid', paid_at = now() WHERE order_id = :o",
                               {"o": order_id})
    return order_id


async def _handoffs(reported: bool):
    from services import storefront_handoff_record as handoffs

    later = datetime.now(timezone.utc) + timedelta(minutes=5)
    sold, waiting = "clk_" + "s" * 24, "clk_" + "w" * 24
    await _referral_click(sold, PARTNER, clicked_at=later)
    assert await handoffs.record_handoff(_handoff("esh_" + "S" * 22, sold)) == "recorded"
    assert await handoffs.record_handoff(_handoff("esh_" + "W" * 22, waiting)) == "recorded"
    if reported:
        await _edge("edge_sold", sold, at=later, gross=2500, agent_id=PARTNER)
    return "esh_" + "S" * 22, "esh_" + "W" * 22


async def _every_rail(db):
    """One of each: VIC closed by hand, Agent Pay, a held A2A order, a Reap sale closed with an audit, a sold and
    a waiting UCP hand-off, a paid legacy order."""
    ids = {
        "vic": await _a2a_completed(network="visa", last_error_code="operator_confirmed_paid"),
        "agent_pay": await _a2a_completed(network="mastercard", final=1500, owner=OWNER_2),
        "held": await _a2a_held(),
        "reap": await _reap_completed(),
    }
    await _reap_audit(db, ids["reap"])
    await _reap_dispatch_event(db, ids["reap"])
    ids["ucp_sold"], ids["ucp_waiting"] = await _handoffs(reported=True)
    ids["psp"] = await _psp_order(total="12.50")
    return ids


def _by_id(rows):
    return {r["id"]: r for r in rows}


# ── the list ─────────────────────────────────────────────────────────────────────────────────


async def test_every_rail_is_in_one_list_with_held_first_and_no_buyer_data(db):
    from services import employee_orders as orders

    ids = await _every_rail(db)
    out = await orders.build_list(_window())
    assert out["sources_unavailable"] == [], out["sources"]
    assert [r["id"] for r in out["held"]] == [ids["held"]]
    rows = _by_id(out["rows"])
    assert set(rows) == {ids[k] for k in ("vic", "agent_pay", "held", "reap", "ucp_sold", "ucp_waiting", "psp")}
    vic, pay, reap, psp = rows[ids["vic"]], rows[ids["agent_pay"]], rows[ids["reap"]], rows[ids["psp"]]
    assert (vic["rail"], vic["state"], vic["amount_minor"], vic["confirmed_by"]) == (
        "vic", "paid", 2198, {"kind": "person", "audited": False, "operator": None})
    assert (pay["rail"], pay["amount_minor"], pay["confirmed_by"]["kind"]) == ("agent_pay", 1500, "our_rail")
    assert (reap["state"], reap["amount_minor"], reap["currency"], reap["confirmed_by"]) == (
        "paid", 3000, "JPY", {"kind": "person", "audited": True, "operator": "ops_reviewer"})
    assert rows[ids["ucp_sold"]]["state"] == "store_reported" and rows[ids["ucp_sold"]]["amount_minor"] == 2500
    assert rows[ids["ucp_waiting"]]["state"] == "handed_to_store"
    assert (psp["state"], psp["amount_minor"], psp["legacy"], psp["store"]) == ("paid", 1250, True, "merch_orders_pg")
    assert vic["agent"]["name"] == "Partner one"
    created = [r["created_at"] for r in out["rows"]]
    assert created == sorted(created, reverse=True), "newest first"
    text = json.dumps(out)
    for secret in (OWNER, OWNER_2, "buyer@example.test", "Test Buyer", "Test Street", "buyer_orders_pg"):
        assert secret not in text, secret


async def test_paging_returns_every_row_exactly_once_in_order(db):
    from services import employee_orders as orders

    made = set()
    for _ in range(5):
        made.add(await _a2a_completed(network="visa", final=100))
    for _ in range(3):
        made.add(await _reap_completed(final=200, currency="USD"))
    for _ in range(2):
        made.add(await _psp_order(total="3.00"))
    seen, cursor, pages = [], None, 0
    while True:
        out = await orders.build_list(_window(), cursor=cursor, limit=3)
        seen.extend(out["rows"])
        pages += 1
        cursor = out["next_cursor"]
        if not cursor:
            break
        assert pages < 10
    assert [r["id"] for r in seen if r["id"] in made] == [r["id"] for r in seen]
    assert sorted(r["id"] for r in seen) == sorted(made), "every row once"
    keys = [orders._row_key(r) for r in seen]
    assert keys == sorted(keys, reverse=True)
    assert pages == 4


async def test_the_filters_and_the_search(db):
    from services import employee_orders as orders

    ids = await _every_rail(db)
    other_store = await _reap_completed(final=500, currency="USD", domain="other-store.example")

    async def got(**kwargs):
        out = await orders.build_list(_window(), **kwargs)
        return {r["id"] for r in out["rows"]}, out

    assert (await got(rail="vic"))[0] == {ids["vic"]}
    assert (await got(rail="agent_pay"))[0] == {ids["agent_pay"]}
    assert (await got(rail="reap"))[0] == {ids["reap"], other_store}
    paid, _ = await got(status="paid")
    assert paid == {ids["vic"], ids["agent_pay"], ids["reap"], other_store, ids["ucp_sold"], ids["psp"]}
    assert (await got(status="handed_to_store"))[0] == {ids["ucp_waiting"]}
    held, out = await got(status="held")
    assert held == set() and [r["id"] for r in out["held"]] == [ids["held"]] and out["next_cursor"] is None
    assert (await got(q="other-store"))[0] == {other_store}
    assert (await got(q="Partner one"))[0] >= {ids["vic"], ids["reap"]}, "an agent's public name finds its orders"
    assert (await got(q=ids["psp"]))[0] == {ids["psp"]}
    assert (await got(q="%"))[0] == set(), "a typed % is matched as itself"


async def test_a_held_order_older_than_the_window_is_still_held_first(db):
    from services import employee_orders as orders

    old = await _a2a_held()
    # The ledger stamps created_at itself; only this test moves it back, past the 30-day default window.
    await db.execute("UPDATE a2a_rail_purchases SET created_at = now() - interval '40 days' WHERE id = :id",
                     {"id": old})
    for status in ("any", "held"):
        out = await orders.build_list(_window(), status=status)
        assert [r["id"] for r in out["held"]] == [old], status
        assert (out["held_scope"], out["held_truncated"]) == ("all_time", False)
        assert old not in _by_id(out["rows"]), "the list itself keeps to its window"


async def test_more_open_rows_than_the_cap_says_that_rails_held_block_is_cut(db, monkeypatch):
    from services import employee_orders as orders

    first, second = await _a2a_held(), await _a2a_held()
    monkeypatch.setattr(orders, "HELD_CAP", 1)
    out = await orders.build_list(_window(), status="held")
    assert out["held_truncated"] is True and len(out["held"]) == 1
    assert out["held_sources"] == {"a2a": {"status": "ok", "truncated": True},
                                   "reap": {"status": "ok", "truncated": False}}, "per rail, open rows counted"
    assert out["held"][0]["id"] in {first, second}
    monkeypatch.setattr(orders, "HELD_CAP", 2)
    out = await orders.build_list(_window(), status="held")
    assert out["held_truncated"] is False and {r["id"] for r in out["held"]} == {first, second}


async def test_a_failed_held_read_is_its_own_status_and_never_hides_the_rails_orders(db, monkeypatch):
    from services import employee_orders as orders

    ids = await _every_rail(db)
    monkeypatch.setattr(orders, "_A2A_HELD_SQL", "SELECT no_such_column FROM a2a_rail_purchases r LIMIT :max_rows")
    out = await orders.build_list(_window())
    assert out["held_sources"]["a2a"] == {"status": "unavailable", "truncated": False}
    assert out["held_sources"]["reap"]["status"] == "ok"
    assert out["sources"]["a2a"]["status"] == "ok" and out["sources_unavailable"] == []
    assert {ids["vic"], ids["agent_pay"], ids["held"]} <= {r["id"] for r in out["rows"]}
    held_page = await orders.build_list(_window(), status="held")
    assert held_page["sources_unavailable"] == ["a2a"], "on the held page the held read is the rail's read"


async def test_the_name_search_matches_ids_on_the_caller_identity_form(db):
    from services import agent_activity_report as report
    from services import employee_orders as orders
    from utils.agent_identity import INTERNAL_TRUSTED_AGENT_PREFIX

    inside = (await _a2a_open(agent=INTERNAL_TRUSTED_AGENT_PREFIX + "orders_pg"))["id"]
    partner = await _a2a_completed(network="visa", final=100)
    found = _by_id((await orders.build_list(_window(), q=report.INTERNAL_AGENT_LABEL))["rows"])
    assert inside in found and partner not in found
    assert found[inside]["agent"] == {"id": INTERNAL_TRUSTED_AGENT_PREFIX, "name": report.INTERNAL_AGENT_LABEL,
                                      "internal": True}
    by_name = _by_id((await orders.build_list(_window(), q="Partner one"))["rows"])
    assert partner in by_name and inside not in by_name
    detail = await orders.build_detail("a2a", partner)
    assert detail["order"]["agent"]["name"] == "Partner one", "the detail reads its one agent"


async def test_a_test_order_is_shown_and_marked(db, monkeypatch):
    import db.agent_purchase_ledger as parents
    from services import agent_activity_report as report
    from services import employee_orders as orders

    tested = await _a2a_completed(network="visa", final=5000)
    parent = await parents.ensure_a2a_parent(tested)
    monkeypatch.setenv(report.TEST_PURCHASE_IDS_ENV, parent)
    plain = await _a2a_completed(network="visa", final=100)
    rows = _by_id((await orders.build_list(_window()))["rows"])
    assert rows[tested]["is_test"] is True and rows[plain]["is_test"] is False


async def test_a_source_that_cannot_be_read_is_named_and_the_others_still_answer(db):
    from services import employee_orders as orders

    reap_id = await _reap_completed()
    await db.execute("DROP TABLE orders CASCADE")
    out = await orders.build_list(_window())
    assert out["sources"]["integrated_psp"]["status"] == "unavailable"
    assert out["sources_unavailable"] == ["integrated_psp"]
    assert reap_id in _by_id(out["rows"])


# ── shapes and the buyer-data backstop ───────────────────────────────────────────────────────


def _assert_shapes(list_bodies, detail_bodies):
    """Every key of every answer is the module's allowlist: top level, nested, each row, fact and step."""
    from services import employee_orders as orders

    for body in list_bodies:
        assert set(body) == orders.LIST_KEYS, sorted(set(body) ^ orders.LIST_KEYS)
        assert set(body["window"]) == orders.WINDOW_KEYS and set(body["filters"]) == orders.FILTER_KEYS
        assert set(body["sources"]) == set(orders.SOURCES)
        assert all(set(meta) == orders.SOURCE_META_KEYS for meta in body["sources"].values())
        assert set(body["held_sources"]) == {"a2a", "reap"}
        assert all(set(h) == orders.HELD_SOURCE_KEYS for h in body["held_sources"].values())
        for row in [*body["held"], *body["rows"]]:
            _assert_row(row)
    for body in detail_bodies:
        assert set(body) == orders.DETAIL_KEYS, sorted(set(body) ^ orders.DETAIL_KEYS)
        _assert_row(body["order"])
        assert set(body["facts"]) == orders.FACT_KEYS[body["order"]["source"]]
        assert body["timeline"] and all(set(step) == orders.STEP_KEYS for step in body["timeline"])


def _assert_row(row):
    from services import employee_orders as orders

    assert set(row) == orders.ROW_KEYS[row["source"]], (row["source"], sorted(set(row) ^ orders.ROW_KEYS[row["source"]]))
    assert set(row["agent"]) == orders.AGENT_KEYS
    if row["confirmed_by"] is not None:
        kind = row["confirmed_by"]["kind"]
        assert set(row["confirmed_by"]) == orders.CONFIRMED_BY_KEYS.get(kind, orders.CONFIRMED_BY_DEFAULT_KEYS)


_MARK = "zzmark"
_MARK_IP = "198.51.100.73"
_SHORT_MARK = "zqzqzqzqzqz"
_MARK_UUID = "0badc0de-0000-4000-8000-00000000a11e"


def _allowed_columns():
    """table -> the columns the module's statements may read (the unit test's pins, by each statement's own
    alias -> table map), plus the Reap held predicate's bare columns."""
    from tests import test_employee_orders as pins

    allowed: dict = {}
    for name, (columns, keys) in pins.READ_COLUMNS.items():
        from services import employee_orders as orders

        _cols, _keys, _words, aliases = pins._reads(getattr(orders, name))
        for ref in [*columns, *(k.split("->")[0] for k in keys)]:
            alias, column = ref.split(".", 1)
            for table in aliases[alias]:
                if table != "(lateral)":
                    allowed.setdefault(table, set()).add(column)
    allowed.setdefault("reap_agentic_purchases", set()).update(pins._HELD_WORDS)
    for table, column in SEEDED_PREDICATES:
        allowed[table].discard(column)
    return allowed


#: Predicate-only columns (tests/test_employee_orders OUTPUTS) the marker test seeds too, as review r3 asked: a
#: marker there that reached an answer would mean a compared column had been renamed into an answered one.
#: The others are join keys and the kind/surface/state that select the rows: a marker there would only make the
#: rows vanish, and prove nothing.
SEEDED_PREDICATES = {("a2a_rail_purchases", "card_method_id"), ("a2a_rail_purchases", "payment_method_id"),
                     ("a2a_rail_purchases", "pending_write")}
SEEDED_JSON_PREDICATES = {("surface_click_events", "context", "test_traffic"),
                          ("commerce_attribution_edges", "metadata", "test_traffic"),
                          ("commerce_attribution_edges", "metadata", "partner_provenance")}


async def _seed_markers(db, allowed):
    """Every column the module may NOT read, in every table it reads, holds a marker; every JSON column's
    members it does not read too. A column whose type cannot hold a marker, or whose constraint refuses one,
    is reported, not hidden. Returns {table: (seeded, skipped)}."""
    from services import employee_orders as orders

    json_keys: dict = {}
    from tests import test_employee_orders as pins

    for name, (_columns, keys) in pins.READ_COLUMNS.items():
        _c, _k, _w, aliases = pins._reads(getattr(orders, name))
        for key in keys:
            ref, member = key.split("->")
            alias, column = ref.split(".")
            for table in aliases[alias]:
                if (table, column, member) not in SEEDED_JSON_PREDICATES:
                    json_keys.setdefault((table, column), set()).add(member)
    report_rows = {}
    for table in sorted(allowed):
        columns = await db.fetch_all(
            "SELECT column_name, data_type, character_maximum_length FROM information_schema.columns"
            " WHERE table_schema = current_schema() AND table_name = :t ORDER BY ordinal_position", {"t": table})
        seeded, skipped = [], []
        for col in columns:
            name, kind, width = col["column_name"], col["data_type"], col["character_maximum_length"]
            if kind in ("json", "jsonb"):
                keep = sorted(json_keys.get((table, name), set()))
                keep_sql = "ARRAY[" + ",".join(f"'{k}'" for k in keep) + "]::text[]" if keep else "ARRAY[]::text[]"
                cast = "::json" if kind == "json" else ""
                expr = (f"(COALESCE((SELECT jsonb_object_agg(k, CASE WHEN k = ANY({keep_sql}) THEN v "
                        f"ELSE to_jsonb('{_MARK}_' || k) END) FROM jsonb_each(CASE WHEN jsonb_typeof({name}::jsonb) "
                        f"= 'object' THEN {name}::jsonb ELSE '{{}}'::jsonb END) AS j(k, v)), '{{}}'::jsonb) "
                        f"|| jsonb_build_object('{_MARK}_member', '{_MARK}_value', 'buyer_email', '{_MARK}@x.test'"
                        + "".join(f", '{m}', '{_MARK}_{m}'" for t, c, m in sorted(SEEDED_JSON_PREDICATES)
                                  if (t, c) == (table, name))
                        + "))" + cast)
            elif name in allowed[table]:
                continue
            elif kind in ("text", "character varying", "character"):
                if width is not None and width < 4:
                    skipped.append(f"{name} ({kind}({width}): too short for a marker)")
                    continue
                if width is not None and width < 12:
                    expr = f"left('{_SHORT_MARK}', {width})"
                else:
                    expr = f"left('{_MARK}_' || md5(random()::text), {width or 40})"
            elif kind == "inet":
                expr = f"'{_MARK_IP}'::inet"
            elif kind == "uuid":
                expr = f"'{_MARK_UUID}'::uuid"
            else:
                skipped.append(f"{name} ({kind})")
                continue
            tries = [expr]
            if kind in ("text", "character varying") and (width is None or width >= 40):
                # A URL-shaped marker for a column whose CHECK wants a link.
                tries.append(f"'https://{_MARK}.example/' || md5(random()::text)")
            refused = None
            for attempt in tries:
                try:
                    async with db.transaction():
                        await db.execute(f"UPDATE {table} SET {name} = {attempt}")
                    seeded.append(name)
                    refused = None
                    break
                except Exception as exc:  # noqa: BLE001 - a CHECK, a trigger or a cast refusing the marker
                    refused = type(exc).__name__
            if refused:
                skipped.append(f"{name} ({kind}: refused, {refused})")
        report_rows[table] = (seeded, skipped)
    return report_rows


async def _audit_with_markers(db, purchase_id):
    """The A2A declined-close audit is append-only (its trigger refuses an UPDATE), so its free text holds the
    marker from the insert, in the writer's own columns (services/payment_orchestration/a2a_rail_decline_close)."""
    await db.execute(
        "INSERT INTO a2a_rail_manual_resolution_audit (purchase_id, from_state, from_code, from_state_entered_at,"
        " resolved_state, resolution_code, provider_status, operator_ref, evidence_source, evidence_reference,"
        " evidence_file_sha256, evidence_observed_at, provider_reference_kind, provider_reference,"
        " attests_no_authorization, attests_no_merchant_order, lookup_ran, lookup_agreed, provider_origin,"
        " evidence_sha256) VALUES (:p, 'paying', 'checkout_payment_reached_declined', now(), 'failed',"
        " 'operator_confirmed_declined', 'DECLINED', 'ops_reviewer', 'provider_written_statement',"
        f" '{_MARK}_evidence', '{_MARK}_file', now(), 'checkout_task_id', '{_MARK}_provider_ref', TRUE, TRUE,"
        f" FALSE, FALSE, '{_MARK}_origin', '{_MARK}_sha')", {"p": purchase_id})


async def test_no_buyer_value_reaches_any_answer_whatever_the_sql(db):
    """The backstop under the static pins: every column the module may not read, in every table it reads, and
    every JSON member it does not read, holds a marker; every list (each rail x status, first and later pages)
    and every detail is read; no marker appears anywhere in any answer."""
    import db.agent_purchase_events as purchase_events
    import db.agent_purchase_ledger as parents
    from services import employee_orders as orders

    ids = await _every_rail(db)
    reap_open = await _reap_open()
    declined = await _a2a_completed(network="visa", final=700)
    await _audit_with_markers(db, declined)
    parent = await parents.ensure_a2a_parent(ids["vic"])
    await purchase_events.record_event(purchase_id=parent, agent_id=PARTNER, rail="a2a", rail_state="completed",
                                       unified_state="completed", event_type="purchase.completed", payload={})
    from db import reap_continuation

    # The dispatch-event table is append-only too: its free text holds the marker from the insert.
    await db.execute(reap_continuation._APPEND, {"id": ids["reap"], "key": f"{_MARK}_key", "event": "started",
                                                  "quote": f"{_MARK}_quote", "enrollment": f"{_MARK}_enrol",
                                                  "checkout": f"{_MARK}_checkout", "code": None})
    seeded = await _seed_markers(db, _allowed_columns())
    print("\nmarker seeding (table: seeded | skipped)")
    for table, (done, skipped) in seeded.items():
        print(f"  {table}: {len(done)} seeded | skipped {skipped or 'none'}")
    for table in ("a2a_rail_purchases", "reap_agentic_purchases", "surface_click_events", "orders"):
        assert seeded[table][0], f"no column of {table} could hold a marker"
    for buyer in ("buyer_ref", "agent_user_ref_hash", "member_id", "checkout_url", "customer_email",
                  "customer_name", "shipping_address", "client_secret", "items", "metadata"):
        assert any(buyer in done for done, _s in seeded.values()), f"{buyer} was not seeded"

    lists, details = [], []
    for rail in orders.RAIL_FILTERS:
        for status in orders.STATUS_FILTERS:
            cursor = None
            for _page in range(5):
                body = await orders.build_list(_window(), rail=rail, status=status, cursor=cursor, limit=2)
                lists.append(body)
                cursor = body["next_cursor"]
                if not cursor:
                    break
    every = {(r["source"], r["id"]) for body in lists for r in [*body["held"], *body["rows"]]}
    assert len(every) >= 8, every
    assert any(r["id"] == reap_open for body in lists for r in body["held"]), "the held Reap read found no row"
    for table, column in sorted(SEEDED_PREDICATES):
        assert any(column in done for done, _s in [seeded[table]]) or any(
            column in skip for skip in seeded[table][1]), (table, column)
    for source, order_id in sorted(every):
        details.append(await orders.build_detail(source, order_id))
    _assert_shapes(lists, details)
    text = json.dumps([lists, details], default=str)
    for marker in (_MARK, _MARK_IP, _MARK_UUID, _SHORT_MARK[:4], "buyer@example.test", "Test Buyer", "Test Street", OWNER, OWNER_2):
        assert marker not in text, marker
    assert "ops_reviewer" in text, "the audit row was read (its operator is the one name that may show)"
    print(f"  read {len(lists)} lists and {len(details)} details: no marker in any answer")


# ── one order ────────────────────────────────────────────────────────────────────────────────


async def test_each_rails_detail_says_what_happened_and_where_each_step_came_from(db):
    import db.agent_purchase_events as purchase_events
    import db.agent_purchase_ledger as parents
    from services import employee_orders as orders

    ids = await _every_rail(db)
    parent = await parents.ensure_a2a_parent(ids["vic"])
    await purchase_events.record_event(purchase_id=parent, agent_id=PARTNER, rail="a2a", rail_state="completed",
                                       unified_state="completed", event_type="purchase.completed", payload={})

    vic = await orders.build_detail("a2a", ids["vic"])
    assert vic["order"]["confirmed_by"] == {"kind": "person", "audited": False, "operator": None}
    texts = [s["text"] for s in vic["timeline"]]
    assert texts[0] == "Purchase opened"
    # The agent was told after the close, so its step comes after it: the timeline is in time order.
    assert texts.index("Closed by a person as paid, not audited") < texts.index("Agent told: purchase.completed (completed)")
    times = [s["at"] for s in vic["timeline"]]
    assert times == sorted(times)
    assert vic["timeline_unavailable"] == ["rail_events_not_recorded"]
    assert vic["facts"]["card_network"] == "visa" and vic["facts"]["final_total_minor"] == 2198

    held = await orders.build_detail("a2a", ids["held"])
    assert held["order"]["state"] == "held" and held["timeline"][-1]["tone"] == "warn"
    assert "held for a person" in held["timeline"][-1]["text"]

    reap = await orders.build_detail("reap", ids["reap"])
    reap_texts = [s["text"] for s in reap["timeline"]]
    assert "Checkout step: started" in reap_texts
    assert "Closed by a person (ops_reviewer) as completed" in reap_texts
    assert reap["timeline_unavailable"] == []

    sold = await orders.build_detail("ucp", ids["ucp_sold"])
    assert [s["text"] for s in sold["timeline"]] == [
        "Handed to the store (shop.example.com)", "Buyer followed the link", "Store reported the sale"]
    waiting = await orders.build_detail("ucp", ids["ucp_waiting"])
    assert waiting["order"]["state"] == "handed_to_store" and len(waiting["timeline"]) == 1

    psp = await orders.build_detail("integrated_psp", ids["psp"])
    assert [s["text"] for s in psp["timeline"]] == ["Order created", "Paid through stripe"]
    assert psp["facts"]["subtotal_minor"] == 1250

    assert await orders.build_detail("a2a", "pp_does_not_exist") is None
    text = json.dumps([vic, held, reap, sold, psp])
    for secret in (OWNER, OWNER_2, "buyer@example.test", "Test Buyer", "Test Street"):
        assert secret not in text, secret


async def test_a_detail_whose_own_read_fails_raises_for_the_routes_503(db):
    from services import employee_orders as orders

    await db.execute("DROP TABLE orders CASCADE")
    with pytest.raises(LookupError):
        await orders.build_detail("integrated_psp", "ORD_X")


# ── the portal's fixtures ────────────────────────────────────────────────────────────────────


async def test_portal_fixtures(db, monkeypatch, tmp_path):
    """Builds the employee portal's Orders fixtures from these rows and checks them; writes them to
    ORDERS_PORTAL_FIXTURE_DIR when set, else to a temporary folder (never skips: the Postgres gate refuses a skip)."""
    import db.agent_purchase_ledger as parents
    from services import agent_activity_report as report
    from services import employee_orders as orders

    target = (os.getenv("ORDERS_PORTAL_FIXTURE_DIR") or "").strip() or str(tmp_path / "orders-fixtures")
    ids = await _every_rail(db)
    tested = await _a2a_completed(network="visa", final=2198)
    monkeypatch.setenv(report.TEST_PURCHASE_IDS_ENV, await parents.ensure_a2a_parent(tested))
    out = Path(target)
    out.mkdir(parents=True, exist_ok=True)
    first = await orders.build_list(_window(), limit=4)
    pages = {"orders-page-1.json": first,
             "orders-page-2.json": await orders.build_list(_window(), limit=4, cursor=first["next_cursor"]),
             "orders-empty.json": await orders.build_list(_window(), q="nothing-matches-this")}
    details = {f"order-{k}.json": await orders.build_detail(src, ids[k])
               for k, src in (("vic", "a2a"), ("held", "a2a"), ("reap", "reap"), ("ucp_sold", "ucp"),
                              ("psp", "integrated_psp"))}
    for name, body in {**pages, **details}.items():
        (out / name).write_text(json.dumps(body, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8")
    written = {p.name: json.loads(p.read_text(encoding="utf-8")) for p in out.glob("*.json")}
    assert set(written) == set(pages) | set(details)
    assert first["next_cursor"] and len(first["rows"]) == 4 and pages["orders-empty.json"]["rows"] == []
    assert all(written[name] is not None and written[name]["order"] for name in details)
