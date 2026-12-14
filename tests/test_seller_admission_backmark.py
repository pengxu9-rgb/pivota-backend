"""The back-mark job (services/seller_admission/backmark.py, jobs/seller_exclusion_backmark.py,
jobs/seller_exclusion_expiry_sweep.py) on the test database (SQLite).

SQLite has no trigger and no row function, so the back-mark's SQLite arm computes each row's mark with the code copy
(services/seller_admission/row_keys.py); the Postgres arm, the trigger and the agreement of the two copies are
tests/test_seller_admission_m2_postgres.py. What this file holds:

  * the dry run is the default: counts per table, and nothing written (no mark, no checkpoint);
  * batching: keyset batches of the asked size, a sleep between batches, a checkpoint per batch;
  * a run killed after a batch resumes after its last committed key, and finishes with the same marks;
  * the cap: above BACKMARK_CAP_ROWS nothing is written (held at the count); a batch that would cross it while the
    run goes is rolled back and the run holds there;
  * the clear pass after a lift clears only that record's marks: a row another live record covers is re-marked by
    it, and another withdrawn record's marks wait for its own clear;
  * marking off: the apply is refused, and the job exits 2;
  * the brand re-mark queue is drained and the offers re-marked from their product's brand, never moving a mark
    that names a withdrawn record (its own clear pass does);
  * the expiry sweep: a dry run lists, the apply withdraws (withdrawn_by 'expiry') and clears;
  * the pokes call the row-trust and stored-view entry points for the changed product keys;
  * rows built the way the real writers write them: seeds from the enrichment builder (ingestion
    `_build_seed_inserts`), products and offers from catalog_sync_service.ingest_standard_products (P1's helpers).
"""

from __future__ import annotations

import json
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from db.database import IS_POSTGRES, database  # noqa: E402
from services.seller_admission import backmark  # noqa: E402
from tests import test_seller_admission_exclusions as p1  # noqa: E402

pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="the SQLite arm; Postgres is the _m2_postgres file")

RUN = p1.RUN
DOMAIN = p1.DOMAIN
OTHER_DOMAIN = p1.OTHER_DOMAIN
BRAND = p1.BRAND
OTHER_BRAND = p1.OTHER_BRAND

_CHECKPOINT_DDL = """
CREATE TABLE seller_exclusion_backmark_runs (
    admission_id INTEGER NOT NULL, pass TEXT NOT NULL, table_name TEXT NOT NULL, last_key TEXT NOT NULL DEFAULT '',
    rows_scanned INTEGER NOT NULL DEFAULT 0, rows_changed INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'running', started_at TIMESTAMP, updated_at TIMESTAMP,
    PRIMARY KEY (admission_id, pass, table_name)
)
"""
_QUEUE_DDL = """
CREATE TABLE seller_exclusion_remark_queue (
    product_key TEXT PRIMARY KEY, enqueued_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
)
"""
_MARKED_TABLES = ("external_product_seeds", "catalog_offers", "catalog_products")


@pytest.fixture
async def db(monkeypatch):
    """P1's tables (its own fixture), plus the mark column on the three tables, the checkpoint and the queue."""
    added: List[str] = []
    async with p1.admission_tables(monkeypatch):
        present = {t: await p1._columns(t) for t in _MARKED_TABLES}
        if "seller_ref" not in present["external_product_seeds"]:
            await database.execute("ALTER TABLE external_product_seeds ADD COLUMN seller_ref TEXT")
            added.append("external_product_seeds.seller_ref")
        for table in _MARKED_TABLES:
            if "excluded_by_admission_id" not in present[table]:
                await database.execute(f"ALTER TABLE {table} ADD COLUMN excluded_by_admission_id INTEGER")
                added.append(f"{table}.excluded_by_admission_id")
        await database.execute("DROP TABLE IF EXISTS seller_exclusion_backmark_runs")
        await database.execute("DROP TABLE IF EXISTS seller_exclusion_remark_queue")
        await database.execute(_CHECKPOINT_DDL)
        await database.execute(_QUEUE_DDL)
        await database.execute("UPDATE seller_admission_settings SET marking = 1")
        try:
            yield
        finally:
            await database.execute("DROP TABLE IF EXISTS seller_exclusion_backmark_runs")
            await database.execute("DROP TABLE IF EXISTS seller_exclusion_remark_queue")
            like = {"a": f"%{RUN}%"}
            await database.execute("DELETE FROM external_product_seeds WHERE id LIKE :a", like)
            await database.execute("DELETE FROM catalog_offers WHERE merchant_id LIKE :a", like)
            await database.execute("DELETE FROM catalog_products WHERE merchant_id LIKE :a", like)
            for item in reversed(added):
                table, column = item.split(".")
                await database.execute(f"ALTER TABLE {table} DROP COLUMN {column}")


