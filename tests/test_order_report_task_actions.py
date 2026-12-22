"""Uploaded order reports: the upload runs the import, and retry and skip (/platform-onboarding/{id}/...).

The employee portal's Orders sidecar called /admin/platform-import/tasks/*, which main.py never mounted. Nothing
drains `orders_report` rows, so the property under test is that upload and retry RUN the import, not that they
label it. Real tables and the real worker: only the signed-in user and the merchant lookup are made up.
"""

from __future__ import annotations

import httpx
import pytest
import routes.platform_onboarding_routes as onboarding_routes
from fastapi import FastAPI

from config.settings import settings
from db.database import database
from db.platform_import_reports import platform_import_reports, save_raw_report
from db.platform_import_tasks import get_import_task, platform_import_tasks, update_import_task_status
from db.platform_orders import list_orders_by_task, platform_orders
from routes.platform_onboarding_routes import router
from services.platform_import_service import schedule_import_task
from tests.model_schema import ensure_model_tables
from utils.auth import get_current_user

MERCHANT = "merch_order_report"
CSV = "order_id,order_item_id,sku,quantity,price,currency\nAMZ-1,I-1,SKU-1,2,9.50,USD\nAMZ-2,I-2,SKU-2,1,4.00,USD\n"
TABLES = (platform_import_tasks, platform_import_reports, platform_orders)


@pytest.fixture(autouse=True)
async def _tables(monkeypatch):
    monkeypatch.setattr(settings, "platform_onboarding_v2_enabled", True)
    if not database.is_connected:
        await database.connect()
    await ensure_model_tables(TABLES)
    for table in TABLES:
        await database.execute(table.delete())
    yield
    for table in TABLES:
        await database.execute(table.delete())


async def _post(task_id, action, *, merchant_id=MERCHANT, user=None):
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: user or {"role": "employee", "sub": "e1"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        return await client.post(f"/platform-onboarding/{merchant_id}/import-tasks/{task_id}/{action}")


async def _report_task(content=CSV) -> int:
    report_id = await save_raw_report(MERCHANT, "amazon", content, "orders.csv", "test")
    return await schedule_import_task(MERCHANT, "orders_report", "amazon_orders", saga_id=str(report_id))


@pytest.mark.parametrize("before", ["pending", "failed", "retry_scheduled"])
async def test_retry_runs_the_import(before):
    task_id = await _report_task()
    await update_import_task_status(task_id, before, error="the last failure")

    response = await _post(task_id, "retry")

    assert response.status_code == 200, response.text
    task = await get_import_task(task_id)
    assert (task["status"], task["attempt"], task["error"]) == ("succeeded", 1, None)
    assert task["counts"]["succeeded"] == 2
    assert {o["order_id"] for o in await list_orders_by_task(task_id)} == {"AMZ-1", "AMZ-2"}


async def test_a_report_that_still_cannot_be_read_does_not_look_done():
    task_id = await _report_task("order_id,sku\nAMZ-1,SKU-1\n")

    assert (await _post(task_id, "retry")).status_code == 200

    task = await get_import_task(task_id)
    assert task["status"] in ("failed", "retry_scheduled")
    assert "missing columns" in task["error"]


@pytest.mark.parametrize("before", ["pending", "failed", "retry_scheduled"])
async def test_skip_cancels_and_a_cancelled_task_stays_cancelled(before):
    task_id = await _report_task()
    await update_import_task_status(task_id, before)

    assert (await _post(task_id, "skip")).status_code == 200
    assert (await _post(task_id, "retry")).status_code == 409

    assert (await get_import_task(task_id))["status"] == "cancelled"
    assert await list_orders_by_task(task_id) == []


@pytest.mark.parametrize("action", ["retry", "skip"])
@pytest.mark.parametrize("state", ["running", "succeeded", "cancelled"])
async def test_a_running_or_finished_task_is_left_alone(action, state):
    task_id = await _report_task()
    await update_import_task_status(task_id, state)

    response = await _post(task_id, action)

    assert response.status_code == 409
    assert response.json()["detail"] == f"Cannot {action} a task that is {state}"
    assert (await get_import_task(task_id))["status"] == state


@pytest.mark.parametrize("action", ["retry", "skip"])
async def test_only_this_merchants_order_reports_are_found(action):
    shopify_sync = await schedule_import_task(MERCHANT, "connector", "shopify")
    report = await _report_task()

    assert (await _post(shopify_sync, action)).status_code == 404
    assert (await _post(report, action, merchant_id="merch_other")).status_code == 404
    assert (await _post(999_999, action)).status_code == 404

    assert (await get_import_task(shopify_sync))["status"] == "pending"
    assert (await get_import_task(report))["status"] == "pending"


@pytest.mark.parametrize("action", ["retry", "skip"])
async def test_who_may_use_it_matches_the_upload(action):
    task_id = await _report_task()
    for user in ({"role": "merchant", "merchant_id": "merch_other"}, {"role": "agent", "agent_id": "a1"}):
        assert (await _post(task_id, action, user=user)).status_code == 403
    assert (await get_import_task(task_id))["status"] == "pending"

    owner = {"role": "merchant", "merchant_id": MERCHANT}
    assert (await _post(task_id, action, user=owner)).status_code == 200


async def _upload(content=CSV, user=None):
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: user or {"role": "employee", "sub": "e1", "email": "e1@example.test"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        return await client.post(
            f"/platform-onboarding/{MERCHANT}/orders/upload",
            data={"platform": "amazon"},
            files={"file": ("orders.csv", content, "text/csv")},
        )


@pytest.fixture
def known_merchant(monkeypatch):
    async def _found(merchant_id):
        return {"merchant_id": merchant_id}

    monkeypatch.setattr(onboarding_routes, "get_merchant_onboarding", _found)


@pytest.mark.parametrize("user", [None, {"role": "merchant", "merchant_id": MERCHANT}])
async def test_an_upload_is_imported_without_another_click(known_merchant, user):
    response = await _upload(user=user)

    assert response.status_code == 200, response.text
    task_id = response.json()["import_task_id"]
    task = await get_import_task(task_id)
    assert (task["status"], task["attempt"], task["counts"]["succeeded"]) == ("succeeded", 1, 2)
    assert {o["order_id"] for o in await list_orders_by_task(task_id)} == {"AMZ-1", "AMZ-2"}


async def test_a_bad_line_does_not_stop_the_rest_of_the_upload(known_merchant):
    response = await _upload(CSV + "AMZ-3,I-3,SKU-3,0,4.00,USD\n")

    task = await get_import_task(response.json()["import_task_id"])
    assert task["status"] == "succeeded"
    assert (task["counts"]["succeeded"], task["counts"]["failed"]) == (2, 1)


async def test_a_refused_upload_creates_and_runs_nothing(known_merchant):
    assert (await _upload("order_id,sku\nAMZ-1,SKU-1\n")).status_code == 400
    assert (await _upload(user={"role": "merchant", "merchant_id": "merch_other"})).status_code == 403

    assert await database.fetch_all(platform_import_tasks.select()) == []
    assert await database.fetch_all(platform_orders.select()) == []
