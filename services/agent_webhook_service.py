from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional
from urllib.parse import urlparse

import httpx

from config.settings import resolve_public_api_base_url
from db.database import IS_POSTGRES, database
from db.schema_guard import guarded_statements, is_lock_timeout
from db.startup_ddl import execute_ddl
from services import webhook_delivery_gate, webhook_destination_guard


logger = logging.getLogger(__name__)

WEBHOOK_EVENT_CATALOG: List[Dict[str, Any]] = [
    {
        "event_type": "order.created",
        "category": "orders",
        "description": "A new order was created by the agent API.",
    },
    {
        "event_type": "order.payment_attempted",
        "category": "orders",
        "description": "A shopper reached the payment-attempt stage for an order.",
    },
    {
        "event_type": "order.payment_succeeded",
        "category": "orders",
        "description": "An order payment succeeded.",
    },
    {
        "event_type": "order.payment_failed",
        "category": "orders",
        "description": "An order payment failed.",
    },
    {
        "event_type": "order.completed",
        "category": "orders",
        "description": "An order completed successfully.",
    },
    {
        "event_type": "order.refunded",
        "category": "orders",
        "description": "An order refund was issued.",
    },
    {
        "event_type": "order.cancelled",
        "category": "orders",
        "description": "An order was cancelled.",
    },
    # Rail purchases (agent_purchases ledger, payment orchestration). Emitted durably by
    # services/payment_orchestration/purchase_events.py with a stable event id per event, so a
    # receiver de-duplicates retries on `id`. `data` is the unified purchase view, the same body as
    # GET /agent/v2/commerce/purchases/{id}.
    {
        "event_type": "purchase.action_required",
        "category": "purchases",
        "description": "The buyer must open a rail-hosted page (add a card, or approve the purchase).",
    },
    {
        "event_type": "purchase.completed",
        "category": "purchases",
        "description": "The merchant order was placed; carries the order reference.",
    },
    {
        "event_type": "purchase.failed",
        "category": "purchases",
        "description": "The purchase ended without an order that stands (failed, refused, or expired).",
    },
    {
        "event_type": "api.auth_failed",
        "category": "api",
        "description": "An authenticated agent request failed authorization.",
    },
    {
        "event_type": "api.rate_limited",
        "category": "api",
        "description": "A request was rate limited or quota blocked.",
    },
    {
        "event_type": "api.request_failed",
        "category": "api",
        "description": "A request returned an application or validation error.",
    },
]

DEFAULT_WEBHOOK_EVENTS = [item["event_type"] for item in WEBHOOK_EVENT_CATALOG]
TEST_EVENT_TYPE = "webhook.test"
ROTATION_IMMEDIATE = "immediate"
ROTATION_OVERLAP = "overlap"
SECRET_ROTATION_OVERLAP = timedelta(hours=24)

RETRY_DELAYS_SECONDS = (60, 300, 1800, 7200, 43200)
MAX_DELIVERY_ATTEMPTS = 6
RETRY_POLL_SECONDS = 30
DELIVERY_TIMEOUT_SECONDS = 10.0

_retry_worker_task: Optional[asyncio.Task] = None
_retry_worker_stop: Optional[asyncio.Event] = None


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _coerce_datetime(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
        except Exception:
            return None
    return None


def _db_datetime(value: Any) -> Optional[datetime]:
    coerced = _coerce_datetime(value)
    if not coerced:
        return None
    return coerced.astimezone(timezone.utc).replace(tzinfo=None)


def _db_now() -> datetime:
    now = _db_datetime(_utcnow())
    if now is None:
        raise RuntimeError("Failed to generate a database timestamp")
    return now


def _record_to_dict(value: Any) -> Dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, dict):
        return value
    try:
        return dict(value)
    except Exception:
        return {}


def _coerce_json(value: Any, fallback: Any) -> Any:
    if value is None:
        return fallback
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, str):
        try:
            return json.loads(value)
        except Exception:
            return fallback
    return fallback


def _normalize_events(events: Optional[Iterable[str]]) -> List[str]:
    if not events:
        return list(DEFAULT_WEBHOOK_EVENTS)
    normalized: List[str] = []
    allowed = set(DEFAULT_WEBHOOK_EVENTS)
    for item in events:
        event_type = str(item or "").strip()
        if event_type and event_type in allowed and event_type not in normalized:
            normalized.append(event_type)
    return normalized or list(DEFAULT_WEBHOOK_EVENTS)


def _generate_signing_secret() -> str:
    return f"whsec_{secrets.token_hex(24)}"


def _last4(value: Optional[str]) -> Optional[str]:
    token = str(value or "").strip()
    if not token:
        return None
    return token[-4:]


def _build_signature(secret: str, timestamp: str, raw_body: str) -> str:
    signed = f"{timestamp}.{raw_body}".encode("utf-8")
    digest = hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()
    return f"v1={digest}"


def _resolve_managed_receiver_base_url() -> str:
    value = resolve_public_api_base_url()
    parsed = urlparse(value)
    host = (parsed.hostname or "").strip().lower()
    if host in {"127.0.0.1", "0.0.0.0", "localhost"}:
        return "https://api.pivota.cc"
    return value


def get_managed_receiver_url(agent_id: str) -> str:
    base = _resolve_managed_receiver_base_url()
    return f"{base}/agents/{agent_id}/webhooks/managed-inbox"


def _normalize_destination_url(agent_id: str, destination_url: Optional[str]) -> Optional[str]:
    """Pin this agent's managed inbox to the host we serve it from TODAY, whatever host is stored.

    The stored config (and every delivery row) keeps the URL as it was written, so after the API
    host moved, a managed-inbox config still named the retired host and every send 404'd there.
    Read paths showed the rewritten URL while emit, test send and retry POSTed the stored one, so
    every place that resolves a send's destination must call this, not read the column raw."""
    raw = str(destination_url or "").strip()
    if not raw:
        return None

    managed_url = get_managed_receiver_url(agent_id)
    try:
        parsed = urlparse(raw)
        managed = urlparse(managed_url)
    except Exception:
        return raw

    if parsed.path == managed.path and parsed.path.endswith("/webhooks/managed-inbox"):
        return managed_url

    return raw


def _delivery_client_options(agent_id: str, destination_url: str) -> Dict[str, Any]:
    """Every destination an agent registered goes through the public-address transport. The one
    exception is this agent's own managed inbox, a URL built from our config, not the agent's."""
    if destination_url == get_managed_receiver_url(agent_id):
        return {}
    return {"transport": webhook_destination_guard.PublicDestinationTransport(), "trust_env": False}


def _build_event_payload(
    *,
    event_id: str,
    event_type: str,
    payload: Dict[str, Any],
    created_at: datetime,
) -> Dict[str, Any]:
    return {
        "id": event_id,
        "type": event_type,
        "created_at": created_at.isoformat(),
        "data": payload,
    }


def _is_retryable_status_code(status_code: Optional[int]) -> bool:
    if status_code is None:
        return True
    return status_code in {408, 429} or status_code >= 500


def _next_retry_at(attempt_count: int) -> Optional[datetime]:
    if attempt_count >= MAX_DELIVERY_ATTEMPTS:
        return None
    retry_index = attempt_count - 1
    if retry_index < 0:
        retry_index = 0
    if retry_index >= len(RETRY_DELAYS_SECONDS):
        return None
    return _utcnow() + timedelta(seconds=RETRY_DELAYS_SECONDS[retry_index])


