"""services/cps_deals and routes/employee_cps_deals without a database: what a caller may send, who may call,
the flag, readiness and the refusal codes. The rules themselves run on Postgres in tests/test_cps_deals_postgres.py.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from routes import employee_cps_deals as route
from services import cps_deals
from services.cps_deals import DealError
from utils.auth import get_current_user

_ROOT = Path(__file__).resolve().parent.parent
_UP = _ROOT / "db/migrations/311_cps_deals.sql"
_DOWN = _ROOT / "db/migrations/down/311_cps_deals_down.sql"


def _code(call, *args):
    with pytest.raises(DealError) as caught:
        call(*args)
    return caught.value.status, caught.value.code


# ── domains ─────────────────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("raw, host", [
    ("Shop.Example.COM", "shop.example.com"),
    ("www.example.com", "example.com"),
    ("  example.co.uk. ", "example.co.uk"),
    ("xn--bcher-kva.example", "xn--bcher-kva.example"),
    # Review 8: "www." is taken off however many times it is there (the database refuses a leading one).
    ("www.www.shop.example", "shop.example"),
    ("WWW.www.Shop.Example", "shop.example"),
    ("1password.example", "1password.example"),
])
def test_a_domain_is_held_in_one_form(raw, host):
    assert cps_deals.normalize_domain(raw) == host


@pytest.mark.parametrize("raw", [
    "https://example.com", "example.com/path", "example.com:443", "user@example.com", "example", "",
    "bücher.example", "-bad.example", "bad-.example", "ex ample.com", "a" * 64 + ".com", 7, None,
    "example..com", ".example.com",
    # Review 9: an IP address is not a store domain; ASCII is checked before lower case (KELVIN SIGN lowers to "k").
    "10.0.0.1", "192.168.1.1.", "www.10.0.0.1", "shop.example.123", "\u212aelvin.example", "www.www.",
])
def test_anything_but_a_plain_host_is_refused(raw):
    assert _code(cps_deals.normalize_domain, raw) == (400, "domain_invalid")


def test_a_deal_names_one_to_twenty_distinct_domains():
    assert _code(cps_deals.normalize_domains, []) == (400, "domains_required")
    assert _code(cps_deals.normalize_domains, "example.com") == (400, "domains_required")
    assert _code(cps_deals.normalize_domains, [f"s{i}.example.com" for i in range(21)]) == (400, "too_many_domains")
    assert _code(cps_deals.normalize_domains, ["example.com", "WWW.example.com"]) == (400, "domain_repeated")
    assert cps_deals.normalize_domains(["b.example", "a.example"]) == ["b.example", "a.example"]


def test_the_python_domain_rule_is_the_migrations_rule():
    """Every host the service accepts, 311's CHECK accepts too (the same pattern, and no leading www.)."""
    up = _UP.read_text()
    assert "domain ~ '^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$'" in up
    assert "left(domain, 4) <> 'www.'" in up and "domain !~ '\\.[0-9]+$'" in up
    pattern = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$")
    for raw in ("Shop.Example.COM", "www.example.com", "xn--bcher-kva.example", "a-b.c-d.example"):
        assert pattern.match(cps_deals.normalize_domain(raw))


# ── terms ───────────────────────────────────────────────────────────────────────────────────────────────────────

_GOOD = {"base_rate_bp": 800, "category_rates": {"skincare": 1000}, "return_window_days": 30,
         "invoice_currency": "USD", "payment_due_days": 30, "agent_share_bp": 2000}


def test_good_terms_come_back_whole_with_the_one_basis():
    assert cps_deals.validate_terms(_GOOD) == {**_GOOD, "basis": cps_deals.BASIS}


