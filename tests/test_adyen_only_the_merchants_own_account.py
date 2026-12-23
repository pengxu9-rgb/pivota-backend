"""An Adyen payment, refund or key check runs on the merchant's own key and account, or not at all.

The service has an Adyen key and account of its own in its settings. Four places used to put them in for a merchant's
missing or odd ones, so a merchant's payment could reach our account. Every test here sets ours to a value it would
recognise, and none may ever leave the process.
"""

from __future__ import annotations

import ast
import re
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
OUR_KEY = "SERVICE_OWN_KEY_" + "x" * 60
OUR_ACCOUNT = "ServiceOwnECOM"
KEY = "MERCHANT_KEY_" + "k" * 60
ACCOUNT = "ExampleStoreECOM"


class _Response:
    status_code = 200
    text = ""

    def json(self):
        return {"id": "S1", "sessionData": "data", "pspReference": "REF1"}


@pytest.fixture
def sent(monkeypatch):
    """Every request that would have left, with ours in the settings."""
    import httpx

    from config.settings import settings

    calls = []

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, json=None, headers=None, timeout=None):
            calls.append({"url": url, "json": json, "headers": headers})
            return _Response()

    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    monkeypatch.setattr(settings, "adyen_api_key", OUR_KEY, raising=False)
    monkeypatch.setattr(settings, "adyen_merchant_account", OUR_ACCOUNT, raising=False)
    yield calls
    assert OUR_KEY not in repr(calls) and OUR_ACCOUNT not in repr(calls)


@pytest.mark.parametrize("key", ["short_key", "k" * 49, "k" * 121, "k" * 400])
async def test_a_key_of_any_length_is_the_merchants_own(sent, key):
    from adapters.psp_adapter import get_psp_adapter

    adapter = get_psp_adapter("adyen", f" {key}\r\n", merchant_account=ACCOUNT)
    ok, _, error = await adapter.create_payment_intent(Decimal("5"), "USD", {"order_id": "O1"})

    assert ok, error
    assert [c["headers"]["X-API-Key"] for c in sent] == [key]
    assert [c["json"]["merchantAccount"] for c in sent] == [ACCOUNT]


@pytest.mark.parametrize("key", [None, "", " \r\n "])
def test_no_key_is_refused(sent, key):
    from adapters.psp_adapter import get_psp_adapter

    with pytest.raises(ValueError, match="Adyen API key is missing"):
        get_psp_adapter("adyen", key, merchant_account=ACCOUNT)


@pytest.mark.parametrize(
    "kwargs, message",
    [
        ({}, "account is missing"),
        ({"merchant_account": None}, "account is missing"),
        ({"merchant_account": "  "}, "account is missing"),
        ({"merchant_account": " acct_1ExampleStripe"}, "is a Stripe account id"),
    ],
)
def test_no_account_or_a_stripe_id_is_refused(sent, kwargs, message):
    from adapters.psp_adapter import get_psp_adapter

    with pytest.raises(ValueError, match=message):
        get_psp_adapter("adyen", KEY, **kwargs)


@pytest.mark.parametrize("account, message", [(None, "account is missing"), ("acct_1ExampleStripe", "Stripe account id")])
async def test_a_payment_with_a_wrong_stored_account_fails_and_sends_nothing(sent, account, message):
    from services.merchant_payment_initiation_service import initiate_merchant_payment

    result = await initiate_merchant_payment(
        merchant_id="merch_1",
        amount=Decimal("5"),
        currency="USD",
        metadata={"order_id": "O1"},
        candidates=[{"provider": "adyen", "api_key": KEY, "account_id": account, "environment": "test"}],
    )

    assert (result["success"], result["status"]) == (False, "failed")
    assert message in result["error_message"]
    assert sent == []


async def test_a_payment_with_the_right_account_still_goes_out(sent):
    from services.merchant_payment_initiation_service import initiate_merchant_payment

    result = await initiate_merchant_payment(
        merchant_id="merch_1",
        amount=Decimal("5"),
        currency="USD",
        metadata={"order_id": "O1"},
        candidates=[{"provider": "adyen", "api_key": KEY, "account_id": ACCOUNT, "environment": "test"}],
    )

    assert result["success"] is True
    assert [(c["headers"]["X-API-Key"], c["json"]["merchantAccount"]) for c in sent] == [(KEY, ACCOUNT)]