_AGENT_WEBHOOK_DDL_READY = False

# Migration 292: when a signing secret was last shown in full (the first PUT that mints
# it, or a rotation). NULL = the current secret has never been shown to anyone, so
# nothing can be verifying against it and a rotation may replace it at once. Nullable,
# no default: a catalog-only change on Postgres 11+. On Postgres it runs as the last
# statement below, through guarded_statements (a lock-free catalog check first; the
# ALTER takes its lock only while the column is missing, under the heal lock_timeout,
# and a timeout defers it to a later call). SQLite (the hermetic test dialect, a fresh
# file per run) gets the column from the CREATE TABLE above. Only the first PUT that
# mints a secret, the rotation and the config read touch the column unconditionally; the
# emit and retry paths never name it, and the pending-secret activation (which they call)
# names it only once every statement here has run, so a deferred heal cannot break a
# delivery.
_ADD_SECRET_REVEALED_AT_PG = (
    "ALTER TABLE agent_webhook_configs ADD COLUMN IF NOT EXISTS secret_revealed_at TIMESTAMP"
)

# Index builds guarded on Postgres (db/schema_guard.guarded_statements). Bare,
# each took its table's SHARE lock BEFORE finding the index already there, with no
# lock_timeout, so every boot queued behind any open writer of the deliveries table
# and blocked every later writer behind it. One that cannot get its lock within
# the lock_timeout is deferred to a later call (see the ensure function below).
_AGENT_WEBHOOK_DDL_STATEMENTS = guarded_statements((
    """
    CREATE TABLE IF NOT EXISTS agent_webhook_configs (
        id SERIAL PRIMARY KEY,
        agent_id VARCHAR(255) NOT NULL UNIQUE,
        enabled BOOLEAN NOT NULL DEFAULT FALSE,
        destination_url TEXT,
        subscribed_events JSON NOT NULL DEFAULT '[]',
        signing_secret TEXT,
        pending_signing_secret TEXT,
        pending_secret_activates_at TIMESTAMP,
        secret_revealed_at TIMESTAMP,
        last_test_at TIMESTAMP,
        last_test_status VARCHAR(32),
        migration_source VARCHAR(128),
        created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS agent_webhook_deliveries (
        id SERIAL PRIMARY KEY,
        delivery_id VARCHAR(255) NOT NULL UNIQUE,
        agent_id VARCHAR(255) NOT NULL,
        event_id VARCHAR(255) NOT NULL,
        event_type VARCHAR(255) NOT NULL,
        status VARCHAR(32) NOT NULL,
        http_status INTEGER,
        attempt_count INTEGER NOT NULL DEFAULT 0,
        latency_ms INTEGER,
        created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
        delivered_at TIMESTAMP,
        next_retry_at TIMESTAMP,
        request_id VARCHAR(255),
        destination_url TEXT,
        payload JSON NOT NULL DEFAULT '{}',
        request_headers JSON NOT NULL DEFAULT '{}',
        response_body TEXT,
        last_error TEXT
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_agent_webhook_deliveries_agent_created
    ON agent_webhook_deliveries(agent_id, created_at DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_agent_webhook_deliveries_retry
    ON agent_webhook_deliveries(status, next_retry_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS agent_webhook_managed_inbox_events (
        id SERIAL PRIMARY KEY,
        delivery_id VARCHAR(255) NOT NULL UNIQUE,
        agent_id VARCHAR(255) NOT NULL,
        event_id VARCHAR(255),
        event_type VARCHAR(255),
        signature_valid BOOLEAN NOT NULL DEFAULT FALSE,
        received_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
        source_ip VARCHAR(255),
        user_agent TEXT,
        request_headers JSON NOT NULL DEFAULT '{}',
        payload JSON NOT NULL DEFAULT '{}',
        raw_body TEXT
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_agent_webhook_managed_inbox_agent_received
    ON agent_webhook_managed_inbox_events(agent_id, received_at DESC)
    """,
) + ((_ADD_SECRET_REVEALED_AT_PG,) if IS_POSTGRES else ()))


async def ensure_agent_webhook_tables() -> None:
    """
    Idempotent, memoized per process. Each statement is ``IF NOT EXISTS`` but
    that is not atomic across sessions: a concurrent instance/task that wins
    the CREATE makes this one fail with a pg_catalog unique violation
    (pg_type_typname_nsp_index). db.startup_ddl.execute_ddl classifies that
    as "already exists" so a lost race is success, not a boot crash.
    main.startup_event() additionally runs this under the startup advisory
    lock; lazy callers (routes, retry workers) hit the memo after that.
    """
    global _AGENT_WEBHOOK_DDL_READY
    if _AGENT_WEBHOOK_DDL_READY:
        return
    # A lock timeout (a guarded index build on a busy table) defers that build
    # to a later call instead of failing the boot, which calls this unguarded
    # by any try; nothing is memoized until every statement has run. Any other
    # failure raises as before.
    deferred = False
    for stmt in _AGENT_WEBHOOK_DDL_STATEMENTS:
        try:
            await execute_ddl(stmt, db=database)
        except Exception as exc:
            if not is_lock_timeout(exc):
                raise
            deferred = True
            logger.warning("webhook DDL deferred to a later call: %s", exc)
    if not deferred:
        _AGENT_WEBHOOK_DDL_READY = True


async def _sync_legacy_agent_webhook_url(agent_id: str, destination_url: Optional[str]) -> None:
    try:
        await database.execute(
            """
            UPDATE agents
            SET webhook_url = :destination_url
            WHERE agent_id = :agent_id
            """,
            {
                "agent_id": agent_id,
                "destination_url": destination_url.strip() if isinstance(destination_url, str) and destination_url.strip() else None,
            },
        )
    except Exception as exc:
        logger.warning("Failed to sync legacy agents.webhook_url for %s: %s", agent_id, exc)


async def _activate_pending_secret_if_due(agent_id: str) -> None:
    config = await database.fetch_one(
        """
        SELECT pending_signing_secret, pending_secret_activates_at
        FROM agent_webhook_configs
        WHERE agent_id = :agent_id
        """,
        {"agent_id": agent_id},
    )
    if not config:
        return
    activates_at = _coerce_datetime(config["pending_secret_activates_at"])
    pending_secret = str(config["pending_signing_secret"] or "").strip()
    if not pending_secret or not activates_at or activates_at > _utcnow():
        return
    # A pending secret came from a rotation, which showed it: once current, it counts as shown.
    # The stamp is written only once this process has run every webhook DDL statement (so the
    # 292 column exists); a deferred heal promotes the secret as before, without it, and never
    # breaks the emit / retry paths that call this.
    stamp = (
        "secret_revealed_at = COALESCE(secret_revealed_at, :updated_at),"
        if _AGENT_WEBHOOK_DDL_READY
        else ""
    )
    await database.execute(
        f"""
        UPDATE agent_webhook_configs
        SET signing_secret = :signing_secret,
            pending_signing_secret = NULL,
            pending_secret_activates_at = NULL,
            {stamp}
            updated_at = :updated_at
        WHERE agent_id = :agent_id
          AND pending_signing_secret = :signing_secret
        """,
        {
            "agent_id": agent_id,
            "signing_secret": pending_secret,
            "updated_at": _db_now(),
        },
    )


