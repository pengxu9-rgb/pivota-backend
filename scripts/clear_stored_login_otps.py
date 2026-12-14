#!/usr/bin/env python3
"""One-off: delete the login-code rows stored before codes were stored as tags (utils/login_otp.py).

The purge job (jobs/login_otp_purge.py) deletes tagged rows only, so what was stored before it goes here, once, on its
own go.

WHICH ROWS. Every row whose otp_code is not a tag and whose code expired more than 70 minutes ago. Nothing else
references the table, and a row past its expiry opens nothing. Deleting cannot be undone.

DRY RUN BY DEFAULT: counts only, in a READ ONLY transaction on Postgres. It prints no code, email or IP.
Run the dry run AFTER the deploy that writes tags: from then on no untagged row is added, so its
`eligible` count is the exact number to pass to --expect-rows.

    scripts/ops/run_oneoff_job.sh -m scripts.clear_stored_login_otps --expect-env production                          # counts
    scripts/ops/run_oneoff_job.sh -m scripts.clear_stored_login_otps --expect-env production --apply --expect-rows N  # deletes

--expect-env is required and must be the environment the process runs in, or it stops before it connects. The first
line printed names that environment and the database. No option may be abbreviated.

--apply refuses (exit 2, nothing deleted) when
  - --expect-rows is missing or is not the `eligible` count of this moment;
  - an untagged row has no expiry at all: look at it first;
  - an untagged row is not yet 70 minutes past its expiry: an older revision still serves, or did so in the last
    80 minutes. Find out why, wait, and take a new dry run.
It deletes in batches of at most --batch rows, each its own transaction with a 3 s lock timeout, and never
more than N in all. Exit 1 when it stopped short or untagged rows remain; run the dry run again. The exit
code is the verdict. A database backup taken earlier still holds the rows until it ages out.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from typing import Any, Dict

from config.platform import platform_env
from db.database import IS_POSTGRES, database
from utils.login_otp import TAG_LIKE

EXPIRED_SECONDS_AGO = 4200
BATCH_DEFAULT, BATCH_MAX = 200, 1000
PAUSE_SECONDS = 0.2
DONE = "LOGIN_OTP_CLEAR_DONE"
REFUSED = "LOGIN_OTP_CLEAR_REFUSED"

_PAST_USE = (
    "expires_at < clock_timestamp() - (:age * INTERVAL '1 second')" if IS_POSTGRES
    else "expires_at < datetime('now', '-' || :age || ' seconds')"
)

_COUNT_SQL = f"""
    SELECT COUNT(*) AS total,
           COALESCE(SUM(CASE WHEN otp_code NOT LIKE :tag THEN 1 ELSE 0 END), 0) AS not_tagged,
           COALESCE(SUM(CASE WHEN otp_code NOT LIKE :tag AND {_PAST_USE} THEN 1 ELSE 0 END), 0) AS eligible,
           COALESCE(SUM(CASE WHEN otp_code NOT LIKE :tag AND expires_at IS NULL THEN 1 ELSE 0 END), 0)
               AS not_tagged_without_expiry,
           COALESCE(SUM(CASE WHEN otp_code NOT LIKE :tag AND {_PAST_USE}
                              AND email_normalized IS NOT NULL THEN 1 ELSE 0 END), 0) AS eligible_with_email,
           COALESCE(SUM(CASE WHEN otp_code NOT LIKE :tag AND {_PAST_USE}
                              AND ip_address IS NOT NULL THEN 1 ELSE 0 END), 0) AS eligible_with_ip
      FROM shop_login_otps
"""
_PICK = f"SELECT id FROM shop_login_otps WHERE otp_code NOT LIKE :tag AND {_PAST_USE} ORDER BY id LIMIT :limit"
# ANY(ARRAY(...)) on Postgres, where an IN subquery may run once per outer row and so pass its LIMIT (see
# db/accounts.py). _delete_batch checks the count too, inside the transaction.
_DELETE_SQL = f"""
    DELETE FROM shop_login_otps
     WHERE {f"id = ANY(ARRAY({_PICK} FOR UPDATE))" if IS_POSTGRES else f"id IN ({_PICK})"}
       AND otp_code NOT LIKE :tag AND {_PAST_USE}
    RETURNING id