async def _record(domain: str = DOMAIN, brand: str = "brand alpha", *, merchants: str = "{}",
                  withdrawn: bool = False, expires_at: Any = None) -> int:
    values = {"d": domain, "b": brand, "m": merchants, "e": expires_at}
    rid = int(await database.fetch_val(
        "INSERT INTO seller_admissions (selling_domain, brand_key, market, tier, origin, covered_merchant_ids, expires_at) "
        "VALUES (:d, :b, '*', 'excluded', 'person', :m, :e) RETURNING id", values))
    if withdrawn:
        await _withdraw(rid)
    return rid


async def _withdraw(rid: int) -> None:
    await database.execute(
        "UPDATE seller_admissions SET withdrawn_at = CURRENT_TIMESTAMP, withdrawn_by = 'reviewer-a@example.com', "
        "withdraw_reason = 'lifted' WHERE id = :id", {"id": rid})


async def _marks(table: str) -> Dict[str, Any]:
    key = {"external_product_seeds": "id", "catalog_offers": "offer_id", "catalog_products": "product_key"}[table]
    column = "id" if table == "external_product_seeds" else "merchant_id"
    rows = await database.fetch_all(
        f"SELECT {key} AS k, excluded_by_admission_id AS m FROM {table} WHERE {column} LIKE :a ORDER BY {key}",
        {"a": f"%{RUN}%"})
    return {r["k"]: r["m"] for r in rows}


async def _nothing_marked() -> bool:
    for table in _MARKED_TABLES:
        if any(v is not None for v in (await _marks(table)).values()):
            return False
    return True


async def _marked_by(rid: int) -> Dict[str, int]:
    out = {}
    for table in _MARKED_TABLES:
        out[table] = sum(1 for v in (await _marks(table)).values() if v == rid)
    return out


async def _checkpoints(rid: int) -> List[Dict[str, Any]]:
    rows = await database.fetch_all(
        "SELECT pass, table_name, last_key, rows_scanned, rows_changed, status FROM seller_exclusion_backmark_runs "
        "WHERE admission_id = :id ORDER BY table_name", {"id": rid})
    return [dict(r) for r in rows]


class _Pokes:
    def __init__(self) -> None:
        self.calls: List[List[str]] = []

    async def __call__(self, product_keys):
        self.calls.append(sorted(product_keys))
        return {"product_keys": len(product_keys)}


class _Sleeps:
    def __init__(self, kill_after: int = 0) -> None:
        self.calls: List[float] = []
        self.kill_after = kill_after

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)
        if self.kill_after and len(self.calls) >= self.kill_after:
            raise KeyboardInterrupt("simulated kill")


async def _plant(monkeypatch) -> None:
    await p1.plant_seeds(DOMAIN, BRAND, 3)
    await p1.plant_seeds(DOMAIN, BRAND, 1, status="disabled")
    await p1.plant_seeds(DOMAIN, OTHER_BRAND, 2)
    await p1.plant_seeds(OTHER_DOMAIN, BRAND, 2)
    await p1.plant_catalog(monkeypatch, DOMAIN, BRAND, 2)
    await p1.plant_catalog(monkeypatch, OTHER_DOMAIN, BRAND, 1)


async def _run(rid: int, **kw) -> Dict[str, Any]:
    kw.setdefault("poke", _Pokes())
    kw.setdefault("sleep", _Sleeps())
    return await backmark.run_backmark(rid, **kw)


# ── the dry run ────────────────────────────────────────────────────────────────────────────────────────────────