@pytest.mark.parametrize("change, code", [
    ({"base_rate_bp": -1}, "base_rate_bp_invalid"),
    ({"base_rate_bp": 10001}, "base_rate_bp_invalid"),
    ({"base_rate_bp": 8.5}, "base_rate_bp_invalid"),
    ({"base_rate_bp": True}, "base_rate_bp_invalid"),
    ({"base_rate_bp": "800"}, "base_rate_bp_invalid"),
    ({"base_rate_bp": None}, "base_rate_bp_invalid"),
    ({"agent_share_bp": 10001}, "agent_share_bp_invalid"),
    ({"return_window_days": 366}, "return_window_days_invalid"),
    ({"payment_due_days": 181}, "payment_due_days_invalid"),
    ({"invoice_currency": "usd"}, "invoice_currency_invalid"),
    ({"invoice_currency": "US"}, "invoice_currency_invalid"),
    ({"basis": "order_total"}, "basis_invalid"),
    ({"category_rates": {"Skin Care": 900}}, "category_rates_invalid"),
    ({"category_rates": {"skincare": 10001}}, "category_rates_invalid"),
    ({"category_rates": {"skincare": "900"}}, "category_rates_invalid"),
    ({"category_rates": ["skincare"]}, "category_rates_invalid"),
    ({"category_rates": {f"c{i}": 1 for i in range(51)}}, "category_rates_invalid"),
])
def test_each_bad_term_is_refused_by_its_own_code(change, code):
    assert _code(cps_deals.validate_terms, {**_GOOD, **change}) == (400, code)


def test_the_python_term_bounds_are_the_migrations_bounds():
    up = _UP.read_text()
    for clause in ("base_rate_bp BETWEEN 0 AND 10000", "agent_share_bp BETWEEN 0 AND 10000",
                   "return_window_days BETWEEN 0 AND 365", "payment_due_days BETWEEN 0 AND 180",
                   "invoice_currency ~ '^[A-Z]{3}$'", "basis = 'item_price_before_tax_and_shipping'"):
        assert clause in up, clause


# ── who a write is recorded under, and ids ──────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("raw", ["", "   ", None, "staff@example.test", "x" * 129])
def test_a_write_is_never_recorded_under_an_email_or_nobody(raw):
    assert _code(cps_deals.check_actor, raw) == (403, "actor_unrecorded")


@pytest.mark.parametrize("kind, raw", [("deal", "cpsd_1"), ("deal", "cpst_" + "a" * 24), ("terms", "cpsd_" + "a" * 24),
                                       ("deal", "CPSD_" + "a" * 24), ("deal", None)])
def test_an_id_of_the_wrong_shape_is_simply_not_found(kind, raw):
    assert _code(cps_deals.check_id, kind, raw) == (404, f"{kind}_not_found")


def test_display_names_are_short_printable_text():
    assert cps_deals.check_display_name("  Example Store  ") == "Example Store"
    for raw in ("", "   ", "x" * 121, "Line\nbreak", None, 5):
        assert _code(cps_deals.check_display_name, raw) == (400, "display_name_invalid")


# ── the migration's own promises ────────────────────────────────────────────────────────────────────────────────

def test_311_states_how_it_is_applied_and_qualifies_every_name():
    up = _UP.read_text()
    assert "schema-guard-exempt:" in up
    for table in cps_deals.TABLES:
        assert f"CREATE TABLE IF NOT EXISTS public.{table} (" in up
    assert "SET search_path = pg_catalog, pg_temp" in up
    assert up.count("SET search_path = pg_catalog, pg_temp") == up.count("CREATE OR REPLACE FUNCTION")
    for table, names in cps_deals.TRIGGERS.items():
        for name in names:
            assert re.search(rf"CREATE (?:OR REPLACE |CONSTRAINT )TRIGGER {name}\s+(?:BEFORE|AFTER) [A-Z ]+ ON "
                             rf"public\.{table}\b", up), name
    # The constraint trigger has no OR REPLACE: it is dropped first, so the file can be re-run.
    assert "DROP TRIGGER IF EXISTS cps_deals_status_checked ON public.cps_deals;" in up
    assert "DEFERRABLE INITIALLY DEFERRED" in up
    # Review: no plan file outside the repo is cited.
    assert "reports/employee_portal_phase4_plan" not in up
    assert "reports/employee_portal_phase4_plan" not in (_ROOT / "services/cps_deals.py").read_text()
    assert "reports/employee_portal_phase4_plan" not in (_ROOT / "routes/employee_cps_deals.py").read_text()


