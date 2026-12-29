"""Operator-only registration of a dedicated URL agent. No grants or settings.

Run from the repository root. Dry runs need no secret or database. On an
approved apply, mount a unique ak_live_ key as URL_PILOT_AGENT_API_KEY.
Only the new agent ID is returned. Never supply credentials on the command line.
"""
import argparse
import asyncio
import hashlib
import json
import os
import re
import secrets
import sys


async def provision(*, channel, name, key):
    from config.platform import is_sandbox
    from db import agents
    from routes.agent_auth import _is_internal_trusted_api_key

    if (channel not in ("oauth", "direct", "gemini_review") or not name.strip() or len(name) > 128
            or is_sandbox() or not re.fullmatch(r"ak_live_[0-9a-f]{64}", key)
            or _is_internal_trusted_api_key(key)):
        raise ValueError("invalid isolated agent")
    db = agents.database
    if not agents.IS_POSTGRES or await agents._resolve_auth_key_table(require_probe=True) != "api_keys":
        raise ValueError("requires the PostgreSQL api_keys table")
    suffix = {"oauth": "o_", "direct": "d_", "gemini_review": "g_"}[channel]
    agent = "agent_url_" + suffix + secrets.token_hex(8)
    digest = agents.url_pilot_key_hash(key)
    ordinary = hashlib.sha256(key.encode()).hexdigest()
    async with db.transaction():
        if await db.fetch_val("""
                SELECT EXISTS (SELECT 1 FROM public.api_keys WHERE key_hash IN (:ordinary, :digest))
                    OR EXISTS (SELECT 1 FROM public.agents WHERE api_key_hash IN (:ordinary, :digest)
                         OR encode(sha256(convert_to(api_key, 'UTF8')), 'hex') = :ordinary)
            """, {"ordinary": ordinary, "digest": digest}):
            raise ValueError("key already in use")
        # A legacy table can still be present after migration. Compare
        # fingerprints only, using its existing lookup formats.
        if await db.fetch_val("SELECT to_regclass('public.agent_api_keys') IS NOT NULL"):
            if await db.fetch_val(
                "SELECT EXISTS (SELECT 1 FROM public.agent_api_keys WHERE key_hash IN (:ordinary, :digest, :legacy))",
                {"ordinary": ordinary, "digest": digest,
                 "legacy": hashlib.md5(key.encode(), usedforsecurity=False).hexdigest()},
            ):
                raise ValueError("key already in use")
        # No portal login, ordinary credential, buyer grant or rail enrollment.
        await db.execute("""
            INSERT INTO public.agents
                (agent_id, agent_name, agent_type, api_key, api_key_hash, allowed_merchants, is_active)
            VALUES (:agent, :name, 'basic', :marker, :digest, NULL, TRUE)
        """, {"agent": agent, "name": name.strip(), "marker": agents.redacted_agent_api_key(agent),
              "digest": digest})
        await db.execute("""
            INSERT INTO public.api_keys (agent_id, name, key_hash, key_prefix, status)
            VALUES (:agent, 'URL pilot', :digest, 'url-only', 'active')
        """, {"agent": agent, "digest": digest})
    return agent


async def run(args):
    if not args.name.strip() or len(args.name) > 128:
        return 2
    if not args.apply:
        print(json.dumps({"channel": args.channel, "written": False}))
        return 0
    from db.database import database
    try:
        await database.connect()
        agent = await provision(channel=args.channel, name=args.name, key=os.getenv("URL_PILOT_AGENT_API_KEY", ""))
    except Exception:
        # Driver exceptions may include bound parameters.
        print(json.dumps({"error": "provisioning_failed"}))
        return 2
    finally:
        if database.is_connected:
            await database.disconnect()
    print(json.dumps({"agent_id": agent}))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--channel", choices=("oauth", "direct", "gemini_review"), required=True)
    parser.add_argument("--name", required=True)
    parser.add_argument("--apply", action="store_true")
    return asyncio.run(run(parser.parse_args(argv)))


if __name__ == "__main__":
    sys.path.insert(0, os.getcwd())
    raise SystemExit(main())
