"""TIERB_ELIGIBILITY_GATE_RETIRED: the daily Tier B verdict stops being a refusal source, and the crawl
jobs' pacer no longer lives in the Tier B job.

  * OFF (unset, or anything but exactly "1"): `is_cart_link_eligible` is main's, answer for answer.
  * ON ("1"): True for any key it can normalise, with no SQL at all; a key that cannot be a store is
    still False and a nonsense `max_age_hours` still raises.
  * The pacer (MIN_REQUEST_INTERVAL_S, BudgetExhausted, RequestPacer, PacedTransport) and the CLI logging
    setup are the SAME objects from jobs/crawl_job_common.py and from the Tier B job; the purchasability
    sweep and the WooCommerce proof job import them without importing the Tier B job.

The route-level halves (each purchase gate that calls the verdict) are in the route files:
tests/test_agent_commerce_purchase_create.py (the A2A create and the fenced link store check),
tests/test_shop_pay_purchase_open.py, tests/test_agent_commerce_reap_routes.py (create, which also runs the
rail's own start gate, and resume) and tests/reap_selection_prepare_cases.py (prepare); the freshness clock
and the directory in tests/test_freshness_directory_check.py.
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from db.database import IS_POSTGRES, database  # noqa: E402
import db.tierb_cart_link_eligibility as elig  # noqa: E402
from services.shopify_cart_link_preflight import PreflightResult, Verdict  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
TABLE = "tierb_cart_link_eligibility"
SHOP = "shop.example.com"
OFF_SPELLINGS = [None, "", "0", "true", "TRUE", "on", "yes", " 1", "1 ", "01", "2"]


def _result(verdict: str, host: str = SHOP, market: str = "US") -> PreflightResult:
    return PreflightResult(host=host, verdict=Verdict(verdict), retryable=verdict == "TRANSPORT_ERROR",
                           market=market, variant_id="50000000000001", variant_source="caller",
                           product_title="Item", price="9.99", detail=None)


def _ago(hours: float) -> str:
    seconds = int(hours * 3600)
    if IS_POSTGRES:
        return f"CURRENT_TIMESTAMP - INTERVAL '{seconds} seconds'"
    return f"datetime('now', '-{seconds} seconds')"


async def _age(hours: float) -> None:
    await database.execute(f"UPDATE {TABLE} SET checked_at = {_ago(hours)} WHERE shop_domain = :d", {"d": SHOP})


def _switch(monkeypatch, value):
    if value is None:
        monkeypatch.delenv(elig.RETIRED_ENV, raising=False)
    else:
        monkeypatch.setenv(elig.RETIRED_ENV, value)


@pytest.fixture
async def eligibility_db(monkeypatch):
    monkeypatch.delenv(elig.RETIRED_ENV, raising=False)
    was_connected = database.is_connected
    if not was_connected:
        await database.connect()
    await database.execute(f"DROP TABLE IF EXISTS {TABLE}")
    await elig.ensure_schema()
    yield
    await database.execute(f"DROP TABLE IF EXISTS {TABLE}")
    if not was_connected and database.is_connected:
        await database.disconnect()


# ── the switch ──────────────────────────────────────────────────────────────────────────────────────────────


def test_the_switch_name_and_its_only_on_value():
    assert elig.RETIRED_ENV == "TIERB_ELIGIBILITY_GATE_RETIRED"
    assert elig.gate_retired({elig.RETIRED_ENV: "1"}) is True
    for value in OFF_SPELLINGS:
        env = {} if value is None else {elig.RETIRED_ENV: value}
        assert elig.gate_retired(env) is False, value


def test_the_switch_is_read_on_every_call(monkeypatch):
    monkeypatch.delenv(elig.RETIRED_ENV, raising=False)
    assert elig.gate_retired() is False
    monkeypatch.setenv(elig.RETIRED_ENV, "1")
    assert elig.gate_retired() is True
    monkeypatch.setenv(elig.RETIRED_ENV, "0")
    assert elig.gate_retired() is False


# ── switch OFF: main's answers ──────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("switch", OFF_SPELLINGS)
async def test_switch_off_every_answer_is_mains(eligibility_db, monkeypatch, switch):
    _switch(monkeypatch, switch)
    assert await elig.is_cart_link_eligible(SHOP, "US") is False  # no row
    await elig.record_result(SHOP, "US", _result("TRANSPORT_ERROR"))
    assert await elig.is_cart_link_eligible(SHOP, "US") is False  # a NULL verdict
    await elig.record_result(SHOP, "US", _result("LOGIN_REQUIRED"))
    assert await elig.is_cart_link_eligible(SHOP, "US") is False  # a fresh negative verdict
    await elig.record_result(SHOP, "US", _result("ELIGIBLE"))
    assert await elig.is_cart_link_eligible(SHOP, "US") is True  # fresh ELIGIBLE
    assert await elig.is_cart_link_eligible(SHOP, "SG") is False  # another market
    await _age(49)
    assert await elig.is_cart_link_eligible(SHOP, "US") is False  # stale ELIGIBLE
    assert await elig.is_cart_link_eligible(SHOP, "US", max_age_hours=50) is True


async def test_switch_off_a_database_error_still_propagates(eligibility_db, monkeypatch):
    async def down(*a, **k):
        raise RuntimeError("database down")

    monkeypatch.setattr(elig.database, "fetch_one", down)
    with pytest.raises(RuntimeError):
        await elig.is_cart_link_eligible(SHOP, "US")


# ── switch ON: the verdict refuses nothing ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("state", ["no_row", "null_verdict", "negative", "stale_eligible", "fresh_eligible"])
async def test_switch_on_any_row_state_passes_with_no_sql(eligibility_db, monkeypatch, state):
    if state == "null_verdict":
        await elig.record_result(SHOP, "US", _result("TRANSPORT_ERROR"))
    elif state == "negative":
        await elig.record_result(SHOP, "US", _result("NOT_ACCEPTING_ORDERS"))
    elif state in ("stale_eligible", "fresh_eligible"):
        await elig.record_result(SHOP, "US", _result("ELIGIBLE"))
        if state == "stale_eligible":
            await _age(500)
    monkeypatch.setenv(elig.RETIRED_ENV, "1")

    async def no_sql(*a, **k):  # pragma: no cover - reached only by a regression
        raise AssertionError("the retired gate read the table")

    monkeypatch.setattr(elig.database, "fetch_one", no_sql)
    assert await elig.is_cart_link_eligible(SHOP, "US") is True
    assert await elig.is_cart_link_eligible("WWW.Shop.Example.com", "us") is True
    assert await elig.is_cart_link_eligible(SHOP, "SG") is True


async def test_switch_on_a_database_outage_does_not_refuse(eligibility_db, monkeypatch):
    monkeypatch.setenv(elig.RETIRED_ENV, "1")

    async def down(*a, **k):  # pragma: no cover - reached only by a regression
        raise RuntimeError("database down")

    monkeypatch.setattr(elig.database, "fetch_one", down)
    assert await elig.is_cart_link_eligible(SHOP, "US") is True


@pytest.mark.parametrize("domain, market", [
    ("https://shop.example.com/", "US"), ("", "US"), ("shop", "US"), (None, "US"), ("203.0.113.7", "US"),
    ("shop.example.com:8443", "US"), ("shop.example.com", "USA"), ("shop.example.com", None),
])
async def test_switch_on_a_key_that_cannot_be_a_store_is_still_false(eligibility_db, monkeypatch, domain, market):
    monkeypatch.setenv(elig.RETIRED_ENV, "1")
    assert await elig.is_cart_link_eligible(domain, market) is False


@pytest.mark.parametrize("bad", [0, 8761, 1.5, True, "48", None])
async def test_switch_on_a_nonsense_max_age_still_raises(eligibility_db, monkeypatch, bad):
    monkeypatch.setenv(elig.RETIRED_ENV, "1")
    with pytest.raises(ValueError):
        await elig.is_cart_link_eligible(SHOP, "US", max_age_hours=bad)


# ── the pacer, out of the Tier B job ────────────────────────────────────────────────────────────────────────

_SHARED = ("MIN_REQUEST_INTERVAL_S", "BudgetExhausted", "RequestPacer", "PacedTransport",
           "_cli_logging", "_quiet_http_client_logs", "_HTTP_CLIENT_LOGGERS")


def test_the_pacer_is_one_object_from_either_place():
    import jobs.crawl_job_common as common
    import jobs.tierb_cart_link_eligibility as tierb_job
    from jobs.crawl_job_common import MIN_REQUEST_INTERVAL_S, PacedTransport, RequestPacer
    from jobs.tierb_cart_link_eligibility import (
        MIN_REQUEST_INTERVAL_S as OLD_MIN,
        PacedTransport as OldPaced,
        RequestPacer as OldPacer,
    )

    assert (OLD_MIN, OldPaced, OldPacer) == (MIN_REQUEST_INTERVAL_S, PacedTransport, RequestPacer)
    assert OldPaced is PacedTransport and OldPacer is RequestPacer
    assert MIN_REQUEST_INTERVAL_S == 1.5
    for name in _SHARED:
        assert getattr(tierb_job, name) is getattr(common, name), name
    assert RequestPacer.__module__ == "jobs.crawl_job_common"
    # The floor still holds: a caller cannot lower it.
    assert RequestPacer(0.1).min_interval_s == MIN_REQUEST_INTERVAL_S


def test_the_sweep_and_the_woo_proof_job_take_the_pacer_from_the_neutral_module():
    import jobs.crawl_job_common as common
    import jobs.merchant_purchasability_sweep as sweep
    import jobs.woo_checkout_link_proof as woo

    for module, names in ((sweep, ("MIN_REQUEST_INTERVAL_S", "PacedTransport", "RequestPacer")),
                          (woo, ("MIN_REQUEST_INTERVAL_S", "PacedTransport", "RequestPacer", "_cli_logging"))):
        for name in names:
            assert getattr(module, name) is getattr(common, name), (module.__name__, name)
        tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
        imported = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
        imported |= {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
        assert "jobs.tierb_cart_link_eligibility" not in imported, module.__name__


@pytest.mark.parametrize("module", ["jobs.merchant_purchasability_sweep", "jobs.woo_checkout_link_proof"])
def test_importing_a_crawl_job_does_not_load_the_tierb_job(module):
    """In a fresh interpreter: the import graph, not just this file's own import lines."""
    code = (f"import sys, {module}\n"
            "sys.exit(1 if 'jobs.tierb_cart_link_eligibility' in sys.modules else 0)\n")
    env = {k: v for k, v in os.environ.items()
           if k not in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY")}
    done = subprocess.run([sys.executable, "-c", code], cwd=str(REPO), env=env, capture_output=True, text=True,
                          timeout=120)
    assert done.returncode == 0, (done.returncode, done.stderr[-2000:])
