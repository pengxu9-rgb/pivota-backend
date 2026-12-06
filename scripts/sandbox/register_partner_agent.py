"""Create a partner agent and its ak_test_ key in the SANDBOX database (hash only), or register a
partner's buyer-token issuer. Sandbox v0 runbook step 14b. A one-off, run as a Cloud Run job in
pivota-sandbox:

    python -m scripts.sandbox.register_partner_agent --agent-id agent_<16 hex> \\
        --secret SANDBOX_PARTNER_KEY_agent_<16 hex> --agent-name "<partner>"             # dry run
    ... --apply                                                                           # writes

    python -m scripts.sandbox.register_partner_agent --issuer-only --agent-id agent_<16 hex> \\
        --issuer <iss> --jwks-url https://... --audience <aud> [--alg RS256 ...] [--apply]

KEY MODE (the default). The operator picks the id and pre-creates an EMPTY secret named
SANDBOX_PARTNER_KEY_<agent id> (labels env=sandbox, origin=minted-in-sandbox), and grants this job's
service account secretVersionAdder and viewer on that one secret (RUNBOOK 14b). Then, with --apply,
in one database transaction:
  * an `agents` row: agent_type 'basic' (agents_agent_type_check, migration 018, allows only 'basic' and
    'premium'; the tier changes no limit), is_active true, allowed_merchants left NULL (every
    merchant, as for the gateway's agent). The legacy NOT NULL unique `agents.api_key` holds a
    placeholder no key can match (`hashed-only:<agent id>`); `agents.api_key_hash` the sha256;
  * an `api_keys` row: key_hash = sha256(key), key_prefix = its first 10 characters, status
    'active' (the row the developer portal writes, which db.agents.get_agent_by_key reads);
  * the key, `ak_test_<64 hex>` minted here, is added as version 1 of the pre-created secret. If
    Secret Manager refuses, or the version is not 1, the transaction rolls back.
The key is never printed, logged or returned: not the key, not its hash, not its prefix. The owner
reads it from the secret to hand it over.

ISSUER MODE (--issuer-only, off by default). For an agent that already exists and is active:
the same checks the portal's PUT /agents/{id}/identity-issuers applies (db.agent_identity_issuers:
shape, reserved issuers, a public https JWKS URL, one active owner per issuer, the JWKS fetched and
holding an asymmetric key), then the same upsert. No key, no secret.

REFUSES TO RUN unless:
  * PIVOTA_ENV=sandbox, config.sandbox_guard passes, and DATABASE_URL is the sandbox's database
    (as register_gateway_service_agent);
  * --agent-id is agent_<16 hex> and is in NONE of A2A_RAIL_PILOT_AGENT_IDS,
    ISSUING_AGENT_EXCLUDED_AGENT_IDS, ISSUING_ASSERTION_VOUCHER_AGENT_IDS: a partner is never on the
    A2A rail pilot and never a voucher or the gateway. This script edits no list;
  * key mode: --secret is exactly SANDBOX_PARTNER_KEY_<agent id>, the secret exists with labels
    env=sandbox and origin=minted-in-sandbox, and it holds no version (in any state); the agent id
    is not in the database yet.
Output: one JSON line of what was (or would be) done.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import os
import re
import secrets
import sys
from typing import Any, Awaitable, Callable, Dict, Mapping, Optional, Sequence

from config.sandbox_identity import SANDBOX_PROJECT
from scripts.sandbox.register_gateway_service_agent import Refused, _id_list, _q, check_environment

SECRET_PREFIX = "SANDBOX_PARTNER_KEY_"
SECRET_LABELS = {"env": "sandbox", "origin": "minted-in-sandbox"}
_PARTNER_ID_RE = re.compile(r"^agent_[0-9a-f]{16}$")
_TEST_KEY_RE = re.compile(r"^ak_test_[0-9a-f]{64}$")
NEVER_LISTS = ("A2A_RAIL_PILOT_AGENT_IDS", "ISSUING_AGENT_EXCLUDED_AGENT_IDS", "ISSUING_ASSERTION_VOUCHER_AGENT_IDS")

__all__ = ["Refused", "SecretStore", "check_partner_id", "mint_key", "register_partner", "register_issuer", "main"]


def check_partner_id(agent_id: str, env: Mapping[str, str]) -> None:
    if not _PARTNER_ID_RE.match(agent_id or ""):
        raise Refused("--agent-id must be agent_<16 hex>")
    for name in NEVER_LISTS:
        if agent_id in _id_list(env.get(name)):
            raise Refused("--agent-id is listed in %s; a partner agent never is" % name)


def check_secret_name(agent_id: str, secret: str) -> None:
    if secret != SECRET_PREFIX + agent_id:
        raise Refused("--secret must be exactly %s<agent id> for --agent-id" % SECRET_PREFIX)


def mint_key() -> str:
    return "ak_test_" + secrets.token_hex(32)


class SecretStore:  # pragma: no cover - Cloud Run only; tests pass a fake with the same three methods
    """Secret Manager over REST with the job's own service-account token. Needs, on the one secret:
    viewer (labels, version list) and secretVersionAdder. Never reads a payload."""

    def __init__(self, project: str = SANDBOX_PROJECT):
        self.project = project
        self._token: Optional[str] = None

    def _headers(self) -> Dict[str, str]:
        import httpx

        if self._token is None:
            r = httpx.get("http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token",
                          headers={"Metadata-Flavor": "Google"}, timeout=10)
            r.raise_for_status()
            self._token = r.json()["access_token"]
        return {"Authorization": "Bearer " + self._token}

    def _url(self, secret: str, tail: str = "") -> str:
        return "https://secretmanager.googleapis.com/v1/projects/%s/secrets/%s%s" % (self.project, secret, tail)

    def labels(self, secret: str) -> Optional[Dict[str, str]]:
        import httpx

        r = httpx.get(self._url(secret), headers=self._headers(), timeout=20)
        if r.status_code == 404:
            return None
        if r.status_code != 200:
            raise Refused("Secret Manager answered %d reading %s" % (r.status_code, secret))
        return dict(r.json().get("labels") or {})

    def version_count(self, secret: str) -> int:
        import httpx

        r = httpx.get(self._url(secret, "/versions"), params={"pageSize": 1}, headers=self._headers(), timeout=20)
        if r.status_code != 200:
            raise Refused("Secret Manager answered %d listing %s's versions" % (r.status_code, secret))
        return len(r.json().get("versions") or [])

    def add_version(self, secret: str, payload: str) -> str:
        import httpx

        r = httpx.post(self._url(secret, ":addVersion"), headers=self._headers(), timeout=20,
                       json={"payload": {"data": base64.b64encode(payload.encode("utf-8")).decode("ascii")}})
        if r.status_code != 200:
            raise Refused("Secret Manager answered %d adding a version to %s" % (r.status_code, secret))
        return str(r.json().get("name") or "")


def check_secret(store: Any, secret: str) -> None:
    labels = store.labels(secret)
    if labels is None:
        raise Refused("secret %s does not exist; pre-create it empty (RUNBOOK 14b)" % secret)
    if any(labels.get(k) != v for k, v in SECRET_LABELS.items()):
        raise Refused("secret %s must carry labels env=sandbox, origin=minted-in-sandbox" % secret)
    if store.version_count(secret) != 0:
        raise Refused("secret %s already holds a version; a partner key is minted once" % secret)


async def register_partner(conn, *, agent_id: str, agent_name: str, secret: str, store: Any, apply: bool,
                           key: Optional[str] = None, schema: str = "public") -> Dict[str, Any]:
    """The plan (dry run) or the result (--apply). Never returns or logs the key, its hash or prefix."""
    if not _PARTNER_ID_RE.match(agent_id):
        raise Refused("--agent-id must be agent_<16 hex>")
    check_secret_name(agent_id, secret)
    name = (agent_name or "").strip()
    if not name or len(name) > 120:
        raise Refused("--agent-name must be 1..120 characters")
    key = mint_key() if key is None else key
    if not _TEST_KEY_RE.match(key):
        raise Refused("the minted key is not ak_test_<64 hex>")
    key_hash = hashlib.sha256(key.encode("utf-8")).hexdigest()
    agents, api_keys = "%s.agents" % _q(schema), "%s.api_keys" % _q(schema)
    out: Dict[str, Any] = {"mode": "key", "agent_id": agent_id, "secret": secret, "apply": apply}
    async with conn.transaction():
        if await conn.fetchval("SELECT count(*) FROM %s WHERE agent_id = $1" % agents, agent_id):
            raise Refused("agent %s already exists; a partner agent is created once" % agent_id)
        if await conn.fetchval("SELECT count(*) FROM %s WHERE agent_id = $1 OR key_hash = $2" % api_keys,
                               agent_id, key_hash):
            raise Refused("an api_keys row already names %s (or this key)" % agent_id)
        out["agent_row"] = out["key_row"] = "create"
        out["secret_version"] = "add 1"
        if not apply:
            return out
        await conn.execute(
            "INSERT INTO %s (agent_id, agent_name, agent_type, description, api_key, api_key_hash, is_active, "
            "metadata) VALUES ($1, $2, 'basic', $3, $4, $5, TRUE, $6::json)" % agents,
            agent_id, name, "Sandbox partner agent (runbook step 14b)", "hashed-only:%s" % agent_id, key_hash,
            json.dumps({"registered_by": "register_partner_agent"}),
        )
        await conn.execute(
            "INSERT INTO %s (agent_id, name, key_hash, key_prefix, status) VALUES ($1, $2, $3, $4, 'active')"
            % api_keys, agent_id, "sandbox partner key", key_hash, key[:10],
        )
        # Last, still inside the transaction: if Secret Manager refuses (or another version got there
        # first), nothing above commits. A commit that fails after this leaves a version nobody's
        # hash matches; a re-run refuses (the secret holds a version), and the owner disables it.
        version = store.add_version(secret, key)
        if not version.endswith("/versions/1"):
            raise Refused("secret %s did not take the key as version 1; nothing was written to the database"
                          % secret)
    out["secret_version"] = 1
    out["done"] = True
    return out


async def register_issuer(*, agent_id: str, body: Dict[str, Any], apply: bool) -> Dict[str, Any]:
    """The portal PUT's checks and upsert, for an existing active agent. Uses db.database."""
    from db import agent_identity_issuers as store
    from db.database import database

    try:
        reg = store.normalize_registration(body)
    except store.IssuerValidationError as exc:
        raise Refused("issuer %s: %s" % (exc.field, exc)) from None
    out: Dict[str, Any] = {"mode": "issuer", "agent_id": agent_id, "issuer": reg.issuer, "apply": apply}
    row = await database.fetch_one("SELECT is_active FROM agents WHERE agent_id = :a", {"a": agent_id})
    if row is None or dict(row).get("is_active") is not True:
        raise Refused("agent %s does not exist or is not active" % agent_id)
    owner = await store.find_active_owner(reg.issuer)
    if owner and owner != agent_id:
        raise Refused("this issuer is already registered to another agent")
    try:
        await store.dereference_jwks(reg.jwks_uri)
    except store.IssuerValidationError as exc:
        raise Refused("issuer %s: %s" % (exc.field, exc)) from None
    out["issuer_row"] = "replace" if owner == agent_id else "create"
    if not apply:
        return out
    await store.upsert_issuer(agent_id, reg, jwks_ok=True)
    out["done"] = True
    return out


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="register_partner_agent")
    p.add_argument("--agent-id", required=True)
    p.add_argument("--apply", action="store_true")
    p.add_argument("--secret")
    p.add_argument("--agent-name")
    p.add_argument("--issuer-only", action="store_true")
    p.add_argument("--issuer")
    p.add_argument("--jwks-url")
    p.add_argument("--audience")
    p.add_argument("--alg", action="append", dest="algs")
    p.add_argument("--authorized-party")
    p.add_argument("--required-scope", action="append", dest="required_scopes")
    return p