async def _get_or_create_raw_config(agent_id: str) -> Dict[str, Any]:
    await ensure_agent_webhook_tables()
    await _activate_pending_secret_if_due(agent_id)

    row = await database.fetch_one(
        """
        SELECT *
        FROM agent_webhook_configs
        WHERE agent_id = :agent_id
        """,
        {"agent_id": agent_id},
    )
    if row:
        return dict(row)

    legacy = await database.fetch_one(
        """
        SELECT webhook_url
        FROM agents
        WHERE agent_id = :agent_id
        LIMIT 1
        """,
        {"agent_id": agent_id},
    )
    legacy_url = str(_record_to_dict(legacy).get("webhook_url") or "").strip()
    if legacy_url:
        secret = _generate_signing_secret()
        now = _db_now()
        await database.execute(
            """
            INSERT INTO agent_webhook_configs (
                agent_id,
                enabled,
                destination_url,
                subscribed_events,
                signing_secret,
                migration_source,
                created_at,
                updated_at
            )
            VALUES (
                :agent_id,
                :enabled,
                :destination_url,
                :subscribed_events,
                :signing_secret,
                :migration_source,
                :created_at,
                :updated_at
            )
            """,
            {
                "agent_id": agent_id,
                "enabled": True,
                "destination_url": legacy_url,
                "subscribed_events": json.dumps(DEFAULT_WEBHOOK_EVENTS),
                "signing_secret": secret,
                "migration_source": "agents.webhook_url",
                "created_at": now,
                "updated_at": now,
            },
        )
        row = await database.fetch_one(
            """
            SELECT *
            FROM agent_webhook_configs
            WHERE agent_id = :agent_id
            """,
            {"agent_id": agent_id},
        )
        if row:
            return dict(row)

    return {
        "agent_id": agent_id,
        "enabled": False,
        "destination_url": None,
        "subscribed_events": list(DEFAULT_WEBHOOK_EVENTS),
        "signing_secret": None,
        "pending_signing_secret": None,
        "pending_secret_activates_at": None,
        "last_test_at": None,
        "last_test_status": None,
        "migration_source": None,
        "created_at": None,
        "updated_at": None,
    }


async def get_delivery_summary(agent_id: str) -> Dict[str, Any]:
    await ensure_agent_webhook_tables()
    since = _db_datetime(_utcnow() - timedelta(hours=24))
    row = await database.fetch_one(
        """
        SELECT
            COUNT(*)::int AS total,
            SUM(CASE WHEN status = 'delivered' THEN 1 ELSE 0 END)::int AS succeeded,
            SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END)::int AS failed,
            SUM(CASE WHEN status = 'retrying' THEN 1 ELSE 0 END)::int AS retrying,
            MAX(created_at) AS last_delivery_at
        FROM agent_webhook_deliveries
        WHERE agent_id = :agent_id
          AND created_at >= :since
        """,
        {"agent_id": agent_id, "since": since},
    )
    row_data = _record_to_dict(row)
    total = int(row_data.get("total") or 0)
    succeeded = int(row_data.get("succeeded") or 0)
    failed = int(row_data.get("failed") or 0)
    retrying = int(row_data.get("retrying") or 0)
    success_rate = round((succeeded / total) * 100, 2) if total > 0 else 0.0
    last_delivery_at = _coerce_datetime(row_data.get("last_delivery_at"))
    return {
        "total": total,
        "succeeded": succeeded,
        "failed": failed,
        "retrying": retrying,
        "success_rate": success_rate,
        "last_delivery_at": last_delivery_at.isoformat() if last_delivery_at else None,
    }


def _rotation_activation(current_secret: Optional[str], revealed_at: Any, pending_secret: Optional[str]) -> str:
    """What an automatic rotation does now (mirrors _AUTO_IMMEDIATE_CONDITION). A secret nobody
    has seen cannot be verifying anything: replace it at once. A shown one, or a pending one
    (it came from a rotation, so it was shown), keeps the 24 h overlap."""
    if current_secret and (revealed_at or pending_secret):
        return ROTATION_OVERLAP
    return ROTATION_IMMEDIATE


async def get_webhook_config(agent_id: str) -> Dict[str, Any]:
    config = await _get_or_create_raw_config(agent_id)
    summary = await get_delivery_summary(agent_id)
    managed_receiver_url = get_managed_receiver_url(agent_id)
    destination_url = _normalize_destination_url(agent_id, config.get("destination_url"))
    current_secret = str(config.get("signing_secret") or "").strip() or None
    pending_secret = str(config.get("pending_signing_secret") or "").strip() or None
    pending_activates_at = _coerce_datetime(config.get("pending_secret_activates_at"))
    revealed_at = _coerce_datetime(config.get("secret_revealed_at"))
    return {
        "enabled": bool(config.get("enabled") and destination_url),
        "destination_url": destination_url,
        "managed_receiver_url": managed_receiver_url,
        "subscribed_events": _normalize_events(_coerce_json(config.get("subscribed_events"), [])),
        "signing_secret_last4": _last4(current_secret),
        "pending_signing_secret_last4": _last4(pending_secret),
        "pending_secret_activates_at": pending_activates_at.isoformat() if pending_activates_at else None,
        # When a signing secret was last shown in full; null = the current one never was.
        "secret_revealed_at": revealed_at.isoformat() if revealed_at else None,
        # What POST .../signing-secret/rotate will do now: "immediate" (the current secret was
        # never shown, so the new one signs at once) or "overlap" (the new one is pending 24 h).
        "rotation_activation": _rotation_activation(current_secret, revealed_at, pending_secret),
        "last_test_at": (_coerce_datetime(config.get("last_test_at")) or None).isoformat() if _coerce_datetime(config.get("last_test_at")) else None,
        "last_test_status": config.get("last_test_status"),
        "delivery_summary_24h": summary,
        "migration_source": config.get("migration_source"),
    }


