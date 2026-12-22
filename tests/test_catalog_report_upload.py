"""Uploaded Amazon/Temu catalog reports: the import, and the switch that lets an upload start it.

The import had never run in production, so it is exercised here through the real upload route, tables and worker;
only the signed-in user and the merchant lookup are made up.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import httpx
import pytest
from fastapi import FastAPI

import routes.platform_onboarding_routes as onboarding_routes
from config.settings import settings
from db.database import database
from db.platform_import_reports import platform_import_reports
from db.platform_import_tasks import get_import_task, platform_import_tasks
from db.products import products_cache
from models.standard_product import StandardProduct
from tests.model_schema import ensure_model_tables
from utils.auth import get_current_user

MERCHANT = "merch_catalog_report"
TABLES = (platform_import_tasks, platform_import_reports)
TEMU = "product_id,variant_id,name,price,currency,stock,image_url\n"
AMAZON = "asin,seller_sku,title,price,currency,quantity_available\n"


@pytest.fixture(autouse=True)
async def _setup(monkeypatch):
    async def _found(merchant_id):
        return {"merchant_id": merchant_id}

    monkeypatch.setattr(onboarding_routes, "get_merchant_onboarding", _found)
    monkeypatch.setattr(settings, "platform_onboarding_v2_enabled", True)
    monkeypatch.setattr(settings, "platform_catalog_report_import_enabled", True)
    if not database.is_connected:
        await database.connect()
    await ensure_model_tables((*TABLES, products_cache))

    async def _clean():
        for table in TABLES:
            await database.execute(table.delete())
        await database.execute(products_cache.delete().where(products_cache.c.merchant_id == MERCHANT))

    await _clean()
    yield
    await _clean()


async def _upload(content, report_type="temu", user=None):
    app = FastAPI()
    app.include_router(onboarding_routes.router)
    app.dependency_overrides[get_current_user] = lambda: user or {"role": "merchant", "merchant_id": MERCHANT}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        return await client.post(
            f"/platform-onboarding/{MERCHANT}/reports/upload",
            data={"report_type": report_type},
            files={"file": ("catalog.csv", content, "text/csv")},
        )


async def _products():
    rows = await database.fetch_all(products_cache.select().where(products_cache.c.merchant_id == MERCHANT))
    out = {}
    for row in rows:
        data = row["product_data"]
        out[row["platform_product_id"]] = (StandardProduct(**(json.loads(data) if isinstance(data, str) else data)), row)
    return out


def test_the_switch_is_off_unless_set():
    import os

    if "FEATURE_PLATFORM_CATALOG_REPORT_IMPORT" not in os.environ:
        assert type(settings)().platform_catalog_report_import_enabled is False


async def test_switched_off_the_report_is_kept_and_nothing_is_listed(monkeypatch):
    monkeypatch.setattr(settings, "platform_catalog_report_import_enabled", False)

    response = await _upload(TEMU + "P1,V1,Cup,5.00,USD,3,\n")

    assert response.status_code == 200, response.text
    assert response.json()["message"] == "Report uploaded. It has not been imported yet."
    assert (await get_import_task(response.json()["import_task_id"]))["status"] == "pending"
    assert await _products() == {}


async def test_every_variant_of_a_product_is_kept():
    response = await _upload(
        TEMU
        + "P1,V1,Cup red,5.00,USD,3,https://img.example/red.jpg\n"
        + "P2,V9,Plate,8.00,USD,1,\n"
        + "P1,V2,Cup blue,4.50,USD,2,https://img.example/blue.jpg\n"
        + "P1,V3,Cup green,0,USD,0,\n"
    )

    task = await get_import_task(response.json()["import_task_id"])
    assert task["status"] == "succeeded", task
    assert {k: task["counts"][k] for k in ("total", "succeeded", "failed", "products")} == {
        "total": 4, "succeeded": 4, "failed": 0, "products": 2,
    }
    products = await _products()
    assert set(products) == {"P1", "P2"}
    cup = products["P1"][0]
    assert [(v.id, v.price, v.inventory_quantity) for v in cup.variants] == [("V1", 5.0, 3), ("V2", 4.5, 2), ("V3", 0.0, 0)]
    assert (cup.price, cup.inventory_quantity, cup.sku, cup.in_stock, cup.orderable) == (4.5, 5, "V1", True, True)
    assert cup.images == ["https://img.example/red.jpg", "https://img.example/blue.jpg"]


async def test_a_first_row_without_price_or_stock_does_not_mark_the_product_unavailable():
    await _upload(AMAZON + "A1,S1,Lamp,0,USD,0\nA1,S2,Lamp,20,USD,4\n", "amazon")

    lamp = (await _products())["A1"][0]
    assert (lamp.price, lamp.inventory_quantity, lamp.orderable, lamp.in_stock) == (20.0, 4, True, True)


async def test_bad_rows_are_counted_and_the_rest_is_imported():
    response = await _upload(
        TEMU + "P1,V1,Cup,5.00,USD,3,\nP1,V1,Cup,6.00,USD,1,\nP1,V2,Cup,5.00,EUR,3,\nP2,V1,Plate,abc,USD,3,\n"
    )

    task = await get_import_task(response.json()["import_task_id"])
    assert (task["counts"]["succeeded"], task["counts"]["failed"]) == (2, 2)
    products = await _products()
    assert set(products) == {"P1"}
    # The repeated variant is the later row, once; the euro row is refused, not mixed in.
    assert [(v.id, v.price, v.inventory_quantity) for v in products["P1"][0].variants] == [("V1", 6.0, 1)]


async def test_imported_products_outlive_the_hour_and_a_new_report_replaces_them():
    await _upload(TEMU + "P1,V1,Cup,5.00,USD,3,\nP1,V2,Cup,5.00,USD,3,\n")
    assert (await _products())["P1"][1]["expires_at"] > datetime.now() + timedelta(days=6)

    await _upload(TEMU + "P1,V2,Cup,7.00,USD,1,\n")
    products = await _products()
    assert [(v.id, v.price) for v in products["P1"][0].variants] == [("V2", 7.0)]


async def test_another_merchant_cannot_upload_here():
    response = await _upload(TEMU + "P1,V1,Cup,5.00,USD,3,\n", user={"role": "merchant", "merchant_id": "merch_other"})
    assert response.status_code == 403
    assert await _products() == {}