async def test_the_dry_run_counts_per_table_and_writes_nothing(db, monkeypatch):
    await _plant(monkeypatch)
    rid = await _record()
    summary = await _run(rid)
    assert summary["status"] == "dry_run" and summary["pass"] == "mark" and summary["apply"] is False
    counts = summary["counts"]
    # every status is marked: the disabled seed is covered too
    assert counts["external_product_seeds"]["covered"] == 4
    assert counts["catalog_offers"]["covered"] == 2 and counts["catalog_products"]["covered"] == 2
    assert summary["rows_to_set"] == 8 and summary["rows_covered"] == 8
    assert await _nothing_marked()
    assert await _checkpoints(rid) == []


async def test_the_job_is_a_dry_run_by_default(db, monkeypatch, capsys):
    from jobs import seller_exclusion_backmark as job

    await _plant(monkeypatch)
    rid = await _record()
    assert await job.run(["--admission-id", str(rid)], db=database) == job.EXIT_OK
    done = capsys.readouterr().out.strip().splitlines()[-1]
    assert done.startswith("SELLER_EXCLUSION_BACKMARK_DONE ")
    payload = json.loads(done.split(" ", 1)[1])
    assert payload["status"] == "dry_run" and payload["counts"]["external_product_seeds"]["to_set"] == 4
    assert all(v is None for v in (await _marks("external_product_seeds")).values())


# ── the mark pass ──────────────────────────────────────────────────────────────────────────────────────────────


async def test_apply_marks_the_records_rows_in_batches_with_a_sleep_between(db, monkeypatch):
    await _plant(monkeypatch)
    rid = await _record()
    pokes, sleeps = _Pokes(), _Sleeps()
    summary = await _run(rid, apply=True, batch=2, poke=pokes, sleep=sleeps, refresh_serving=True)
    assert summary["status"] == "done" and summary["rows_changed"] == 8
    seeds = await _marks("external_product_seeds")
    marked = {k for k, v in seeds.items() if v == rid}
    assert len(marked) == 4 and all(v is None for k, v in seeds.items() if k not in marked)
    assert set((await _marks("catalog_offers")).values()) == {rid, None}
    assert sorted(v for v in (await _marks("catalog_products")).values() if v == rid) == [rid, rid]
    assert sleeps.calls and set(sleeps.calls) == {backmark.BATCH_SLEEP_SECONDS}
    assert {c["status"] for c in await _checkpoints(rid)} == {"done"}
    poked = sorted({k for call in pokes.calls for k in call})
    assert poked and all(RUN in k for k in poked)
    again = await _run(rid, apply=True, batch=2)
    assert again["rows_changed"] == 0 and all(t.get("already_done") for t in again["tables"].values())


async def test_refused_when_marking_is_off_and_the_job_exits_2(db, monkeypatch, capsys):
    from jobs import seller_exclusion_backmark as job

    await _plant(monkeypatch)
    rid = await _record()
    await database.execute("UPDATE seller_admission_settings SET marking = 0")
    with pytest.raises(backmark.BackmarkRefused) as caught:
        await _run(rid, apply=True)
    assert caught.value.code == "marking_off"
    assert await job.run(["--admission-id", str(rid), "--apply"], db=database) == job.EXIT_REFUSED
    assert '"refused": "marking_off"' in capsys.readouterr().out
    assert all(v is None for v in (await _marks("external_product_seeds")).values())


async def test_an_unknown_record_and_a_record_that_is_no_exclusion_are_refused(db):
    with pytest.raises(backmark.BackmarkRefused) as caught:
        await _run(987654321, apply=True)
    assert caught.value.code == "record_not_found"
    rid = int(await database.fetch_val(
        "INSERT INTO seller_admissions (selling_domain, brand_key, market, tier, origin) "
        "VALUES (:d, 'brand alpha', 'US', 'verified_retailer', 'person') RETURNING id", {"d": DOMAIN}))
    with pytest.raises(backmark.BackmarkRefused) as caught:
        await _run(rid, apply=True)
    assert caught.value.code == "not_an_exclusion"