async def update_webhook_config(
    agent_id: str,
    *,
    enabled: bool,
    destination_url: Optional[str],
    subscribed_events: Optional[Iterable[str]],
) -> Dict[str, Any]:
    current = await _get_or_create_raw_config(agent_id)
    now = _db_now()
    next_url = _normalize_destination_url(agent_id, destination_url)
    stored_url = str(current.get("destination_url") or "").strip() or None
    if next_url and next_url != stored_url and next_url != get_managed_receiver_url(agent_id):
        # A NEW URL must look public (DestinationRejected is a ValueError: the route answers 400).
        # An unchanged stored one is not re-judged here; the send-time transport guards it.
        next_url = webhook_destination_guard.check_destination_url(next_url)
    next_enabled = bool(enabled and next_url)
    next_events = _normalize_events(subscribed_events)
    # Only a config with no secret yet gets one here, and this PUT then shows it in full, once.
    # The stamp lands in the same statement as the secret, and only where that statement is the
    # one that stores it (signing_secret was still NULL), so a concurrent mint keeps its own
    # secret and this call shows nothing.
    existing_secret = str(current.get("signing_secret") or "").strip() or None
    minted_secret = None if existing_secret else _generate_signing_secret()

    if current.get("created_at") is None:
        await database.execute(
            """
            INSERT INTO agent_webhook_configs (
                agent_id,
                enabled,
                destination_url,
                subscribed_events,
                signing_secret,
                secret_revealed_at,
                migration_source,
                created_at,
                updated_at
            )
            VALUES (
                :agent_id,
                :enabled,
                :destination_url,
                :subscribed_events,
                :signing_secret,
                :secret_revealed_at,
                :migration_source,
                :created_at,
                :updated_at
            )
            ON CONFLICT (agent_id) DO UPDATE
            SET enabled = EXCLUDED.enabled,
                destination_url = EXCLUDED.destination_url,
                subscribed_events = EXCLUDED.subscribed_events,
                secret_revealed_at = CASE
                    WHEN agent_webhook_configs.signing_secret IS NULL THEN EXCLUDED.secret_revealed_at
                    ELSE agent_webhook_configs.secret_revealed_at
                END,
                signing_secret = COALESCE(agent_webhook_configs.signing_secret, EXCLUDED.signing_secret),
                updated_at = EXCLUDED.updated_at
            """,
            {
                "agent_id": agent_id,
                "enabled": next_enabled,
                "destination_url": next_url,
                "subscribed_events": json.dumps(next_events),
                "signing_secret": minted_secret,
                "secret_revealed_at": now if minted_secret else None,
                "migration_source": current.get("migration_source"),
                "created_at": now,
                "updated_at": now,
            },
        )
    elif minted_secret:
        await database.execute(
            """
            UPDATE agent_webhook_configs
            SET enabled = :enabled,
                destination_url = :destination_url,
                subscribed_events = :subscribed_events,
                secret_revealed_at = CASE
                    WHEN signing_secret IS NULL THEN :secret_revealed_at
                    ELSE secret_revealed_at
                END,
                signing_secret = COALESCE(signing_secret, :signing_secret),
                updated_at = :updated_at
            WHERE agent_id = :agent_id
            """,
            {
                "agent_id": agent_id,
                "enabled": next_enabled,
                "destination_url": next_url,
                "subscribed_events": json.dumps(next_events),
                "signing_secret": minted_secret,
                "secret_revealed_at": now,
                "updated_at": now,
            },
        )
    else:
        await database.execute(
            """
            UPDATE agent_webhook_configs
            SET enabled = :enabled,
                destination_url = :destination_url,
                subscribed_events = :subscribed_events,
                updated_at = :updated_at
            WHERE agent_id = :agent_id
            """,
            {
                "agent_id": agent_id,
                "enabled": next_enabled,
                "destination_url": next_url,
                "subscribed_events": json.dumps(next_events),
                "updated_at": now,
            },
        )

    await _sync_legacy_agent_webhook_url(agent_id, next_url)
    revealed = bool(minted_secret) and await _stored_signing_secret(agent_id) == minted_secret
    if not revealed:
        return await get_webhook_config(agent_id)
    # The row now says this secret was shown, so this response must carry it: a failure while
    # building the full config view still returns the secret, in a minimal config.
    try:
        config = await get_webhook_config(agent_id)
    except Exception as exc:  # noqa: BLE001 - the secret must not be lost; logged without it
        logger.warning(
            "webhook config view failed after minting agent_id=%s error_type=%s",
            agent_id,
            type(exc).__name__,
        )
        config = {
            "enabled": next_enabled,
            "destination_url": next_url,
            "managed_receiver_url": get_managed_receiver_url(agent_id),
            "subscribed_events": next_events,
            "signing_secret_last4": _last4(minted_secret),
            "pending_signing_secret_last4": None,
            "pending_secret_activates_at": None,
            "secret_revealed_at": _coerce_datetime(now).isoformat(),
            "rotation_activation": ROTATION_OVERLAP,
            "partial": True,
        }
    # Present ONLY on the response of the PUT that created the secret; no other response, list,
    # audit row or log line ever carries it.
    config["signing_secret"] = minted_secret
    return config


async def _stored_secrets(agent_id: str) -> Dict[str, Optional[str]]:
    row = _record_to_dict(
        await database.fetch_one(
            "SELECT signing_secret, pending_signing_secret FROM agent_webhook_configs WHERE agent_id = :agent_id",
            {"agent_id": agent_id},
        )
    )
    return {
        "signing_secret": str(row.get("signing_secret") or "").strip() or None,
        "pending_signing_secret": str(row.get("pending_signing_secret") or "").strip() or None,
    }


async def _stored_signing_secret(agent_id: str) -> Optional[str]:
    return (await _stored_secrets(agent_id))["signing_secret"]


def list_webhook_events_catalog() -> Dict[str, Any]:
    return {
        "status": "success",
        "events": [
            *WEBHOOK_EVENT_CATALOG,
            {
                "event_type": TEST_EVENT_TYPE,
                "category": "testing",
                "description": "Manual test delivery issued from the developer portal.",
            },
        ],
    }


def _headers_to_dict(headers: Any) -> Dict[str, str]:
    lowered: Dict[str, str] = {}
    if not headers:
        return lowered
    for key, value in headers.items():
        lowered[str(key).lower()] = str(value)
    return lowered


def _parse_json_body(raw_body: str) -> Dict[str, Any]:
    if not raw_body.strip():
        return {}
    try:
        parsed = json.loads(raw_body)
        return parsed if isinstance(parsed, dict) else {"data": parsed}
    except Exception:
        return {}


def _extract_signing_secrets(config: Dict[str, Any]) -> List[str]:
    secrets_to_try: List[str] = []
    current_secret = str(config.get("signing_secret") or "").strip()
    pending_secret = str(config.get("pending_signing_secret") or "").strip()
    if current_secret:
        secrets_to_try.append(current_secret)
    if pending_secret and pending_secret not in secrets_to_try:
        secrets_to_try.append(pending_secret)
    return secrets_to_try


async def receive_managed_inbox_delivery(
    agent_id: str,
    *,
    raw_body: str,
    headers: Any,
    source_ip: Optional[str] = None,
    user_agent: Optional[str] = None,
) -> Dict[str, Any]:
    await ensure_agent_webhook_tables()
    config = await _get_or_create_raw_config(agent_id)

    header_map = _headers_to_dict(headers)
    delivery_id = header_map.get("x-pivota-delivery") or f"managed_{uuid.uuid4().hex[:24]}"
    event_type = header_map.get("x-pivota-event") or "unknown"
    timestamp = header_map.get("x-pivota-timestamp")
    signature = header_map.get("x-pivota-signature")
    payload = _parse_json_body(raw_body)
    event_id = str(payload.get("id") or "").strip() or None

    if not timestamp or not signature:
        raise ValueError("Missing webhook signature headers.")

    valid_signature = False
    for signing_secret in _extract_signing_secrets(config):
        expected = _build_signature(signing_secret, timestamp, raw_body)
        if hmac.compare_digest(expected, signature):
            valid_signature = True
            break

    await database.execute(
        """
        INSERT INTO agent_webhook_managed_inbox_events (
            delivery_id,
            agent_id,
            event_id,
            event_type,
            signature_valid,
            received_at,
            source_ip,
            user_agent,
            request_headers,
            payload,
            raw_body
        )
        VALUES (
            :delivery_id,
            :agent_id,
            :event_id,
            :event_type,
            :signature_valid,
            :received_at,
            :source_ip,
            :user_agent,
            :request_headers,
            :payload,
            :raw_body
        )
        ON CONFLICT (delivery_id) DO UPDATE
        SET signature_valid = EXCLUDED.signature_valid,
            received_at = EXCLUDED.received_at,
            source_ip = EXCLUDED.source_ip,
            user_agent = EXCLUDED.user_agent,
            request_headers = EXCLUDED.request_headers,
            payload = EXCLUDED.payload,
            raw_body = EXCLUDED.raw_body
        """,
        {
            "delivery_id": delivery_id,
            "agent_id": agent_id,
            "event_id": event_id,
            "event_type": event_type,
            "signature_valid": valid_signature,
            "received_at": _db_now(),
            "source_ip": source_ip,
            "user_agent": user_agent,
            "request_headers": json.dumps(header_map),
            "payload": json.dumps(payload),
            "raw_body": raw_body,
        },
    )

    if not valid_signature:
        raise PermissionError("Invalid webhook signature.")

    return {
        "delivery_id": delivery_id,
        "event_id": event_id,
        "event_type": event_type,
        "signature_valid": True,
        "managed_receiver_url": get_managed_receiver_url(agent_id),
    }


