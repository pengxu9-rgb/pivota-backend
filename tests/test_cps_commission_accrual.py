"""services/cps_commission_accrual and its two staff reads, without a database: the basis, the price, which moments
count for which deal, what one sale writes, every column each statement names, the flag, readiness and the
refusals. The ledger itself runs on Postgres in tests/test_cps_commission_accrual_postgres.py.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from routes import employee_cps_deals as route
from services import cps_commission_accrual as accrual
from services import cps_deals
from services.cps_commission_accrual import _Deal, _Terms
from services.cps_deals import DealError
from utils.auth import get_current_user

_ROOT = Path(__file__).resolve().parent.parent
_UP = _ROOT / "db/migrations/314_cps_commission_entries.sql"
_DOWN = _ROOT / "db/migrations/down/314_cps_commission_entries_down.sql"
T0 = datetime(2026, 12, 1, tzinfo=timezone.utc)
DOMAIN = "shop.example.com"


def _at(days: float) -> datetime:
    return T0 + timedelta(days=days)


# ── the basis and the price ─────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("kind, row, basis", [
    ("a2a", {"final_total_minor": 2198, "shipping_minor": 300, "tax_minor": 98}, 1800),
    ("reap", {"final_total_minor": 5000, "shipping_minor": 0, "tax_minor": 0}, 5000),
    # Reap's live subtotal is not the basis: it is written only when a live quote differed, and holds the tax
    # when prices include it.
    ("reap", {"live_items_subtotal_minor": 9999, "final_total_minor": 5000, "shipping_minor": 500,
              "tax_minor": 450}, 4050),
    ("a2a", {"final_total_minor": 2198, "shipping_minor": None, "tax_minor": 98}, None),
    ("a2a", {"final_total_minor": 2198, "shipping_minor": 300}, None),
    ("a2a", {"final_total_minor": 100, "shipping_minor": 300, "tax_minor": 0}, None),
    ("a2a", {"final_total_minor": -1, "shipping_minor": 0, "tax_minor": 0}, None),
    ("a2a", {"final_total_minor": True, "shipping_minor": 0, "tax_minor": 0}, None),
    ("a2a", {"final_total_minor": "2198", "shipping_minor": 0, "tax_minor": 0}, None),
    ("a2a", {"final_total_minor": 10 ** 12 + 1, "shipping_minor": 0, "tax_minor": 0}, None),
    ("a2a", {"final_total_minor": 10 ** 12, "shipping_minor": 0, "tax_minor": 0}, 10 ** 12),
    ("ucp_handoff", {"final_total_minor": 2198, "shipping_minor": 0, "tax_minor": 0}, None),
])
def test_the_basis_is_the_items_before_tax_and_shipping_or_unknown(kind, row, basis):
    assert accrual.item_basis(kind, row) == basis


@pytest.mark.parametrize("basis, rate, share, commission, agent", [
    (1800, 800, 2000, 144, 28),        # 144 x 20% = 28.8 -> 28
    (999, 800, 2000, 79, 15),          # 79.92 -> 79; 15.8 -> 15
    (1, 800, 2000, 0, 0),
    (0, 800, 2000, 0, 0),
    (10 ** 12, 10000, 10000, 10 ** 12, 10 ** 12),
    (None, 800, 2000, None, None),
])
def test_the_price_is_floored_to_a_whole_minor_unit(basis, rate, share, commission, agent):
    assert accrual.price(basis, rate, share) == (commission, agent)


def test_the_python_price_is_the_migrations_arithmetic_check():
    up = _UP.read_text()
    assert "commission_minor = (basis_minor * rate_bp) / 10000" in up
    assert "agent_share_minor = (commission_minor * agent_share_bp) / 10000" in up
    assert f"basis_minor <= {accrual.MAX_BASIS_MINOR}" in up


# ── which moments count for which deal ──────────────────────────────────────────────────────────────────────────

def _terms(tid, day, rate=800, window=30, share=2000):
    return _Terms("cpst_" + tid * 24, _at(day), rate, window, share)


def _deal(holds=((DOMAIN, 0, None),), live=((0, None),), terms=(("a", 0),)):
    far = accrual._FAR_FUTURE
    return _Deal(
        "cpsd_" + "d" * 24,
        holds=[(d, _at(a), _at(b) if b is not None else far) for d, a, b in holds],
        live=[(_at(a), _at(b) if b is not None else far) for a, b in live],
        terms=[_terms(t, day) for t, day in terms],
    )


def test_terms_in_force_are_the_newest_approved_at_or_before_the_moment():
    deal = _deal(terms=(("a", 0), ("b", 10)))
    assert deal.terms_at(_at(-1)) is None
    assert deal.terms_at(_at(0)).terms_id.startswith("cpst_a")
    assert deal.terms_at(_at(9.99)).terms_id.startswith("cpst_a")
    assert deal.terms_at(_at(10)).terms_id.startswith("cpst_b")


def test_a_sale_counts_while_held_and_live_and_from_the_first_approval_on():
    deal = _deal(holds=((DOMAIN, 0, 20), ("other.example", 5, None)), live=((2, 8), (12, None)),
                 terms=(("a", 3), ("b", 15)))
    got = accrual.intervals({deal.deal_id: deal})
    assert got == [
        (deal.deal_id, "other.example", _at(5), _at(8)),
        (deal.deal_id, "other.example", _at(12), accrual._FAR_FUTURE),
        (deal.deal_id, DOMAIN, _at(3), _at(8)),
        (deal.deal_id, DOMAIN, _at(12), _at(20)),
    ]


def test_a_deal_with_no_approved_terms_or_never_live_counts_nothing():
    assert accrual.intervals({"x": _deal(terms=())}) == []
    assert accrual.intervals({"x": _deal(live=())}) == []


def test_a_pause_is_not_live_and_its_end_is_live_again():
    deal = _deal(live=((0, 5), (7, None)))
    assert deal.live_at(_at(4.9)) and not deal.live_at(_at(5)) and not deal.live_at(_at(6.9))
    assert deal.live_at(_at(7))


# ── what one sale writes ────────────────────────────────────────────────────────────────────────────────────────

def _sale(**over):
    row = {"id": "ap_1", "agent_id": "agent_partner", "merchant_domain": "WWW.Shop.Example.com.", "currency": "usd",
           "final_total_minor": 2198, "shipping_minor": 300, "tax_minor": 98, "terminal_at": _at(4)}
    row.update(over)
    return row


def test_a_sale_writes_one_pending_entry_priced_under_the_terms_then_in_force():
    deal = _deal(terms=(("a", 0), ("b", 10)))
    entry = accrual.entry_for("a2a", _sale(), deal, DOMAIN)
    assert re.fullmatch(r"cpse_[0-9a-f]{24}", entry.pop("entry_id"))
    assert entry == {
        "source_kind": "a2a", "source_ref": "ap_1", "confirmed_by": "our_rail", "deal_id": deal.deal_id,
        "terms_id": "cpst_" + "a" * 24, "store_domain": DOMAIN, "agent_id": "agent_partner", "sold_at": _at(4),
        "currency": "USD", "basis_status": "known", "basis_minor": 1800, "rate_bp": 800, "commission_minor": 144,
        "agent_share_bp": 2000, "agent_share_minor": 28, "window_ends_at": _at(34),
    }
    assert accrual.entry_for("a2a", _sale(terminal_at=_at(11)), deal, DOMAIN)["terms_id"] == "cpst_" + "b" * 24


def test_a_handoff_is_written_with_an_unknown_basis_and_no_money():
    entry = accrual.entry_for("ucp_handoff", {"id": "clk_1", "agent_id": "agent_partner", "merchant_domain": DOMAIN,
                                              "currency": "JPY", "terminal_at": _at(4)}, _deal(), DOMAIN)
    assert (entry["confirmed_by"], entry["basis_status"], entry["basis_minor"], entry["commission_minor"],
            entry["agent_share_minor"]) == ("store_report", "unknown", None, None, None)


@pytest.mark.parametrize("over", [
    {"merchant_domain": "other.example.com"},
    {"merchant_domain": "shop.example.com/path"},
    {"merchant_domain": None},
    {"currency": "US"}, {"currency": "U$D"}, {"currency": None},
    {"terminal_at": None},
    {"terminal_at": _at(-1)},          # before the first approval
])
def test_a_sale_that_cannot_be_placed_writes_nothing(over):
    assert accrual.entry_for("a2a", _sale(**over), _deal(), DOMAIN) is None


def test_a_sale_while_the_deal_was_paused_writes_nothing():
    assert accrual.entry_for("a2a", _sale(terminal_at=_at(6)), _deal(live=((0, 5), (7, None))), DOMAIN) is None


@pytest.mark.parametrize("agent", ["someone@example.test", "x" * 129, "", None, "   "])
def test_an_agent_id_that_is_not_one_is_not_written(agent):
    assert accrual.entry_for("a2a", _sale(agent_id=agent), _deal(), DOMAIN)["agent_id"] is None


def test_a_naive_moment_is_read_as_utc():
    naive = _at(4).replace(tzinfo=None)
    assert accrual.entry_for("a2a", _sale(terminal_at=naive), _deal(), DOMAIN)["sold_at"] == _at(4)


def test_test_orders_come_from_the_list_the_activity_report_and_orders_page_use(monkeypatch):
    monkeypatch.setenv("AGENT_ACTIVITY_TEST_PURCHASE_IDS", "ap_test_1, pp_test_2")
    assert {"ap_test_1", "pp_test_2"} <= set(accrual._test_ids())
    assert "AGENT_ACTIVITY_TEST_PURCHASE_IDS" in accrual.__doc__
    assert "ORDERS_TEST_PURCHASE_IDS" not in accrual.__doc__.replace("AGENT_ACTIVITY_TEST_PURCHASE_IDS", "")


# ── every column each statement names: no buyer data, ever ──────────────────────────────────────────────────────

STATEMENTS = {
    "_A2A_SALES_SQL": {"r.id", "r.agent_id", "r.merchant_domain", "r.currency", "r.final_total_minor",
                       "r.shipping_minor", "r.tax_minor", "r.terminal_at", "r.state", "p.id", "p.rail",
                       "p.rail_purchase_id", "x.source_kind", "x.source_ref"},
    "_REAP_SALES_SQL": {"r.id", "r.agent_id", "r.merchant_domain", "r.currency", "r.final_total_minor",
                        "r.shipping_minor", "r.tax_minor", "r.terminal_at", "r.state", "p.id", "p.rail",
                        "p.rail_purchase_id", "x.source_kind", "x.source_ref"},
    "_UCP_SALES_SQL": {"h.click_id", "h.agent_id", "h.dest_domain", "h.surface", "h.context->kind",
                       "h.context->test_traffic", "h.context->referral_click_id", "c.click_id", "c.agent_id",
                       "c.context->test_traffic", "e.edge_id", "e.converted_at", "e.currency",
                       "e.refund_amount_cents", "e.click_id", "e.state", "e.agent_id", "e.metadata->test_traffic",
                       "e.metadata->partner_provenance", "e.created_at", "s.currency", "s.converted_at",
                       "x.source_kind", "x.source_ref"},
    "_UCP_REFUNDED_SQL": {"x.entry_id", "x.source_ref", "x.source_kind", "x.stage", "h.click_id", "h.agent_id",
                          "h.context->referral_click_id", "c.click_id", "c.agent_id", "c.context->test_traffic",
                          "e.edge_id", "e.converted_at", "e.currency", "e.refund_amount_cents", "e.click_id",
                          "e.state", "e.agent_id", "e.metadata->test_traffic", "e.metadata->partner_provenance",
                          "e.created_at", "s.refund_amount_cents"},
    "_TEST_ENTRIES_SQL": {"x.entry_id", "x.stage", "x.source_kind", "x.source_ref", "p.rail", "p.rail_purchase_id",
                          "p.id"},
    "_HOLDS_SQL": {"d.deal_id", "d.domain", "d.held_from", "d.released_at"},
    "_LIVE_EVENTS_SQL": {"e.deal_id", "e.kind", "e.at", "e.event_id"},
    "_APPROVED_SQL": {"t.deal_id", "t.terms_id", "t.base_rate_bp", "t.return_window_days", "t.agent_share_bp",
                      "x.decided_at", "x.terms_id", "x.decision"},
    "_SUMMARY_SQL": {"x.currency", "x.stage", "x.basis_status", "x.basis_minor", "x.commission_minor",
                     "x.agent_share_minor", "x.deal_id"},
    "_ENTRIES_SQL": {"x.entry_id", "x.source_kind", "x.source_ref", "x.confirmed_by", "x.terms_id",
                     "x.store_domain", "x.agent_id", "x.sold_at", "x.currency", "x.basis_status", "x.basis_minor",
                     "x.rate_bp", "x.commission_minor", "x.agent_share_bp", "x.agent_share_minor",
                     "x.window_ends_at", "x.stage", "x.approved_at", "x.reversed_at", "x.reversed_reason",
                     "x.deal_id"},
}
#: Statements that name no alias: their whole text is pinned instead.
BARE = {"_DEALS_SQL": "SELECT deal_id FROM public.cps_deals"}
_REF = re.compile(r"\b([a-z])\.([a-z_]+)\b(?:\s*->>?\s*'([a-z_]+)')?")
_BUYER_WORDS = ("buyer", "email", "address", "phone", "user_ref", "member", "checkout_url", "card", "payment_method",
                "client_secret", "customer", "ip_address", "user_agent", "order_status_url", "items", "line_items")


def _refs(sql: str) -> set:
    return {f"{a}.{c}" + (f"->{k}" if k else "") for a, c, k in _REF.findall(sql) if a != "j"}


@pytest.mark.parametrize("name", sorted(STATEMENTS))
def test_every_statement_names_exactly_its_pinned_columns(name):
    sql = getattr(accrual, name)
    assert _refs(sql) == STATEMENTS[name]


def test_every_select_in_the_module_is_pinned():
    named = {n for n in dir(accrual) if n.endswith("_SQL") and n.startswith("_")}
    assert named == set(STATEMENTS) | set(BARE) | {"_INSERT_SQL", "_REVERSE_SQL", "_APPROVE_SQL", "_LOCK_SQL",
                                                  "_DOMAIN_SQL", "_CUTOFF_SQL", "_HOLD_DEALS_SQL",
                                                  "_RUN_LOCK_TIMEOUT_SQL", "_STATEMENT_TIMEOUT_SQL",
                                                  "_NO_STATEMENT_TIMEOUT_SQL", "_SET_STATEMENT_TIMEOUT_SQL",
                                                  "_LOCK_TIMEOUT_SQL", "_SET_LOCK_TIMEOUT_SQL", "_LEDGER_REWRITES_SQL"}
    assert accrual._CUTOFF_SQL == "SELECT clock_timestamp() AS cutoff"
    assert accrual._LOCK_TIMEOUT_SQL == "SELECT current_setting('lock_timeout') AS timeout"
    assert accrual._SET_LOCK_TIMEOUT_SQL == (
        "SELECT set_config('lock_timeout', CASE WHEN CAST(CAST(:timeout AS text) AS interval) = interval '0' "
        "OR CAST(CAST(:timeout AS text) AS interval) > CAST(CAST(:cap AS text) AS interval) "
        "THEN CAST(:cap AS text) ELSE CAST(:timeout AS text) END, true) AS timeout")
    rewrites = " ".join(accrual._LEDGER_REWRITES_SQL.split())
    assert rewrites == (
        "SELECT (SELECT COUNT(*) FROM pg_catalog.pg_rewrite r WHERE r.ev_class = c.oid AND r.rulename <> '_RETURN') "
        "AS rules, (c.relrowsecurity OR c.relforcerowsecurity) AS row_security FROM pg_catalog.pg_class c JOIN "
        "pg_catalog.pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'public' AND c.relname = "
        "'cps_commission_entries'")
    assert accrual._HOLD_DEALS_SQL == "SELECT deal_id FROM public.cps_deals ORDER BY deal_id FOR SHARE"


def test_a_run_reads_its_clock_then_holds_every_deal_then_reads_them():
    import inspect

    source = inspect.getsource(accrual._run)
    # Review 4: the session's lock_timeout is read before the run's is set and put back right after the hold.
    order = [source.index(name) for name in ("_LOCK_SQL", "(_LOCK_TIMEOUT_SQL)", "_RUN_LOCK_TIMEOUT_SQL", "_CUTOFF_SQL",
                                             "_NO_STATEMENT_TIMEOUT_SQL", "_HOLD_DEALS_SQL",
                                             "_SET_STATEMENT_TIMEOUT_SQL", "_SET_LOCK_TIMEOUT_SQL",
                                             'phase["holding"] = False', "_load_deals()", "min(until, now, cutoff)")]
    assert order == sorted(order)


def test_no_file_of_4b_cites_a_plan_outside_the_repo():
    for path in ("db/migrations/314_cps_commission_entries.sql", "db/migrations/down/314_cps_commission_entries_down.sql",
                 "services/cps_commission_accrual.py", "routes/employee_cps_deals.py"):
        assert "reports/employee_portal_phase4_plan" not in (_ROOT / path).read_text(), path


def test_readiness_knows_each_314_function_body_and_constraint():
    import hashlib

    up = (_ROOT / "db/migrations/314_cps_commission_entries.sql").read_text()
    bodies = dict(re.findall(r"CREATE OR REPLACE FUNCTION public\.(\w+)\(\) RETURNS trigger\nLANGUAGE plpgsql SET "
                             r"search_path = pg_catalog, pg_temp AS \$fn\$(.*?)\$fn\$;", up, re.S))
    assert {name: hashlib.md5(body.encode()).hexdigest() for name, body in bodies.items()} == accrual.FUNCTIONS
    assert {e.split(".", 1)[1].rsplit(":", 1)[0] for e in accrual.CONSTRAINTS} == set(
        re.findall(r"CONSTRAINT ((?:pk|ck|fk|uq)_\w+)", up))
    assert "uq_cps_deal_terms_terms_deal" not in up.split("rests on 311's uq_cps_deal_terms_terms_deal")[1]
    for name, text in BARE.items():
        assert " ".join(getattr(accrual, name).split()) == text


def test_no_statement_names_a_buyer_column():
    source = (_ROOT / "services/cps_commission_accrual.py").read_text()
    sql = "\n".join(v for n, v in vars(accrual).items() if n.endswith("_SQL") and isinstance(v, str))
    for word in _BUYER_WORDS:
        assert word not in sql.lower(), word
    assert "SELECT *" not in sql and ".*" not in sql
    assert "row_to_json" not in source and "to_jsonb" not in source


def test_the_writes_touch_only_the_ledger():
    for name in ("_INSERT_SQL", "_REVERSE_SQL", "_APPROVE_SQL"):
        sql = getattr(accrual, name)
        assert re.findall(r"\b(?:INSERT INTO|UPDATE)\s+([a-z_.]+)", sql) == ["public.cps_commission_entries"], name
    source = (_ROOT / "services/cps_commission_accrual.py").read_text()
    assert len(re.findall(r"\b(?:INSERT INTO|UPDATE|DELETE FROM)\s", source)) == 3


def test_every_table_is_named_with_its_schema():
    source = (_ROOT / "services/cps_commission_accrual.py").read_text()
    for match in re.finditer(r"\b(?:FROM|JOIN|INTO|UPDATE)\s+([a-z_.]+)", source):
        word = match.group(1)
        if word in ("pg_catalog.pg_class", "pg_catalog.pg_namespace", "pg_catalog.pg_trigger", "pg_catalog.pg_rewrite"):
            continue
        assert word.startswith("public."), match.group(0)


# ── readiness and the run when the ledger is not there ──────────────────────────────────────────────────────────

async def test_a_run_writes_nothing_while_the_ledger_is_not_set_up(monkeypatch):
    async def not_ready():
        return False

    def refuse(*args, **kwargs):
        raise AssertionError("no database call while the ledger is not set up")

    monkeypatch.setattr(accrual, "ledger_ready", not_ready)
    monkeypatch.setattr(accrual.database, "transaction", refuse)
    monkeypatch.setattr(accrual.database, "fetch_all", refuse)
    got = await accrual.run_once(T0)
    assert got["skipped"] == "ledger_not_set_up" and got["written"] == {"a2a": 0, "reap": 0, "ucp_handoff": 0}


async def test_the_ledger_is_not_ready_while_311_is_not(monkeypatch):
    async def not_ready():
        return False

    async def refuse(*args, **kwargs):
        raise AssertionError("314 is not read while 311 is not whole")

    monkeypatch.setattr(cps_deals, "deals_ready", not_ready)
    monkeypatch.setattr(accrual.database, "fetch_one", refuse)
    assert await accrual.ledger_ready() is False


def test_the_job_flag_takes_only_a_yes(monkeypatch):
    for value, on in (("true", True), (" TRUE ", True), ("1", True), ("", False), ("false", False), ("no", False)):
        monkeypatch.setenv(accrual.ENABLED_ENV, value)
        assert accrual.is_enabled() is on
    monkeypatch.delenv(accrual.ENABLED_ENV)
    assert accrual.is_enabled() is False


# ── the staff reads' refusals (no database: each is refused before it is read) ──────────────────────────────────

_DEAL = "cpsd_" + "a" * 24


@pytest.mark.parametrize("call, code", [
    (lambda: accrual.entries("cpsd_nope"), (404, "deal_not_found")),
    (lambda: accrual.entries(_DEAL, stage="refunded"), (400, "stage_invalid")),
    (lambda: accrual.entries(_DEAL, cursor="not-a-time|cpse_" + "a" * 24), (400, "cursor_invalid")),
    (lambda: accrual.entries(_DEAL, cursor=_at(1).isoformat() + "|cpse_short"), (400, "cursor_invalid")),
    (lambda: accrual.entries(_DEAL, cursor=_at(1).isoformat()), (400, "cursor_invalid")),
    (lambda: accrual.summary("cpsd_" + "Z" * 24), (404, "deal_not_found")),
])
async def test_a_bad_read_is_refused_with_a_fixed_code(call, code):
    with pytest.raises(DealError) as caught:
        await call()
    assert (caught.value.status, caught.value.code) == code


# ── the routes ──────────────────────────────────────────────────────────────────────────────────────────────────

def _app(user=None):
    app = FastAPI()
    app.include_router(route.router)
    if user is not None:
        app.dependency_overrides[get_current_user] = lambda: dict(user)
    return app


async def _get(app, path):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        return await http.get(path)


_LEDGER_ROUTES = ["/employee/cps/commission/summary", f"/employee/cps/commission/summary?deal_id={_DEAL}",
                  f"/employee/cps/deals/{_DEAL}/commission", f"/employee/cps/deals/{_DEAL}/commission?stage=pending"]


@pytest.fixture(autouse=True)
def _fresh_limits():
    route._reset_for_tests()
    yield
    route._reset_for_tests()


@pytest.mark.parametrize("path", _LEDGER_ROUTES)
async def test_while_the_flag_is_off_the_ledger_reads_are_a_404_before_auth(monkeypatch, path):
    monkeypatch.delenv(route.ENABLED_ENV, raising=False)
    assert (await _get(_app(), path)).status_code == 404


@pytest.mark.parametrize("path", _LEDGER_ROUTES)
async def test_while_314_is_not_applied_the_ledger_reads_are_a_503(monkeypatch, path):
    monkeypatch.setenv(route.ENABLED_ENV, "true")

    async def not_ready():
        return False

    monkeypatch.setattr(accrual, "ledger_ready", not_ready)
    answer = await _get(_app({"sub": "staff_1", "role": "admin"}), path)
    assert (answer.status_code, answer.json()["detail"]) == (503, "cps_ledger_not_set_up")


@pytest.mark.parametrize("path", _LEDGER_ROUTES)
async def test_the_ledger_reads_are_for_staff(monkeypatch, path):
    monkeypatch.setenv(route.ENABLED_ENV, "true")
    seen = []

    async def ready():
        return True

    async def summary(deal_id=None):
        seen.append(("summary", deal_id))
        return {"ok": True}

    async def entries(deal_id, stage=None, cursor=None, limit=50):
        seen.append(("entries", deal_id, stage, cursor, limit))
        return {"ok": True}

    monkeypatch.setattr(accrual, "ledger_ready", ready)
    monkeypatch.setattr(accrual, "summary", summary)
    monkeypatch.setattr(accrual, "entries", entries)
    for role, allowed in (("merchant", False), ("agent", False), ("outsourced", False), ("employee", True),
                          ("admin", True), ("super_admin", True)):
        route._reset_for_tests()
        answer = await _get(_app({"sub": "staff_1", "role": role}), path)
        assert answer.status_code == (200 if allowed else 403), (role, answer.status_code)
    assert seen and all(call[1] in (None, _DEAL) for call in seen)


async def test_a_service_refusal_is_answered_with_its_code(monkeypatch):
    monkeypatch.setenv(route.ENABLED_ENV, "true")

    async def ready():
        return True

    monkeypatch.setattr(accrual, "ledger_ready", ready)
    app = _app({"sub": "staff_1", "role": "employee"})
    answer = await _get(app, f"/employee/cps/deals/{_DEAL}/commission?stage=refunded")
    assert (answer.status_code, answer.json()["detail"]) == (400, "stage_invalid")
    answer = await _get(app, f"/employee/cps/deals/{_DEAL}/commission?limit=101")
    assert answer.status_code == 422


# ── migration 314 ───────────────────────────────────────────────────────────────────────────────────────────────

def test_314_down_is_one_statement_that_refuses_while_an_entry_exists():
    down = _DOWN.read_text()
    body = "\n".join(line for line in down.splitlines() if not line.startswith("--")).strip()
    assert body.startswith("DO $down$") and body.endswith("$down$;") and body.count("$down$") == 2
    from db.sql_migrations import split_statements

    assert len(split_statements(down)) == 1
    assert "IF EXISTS (SELECT 1 FROM public.cps_commission_entries)" in down and "314 down refused" in down


def test_314_is_exempt_from_the_startup_heal_and_names_every_table_with_its_schema():
    up = _UP.read_text()
    assert "schema-guard-exempt:" in up
    assert "SET search_path = pg_catalog, pg_temp" in up
    for match in re.finditer(r"\b(?:TABLE|REFERENCES|ON|INTO|FROM|UPDATE)\s+([a-z_]+)\b(?!\.)", up):
        word = match.group(1)
        assert not word.startswith("cps_"), match.group(0)


def test_the_stages_the_reads_know_are_the_migrations():
    up = _UP.read_text()
    assert "stage::text IN ('pending', 'approved', 'reversed', 'invoiced', 'paid')" in " ".join(up.split())
    assert accrual.STAGES == ("pending", "approved", "reversed", "invoiced", "paid")


class _Err(Exception):
    def __init__(self, sqlstate):
        super().__init__(f"error {sqlstate}")
        self.sqlstate = sqlstate


@pytest.mark.parametrize("sqlstate, refused", [
    ("23505", True), ("23514", True), ("23503", True), ("22003", True), ("22P02", True), ("P0001", True),
    ("22000", False), ("42501", False), ("42P01", False), ("53100", False), ("53200", False), ("53300", False), ("58030", False),
    ("XX000", False), ("57014", False), ("40P01", False), ("40001", False), ("55P03", False), ("P0002", False),
    (None, False),
])
def test_only_a_refusal_of_the_row_is_counted_refused_and_anything_else_fails_the_run(sqlstate, refused):
    """Review 4 (MUST 1): an allow-list. A lost grant, a full disk or an internal error must fail the run."""
    assert accrual.is_refusal(_Err(sqlstate)) is refused
    assert accrual.is_refusal(RuntimeError("no sqlstate")) is False


@pytest.mark.parametrize("sqlstate, logged", [("23514", "-"), ("22003", "-"), ("P0001", "cps_commission_entries: a check")])
async def test_a_refusal_logs_the_message_only_for_314s_own_checks(monkeypatch, caplog, sqlstate, logged):
    """Review 5: a 23xxx/22xxx message can carry a value; only P0001's first line (it names 314's check) is logged."""
    from contextlib import asynccontextmanager

    class _Refused(Exception):
        def __init__(self):
            super().__init__(f"cps_commission_entries: a check, value 4155550123\nDETAIL: Failing row contains (secret)")
            self.sqlstate = sqlstate

    @asynccontextmanager
    async def savepoint():
        yield

    async def refuse(*args, **kwargs):
        raise _Refused()

    monkeypatch.setattr(accrual.database, "transaction", savepoint)
    monkeypatch.setattr(accrual.database, "fetch_one", refuse)
    summary = {"refused": 0}
    with caplog.at_level("WARNING", logger=accrual.logger.name):
        assert await accrual._write_entry({"source_kind": "a2a", "source_ref": "ref_1"}, summary) is False
    line = [r.getMessage() for r in caplog.records if "entry refused" in r.getMessage()][0]
    assert summary["refused"] == 1 and f"sqlstate={sqlstate}" in line and "secret" not in line
    assert line.endswith(f"message={logged}") if logged == "-" else f"message={logged}" in line
    if logged == "-":
        assert "4155550123" not in line