async def test_a_killed_run_resumes_after_its_last_committed_batch(db, monkeypatch):
    await _plant(monkeypatch)
    rid = await _record()
    first_sleeps = _Sleeps(kill_after=1)
    with pytest.raises(KeyboardInterrupt):
        await _run(rid, apply=True, batch=2, sleep=first_sleeps)
    [cp] = [c for c in await _checkpoints(rid) if c["table_name"] == "external_product_seeds"]
    assert cp["status"] == "running" and cp["last_key"] and cp["rows_scanned"] == 2
    scanned_before = cp["rows_scanned"]
    summary = await _run(rid, apply=True, batch=2)
    seeds = summary["tables"]["external_product_seeds"]
    assert seeds["resumed_after"] == cp["last_key"], "the rerun starts after the checkpoint"
    [done] = [c for c in await _checkpoints(rid) if c["table_name"] == "external_product_seeds"]
    assert done["status"] == "done" and done["rows_scanned"] == scanned_before + seeds["scanned"]
    assert seeds["scanned"] == done["rows_scanned"] - 2, "the first batch is not scanned again"
    marked = [v for v in (await _marks("external_product_seeds")).values() if v == rid]
    assert len(marked) == 4


async def test_restart_walks_the_table_again(db, monkeypatch):
    await _plant(monkeypatch)
    rid = await _record()
    await _run(rid, apply=True, batch=50)
    summary = await _run(rid, apply=True, batch=50, restart=True)
    assert summary["tables"]["external_product_seeds"]["scanned"] >= 8
    assert not summary["tables"]["external_product_seeds"].get("already_done")


# ── the cap ────────────────────────────────────────────────────────────────────────────────────────────────────


async def test_over_the_cap_nothing_is_written_and_the_run_holds(db, monkeypatch, capsys):
    from jobs import seller_exclusion_backmark as job

    await _plant(monkeypatch)
    rid = await _record()
    monkeypatch.setattr(backmark, "BACKMARK_CAP_ROWS", 7)  # 8 rows covered
    summary = await _run(rid, apply=True, batch=2)
    assert summary["status"] == "held_over_cap" and summary["held_at"] == "count"
    assert await _nothing_marked()
    assert await _checkpoints(rid) == []
    assert await job.run(["--admission-id", str(rid), "--apply"], db=database) == job.EXIT_HELD
    assert '"status": "held_over_cap"' in capsys.readouterr().out


async def test_a_batch_that_would_cross_the_cap_is_rolled_back_and_the_run_holds(db, monkeypatch):
    await _plant(monkeypatch)
    rid = await _record()
    real_count = backmark.count_backmark

    async def stale_count(*a, **k):  # rows arrived after the count: it saw only the seeds
        counts = await real_count(*a, **k)
        for table in ("catalog_offers", "catalog_products"):
            counts[table] = backmark._zero()
        return counts

    monkeypatch.setattr(backmark, "count_backmark", stale_count)
    monkeypatch.setattr(backmark, "BACKMARK_CAP_ROWS", 5)
    summary = await _run(rid, apply=True, batch=2)
    assert summary["status"] == "held_over_cap" and summary["held_at"] == "catalog_offers"
    total = sum((await _marked_by(rid)).values())
    assert total <= 5, "never above the cap"
    assert total == 4, "the seeds were marked; the offer batch that crossed was rolled back"
    statuses = {c["table_name"]: c["status"] for c in await _checkpoints(rid)}
    assert statuses == {"external_product_seeds": "done", "catalog_offers": "held_over_cap"}


async def test_exactly_the_cap_goes_on(db, monkeypatch):
    await _plant(monkeypatch)
    rid = await _record()
    monkeypatch.setattr(backmark, "BACKMARK_CAP_ROWS", 8)  # 8 rows covered: not over the cap
    summary = await _run(rid, apply=True, batch=2)
    assert summary["status"] == "done" and summary["rows_set"] == 8


async def test_the_running_cap_counts_the_rows_already_marked(db, monkeypatch):
    """The count saw only the seeds (the rest arrived after it), four of them already marked: the run must count
    those four valid marks with the rows it sets, and hold before the products push it past the cap."""
    await _plant(monkeypatch)
    rid = await _record()
    await _run(rid, apply=True, batch=50)  # mark everything once
    for table in ("catalog_offers", "catalog_products"):
        await database.execute(f"UPDATE {table} SET excluded_by_admission_id = NULL WHERE merchant_id LIKE :a",
                               {"a": f"%{RUN}%"})
    real_count = backmark.count_backmark

    async def stale_count(*a, **k):
        counts = await real_count(*a, **k)
        for table in ("catalog_offers", "catalog_products"):
            counts[table] = backmark._zero()
        return counts

    monkeypatch.setattr(backmark, "count_backmark", stale_count)
    monkeypatch.setattr(backmark, "BACKMARK_CAP_ROWS", 7)  # 4 valid seed marks + 2 offers + 2 products = 8
    summary = await _run(rid, apply=True, batch=2, restart=True)
    assert summary["status"] == "held_over_cap" and summary["held_at"] == "catalog_products", summary


