"""ADR-033 P4: what turning SELLER_EXCLUSION on removes from the public surfaces, and the capped IndexNow removal
pings for it (services/seller_admission/public_surfaces.py).

    python scripts/ops/seller_exclusion_public_surfaces.py                     # DRY RUN: counts only, sends nothing
    python scripts/ops/seller_exclusion_public_surfaces.py --submit [--after SIG] [--max N]

The dry run prints one `COUNT {json}` line: `canonical_urls_removed` (canonical URLs whose every advertised row
carries the exclusion mark), `runs_needed` at the per-run cap, and a sample. It reads in a read-only transaction
and writes nothing. Needs migration 307 applied (it reads the mark).

`--submit` sends at most `--max` (default services.indexnow.EXCLUSION_REMOVALS_PER_RUN) of those URLs to IndexNow in
batches (EXCLUSION_REMOVAL_BATCH_URLS, a pause between batches), in signature order after `--after`, and prints one
`SUBMITTED {json}` line whose `next_after` is the `--after` of the next run. A production run is a gated one-off
with the owner's go (scripts/ops/oneoff_gate.py first); it is never scheduled.
"""

import argparse
import asyncio
import json
import os
import sys

try:
    _REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
except NameError:
    _REPO_ROOT = "/app"
sys.path.insert(0, _REPO_ROOT)


def _args(argv):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--submit", action="store_true", help="send the removal pings (default: count only)")
    parser.add_argument("--after", default=None, help="resume after this signature id")
    parser.add_argument("--max", type=int, default=None, help="at most this many URLs this run")
    return parser.parse_args(argv)


async def main(argv=None) -> int:
    args = _args(argv if argv is not None else sys.argv[1:])
    from db.database import database
    from services.seller_admission import public_surfaces

    await database.connect()
    try:
        if not args.submit:
            async with database.transaction():
                if os.getenv("DATABASE_URL", "").startswith(("postgresql", "postgres")):
                    await database.execute("SET TRANSACTION READ ONLY")
                out = await public_surfaces.count_flip_removals()
            print("COUNT " + json.dumps(out, sort_keys=True), flush=True)
            return 0
        out = await public_surfaces.submit_flip_removals(after_sig=args.after, max_urls=args.max)
        print("SUBMITTED " + json.dumps(out, sort_keys=True), flush=True)
        return 0 if out.get("accepted") else 2
    finally:
        await database.disconnect()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
