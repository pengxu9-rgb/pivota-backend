"""ADR-032 M11 item 2, the two follow-ups on the folding writers.

1. Warn only: a production process that runs ingest_standard_products or apply_ingest_plan with that
   writer's intake identity door flag OFF logs one `content_key_fold_door_off` line per call (writer,
   door, flag; nothing from the rows). The write is unchanged. Not production, or the flag on: silent.
2. scripts/backfill_content_key.py --apply refuses on production (it folds the barcode whatever the
   flags say). Dry runs, and --apply anywhere else, run as before.
"""
from __future__ import annotations

import json
import logging
from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import AsyncMock

import pytest

from scripts import backfill_content_key as backfill
from services import catalog_sync_service as css
from services import intake_identity as identity
from services.catalog_enrichment_agent import apply as writer
from tests.services.test_apply_keeps_grouped_content_key import later_stages  # noqa: F401 (autouse)
from tests.services.test_partial_apply_skip_reasons import CatalogDB, two_product_plan

SYNC_FLAG = "ENABLE_INTAKE_IDENTITY_SYNC"
ENRICH_FLAG = "ENABLE_INTAKE_IDENTITY_ENRICHMENT"


@pytest.fixture(autouse=True)
def fresh_rate_limit():
    identity._fold_warn_state.clear()
    yield
    identity._fold_warn_state.clear()


def _lines(caplog) -> List[Dict[str, Any]]:
    out = []
    for r in caplog.records:
        name, _, payload = r.getMessage().partition(" ")
        if name == identity.CONTENT_KEY_FOLD_DOOR_OFF_EVENT:
            assert r.levelno == logging.WARNING
            out.append(json.loads(payload))
    return out


# ---------------------------------------------------------------------------
# The warning
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("door,flag", [(identity.DOOR_CATALOG_SYNC, SYNC_FLAG),
                                       (identity.DOOR_CATALOG_ENRICHMENT, ENRICH_FLAG)])
def test_production_with_the_door_off_warns_once_with_names_only(monkeypatch, caplog, door, flag):
    monkeypatch.setenv("PIVOTA_ENV", "production")
    monkeypatch.delenv(flag, raising=False)
    caplog.set_level(logging.WARNING, logger=identity.logger.name)
    assert identity.warn_if_door_off_in_production(door, writer="w") is True
    assert _lines(caplog) == [{"event": identity.CONTENT_KEY_FOLD_DOOR_OFF_EVENT, "writer": "w", "door": door,
                               "flag": flag, "calls_held_back": 0,
                               "interval_seconds": identity.CONTENT_KEY_FOLD_WARN_INTERVAL_SECONDS}]


def test_the_warning_is_rate_limited_per_writer_and_door_and_counts_what_it_held(monkeypatch, caplog):
    monkeypatch.setenv("PIVOTA_ENV", "production")
    monkeypatch.delenv(SYNC_FLAG, raising=False)
    monkeypatch.delenv(ENRICH_FLAG, raising=False)
    caplog.set_level(logging.WARNING, logger=identity.logger.name)
    clock = [1000.0]
    warn = lambda door, w: identity.warn_if_door_off_in_production(door, writer=w, now=lambda: clock[0])  # noqa: E731
    interval = identity.CONTENT_KEY_FOLD_WARN_INTERVAL_SECONDS
    assert warn(identity.DOOR_CATALOG_SYNC, "sync") is True
    assert [warn(identity.DOOR_CATALOG_SYNC, "sync") for _ in range(3)] == [False, False, False]
    # the same writer at another door, and another writer at the same door, each have their own budget
    assert warn(identity.DOOR_CATALOG_ENRICHMENT, "sync") is True
    assert warn(identity.DOOR_CATALOG_SYNC, "other") is True
    clock[0] += interval - 0.001
    assert warn(identity.DOOR_CATALOG_SYNC, "sync") is False
    clock[0] += 0.001
    assert warn(identity.DOOR_CATALOG_SYNC, "sync") is True
    # the count starts again after each line
    clock[0] += interval
    assert warn(identity.DOOR_CATALOG_SYNC, "sync") is True
    got = [(ln["writer"], ln["door"], ln["calls_held_back"]) for ln in _lines(caplog)]
    assert got == [("sync", identity.DOOR_CATALOG_SYNC, 0), ("sync", identity.DOOR_CATALOG_ENRICHMENT, 0),
                   ("other", identity.DOOR_CATALOG_SYNC, 0), ("sync", identity.DOOR_CATALOG_SYNC, 4),
                   ("sync", identity.DOOR_CATALOG_SYNC, 0)]