async def test_the_mark_pass_clears_stale_marks_and_they_never_count_against_the_cap(db, monkeypatch):
    """A row whose domain moved while marking was off keeps a mark it no longer has: the record's mark pass clears
    it, and the cap counts only the record's valid marks (stale ones are not)."""
    await _plant(monkeypatch)
    rid = await _record()
    await _run(rid, apply=True, batch=50)  # 8 rows marked
    marked_seeds = [k for k, v in (await _marks("external_product_seeds")).items() if v == rid]
    moved = marked_seeds[:2]
    for key in moved:  # re-pointed while marking was off: no trigger kept the mark
        await database.execute("UPDATE external_product_seeds SET domain = :d, canonical_url = NULL, "
                               "destination_url = :u WHERE id = :k",
                               {"d": OTHER_DOMAIN, "u": f"https://{OTHER_DOMAIN}/p", "k": key})
    # Two more seeds covered: 8 rows covered over the three tables (4 seeds, 2 offers, 2 products), 6 of them
    # already carrying a valid mark; 2 seeds carry a stale one. Cap 8: valid 6 + 2 set = 8 goes on.
    await p1.plant_seeds(DOMAIN, BRAND, 2)
    monkeypatch.setattr(backmark, "BACKMARK_CAP_ROWS", 8)
    dry = await _run(rid)
    assert dry["counts"]["external_product_seeds"] == {**dry["counts"]["external_product_seeds"],
                                                       "to_set": 2, "to_clear": 2}
    summary = await _run(rid, apply=True, batch=2, restart=True)
    assert summary["status"] == "done", summary
    seeds = await _marks("external_product_seeds")
    assert all(seeds[k] is None for k in moved), "the stale marks are cleared"
    assert sum(1 for v in seeds.values() if v == rid) == 4
    assert summary["tables"]["external_product_seeds"]["cleared"] == 2
    assert summary["tables"]["external_product_seeds"]["set"] == 2


async def test_serving_is_not_refreshed_by_default_and_the_dry_run_says_what_it_would_touch(db, monkeypatch):
    await _plant(monkeypatch)
    rid = await _record()
    for i, pk in enumerate(sorted(await _marks("catalog_products"))):
        await database.execute("UPDATE catalog_products SET content_key = :ck WHERE product_key = :pk",
                               {"ck": f"ck_{RUN}_{i}", "pk": pk})
    dry = await _run(rid)
    # seeds attach to their own product keys (4 of them) plus the 2 catalog products the offers name
    assert dry["poke_product_keys"] == 6 and dry["poke_content_keys"] == 2
    pokes = _Pokes()
    summary = await _run(rid, apply=True, poke=pokes)
    assert summary["status"] == "done" and summary["rows_changed"] == 8
    assert pokes.calls == [], "no serving refresh unless asked for"
    assert summary["refresh_serving"] is False


# ── the clear pass ─────────────────────────────────────────────────────────────────────────────────────────────


async def test_the_lift_clears_only_that_records_marks(db, monkeypatch):
    await _plant(monkeypatch)
    every_brand = await _record(brand="*")  # lower id: marks every row of the store
    await _run(every_brand, apply=True)
    seeds_before = await _marks("external_product_seeds")
    assert sorted(set(seeds_before.values()), key=str) == sorted({every_brand, None}, key=str)
    # A second record for one brand of the same store, and a third, withdrawn one whose clear has not run.
    one_brand = await _record(brand="brand alpha")
    pending = await _record(domain=OTHER_DOMAIN, brand="*")
    await _run(pending, apply=True)
    await _withdraw(pending)
    other_marks = await _marks("external_product_seeds")
    assert pending in other_marks.values()

    await _withdraw(every_brand)
    summary = await _run(every_brand, apply=True)
    assert summary["pass"] == "clear"
    seeds = await _marks("external_product_seeds")
    # Rows of brand alpha are now the other live record's; rows of the other brand are clear.
    assert sorted(v for v in seeds.values() if v == one_brand) == [one_brand] * 4
    assert every_brand not in seeds.values()
    # The other withdrawn record's marks are untouched: its own clear is its own run.
    assert sum(1 for v in seeds.values() if v == pending) == sum(1 for v in other_marks.values() if v == pending)