_ISSUER_ARGS = ("issuer", "jwks_url", "audience", "algs", "authorized_party", "required_scopes")


async def _run(argv: Sequence[str], env: Mapping[str, str], store: Optional[Any] = None,
               connect: Optional[Callable[[str], Awaitable[Any]]] = None) -> Dict[str, Any]:
    args = _parser().parse_args(list(argv))
    check_environment(env)
    check_partner_id(args.agent_id, env)
    if args.issuer_only:
        if args.secret or args.agent_name:
            raise Refused("--issuer-only takes no --secret or --agent-name")
        from db.database import database

        await database.connect()
        try:
            return await register_issuer(agent_id=args.agent_id, apply=args.apply, body={
                "issuer": args.issuer, "jwks_uri": args.jwks_url, "audience": args.audience, "algs": args.algs,
                "authorized_party": args.authorized_party, "required_scopes": args.required_scopes})
        finally:
            await database.disconnect()
    if any(getattr(args, a) for a in _ISSUER_ARGS):
        raise Refused("issuer arguments need --issuer-only (register the issuer in its own run)")
    if not args.secret or not args.agent_name:
        raise Refused("key mode needs --secret and --agent-name")
    check_secret_name(args.agent_id, args.secret)
    store = SecretStore() if store is None else store
    check_secret(store, args.secret)
    if connect is None:  # pragma: no cover
        import asyncpg

        connect = asyncpg.connect
    conn = await connect(env["DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://"))
    try:
        return await register_partner(conn, agent_id=args.agent_id, agent_name=args.agent_name, secret=args.secret,
                                      store=store, apply=args.apply)
    finally:
        await conn.close()


def main(argv: Optional[Sequence[str]] = None, *, store: Optional[Any] = None,
         connect: Optional[Callable[[str], Awaitable[Any]]] = None) -> int:
    try:
        result = asyncio.run(_run(sys.argv[1:] if argv is None else argv, os.environ, store=store, connect=connect))
    except Refused as exc:
        print("register_partner_agent REFUSED: %s" % exc, file=sys.stderr)
        return 2
    print("register_partner_agent %s %s" % ("DONE" if result.get("done") else "DRY_RUN",
                                            json.dumps(result, sort_keys=True)))
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
