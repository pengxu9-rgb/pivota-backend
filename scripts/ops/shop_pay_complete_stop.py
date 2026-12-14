"""The Shop Pay rail's runtime kill switch, by hand (ADR-036 H5; db/shop_pay_rail_stops).

    status                                 the active stop, if any (read only)
    stop  --reason CODE --by NAME          write a stop NOW: no Shop Pay complete begins after it commits. Idempotent:
                                           an active stop is left as it is.
    clear --by NAME --note TEXT            DRY RUN: prints the stop it would clear.
    clear --by NAME --note TEXT --apply    clear it (completes may begin again, if every flag allows).

Stopping is the safe direction and applies at once; clearing turns money back on, so it needs --apply. Run on
production as a gated one-off:

    scripts/ops/run_oneoff_job.sh scripts/ops/shop_pay_complete_stop.py status
    scripts/ops/run_oneoff_job.sh scripts/ops/shop_pay_complete_stop.py stop --reason operator_hold --by <name>

A stop stops BEGINS: a purchase already `completing` is still read by the worker, never resent. Prints one line,
`shop_pay_complete_stop: {...}`, with ids, codes and names only. Exit 0 on success, 1 on a refusal or error, 2 on usage.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_SHOWN = ("stop_id", "stop_trigger", "reason", "purchase_id", "stopped_by", "created_at", "cleared_at", "cleared_by")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="shop_pay_complete_stop", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status")
    stop = sub.add_parser("stop")
    stop.add_argument("--reason", required=True)
    stop.add_argument("--by", required=True)
    clear = sub.add_parser("clear")
    clear.add_argument("--by", required=True)
    clear.add_argument("--note", required=True)
    clear.add_argument("--apply", action="store_true")
    return parser


def _view(row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if row is None:
        return None
    return {k: (str(row[k]) if row.get(k) is not None else None) for k in _SHOWN}


def _print(report: Dict[str, Any]) -> None:
    print("shop_pay_complete_stop: " + json.dumps(report, sort_keys=True, separators=(",", ":")), flush=True)


async def run(argv: List[str]) -> int:
    try:
        args = _parser().parse_args(argv)
    except SystemExit as exc:
        return 2 if exc.code else 0
    from db import shop_pay_rail_stops as stops
    from db.database import database

    await database.connect()
    try:
        if args.command == "status":
            _print({"command": "status", "active": _view(await stops.active_stop())})
            return 0
        if args.command == "stop":
            written = await stops.stop_completes(stop_trigger="operator", reason=args.reason, stopped_by=args.by)
            active = written or await stops.active_stop()
            _print({"command": "stop", "written": written is not None, "active": _view(active)})
            return 0 if active is not None else 1
        active = await stops.active_stop()
        if not args.apply:
            _print({"command": "clear", "dry_run": True, "would_clear": _view(active)})
            return 0
        cleared = await stops.clear_stop(cleared_by=args.by, clear_note=args.note)
        _print({"command": "clear", "dry_run": False, "cleared": _view(cleared)})
        return 0 if cleared is not None else 1
    except ValueError as exc:
        _print({"command": args.command, "refused": str(exc)})
        return 1
    finally:
        await database.disconnect()


if __name__ == "__main__":
    sys.exit(asyncio.run(run(sys.argv[1:])))