# ── the brand re-mark queue ────────────────────────────────────────────────────────────────────────────────────


async def test_the_remark_queue_re_marks_offers_from_their_products_brand(db, monkeypatch):
    await p1.plant_catalog(monkeypatch, DOMAIN, BRAND, 1)
    rid = await _record(brand="brand alpha")
    await _run(rid, apply=True)
    [(offer_id, mark)] = (await _marks("catalog_offers")).items()
    assert mark == rid
    [(product_key, _)] = (await _marks("catalog_products")).items()
    await database.execute("UPDATE catalog_products SET brand = :b WHERE product_key = :pk",
                           {"b": OTHER_BRAND, "pk": product_key})
    await database.execute("INSERT INTO seller_exclusion_remark_queue (product_key) VALUES (:pk)", {"pk": product_key})
    out = await backmark.drain_remark_queue(apply=True, poke=_Pokes())
    assert out == {"queued": 1, "drained": 1, "offers_changed": 1, "skipped_busy": 0, "left_in_queue": 0}
    assert (await _marks("catalog_offers"))[offer_id] is None
    assert await database.fetch_val("SELECT count(*) FROM seller_exclusion_remark_queue") == 0
    dry = await backmark.drain_remark_queue(apply=False)
    assert dry == {"queued": 0, "drained": 0, "offers_changed": 0, "skipped_busy": 0, "left_in_queue": 0}


async def test_the_drain_never_moves_a_mark_that_names_a_withdrawn_record(db, monkeypatch):
    """Only a withdrawn record's own clear pass clears its marks: the queue drain leaves them."""
    await p1.plant_catalog(monkeypatch, DOMAIN, BRAND, 1)
    rid = await _record(brand="*")
    await _run(rid, apply=True)
    [(offer_id, mark)] = (await _marks("catalog_offers")).items()
    assert mark == rid
    await _withdraw(rid)
    [(product_key, _)] = (await _marks("catalog_products")).items()
    await database.execute("INSERT INTO seller_exclusion_remark_queue (product_key) VALUES (:pk)", {"pk": product_key})
    out = await backmark.drain_remark_queue(apply=True, poke=_Pokes())
    assert out == {"queued": 1, "drained": 1, "offers_changed": 0, "skipped_busy": 0, "left_in_queue": 0}
    assert (await _marks("catalog_offers"))[offer_id] == rid, "left for the record's own clear pass"
    await _run(rid, apply=True)
    assert (await _marks("catalog_offers"))[offer_id] is None


# ── the expiry sweep ───────────────────────────────────────────────────────────────────────────────────────────


async def test_the_expiry_sweep_withdraws_past_expiry_and_clears(db, monkeypatch, capsys):
    from jobs import seller_exclusion_expiry_sweep as job

    await _plant(monkeypatch)
    now = datetime.now(timezone.utc)
    past = backmark._db_time(now - timedelta(days=1))
    future = backmark._db_time(now + timedelta(days=30))
    expired = await _record(brand="*", expires_at=past)
    current = await _record(domain=OTHER_DOMAIN, brand="*", expires_at=future)
    await _run(expired, apply=True)
    await _run(current, apply=True)

    assert await job.run([], db=database) == 0
    listed = json.loads(capsys.readouterr().out.strip().splitlines()[-1].split(" ", 1)[1])
    assert [e["record_id"] for e in listed["expired"]] == [expired] and listed["withdrawn"] == []
    assert (await database.fetch_one("SELECT withdrawn_at FROM seller_admissions WHERE id = :i", {"i": expired}))[0] \
        is None

    out = await backmark.expiry_sweep(apply=True, poke=_Pokes(), sleep=_Sleeps())
    assert out["withdrawn"] == [expired]
    row = dict(await database.fetch_one("SELECT * FROM seller_admissions WHERE id = :i", {"i": expired}))
    assert row["withdrawn_by"] == "expiry" and row["withdrawn_at"] is not None
    assert row["withdraw_reason"].startswith("expired at ")
    assert out["backmarks"][expired]["pass"] == "clear" and out["backmarks"][expired]["status"] == "done"
    marks = await _marks("external_product_seeds")
    assert expired not in marks.values() and current in marks.values()


