"""ADR-033 P4: what turning SELLER_EXCLUSION on removes from the public surfaces, and the capped IndexNow removal
pings for it (services/seller_admission/public_surfaces.py).

    python scripts/ops/seller_exclusion_public_surfaces.py                     # DRY RUN: counts only, sends nothing
    python scripts/ops/seller_exclusion_public_surfaces.py --list > sigs.txt   # ... and one `SIG <id>` line each
    python scripts/ops/seller_exclusion_public_surfaces.py --submit --from sigs.txt [--after SIG] [--max N]

The dry run prints one `COUNT {json}` line: `canonical_urls_removed` (canonical URLs whose every advertised row
carries the exclusion mark), `runs_needed` at the per-run cap, and a sample. It reads in a read-only transaction
and writes nothing. Needs migration 307 applied (it reads the mark).

THE QUEUE is the `--list` output, taken BEFORE the flip (after it, serving eligibility catches up and the feed's
candidate set no longer holds these URLs). `--submit` needs it, and sends at most `--max` (default services.indexnow.EXCLUSION_REMOVALS_PER_RUN) of those URLs to IndexNow in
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
    parser.add_argument("--list", action="store_true", help="dry run: also print one SIG line per URL")
    parser.add_argument("--from", dest="source", default=None, help="--submit: the file --list wrote")
    parser.add_argument("--after", default=None, help="resume after this signature id")
    parser.add_argument("--max", type=int, default=None, help="at most this many URLs this run")
    return parser.parse_args(argv)


async def main(argv=None) -> int:
    args = _args(argv if argv is not None else sys.argv[1:])
    if args.submit and not args.source:
        print("REFUSED --submit needs --from, the list a dry run wrote before the flip", flush=True)
        return 2
    sigs = []
    if args.submit:
        with open(args.source, encoding="utf-8") as handle:
            sigs = [line.split(None, 1)[1].strip() for line in handle if line.startswith("SIG ")]
        out = await _submit(sigs, args)
        print("SUBMITTED " + json.dumps(out, sort_keys=True), flush=True)
        return 0 if out.get("accepted") else 2
    from db.database import database
    from services.seller_admission import public_surfaces

    await database.connect()
    try:
        async with database.transaction():
            if database.url.scheme.startswith("postgres"):
                await database.execute("SET TRANSACTION READ ONLY")
            sigs = await public_surfaces.removed_signatures()
        print("COUNT " + json.dumps(public_surfaces.flip_summary(sigs), sort_keys=True), flush=True)
        if args.list:
            for sig in sigs:
                print("SIG " + sig, flush=True)
        return 0
    finally:
        await database.disconnect()


async def _submit(sigs, args):
    from services.seller_admission import public_surfaces

    return await public_surfaces.submit_flip_removals(sigs=sigs, after_sig=args.after, max_urls=args.max)


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
