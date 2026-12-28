"""Unit and SQLite integration tests for standalone promo-code maintenance decoupling.

Covers:
  - `jobs.external_referral_refresh.deal_maintenance_enabled()` default-unchanged semantics
    (unset, empty, 'true', garbage keep maintenance enabled; only strict 'false' skips it).
  - `jobs.external_referral_refresh.run_daily_external_referral_refresh()` produces byte-identical
    summaries/stdout when default-on, and skips both retention and verifier when set to 'false'.
  - Standalone `jobs.deal_code_maintenance` ordering (retention before verifier), deadline math
    counted from job start, strict `--budget-seconds` validation, error-based exit codes,
    DB connect/disconnect lifecycle, single-line structured logs without secret leakage, and a
    real SQLite retention + opt-out + refusal-hash purge run independent of the refresh job.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from jobs import deal_code_maintenance as maint  # noqa: E402
from jobs import external_referral_refresh as refresh_job  # noqa: E402
from tests.test_deal_code_retention import db  # noqa: F401,E402


@pytest.mark.parametrize(
    "raw,expected,warns",
    [
        (None, True, False),
        ("", True, False),
        ("   ", True, False),
        ("true", True, False),
        (" TRUE ", True, False),
        ("false", False, False),
        (" FALSE ", False, False),
        ("0", True, True),
        ("no", True, True),
        ("off", True, True),
        ("garbage", True, True),
    ],
)
def test_refresh_deal_maintenance_flag_defaults_unchanged(monkeypatch, caplog, raw, expected, warns):
    if raw is None:
        monkeypatch.delenv(refresh_job.DEAL_MAINTENANCE_FLAG, raising=False)
    else:
        monkeypatch.setenv(refresh_job.DEAL_MAINTENANCE_FLAG, raw)
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        assert refresh_job.deal_maintenance_enabled() is expected
    has_warn = any(refresh_job.DEAL_MAINTENANCE_FLAG in rec.getMessage() for rec in caplog.records)
    assert has_warn is warns


@pytest.mark.asyncio
async def test_refresh_job_default_unchanged_runs_retention_then_verifier(monkeypatch):
    monkeypatch.delenv(refresh_job.DEAL_MAINTENANCE_FLAG, raising=False)
    order: list[str] = []
    seen_deadline: dict[str, float] = {}
    clock = [100.0]

    async def fake_batch(**_):
        order.append("batch")
        clock[0] += 50.0
        return {"status": "success", "rows": 2}

    async def fake_retention():
        order.append("retention")
        return {"deleted_unverified": 0}

    async def fake_verifier(**kwargs):
        order.append("verifier")
        seen_deadline["deadline"] = kwargs["deadline"]
        return {}

    monkeypatch.setattr(refresh_job, "run_external_referral_refresh_batch", fake_batch)
    monkeypatch.setattr(refresh_job.deal_code_retention, "run", fake_retention)
    monkeypatch.setattr(refresh_job.deal_code_verifier, "run", fake_verifier)
    monkeypatch.setattr(refresh_job.time, "monotonic", lambda: clock[0])
    monkeypatch.delenv("EXTERNAL_REFERRAL_REFRESH_TASK_TIMEOUT_SECONDS", raising=False)

    summary = await refresh_job.run_daily_external_referral_refresh(limit=2)
    assert order == ["batch", "retention", "verifier"]
    # All-zero retention and empty verifier stay omitted: byte-identical to pre-extraction summary.
    assert summary == {"status": "success", "rows": 2}
    assert seen_deadline["deadline"] == 100.0 + refresh_job.verifier_deadline_seconds()


def test_refresh_job_skips_promo_maintenance_only_when_flag_is_false(monkeypatch, capsys):
    calls: list[str] = []

    async def fake_batch(**_):
        calls.append("batch")
        return {"status": "success", "rows": 1}

    async def fake_retention():
        calls.append("retention")
        return {"deleted_unverified": 3}

    async def fake_verifier(**_):
        calls.append("verifier")
        return {"carts": 1, "applied": 1}

    monkeypatch.setattr(refresh_job, "run_external_referral_refresh_batch", fake_batch)
    monkeypatch.setattr(refresh_job.deal_code_retention, "run", fake_retention)
    monkeypatch.setattr(refresh_job.deal_code_verifier, "run", fake_verifier)
    monkeypatch.setattr(sys, "argv", ["external_referral_refresh", "--limit", "1"])

    async def noop():
        return None

    monkeypatch.setattr(refresh_job.database, "connect", noop)
    monkeypatch.setattr(refresh_job.database, "disconnect", noop)

    # Default (unset): no DEAL_CODE_MAINTENANCE line in stdout; both blocks included.
    monkeypatch.delenv(refresh_job.DEAL_MAINTENANCE_FLAG, raising=False)
    assert refresh_job.main() == refresh_job.EXIT_OK
    out_default = capsys.readouterr().out
    assert calls == ["batch", "retention", "verifier"]
    assert "DEAL_CODE_MAINTENANCE " not in out_default
    assert "DEAL_CODE_VERIFIER " in out_default

    # Cutover ("false"): neither retention nor verifier runs; summary omits both; marker line emitted.
    calls.clear()
    monkeypatch.setenv(refresh_job.DEAL_MAINTENANCE_FLAG, "false")
    assert refresh_job.main() == refresh_job.EXIT_OK
    out_off = capsys.readouterr().out
    assert calls == ["batch"]
    assert "DEAL_CODE_VERIFIER " not in out_off
    assert 'DEAL_CODE_MAINTENANCE {"enabled":false,"skipped":true}' in out_off
    summary_json = json.loads(out_off.split("\nPRICE_REFRESH ", 1)[0])
    assert summary_json == {"status": "success", "rows": 1}


def test_standalone_maintenance_timeout_and_deadline_math(monkeypatch):
    for raw, expected in [
        (None, 600.0),
        ("", 600.0),
        ("garbage", 600.0),
        ("119", 600.0),
        ("120", 120.0),
        ("900", 900.0),
        ("86400", 86400.0),
        ("86401", 600.0),
        ("600.5", 600.0),
    ]:
        assert maint.maintenance_timeout_seconds(raw) == expected

    monkeypatch.setenv("DEAL_CODE_MAINTENANCE_TASK_TIMEOUT_SECONDS", "300")
    assert maint.verifier_deadline_offset_seconds() == 240.0
    assert maint.verifier_deadline_offset_seconds(180.0) == 120.0
    assert maint.verifier_deadline_offset_seconds(30.0) == 0.0


@pytest.mark.asyncio
async def test_standalone_maintenance_runs_retention_before_verifier_with_job_start_deadline(monkeypatch):
    order: list[str] = []
    seen: dict[str, float] = {}
    clock = [2000.0]

    async def fake_retention():
        order.append("retention")
        clock[0] += 45.0
        return {"deleted_optout": 1, "deleted_unverified": 2}

    async def fake_verifier(**kwargs):
        order.append("verifier")
        seen["deadline"] = kwargs["deadline"]
        return {"due": 2, "carts": 1, "applied": 1}

    monkeypatch.setattr(maint.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(maint.deal_code_retention, "run", fake_retention)
    monkeypatch.setattr(maint.deal_code_verifier, "run", fake_verifier)

    summary = await maint.run_deal_code_maintenance(budget_seconds=300.0)
    assert order == ["retention", "verifier"]
    # Deadline counts from job start (2000.0), not after retention finished (2045.0).
    assert seen["deadline"] == 2000.0 + 240.0
    assert summary["status"] == "success"
    assert summary["duration_seconds"] == 45.0
    assert summary["deal_code_retention"] == {"deleted_optout": 1, "deleted_unverified": 2}
    assert summary["deal_code_verifier"] == {"due": 2, "carts": 1, "applied": 1}


@pytest.mark.parametrize(
    "retention,verifier,expected_exit,expected_status",
    [
        ({}, {}, maint.EXIT_OK, "success"),
        ({"paused": 1}, {}, maint.EXIT_OK, "success"),
        ({"deleted_unverified": 1}, {"due": 1, "rejected": 1, "carts": 1}, maint.EXIT_OK, "success"),
        ({"errors": 1}, {}, maint.EXIT_DEGRADED, "degraded"),
        ({}, {"errors": 1}, maint.EXIT_DEGRADED, "degraded"),
        ({}, {"route_errors": 1}, maint.EXIT_DEGRADED, "degraded"),
        ({}, {"refusals_unreadable": 1}, maint.EXIT_DEGRADED, "degraded"),
        ({}, {"optout_unreadable": 1}, maint.EXIT_DEGRADED, "degraded"),
    ],
)
def test_standalone_maintenance_main_lifecycle_and_exit_codes(
    monkeypatch, capsys, retention, verifier, expected_exit, expected_status
):
    events: list[str] = []

    async def fake_connect():
        events.append("connect")

    async def fake_disconnect():
        events.append("disconnect")

    async def fake_retention():
        events.append("retention")
        return retention

    async def fake_verifier(**_):
        events.append("verifier")
        return verifier

    import db.database

    monkeypatch.setattr(db.database.database, "connect", fake_connect)
    monkeypatch.setattr(db.database.database, "disconnect", fake_disconnect)
    monkeypatch.setattr(maint.deal_code_retention, "run", fake_retention)
    monkeypatch.setattr(maint.deal_code_verifier, "run", fake_verifier)

    code = maint.main(["--budget-seconds", "180"])
    assert code == expected_exit
    assert events == ["connect", "retention", "verifier", "disconnect"]
    lines = [line for line in capsys.readouterr().out.splitlines() if line.startswith("DEAL_CODE_")]
    maint_line = [line for line in lines if line.startswith("DEAL_CODE_MAINTENANCE ")][0]
    payload = json.loads(maint_line.split(" ", 1)[1])
    assert payload["status"] == expected_status
    if any(retention.values()):
        assert any(line.startswith("DEAL_CODE_RETENTION ") for line in lines)
    else:
        assert not any(line.startswith("DEAL_CODE_RETENTION ") for line in lines)
    if verifier:
        assert any(line.startswith("DEAL_CODE_VERIFIER ") for line in lines)
    else:
        assert not any(line.startswith("DEAL_CODE_VERIFIER ") for line in lines)


@pytest.mark.parametrize("bad_budget", ["0", "-5", "nan", "inf", "abc"])
def test_standalone_maintenance_rejects_invalid_budget(bad_budget):
    with pytest.raises(SystemExit) as exc:
        maint.main(["--budget-seconds", bad_budget])
    assert exc.value.code == 2


@pytest.mark.asyncio
async def test_standalone_maintenance_executes_retention_and_optout_without_refresh(db, monkeypatch):  # noqa: F811
    from db.deal_lane import (
        deal_code_refusals,
        deal_lane_optout,
        observed_store_offer_key,
        observed_store_offers as o,
    )

    now = datetime.now(timezone.utc)
    # Ensure verifier is off (no external calls).
    monkeypatch.delenv("DEAL_VERIFY_JOB_ENABLED", raising=False)

    async def _insert_offer(name: str, *, seller: str, code: str, age_days: int, live_prefix: bool = False) -> None:
        prefix = "dlc_live_" if live_prefix else "dlc_"
        deal_id = prefix + name
        key = observed_store_offer_key(
            seller_id=seller, market="US", code=code, platform_rule_ref=None, program_id=None
        )
        seen = now - timedelta(days=age_days)
        await db.execute(
            o.insert().values(
                deal_id=deal_id,
                deal_key=key,
                seller_id=seller,
                market="US",
                code=code,
                kind="percent",
                value=10,
                source="merchant_published",
                terms_text="Get 10% off",
                observed_at=seen,
                created_at=seen,
            )
        )

    # 1. Expired unverified code (observed 30 days ago).
    await _insert_offer("expired", seller="old.example", code="EXPIRED10", age_days=30)
    # 2. Live-read code on an opted-out store.
    await _insert_offer("optout", seller="optout.example", code="SECRET20", age_days=0, live_prefix=True)
    await db.execute(
        deal_lane_optout.insert().values(seller_id="optout.example", requested_at=now, recorded_by="test")
    )
    # 3. Fresh code on a non-opted-out store (must survive).
    await _insert_offer("keepme", seller="active.example", code="KEEP15", age_days=1, live_prefix=True)
    # 4. Old refusal hash (must be purged).
    await db.execute(
        deal_code_refusals.insert().values(
            refusal_hash="a" * 64,
            reason="rejected",
            refused_at=now - timedelta(days=40),
        )
    )

    summary = await maint.run_deal_code_maintenance(budget_seconds=180.0)
    assert summary["status"] == "success"
    assert summary["deal_code_retention"]["deleted_unverified"] == 1
    assert summary["deal_code_retention"]["deleted_optout"] == 1
    assert summary["deal_code_retention"]["deleted_refusal_hashes"] == 1
    assert "deal_code_verifier" not in summary

    remaining = [row["deal_id"] for row in await db.fetch_all(o.select())]
    assert remaining == ["dlc_live_keepme"]
    assert await db.fetch_all(deal_code_refusals.select()) == []

    serialized = json.dumps(summary)
    assert "SECRET20" not in serialized
    assert "optout.example" not in serialized
    assert "EXPIRED10" not in serialized


@pytest.mark.asyncio
async def test_standalone_maintenance_enforces_hard_budget_cancels_retention_and_skips_verifier():
    import asyncio
    import time

    events: list[str] = []

    async def slow_retention():
        events.append("retention_started")
        try:
            await asyncio.sleep(0.12)
            events.append("retention_completed")
            return {}
        except asyncio.CancelledError:
            events.append("retention_cancelled")
            raise

    async def verifier_should_not_run(**_):
        events.append("verifier_called")
        return {}

    t0 = time.monotonic()
    summary = await maint.run_deal_code_maintenance(
        budget_seconds=0.02,
        retention_runner=slow_retention,
        verifier_runner=verifier_should_not_run,
    )
    elapsed = time.monotonic() - t0
    assert summary["status"] == "timeout"
    assert summary["timed_out"] is True
    assert summary["budget_seconds"] == 0.02
    assert elapsed < 0.09
    assert events == ["retention_started", "retention_cancelled"]


@pytest.mark.asyncio
async def test_standalone_maintenance_cancels_overdue_verifier_and_preserves_retention_counts():
    import asyncio

    events: list[str] = []

    async def fast_retention():
        events.append("retention_done")
        return {"deleted_unverified": 4}

    async def slow_verifier(**kwargs):
        assert "deadline" in kwargs
        events.append("verifier_started")
        try:
            await asyncio.sleep(0.15)
            return {"carts": 1}
        except asyncio.CancelledError:
            events.append("verifier_cancelled")
            raise

    summary = await maint.run_deal_code_maintenance(
        budget_seconds=0.03,
        retention_runner=fast_retention,
        verifier_runner=slow_verifier,
    )
    assert summary["status"] == "timeout"
    assert summary["timed_out"] is True
    assert summary["deal_code_retention"] == {"deleted_unverified": 4}
    assert "deal_code_verifier" not in summary
    assert events == ["retention_done", "verifier_started", "verifier_cancelled"]


def test_standalone_maintenance_cli_timeout_disconnects_db_and_returns_nonzero(monkeypatch, capsys):
    import asyncio
    import db.database

    events: list[str] = []

    async def fake_connect():
        events.append("connect")

    async def fake_disconnect():
        events.append("disconnect")

    async def slow_retention():
        await asyncio.sleep(0.12)
        return {}

    monkeypatch.setattr(db.database.database, "connect", fake_connect)
    monkeypatch.setattr(db.database.database, "disconnect", fake_disconnect)
    monkeypatch.setattr(maint.deal_code_retention, "run", slow_retention)

    code = maint.main(["--budget-seconds", "0.02"])
    assert code == maint.EXIT_DEGRADED
    assert events == ["connect", "disconnect"]
    out = capsys.readouterr().out
    maint_line = [line for line in out.splitlines() if line.startswith("DEAL_CODE_MAINTENANCE ")][0]
    payload = json.loads(maint_line.split(" ", 1)[1])
    assert payload["status"] == "timeout"
    assert payload["timed_out"] is True


@pytest.mark.asyncio
async def test_standalone_maintenance_classifies_late_blocking_or_cancel_suppressing_verifier_as_timeout():
    import asyncio
    import time

    async def fast_retention():
        return {"deleted_unverified": 2}

    async def sync_delay_verifier(**_kw):
        time.sleep(0.045)
        return {"due": 1, "carts": 0}

    async def cancel_suppressing_verifier(**_kw):
        try:
            await asyncio.sleep(0.1)
        except asyncio.CancelledError:
            await asyncio.sleep(0.01)
        return {"due": 3, "left_job_deadline": 3, "carts": 0}

    for fn, expected_verifier in (
        (sync_delay_verifier, {"due": 1, "carts": 0}),
        (cancel_suppressing_verifier, {"due": 3, "left_job_deadline": 3, "carts": 0}),
    ):
        summary = await maint.run_deal_code_maintenance(
            budget_seconds=0.02,
            retention_runner=fast_retention,
            verifier_runner=fn,
        )
        assert summary["status"] == "timeout", (fn.__name__, summary)
        assert summary["timed_out"] is True
        assert summary["deal_code_retention"] == {"deleted_unverified": 2}
        assert summary["deal_code_verifier"] == expected_verifier


def test_standalone_maintenance_cli_late_verifier_returns_nonzero_and_disconnects_db(monkeypatch, capsys):
    import time
    import db.database

    events: list[str] = []

    async def fake_connect():
        events.append("connect")

    async def fake_disconnect():
        events.append("disconnect")

    async def fast_retention():
        return {"deleted_optout": 1}

    async def sync_delay_verifier(**_kw):
        time.sleep(0.045)
        return {"due": 2, "carts": 0}

    monkeypatch.setattr(db.database.database, "connect", fake_connect)
    monkeypatch.setattr(db.database.database, "disconnect", fake_disconnect)
    monkeypatch.setattr(maint.deal_code_retention, "run", fast_retention)
    monkeypatch.setattr(maint.deal_code_verifier, "run", sync_delay_verifier)

    code = maint.main(["--budget-seconds", "0.02"])
    assert code == maint.EXIT_DEGRADED
    assert events == ["connect", "disconnect"]
    out = capsys.readouterr().out
    maint_line = [line for line in out.splitlines() if line.startswith("DEAL_CODE_MAINTENANCE ")][0]
    payload = json.loads(maint_line.split(" ", 1)[1])
    assert payload["status"] == "timeout"
    assert payload["timed_out"] is True
    assert payload["deal_code_retention"] == {"deleted_optout": 1}
    assert payload["deal_code_verifier"] == {"due": 2, "carts": 0}
