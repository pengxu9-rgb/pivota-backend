"""SQLite collector of tests/purchase_request_fingerprint_cases.py, plus the fingerprint's own rules and the
scheduled job's wiring of the spend (dialect-free, so pinned once, here)."""
import asyncio
import hashlib
import logging
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))
from test_agent_commerce_reap_routes import _db, _env, _no_network, client  # noqa: E402,F401
from purchase_request_fingerprint_cases import *  # noqa: E402,F401,F403
from purchase_request_fingerprint_cases import (  # noqa: E402
    WINDOW_MINUTES, _age_key, _all_stored, _created, _seed_all)
from db.database import IS_POSTGRES, database  # noqa: E402
import db.reap_agentic_ledger as reap_ledger  # noqa: E402
import jobs.a2a_rail_contact_purge as purge_job  # noqa: E402
import services.purchase_request_fingerprint as fp  # noqa: E402

pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="SQLite arm; Postgres runs the cases from the _postgres file")

CANONICAL = '{"email":"ada@example.test","shipping_address":{"city":"Springfield"}}'
KEY_A = "k" * fp.MIN_KEY_CHARS
KEY_B = "j" * fp.MIN_KEY_CHARS


def test_the_keyed_value_is_versioned_fits_the_column_and_depends_on_the_key(monkeypatch):
    monkeypatch.setenv(fp.KEY_ENV, KEY_A)
    a = fp.fingerprint(CANONICAL)
    assert fp.KEYED_RE.fullmatch(a) and len(a) == 64 and a.keyed == str(a)
    assert a == fp.fingerprint(CANONICAL), "deterministic"
    assert a.legacy_sha256 == hashlib.sha256(CANONICAL.encode()).hexdigest()
    assert a.legacy_sha256[3:] not in a and a[3:] not in a.legacy_sha256
    monkeypatch.setenv(fp.KEY_ENV, KEY_B)
    assert fp.fingerprint(CANONICAL) != a
    assert fp.fingerprint(CANONICAL.replace("ada", "grace")) != fp.fingerprint(CANONICAL)


@pytest.mark.parametrize("value", [None, "", " " * 40, "s" * (fp.MIN_KEY_CHARS - 1)])
def test_no_usable_key_means_no_keyed_value(monkeypatch, value):
    if value is None:
        monkeypatch.delenv(fp.KEY_ENV, raising=False)
    else:
        monkeypatch.setenv(fp.KEY_ENV, value)
    made = fp.fingerprint(CANONICAL)
    assert made.keyed is None and str(made) == "" and not fp.key_configured()
    with pytest.raises(fp.FingerprintKeyUnavailable):
        fp.require_keyed(made)
    # The pre-change form is still comparable; a keyed row is not judgeable.
    assert fp.matches(made.legacy_sha256, made) is True
    with pytest.raises(fp.FingerprintKeyUnavailable):
        fp.matches("h2:" + "a" * 61, made)


def test_matches_compares_each_stored_form_with_its_own(monkeypatch):
    monkeypatch.setenv(fp.KEY_ENV, KEY_A)
    made = fp.fingerprint(CANONICAL)
    other = fp.fingerprint(CANONICAL + " ")
    assert fp.matches(str(made), made) and not fp.matches(str(other), made)
    assert fp.matches(made.legacy_sha256, made) and not fp.matches(other.legacy_sha256, made)
    for stored in (fp.SPENT, "", None, "h2:" + made[3:].upper(), made.legacy_sha256.upper(), "x" * 64):
        assert fp.matches(stored, made) is False, stored
    # The unsalted digest is never accepted as a keyed value, nor written.
    assert not fp.matches(made.legacy_sha256, str(made)) and not fp.is_writable(made.legacy_sha256)
    assert fp.require_keyed(made) == str(made) and type(fp.require_keyed(made)) is str


def test_a_missing_key_is_reported_by_name_never_by_value(monkeypatch, caplog):
    monkeypatch.setattr(fp, "_reported_missing", False)
    monkeypatch.setenv(fp.KEY_ENV, "short-secret-value")
    with caplog.at_level(logging.ERROR, logger=fp.__name__):
        fp.fingerprint(CANONICAL)
        fp.fingerprint(CANONICAL)
    lines = [r.getMessage() for r in caplog.records if r.name == fp.__name__]
    assert len(lines) == 1 and fp.KEY_ENV in lines[0] and "short-secret-value" not in lines[0]


@pytest.mark.parametrize("value", [None, "short-secret-value"])
def test_the_boot_reports_a_missing_or_short_key_by_name_only(monkeypatch, caplog, value):
    """One readiness line at startup, even when an earlier call already reported it; never the value."""
    monkeypatch.setattr(fp, "_reported_missing", True)
    if value is None:
        monkeypatch.delenv(fp.KEY_ENV, raising=False)
    else:
        monkeypatch.setenv(fp.KEY_ENV, value)
    with caplog.at_level(logging.INFO, logger=fp.__name__):
        assert fp.report_key_at_boot() is False
    lines = [r for r in caplog.records if r.name == fp.__name__]
    assert len(lines) == 1 and lines[0].levelno == logging.ERROR
    assert fp.KEY_ENV in lines[0].getMessage() and "short-secret-value" not in lines[0].getMessage()


def test_the_boot_says_nothing_about_a_usable_key(monkeypatch, caplog):
    monkeypatch.setenv(fp.KEY_ENV, KEY_A)
    with caplog.at_level(logging.DEBUG, logger=fp.__name__):
        assert fp.report_key_at_boot() is True
    assert not [r for r in caplog.records if r.name == fp.__name__]