@pytest.mark.parametrize("account, sends", [(ACCOUNT, True), ("acct_1ExampleStripe", False), (None, False)])
async def test_a_refund_goes_to_the_merchants_account_or_nowhere(sent, account, sends):
    from services.refund_service import RefundService

    class _DB:
        async def fetch_one(self, *args, **kwargs):
            return {"psp_id": "psp_adyen_123", "provider": "adyen", "api_key": KEY, "secret_key": None,
                    "account_id": account, "environment": "test", "provider_config": None, "status": "active"}

    result = await RefundService(database=_DB())._process_psp_refund(
        {"merchant_id": "merch_1", "psp_used": "adyen", "psp_id": "psp_adyen_123", "payment_intent_id": "PSP1",
         "currency": "USD", "total": "1.00", "total_refunded": "0.00"},
        refund_id="ref_1", amount=1.0, reason="test", idempotency_key="k1",
    )

    assert result["success"] is sends, result
    assert [c["json"]["merchantAccount"] for c in sent] == ([ACCOUNT] if sends else [])
    if not sends:
        assert "Adyen merchant account" in result["error"]


@pytest.mark.parametrize(
    "account_id, config, account",
    [(ACCOUNT, None, ACCOUNT), (None, {"merchant_account": ACCOUNT}, ACCOUNT), (None, None, None), ("acct_1Example", None, None)],
)
async def test_the_checkout_status_read_uses_the_stored_account(sent, monkeypatch, account_id, config, account):
    from adapters.multi_psp_orchestrator import MultiPSPOrchestrator, PSPConfig
    from readiness import service

    async def load(self, **kwargs):
        self.psp_configs = [
            PSPConfig(psp_type="adyen", api_key=KEY, priority=1, is_active=True, account_id=account_id,
                      merchant_account=account_id, provider_config=config, environment="test")
        ]

    monkeypatch.setattr(MultiPSPOrchestrator, "load_psp_configs", load)
    if account is None:
        with pytest.raises(ValueError, match="Adyen"):
            await service._resolve_psp_adapter_for_checkout("merch_1", psp_used="adyen")
    else:
        adapter, provider = await service._resolve_psp_adapter_for_checkout("merch_1", psp_used="adyen")
        assert (provider, adapter.merchant_account, adapter.api_key) == ("adyen", account, KEY)


def _setup(monkeypatch, body):
    import routes.merchant_onboarding_routes as module

    app = FastAPI()
    app.include_router(module.router)
    app.dependency_overrides[module.get_current_user] = lambda: {"role": "merchant", "merchant_id": "merch_a"}
    saved = []

    async def merchant(merchant_id):
        return {"merchant_id": merchant_id, "status": "approved", "auto_approved": False, "psp_connected": False}

    async def save(merchant_id, psp_type, psp_key):
        saved.append((psp_type, psp_key))
        return {"merchant_id": merchant_id, "api_key": "pk_live_generated", "psp_type": psp_type}

    async def route(**kwargs):
        return None

    monkeypatch.setattr(module, "get_merchant_onboarding", merchant)
    monkeypatch.setattr(module, "setup_psp_connection", save)
    monkeypatch.setattr(module, "register_merchant_psp_route", route)
    response = TestClient(app).post(
        "/merchant/onboarding/psp/setup", json={"merchant_id": "merch_a", "psp_type": "adyen", "psp_key": KEY, **body}
    )
    return response, saved


@pytest.mark.parametrize("body", [{}, {"merchant_account": None}, {"merchant_account": "  "}])
def test_signup_without_an_adyen_account_is_refused(sent, monkeypatch, body):
    response, saved = _setup(monkeypatch, body)

    assert response.status_code == 400
    assert response.json()["detail"] == "Adyen requires merchant_account"
    assert (sent, saved) == ([], [])


def test_signup_checks_the_key_on_the_merchants_own_account(sent, monkeypatch):
    response, saved = _setup(monkeypatch, {"merchant_account": f" {ACCOUNT} "})

    assert response.status_code == 200, response.text
    assert [(c["headers"]["X-API-Key"], c["json"]) for c in sent] == [(KEY, {"merchantAccount": ACCOUNT})]
    assert saved == [("adyen", KEY)]


def test_only_the_admin_and_config_pages_read_the_services_own_adyen_settings():
    """They say whether ours are set. Anything else that reads them could put them in for a merchant's."""
    allowed = {"config/settings.py", "main.py", "routes/admin_api.py"}
    name = re.compile(r"adyen_(api_key|merchant_account)|ADYEN_(API_KEY|MERCHANT_ACCOUNT)")
    folders = ("adapters", "config", "db", "jobs", "readiness", "routes", "services", "utils", "workers")
    files = [ROOT / "main.py"] + [p for folder in folders for p in (ROOT / folder).rglob("*.py") if "tests" not in p.parts]
    readers = set()
    for path in files:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            text = node.attr if isinstance(node, ast.Attribute) else node.value if isinstance(node, ast.Constant) else None
            if isinstance(text, str) and name.fullmatch(text):
                readers.add(path.relative_to(ROOT).as_posix())
    assert len(files) > 500
    assert readers == allowed
