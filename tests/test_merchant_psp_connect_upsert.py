import ast
import json
import os
import subprocess
import sys
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient


@pytest.fixture(autouse=True)
async def _own_merchant_onboarding_table():
    """This file brings the one real table its route reads, and takes it away again.

    `connect_psp` looks the caller up in `merchant_onboarding` (the rejected-merchant
    gate) through `db.merchant_onboarding.database` BEFORE it reaches any of the
    `module.database` calls the tests below replace, so that one read goes to the
    shared sqlite file for real. Nothing here created the table: the tests passed
    only when an earlier test in the same process had started the full app, whose
    startup runs `metadata.create_all`. Alone, or in a sweep shard where no such
    test came first, five of them died on "no such table: merchant_onboarding".

    The table is built from the model by `tests/model_schema.ensure_model_tables`
    (create it if absent, patch a neighbour's narrower copy up to the model), not
    from DDL written here. No row is inserted: an unknown merchant is the case the
    tests want, since the gate only refuses a suppressed status.

    If this fixture is what created the table it drops it again afterwards, so this
    file does not become the next hidden provider for a file with the same
    unstated need. A table that was already there is left alone.
    """
    from sqlalchemy import create_engine, inspect

    from db.database import sync_url
    from db.merchant_onboarding import merchant_onboarding
    from tests.model_schema import ensure_model_tables

    engine = create_engine(sync_url)
    try:
        already_there = inspect(engine).has_table(merchant_onboarding.name)
        await ensure_model_tables([merchant_onboarding])
        yield
        if not already_there:
            merchant_onboarding.drop(engine, checkfirst=True)
    finally:
        engine.dispose()


def _build_client():
    import routes.merchant_api_extensions as module

    app = FastAPI()
    app.include_router(module.router)

    async def fake_current_user():
        return {
            "role": "merchant",
            "merchant_id": "merch_test_connect",
            "email": "merchant@example.com",
        }

    app.dependency_overrides[module.get_current_user] = fake_current_user
    return TestClient(app), module


