"""
Agent Account Management - REBUILT from scratch
Simplified and adapted to actual database schema
"""

from fastapi import APIRouter, HTTPException, Depends, Request
from pydantic import BaseModel, EmailStr, field_validator
from typing import Dict, Optional, Tuple
from datetime import datetime, timedelta
import os
import secrets
import hashlib
import json
import time

from services.url_pilot_registry import reserved as url_agent
from db.agents import evict_agent_auth_cache, is_redacted_agent_api_key, redacted_agent_api_key
from db.auth_identity import upsert_membership
from db.database import database
from services.agent_registration_notify import notify_agent_registered
from services.signin_attempt_limit import proven
from services.signin_guard import sign_in_guarded
from utils.auth import verify_password, create_access_token, get_current_user
from utils.password_check import bcrypt_check, hash_in_thread

router = APIRouter(prefix="/agent/account", tags=["agent-account"])

# users.created_at is the database clock and a membership's timestamps the app's; a
# membership the registration wrote right after the users row must not read as older.
AGENT_LINK_CLOCK_SKEW = timedelta(seconds=60)


# ── Self-serve registration guardrails ────────────────────────────────────────
# POST /agent/account/register mints a live ak_live_* API key with no approval
# gate and no throttle (2026-08-08 agent-readability audit). Each key gets its
# own 100 rpm / 10k-daily quota, so unthrottled registration is quota
# multiplication: N registrations/minute = N*100 rpm of unmetered capacity.
# Two guardrails, both env-tunable so ops can act without a deploy:
#   * AGENT_SELF_SERVE_REGISTRATION_ENABLED (default ON — preserves today's
#     onboarding behavior; flipping it off is the kill switch).
#   * AGENT_REGISTRATION_PER_IP_HOURLY (default 5; 0 disables the throttle).
# In-memory per-instance store, same precedent as the review-media IP limiter.
_REGISTRATION_IP_LIMIT_STORE: Dict[str, Tuple[int, int]] = {}
_REGISTRATION_IP_LIMIT_MAX_KEYS = 10_000


#: The merchant scope a self-serve key starts with: NONE. `agents.allowed_merchants` NULL means
#: EVERY merchant (db/agents.py, AgentContext.can_access_merchant), so a key minted here with the
#: column left NULL could act for, and read data of, any merchant with no review at all. A new
#: self-serve agent gets an empty list instead, and staff grant merchants
#: (staff-only PUT /agents/{agent_id}, allowed_merchants). Existing rows, and what NULL means
#: for them, are not touched here.
SELF_SERVE_INITIAL_ALLOWED_MERCHANTS: Tuple[str, ...] = ()


def _self_serve_registration_enabled() -> bool:
    raw = (os.getenv("AGENT_SELF_SERVE_REGISTRATION_ENABLED") or "true").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _registration_hourly_limit() -> int:
    try:
        return max(0, int(os.getenv("AGENT_REGISTRATION_PER_IP_HOURLY") or "5"))
    except ValueError:
        return 5


def _registration_client_ip(request: Request) -> str:
    xff = (request.headers.get("x-forwarded-for") or "").strip()
    if xff:
        return xff.split(",")[0].strip() or "unknown"
    return (request.client.host if request.client else None) or "unknown"