def test_the_app_boot_calls_the_key_report():
    """main.app_lifespan names the report (the lifespan itself needs a database to run)."""
    import inspect
    import main

    assert "report_key_at_boot()" in inspect.getsource(main.app_lifespan)


# ── the job's wiring (the per-row rules are in the cases module) ────────────────────────────────


async def test_the_scheduled_job_spends_only_with_its_dial_on(client, monkeypatch):
    await _seed_all()
    made = await _created(client, "job-spent")
    await reap_ledger.transition(made["purchase_id"], from_states=("resolving",), to_state="failed", last_error_code="test_failed")
    await _age_key("job-spent", WINDOW_MINUTES + 2)
    before = await _all_stored()

    monkeypatch.delenv(purge_job.SPEND_ENABLED_ENV, raising=False)
    off = await purge_job.run_a2a_rail_contact_purge()
    assert off["request_hashes"] == "off" and await _all_stored() == before

    monkeypatch.setenv(purge_job.SPEND_ENABLED_ENV, "1")
    on = await purge_job.run_a2a_rail_contact_purge()
    assert on["request_hashes_spent"] == 1 and "request_hashes" not in on
    assert (await _all_stored())["job-spent"] == fp.SPENT


async def test_a_failed_spend_never_withholds_the_contact_purge_heartbeat(client, monkeypatch):
    import db.a2a_rail_ledger as a2a_ledger

    async def broken(**_kw):
        raise RuntimeError("database unavailable")

    monkeypatch.setenv(purge_job.SPEND_ENABLED_ENV, "1")
    monkeypatch.setattr(purge_job.key_retention, "spend_stale_request_hashes", broken)
    result = await purge_job.run_a2a_rail_contact_purge()
    assert result["request_hashes"] == "failed" and "heartbeat" not in result
    assert await a2a_ledger.contact_purge_is_alive() is True


async def _no_heartbeat():
    import db.a2a_rail_ledger as a2a_ledger

    await database.execute("DELETE FROM a2a_rail_contact_purge_heartbeat")
    assert await a2a_ledger.contact_purge_is_alive() is False


async def test_a_stalled_spend_cancelled_by_the_scheduler_deadline_leaves_the_heartbeat_stamped(client, monkeypatch):
    """The scheduler runs the job under asyncio.wait_for (services/audit_scheduler, 120 s for this job): a spend
    that stalls past it is CANCELLED, and a CancelledError is no Exception. The stamp is taken before it."""
    import db.a2a_rail_ledger as a2a_ledger

    await _no_heartbeat()
    entered = asyncio.Event()

    async def stalled(**_kw):
        entered.set()
        await asyncio.sleep(3600)

    monkeypatch.setenv(purge_job.SPEND_ENABLED_ENV, "1")
    monkeypatch.setattr(purge_job, "SPEND_BUDGET_SECONDS", 3600)  # the scheduler's deadline comes first
    monkeypatch.setattr(purge_job.key_retention, "spend_stale_request_hashes", stalled)
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(purge_job.run_a2a_rail_contact_purge(), timeout=0.5)
    assert entered.is_set(), "the spend was reached and was what stalled"
    assert await a2a_ledger.contact_purge_is_alive() is True


async def test_a_stalled_spend_ends_at_its_own_budget_and_the_run_still_prints_its_summary(client, monkeypatch):
    import json

    import db.a2a_rail_ledger as a2a_ledger
    from pivota_log_capture import capture_pivota_stdout, pivota_lines, root_as_in_prod

    await _no_heartbeat()

    async def stalled(**_kw):
        await asyncio.sleep(3600)

    monkeypatch.setenv(purge_job.SPEND_ENABLED_ENV, "1")
    monkeypatch.setattr(purge_job, "SPEND_BUDGET_SECONDS", 0.2)
    monkeypatch.setattr(purge_job.key_retention, "spend_stale_request_hashes", stalled)
    with root_as_in_prod(), capture_pivota_stdout() as out:
        result = await asyncio.wait_for(purge_job.run_a2a_rail_contact_purge(), timeout=30)
    assert result["request_hashes"] == "timeout" and "heartbeat" not in result
    assert await a2a_ledger.contact_purge_is_alive() is True
    lines = [line for line in pivota_lines(out) if purge_job.SUMMARY_PREFIX in line]
    assert len(lines) == 1 and lines[0].endswith(
        purge_job.SUMMARY_PREFIX + json.dumps(result, sort_keys=True, separators=(",", ":"))), pivota_lines(out)


@pytest.mark.parametrize("batches, calls, more", [
    ((purge_job.BATCH, 3), 2, False),                 # a short batch ends the loop at once
    ((0,), 1, False),                                 # nothing eligible: one statement
    ((purge_job.BATCH,) * purge_job.MAX_BATCHES, purge_job.MAX_BATCHES, True),  # the cap, and the flag
])
async def test_the_spend_loop_stops_at_the_first_short_batch(client, monkeypatch, batches, calls, more):
    seen = []

    async def counted(**kw):
        seen.append(kw)
        return batches[len(seen) - 1]

    monkeypatch.setenv(purge_job.SPEND_ENABLED_ENV, "1")
    monkeypatch.setattr(purge_job.key_retention, "spend_stale_request_hashes", counted)
    got = await purge_job._spend_request_hashes()
    assert len(seen) == calls
    assert got["request_hashes_spent"] == sum(batches[:calls])
    assert got.get("request_hashes_more", False) is more
    assert all(kw == {"max_age_seconds": purge_job.PURGE_AGE_SECONDS, "limit": purge_job.BATCH} for kw in seen)