async def _persist_delivery_attempt(
    *,
    delivery_id: str,
    agent_id: str,
    event_id: str,
    event_type: str,
    status: str,
    http_status: Optional[int],
    attempt_count: int,
    latency_ms: Optional[int],
    created_at: datetime,
    delivered_at: Optional[datetime],
    next_retry_at: Optional[datetime],
    request_id: Optional[str],
    destination_url: Optional[str],
    payload: Dict[str, Any],
    request_headers: Dict[str, Any],
    response_body: Optional[str],
    last_error: Optional[str],
) -> None:
    existing = await database.fetch_val(
        """
        SELECT COUNT(*) FROM agent_webhook_deliveries WHERE delivery_id = :delivery_id
        """,
        {"delivery_id": delivery_id},
    )
    params = {
        "delivery_id": delivery_id,
        "agent_id": agent_id,
        "event_id": event_id,
        "event_type": event_type,
        "status": status,
        "http_status": http_status,
        "attempt_count": attempt_count,
        "latency_ms": latency_ms,
        "created_at": _db_datetime(created_at),
        "delivered_at": _db_datetime(delivered_at),
        "next_retry_at": _db_datetime(next_retry_at),
        "request_id": request_id,
        "destination_url": destination_url,
        "payload": json.dumps(payload),
        "request_headers": json.dumps(request_headers),
        "response_body": response_body,
        "last_error": last_error,
    }
    if existing:
        update_params = {
            key: params[key]
            for key in (
                "delivery_id",
                "status",
                "http_status",
                "attempt_count",
                "latency_ms",
                "delivered_at",
                "next_retry_at",
                "request_id",
                "destination_url",
                "payload",
                "request_headers",
                "response_body",
                "last_error",
            )
        }
        await database.execute(
            """
            UPDATE agent_webhook_deliveries
            SET status = :status,
                http_status = :http_status,
                attempt_count = :attempt_count,
                latency_ms = :latency_ms,
                delivered_at = :delivered_at,
                next_retry_at = :next_retry_at,
                request_id = :request_id,
                destination_url = :destination_url,
                payload = :payload,
                request_headers = :request_headers,
                response_body = :response_body,
                last_error = :last_error
            WHERE delivery_id = :delivery_id
            """,
            update_params,
        )
    else:
        await database.execute(
            """
            INSERT INTO agent_webhook_deliveries (
                delivery_id,
                agent_id,
                event_id,
                event_type,
                status,
                http_status,
                attempt_count,
                latency_ms,
                created_at,
                delivered_at,
                next_retry_at,
                request_id,
                destination_url,
                payload,
                request_headers,
                response_body,
                last_error
            )
            VALUES (
                :delivery_id,
                :agent_id,
                :event_id,
                :event_type,
                :status,
                :http_status,
                :attempt_count,
                :latency_ms,
                :created_at,
                :delivered_at,
                :next_retry_at,
                :request_id,
                :destination_url,
                :payload,
                :request_headers,
                :response_body,
                :last_error
            )
            """,
            params,
        )


async def _attempt_delivery(
    *,
    agent_id: str,
    event_type: str,
    payload: Dict[str, Any],
    destination_url: str,
    signing_secret: str,
    request_id: Optional[str],
    delivery_id: Optional[str] = None,
    event_id: Optional[str] = None,
    prior_attempts: int = 0,
    created_at: Optional[datetime] = None,
) -> Dict[str, Any]:
    if not webhook_delivery_gate.delivery_enabled():
        # The one place this service POSTs, so emit, per-row retry, test send and the retry loop
        # all stop here outside production. No HTTP, no row; a retrying row stays as it was.
        return webhook_delivery_gate.skipped_result(event_type=event_type, delivery_id=delivery_id)
    delivery_id = delivery_id or f"whd_{uuid.uuid4().hex[:24]}"
    event_id = event_id or f"evt_{uuid.uuid4().hex[:24]}"
    created_at = created_at or _utcnow()
    timestamp = str(int(created_at.timestamp()))
    event_payload = _build_event_payload(
        event_id=event_id,
        event_type=event_type,
        payload=payload,
        created_at=created_at,
    )
    raw_body = json.dumps(event_payload, separators=(",", ":"), sort_keys=True)
    headers = {
        "Content-Type": "application/json",
        "X-Pivota-Event": event_type,
        "X-Pivota-Delivery": delivery_id,
        "X-Pivota-Timestamp": timestamp,
        "X-Pivota-Signature": _build_signature(signing_secret, timestamp, raw_body),
    }

    attempt_count = prior_attempts + 1
    http_status: Optional[int] = None
    latency_ms: Optional[int] = None
    response_body: Optional[str] = None
    delivered_at: Optional[datetime] = None
    last_error: Optional[str] = None
    status = "failed"
    next_retry_at: Optional[datetime] = None

    started = _utcnow()
    try:
        async with httpx.AsyncClient(
            timeout=DELIVERY_TIMEOUT_SECONDS,
            follow_redirects=False,
            **_delivery_client_options(agent_id, destination_url),
        ) as client:
            response = await client.post(destination_url, content=raw_body, headers=headers)
        latency_ms = int((_utcnow() - started).total_seconds() * 1000)
        http_status = response.status_code
        response_body = response.text[:4000]
        if 200 <= response.status_code < 300:
            status = "delivered"
            delivered_at = _utcnow()
        elif _is_retryable_status_code(response.status_code) and attempt_count < MAX_DELIVERY_ATTEMPTS:
            status = "retrying"
            next_retry_at = _next_retry_at(attempt_count)
            last_error = f"Webhook destination returned HTTP {response.status_code}"
        else:
            status = "failed"
            last_error = f"Webhook destination returned HTTP {response.status_code}"
    except webhook_destination_guard.DestinationBlocked as exc:
        # Terminal: a non-public destination stays non-public, so a retry only repeats the refusal.
        latency_ms = int((_utcnow() - started).total_seconds() * 1000)
        status = "failed"
        last_error = f"Webhook destination blocked: {exc}"
    except Exception as exc:
        latency_ms = int((_utcnow() - started).total_seconds() * 1000)
        last_error = str(exc)
        if attempt_count < MAX_DELIVERY_ATTEMPTS:
            status = "retrying"
            next_retry_at = _next_retry_at(attempt_count)
        else:
            status = "failed"

    await _persist_delivery_attempt(
        delivery_id=delivery_id,
        agent_id=agent_id,
        event_id=event_id,
        event_type=event_type,
        status=status,
        http_status=http_status,
        attempt_count=attempt_count,
        latency_ms=latency_ms,
        created_at=created_at,
        delivered_at=delivered_at,
        next_retry_at=next_retry_at,
        request_id=request_id,
        destination_url=destination_url,
        payload=event_payload,
        request_headers=headers,
        response_body=response_body,
        last_error=last_error,
    )
    return {
        "delivery_id": delivery_id,
        "event_id": event_id,
        "event_type": event_type,
        "status": status,
        "http_status": http_status,
        "attempt_count": attempt_count,
        "latency_ms": latency_ms,
        "created_at": created_at.isoformat(),
        "delivered_at": delivered_at.isoformat() if delivered_at else None,
        "next_retry_at": next_retry_at.isoformat() if next_retry_at else None,
        "request_id": request_id,
        "last_error": last_error,
    }


