#!/usr/bin/env python3
"""Provision and register the OAuth clients whose MCP links are credited to an agent (ADR-025 D1).
Writes need --apply.

A partner's frontier connector (Claude, ChatGPT, ...) is credited only when it connects with a
CONFIDENTIAL OAuth client Pivota provisioned for it: the operator mints the client here, hands its
client_id + secret to the partner out of band, and the partner enters them in the connector's OAuth
settings. Public clients from open dynamic registration stay agent-less: anyone can register one with
any callback URL, so it identifies no one.

PROVISIONING A PARTNER (the secret never passes through a job log):

    # 1. the operator generates the secret and keeps it in Secret Manager
    openssl rand -hex 32 | tr -d '\\n' | gcloud secrets create oauth-client-agent_x --data-file=- --project pivota-prod

    #    The job runs as sa-worker: grant it roles/secretmanager.secretAccessor on this secret.

    # 2. mint the client with that secret, credited to the partner's agent. Prints the client_id only.
    #    SECRETS and ENV_VARS REPLACE run_oneoff_job.sh's defaults, so restate DATABASE_URL and the DB
    #    guardrails. MCP_OAUTH_AS_ISSUER must be the value the `web` service runs with (read it off the
    #    service): a different issuer registers a client no token will ever match.
    SECRETS=DATABASE_URL=DATABASE_URL:latest,OAUTH_CLIENT_SECRET=oauth-client-agent_x:latest \\
    ENV_VARS=PIVOTA_ENV=production,DB_STATEMENT_TIMEOUT_SECONDS=30,DB_COMMAND_TIMEOUT_SECONDS=600,MCP_OAUTH_AS_ISSUER=<web's value> \\
      scripts/ops/run_oneoff_job.sh scripts/agent_oauth_client.py provision --agent-id agent_x \\
        --redirect-uri https://claude.ai/api/mcp/auth_callback --client-name "Acme on Claude" \\
        --registered-by owner --note "Acme connector" --apply

    # 3. hand the partner the client_id, and the secret from Secret Manager, out of band
    gcloud secrets versions access latest --secret oauth-client-agent_x --project pivota-prod

    If the job's log comes back empty (ingestion lag), run `list` before provisioning again: a second
    provision makes a second credited client.

OTHER COMMANDS

    # re-point a client `provision` created (replaces the active registration; history kept)
    scripts/agent_oauth_client.py register --client-id mcpc_... --agent-id agent_y --registered-by owner --apply

    # Stop crediting a client. Ordinary clients retain OAuth. Reserved URL grants stop, including refresh.
    # To rotate, provision a new client for the partner and disable this one.
    scripts/agent_oauth_client.py disable --client-id mcpc_... --apply

    # every registration, active and disabled
    scripts/agent_oauth_client.py list
"""

import argparse
import asyncio
import json
import os
import sys


def build_parser():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("provision")
    p.add_argument("--agent-id", required=True)
    p.add_argument("--redirect-uri", action="append", required=True, dest="redirect_uris")
    p.add_argument("--client-name", required=True)
    p.add_argument("--registered-by", required=True)
    p.add_argument("--note")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--url-pilot", action="store_true",
                      help="Dedicated URL-only namespace. Without --apply, check callback eligibility offline.")
    mode.add_argument("--gemini-review", action="store_true",
                      help="Private product read. Without --apply, check agent and Google callback offline.")
    p.add_argument("--apply", action="store_true")
    r = sub.add_parser("register")
    r.add_argument("--client-id", required=True)
    r.add_argument("--agent-id", required=True)
    r.add_argument("--registered-by", required=True)
    r.add_argument("--note")
    r.add_argument("--apply", action="store_true")
    d = sub.add_parser("disable")
    d.add_argument("--client-id", required=True)
    d.add_argument("--apply", action="store_true")
    sub.add_parser("list")
    return ap


async def run(args):
    if args.cmd == "provision" and (args.url_pilot or args.gemini_review):
        from services.mcp_purchase_clients import url_callback_allowed
        from services.url_pilot_registry import gemini_provisionable

        eligible = (gemini_provisionable(args.agent_id, args.redirect_uris) if args.gemini_review
                    else url_callback_allowed(args.redirect_uris))
        if not eligible or not args.apply:
            print(json.dumps({"callback_eligible": eligible, "written": False}))
            return 0 if eligible else 2

    from db.database import database
    from routes.agent_auth import issuing_excluded_agent_ids
    from services import agent_oauth_clients as svc

    opened = not database.is_connected
    if opened:
        await database.connect()
    try:
        if args.cmd == "list":
            for row in await svc.list_oauth_clients():
                print(json.dumps(row, default=str))
            return 0
        if not args.apply:
            shown = {k: v for k, v in vars(args).items() if k not in ("apply", "cmd")}
            print(json.dumps({"dry_run": True, "cmd": args.cmd, **shown}))
            print("DRY RUN: nothing written. Re-run with --apply.", file=sys.stderr)
            return 0
        try:
            if args.cmd == "provision":
                result = await svc.provision_oauth_client(
                    agent_id=args.agent_id, redirect_uris=args.redirect_uris, client_name=args.client_name,
                    registered_by=args.registered_by, note=args.note, url_pilot=args.url_pilot,
                    gemini_review=args.gemini_review,
                    # Mounted from Secret Manager (SECRETS=OAUTH_CLIENT_SECRET=...); never an argument,
                    # never printed.
                    client_secret=os.getenv("OAUTH_CLIENT_SECRET") or "",
                    excluded_agent_ids=issuing_excluded_agent_ids(),
                )
            elif args.cmd == "register":
                result = await svc.register_oauth_client(
                    client_id=args.client_id, agent_id=args.agent_id, registered_by=args.registered_by,
                    note=args.note, excluded_agent_ids=issuing_excluded_agent_ids(),
                )
            else:
                result = {"disabled": await svc.disable_oauth_client(client_id=args.client_id)}
        except svc.OAuthClientRegistrationError as exc:
            print(json.dumps({"status": "refused", "detail": str(exc)}))
            return 2
        print(json.dumps({"status": "ok", **result}, default=str))
        return 0
    finally:
        if opened:
            await database.disconnect()


def main(argv=None):
    return asyncio.run(run(build_parser().parse_args(argv)))


if __name__ == "__main__":
    sys.path.insert(0, os.getcwd())
    raise SystemExit(main())