@pytest.mark.parametrize("env,flag_value", [("production", "1"), ("staging", None), ("development", None)])
def test_the_door_on_or_not_production_is_silent(monkeypatch, caplog, env, flag_value):
    monkeypatch.setenv("PIVOTA_ENV", env)
    if flag_value is None:
        monkeypatch.delenv(SYNC_FLAG, raising=False)
    else:
        monkeypatch.setenv(SYNC_FLAG, flag_value)
    caplog.set_level(logging.WARNING, logger=identity.logger.name)
    assert identity.warn_if_door_off_in_production(identity.DOOR_CATALOG_SYNC, writer="w") is False
    assert _lines(caplog) == []


def test_an_unreadable_environment_never_costs_the_write(monkeypatch, caplog):
    import config.platform as platform

    monkeypatch.delenv(SYNC_FLAG, raising=False)
    monkeypatch.setattr(platform, "is_production", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert identity.warn_if_door_off_in_production(identity.DOOR_CATALOG_SYNC, writer="w") is False
    assert _lines(caplog) == []


# ---------------------------------------------------------------------------
# The two writers call it
# ---------------------------------------------------------------------------


class _Tx:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class _SyncDB:
    def transaction(self):
        return _Tx()

    async def execute(self, *a, **kw):
        return None

    async def execute_many(self, *a, **kw):
        return None

    async def fetch_one(self, *a, **kw):
        return None

    async def fetch_all(self, *a, **kw):
        return []


@pytest.mark.asyncio
async def test_the_sync_warns_once_per_call_and_still_writes(monkeypatch, caplog):
    monkeypatch.setenv("PIVOTA_ENV", "production")
    monkeypatch.delenv(SYNC_FLAG, raising=False)
    monkeypatch.setenv(ENRICH_FLAG, "1")  # the other door's flag on: the sync reads its own
    monkeypatch.setenv("DISABLE_AUDIT_BRAND_FRAGMENTATION_GUARD", "1")
    from db.database import database as real_db

    db, upserts = _SyncDB(), []

    async def upsert(table, pk_name, values, **kw):
        if getattr(table, "name", None) == "catalog_products":
            upserts.append(values)

    monkeypatch.setattr(css, "database", db)
    monkeypatch.setattr(css, "_upsert_by_pk", upsert)
    monkeypatch.setattr(css, "upsert_catalog_merchant", AsyncMock())
    for name in ("execute", "execute_many", "fetch_one", "fetch_all"):
        monkeypatch.setattr(real_db, name, getattr(db, name))
    monkeypatch.setattr(real_db, "transaction", lambda *a, **kw: _Tx())
    caplog.set_level(logging.WARNING, logger=identity.logger.name)
    payloads = [{"id": f"p{i}", "merchant_id": "merch_sync", "platform": "shopify", "title": f"Example {i}",
                 "vendor": "Example Brand", "price": 10.0, "currency": "USD", "barcode": "0012345678905"}
                for i in range(2)]
    stats = await css.ingest_standard_products(
        merchant_id="merch_sync", platform="shopify", product_payloads=payloads,
        source_system="universal_product_sync", source_ref="test", source_domain="brand.example")
    assert stats["products_ingested"] == 2 and len(upserts) == 2
    assert [(ln["writer"], ln["door"], ln["flag"]) for ln in _lines(caplog)] == [
        ("ingest_standard_products", identity.DOOR_CATALOG_SYNC, SYNC_FLAG)]
    from services.catalog_identity import make_content_key

    # the write is unchanged: with the door off the sync still folds, as on main
    assert upserts[0]["content_key"] == make_content_key("Example Brand", "Example 0", "0012345678905")


@pytest.mark.asyncio
@pytest.mark.parametrize("batch", [False, True])
async def test_the_enrichment_apply_warns_once_and_writes_the_plan(monkeypatch, caplog, batch):
    monkeypatch.setenv("PIVOTA_ENV", "production")
    monkeypatch.delenv(ENRICH_FLAG, raising=False)
    monkeypatch.setenv(SYNC_FLAG, "1")  # the other door's flag on: the apply reads its own
    monkeypatch.delenv(identity.ENGINE_MOVE_GUARD_ENV, raising=False)
    caplog.set_level(logging.WARNING, logger=identity.logger.name)
    counts = await writer.apply_ingest_plan(two_product_plan(), batch_label="t", db=CatalogDB(), batch=batch)
    assert counts["pdps"] == 2
    assert [(ln["writer"], ln["door"], ln["flag"]) for ln in _lines(caplog)] == [
        ("apply_ingest_plan", identity.DOOR_CATALOG_ENRICHMENT, ENRICH_FLAG)]


@pytest.mark.asyncio
async def test_a_plan_with_no_products_does_not_warn(monkeypatch, caplog):
    monkeypatch.setenv("PIVOTA_ENV", "production")
    monkeypatch.delenv(ENRICH_FLAG, raising=False)
    caplog.set_level(logging.WARNING, logger=identity.logger.name)
    plan = two_product_plan()
    plan["pdps"] = []
    await writer.apply_ingest_plan(plan, batch_label="t", db=CatalogDB())
    assert _lines(caplog) == []


# ---------------------------------------------------------------------------
# The backfill
# ---------------------------------------------------------------------------


def _install_backfill(monkeypatch):
    calls: Dict[str, int] = {"fetch": 0, "execute": 0}
    rows = [{"product_key": "pk1", "brand": "Example Brand", "title": "Example Serum", "gtin": None,
             "content_key": None}]

    async def fetch_all(sql, params):
        calls["fetch"] += 1
        return rows

    async def execute(sql, params):
        calls["execute"] += 1
        return 1

    monkeypatch.setattr(backfill.database, "fetch_all", fetch_all)
    monkeypatch.setattr(backfill.database, "execute", execute)
    monkeypatch.setattr(backfill.database, "is_connected", True, raising=False)
    return calls


@pytest.mark.asyncio
async def test_backfill_apply_refuses_on_production_before_any_read(monkeypatch):
    monkeypatch.setenv("PIVOTA_ENV", "production")
    calls = _install_backfill(monkeypatch)
    with pytest.raises(backfill.RefusedOnProduction):
        await backfill._drive(SimpleNamespace(apply=True, limit=200, offset=0))
    assert calls == {"fetch": 0, "execute": 0}


@pytest.mark.asyncio
@pytest.mark.parametrize("env,apply,writes", [("production", False, 0), ("staging", True, 1),
                                              ("development", True, 1)])
async def test_backfill_dry_runs_and_other_environments_run_as_before(monkeypatch, env, apply, writes):
    monkeypatch.setenv("PIVOTA_ENV", env)
    calls = _install_backfill(monkeypatch)
    out = await backfill._drive(SimpleNamespace(apply=apply, limit=200, offset=0))
    assert calls == {"fetch": 1, "execute": writes}
    assert out["outcome_counts"]["key_computed"] == 1


def test_backfill_main_exits_2_with_the_reason(monkeypatch, capsys):
    monkeypatch.setenv("PIVOTA_ENV", "production")
    _install_backfill(monkeypatch)
    monkeypatch.setattr("sys.argv", ["backfill_content_key.py", "--apply"])
    assert backfill.main() == 2
    err = capsys.readouterr().err
    assert "retired on production" in err and "Dry runs still work" in err
