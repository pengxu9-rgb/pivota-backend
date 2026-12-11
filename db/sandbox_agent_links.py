"""Production's record of which sandbox agent a portal app uses (migration 313, `sandbox_agent_links`).

Design: reports/sandbox_portal_provisioning_design_2026_12_10.md rev 2.3, 4.1 [R] "Production" and 4.2.

Production stores ids only: the portal app (`prod_agent_id`), the portal user who made the link (`user_id`,
users.id) and the sandbox's agent id. Never a sandbox key, its hash or its prefix.

The per-user limit (contract.MAX_AGENTS_PER_OWNER active links) holds under concurrency because the count and
the insert run in ONE short transaction that first takes ``pg_advisory_xact_lock(LINK_LOCK_CLASS, user_id)``:
two first visits by one user are served one after the other, and the second counts the first's row. 313's
per-user index is not unique, so the lock, not the index, is what keeps the count. The one-active-link-per-app
index is the arbiter for one app (``ON CONFLICT ... DO NOTHING``). No network call happens inside the
transaction: the caller asks the sandbox first, then records the answer here.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Optional

from db.database import database
from services.sandbox_provision_contract import MAX_AGENTS_PER_OWNER

#: The first key of the two-int advisory lock (the second is the user id). No other code takes a two-int
#: advisory lock with this first key.
LINK_LOCK_CLASS = 3130001

_LINK_COLUMNS = "id, prod_agent_id, user_id, sandbox_agent_id, status, created_at"

ACTIVE_LINK_FOR_APP_SQL = (
    "SELECT " + _LINK_COLUMNS + " FROM public.sandbox_agent_links"
    " WHERE prod_agent_id = CAST(:prod_agent_id AS varchar) AND status = 'active'"
)

COUNT_ACTIVE_LINKS_FOR_USER_SQL = (
    "SELECT COUNT(*) AS n FROM public.sandbox_agent_links"
    " WHERE user_id = CAST(:user_id AS integer) AND status = 'active'"
)

SANDBOX_AGENT_LINKED_SQL = (
    "SELECT 1 AS present FROM public.sandbox_agent_links WHERE sandbox_agent_id = CAST(:sandbox_agent_id AS varchar)"
)

#: Bounds the wait for the per-user lock and every statement after it (transaction-local: set_config's
#: third argument). A stuck holder turns into an error and a rollback, never an unbounded wait.
DEADLINES_SQL = (
    "SELECT set_config('lock_timeout', '3s', true) AS lock_timeout,"
    " set_config('statement_timeout', '5s', true) AS statement_timeout"
)

LOCK_USER_SQL = (
    "SELECT pg_advisory_xact_lock(" + str(LINK_LOCK_CLASS) + ", CAST(:user_id AS integer))"
)

INSERT_LINK_SQL = (
    "INSERT INTO public.sandbox_agent_links (prod_agent_id, user_id, sandbox_agent_id, status)"
    " VALUES (CAST(:prod_agent_id AS varchar), CAST(:user_id AS integer), CAST(:sandbox_agent_id AS varchar),"
    " 'active')"
    " ON CONFLICT (prod_agent_id) WHERE status = 'active' DO NOTHING"
    " RETURNING " + _LINK_COLUMNS
)

#: Outcomes of :func:`record_link`.
INSERTED = "inserted"
APP_ALREADY_LINKED = "app_already_linked"
LIMIT_REACHED = "limit_reached"
SANDBOX_AGENT_TAKEN = "sandbox_agent_taken"


@dataclass(frozen=True)
class LinkOutcome:
    outcome: str
    link: Optional[Dict[str, Any]]


def _row(record: Any) -> Optional[Dict[str, Any]]:
    if record is None:
        return None
    return dict(getattr(record, "_mapping", record))


async def active_link_for_app(prod_agent_id: str, *, db: Any = None) -> Optional[Dict[str, Any]]:
    db = database if db is None else db
    return _row(await db.fetch_one(ACTIVE_LINK_FOR_APP_SQL, {"prod_agent_id": prod_agent_id}))


async def count_active_links(user_id: int, *, db: Any = None) -> int:
    db = database if db is None else db
    return int(await db.fetch_val(COUNT_ACTIVE_LINKS_FOR_USER_SQL, {"user_id": user_id}) or 0)


async def record_link(prod_agent_id: str, user_id: int, sandbox_agent_id: str, *, db: Any = None) -> LinkOutcome:
    """Record the app's link to ``sandbox_agent_id`` unless the app already has one or the user is at the limit.

    One short transaction, no network call: deadlines, the per-user lock, then (in this order) the app's
    active link, the sandbox agent's earlier link, the user's count, and the insert.
    """
    db = database if db is None else db
    async with db.transaction():
        await db.fetch_one(DEADLINES_SQL)
        await db.execute(LOCK_USER_SQL, {"user_id": user_id})
        existing = _row(await db.fetch_one(ACTIVE_LINK_FOR_APP_SQL, {"prod_agent_id": prod_agent_id}))
        if existing is not None:
            return LinkOutcome(APP_ALREADY_LINKED, existing)
        if await db.fetch_one(SANDBOX_AGENT_LINKED_SQL, {"sandbox_agent_id": sandbox_agent_id}) is not None:
            # A link is never deleted and a sandbox agent is never handed on (313's unique constraint).
            return LinkOutcome(SANDBOX_AGENT_TAKEN, None)
        count = int(await db.fetch_val(COUNT_ACTIVE_LINKS_FOR_USER_SQL, {"user_id": user_id}) or 0)
        if count >= MAX_AGENTS_PER_OWNER:
            return LinkOutcome(LIMIT_REACHED, None)
        row = _row(await db.fetch_one(INSERT_LINK_SQL, {
            "prod_agent_id": prod_agent_id, "user_id": user_id, "sandbox_agent_id": sandbox_agent_id}))
        if row is not None:
            return LinkOutcome(INSERTED, row)
        # Another user's transaction linked this app between our read and our insert (the per-user lock does
        # not serialise two users); ON CONFLICT waited for it to commit, so this read sees its row.
        return LinkOutcome(APP_ALREADY_LINKED,
                           _row(await db.fetch_one(ACTIVE_LINK_FOR_APP_SQL, {"prod_agent_id": prod_agent_id})))