def _check_registration_rate_limit(ip: str) -> bool:
    limit = _registration_hourly_limit()
    if limit == 0:
        return True
    window = int(time.time() // 3600)
    if len(_REGISTRATION_IP_LIMIT_STORE) > _REGISTRATION_IP_LIMIT_MAX_KEYS:
        # Bound memory against IP-cycling: drop entries from past windows.
        stale = [k for k, v in _REGISTRATION_IP_LIMIT_STORE.items() if v[0] != window]
        for k in stale:
            _REGISTRATION_IP_LIMIT_STORE.pop(k, None)
    prev = _REGISTRATION_IP_LIMIT_STORE.get(ip)
    if prev and prev[0] == window:
        if prev[1] >= limit:
            return False
        _REGISTRATION_IP_LIMIT_STORE[ip] = (window, prev[1] + 1)
        return True
    _REGISTRATION_IP_LIMIT_STORE[ip] = (window, 1)
    return True


def _validate_agent_password(value: str) -> str:
    if len(value) < 8:
        raise ValueError('Password must be at least 8 characters long')
    return value


def _normalize_email(email: str) -> str:
    return (email or "").strip().lower()


_REGISTRATION_NOTIFY_TASKS: set = set()


def _spawn_registration_notify(**kwargs) -> None:
    import asyncio

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(notify_agent_registered(**kwargs))
    _REGISTRATION_NOTIFY_TASKS.add(task)
    task.add_done_callback(_REGISTRATION_NOTIFY_TASKS.discard)


async def _sync_agent_auth_membership(
    *,
    email: str,
    agent_id: str,
    agent_name: Optional[str],
    password_hash: Optional[str] = None,
) -> Optional[dict]:
    try:
        return await upsert_membership(
            email=_normalize_email(email),
            membership_type="agent",
            role="agent",
            entity_id=str(agent_id),
            status="active",
            full_name=agent_name,
            password_hash=password_hash,
            credential_source="agent_account_password" if password_hash else None,
            source="agent_account_sync",
        )
    except Exception:
        return None


def _identity_id_from_membership(membership: Optional[dict], email: str) -> str:
    if membership:
        identity_id = membership.get("identity_id")
        if identity_id:
            return str(identity_id)
        identity = membership.get("identity")
        if isinstance(identity, dict) and identity.get("identity_id"):
            return str(identity["identity_id"])
    return f"legacy:{_normalize_email(email)}"


class KeyTableUnresolvedError(RuntimeError):
    """The auth key-table probe failed (not "resolved to legacy"): registration must not guess."""


async def _resolve_agent_key_table(*, for_write: bool = False) -> Optional[str]:
    """
    Which key table the AUTH path reads — the ONE resolver (db.agents._resolve_auth_key_table), so
    a registration writes to the same place authentication reads, including when ops pins
    AGENT_AUTH_KEY_TABLE (api_keys / agent_api_keys / legacy_only) as a rollback lever.

    `for_write=True` distinguishes "the probe errored" from "resolved to legacy": a write that
    guessed plaintext-vs-hash on a transient probe failure would either persist a plaintext key
    (the thing this module stopped doing) or mint an agent that cannot authenticate. Raise instead.
    """
    from db.agents import _resolve_auth_key_table, _AGENT_AUTH_KEY_TABLE_MODE, IS_POSTGRES

    if _AGENT_AUTH_KEY_TABLE_MODE == "legacy_only" or not IS_POSTGRES:
        return None
    if _AGENT_AUTH_KEY_TABLE_MODE in {"api_keys", "agent_api_keys"}:
        return _AGENT_AUTH_KEY_TABLE_MODE
    try:
        row = await database.fetch_one(
            """
            SELECT
              to_regclass('public.api_keys') AS api_keys_table,
              to_regclass('public.agent_api_keys') AS agent_api_keys_table
            """
        )
    except Exception as exc:
        if for_write:
            raise KeyTableUnresolvedError(f"auth key table probe failed: {type(exc).__name__}") from exc
        return None
    row_dict = dict(row or {})
    if row_dict.get("api_keys_table"):
        return "api_keys"
    if row_dict.get("agent_api_keys_table"):
        return "agent_api_keys"
    # Probe succeeded and found neither table: genuinely legacy.
    await _resolve_auth_key_table()  # keep db.agents' cache warm/consistent with what we just observed
    return None


async def _sync_new_agent_api_key(
    *,
    agent_id: str,
    api_key: str,
    api_key_hash: str,
    key_table: Optional[str] = None,
) -> str:
    """
    Ensure newly registered agent key is available on the active auth path.
    Returns one of: api_keys / agent_api_keys / legacy.
    `key_table` is passed by register (resolved ONCE, before the agents row was written) so the
    agents.api_key decision and the key-table insert cannot disagree.
    """
    if key_table is None:
        key_table = await _resolve_agent_key_table()

    if key_table == "api_keys":
        await database.execute(
            """
            INSERT INTO api_keys (agent_id, name, key_hash, key_prefix)
            VALUES (:agent_id, :name, :key_hash, :key_prefix)
            """,
            {
                "agent_id": agent_id,
                "name": "Primary Key",
                "key_hash": api_key_hash,
                "key_prefix": api_key[:10],
            },
        )
        return "api_keys"

    if key_table == "agent_api_keys":
        await database.execute(
            """
            INSERT INTO agent_api_keys (
                key_id,
                agent_id,
                key_hash,
                key_prefix,
                is_active,
                created_by,
                created_at
            )
            VALUES (
                :key_id,
                :agent_id,
                :key_hash,
                :key_prefix,
                TRUE,
                :created_by,
                NOW()
            )
            """,
            {
                "key_id": f"key_{secrets.token_hex(8)}",
                "agent_id": agent_id,
                "key_hash": api_key_hash,
                "key_prefix": api_key[:12] + "...",
                "created_by": "agent_signup",
            },
        )
        return "agent_api_keys"

    return "legacy"


async def _ensure_agent_api_key_on_auth_path(
    *,
    agent_id: str,
    api_key: str,
    api_key_hash: str,
) -> str:
    """
    Ensure a login-returned key is present on the current auth lookup path.
    This keeps `/agent/account/login` aligned with `/agent/v1/orders*` auth.
    """
    key_table = await _resolve_agent_key_table()

    if key_table == "api_keys":
        existing = await database.fetch_one(
            """
            SELECT id, status
            FROM api_keys
            WHERE key_hash = :key_hash
            LIMIT 1
            """,
            {"key_hash": api_key_hash},
        )

        if existing:
            existing_dict = dict(existing)
            if existing_dict.get("status") != "active":
                await database.execute(
                    """
                    UPDATE api_keys
                    SET agent_id = :agent_id,
                        name = :name,
                        key_prefix = :key_prefix,
                        status = 'active'
                    WHERE id = :id
                    """,
                    {
                        "id": existing_dict["id"],
                        "agent_id": agent_id,
                        "name": "Primary Key",
                        "key_prefix": api_key[:10],
                    },
                )
            return "api_keys"

        await database.execute(
            """
            INSERT INTO api_keys (agent_id, name, key_hash, key_prefix, status)
            VALUES (:agent_id, :name, :key_hash, :key_prefix, 'active')
            """,
            {
                "agent_id": agent_id,
                "name": "Primary Key",
                "key_hash": api_key_hash,
                "key_prefix": api_key[:10],
            },
        )
        return "api_keys"

    if key_table == "agent_api_keys":
        api_key_hash_md5 = hashlib.md5(api_key.encode("utf-8")).hexdigest()
        existing = await database.fetch_one(
            """
            SELECT key_id, COALESCE(is_active, TRUE) AS is_active
            FROM agent_api_keys
            WHERE key_hash = :key_hash_sha256 OR key_hash = :key_hash_md5
            ORDER BY CASE WHEN key_hash = :key_hash_sha256 THEN 0 ELSE 1 END
            LIMIT 1
            """,
            {
                "key_hash_sha256": api_key_hash,
                "key_hash_md5": api_key_hash_md5,
            },
        )

        if existing:
            existing_dict = dict(existing)
            if not bool(existing_dict.get("is_active", True)):
                await database.execute(
                    """
                    UPDATE agent_api_keys
                    SET agent_id = :agent_id,
                        key_prefix = :key_prefix,
                        is_active = TRUE
                    WHERE key_id = :key_id
                    """,
                    {
                        "key_id": existing_dict["key_id"],
                        "agent_id": agent_id,
                        "key_prefix": api_key[:12] + "...",
                    },
                )
            return "agent_api_keys"

        await database.execute(
            """
            INSERT INTO agent_api_keys (
                key_id,
                agent_id,
                key_hash,
                key_prefix,
                is_active,
                created_by,
                created_at
            )
            VALUES (
                :key_id,
                :agent_id,
                :key_hash,
                :key_prefix,
                TRUE,
                :created_by,
                NOW()
            )
            """,
            {
                "key_id": f"key_{secrets.token_hex(8)}",
                "agent_id": agent_id,
                "key_hash": api_key_hash,
                "key_prefix": api_key[:12] + "...",
                "created_by": "agent_login_sync",
            },
        )
        return "agent_api_keys"

    return "legacy"


class AgentNotFoundError(LookupError):
    """An agent-key operation named an agent_id with no agents row."""


class AgentKeyNotFoundError(LookupError):
    """A per-key operation named a key this agent does not have as an ACTIVE row."""


class MultiKeyUnsupportedError(RuntimeError):
    """Per-key operations need a hash key table; a legacy deployment has only agents.api_key."""


# ── Key-table rows ─────────────────────────────────────────────────────────────
# The two hash key tables auth can read (db.agents._lookup_agent_from_key_table) differ in shape:
#   api_keys:        id SERIAL (the key's public id), status 'active'/'revoked', name
#   agent_api_keys:  key_id 'key_<hex>' (public id), is_active, created_by, last_rotated_at
# Every write to either goes through the three functions below, so "which column means active"
# and "what gets hashed" are decided once. Per-key scopes / ip_whitelist / expires_at are NOT
# written: auth selects only the agents row and enforces none of them.


def _new_agent_api_key() -> Tuple[str, str]:
    api_key = f"ak_live_{secrets.token_hex(32)}"
    return api_key, hashlib.sha256(api_key.encode("utf-8")).hexdigest()


async def _insert_key_row(
    key_table: str, *, agent_id: str, api_key: str, key_hash: str, name: str, created_by: str
) -> str:
    """Insert an ACTIVE key row; returns its public id (api_keys.id / agent_api_keys.key_id)."""
    if key_table == "api_keys":
        row = await database.fetch_one(
            """
            INSERT INTO api_keys (agent_id, name, key_hash, key_prefix, status)
            VALUES (:agent_id, :name, :key_hash, :key_prefix, 'active')
            RETURNING id
            """,
            {"agent_id": agent_id, "name": name, "key_hash": key_hash, "key_prefix": api_key[:10]},
        )
        return str(row["id"])

    key_id = f"key_{secrets.token_hex(8)}"
    await database.execute(
        """
        INSERT INTO agent_api_keys (key_id, agent_id, key_hash, key_prefix, is_active, created_by, created_at)
        VALUES (:key_id, :agent_id, :key_hash, :key_prefix, TRUE, :created_by, NOW())
        """,
        {
            "key_id": key_id,
            "agent_id": agent_id,
            "key_hash": key_hash,
            "key_prefix": api_key[:12] + "...",
            "created_by": created_by,
        },
    )
    return key_id


_MAX_API_KEYS_ID = 2**31 - 1  # api_keys.id is SERIAL (int4)


async def _deactivate_key_rows(
    key_table: str, *, agent_id: str, key_id: Optional[str] = None, key_hash: Optional[str] = None
) -> list:
    """Retire the agent's ACTIVE key rows in key_table -- all of them, or only the one addressed by
    key_id, or only those holding key_hash. Returns the retired rows' key_hash values (RETURNING,
    because execute() gives no rowcount here); empty means nothing matched."""
    if key_table == "api_keys":
        where, values = "agent_id = :agent_id AND status = 'active'", {"agent_id": agent_id}
        if key_id is not None:
            raw = str(key_id)
            # isascii: str.isdigit() accepts "²", which int() rejects; the bound keeps an oversized id
            # a "no such key" instead of an int4 DataError (500).
            if not (raw.isascii() and raw.isdigit() and int(raw) <= _MAX_API_KEYS_ID):
                return []
            where, values = where + " AND id = :id", {**values, "id": int(raw)}
        if key_hash is not None:
            where, values = where + " AND key_hash = :key_hash", {**values, "key_hash": key_hash}
        rows = await database.fetch_all(
            f"UPDATE api_keys SET status = 'revoked' WHERE {where} RETURNING key_hash", values
        )
        return [dict(r)["key_hash"] for r in rows]

    where, values = "agent_id = :agent_id AND COALESCE(is_active, TRUE) = TRUE", {"agent_id": agent_id}
    if key_id is not None:
        where, values = where + " AND key_id = :key_id", {**values, "key_id": str(key_id)}
    if key_hash is not None:
        where, values = where + " AND key_hash = :key_hash", {**values, "key_hash": key_hash}
    rows = await database.fetch_all(
        f"UPDATE agent_api_keys SET is_active = FALSE, last_rotated_at = NOW() WHERE {where} RETURNING key_hash",
        values,
    )
    return [dict(r)["key_hash"] for r in rows]


async def _require_agent(agent_id: str) -> None:
    agent = await database.fetch_one(
        "SELECT agent_id FROM agents WHERE agent_id = :agent_id",
        {"agent_id": agent_id},
    )
    if not agent:
        raise AgentNotFoundError(agent_id)


async def _existing_key_tables() -> list:
    """Every hash key table that EXISTS, whichever one auth reads right now. A key left active in a
    table auth is not reading is dormant, not dead: moving AGENT_AUTH_KEY_TABLE (the rollback lever,
    including legacy_only and back) revives it. So retiring a key retires it in all of them.

    Called only on write paths: a failed probe raises KeyTableUnresolvedError (503, retry) rather
    than guessing "none". Off Postgres there are no key tables to find (to_regclass is Postgres-only).
    """
    from db.agents import IS_POSTGRES

    if not IS_POSTGRES:
        return []
    try:
        row = await database.fetch_one(
            """
            SELECT
              to_regclass('public.api_keys') AS api_keys_table,
              to_regclass('public.agent_api_keys') AS agent_api_keys_table
            """
        )
    except Exception as exc:
        raise KeyTableUnresolvedError(f"key table inventory failed: {type(exc).__name__}") from exc
    row = dict(row or {})
    return [t for t in ("api_keys", "agent_api_keys") if row.get(f"{t}_table")]


async def _retire_key_everywhere(agent_id: str, key_hashes: list, *, tables: list) -> None:
    """After a per-key retire: the same key's copies in the other key tables, and agents.api_key
    when it still holds that key in plaintext -- /agent/account/login re-activates a revoked row for
    any plaintext it finds there (_ensure_agent_api_key_on_auth_path). The plaintext is matched by
    sha256 AND md5: migration 008 stored md5(key) in agent_api_keys, and auth still accepts it."""
    for key_hash in key_hashes:
        for table in tables:
            await _deactivate_key_rows(table, agent_id=agent_id, key_hash=key_hash)
        await database.execute(
            """
            UPDATE agents
            SET api_key = :marker, updated_at = NOW()
            WHERE agent_id = :agent_id
              AND api_key NOT LIKE 'redacted:%'
              AND (
                encode(sha256(convert_to(api_key, 'UTF8')), 'hex') = :key_hash
                OR md5(api_key) = :key_hash
              )
            """,
            {"marker": redacted_agent_api_key(agent_id), "agent_id": agent_id, "key_hash": key_hash},
        )


async def reset_agent_primary_api_key(*, agent_id: str, created_by: str) -> Tuple[str, str]:
    """
    Replace an agent's API key: the ONE rotation path, shared by the agent portal
    (routes/agent_keys.py) and the employee portal (routes/employee_agent_mgmt.py).
    Returns (new plaintext key, key_sync_source); the plaintext is persisted only where auth reads
    it (agents.api_key, when auth resolves to no key table).

    A rotation must do all of the following, or it is not a rotation:
      - write the new key where AUTH reads it (the key table resolved exactly as register does);
      - revoke every previously active key for the agent in EVERY existing key table, whichever one
        auth reads right now (see _existing_key_tables), so no old key keeps working or can come back;
      - leave agents.api_key holding the redacted marker, never the plaintext -- except when auth
        reads that column itself (no key table, or AGENT_AUTH_KEY_TABLE=legacy_only);
      - evict this process's auth cache for the agent.
    The writes run in one transaction so a failure cannot leave the agent with no active key.
    """
    if url_agent(agent_id):
        raise AgentNotFoundError(agent_id)
    key_table = await _resolve_agent_key_table(for_write=True)
    await _require_agent(agent_id)
    key_tables = await _existing_key_tables()

    new_api_key, new_key_hash = _new_agent_api_key()
    stored_api_key = new_api_key if key_table is None else redacted_agent_api_key(agent_id)

    async with database.transaction():
        await database.execute(
            """
            UPDATE agents
            SET api_key = :api_key, api_key_hash = :api_key_hash, updated_at = NOW()
            WHERE agent_id = :agent_id
            """,
            {"api_key": stored_api_key, "api_key_hash": new_key_hash, "agent_id": agent_id},
        )
        for table in key_tables:
            await _deactivate_key_rows(table, agent_id=agent_id)
        if key_table is not None:
            await _insert_key_row(
                key_table,
                agent_id=agent_id,
                api_key=new_api_key,
                key_hash=new_key_hash,
                name="Primary Key (Rotated)",
                created_by=created_by,
            )

    evict_agent_auth_cache(agent_id)
    return new_api_key, key_table or "legacy"


# ── Per-key operations (employee portal) ──────────────────────────────────────


async def _per_key_table(agent_id: str) -> str:
    key_table = await _resolve_agent_key_table(for_write=True)
    if key_table is None:
        raise MultiKeyUnsupportedError("no hash key table: this deployment has one key per agent")
    await _require_agent(agent_id)
    return key_table


async def issue_additional_agent_key(*, agent_id: str, created_by: str) -> Tuple[str, str]:
    """Mint one more ACTIVE key for the agent, on the auth path. Returns (plaintext, key_id)."""
    if url_agent(agent_id):
        raise AgentNotFoundError(agent_id)
    key_table = await _per_key_table(agent_id)
    api_key, key_hash = _new_agent_api_key()
    key_id = await _insert_key_row(
        key_table, agent_id=agent_id, api_key=api_key, key_hash=key_hash, name="Additional Key", created_by=created_by
    )
    return api_key, key_id


async def revoke_agent_key(*, agent_id: str, key_id: str) -> None:
    """Retire one ACTIVE key, everywhere it can authenticate (_retire_key_everywhere);
    AgentKeyNotFoundError when the agent has no such active key."""
    key_table = await _per_key_table(agent_id)
    tables = await _existing_key_tables()
    async with database.transaction():
        retired = await _deactivate_key_rows(key_table, agent_id=agent_id, key_id=key_id)
        if not retired:
            raise AgentKeyNotFoundError(key_id)
        await _retire_key_everywhere(agent_id, retired, tables=tables)
    evict_agent_auth_cache(agent_id)


async def rotate_agent_key(*, agent_id: str, key_id: str, created_by: str) -> Tuple[str, str]:
    """Retire one ACTIVE key and mint its replacement in one transaction. Returns (plaintext, new key_id)."""
    if url_agent(agent_id):
        raise AgentNotFoundError(agent_id)
    key_table = await _per_key_table(agent_id)
    tables = await _existing_key_tables()
    api_key, key_hash = _new_agent_api_key()
    async with database.transaction():
        retired = await _deactivate_key_rows(key_table, agent_id=agent_id, key_id=key_id)
        if not retired:
            raise AgentKeyNotFoundError(key_id)
        await _retire_key_everywhere(agent_id, retired, tables=tables)
        new_key_id = await _insert_key_row(
            key_table, agent_id=agent_id, api_key=api_key, key_hash=key_hash, name="Rotated Key", created_by=created_by
        )
    evict_agent_auth_cache(agent_id)
    return api_key, new_key_id


async def list_agent_keys(agent_id: str, *, active_only: bool = False) -> list:
    """The agent's keys as auth sees them (the resolved key table), newest first, in the
    employee portal's shape. scopes / ip_whitelist are [] and expires_at None: not enforced."""
    key_table = await _resolve_agent_key_table()
    if key_table == "api_keys":
        rows = await database.fetch_all(
            f"""
            SELECT id::text AS key_id, key_prefix, (status = 'active') AS is_active,
                   created_at, last_used AS last_used_at, NULL AS last_rotated_at
            FROM api_keys
            WHERE agent_id = :agent_id {"AND status = 'active'" if active_only else ""}
            ORDER BY created_at DESC, id DESC
            """,
            {"agent_id": agent_id},
        )
    elif key_table == "agent_api_keys":
        rows = await database.fetch_all(
            f"""
            SELECT key_id, key_prefix, COALESCE(is_active, TRUE) AS is_active,
                   created_at, last_used_at, last_rotated_at
            FROM agent_api_keys
            WHERE agent_id = :agent_id {"AND COALESCE(is_active, TRUE) = TRUE" if active_only else ""}
            ORDER BY created_at DESC, id DESC
            """,
            {"agent_id": agent_id},
        )
    else:
        return []

    keys = []
    for row in rows:
        r = dict(row)
        keys.append({
            "key_id": r["key_id"],
            "key_prefix": r["key_prefix"],
            "scopes": [],
            "ip_whitelist": [],
            "is_active": bool(r["is_active"]),
            "created_at": str(r["created_at"]) if r.get("created_at") else None,
            "expires_at": None,
            "last_used_at": str(r["last_used_at"]) if r.get("last_used_at") else None,
            "last_rotated_at": str(r["last_rotated_at"]) if r.get("last_rotated_at") else None,
        })
    return keys


# ============================================================================
# Models
# ============================================================================

class AgentRegisterRequest(BaseModel):
    email: EmailStr
    password: str
    agent_name: str
    company: Optional[str] = None
    description: Optional[str] = None
    phone: Optional[str] = None
    
    @field_validator('password')
    @classmethod
    def validate_password(cls, value: str) -> str:
        return _validate_agent_password(value)

class AgentLoginRequest(BaseModel):
    email: EmailStr
    password: str

class AgentInfo(BaseModel):
    agent_id: str
    agent_name: str
    email: str
    company: str
    description: str
    status: str
    # [Phase 6.2] Agent tier (basic/premium)
    agent_type: str = "basic"

class AgentLoginResponse(BaseModel):
    success: bool
    token: str
    agent: AgentInfo
    # Always None: the API key is shown once at registration / key creation and is persisted
    # hash-only, so login has nothing to return. Kept in the model so older portal builds that
    # read `api_key` see a missing key (and fall back to /api-keys), not a schema error.
    api_key: Optional[str] = None

# ============================================================================
# Endpoints
# ============================================================================

@router.post("/register")
async def register_agent(data: AgentRegisterRequest, http_request: Request):
    """
    Register a new AI Agent
    Simplified to work with actual database schema
    """
    if not _self_serve_registration_enabled():
        raise HTTPException(
            status_code=403,
            detail="Self-serve agent registration is currently disabled. Contact support@pivota.cc.",
        )
    client_ip = _registration_client_ip(http_request)
    if not _check_registration_rate_limit(client_ip):
        raise HTTPException(
            status_code=429,
            detail="Too many registrations from this address; try again later.",
            headers={"Retry-After": "3600"},
        )

    agent_id: Optional[str] = None
    created_user_id = None
    email = _normalize_email(data.email)

    try:
        # 1. Check if user already exists
        existing_user = await database.fetch_one(
            "SELECT id FROM users WHERE LOWER(email) = LOWER(:email)",
            {"email": email}
        )
        
        if existing_user:
            raise HTTPException(status_code=400, detail="Email already registered")
        # Nothing here proves the mailbox, so an address that already names an agent
        # owner (a staff-created agent has no users row), a merchant contact or an
        # employee is refused: the users row created here would be what agent login
        # keys on. The owner resets the password from the portal instead.
        from routes.auth import EMAIL_ALREADY_REGISTERED_DETAIL, _email_claims_existing_tenant

        if await _email_claims_existing_tenant(email):
            raise HTTPException(status_code=400, detail=EMAIL_ALREADY_REGISTERED_DETAIL)

        # Decide WHERE the key will live BEFORE any row is written, so a failed probe leaves nothing
        # behind (a 503 with an orphaned users row would block the email from ever registering).
        key_table = await _resolve_agent_key_table(for_write=True)

        # 2. Create user account
        password_hash = await hash_in_thread(data.password)
        
        created_user_row = await database.fetch_one(
            """
            INSERT INTO users (email, password_hash, full_name, role, active)
            VALUES (:email, :password_hash, :full_name, :role, :active)
            RETURNING id
            """,
            {
                "email": email,
                "password_hash": password_hash,
                "full_name": data.agent_name,
                "role": "agent",
                "active": True
            }
        )
        created_user_id = dict(created_user_row).get("id") if created_user_row else None

        # 3. Generate agent_id and API key
        agent_id = f"agent_{secrets.token_hex(8)}"
        api_key_raw = secrets.token_bytes(32)
        api_key = f"ak_live_{api_key_raw.hex()}"
        api_key_hash = hashlib.sha256(api_key.encode("utf-8")).hexdigest()

        # The plaintext key is persisted ONLY when no hash key table exists (legacy deployments,
        # where agents.api_key is the auth lookup column). Everywhere else the column gets a
        # redacted per-agent marker and the key lives as a sha256 hash in the key table.
        stored_api_key = api_key if key_table is None else redacted_agent_api_key(agent_id)

        # 4. Create agent record - aligned with current agents table schema
        await database.execute(
            """
            INSERT INTO agents (
                agent_id,
                agent_name,
                owner_email,
                description,
                api_key,
                api_key_hash,
                allowed_merchants,
                is_active,
                created_at,
                updated_at
            )
            VALUES (
                :agent_id,
                :agent_name,
                :owner_email,
                :description,
                :api_key,
                :api_key_hash,
                :allowed_merchants,
                TRUE,
                NOW(),
                NOW()
            )
            """,
            {
                "agent_id": agent_id,
                "agent_name": data.agent_name,
                "owner_email": email,
                "description": data.description or "",
                "api_key": stored_api_key,
                "api_key_hash": api_key_hash,
                # JSON text: '[]' = no merchants (NULL would be ALL merchants).
                "allowed_merchants": json.dumps(list(SELF_SERVE_INITIAL_ALLOWED_MERCHANTS)),
            }
        )

        # 5. Persist key in the auth lookup table when hash-key auth is enabled.
        key_sync_source = await _sync_new_agent_api_key(
            agent_id=agent_id,
            api_key=api_key,
            api_key_hash=api_key_hash,
            key_table=key_table,
        )
        if (key_table is None) != (key_sync_source == "legacy"):
            # The two decisions must agree in BOTH directions: redacted column + no hash row is an
            # agent that can never authenticate; plaintext column + a hash row is the plaintext the
            # change exists to stop. Fail the registration rather than hand out a key in either state.
            raise RuntimeError("agent key storage decision diverged during registration")
        await _sync_agent_auth_membership(
            email=email,
            agent_id=agent_id,
            agent_name=data.agent_name,
            password_hash=password_hash,
        )

        print(f"✅ Agent created: {agent_id} for {email} (key sync: {key_sync_source})")
        # Fire-and-forget: a slow or dead webhook must never delay or fail the registration, and a
        # client disconnect mid-notify must never cancel the handler after the rows exist.
        _spawn_registration_notify(
            agent_id=agent_id,
            agent_name=data.agent_name,
            email=email,
            company=data.company,
            client_ip=client_ip,
            key_sync_source=key_sync_source,
        )

        return {
            "success": True,
            "message": "Agent account created successfully",
            "agent_id": agent_id,
            "api_key": api_key,
            "email": email,
            "important": "Save your API key now! It won't be shown again."
        }
        
    except HTTPException:
        raise
    except KeyTableUnresolvedError as e:
        # Nothing was written yet (the probe runs before the users/agents inserts' key decision);
        # tell the caller to retry rather than guess where the key should live.
        raise HTTPException(status_code=503, detail=f"Registration temporarily unavailable: {e}")
    except Exception as e:
        # If any step failed after partial writes, clean up created rows.
        if agent_id:
            try:
                await database.execute(
                    "DELETE FROM agents WHERE agent_id = :agent_id",
                    {"agent_id": agent_id},
                )
                print(f"🧹 Cleaned up agent record after failure: {agent_id}")
            except Exception:
                pass

        # Only the row THIS request created: two concurrent registrations for one email both pass
        # the existence check, and the loser's cleanup must not delete the winner's user row.
        if created_user_id:
            try:
                await database.execute(
                    "DELETE FROM users WHERE id = :id AND role = 'agent'",
                    {"id": created_user_id},
                )
                print("🧹 Cleaned up user account after failure")
            except Exception:
                pass
        
        import traceback
        print(f"❌ Agent registration error: {str(e)}")
        print(traceback.format_exc())
        raise HTTPException(
            status_code=500,
            detail=f"Registration failed: {str(e)}"
        )


async def _is_active_staff_account(user) -> bool:
    """Whether a non-agent users row is staff whose role an employee sync rewrote.

    users holds ONE role per email, and an employee-portal login or reset rewrites it
    to the employee role (routes/auth._sync_employee_auth_user), so an agent owner who
    is also staff stops being role='agent' while still owning the agent. That is the
    role rewrite admitted by role alone: the email must be a staff role AND an active
    employees row, both of which only admins set. Owning the agents row alone is NOT
    enough, because a merchant can move their own login email onto an unclaimed agent
    owner_email (PUT /merchant/profile) and would then log in as that agent.
    """
    from routes.auth import EMPLOYEE_AUTH_ROLES, _fetch_active_employee_identity

    role = (user["role"] or "").strip().lower()
    if role not in EMPLOYEE_AUTH_ROLES:
        return False
    return bool(await _fetch_active_employee_identity(user["email"]))


async def _holds_agent_membership(user, agent, *, clock_skew: timedelta = timedelta(0)) -> bool:
    """Whether this email holds an active agent membership for exactly this agent.

    auth_memberships is the model built for one email holding several portals, and only
    verified flows write an agent membership: agent registration/login, the
    password-verified agent->merchant conversion (which now keeps it), or an admin. A
    merchant who moved their login email onto an agent's owner_email gets none, so this
    admits the real owner of a converted account without reopening that takeover. A
    membership last written before this users row existed does not count: it belongs
    to a deleted account whose email was re-registered.

    Revocation: users.role alone no longer locks such an account out (admin_fix_merchant
    changing the role leaves memberships alone); set the agent membership inactive or
    users.active false.
    """
    from db.auth_identity import has_active_membership_for_entity

    try:
        user_created_at = user["created_at"]
    except (KeyError, IndexError, TypeError):
        user_created_at = None
    if user_created_at is None:
        # Without the row's age the membership cannot be shown to be this account's.
        return False
    return await has_active_membership_for_entity(
        email=user["email"],
        membership_type="agent",
        entity_id=agent["agent_id"],
        not_before=user_created_at - clock_skew,
    )


@router.post("/login", response_model=AgentLoginResponse)
async def login_agent_limited(data: AgentLoginRequest, request: Request):
    """Agent login"""
    return await sign_in_guarded(
        request, account=_normalize_email(data.email), password=data.password,
        sign_in=lambda attempt: login_agent(data, attempt))


async def login_agent(data: AgentLoginRequest, attempt=None):
    """The sign-in itself, uncounted: login_agent_limited is the route. One bcrypt for every address, real or not."""
    try:
        email = _normalize_email(data.email)
        # 1. Find user
        user = await database.fetch_one(
            "SELECT id, email, password_hash, full_name, role, active, created_at FROM users WHERE LOWER(email) = LOWER(:email)",
            {"email": email}
        )
        
        # 2. Verify password before saying anything about the account, so a wrong
        # password cannot learn its role or status, or whether there is one.
        if not await bcrypt_check(data.password, user["password_hash"] if user else None, verify_password):
            raise HTTPException(status_code=401, detail="Invalid email or password")
        proven(attempt)

        if not user["active"]:
            raise HTTPException(status_code=403, detail="Account is deactivated")

        # 3. Get the agent this login is linked to. An owner may have several agents
        # rows (staff can add one at the same owner_email); take the oldest one the
        # link holds for, not merely the oldest.
        agent_rows = [
            dict(r)
            for r in (
                await database.fetch_all(
                    """
                    SELECT agent_id, agent_name, owner_email, api_key, agent_type
                    FROM agents
                    WHERE LOWER(owner_email) = LOWER(:email)
                    ORDER BY created_at
                    """,
                    {"email": email},
                )
                or []
            )
        ]
        is_agent_role = user["role"] == "agent"
        staff_owner = (not is_agent_role) and bool(agent_rows) and await _is_active_staff_account(user)

        # role='agent' plus a matching owner_email is not proof the agent is this
        # account's: staff create agents whose owner_email has no users row, and
        # /api/auth/register used to let anyone create that row. The link is an
        # agent membership for this agent written after this users row existed,
        # which only the agent's own registration, a password reset (mailbox proof)
        # or an earlier linked login writes (a conversion keeps one, never makes one).
        agent = None
        for candidate in agent_rows:
            if staff_owner or await _holds_agent_membership(
                user,
                candidate,
                clock_skew=AGENT_LINK_CLOCK_SKEW if is_agent_role else timedelta(0),
            ):
                agent = candidate
                break

        if not is_agent_role and agent is None:
            raise HTTPException(status_code=403, detail="This login is for agents only")
        if not agent_rows:
            raise HTTPException(status_code=404, detail="Agent record not found")
        if agent is None:
            raise HTTPException(
                status_code=403,
                detail=(
                    "This agent is not linked to this login yet. Reset your password "
                    "from the developer portal to confirm the email and link it."
                ),
            )
        
        # databases.Record → plain dict for safe .get() usage
        agent_dict = dict(agent)

        # Legacy rows still carry the plaintext key in agents.api_key; make sure it is present on
        # the hash auth path so the portal's /agent/v1 calls keep working. Rows written after the
        # hash-only change hold a redacted marker and already have their hash row, so there is
        # nothing to backfill — and nothing to return.
        legacy_plaintext_key = agent_dict.get("api_key")
        if legacy_plaintext_key and not is_redacted_agent_api_key(legacy_plaintext_key):
            api_key_hash = hashlib.sha256(legacy_plaintext_key.encode("utf-8")).hexdigest()
            await _ensure_agent_api_key_on_auth_path(
                agent_id=agent_dict["agent_id"],
                api_key=legacy_plaintext_key,
                api_key_hash=api_key_hash,
            )

        # 4. Update last login
        await database.execute(
            "UPDATE users SET last_login = :last_login WHERE email = :email",
            {"last_login": datetime.utcnow(), "email": user["email"]}
        )
        agent_membership = await _sync_agent_auth_membership(
            email=user["email"],
            agent_id=agent_dict["agent_id"],
            agent_name=agent_dict.get("agent_name") or user["full_name"],
            password_hash=user["password_hash"],
        )
        identity_id = _identity_id_from_membership(agent_membership, user["email"])
        
        # 5. Create JWT token
        # Extend agent portal session to reduce unexpected logouts.
        # Other roles keep the default (24h) expiry from utils.auth.
        token = create_access_token(
            {
                "sub": identity_id,
                "identity_id": identity_id,
                "email": user["email"],  # Required by get_current_user
                "user_id": str(user["id"]),
                "role": "agent",
                "agent_id": agent["agent_id"],
                "membership_type": "agent",
                "membership_id": agent_membership.get("membership_id") if agent_membership else None,
                "aud": "agent-portal",
                "scope": "agent",
            },
            # Agent portal sessions: ~7 days
            expires_delta=timedelta(days=7),
        )
        
        # Get agent name safely
        agent_name = "Agent"  # Default
        try:
            if agent["agent_name"]:
                agent_name = agent["agent_name"]
        except (KeyError, TypeError):
            # Fallback to user's full name if available
            try:
                if user["full_name"]:
                    agent_name = user["full_name"]
            except (KeyError, TypeError):
                pass
        
        return AgentLoginResponse(
            success=True,
            token=token,
            agent={
                "agent_id": agent_dict["agent_id"],
                "agent_name": agent_name,
                "email": agent_dict["owner_email"],
                "company": "",
                "description": "",
                "status": "active",
                "agent_type": agent_dict.get("agent_type") or "basic",
            },
            api_key=None,
        )
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Login failed: {str(e)}"
        )
