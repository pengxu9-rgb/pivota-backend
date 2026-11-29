"""Withdraw every live seller exclusion past its expires_at and clear its marks (ADR-033 S11; phase 1 P3).

A gated one-off, run by hand with the owner's go; phase 1 P9's daily check will call the same function
(services.seller_admission.backmark.expiry_sweep). Nothing schedules it here.

    scripts/ops/run_oneoff_job.sh -m jobs.seller_exclusion_expiry_sweep            # dry run: lists them
    scripts/ops/run_oneoff_job.sh -m jobs.seller_exclusion_expiry_sweep --apply    # withdraws, then clears

A record is withdrawn with withdrawn_by 'expiry' and its expiry time in the reason; then its back-mark clear pass
runs (services/seller_admission/backmark.py). When marking is off the withdrawal still happens and the clear is
reported pending, with its command. Exit 0; the last line is `SELLER_EXCLUSION_EXPIRY_DONE <json>`.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from typing import Any, Optional, Sequence


async def run(argv: Optional[Sequence[str]] = None, *, db: Any = None, **kwargs: Any) -> int:
    from services.seller_admission import backmark

    parser = argparse.ArgumentParser(prog="jobs.seller_exclusion_expiry_sweep", description=__doc__.splitlines()[0])
    parser.add_argument("--apply", action="store_true", help="withdraw and clear (the default is a dry run)")
    args = parser.parse_args(argv)
    summary = await backmark.expiry_sweep(apply=args.apply, db=db, **kwargs)
    print(f"SELLER_EXCLUSION_EXPIRY_DONE {json.dumps(summary, default=str, sort_keys=True)}", flush=True)
    return 0


async def _main(argv: Optional[Sequence[str]] = None) -> int:
    from db.database import database

    await database.connect()
    try:
        return await run(argv, db=database)
    finally:
        await database.disconnect()


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(asyncio.run(_main()))
