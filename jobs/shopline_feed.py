"""python -m jobs.shopline_feed {discover,sync,watch} CONFIG

The SHOPLINE UCP Bulk Feed lane (docs/SHOPLINE_UCP_FEED.md). SHOPLINE_FEED_LANE decides what every command may do:
`off` (the default, and any other value) refuses every command; `shadow` fetches, verifies and counts, and writes
poll state and counts only; `on` writes the copy into public.ucp_feed_* (migration 335, hand-applied). Repeat `sync`
on a scheduler or run `watch` under a supervisor.
"""

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

from services.ucp_feed import contract as spec
from services.ucp_feed.sync import inventory, sync
from services.ucp_feed.transport import FeedError

LANE_ENV = "SHOPLINE_FEED_LANE"


def lane_mode(env=None):
    """`off`, `shadow` or `on`. Anything else, unset included, is `off`."""
    value = ((env if env is not None else os.environ).get(LANE_ENV) or "").strip()
    return value if value in ("shadow", "on") else "off"


def database_url(env=None):
    dsn = ((env if env is not None else os.environ).get("DATABASE_URL") or "").strip()
    if not dsn.startswith(("postgresql://", "postgres://", "postgresql+asyncpg://", "postgres+asyncpg://")):
        raise FeedError("missing_feed_database")
    return dsn


def load_config(path, env=None):
    env = env if env is not None else os.environ
    try:
        cfg = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        raise FeedError("unreadable_config") from None
    spec.require(isinstance(cfg, dict), "bad_config")
    spec.terms_of(cfg)  # no terms block, no lane
    spec.require(
        cfg.get("agent_profile") == env.get("UCP_FEED_PROFILE_URL"),
        "profile_url_mismatch",
    )
    version = (env.get("UCP_FEED_PROFILE_VERSION") or "").strip()
    spec.require(not version or spec.version_of(cfg) == version, "profile_version_mismatch")
    return cfg


async def run(args):
    mode = lane_mode()
    if mode == "off":
        raise FeedError("lane_off")
    cfg = load_config(args.config)
    if args.command == "discover":
        print(json.dumps(await inventory(cfg), ensure_ascii=False))
        return
    dsn = database_url()
    while True:
        result = await sync(dsn, cfg, mode=mode)
        print(json.dumps(result), flush=True)
        if args.command == "sync":
            return
        await asyncio.sleep(
            max(1, result.get("seconds", result.get("next_poll_seconds", 60)))
        )


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    sub = cli.add_subparsers(dest="command", required=True)
    for action in ("discover", "sync", "watch"):
        sub.add_parser(action).add_argument("config")
    args = cli.parse_args(argv)
    try:
        asyncio.run(run(args))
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
