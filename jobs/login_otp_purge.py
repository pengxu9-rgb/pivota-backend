"""Scheduler job: delete email login codes past their use, with their email and IP address.

A login code is dead ten minutes after it is issued, but its guesses count against the email for 70 minutes
(db/accounts.py, LOGIN_OTP_GUESS_WINDOW_SECONDS): a row deleted sooner would give them back. A row is deleted once
it EXPIRED more than `RETENTION_SECONDS` (70 minutes) ago, which is 80 after it was issued: ten to spare. Cron at
four fixed minutes of every hour (services/audit_scheduler.py), so a healthy worker keeps a code's row at most
10 + 70 + 15 minutes plus one run after the code was issued.

The clock is the expiry, never the use. verify_login reads the NEWEST row for an email, so a used
row stays at least as long as any older code of that email could live. With every
code living the same ten minutes, 70 minutes past expiry nothing older is alive.

ONLY TAGGED ROWS (utils/login_otp.TAG_LIKE). Other rows are left alone: they are handled once by
scripts/clear_stored_login_otps.py, on its own go, so deploying this job deletes nothing stored before it. Rows
written after a rollback need that script again.

Bounded: at most `BATCH` rows per statement and `MAX_BATCHES` statements per run; a backlog finishes over
several runs. Logs counts only. Postgres skips rows another run has locked.

ON BY DEFAULT. LOGIN_OTP_PURGE_DISABLED ("1", "true", "on", "yes", read per run) is the off switch.

    POST /admin/scheduler/jobs/login_otp_purge/run-now    # one forced run, same path
"""

from __future__ import annotations

import json
import os
from typing import Any, Dict

from db.accounts import delete_expired_login_otps
from utils.logger import logger as pivota_logger

SUMMARY_PREFIX = "login_otp_purge: "
DISABLED_ENV = "LOGIN_OTP_PURGE_DISABLED"
_TRUTHY = frozenset({"1", "true", "on", "yes"})

RETENTION_SECONDS = 4200
BATCH = 500
MAX_BATCHES = 20


def is_enabled() -> bool:
    """True unless the off switch is set: the default is ON."""
    return (os.getenv(DISABLED_ENV) or "").strip().lower() not in _TRUTHY


async def run_login_otp_purge() -> Dict[str, Any]:
    if not is_enabled():
        return {"skipped": "disabled"}
    deleted = batches = n = 0
    while batches < MAX_BATCHES:
        batches += 1
        n = await delete_expired_login_otps(expired_seconds_ago=RETENTION_SECONDS, limit=BATCH)
        deleted += n
        if n < BATCH:
            break
    result: Dict[str, Any] = {"deleted": deleted, "batches": batches}
    if n >= BATCH:
        result["more"] = True
    pivota_logger.info("%s%s", SUMMARY_PREFIX, json.dumps(result, sort_keys=True, separators=(",", ":")))
    return result
