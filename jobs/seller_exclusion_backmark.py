"""The back-mark of one seller exclusion record (ADR-033 phase 1 P3): a gated one-off, run by hand with the
owner's go. Never scheduled, and never started by the admin route (which answers `backmark: "pending"` with this
command). The work is services/seller_admission/backmark.py; read its docstring first.

    # the dry run (the default): per table, the rows the record covers, carries, would get and would lose
    scripts/ops/run_oneoff_job.sh -m jobs.seller_exclusion_backmark --admission-id 42
    # the write: a live record's mark pass, a withdrawn record's clear pass; then the brand re-mark queue
    scripts/ops/run_oneoff_job.sh -m jobs.seller_exclusion_backmark --admission-id 42 --apply
    # the brand re-mark queue alone
    scripts/ops/run_oneoff_job.sh -m jobs.seller_exclusion_backmark --remark-queue [--apply]

A PASS ENDS WITH A VERIFYING COUNT. A checkpoint that says done is never taken as proof: after the walk the record's
rows are counted again, and a table where any row is still out of line (a mark that changed while marking was off, a
row a writer in flight wrote behind the walk) is walked again from the start, up to VERIFY_ROUNDS walks in all; then
the run stops as `out_of_line` (exit 3). An interrupted pass resumes after its last committed batch. --restart forgets
the record's checkpoints for its pass and walks every table from the start.

--refresh-serving also rebuilds the stored product views and recomputes row trust for the products each batch
changed. It is OFF by default: nothing serves from the mark in phase 1, so the refresh would only change what is
served (phase 1 P4 turns it on). The dry run reports how many products and content keys it would touch.

RUNBOOK: after seller_admission_settings.marking goes from off back to on, run this for EVERY live exclusion record
(dry run, then --apply; no --restart needed, the verifying count walks again where it must): while marking was off
nothing kept the marks, and the mark pass both sets the rows a record covers and clears the rows that still carry its
mark but that it no longer covers. An `out_of_line` run: run it again; if it stays, a writer keeps rewriting the rows.

THE EXIT CODE IS THE VERDICT: 0 done or dry run; 2 refused (the record does not exist, is not an exclusion, or
marking is off); 3 held for review over BACKMARK_CAP_ROWS (nothing written when the count held it), out of line
after VERIFY_ROUNDS walks, or interrupted by a statement or lock timeout or a deadlock (`sqlstate` says which; every
committed batch is kept, and a rerun resumes after the last one). The last line
printed is `SELLER_EXCLUSION_BACKMARK_DONE <json>` (DONE_MARKER for scripts/ops/run_oneoff_job.sh); each batch
prints a `SELLER_EXCLUSION_BACKMARK_PROGRESS <json>` line.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from typing import Any, Dict, Optional, Sequence

EXIT_OK = 0
EXIT_REFUSED = 2
EXIT_HELD = 3


def _print(tag: str, payload: Dict[str, Any]) -> None:
    print(f"{tag} {json.dumps(payload, default=str, sort_keys=True)}", flush=True)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="jobs.seller_exclusion_backmark", description=__doc__.splitlines()[0])
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--admission-id", type=int, help="the seller_admissions record to back-mark")
    target.add_argument("--remark-queue", action="store_true", help="drain the brand re-mark queue only")
    parser.add_argument("--apply", action="store_true", help="write (the default is a dry run)")
    parser.add_argument("--restart", action="store_true", help="forget this record's checkpoint for its pass")
    parser.add_argument("--refresh-serving", action="store_true",
                        help="also refresh row trust and the stored product views (off in phase 1)")
    return parser


async def run(argv: Optional[Sequence[str]] = None, *, db: Any = None, **kwargs: Any) -> int:
    from services.seller_admission import backmark

    args = _parser().parse_args(argv)
    progress = lambda event: _print("SELLER_EXCLUSION_BACKMARK_PROGRESS", event)  # noqa: E731
    try:
        if args.remark_queue:
            summary = await backmark.drain_remark_queue(apply=args.apply, db=db, progress=progress,
                                                        refresh_serving=args.refresh_serving)
            summary["status"] = "done" if args.apply else "dry_run"
        else:
            summary = await backmark.run_backmark(
                args.admission_id, apply=args.apply, restart=args.restart, refresh_serving=args.refresh_serving,
                db=db, progress=progress, **kwargs)
    except backmark.BackmarkRefused as exc:
        _print("SELLER_EXCLUSION_BACKMARK_DONE", {"status": "refused", "refused": exc.code, "message": exc.message})
        return EXIT_REFUSED
    _print("SELLER_EXCLUSION_BACKMARK_DONE", summary)
    return EXIT_HELD if summary.get("status") in ("held_over_cap", "out_of_line", "interrupted") else EXIT_OK


async def _main(argv: Optional[Sequence[str]] = None) -> int:
    from db.database import database

    await database.connect()
    try:
        return await run(argv, db=database)
    finally:
        await database.disconnect()


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(asyncio.run(_main()))