async def emit_agent_webhook_event(
    agent_id: str,
    *,
    event_type: str,
    payload: Dict[str, Any],
    request_id: Optional[str] = None,
    event_id: Optional[str] = None,
) -> Dict[str, Any]:
    """`event_id`, when given, is the caller's stored id for this event; every delivery of it then
    carries the same `id`, so a receiver can de-duplicate. Omitted, a fresh id is minted per call."""
    config = await _get_or_create_raw_config(agent_id)
    destination_url = _normalize_destination_url(agent_id, config.get("destination_url")) or ""
    enabled = bool(config.get("enabled") and destination_url)
    subscribed_events = _normalize_events(_coerce_json(config.get("subscribed_events"), []))
    if event_type != TEST_EVENT_TYPE and event_type not in subscribed_events:
        return {
            "status": "skipped",
            "reason": "event_not_subscribed",
            "event_type": event_type,
        }

    if not enabled:
        return {
            "status": "skipped",
            "reason": "webhook_not_configured",
            "event_type": event_type,
        }

    signing_secret = str(config.get("signing_secret") or "").strip()
    if not signing_secret:
        # A config being delivered to always has a secret (the PUT that set its destination, or
        # the legacy migration, minted one). This mint only covers a row that somehow lacks one:
        # it never replaces a stored secret (COALESCE), and the delivery is signed with whatever
        # the row holds afterwards, never with an unstored local value. It runs only for a
        # delivery that will actually go out, so a skipped event never mints a secret nobody saw.
        await database.execute(
            """
            INSERT INTO agent_webhook_configs (agent_id, signing_secret, subscribed_events, created_at, updated_at)
            VALUES (:agent_id, :signing_secret, :subscribed_events, :created_at, :updated_at)
            ON CONFLICT (agent_id) DO UPDATE
            SET signing_secret = COALESCE(agent_webhook_configs.signing_secret, EXCLUDED.signing_secret),
                updated_at = EXCLUDED.updated_at
            """,
            {
                "agent_id": agent_id,
                "signing_secret": _generate_signing_secret(),
                "subscribed_events": json.dumps(subscribed_events),
                "created_at": _db_now(),
                "updated_at": _db_now(),
            },
        )
        signing_secret = await _stored_signing_secret(agent_id) or ""
        if not signing_secret:
            raise RuntimeError("webhook signing secret missing after mint")

    return await _attempt_delivery(
        agent_id=agent_id,
        event_type=event_type,
        payload=payload,
        destination_url=destination_url,
        signing_secret=signing_secret,
        request_id=request_id,
        event_id=event_id,
    )


async def send_test_webhook(agent_id: str, *, request_id: Optional[str] = None) -> Dict[str, Any]:
    config = await _get_or_create_raw_config(agent_id)
    destination_url = _normalize_destination_url(agent_id, config.get("destination_url"))
    if not destination_url or not bool(config.get("enabled")):
        raise ValueError("Configure and enable a webhook destination before sending a test event.")

    result = await emit_agent_webhook_event(
        agent_id,
        event_type=TEST_EVENT_TYPE,
        payload={
            "message": "Pivota webhook test delivery",
            "agent_id": agent_id,
            "triggered_by": "developer_portal",
        },
        request_id=request_id,
    )
    await database.execute(
        """
        UPDATE agent_webhook_configs
        SET last_test_at = :last_test_at,
            last_test_status = :last_test_status,
            updated_at = :updated_at
        WHERE agent_id = :agent_id
        """,
        {
            "agent_id": agent_id,
            "last_test_at": _db_now(),
            "last_test_status": result.get("status"),
            "updated_at": _db_now(),
        },
    )
    return result


async def list_deliveries(
    agent_id: str,
    *,
    limit: int = 25,
    status: Optional[str] = None,
) -> Dict[str, Any]:
    await ensure_agent_webhook_tables()
    await process_due_retries(limit=10)

    clauses = ["agent_id = :agent_id"]
    params: Dict[str, Any] = {"agent_id": agent_id, "limit": limit}
    if status:
        clauses.append("status = :status")
        params["status"] = status
    rows = await database.fetch_all(
        f"""
        SELECT *
        FROM agent_webhook_deliveries
        WHERE {' AND '.join(clauses)}
        ORDER BY created_at DESC
        LIMIT :limit
        """,
        params,
    )
    deliveries = []
    for row in rows:
        payload = await _purchase_consent_gated(str(row["event_type"]), agent_id, _coerce_json(row["payload"], {}))
        headers = _coerce_json(row["request_headers"], {})
        created_at = _coerce_datetime(row["created_at"])
        delivered_at = _coerce_datetime(row["delivered_at"])
        next_retry_at = _coerce_datetime(row["next_retry_at"])
        deliveries.append(
            {
                "delivery_id": row["delivery_id"],
                "event_id": row["event_id"],
                "event_type": row["event_type"],
                "status": row["status"],
                "http_status": row["http_status"],
                "attempt_count": row["attempt_count"],
                "latency_ms": row["latency_ms"],
                "created_at": created_at.isoformat() if created_at else None,
                "delivered_at": delivered_at.isoformat() if delivered_at else None,
                "next_retry_at": next_retry_at.isoformat() if next_retry_at else None,
                "request_id": row["request_id"],
                "last_error": row["last_error"],
                "payload": payload,
                "request_headers": headers,
            }
        )
    return {
        "status": "success",
        "deliveries": deliveries,
        "summary_24h": await get_delivery_summary(agent_id),
    }