"""
_SCOPE = {"tag": TAG_LIKE, "age": EXPIRED_SECONDS_AGO}


def _say(event: str, **fields: Any) -> None:
    print(json.dumps({"event": event, **fields}, sort_keys=True), flush=True)


async def _counts() -> Dict[str, int]:
    async with database.transaction():
        if IS_POSTGRES:
            await database.execute("SET TRANSACTION READ ONLY")
        row = dict(await database.fetch_one(_COUNT_SQL, _SCOPE))
    counts = {k: int(v) for k, v in row.items()}
    counts["not_tagged_not_yet_eligible"] = (
        counts["not_tagged"] - counts["eligible"] - counts["not_tagged_without_expiry"])
    return counts


async def _delete_batch(limit: int) -> int:
    async with database.transaction():
        if IS_POSTGRES:
            await database.execute("SET LOCAL lock_timeout = '3s'")
        n = len(await database.fetch_all(_DELETE_SQL, {**_SCOPE, "limit": limit}))
        if n > limit:  # raising rolls the batch back
            raise RuntimeError(f"a batch of at most {limit} matched {n} rows; rolled back")
        return n


async def run(*, apply: bool, expect_rows: int | None, batch: int) -> int:
    # `databases` hands each statement its own connection; one held connection keeps a batch one transaction.
    async with database.connection():
        name = await database.fetch_val("SELECT current_database()") if IS_POSTGRES else "sqlite"
        _say("target", env=platform_env(), database=name)
        before = await _counts()
        _say("counts", apply=apply, **before)
        if not apply:
            print(DONE, flush=True)
            return 0

        refusal = None
        if expect_rows is None or expect_rows != before["eligible"]:
            refusal = "expect_rows_is_not_the_eligible_count"
        elif before["not_tagged_without_expiry"]:
            refusal = "rows_in_clear_have_no_expiry"
        elif before["not_tagged_not_yet_eligible"]:
            refusal = "rows_in_clear_were_written_recently"
        if refusal:
            _say("refused", reason=refusal, expect_rows=expect_rows, eligible=before["eligible"], deleted=0)
            print(REFUSED, flush=True)
            return 2

        deleted = 0
        while deleted < expect_rows:
            n = await _delete_batch(min(batch, expect_rows - deleted))
            deleted += n
            _say("batch", deleted=n, total=deleted)
            if n == 0:
                break
            await asyncio.sleep(PAUSE_SECONDS)

        after = await _counts()
        _say("after", deleted=deleted, **after)
        ok = deleted == expect_rows and after["not_tagged"] == 0
        print(DONE, flush=True)
        return 0 if ok else 1


def _parse(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter, allow_abbrev=False)
    parser.add_argument("--expect-env", required=True, help="the environment this must be running in (production)")
    parser.add_argument("--apply", action="store_true", help="delete (default: counts only)")
    parser.add_argument("--expect-rows", type=int, default=None, help="the dry run's `eligible` count")
    parser.add_argument("--batch", type=int, default=BATCH_DEFAULT, help=f"rows per transaction, 1..{BATCH_MAX}")
    args = parser.parse_args(argv)
    if not 1 <= args.batch <= BATCH_MAX:
        parser.error(f"--batch must be 1..{BATCH_MAX}")
    if args.expect_env != platform_env():
        parser.error(f"this process runs in {platform_env()!r}, not {args.expect_env!r}; nothing was read")
    if args.expect_rows is not None and not args.apply:
        parser.error("--expect-rows goes with --apply")
    return args


async def main(argv: list[str] | None = None) -> int:
    args = _parse(argv)
    await database.connect()
    try:
        return await run(apply=args.apply, expect_rows=args.expect_rows, batch=args.batch)
    finally:
        await database.disconnect()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
