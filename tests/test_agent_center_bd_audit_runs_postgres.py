"""GET /api/agent-center/bd/audit-runs and /audit-runs/{run_id}: the staff list of audit runs, on real Postgres.

Rows are written by the real writers (db/merchant_audit_runs.py record_audit_run_started / _completed and
record_anonymous_funnel_run; the prospect id by routes.agent_center_bd_routes._prospect_merchant_id), then read
through the route handlers. Run against a throwaway database:

    DATABASE_URL=postgresql://postgres@localhost:5432/auditruns_test_dialect_check \\
        python3.11 -m pytest -q tests/test_agent_center_bd_audit_runs_postgres.py
"""
from __future__ import annotations

import os
import uuid

import pytest
from fastapi import HTTPException

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
_IS_PG = DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://")
pytestmark = pytest.mark.skipif(not _IS_PG, reason="needs a Postgres DATABASE_URL")

_SAFE_DB_MARKERS = ("_test", "dialect_check")
STAFF = {"role": "employee", "sub": "emp_test"}


@pytest.fixture(autouse=True)
async def db():
    from db import merchant_audit_runs as mar
    from db.database import database

    dbname = DATABASE_URL.rsplit("/", 1)[-1].split("?")[0]
    if not any(m in dbname for m in _SAFE_DB_MARKERS):
        pytest.skip(f"refusing to drop tables in {dbname!r}; throwaway only")
    was_connected = database.is_connected
    if not was_connected:
        await database.connect()
    try:
        await database.execute("DROP TABLE IF EXISTS public.merchant_audit_runs CASCADE")
        mar._DDL_READY = False
        await mar.ensure_merchant_audit_runs_table()
        yield database
    finally:
        try:
            await database.execute("DROP TABLE IF EXISTS public.merchant_audit_runs CASCADE")
            mar._DDL_READY = False
        finally:
            if not was_connected and database.is_connected:
                await database.disconnect()


async def _list(**kw):
    from routes.agent_center_bd_routes import list_audit_runs_for_staff

    args = {"state": None, "kind": None, "merchant_id": None, "cursor": None, "limit": 50, "current_user": STAFF}
    args.update(kw)
    return await list_audit_runs_for_staff(**args)


async def _seed(db):
    """One run of each kind, oldest first: a finished prospect audit, a prospect audit still running, a merchant's
    own audit refused as a mock fallback, and a public-funnel run."""
    from db.merchant_audit_runs import record_anonymous_funnel_run, record_audit_run_completed, record_audit_run_started
    from routes.agent_center_bd_routes import _prospect_merchant_id

    ids = {}
    ids["ready"] = await record_audit_run_started(
        merchant_id=_prospect_merchant_id("https://shop.example.test/"),
        product_keys=["https://shop.example.test/p/1", "https://shop.example.test/p/2"],
    )
    await record_audit_run_completed(
        run_id=ids["ready"], status="succeeded", verdict_labels=["invisible"], visibility_score_avg=12,
        attribution_score_avg=3, category_visibility_score_avg=40,
        report_jsonb={"merchant_name": "Test Shop", "merchant_domain": "shop.example.test",
                      "aggregate": {"brand_verdict_label": "invisible", "avg_visibility": 12,
                                    "brand_verdict_explanation": "AI names other shops first."},
                      "cross_product_competitors": [
                          {"host": "rival.example.test", "times_cited": 4, "confidence": "verified_competitor",
                           "buyer_intent_cited": 3, "category_cited": 1, "source": "both"},
                          {"host": "", "times_cited": 1}, "not a dict",
                      ]},
    )
    ids["running"] = await record_audit_run_started(
        merchant_id=_prospect_merchant_id("lamps.example.test"),
        product_keys=["https://www.lamps.example.test/p/9"],
    )
    ids["mock"] = await record_audit_run_started(merchant_id="merch_test1", product_keys=["pk_1"])
    await record_audit_run_completed(run_id=ids["mock"], status="failed", error_message="upstream_mock_fallback")
    ids["funnel"] = await record_anonymous_funnel_run(domain="funnel.example.com")
    # Spread the clock so "newest first" is a fact of the data, not of insert order.
    for n, key in enumerate(("ready", "running", "mock", "funnel")):
        await db.execute(
            "UPDATE merchant_audit_runs SET requested_at = now() - make_interval(mins => :m) WHERE run_id = CAST(:id AS UUID)",
            {"m": 40 - n * 10, "id": ids[key]},
        )
    return ids


