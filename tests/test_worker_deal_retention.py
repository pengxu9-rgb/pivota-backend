"""The crawler retirement must leave opt-out/expiry cleanup independently operable."""

from unittest.mock import AsyncMock

import pytest

from jobs import worker_deal_retention as job
from services import deal_code_retention, deal_code_verifier


@pytest.fixture
def worker(monkeypatch):
    for key, value in {
        "PIVOTA_ENV": "production",
        "K_SERVICE": "worker",
        "PIVOTA_SERVICE_NAME": "worker",
        "AUDIT_WORKER_ENABLED": "true",
        "WORKER_DEAL_RETENTION_ENABLED": "true",
        "DEAL_VERIFY_JOB_ENABLED": "true",
    }.items():
        monkeypatch.setenv(key, value)
    verify = AsyncMock(side_effect=AssertionError("worker must never verify"))
    monkeypatch.setattr(deal_code_verifier, "run", verify)
    yield
    verify.assert_not_called()


@pytest.mark.parametrize("name,value", [
    ("WORKER_DEAL_RETENTION_ENABLED", None),
    ("WORKER_DEAL_RETENTION_ENABLED", "false"),
    ("WORKER_DEAL_RETENTION_ENABLED", "1"),
    ("WORKER_DEAL_RETENTION_ENABLED", "TRUE"),
    ("PIVOTA_ENV", "staging"),
    ("PIVOTA_ENV", "sandbox"),
    ("PIVOTA_ENV", None),
    ("K_SERVICE", None),
    ("K_SERVICE", "web"),
    ("PIVOTA_SERVICE_NAME", "web"),
    ("AUDIT_WORKER_ENABLED", "false"),
    ("AUDIT_WORKER_ENABLED", None),
])
@pytest.mark.asyncio
async def test_untrusted_or_revoked_worker_fails_before_database(worker, monkeypatch, name, value):
    assert job.enabled()
    if value is None:
        monkeypatch.delenv(name)
    else:
        monkeypatch.setenv(name, value)
    run = AsyncMock()
    monkeypatch.setattr(deal_code_retention, "run", run)
    assert not job.enabled()
    with pytest.raises(RuntimeError, match="no longer enabled"):
        await job.run_worker_deal_retention()
    run.assert_not_awaited()


@pytest.mark.asyncio
async def test_retention_only_reports_completion(worker, monkeypatch, caplog):
    run = AsyncMock(return_value={"deleted_optout": 0, "deleted_refused": 2})
    monkeypatch.setattr(deal_code_retention, "run", run)
    with caplog.at_level("INFO"):
        await job.run_worker_deal_retention()
    run.assert_awaited_once_with()
    assert "worker_deal_retention complete" in caplog.text


@pytest.mark.asyncio
async def test_existing_retention_kill_switch_is_honored(worker, monkeypatch, caplog):
    monkeypatch.setenv("DEAL_CODE_RETENTION_PAUSED", "true")
    with caplog.at_level("INFO"):
        await job.run_worker_deal_retention()
    assert "worker_deal_retention paused" in caplog.text
    assert "worker_deal_retention complete" not in caplog.text


@pytest.mark.parametrize("result", [{}, {"errors": 1, "deleted_optout": 0}])
@pytest.mark.asyncio
async def test_incomplete_result_fails_scheduler_run(worker, monkeypatch, result):
    monkeypatch.setattr(deal_code_retention, "run", AsyncMock(return_value=result))
    with pytest.raises(RuntimeError, match="incomplete"):
        await job.run_worker_deal_retention()