async def _purchase_consent_gated(event_type: str, agent_id: str, envelope: Any) -> Any:
    """A `purchase.*` delivery stored before the AgenPas consent gate went on holds the rail's hosted URL in
    `data`. Re-sent (the retry loop, a manual retry) or listed, it goes through the gate first, decided by
    THIS process at THIS moment (services/payment_orchestration/purchase_consent.gate_stored_payload).
    Stored purchase actions are checked for holds even with the consent gate off.
    The stored row is not rewritten here (a retry records
    what it actually sent, as every attempt does)."""
    if not event_type.startswith("purchase.") or not isinstance(envelope, dict) or not isinstance(envelope.get("data"), dict):
        return envelope
    from services.payment_orchestration import purchase_consent

    data = await purchase_consent.gate_stored_payload(envelope["data"], agent_id=agent_id)
    return envelope if data is envelope["data"] else {**envelope, "data": data}


async def retry_delivery(agent_id: str, delivery_id: str) -> Dict[str, Any]:
    await ensure_agent_webhook_tables()
    row = await database.fetch_one(
        """
        SELECT *
        FROM agent_webhook_deliveries
        WHERE agent_id = :agent_id
          AND delivery_id = :delivery_id
        LIMIT 1
        """,
        {"agent_id": agent_id, "delivery_id": delivery_id},
    )
    if not row:
        raise ValueError("Webhook delivery not found.")

    config = await _get_or_create_raw_config(agent_id)
    # A row stores the URL it was first sent to, so a managed-inbox row written before a host
    # move would retry at the old host forever; it goes to the inbox's current URL instead.
    destination_url = _normalize_destination_url(
        agent_id, row["destination_url"] or config.get("destination_url")
    ) or ""
    signing_secret = str(config.get("signing_secret") or "").strip()
    if not destination_url or not signing_secret:
        raise ValueError("Webhook destination is not configured.")

    payload = await _purchase_consent_gated(str(row["event_type"]), agent_id, _coerce_json(row["payload"], {}))
    created_at = _coerce_datetime(row["created_at"]) or _utcnow()
    request_id = row["request_id"]
    return await _attempt_delivery(
        agent_id=agent_id,
        event_type=str(row["event_type"]),
        payload=payload.get("data") if isinstance(payload, dict) and isinstance(payload.get("data"), dict) else payload,
        destination_url=destination_url,
        signing_secret=signing_secret,
        request_id=request_id,
        delivery_id=str(row["delivery_id"]),
        event_id=str(row["event_id"]),
        prior_attempts=int(row["attempt_count"] or 0),
        created_at=created_at,
    )


class RotationSuperseded(RuntimeError):
    """A concurrent rotation replaced this one's secret before it could be returned; the caller
    rotates again (the route answers 409). Never carries a secret."""


# The automatic immediate replacement: no secret at all, or a current secret nobody has seen
# with no pending one (a pending secret came from a rotation, so it was shown, and stays the
# next secret: the rotation then takes the overlap path and replaces it, as it always did).
_AUTO_IMMEDIATE_CONDITION = (
    "(signing_secret IS NULL OR (secret_revealed_at IS NULL AND pending_signing_secret IS NULL))"
)


async def rotate_signing_secret(agent_id: str, *, force_immediate: bool = False) -> Dict[str, Any]:
    """Show a new signing secret in full, once, and stamp `secret_revealed_at`.

    Automatic (`force_immediate=False`):
      * no secret, or the current one never shown (no `secret_revealed_at`: a legacy-migration
        or emit-path mint) and nothing pending: the new secret becomes current AT ONCE. Nothing
        can be verifying against a secret nobody has seen, and an overlap would keep deliveries
        signed with the unseen one for 24 h;
      * otherwise the new one is pending for 24 h, as before, so a receiver can switch over
        without dropping deliveries.

    `force_immediate=True` is the owner's explicit choice (`?activation=immediate`): the new
    secret is current at once whatever came before, ending the old one (and any pending one)
    now. It is the recovery for a reveal that never reached the developer.
    """
    current = await _get_or_create_raw_config(agent_id)
    new_secret = _generate_signing_secret()
    now_utc = _utcnow()
    now = _db_datetime(now_utc)

    # The immediate replacement is claimed in one statement. Automatic: it matches only while
    # the stored row still qualifies, so a stale read can never replace a shown secret, and of
    # two concurrent rotations only the first replaces; the other falls through to the overlap.
    if current.get("created_at") is None:
        conflict_where = "" if force_immediate else (
            "WHERE agent_webhook_configs.signing_secret IS NULL"
            " OR (agent_webhook_configs.secret_revealed_at IS NULL"
            " AND agent_webhook_configs.pending_signing_secret IS NULL)"
        )
        await database.execute(
            f"""
            INSERT INTO agent_webhook_configs (
                agent_id,
                enabled,
                destination_url,
                subscribed_events,
                signing_secret,
                secret_revealed_at,
                created_at,
                updated_at
            )
            VALUES (
                :agent_id,
                :enabled,
                :destination_url,
                :subscribed_events,
                :signing_secret,
                :secret_revealed_at,
                :created_at,
                :updated_at
            )
            ON CONFLICT (agent_id) DO UPDATE
            SET signing_secret = EXCLUDED.signing_secret,
                pending_signing_secret = NULL,
                pending_secret_activates_at = NULL,
                secret_revealed_at = EXCLUDED.secret_revealed_at,
                updated_at = EXCLUDED.updated_at
            {conflict_where}
            """,
            {
                "agent_id": agent_id,
                "enabled": False,
                "destination_url": None,
                "subscribed_events": json.dumps(DEFAULT_WEBHOOK_EVENTS),
                "signing_secret": new_secret,
                "secret_revealed_at": now,
                "created_at": now,
                "updated_at": now,
            },
        )
    else:
        where = "" if force_immediate else f" AND {_AUTO_IMMEDIATE_CONDITION}"
        await database.execute(
            f"""
            UPDATE agent_webhook_configs
            SET signing_secret = :signing_secret,
                pending_signing_secret = NULL,
                pending_secret_activates_at = NULL,
                secret_revealed_at = :secret_revealed_at,
                updated_at = :updated_at
            WHERE agent_id = :agent_id{where}
            """,
            {
                "agent_id": agent_id,
                "signing_secret": new_secret,
                "secret_revealed_at": now,
                "updated_at": now,
            },
        )

    stored = await _stored_secrets(agent_id)
    if stored["signing_secret"] == new_secret:
        return {
            "status": "success",
            "activation": ROTATION_IMMEDIATE,
            "new_signing_secret": new_secret,
            "activates_at": now_utc.isoformat(),
            "overlap_ends_at": now_utc.isoformat(),
            "secret_revealed_at": now_utc.isoformat(),
            "signing_secret_last4": _last4(new_secret),
            "current_signing_secret_last4": _last4(new_secret),
            "pending_signing_secret_last4": None,
        }
    if force_immediate:
        raise RotationSuperseded("a concurrent rotation replaced this one; rotate again")
    if not stored["signing_secret"]:
        raise RuntimeError("webhook signing secret missing after rotation")

    # The current secret has been shown (or a shown one is pending): keep it signing for 24 h
    # beside the new one.
    activates_at = now_utc + SECRET_ROTATION_OVERLAP
    await database.execute(
        """
        UPDATE agent_webhook_configs
        SET pending_signing_secret = :pending_signing_secret,
            pending_secret_activates_at = :pending_secret_activates_at,
            secret_revealed_at = :secret_revealed_at,
            updated_at = :updated_at
        WHERE agent_id = :agent_id
        """,
        {
            "agent_id": agent_id,
            "pending_signing_secret": new_secret,
            "pending_secret_activates_at": _db_datetime(activates_at),
            "secret_revealed_at": now,
            "updated_at": now,
        },
    )
    stored = await _stored_secrets(agent_id)
    if stored["pending_signing_secret"] != new_secret:
        raise RotationSuperseded("a concurrent rotation replaced this one; rotate again")

    return {
        "status": "success",
        "activation": ROTATION_OVERLAP,
        "new_signing_secret": new_secret,
        "activates_at": activates_at.isoformat(),
        "overlap_ends_at": activates_at.isoformat(),
        "secret_revealed_at": now_utc.isoformat(),
        "signing_secret_last4": _last4(stored["signing_secret"]),
        "current_signing_secret_last4": _last4(stored["signing_secret"]),
        "pending_signing_secret_last4": _last4(new_secret),
    }