async def test_every_kind_is_listed_newest_first_with_its_domain_state_and_scores(db):
    ids = await _seed(db)
    out = await _list()
    runs = out["runs"]
    assert [r["run_id"] for r in runs] == [ids["funnel"], ids["mock"], ids["running"], ids["ready"]]
    by = {r["run_id"]: r for r in runs}
    ready = by[ids["ready"]]
    assert (ready["kind"], ready["name"], ready["domain"], ready["state"], ready["verdict"]) == (
        "prospect", "Test Shop", "shop.example.test", "ready", "invisible")
    assert ready["scores"] == {"visibility": 12, "attribution": 3, "category_visibility": 40}
    assert ready["products"] == 2
    assert ready["merchant_id"] is None  # a prospect id is a hash of its domain, not an account
    running = by[ids["running"]]
    assert (running["kind"], running["state"], running["domain"], running["name"]) == (
        "prospect", "running", "lamps.example.test", None)
    mock = by[ids["mock"]]
    assert (mock["kind"], mock["merchant_id"], mock["state"], mock["mock_refused"]) == (
        "merchant", "merch_test1", "failed", True)
    funnel = by[ids["funnel"]]
    assert (funnel["kind"], funnel["domain"], funnel["merchant_id"]) == ("funnel", "funnel.example.com", None)
    assert out["next_cursor"] is None
    # No report body in the list.
    assert all("report" not in r for r in runs)


@pytest.mark.parametrize("state,want", [("ready", ["funnel", "ready"]), ("running", ["running"]), ("failed", ["mock"])])
async def test_the_state_filter(db, state, want):
    ids = await _seed(db)
    assert [r["run_id"] for r in (await _list(state=state))["runs"]] == [ids[k] for k in want]


@pytest.mark.parametrize("kind,want", [("prospect", ["running", "ready"]), ("merchant", ["mock"]), ("funnel", ["funnel"])])
async def test_the_kind_filter(db, kind, want):
    ids = await _seed(db)
    assert [r["run_id"] for r in (await _list(kind=kind))["runs"]] == [ids[k] for k in want]


async def test_one_merchants_runs(db):
    from db.merchant_audit_runs import record_audit_run_started

    ids = await _seed(db)
    other = await record_audit_run_started(merchant_id="merch_test2", product_keys=["pk_2"])
    assert [r["run_id"] for r in (await _list(merchant_id="merch_test1"))["runs"]] == [ids["mock"]]
    assert [r["run_id"] for r in (await _list(merchant_id="merch_test2"))["runs"]] == [other]
    assert (await _list(merchant_id="merch_nobody"))["runs"] == []


