"""Unit tests for decoupling store health recovery from the 72h crawl scorecard.

Covers:
  - `services.index_pipeline_state_service.extractor_regression_gate_disabled()` strict parsing
    (default OFF; only literal 'true' disables the gate).
  - Default-off behavior of `jobs.nightly_index_health_job.run_nightly_index_health()` stays
    byte-identical (scores domains, blocks regressed stores, runs `_REGRESSION_BLOCKER_UPDATE`,
    omits `extractor_regression_gate_disabled` from summary).
  - Enabled (`EXTRACTOR_REGRESSION_GATE_DISABLED=true`): skips the 72h crawl scorecard, skips
    `domain_extractor_baselines` reads and `_REGRESSION_BLOCKER_UPDATE`, releases stores previously
    stuck in `extractor_regression` (while still enforcing unrelated blockers like `no_price`),
    and keeps `_fetch_regression_domains()` returning empty so `recompute_serving_eligibility` and
    serving-contract audits do not re-block recovered domains.
"""

from __future__ import annotations

import logging
import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import jobs.nightly_index_health_job as health_job  # noqa: E402
from services import index_pipeline_state_service as ips  # noqa: E402
from tests.test_nightly_index_health_job import _FakeNightlyDb, _full_row, _noop_indexnow  # noqa: E402