async def process_due_retries(
    limit: int = 20,
    *,
    should_stop: Optional[Callable[[], bool]] = None,
) -> int:
    """Deliver every retry that is due, oldest first.

    `should_stop` IS CHECKED BETWEEN DELIVERIES, and that is what makes shutdown bounded.
    Without it the only stop check was at the top of `_retry_worker_loop`, so a shutdown
    arriving mid-batch still had to sit through the rest of it: up to `limit` sequential
    deliveries at DELIVERY_TIMEOUT_SECONDS each, which at the default is ~200s. That was
    survivable only because `database.disconnect()` used to run first and blow the remaining
    rows up; once the lifespan was reordered so the scheduler could drain against a live pool,
    the accidental bound was gone and the real one had to be written down. Its stop is now also
    wrapped in `asyncio.wait_for`, but cancelling a delivery mid-flight is the fallback -
    stopping cleanly between them is the intent.

    Nothing is lost by stopping early: an undelivered retry stays `retrying` with its
    `next_retry_at` unchanged, so the next instance picks it up on its next poll.
    """
    if not webhook_delivery_gate.delivery_enabled():
        # Outside production (or with the kill switch off) nothing is selected and nothing is
        # sent; due rows stay exactly as they are. See services/webhook_delivery_gate.py.
        return 0
    await ensure_agent_webhook_tables()
    rows = await database.fetch_all(
        """
        SELECT *
        FROM agent_webhook_deliveries
        WHERE status = 'retrying'
          AND next_retry_at IS NOT NULL
          AND next_retry_at <= :now
        ORDER BY next_retry_at ASC
        LIMIT :limit
        """,
        {"now": _db_now(), "limit": limit},
    )
    processed = 0
    for row in rows:
        if should_stop is not None and should_stop():
            # `info`, not `warning`: with the stop check in place this is the ORDINARY
            # shutdown path and the worker restarts 15-34 times a day. A warning per restart
            # is the kind of noise that teaches people to skim the log.
            logger.info(
                "%s webhook retry worker stopping: %d delivered, %d left due for the next "
                "instance.", "agent", processed, len(rows) - processed,
            )
            break
        try:
            await retry_delivery(str(row["agent_id"]), str(row["delivery_id"]))
            processed += 1
        except Exception as exc:
            logger.warning("Failed to process webhook retry %s: %s", row["delivery_id"], exc)
    return processed


async def _retry_worker_loop(stop_event: asyncio.Event) -> None:
    if not webhook_delivery_gate.delivery_enabled():
        # WARNING, not INFO: prod drops module-logger INFO, and this line is the only sign on a
        # staging process that its retries are deliberately parked rather than broken.
        logger.warning(
            "agent webhook retry worker NOT started: webhook delivery is disabled on this process "
            "(%s). Due retries stay due. Set %s=true to deliver them.",
            webhook_delivery_gate.describe(), webhook_delivery_gate.ENV_VAR,
        )
        return
    while not stop_event.is_set():
        try:
            if getattr(database, "is_connected", False):
                await process_due_retries(limit=20, should_stop=stop_event.is_set)
        except Exception as exc:
            logger.warning("Agent webhook retry worker iteration failed: %s", exc)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=RETRY_POLL_SECONDS)
        except asyncio.TimeoutError:
            continue


async def start_agent_webhook_retry_worker() -> None:
    global _retry_worker_task, _retry_worker_stop
    if _retry_worker_task and not _retry_worker_task.done():
        return
    # SCHEDULER_JOB_ALLOWLIST: a no-op unless set; when set, this loop starts only if listed.
    from services import scheduler_job_allowlist as job_allowlist
    if not job_allowlist.process_loop_allowed(job_allowlist.AGENT_WEBHOOK_RETRY_WORKER):
        return
    _retry_worker_stop = asyncio.Event()
    # Fresh context => own `databases` Connection (issue #1754: startup-spawned
    # workers otherwise share the startup context's Connection with each other
    # and, before the fix, with every scheduler job).
    from services.scheduler_job_runner import spawn_isolated
    _retry_worker_task = spawn_isolated(_retry_worker_loop(_retry_worker_stop), name="agent_webhook_retry_worker")


# How long a shutdown may wait for the retry worker to finish its current iteration.
#
# SMALL, AND IT IS NOW THE FALLBACK RATHER THAN THE ONLY BOUND — but it must stay.
#
# `process_due_retries` checks the stop event BETWEEN deliveries, so the ordinary case is that
# the loop notices and returns on its own well inside this window; the wait below then just
# collects it. What this still covers is the stop that arrives DURING a delivery: `retry_delivery`
# ends in an HTTP call with a 10.0s timeout and nothing interrupts it, so without this bound one
# in-flight request is one full 10s — the entire Cloud Run grace — before the pool is closed.
#
# (Until the between-deliveries check existed, the event was only read at the TOP of
# `_retry_worker_loop`, so this bound was covering a whole batch: up to twenty sequential
# deliveries, ~200s. That is the shape this comment used to describe, and it is fixed — do not
# read the improvement as a reason to drop the bound.)
#
# That used to be masked by accident: `database.disconnect()` ran BEFORE this, so the next
# `database.*` call in the loop raised "DatabaseBackend is not running" and the remaining rows
# failed in microseconds. Reordering the lifespan so the scheduler drains while the pool is
# still open (which it must, or drained jobs cannot write) removed that accidental bound and
# left a ~200s await in front of the disconnect, on `web` as well as `worker`. Found in review.
#
# There is nothing to lose by cutting a retry short: it is a RETRY, it stays due, and the next
# instance picks it up. `asyncio.wait_for` cancels the task on timeout, so this is a real bound
# and not just a log line.
_STOP_TIMEOUT_SECONDS = 1.0


async def stop_agent_webhook_retry_worker() -> None:
    global _retry_worker_task, _retry_worker_stop
    if _retry_worker_stop is not None:
        _retry_worker_stop.set()
    task = _retry_worker_task
    if task is not None:
        try:
            await asyncio.wait_for(task, timeout=_STOP_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            # wait_for has already cancelled it; say so rather than letting a shutdown that
            # cut work short look like a clean one.
            logger.warning(
                "%s: retry worker did not stop within %.1fs and was cancelled mid-iteration; "
                "any unfinished retries stay due and the next instance will pick them up.",
                __name__, _STOP_TIMEOUT_SECONDS,
            )
        except Exception:
            pass
    _retry_worker_task = None
    _retry_worker_stop = None