async def test_a_per_sku_report_and_a_url_wedge_report_read_their_verdict_name_and_domain(db):
    from db.merchant_audit_runs import record_audit_run_completed, record_audit_run_started
    from routes.agent_center_bd_routes import get_audit_run_for_staff

    per_sku = await record_audit_run_started(merchant_id="merch_test3", product_keys=["pk_9"])
    # The worker's per-SKU mode (run_brand_report, audit_mode="per_sku"): verdict and explanation at the top (copied
    # under brand_rollup), no aggregate, no competitors.
    await record_audit_run_completed(run_id=per_sku, status="succeeded", report_jsonb={
        "merchant_name": "Per Sku Shop", "brand_verdict_label": "partially_visible",
        "brand_verdict_explanation": "Seen for 2 of 5.", "per_sku_reports": [],
        "brand_rollup": {"brand_verdict_label": "partially_visible", "brand_verdict_explanation": "Seen for 2 of 5."}})
    wedge = await record_audit_run_started(merchant_id="merch_test4", product_keys=["pk_8"])
    # A URL-wedge run nests the brand report.
    await record_audit_run_completed(run_id=wedge, status="succeeded", report_jsonb={"brand_report": {
        "merchant_name": "Wedge Shop", "merchant_domain": "wedge.example.test",
        "aggregate": {"brand_verdict_label": "invisible", "brand_verdict_explanation": "Not named."},
        "cross_product_competitors": [{"host": "other.example.test", "confidence": "grounded_competitor"}]}})
    by = {r["run_id"]: r for r in (await _list(kind="merchant"))["runs"]}
    assert (by[per_sku]["name"], by[per_sku]["verdict"]) == ("Per Sku Shop", "partially_visible")
    assert (by[wedge]["name"], by[wedge]["domain"], by[wedge]["verdict"]) == ("Wedge Shop", "wedge.example.test", "invisible")
    one = await get_audit_run_for_staff(run_id=uuid.UUID(per_sku), current_user=STAFF)
    # No competitors key in a per-SKU report: None ("not in this report"), not an empty list.
    assert one["report"] == {"verdict_explanation": "Seen for 2 of 5.", "competitors": None}
    two = await get_audit_run_for_staff(run_id=uuid.UUID(wedge), current_user=STAFF)
    assert two["report"] == {"verdict_explanation": "Not named.",
                             "competitors": [{"host": "other.example.test", "confidence": "grounded_competitor", "times_cited": None}]}


async def test_a_short_page_is_the_newest_runs(db):
    ids = await _seed(db)
    out = await _list(limit=2)
    assert [r["run_id"] for r in out["runs"]] == [ids["funnel"], ids["mock"]]
    rest = await _list(limit=2, cursor=out["next_cursor"])
    assert [r["run_id"] for r in rest["runs"]] == [ids["running"], ids["ready"]]


@pytest.mark.parametrize("kw, want", [
    ({"kind": "prospect"}, "running"),
    ({"state": "running"}, "running"),
    ({"merchant_id": "merch_test_old"}, "old"),
])
async def test_a_filter_picks_its_runs_before_the_page_limit(db, kw, want):
    """The newest runs overall (funnel, mock) match none of these filters: a filter applied after the LIMIT would
    show an empty page, and older matching runs would never be listed."""
    from db.merchant_audit_runs import record_audit_run_started

    ids = await _seed(db)
    ids["old"] = await record_audit_run_started(merchant_id="merch_test_old", product_keys=["pk_old"])
    await db.execute(
        "UPDATE merchant_audit_runs SET requested_at = now() - make_interval(mins => 60) WHERE run_id = CAST(:id AS UUID)",
        {"id": ids["old"]},
    )
    out = await _list(limit=1, **kw)
    assert [r["run_id"] for r in out["runs"]] == [ids[want]]


def test_the_list_picks_its_keys_before_it_reads_any_report():
    """The filter, order and limit run on bare rows; report_jsonb is read only for the page (it detoasted every row)."""
    from routes.agent_center_bd_routes import _AUDIT_RUNS_SQL

    inner = _AUDIT_RUNS_SQL.split("FROM (", 1)[1].split(") k", 1)[0]
    assert "report_jsonb" not in inner and "LIMIT :limit" in inner
    outer_order = _AUDIT_RUNS_SQL.rsplit("ORDER BY", 1)[1]
    assert outer_order.split() == ["r.requested_at", "DESC,", "r.run_id", "DESC"]


async def test_an_old_row_with_status_completed_is_ready(db):
    ids = await _seed(db)
    # Pre-stage-era rows say 'completed' (db/merchant_audit_runs.py COMPLETED_RUN_STATUSES); nothing writes it today.
    await db.execute("UPDATE merchant_audit_runs SET status = 'completed' WHERE run_id = CAST(:id AS UUID)", {"id": ids["ready"]})
    by = {r["run_id"]: r for r in (await _list())["runs"]}
    assert by[ids["ready"]]["state"] == "ready"
    assert ids["ready"] in [r["run_id"] for r in (await _list(state="ready"))["runs"]]


