"""The sandbox provision service's database work (routes/sandbox_provision.py). No DDL, ever.

Design: reports/sandbox_portal_provisioning_design_2026_12_10.md rev 2.3, section 4.1. Every table here exists
from migrations (312 for the service's own three; agents, api_keys, agent_identity_issuers and
reap_agentic_purchases from the sandbox's schema), and the service's role may only:

  agents, api_keys, agent_identity_issuers   SELECT, INSERT, UPDATE
  sandbox_agent_owners                       SELECT, INSERT  (its trigger refuses UPDATE: ON CONFLICT DO NOTHING)
  provision_requests, provision_idempotency  SELECT, INSERT, DELETE  (the DELETE is the bounded prune)
  reap_agentic_purchases                     SELECT

plus USAGE on the sequences behind agents.id, api_keys.id and agent_identity_issuers.id (an INSERT that takes a
serial default needs it). So nothing here locks rows (SELECT ... FOR UPDATE needs UPDATE), updates an owner row
or deletes anything but the two pruned tables.

Every function takes the ``databases.Database`` to use (``db``); the caller passes the one its app connected.
A transaction here is ``async with db.transaction()``: every statement in it runs in the same task, so on the
same connection.

What is never written or returned by this module, beyond the one answer that hands a key out: the key, its
sha256, its prefix. ``api_keys`` holds the sha256 and the 10-character prefix, as for every key; the
idempotency record holds ids only.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Collection, Dict, List, Optional

from db import agent_identity_issuers as issuers
from db.agents import redacted_agent_api_key
from services import sandbox_provision_contract as contract

#: pg_advisory_xact_lock(PROVISION_LOCK_CLASS, hashtext(owner_ref)): the per-owner lock agent.create, key.create
#: and issuer.put take before they count and insert (design 4.1 [R]). 312 = the migration that made the tables;
#: no other two-key advisory lock in this repository uses it.
PROVISION_LOCK_CLASS = 312
#: How many fresh ids agent.create mints before it gives up (an id is never adopted).
AGENT_ID_TRIES = 3
KEY_PREFIX_LENGTH = 10
AGENT_DESCRIPTION = "Sandbox test agent (portal provision)"
KEY_NAME = "portal test key"
REQUEST_PRUNE_LIMIT = 100


class StoreRefused(Exception):
    """A refusal the route answers with ``code`` (see routes/sandbox_provision.py's status table)."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Made:
    """What agent.create / key.create answer. ``key`` and ``prefix`` are set only when it was made now."""

    result: str  # "created" | "already_done"
    agent_id: str
    key_id: int
    key: Optional[str] = None
    prefix: Optional[str] = None


def mint_agent_id() -> str:
    return "agent_" + secrets.token_hex(8)


def mint_key() -> str:
    return "ak_test_" + secrets.token_hex(32)


def _key_hash(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


async def _lock_owner(db: Any, owner_ref: str) -> None:
    await db.execute("SELECT pg_advisory_xact_lock(CAST(:cls AS integer), hashtext(CAST(:owner_ref AS text)))",
                     {"cls": PROVISION_LOCK_CLASS, "owner_ref": owner_ref})


# --- replay and rate ------------------------------------------------------------------------------------------

_RECORD_REQUEST_SQL = """
WITH pruned_requests AS (
    DELETE FROM public.provision_requests
     WHERE jti = ANY(ARRAY(SELECT r.jti FROM public.provision_requests r
                            WHERE r.exp < now() - interval '1 hour'
                            ORDER BY r.exp LIMIT %(limit)d))
), pruned_idempotency AS (
    DELETE FROM public.provision_idempotency
     WHERE ctid = ANY(ARRAY(SELECT i.ctid FROM public.provision_idempotency i
                             WHERE i.created_at < now() - interval '1 day'
                             ORDER BY i.created_at LIMIT %(limit)d))
)
INSERT INTO public.provision_requests (jti, owner_ref, op, exp)
VALUES (:jti, :owner_ref, :op, to_timestamp(CAST(:exp AS bigint)))
ON CONFLICT (jti) DO NOTHING
RETURNING jti
""" % {"limit": REQUEST_PRUNE_LIMIT}


async def record_request(db: Any, *, jti: str, owner_ref: str, op: str, exp: int) -> bool:
    """Insert the request's jti (True), or find it already there (False: a replay). The same statement prunes
    at most 100 provision_requests rows an hour past their exp and at most 100 provision_idempotency rows over
    a day old, so the tables need no scheduler. Its own statement, committed at once: a request that fails later
    has still spent its jti."""
    row = await db.fetch_one(_RECORD_REQUEST_SQL, {"jti": jti, "owner_ref": owner_ref, "op": op, "exp": int(exp)})
    return row is not None


async def requests_in_last_minute(db: Any, owner_ref: str) -> int:
    """The owner's requests in the last minute, the one just recorded included."""
    return int(await db.fetch_val(
        "SELECT count(*) FROM public.provision_requests "
        "WHERE owner_ref = :owner_ref AND created_at > now() - interval '1 minute'",
        {"owner_ref": owner_ref}))


# --- ownership ------------------------------------------------------------------------------------------------


async def owner_of(db: Any, agent_id: str) -> Optional[str]:
    """The owner_ref of a provision-made agent, or None (operator-made, or no such agent)."""
    return await db.fetch_val("SELECT owner_ref FROM public.sandbox_agent_owners WHERE agent_id = :agent_id",
                              {"agent_id": agent_id})


# --- idempotency ----------------------------------------------------------------------------------------------


async def _stored(db: Any, owner_ref: str, op: str, idempotency_key: str) -> Optional[Dict[str, Any]]:
    row = await db.fetch_one(
        "SELECT agent_id, key_id, request_sha256 FROM public.provision_idempotency "
        "WHERE owner_ref = :owner_ref AND op = :op AND idempotency_key = :idempotency_key",
        {"owner_ref": owner_ref, "op": op, "idempotency_key": idempotency_key})
    return dict(row) if row is not None else None


def _repeat(stored: Dict[str, Any], fingerprint: str, *, key_id: Optional[int]) -> Made:
    """The answer to a repeated idempotency_key: the stored ids when the request is the same one, never a key."""
    if stored["request_sha256"] != fingerprint:
        raise StoreRefused("idempotency_key_reused")
    return Made(result="already_done", agent_id=stored["agent_id"],
                key_id=int(stored["key_id"]) if stored["key_id"] is not None else key_id)  # type: ignore[arg-type]


async def _record_idempotency(db: Any, *, owner_ref: str, op: str, idempotency_key: str, agent_id: str,
                              key_id: Optional[int], fingerprint: str) -> None:
    row = await db.fetch_one(
        "INSERT INTO public.provision_idempotency "
        "(owner_ref, op, idempotency_key, agent_id, key_id, request_sha256) "
        "VALUES (:owner_ref, :op, :idempotency_key, :agent_id, :key_id, :request_sha256) "
        "ON CONFLICT (owner_ref, op, idempotency_key) DO NOTHING RETURNING agent_id",
        {"owner_ref": owner_ref, "op": op, "idempotency_key": idempotency_key, "agent_id": agent_id,
         "key_id": key_id, "request_sha256": fingerprint})
    if row is None:
        # Not reachable under the owner lock (the record was looked up under it). If it ever is, nothing this
        # transaction made may commit without its record: roll it all back.
        raise StoreRefused("try_again")


# --- agent.create ---------------------------------------------------------------------------------------------


class _Collision(Exception):
    """The minted id names something that already exists: roll this try back and mint another."""


async def _insert_key(db: Any, agent_id: str, key: str) -> int:
    return int(await db.fetch_val(
        "INSERT INTO public.api_keys (agent_id, name, key_hash, key_prefix, status) "
        "VALUES (:agent_id, :name, :key_hash, :key_prefix, 'active') RETURNING id",
        {"agent_id": agent_id, "name": KEY_NAME, "key_hash": _key_hash(key), "key_prefix": key[:KEY_PREFIX_LENGTH]}))


async def _insert_agent(db: Any, *, agent_id: str, owner_ref: str, name: str, key: str) -> int:
    """The owner row, the agents row and the first key, for a FRESH id; :class:`_Collision` if anything already
    carries that id (the caller rolls the try back to its savepoint). Never adopts: an operator-made agent, an
    orphaned key, an issuer or a purchase under the id all count as taken."""
    taken = await db.fetch_val(
        "SELECT EXISTS (SELECT 1 FROM public.agents WHERE agent_id = :agent_id) "
        "OR EXISTS (SELECT 1 FROM public.api_keys WHERE agent_id = :agent_id) "
        "OR EXISTS (SELECT 1 FROM public.agent_identity_issuers WHERE agent_id = :agent_id) "
        "OR EXISTS (SELECT 1 FROM public.reap_agentic_purchases WHERE agent_id = :agent_id)",
        {"agent_id": agent_id})
    if taken:
        raise _Collision()
    owned = await db.fetch_val(
        "INSERT INTO public.sandbox_agent_owners (agent_id, owner_ref) VALUES (:agent_id, :owner_ref) "
        "ON CONFLICT DO NOTHING RETURNING agent_id",
        {"agent_id": agent_id, "owner_ref": owner_ref})
    if owned is None:
        raise _Collision()
    made = await db.fetch_val(
        "INSERT INTO public.agents (agent_id, agent_name, agent_type, description, api_key, api_key_hash, "
        "is_active, metadata) VALUES (:agent_id, :agent_name, 'basic', :description, :api_key, :api_key_hash, "
        "TRUE, CAST(:metadata AS json)) ON CONFLICT DO NOTHING RETURNING agent_id",
        {"agent_id": agent_id, "agent_name": name, "description": AGENT_DESCRIPTION,
         "api_key": redacted_agent_api_key(agent_id), "api_key_hash": _key_hash(key),
         "metadata": json.dumps({"registered_by": "sandbox_provision"})})
    if made is None:
        raise _Collision()
    return await _insert_key(db, agent_id, key)


async def create_agent(db: Any, *, owner_ref: str, name: str, idempotency_key: str,
                       refused_ids: Collection[str], mint_id: Optional[Callable[[], str]] = None,
                       mint: Optional[Callable[[], str]] = None) -> Made:
    """agent.create (design 4.1): under the owner lock, the idempotency record, the 3-agent limit, then a fresh
    id with its first key. The record is written in the same transaction as the agent."""
    mint_id = mint_agent_id if mint_id is None else mint_id
    mint = mint_key if mint is None else mint
    fingerprint = contract.request_fingerprint("agent.create")
    async with db.transaction():
        await _lock_owner(db, owner_ref)
        stored = await _stored(db, owner_ref, "agent.create", idempotency_key)
        if stored is not None:
            first_key = await db.fetch_val(
                "SELECT min(id) FROM public.api_keys WHERE agent_id = :agent_id", {"agent_id": stored["agent_id"]})
            return _repeat(stored, fingerprint, key_id=first_key)
        count = await db.fetch_val(
            "SELECT count(*) FROM public.sandbox_agent_owners WHERE owner_ref = :owner_ref", {"owner_ref": owner_ref})
        if int(count) >= contract.MAX_AGENTS_PER_OWNER:
            raise StoreRefused("too_many_agents")
        for _ in range(AGENT_ID_TRIES):
            agent_id = mint_id()
            if not contract.AGENT_ID_RE.match(agent_id) or agent_id in refused_ids:
                continue
            key = mint()
            if not contract.TEST_KEY_RE.match(key):
                raise StoreRefused("try_again")
            try:
                async with db.transaction():  # a savepoint: a collision undoes this try only
                    key_id = await _insert_agent(db, agent_id=agent_id, owner_ref=owner_ref, name=name, key=key)
            except _Collision:
                continue
            await _record_idempotency(db, owner_ref=owner_ref, op="agent.create", idempotency_key=idempotency_key,
                                      agent_id=agent_id, key_id=None, fingerprint=fingerprint)
            return Made(result="created", agent_id=agent_id, key_id=key_id, key=key, prefix=key[:KEY_PREFIX_LENGTH])
        raise StoreRefused("try_again")


# --- keys -----------------------------------------------------------------------------------------------------


async def create_key(db: Any, *, owner_ref: str, agent_id: str, idempotency_key: str,
                     mint: Optional[Callable[[], str]] = None) -> Made:
    """key.create: under the owner lock, the idempotency record, the 2-active-keys limit, then the key."""
    mint = mint_key if mint is None else mint
    fingerprint = contract.request_fingerprint("key.create", agent_id)
    async with db.transaction():
        await _lock_owner(db, owner_ref)
        stored = await _stored(db, owner_ref, "key.create", idempotency_key)
        if stored is not None:
            return _repeat(stored, fingerprint, key_id=None)
        active = await db.fetch_val(
            "SELECT count(*) FROM public.api_keys WHERE agent_id = :agent_id AND status = 'active'",
            {"agent_id": agent_id})
        if int(active) >= contract.MAX_ACTIVE_KEYS_PER_AGENT:
            raise StoreRefused("too_many_keys")
        key = mint()
        if not contract.TEST_KEY_RE.match(key):
            raise StoreRefused("try_again")
        key_id = await _insert_key(db, agent_id, key)
        await _record_idempotency(db, owner_ref=owner_ref, op="key.create", idempotency_key=idempotency_key,
                                  agent_id=agent_id, key_id=key_id, fingerprint=fingerprint)
    return Made(result="created", agent_id=agent_id, key_id=key_id, key=key, prefix=key[:KEY_PREFIX_LENGTH])


def _iso(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat()
    return None


async def list_keys(db: Any, agent_id: str) -> List[Dict[str, Any]]:
    """Every key of the agent, oldest first: id, the 10-character prefix, status and the two times. The
    timestamps are read as timestamptz in the session's zone, so a TIMESTAMP column reads as the instant it is."""
    rows = await db.fetch_all(
        "SELECT id, key_prefix, status, CAST(created_at AS timestamptz) AS created_at, "
        "CAST(last_used AS timestamptz) AS last_used FROM public.api_keys WHERE agent_id = :agent_id ORDER BY id",
        {"agent_id": agent_id})
    out = []
    for row in rows:
        d = dict(row)
        out.append({"key_id": int(d["id"]), "prefix": d["key_prefix"], "status": d["status"],
                    "created_at": _iso(d["created_at"]), "last_used": _iso(d["last_used"])})
    return out


async def revoke_key(db: Any, agent_id: str, key_id: int) -> bool:
    """key.revoke: True when the agent's key is now revoked (also when it already was), False when the agent
    has no such key."""
    row = await db.fetch_one(
        "UPDATE public.api_keys SET status = 'revoked' WHERE id = :key_id AND agent_id = :agent_id "
        "AND status = 'active' RETURNING id", {"key_id": key_id, "agent_id": agent_id})
    if row is not None:
        return True
    status = await db.fetch_val("SELECT status FROM public.api_keys WHERE id = :key_id AND agent_id = :agent_id",
                                {"key_id": key_id, "agent_id": agent_id})
    return status == "revoked"


# --- readiness ------------------------------------------------------------------------------------------------


async def readiness(db: Any, agent_id: str) -> Dict[str, bool]:
    """issuer_registered: an active issuer row. test_purchase_completed: a RAIL row (reap_agentic_purchases) in
    state 'completed', never the agent_purchases parent (design 4.1 [C9])."""
    row = await db.fetch_one(
        "SELECT EXISTS (SELECT 1 FROM public.agent_identity_issuers WHERE agent_id = :agent_id "
        "AND status = 'active') AS issuer_registered, "
        "EXISTS (SELECT 1 FROM public.reap_agentic_purchases WHERE agent_id = :agent_id "
        "AND state = 'completed') AS test_purchase_completed",
        {"agent_id": agent_id})
    d = dict(row)
    return {"issuer_registered": d["issuer_registered"] is True,
            "test_purchase_completed": d["test_purchase_completed"] is True}


# --- issuers --------------------------------------------------------------------------------------------------


async def put_issuer(db: Any, *, owner_ref: str, agent_id: str, reg: Any) -> int:
    """issuer.put's write, after the JWKS fetched: under the owner lock, the one-active-owner rule again, then
    the no-DDL upsert (db.agent_identity_issuers.upsert_issuer_rows). The partial unique index is the real guard
    across owners; its violation is answered issuer_taken."""
    try:
        async with db.transaction():
            await _lock_owner(db, owner_ref)
            holder = await issuers.find_active_owner_row(reg.issuer, db=db)
            if holder is not None and holder != agent_id:
                raise StoreRefused("issuer_taken")
            row = await issuers.upsert_issuer_rows(agent_id, reg, jwks_ok=True, db=db)
    except StoreRefused:
        raise
    except Exception as exc:  # noqa: BLE001
        if _is_unique_violation(exc):
            raise StoreRefused("issuer_taken") from None
        raise
    return int(row["id"])


def _is_unique_violation(exc: BaseException) -> bool:
    try:
        import asyncpg

        if isinstance(exc, asyncpg.UniqueViolationError):
            return True
    except ImportError:  # pragma: no cover
        pass
    return getattr(exc, "sqlstate", None) == "23505"