async def test_the_expiry_sweep_with_marking_off_withdraws_and_reports_the_clear_pending(db, monkeypatch):
    now = datetime.now(timezone.utc)
    expired = await _record(brand="*", expires_at=backmark._db_time(now - timedelta(hours=1)))
    await database.execute("UPDATE seller_admission_settings SET marking = 0")
    out = await backmark.expiry_sweep(apply=True)
    assert out["withdrawn"] == [expired]
    assert out["backmarks"][expired]["status"] == "pending" and out["backmarks"][expired]["refused"] == "marking_off"
    assert out["backmarks"][expired]["backmark_apply_command"].endswith(f"--admission-id {expired} --apply")


async def test_the_expiry_sweep_retries_a_clear_left_pending_and_the_job_exits_2_until_it_is_done(db, monkeypatch,
                                                                                                    capsys):
    from jobs import seller_exclusion_expiry_sweep as job

    await _plant(monkeypatch)
    now = datetime.now(timezone.utc)
    expired = await _record(brand="*", expires_at=backmark._db_time(now - timedelta(hours=1)))
    await _run(expired, apply=True)
    await database.execute("UPDATE seller_admission_settings SET marking = 0")
    assert await job.run(["--apply"], db=database) == job.EXIT_INCOMPLETE
    first = json.loads(capsys.readouterr().out.strip().splitlines()[-1].split(" ", 1)[1])
    assert first["status"] == "incomplete" and first["withdrawn"] == [expired]
    assert any(v == expired for v in (await _marks("external_product_seeds")).values()), "marks remain"
    await database.execute("UPDATE seller_admission_settings SET marking = 1")
    dry = await backmark.expiry_sweep(apply=False)
    assert dry["uncleared"] == [expired] and dry["expired"] == []
    assert await job.run(["--apply"], db=database, sleep=_Sleeps()) == job.EXIT_OK
    second = json.loads(capsys.readouterr().out.strip().splitlines()[-1].split(" ", 1)[1])
    assert second["status"] == "done" and second["withdrawn"] == [] and str(expired) in second["backmarks"]
    assert sum((await _marked_by(expired)).values()) == 0


# ── the pokes ──────────────────────────────────────────────────────────────────────────────────────────────────


async def test_the_pokes_call_row_trust_and_the_stored_view_for_the_changed_products(db, monkeypatch):
    import services.agent_pdp_view_assembler as view
    import services.catalog_row_trust_upserter as trust

    await p1.plant_catalog(monkeypatch, DOMAIN, BRAND, 2)
    keys = sorted((await _marks("catalog_products")))
    for i, pk in enumerate(keys):
        await database.execute("UPDATE catalog_products SET content_key = :ck WHERE product_key = :pk",
                               {"ck": f"ck_{RUN}_{i}", "pk": pk})
    calls: Dict[str, List[Any]] = {"trust": [], "view": []}

    async def fake_trust(*, db, product_keys, **_k):
        calls["trust"].append(sorted(product_keys))
        return len(product_keys)

    async def fake_view(content_key, *, refresh_source, db=None, **_k):
        calls["view"].append((content_key, refresh_source))
        return True

    monkeypatch.setattr(trust, "upsert_catalog_row_trust_many", fake_trust)
    monkeypatch.setattr(view, "refresh_agent_pdp_view_for_content_key", fake_view)
    rid = await _record()
    summary = await backmark.run_backmark(rid, apply=True, sleep=_Sleeps(), refresh_serving=True)
    assert summary["status"] == "done"
    assert keys in calls["trust"]
    assert set(calls["view"]) == {(f"ck_{RUN}_{i}", "seller_exclusion_backmark") for i in range(2)}


# ── the code copy, over the real writers' rows ─────────────────────────────────────────────────────────────────


async def test_real_writer_rows_are_keyed_like_the_dry_run_counts(db, monkeypatch):
    """The dry run (exclusions.count_touched) and the back-mark reduce a row the same way: the record's marked
    rows are exactly the dry run's `marked_rows`."""
    from services.seller_admission import exclusions

    await _plant(monkeypatch)
    touched = await exclusions.count_touched(exclusions.ExclusionKey(DOMAIN, "brand alpha"), datetime.now(timezone.utc))
    rid = await _record()
    await _run(rid, apply=True)
    marked = await _marked_by(rid)
    assert marked == touched["marked_rows"]