@pytest.mark.parametrize(
    "raw,expected",
    [
        (None, False),
        ("", False),
        ("   ", False),
        ("false", False),
        ("FALSE", False),
        ("1", False),
        ("yes", False),
        ("on", False),
        ("garbage", False),
        ("true", True),
        (" TRUE ", True),
    ],
)
def test_extractor_regression_gate_disabled_parses_strict_true_only(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv(ips.EXTRACTOR_REGRESSION_GATE_DISABLED_ENV, raising=False)
    else:
        monkeypatch.setenv(ips.EXTRACTOR_REGRESSION_GATE_DISABLED_ENV, raw)
    assert ips.extractor_regression_gate_disabled() is expected


@pytest.mark.asyncio
async def test_nightly_health_default_off_is_unchanged(monkeypatch):
    import db.database

    monkeypatch.delenv(ips.EXTRACTOR_REGRESSION_GATE_DISABLED_ENV, raising=False)
    fake = _FakeNightlyDb(
        alert_states={"stuck-store.example": "regression"},
        batch_rows=[
            _full_row(content_key="ck_stuck", canonical_url="https://stuck-store.example/p/1"),
        ],
    )
    scorecard_calls = 0

    async def fake_scorecards():
        nonlocal scorecard_calls
        scorecard_calls += 1
        return {"domains_scored": 1, "domains_regressed": 1, "domains_recovered": 0, "errors": []}

    monkeypatch.setattr(db.database, "database", fake)
    monkeypatch.setattr(health_job, "_compute_domain_extractor_scorecards", fake_scorecards)
    monkeypatch.setattr(health_job, "_submit_indexnow_transitions", _noop_indexnow)

    summary = await health_job.run_nightly_index_health()

    assert scorecard_calls == 1
    assert "extractor_regression_gate_disabled" not in summary
    assert summary["domain_baselines_updated"] == 1
    assert summary["regression_domains"] == 1
    assert fake.upserts[0]["blocker_code"] == "extractor_regression"
    assert fake.upserts[0]["serving_eligible"] is False
    assert health_job._REGRESSION_BLOCKER_UPDATE in fake.executed


@pytest.mark.asyncio
async def test_nightly_health_gate_disabled_releases_trapped_stores_without_scoring(monkeypatch, caplog):
    import db.database

    monkeypatch.setenv(ips.EXTRACTOR_REGRESSION_GATE_DISABLED_ENV, "true")

    class _NoBaselineReadDb(_FakeNightlyDb):
        async def fetch_all(self, query, values=None):
            if "domain_extractor_baselines" in query:
                raise AssertionError("must not read domain_extractor_baselines when gate is disabled")
            return await super().fetch_all(query, values)

        async def fetch_one(self, query, values=None):
            if "domain_extractor_baselines" in query:
                raise AssertionError("must not query domain_extractor_baselines count when gate is disabled")
            return await super().fetch_one(query, values)

    fake = _NoBaselineReadDb(
        alert_states={"stuck-store.example": "regression"},
        batch_rows=[
            _full_row(content_key="ck_stuck", canonical_url="https://stuck-store.example/p/1"),
            _full_row(
                content_key="ck_no_price",
                canonical_url="https://stuck-store.example/p/2",
                has_price=False,
            ),
        ],
    )
    scorecard_calls = 0

    async def fake_scorecards():
        nonlocal scorecard_calls
        scorecard_calls += 1
        raise AssertionError("must not compute 72h crawl scorecards when gate is disabled")

    monkeypatch.setattr(db.database, "database", fake)
    monkeypatch.setattr(health_job, "_compute_domain_extractor_scorecards", fake_scorecards)
    monkeypatch.setattr(health_job, "_submit_indexnow_transitions", _noop_indexnow)

    with caplog.at_level(logging.WARNING):
        summary = await health_job.run_nightly_index_health()

    assert scorecard_calls == 0
    assert summary["extractor_regression_gate_disabled"] is True
    assert summary["domain_baselines_updated"] == 0
    assert summary["regression_domains"] == 0
    assert health_job._REGRESSION_BLOCKER_UPDATE not in fake.executed
    assert any(ips.EXTRACTOR_REGRESSION_GATE_DISABLED_ENV in r.getMessage() for r in caplog.records)

    by_key = {row["content_key"]: row for row in fake.upserts}
    assert by_key["ck_stuck"]["blocker_code"] == "none"
    assert by_key["ck_stuck"]["serving_eligible"] is True
    # Unrelated blockers still apply as normal.
    assert by_key["ck_no_price"]["blocker_code"] == "no_price"
    assert by_key["ck_no_price"]["serving_eligible"] is False


@pytest.mark.asyncio
async def test_fetch_regression_domains_and_contract_audit_honor_disabled_flag(monkeypatch):
    class _RegressionDb:
        def __init__(self):
            self.queries: list[str] = []

        async def fetch_all(self, query, values=None):
            self.queries.append(query)
            return [{"domain": "stuck-store.example"}]

    fake_db = _RegressionDb()
    monkeypatch.setattr(ips, "database", fake_db)

    # Default off: reads domain_extractor_baselines as today.
    monkeypatch.delenv(ips.EXTRACTOR_REGRESSION_GATE_DISABLED_ENV, raising=False)
    assert await ips._fetch_regression_domains(db=fake_db) == {"stuck-store.example"}
    assert len(fake_db.queries) == 1

    # Disabled: returns empty set without querying domain_extractor_baselines.
    fake_db.queries.clear()
    monkeypatch.setenv(ips.EXTRACTOR_REGRESSION_GATE_DISABLED_ENV, "true")
    assert await ips._fetch_regression_domains(db=fake_db) == set()
    assert fake_db.queries == []

    # Contract audit page does not flag a previously regressed domain when disabled.
    monkeypatch.setattr(
        ips,
        "_fetch_serving_eligible_index_rows",
        lambda **_: _async_value([{"content_key": "ck_stuck", "pivota_signature_id": "sig_1"}]),
    )
    monkeypatch.setattr(
        ips,
        "_fetch_eligibility_inputs_for_content_keys",
        lambda _: _async_value(
            {"ck_stuck": [_full_row(content_key="ck_stuck", canonical_url="https://stuck-store.example/p/1")]}
        ),
    )
    page_disabled = await ips.audit_serving_contract_violation_page()
    assert page_disabled["violations"] == []
    assert fake_db.queries == []

    # Re-enabling default off restores the violation check immediately (baselines untouched).
    monkeypatch.delenv(ips.EXTRACTOR_REGRESSION_GATE_DISABLED_ENV, raising=False)
    page_enabled = await ips.audit_serving_contract_violation_page()
    assert len(page_enabled["violations"]) == 1
    assert page_enabled["violations"][0]["expected_blocker_code"] == "extractor_regression"
    assert len(fake_db.queries) == 1


async def _async_value(value):
    return value