def test_readiness_knows_each_function_body_as_311_writes_it():
    up = _UP.read_text()
    bodies = dict(re.findall(r"CREATE OR REPLACE FUNCTION public\.(\w+)\(\) RETURNS trigger\nLANGUAGE plpgsql SET "
                             r"search_path = pg_catalog, pg_temp AS \$fn\$(.*?)\$fn\$;", up, re.S))
    assert {name: hashlib.md5(body.encode()).hexdigest() for name, body in bodies.items()} == cps_deals.FUNCTIONS
    named = set(re.findall(r"CONSTRAINT ((?:pk|ck|fk|uq)_\w+)", up)) | {"cps_deals_status_checked"}
    assert {entry.split(".", 1)[1].rsplit(":", 1)[0] for entry in cps_deals.CONSTRAINTS} == named
    for table, triggers in cps_deals.TRIGGERS.items():
        for name, (function, _) in triggers.items():
            assert re.search(rf"TRIGGER {name}\s+(?:BEFORE|AFTER) [A-Z ]+ ON public\.{table}\b[^;]*"
                             rf"EXECUTE FUNCTION public\.{function}\(\);", up), name


def test_writes_are_admins_and_invoices_are_in_a_currency():
    from services.payment_orchestration.checkout_amounts import _ISO_4217
    from utils.auth import ADMIN_ROLES

    assert list(cps_deals.WRITE_ROLES) == list(ADMIN_ROLES)
    assert cps_deals.INVOICE_CURRENCIES == _ISO_4217 - cps_deals.NOT_INVOICE_CURRENCIES
    assert cps_deals.NOT_INVOICE_CURRENCIES <= _ISO_4217
    for bad in ("ABC", "XXX", "XAU", "usd", "US"):
        assert _code(cps_deals.validate_terms, {**_GOOD, "invoice_currency": bad}) == (400, "invoice_currency_invalid")


def test_the_second_person_rule_and_the_proposer_copy_are_in_the_schema():
    up = _UP.read_text()
    assert "CHECK (\n        decision <> 'approved' OR lower(decided_by) <> lower(proposed_by))" in up
    assert "CHECK (decision <> 'withdrawn' OR decided_by = proposed_by)" in up
    assert "FOREIGN KEY (terms_id, proposed_by)" in up and "UNIQUE (terms_id, proposed_by)" in up
    assert "ON public.cps_deal_domains (domain) WHERE released_at IS NULL" in up


def test_311_down_is_one_statement_that_refuses_while_a_deal_exists():
    down = _DOWN.read_text()
    body = "\n".join(line for line in down.splitlines() if not line.startswith("--")).strip()
    assert body.startswith("DO $down$") and body.endswith("$down$;") and body.count("$down$") == 2
    from db.sql_migrations import split_statements

    assert len(split_statements(down)) == 1
    assert "IF EXISTS (SELECT 1 FROM public.cps_deals)" in down and "311 down refused" in down
    assert down.index("LOCK TABLE public.cps_deals IN ACCESS EXCLUSIVE MODE;") < down.index("IF EXISTS (SELECT 1")


def test_the_service_names_only_qualified_tables():
    source = (_ROOT / "services/cps_deals.py").read_text()
    for match in re.finditer(r"\b(FROM|JOIN|INTO|UPDATE)\s+([a-z_.]+)", source):
        word = match.group(2)
        if word.startswith(("cps_", "merchant_onboarding")):
            pytest.fail(f"unqualified table: {match.group(0)}")


# ── routes ──────────────────────────────────────────────────────────────────────────────────────────────────────

#: An admin signed in through an employee membership (POST /api/auth/login's claims).
def _staff(role="admin", **extra):
    return {"sub": "idn_7", "email": "seven@example.test", "role": role, "membership_type": "employee",
            "employee_id": "emp_7", "membership_id": "mem_7", **extra}


def _app(user=None, *, dark=True):
    app = FastAPI()
    if dark:
        app.add_middleware(route.CpsDarkMiddleware)
    app.include_router(route.router)
    if user is not None:
        app.dependency_overrides[get_current_user] = lambda: dict(user)
    return app


async def _http(app, method, path, **kwargs):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        return await http.request(method, path, **kwargs)