async def test_pages_by_cursor_with_no_run_twice_or_missed_even_on_one_timestamp(db):
    ids = await _seed(db)
    # Two runs on the very same instant: the cursor's run_id breaks the tie.
    await db.execute("UPDATE merchant_audit_runs SET requested_at = (SELECT max(requested_at) FROM merchant_audit_runs)")
    seen, cursor = [], None
    for _ in range(5):
        out = await _list(limit=1, cursor=cursor)
        seen += [r["run_id"] for r in out["runs"]]
        cursor = out["next_cursor"]
        if cursor is None:
            break
    assert sorted(seen) == sorted(ids.values())
    assert len(seen) == len(set(seen)) == 4


async def test_one_run_reads_with_its_report_and_an_unknown_one_is_404(db):
    from routes.agent_center_bd_routes import get_audit_run_for_staff

    ids = await _seed(db)
    out = await get_audit_run_for_staff(run_id=uuid.UUID(ids["ready"]), current_user=STAFF)
    assert out["run"]["domain"] == "shop.example.test"
    assert out["run"]["has_report"] is True
    # Only what the page shows, trimmed: never the whole report.
    assert out["report"] == {
        "verdict_explanation": "AI names other shops first.",
        "competitors": [{"host": "rival.example.test", "confidence": "verified_competitor", "times_cited": 4}],
    }
    running = await get_audit_run_for_staff(run_id=uuid.UUID(ids["running"]), current_user=STAFF)
    assert running["report"] is None and running["run"]["has_report"] is False
    funnel = await get_audit_run_for_staff(run_id=uuid.UUID(ids["funnel"]), current_user=STAFF)
    assert (funnel["run"]["state"], funnel["run"]["has_report"], funnel["report"]) == ("ready", False, None)
    with pytest.raises(HTTPException) as exc:
        await get_audit_run_for_staff(run_id=uuid.uuid4(), current_user=STAFF)
    assert (exc.value.status_code, exc.value.detail) == (404, "audit_run_not_found")


@pytest.mark.parametrize("kw,detail", [
    ({"state": "done"}, "state_invalid"),
    ({"kind": "partner"}, "kind_invalid"),
    ({"limit": 0}, "limit_invalid"),
    ({"limit": 101}, "limit_invalid"),
    ({"merchant_id": " "}, "merchant_id_invalid"),
    ({"merchant_id": "prospect_0123456789ab"}, "merchant_id_invalid"),
    ({"merchant_id": "m" * 201}, "merchant_id_invalid"),
    ({"cursor": "2026-12-10T00:00:00+00:00"}, "cursor_invalid"),
    ({"cursor": "2026-12-10T00:00:00|" + str(uuid.uuid4())}, "cursor_invalid"),
    ({"cursor": "2026-12-10T00:00:00+00:00|not-a-uuid"}, "cursor_invalid"),
    ({"cursor": "0001-01-01T00:00:00+14:00|" + str(uuid.uuid4())}, "cursor_invalid"),
    ({"cursor": "9999-12-31T23:59:59-14:00|" + str(uuid.uuid4())}, "cursor_invalid"),
])
async def test_bad_parameters_are_refused_with_a_fixed_code(db, kw, detail):
    with pytest.raises(HTTPException) as exc:
        await _list(**kw)
    assert (exc.value.status_code, exc.value.detail) == (400, detail)


@pytest.mark.parametrize("role", ["super_admin", "admin", "employee"])
async def test_every_staff_role_reads_the_list_and_a_run(db, role):
    from routes.agent_center_bd_routes import get_audit_run_for_staff

    ids = await _seed(db)
    assert len((await _list(current_user={"role": role}))["runs"]) == 4
    assert (await get_audit_run_for_staff(run_id=uuid.UUID(ids["ready"]), current_user={"role": role}))["run"]["state"] == "ready"


@pytest.mark.parametrize("role", ["outsourced", "merchant", "agent", "superadmin", None])
async def test_a_non_staff_caller_reads_nothing(db, role):
    from routes.agent_center_bd_routes import get_audit_run_for_staff

    ids = await _seed(db)
    with pytest.raises(HTTPException) as exc:
        await _list(current_user={"role": role})
    assert exc.value.status_code == 403
    with pytest.raises(HTTPException) as exc:
        await get_audit_run_for_staff(run_id=uuid.UUID(ids["ready"]), current_user={"role": role})
    assert exc.value.status_code == 403
