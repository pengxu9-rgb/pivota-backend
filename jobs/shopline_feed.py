"""python -m jobs.shopline_feed --help; repeat sync on a scheduler or use watch."""

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

from services.ucp_feed.index import install, search
from services.ucp_feed.sync import inventory, sync
from services.ucp_feed.transport import FeedError


async def run(args):
    if args.command in ("discover", "watch", "sync"):
        cfg = json.loads(Path(args.config).read_text())
        if os.environ.get("SHOPLINE_FEED_SYNC_ENABLED") != "1" or cfg[
            "agent_profile"
        ] != os.environ.get("UCP_FEED_PROFILE_URL"):
            raise FeedError("feed_disabled_or_profile_mismatch")
        if args.command == "discover":
            print(json.dumps(await inventory(cfg), ensure_ascii=False))
            return
    dsn = os.environ["SHOPLINE_FEED_DATABASE_URL"]
    if not dsn.strip():
        raise FeedError("missing_feed_database")
    if args.command == "init":
        install(dsn)
        return
    if args.command == "search":
        print(
            json.dumps(
                search(
                    dsn, args.source, args.query, feed=args.feed, merchant=args.merchant
                ),
                ensure_ascii=False,
            )
        )
        return
    while True:
        result = await sync(dsn, cfg)
        print(json.dumps(result), flush=True)
        if args.command == "sync":
            return
        await asyncio.sleep(
            max(1, result.get("seconds", result.get("next_poll_seconds", 60)))
        )


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    sub = cli.add_subparsers(dest="command", required=True)
    sub.add_parser("init")
    for action in ("discover", "sync", "watch"):
        sub.add_parser(action).add_argument("config")
    query = sub.add_parser("search")
    query.add_argument("source")
    query.add_argument("query")
    query.add_argument("--feed")
    query.add_argument("--merchant")
    try:
        asyncio.run(run(cli.parse_args()))
    except Exception as error:  # CLI boundary deliberately redacts transport and DB errors
        # No URL, DB error details, record fragments, credentials or private object-store paths in logs.
        print(
            json.dumps(
                {
                    "status": "failed",
                    "code": str(error)
                    if isinstance(error, FeedError)
                    else type(error).__name__,
                }
            ),
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