_DEAL = "cpsd_" + "a" * 24
_TERMS = "cpst_" + "b" * 24
_ROUTES = [
    ("GET", "/employee/cps/deals", None),
    ("GET", f"/employee/cps/deals/{_DEAL}", None),
    ("POST", "/employee/cps/deals", {"display_name": "Example", "domains": ["example.com"]}),
    ("POST", f"/employee/cps/deals/{_DEAL}/domains", {"domain": "example.com"}),
    ("POST", f"/employee/cps/deals/{_DEAL}/domains/release", {"domain": "example.com"}),
    ("POST", f"/employee/cps/deals/{_DEAL}/terms", _GOOD),
    ("POST", f"/employee/cps/deals/{_DEAL}/terms/{_TERMS}/approve", None),
    ("POST", f"/employee/cps/deals/{_DEAL}/status", {"action": "pause"}),
]


@pytest.fixture(autouse=True)
def _fresh_limits():
    route._reset_for_tests()
    yield
    route._reset_for_tests()


@pytest.mark.parametrize("method, path, body", _ROUTES)
async def test_while_the_flag_is_off_every_route_is_a_404_before_auth(monkeypatch, method, path, body):
    monkeypatch.delenv(route.ENABLED_ENV, raising=False)
    answer = await _http(_app(), method, path, json=body)
    assert answer.status_code == 404


@pytest.mark.parametrize("method, path, body", _ROUTES)
async def test_while_311_is_not_applied_every_route_is_a_503(monkeypatch, method, path, body):
    monkeypatch.setenv(route.ENABLED_ENV, "true")

    async def not_ready():
        return False

    monkeypatch.setattr(cps_deals, "deals_ready", not_ready)
    answer = await _http(_app(_staff()), method, path, json=body)
    assert (answer.status_code, answer.json()["detail"]) == (503, "cps_deals_not_set_up")


@pytest.mark.parametrize("method, path, body", _ROUTES)
async def test_reads_are_for_staff_and_writes_for_admins(monkeypatch, method, path, body):
    monkeypatch.setenv(route.ENABLED_ENV, "true")

    async def ready():
        return True

    async def answer_anything(*args, **kwargs):
        return {"ok": True}

    monkeypatch.setattr(cps_deals, "deals_ready", ready)
    for name in ("list_deals", "get_deal", "create_deal", "add_domain", "release_domain", "propose_terms",
                 "decide_terms", "change_status"):
        monkeypatch.setattr(cps_deals, name, answer_anything)
    for role, allowed in (("merchant", False), ("agent", False), ("outsourced", False),
                          ("employee", method == "GET"), ("admin", True), ("super_admin", True)):
        route._reset_for_tests()
        answer = await _http(_app(_staff(role)), method, path, json=body)
        assert (answer.status_code < 300) is allowed, (role, answer.status_code)
        if not allowed:
            assert answer.status_code == 403


async def test_a_write_is_recorded_under_the_callers_user_id_and_refusals_are_fixed_codes(monkeypatch):
    monkeypatch.setenv(route.ENABLED_ENV, "true")
    seen = []

    async def ready():
        return True

    async def decide(actor, deal_id, terms_id, action):
        seen.append((actor, deal_id, terms_id, action))
        raise DealError(403, "second_person_required")

    monkeypatch.setattr(cps_deals, "deals_ready", ready)
    monkeypatch.setattr(cps_deals, "decide_terms", decide)
    app = _app(_staff())
    answer = await _http(app, "POST", f"/employee/cps/deals/{_DEAL}/terms/{_TERMS}/approve")
    assert (answer.status_code, answer.json()) == (403, {"detail": "second_person_required"})
    assert seen == [("emp_7", _DEAL, _TERMS, "approve")]
    assert isinstance(seen[0][0], cps_deals.Staff) and seen[0][0].membership_id == "mem_7"
    assert (await _http(app, "POST", f"/employee/cps/deals/{_DEAL}/terms/{_TERMS}/sign")).status_code == 422