def test_connect_psp_reuses_existing_provider_row(monkeypatch) -> None:
    client, module = _build_client()
    executed = []

    async def fake_get_merchant_id_from_user(current_user):
        assert current_user["role"] == "merchant"
        return "merch_test_connect"

    async def fake_fetch_all(query, values=None):
        assert values == {"merchant_id": "merch_test_connect", "provider": "stripe"}
        return [
            {
                "psp_id": "psp_stripe_existing",
                "status": "active",
                "connected_at": None,
                "provider_config": None,
                "account_id": None,
                "environment": "unknown",
                "api_key": "sk_live_existing_key",
            },
            {
                "psp_id": "psp_stripe_old",
                "status": "active",
                "connected_at": None,
                "provider_config": None,
                "account_id": None,
                "environment": "unknown",
                "api_key": "sk_live_old_key",
            },
        ]

    async def fake_execute(query, values=None):
        executed.append((" ".join(query.split()), dict(values or {})))

    @asynccontextmanager
    async def fake_transaction():
        yield

    monkeypatch.setattr(module, "get_merchant_id_from_user", fake_get_merchant_id_from_user)
    monkeypatch.setattr(module.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(module.database, "execute", fake_execute)
    monkeypatch.setattr(module.database, "transaction", lambda: fake_transaction())

    response = client.post(
        "/merchant/integrations/psp/connect",
        json={
            "provider": "stripe",
            "api_key": "sk_live_replacement_key",
            "account_id": "acct_live_123",
            "environment": "live",
            "mode": "payment_intent",
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "success"
    assert payload["data"]["id"] == "psp_stripe_existing"
    assert payload["data"]["reused_existing"] is True
    assert "updated successfully" in payload["message"]

    queries = [item[0] for item in executed]
    assert any("UPDATE merchant_psps SET status = 'inactive'" in query for query in queries)
    assert any("UPDATE merchant_psps SET merchant_id = :merchant_id" in query for query in queries)
    assert not any(query.startswith("INSERT INTO merchant_psps") for query in queries)


def test_connect_psp_forces_stripe_payment_intent_mode(monkeypatch) -> None:
    client, module = _build_client()
    executed = []

    async def fake_get_merchant_id_from_user(current_user):
        return "merch_test_connect"

    async def fake_fetch_all(query, values=None):
        return []

    async def fake_execute(query, values=None):
        executed.append((" ".join(query.split()), dict(values or {})))

    @asynccontextmanager
    async def fake_transaction():
        yield

    monkeypatch.setattr(module, "get_merchant_id_from_user", fake_get_merchant_id_from_user)
    monkeypatch.setattr(module.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(module.database, "execute", fake_execute)
    monkeypatch.setattr(module.database, "transaction", lambda: fake_transaction())

    response = client.post(
        "/merchant/integrations/psp/connect",
        json={
            "provider": "stripe",
            "api_key": "sk_live_replacement_key",
            "public_key": "pk_live_replacement_key",
            "environment": "live",
            "mode": "checkout_session",
        },
    )

    assert response.status_code == 200
    assert executed
    insert_values = next(values for query, values in executed if query.startswith("INSERT INTO merchant_psps"))
    assert insert_values["provider_config"] == '{"mode": "payment_intent", "public_key": "pk_live_replacement_key"}'


def test_connect_antom_stores_inactive_configuration_until_execution_is_enabled(monkeypatch) -> None:
    client, module = _build_client()
    executed = []

    async def fake_get_merchant_id_from_user(_current_user):
        return "merch_test_connect"

    async def fake_fetch_all(_query, _values=None):
        return []

    async def fake_execute(query, values=None):
        executed.append((" ".join(query.split()), dict(values or {})))

    @asynccontextmanager
    async def fake_transaction():
        yield

    monkeypatch.setattr(module, "get_merchant_id_from_user", fake_get_merchant_id_from_user)
    monkeypatch.setattr(module.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(module.database, "execute", fake_execute)
    monkeypatch.setattr(module.database, "transaction", lambda: fake_transaction())

    response = client.post(
        "/merchant/integrations/psp/connect",
        json={
            "provider": "antom",
            "api_key": "antom_api_key_123",
            "merchant_id": "antom_merchant_123",
            "client_id": "antom_client_123",
            "environment": "sandbox",
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["data"]["status"] == "inactive"
    assert "pending signed-contract enablement" in payload["message"]
    insert_values = next(values for query, values in executed if query.startswith("INSERT INTO merchant_psps"))
    assert insert_values["status"] == "inactive"
    assert insert_values["account_id"] == "antom_merchant_123"
    assert json.loads(insert_values["provider_config"]) == {
        "merchant_id": "antom_merchant_123",
        "client_id": "antom_client_123",
        "environment": "test",
    }


def test_connect_psp_preserves_existing_stripe_webhook_fields(monkeypatch) -> None:
    client, module = _build_client()
    executed = []

    async def fake_get_merchant_id_from_user(current_user):
        return "merch_test_connect"

    async def fake_fetch_all(query, values=None):
        return [
            {
                "psp_id": "psp_stripe_existing",
                "status": "active",
                "connected_at": None,
                "provider_config": {
                    "mode": "payment_intent",
                    "public_key": "pk_live_existing",
                    "webhook_endpoint_id": "we_existing",
                    "webhook_endpoint_secret": "whsec_existing",
                    "webhook_url": "https://api.pivota.cc/webhooks/stripe/psp_stripe_existing",
                },
                "account_id": None,
                "environment": "live",
                "api_key": "sk_live_existing_key",
            }
        ]

    async def fake_execute(query, values=None):
        executed.append((" ".join(query.split()), dict(values or {})))

    @asynccontextmanager
    async def fake_transaction():
        yield

    monkeypatch.setattr(module, "get_merchant_id_from_user", fake_get_merchant_id_from_user)
    monkeypatch.setattr(module.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(module.database, "execute", fake_execute)
    monkeypatch.setattr(module.database, "transaction", lambda: fake_transaction())

    response = client.post(
        "/merchant/integrations/psp/connect",
        json={
            "provider": "stripe",
            "api_key": "sk_live_existing_key",
            "environment": "live",
        },
    )

    assert response.status_code == 200
    update_values = next(
        values for query, values in executed if query.startswith("UPDATE merchant_psps SET merchant_id = :merchant_id")
    )
    provider_config = json.loads(update_values["provider_config"])
    assert provider_config["mode"] == "payment_intent"
    assert provider_config["public_key"] == "pk_live_existing"
    assert provider_config["webhook_endpoint_id"] == "we_existing"
    assert provider_config["webhook_endpoint_secret"] == "whsec_existing"


def test_connect_psp_clears_existing_stripe_webhook_fields_when_key_changes(monkeypatch) -> None:
    client, module = _build_client()
    executed = []

    async def fake_get_merchant_id_from_user(current_user):
        return "merch_test_connect"

    async def fake_fetch_all(query, values=None):
        return [
            {
                "psp_id": "psp_stripe_existing",
                "status": "active",
                "connected_at": None,
                "provider_config": {
                    "mode": "payment_intent",
                    "public_key": "pk_test_existing",
                    "webhook_endpoint_id": "we_existing",
                    "webhook_endpoint_secret": "whsec_existing",
                    "webhook_url": "https://api.pivota.cc/webhooks/stripe/psp_stripe_existing",
                },
                "account_id": "acct_old",
                "environment": "test",
                "api_key": "sk_test_existing_key",
            }
        ]

    async def fake_execute(query, values=None):
        executed.append((" ".join(query.split()), dict(values or {})))

    @asynccontextmanager
    async def fake_transaction():
        yield

    monkeypatch.setattr(module, "get_merchant_id_from_user", fake_get_merchant_id_from_user)
    monkeypatch.setattr(module.database, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(module.database, "execute", fake_execute)
    monkeypatch.setattr(module.database, "transaction", lambda: fake_transaction())

    response = client.post(
        "/merchant/integrations/psp/connect",
        json={
            "provider": "stripe",
            "api_key": "sk_live_replacement_key",
            "public_key": "pk_live_replacement_key",
            "account_id": "acct_live_new",
            "environment": "live",
        },
    )

    assert response.status_code == 200
    update_values = next(
        values for query, values in executed if query.startswith("UPDATE merchant_psps SET merchant_id = :merchant_id")
    )
    provider_config = json.loads(update_values["provider_config"])
    assert provider_config["mode"] == "payment_intent"
    assert provider_config["account_id"] == "acct_live_new"
    assert provider_config["public_key"] == "pk_live_replacement_key"
    assert "webhook_endpoint_id" not in provider_config
    assert "webhook_endpoint_secret" not in provider_config


def test_get_order_detail_uses_order_total_refunded_when_record_lacks_get(monkeypatch) -> None:
    client, module = _build_client()

    class RecordWithoutGet:
        def __init__(self, payload):
            self._payload = dict(payload)

        def __iter__(self):
            return iter(self._payload.items())

        def __getitem__(self, key):
            return self._payload[key]

        def __bool__(self):
            return True

    async def fake_get_merchant_id_from_user(current_user):
        return "merch_test_connect"

    async def fake_fetch_one(query, values=None):
        query_norm = " ".join(query.split())
        if "FROM refund_records" in query_norm:
            return {"total_refunded": 0}
        return RecordWithoutGet(
            {
                "order_id": "ORD_REFUND_TRUTH",
                "merchant_id": "merch_test_connect",
                "store_id": "store_1",
                "psp_id": "psp_stripe_1",
                "total": "10.00",
                "currency": "USD",
                "status": "refunded",
                "payment_status": "refunded",
                "payment_method": "card",
                "customer_name": "Refunded Customer",
                "customer_email": "merchant@example.com",
                "shipping_address": {},
                "items": [],
                "subtotal": "9.00",
                "shipping_fee": "1.00",
                "tax": "0.00",
                "total_refunded": "1.00",
                "shopify_order_id": None,
                "created_at": datetime(2026, 3, 24, 0, 0, 0),
                "updated_at": datetime(2026, 3, 24, 0, 5, 0),
            }
        )

    async def fake_ensure_refund_tables_best_effort():
        return None

    monkeypatch.setattr(module, "get_merchant_id_from_user", fake_get_merchant_id_from_user)
    monkeypatch.setattr(module.database, "fetch_one", fake_fetch_one)
    monkeypatch.setattr(module, "_ensure_refund_tables_best_effort", fake_ensure_refund_tables_best_effort)

    response = client.get("/merchant/orders/ORD_REFUND_TRUTH")

    assert response.status_code == 200
    body = response.json()
    assert body["data"]["status"] == "refunded"
    assert body["data"]["payment_status"] == "refunded"
    assert body["data"]["total_refunded"] == 1.0


def test_connect_adyen_without_an_account_is_refused_and_never_gets_ours(monkeypatch) -> None:
    """A merchant who names no Adyen account is told so. The service's own account is not filled in for them, also
    where ADYEN_MERCHANT_ACCOUNT is set, as in production."""
    from config.settings import settings

    client, module = _build_client()

    async def fake_get_merchant_id_from_user(current_user):
        return "merch_test_connect"

    async def no_write(*args, **kwargs):
        raise AssertionError("a refused connection wrote something")

    monkeypatch.setattr(module, "get_merchant_id_from_user", fake_get_merchant_id_from_user)
    monkeypatch.setattr(module.database, "execute", no_write)
    monkeypatch.setattr(settings, "adyen_merchant_account", "ServiceOwnECOM", raising=False)

    response = client.post(
        "/merchant/integrations/psp/connect",
        json={"provider": "adyen", "api_key": "AQE_test_key_value", "client_key": "test_client"},
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "Adyen requires merchant_account"


def _account_when_unset() -> str:
    """What config/settings.py reads in a fresh process without ADYEN_MERCHANT_ACCOUNT."""
    env = {k: v for k, v in os.environ.items() if k.upper() != "ADYEN_MERCHANT_ACCOUNT"}
    code = "from config.settings import settings; print('ACCOUNT=' + repr(settings.adyen_merchant_account))"
    out = subprocess.run([sys.executable, "-c", code], env=env, cwd=Path(__file__).resolve().parents[1],
                         capture_output=True, text=True, timeout=60, check=True).stdout
    line = next(line for line in out.splitlines() if line.startswith("ACCOUNT="))
    return ast.literal_eval(line[len("ACCOUNT="):])


def test_there_is_no_default_adyen_account() -> None:
    assert _account_when_unset() == ""