@pytest.mark.parametrize("claims", [
    # The legacy /auth/signin token: sub is the employee id, no membership.
    {"sub": "emp_7", "email": "seven@example.test", "role": "admin"},
    _staff(membership_type="merchant"),
    _staff(employee_id=None),
    _staff(employee_id="  "),
    _staff(membership_id=None),
    _staff(employee_id=7),
])
async def test_a_write_needs_an_employee_membership_token(monkeypatch, claims):
    """Review HIGH: one person had two ids (legacy sub = employee id, membership sub = identity id). Writes take
    only the employee_id claim of an employee membership; nothing else writes."""
    monkeypatch.setenv(route.ENABLED_ENV, "true")
    called = []

    async def ready():
        return True

    async def decide(*args):
        called.append(args)
        return {}

    monkeypatch.setattr(cps_deals, "deals_ready", ready)
    monkeypatch.setattr(cps_deals, "decide_terms", decide)
    claims = {k: v for k, v in claims.items() if v is not None}
    answer = await _http(_app(claims), "POST", f"/employee/cps/deals/{_DEAL}/terms/{_TERMS}/approve")
    assert (answer.status_code, answer.json()) == (403, {"detail": "employee_membership_required"})
    assert called == []


@pytest.mark.parametrize("method, path, kwargs", [
    ("POST", "/employee/cps/deals", {"content": b"{not json", "headers": {"content-type": "application/json"}}),
    ("PUT", "/employee/cps/deals", {}),
    ("DELETE", f"/employee/cps/deals/{_DEAL}", {}),
    ("GET", "/employee/cps", {}),
    ("GET", "/employee/cps/commission/summary", {}),
])
async def test_while_the_flag_is_off_nothing_under_the_prefix_shows_it_exists(monkeypatch, method, path, kwargs):
    """Review 7: the router's 404 came after body parsing (422) and method matching (405). The middleware answers
    first; with the flag on, the same requests get the router's own answers."""
    monkeypatch.delenv(route.ENABLED_ENV, raising=False)
    answer = await _http(_app(_staff()), method, path, **kwargs)
    assert (answer.status_code, answer.json()) == (404, {"detail": "Not Found"})


async def test_with_the_flag_on_a_bad_body_and_a_wrong_method_get_their_own_answers(monkeypatch):
    monkeypatch.setenv(route.ENABLED_ENV, "true")
    app = _app(_staff())
    assert (await _http(app, "POST", "/employee/cps/deals", content=b"{not json",
                        headers={"content-type": "application/json"})).status_code == 422
    assert (await _http(app, "PUT", "/employee/cps/deals")).status_code == 405


async def test_a_caller_without_a_user_id_is_refused(monkeypatch):
    monkeypatch.setenv(route.ENABLED_ENV, "true")
    answer = await _http(_app({"email": "a@example.test", "role": "admin"}), "GET", "/employee/cps/deals")
    assert answer.status_code == 403


async def test_bodies_with_unknown_fields_are_refused(monkeypatch):
    monkeypatch.setenv(route.ENABLED_ENV, "true")

    async def ready():
        return True

    monkeypatch.setattr(cps_deals, "deals_ready", ready)
    app = _app(_staff())
    answer = await _http(app, "POST", "/employee/cps/deals",
                         json={"display_name": "Example", "domains": ["example.com"], "status": "live"})
    assert answer.status_code == 422
    answer = await _http(app, "POST", f"/employee/cps/deals/{_DEAL}/status", json={"action": "approve"})
    assert answer.status_code == 422


async def test_calls_past_the_limit_are_429(monkeypatch):
    monkeypatch.setenv(route.ENABLED_ENV, "true")

    async def ready():
        return True

    async def listed(status):
        return {"deals": [], "truncated": False}

    monkeypatch.setattr(cps_deals, "deals_ready", ready)
    monkeypatch.setattr(cps_deals, "list_deals", listed)
    app = _app({"sub": "staff_1", "role": "employee"})
    codes = [(await _http(app, "GET", "/employee/cps/deals")).status_code for _ in range(route.RATE_LIMIT_PER_MINUTE + 1)]
    assert codes[:-1] == [200] * route.RATE_LIMIT_PER_MINUTE and codes[-1] == 429
