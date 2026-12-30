"""Scheduler job: check, approve and watch each partner agent's purchase access (migration 333).

Design: reports/agent_self_service_go_live_design_2026_12_17.md (rev 2: Peng 12-17, no hand approval), sections 3-7.

PRODUCTION (the prod worker): every portal-owned agent (an active `agent` membership of an active identity, the
link routes/agent_account.login_agent admits) and every approved row whatever its owner, least recently checked
first, at most MAX_AGENTS_PER_RUN per run:

  agent_active_key            agents.is_active and an active key (routes.agent_account.list_agent_keys, auth's view)
  issuer_registered           an active production issuer whose JWKS reads NOW with a usable key, through the
                              purchase-time verifier's own fetch (services.agent_user_jwt._fetch_jwks_url)
  sandbox_issuer              the app's sandbox link (migration 313) and the sandbox's own readiness answer
  sandbox_purchase_completed  (sandbox_provision_client.readiness_get, signed, the portal's readiness page's call)
  owner_terms_accepted        a current portal owner accepted the partner terms in force (agent_terms_acceptances,
                              services/agent_partner_terms.py). A placeholder version answers `terms_placeholder`
                              and never approves production; a new version voids older acceptances
                              (`terms_not_accepted`), and an approved agent goes back to not_ready; so does one
                              whose owner left (`no_owner`)

Chance AI alone skips the two sandbox checks in production. When all required checks pass on a not_ready row,
db.agent_purchase_access.record_checks approves it as `auto:checks`. A suspension always holds across rechecks.

Then, in production, three passes over the table (each bounded, each error logged by type and skipped):
  signals   every approved agent's rail rows of the last 24 h (services/payment_orchestration/agent_purchase_signals);
            a signal suspends it by `auto:signals` with the signal as the reason
  caps      a starter agent with enough completed purchases since its approval has its caps lifted
  notices   every history row not yet sent goes to the ops webhook (services/agent_go_live_notify), oldest first

SANDBOX (the sandbox worker, PIVOTA_ENV=sandbox): every provision-made sandbox agent (sandbox_agent_owners), with
agent_active_key and issuer_registered (the sandbox's own issuer; its JWKS read through the pinned fetcher in the
sandbox's mode, as its registration did). Both passing: approved by `auto:sandbox` for URL purchases, where nothing
is charged; a failure takes that back. Notices run there too.

Nothing here reads a store, a seller list, a product URL or a buyer. Errors are logged by type only; one agent's
failure is recorded as `check_failed` (or `sandbox_unavailable`) and never stops the run. Each agent's checks run on
their own connection within PER_AGENT_SECONDS; over budget, all its checks are recorded as `check_failed` and its
task is left to finish, never cancelled mid-query.

Cron at :02, :17 and :47 (services/audit_scheduler.py). With its grace and deadline (240 s each) a run ends by :25,
never inside the :26-:44 DDL window.

OFF BY DEFAULT: AGENT_PURCHASE_ACCESS_JOB_ENABLED ("1", "true", "on", "yes", read per run). While off, no query.
Until migration 333 is applied: {"skipped": "no_table"}.

    POST /admin/scheduler/jobs/agent_purchase_access_check/run-now    # one forced run, same path
"""
from __future__ import annotations

import asyncio
import contextvars
import json
import os
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from config.platform import is_sandbox
from db import agent_purchase_access as store
from db.agent_purchase_access import CheckResult
from db.database import database
from services import agent_go_live_notify as notify
from services import agent_partner_terms as partner_terms
from services.payment_orchestration import agent_purchase_signals as signals, starter_caps
from utils.logger import logger as pivota_logger

JOB_ID = "agent_purchase_access_check"
SUMMARY_PREFIX = "agent_purchase_access_check: "
ENABLED_ENV = "AGENT_PURCHASE_ACCESS_JOB_ENABLED"
MAX_AGENTS_PER_RUN = 20
#: One agent's checks (a JWKS read of at most 5 s per issuer, one sandbox call) are cut off after this.
PER_AGENT_SECONDS = 20.0
#: No agent is started after this many seconds, so a run ends well inside its 240 s deadline.
RUN_BUDGET_SECONDS = 180.0
#: At most this many active issuers are read per agent.
MAX_ISSUERS_READ = 3
_TRUTHY = frozenset({"1", "true", "on", "yes"})


def is_enabled() -> bool:
    return (os.getenv(ENABLED_ENV) or "").strip().lower() in _TRUTHY


# --- who is checked -----------------------------------------------------------------------------------------------

# Portal-owned agents, AND every approved row whatever its owner: an approved agent whose owner left must still be
# re-checked, so the terms check can take it back to not_ready (``no_owner``).
_PRODUCTION_AGENTS_SQL = """
SELECT c.agent_id AS agent_id
  FROM (SELECT p.agent_id AS agent_id, p.checked_at AS checked_at
          FROM agent_purchase_access p
         WHERE p.environment = 'production' AND p.status = 'approved'
        UNION
        SELECT a.agent_id AS agent_id, p.checked_at AS checked_at
          FROM agents a
          LEFT JOIN agent_purchase_access p ON p.agent_id = a.agent_id AND p.environment = 'production'
         WHERE EXISTS (SELECT 1 FROM auth_memberships m
                         JOIN auth_identities i ON i.identity_id = m.identity_id
                        WHERE m.membership_type = 'agent' AND m.entity_id = a.agent_id
                          AND m.status = 'active' AND i.status = 'active')) c
 ORDER BY c.checked_at IS NOT NULL, c.checked_at, c.agent_id
 LIMIT :limit
"""

_SANDBOX_AGENTS_SQL = """
SELECT o.agent_id AS agent_id
  FROM sandbox_agent_owners o
  LEFT JOIN agent_purchase_access p ON p.agent_id = o.agent_id AND p.environment = 'sandbox'
 ORDER BY p.checked_at IS NOT NULL, p.checked_at, o.agent_id
 LIMIT :limit
"""


async def _candidates(environment: str) -> List[str]:
    sql = _SANDBOX_AGENTS_SQL if environment == store.SANDBOX else _PRODUCTION_AGENTS_SQL
    return [str(dict(r)["agent_id"]) for r in await database.fetch_all(sql, {"limit": MAX_AGENTS_PER_RUN})]


# --- the checks ---------------------------------------------------------------------------------------------------


async def check_agent_active_key(agent_id: str) -> CheckResult:
    """Auth's own view: the key table auth resolves (routes.agent_account._resolve_agent_key_table) and its active
    keys (list_agent_keys); with no key table (legacy, and SQLite), the key on the agents row, which auth reads."""
    from routes.agent_account import _resolve_agent_key_table, list_agent_keys

    row = await database.fetch_one(
        "SELECT is_active, api_key, api_key_hash FROM agents WHERE agent_id = :agent_id", {"agent_id": agent_id})
    if row is None:
        return CheckResult(store.AGENT_ACTIVE_KEY, "agent_missing")
    d = dict(row)
    if d["is_active"] is not None and not d["is_active"]:
        return CheckResult(store.AGENT_ACTIVE_KEY, "agent_inactive")
    if await _resolve_agent_key_table() is None:
        live = bool(str(d.get("api_key") or "").strip() or str(d.get("api_key_hash") or "").strip())
    else:
        live = bool(await list_agent_keys(agent_id, active_only=True))
    return CheckResult(store.AGENT_ACTIVE_KEY, "ok" if live else "no_live_key")


async def _active_jwks_uris(agent_id: str) -> List[str]:
    # A plain read: never agent_identity_issuers.ensure_agent_identity_issuers_table (DDL) from a job.
    rows = await database.fetch_all(
        "SELECT jwks_uri FROM agent_identity_issuers WHERE agent_id = :agent_id AND status = 'active' "
        "ORDER BY updated_at DESC, id DESC", {"agent_id": agent_id})
    return [str(dict(r)["jwks_uri"]) for r in rows][:MAX_ISSUERS_READ]


async def _jwks_reads(uri: str, *, sandbox: bool) -> bool:
    from db.agent_identity_issuers import jwks_has_usable_key

    if sandbox:
        # The sandbox's registration read (routes/sandbox_provision._op_issuer_put): prod targets refused.
        from services import pinned_fetch

        try:
            doc = json.loads((await pinned_fetch.fetch(uri, refuse_prod_targets=True)).decode("utf-8"))
        except (pinned_fetch.PinnedFetchRefused, UnicodeDecodeError, ValueError):
            return False
    else:
        # The purchase-time verifier's own fetch: what a buyer token is checked against.
        from services import agent_user_jwt

        try:
            doc = await agent_user_jwt._fetch_jwks_url(uri)
        except agent_user_jwt.AgentUserJwtError:
            return False
    return jwks_has_usable_key(doc)


async def check_issuer_registered(agent_id: str, *, sandbox: bool) -> CheckResult:
    uris = await _active_jwks_uris(agent_id)
    if not uris:
        return CheckResult(store.ISSUER_REGISTERED, "no_issuer")
    for uri in uris:
        if await _jwks_reads(uri, sandbox=sandbox):
            return CheckResult(store.ISSUER_REGISTERED, "ok")
    return CheckResult(store.ISSUER_REGISTERED, "jwks_unreachable")


async def check_sandbox(agent_id: str) -> List[CheckResult]:
    """The production agent's sandbox, as the portal's readiness page reads it: its link, then the sandbox's answer."""
    from db import sandbox_agent_links as links
    from services import sandbox_provision_client as sandbox
    from services import sandbox_provision_contract as contract

    link = await links.active_link_for_app(agent_id)
    if link is None:
        return [CheckResult(store.SANDBOX_ISSUER, "sandbox_not_set_up"),
                CheckResult(store.SANDBOX_PURCHASE_COMPLETED, "sandbox_not_set_up")]
    try:
        from services import go_live_readiness as bridge

        if bridge.production_service("worker"):
            ready = await bridge.portal_readiness(agent_id, str(link["sandbox_agent_id"]))
        else:
            ready = await sandbox.client_from_env().readiness_get(
                sub=contract.sub_for_user(int(link["user_id"])), agent_id=str(link["sandbox_agent_id"]))
    except (sandbox.SandboxProvisionError, ValueError) as exc:
        pivota_logger.warning("%ssandbox readiness unavailable error_type=%s", SUMMARY_PREFIX, type(exc).__name__)
        return [CheckResult(store.SANDBOX_ISSUER, "sandbox_unavailable"),
                CheckResult(store.SANDBOX_PURCHASE_COMPLETED, "sandbox_unavailable")]
    return [CheckResult(store.SANDBOX_ISSUER, "ok" if ready.issuer_registered else "no_sandbox_issuer"),
            CheckResult(store.SANDBOX_PURCHASE_COMPLETED,
                        "ok" if ready.test_purchase_completed else "no_completed_purchase")]


async def check_owner_terms(agent_id: str) -> CheckResult:
    """The agent's portal owner accepted the partner terms in force (services/agent_partner_terms.py).

    terms_placeholder   the version in force is a placeholder, or names no text: never satisfies production
    no_owner            the agent has no current portal owner (the owner left): nobody accountable accepted them
    terms_not_accepted  no current owner accepted exactly this version and text (a new version voids older ones);
                        accepter_left is set when someone did accept them but is no longer an owner, so an
                        un-approval is named owner_left, not terms_changed
    """
    terms = partner_terms.current()
    if terms is None or terms.placeholder:
        return CheckResult(store.OWNER_TERMS_ACCEPTED, "terms_placeholder")
    if not await store.has_owner(agent_id):
        return CheckResult(store.OWNER_TERMS_ACCEPTED, "no_owner")
    if await store.latest_acceptance(agent_id, terms.version, terms.text_sha256):
        return CheckResult(store.OWNER_TERMS_ACCEPTED, "ok")
    left = await store.accepted_only_by_former_owners(agent_id, terms.version, terms.text_sha256)
    return CheckResult(store.OWNER_TERMS_ACCEPTED, "terms_not_accepted", accepter_left=left)


async def _guarded(name: str, coro) -> Any:
    """One check; any error is that check's `check_failed`, logged by type only."""
    try:
        return await coro
    except Exception as exc:  # noqa: BLE001
        pivota_logger.warning("%scheck %s failed error_type=%s", SUMMARY_PREFIX, name, type(exc).__name__)
        return None


async def checks_for(agent_id: str, environment: str) -> List[CheckResult]:
    sandbox = environment == store.SANDBOX
    key = await _guarded(store.AGENT_ACTIVE_KEY, check_agent_active_key(agent_id))
    issuer = await _guarded(store.ISSUER_REGISTERED, check_issuer_registered(agent_id, sandbox=sandbox))
    out = [key or CheckResult(store.AGENT_ACTIVE_KEY, "check_failed"),
           issuer or CheckResult(store.ISSUER_REGISTERED, "check_failed")]
    if not sandbox:
        if store.SANDBOX_ISSUER in store.required_checks(agent_id, environment):
            out += (await _guarded("sandbox", check_sandbox(agent_id))
                    or [CheckResult(store.SANDBOX_ISSUER, "check_failed"),
                        CheckResult(store.SANDBOX_PURCHASE_COMPLETED, "check_failed")])
        out.append(await _guarded(store.OWNER_TERMS_ACCEPTED, check_owner_terms(agent_id))
                   or CheckResult(store.OWNER_TERMS_ACCEPTED, "check_failed"))
    return out


# --- the passes after the checks ----------------------------------------------------------------------------------


#: Appended to a signal suspension's counts when A2A_RAIL_PILOT_AGENT_IDS still admits the agent (the notice says so).
ENV_LISTED_MARK = "env_listed=1"


async def suspend_on_signals(*, now: datetime) -> int:
    """Suspend every approved production agent whose last 24 h of rail rows calls for it. Returns how many."""
    from services.payment_orchestration import router

    tallies = await signals.tallies(since=now - signals.WINDOW)
    suspended = 0
    for agent_id, t in sorted(tallies.items()):
        found = signals.signal(t)
        if found:
            reason, counts = found
            # A2A_RAIL_PILOT_AGENT_IDS admits an agent whatever its row says: the suspension is still recorded (the
            # status logic is unchanged), but the event and its notice say it has no effect until the list drops it.
            listed = agent_id in router.env_pilot_agents()
            detail = f"{counts} {ENV_LISTED_MARK}" if listed else counts
            await store.suspend(agent_id, store.PRODUCTION, by=store.AUTO_SIGNALS, reason=reason, detail=detail,
                                now=now)
            if listed:
                pivota_logger.warning("%sagent suspended on signal but still admitted by A2A_RAIL_PILOT_AGENT_IDS "
                                      "agent=%s reason=%s %s", SUMMARY_PREFIX, agent_id, reason, counts)
            else:
                pivota_logger.warning("%sagent suspended on signal agent=%s reason=%s %s", SUMMARY_PREFIX, agent_id,
                                      reason, counts)
            suspended += 1
    return suspended


async def lift_starter_caps(*, now: datetime) -> int:
    """Lift the caps of every starter agent with enough completed purchases since its approval. Returns how many."""
    need = starter_caps.settings().lift_after_clean_orders
    lifted = 0
    for agent_id, capped in (await store.approved_agents(store.PRODUCTION)).items():
        if not capped:
            continue
        row = await store.get(agent_id, store.PRODUCTION)
        since = store.as_datetime((row or {}).get("approved_at"))
        if since is None:
            continue
        if await signals.completed_since(agent_id, since) >= need and await store.lift_caps(agent_id, now=now):
            lifted += 1
    return lifted


async def send_notices(environment: str) -> int:
    """Send pending history rows, oldest first; stop at the first refused send so order is kept. Returns sent."""
    if notify.webhook_url() is None:
        return 0
    sent = 0
    for event in await store.pending_notices(environment):
        if not await notify.send(event, environment):
            break
        await store.mark_notified(str(event["agent_id"]), environment, int(event["event_id"]))
        sent += 1
    return sent


async def _pass(counts: Dict[str, int], name: str, coro) -> None:
    try:
        counts[name] = await coro
    except Exception as exc:  # noqa: BLE001 - the next run retries
        counts["errors"] += 1
        pivota_logger.warning("%s%s pass failed error_type=%s", SUMMARY_PREFIX, name, type(exc).__name__)


# --- the run ------------------------------------------------------------------------------------------------------

#: Checks still running past their budget, kept referenced until they end (each of their reads is bounded).
_STRAGGLERS: set = set()


async def _checks_within_budget(agent_id: str, environment: str) -> Optional[List[CheckResult]]:
    """One agent's checks in a task of their own, in an EMPTY context, so they read on a pooled connection of their
    own (services/seller_admission/exclusion_check._own_task). Past PER_AGENT_SECONDS: None, and the task is NOT
    cancelled: a client-side cancel mid-query poisons its connection (db/database.py), and this run's own connection,
    which records the results, never ran one of their queries."""
    task = asyncio.get_running_loop().create_task(checks_for(agent_id, environment), context=contextvars.Context())
    done, _ = await asyncio.wait({task}, timeout=PER_AGENT_SECONDS)
    if task in done:
        return task.result()
    _STRAGGLERS.add(task)
    task.add_done_callback(_STRAGGLERS.discard)
    task.add_done_callback(lambda t: t.cancelled() or t.exception())  # retrieve it, so it is never logged as lost
    pivota_logger.warning("%sagent checks over budget agent=%s", SUMMARY_PREFIX, agent_id)
    return None



async def run_agent_purchase_access_check(*, now_monotonic=time.monotonic) -> Dict[str, Any]:
    if not is_enabled():
        return {"skipped": "disabled"}
    if not await store.table_present():
        return {"skipped": "no_table"}
    environment = store.SANDBOX if is_sandbox() else store.PRODUCTION
    started = now_monotonic()
    counts: Dict[str, int] = {"checked": 0, "errors": 0, "not_started": 0}
    agents = await _candidates(environment)
    for i, agent_id in enumerate(agents):
        if now_monotonic() - started > RUN_BUDGET_SECONDS:
            counts["not_started"] = len(agents) - i
            break
        try:
            results = await _checks_within_budget(agent_id, environment)
            if results is None:
                # Over budget: recorded as check_failed, so the agent moves to the back of the queue instead of
                # sorting first every run; its checks finish on their own connection and are dropped.
                counts["timed_out"] = counts.get("timed_out", 0) + 1
                results = [CheckResult(name, "check_failed") for name in store.required_checks(agent_id, environment)]
            status = await store.record_checks(agent_id, environment, results)
        except Exception as exc:  # noqa: BLE001 - the next run retries this agent
            counts["errors"] += 1
            pivota_logger.warning("%sagent check failed error_type=%s", SUMMARY_PREFIX, type(exc).__name__)
            continue
        counts["checked"] += 1
        counts[status] = counts.get(status, 0) + 1
    now = datetime.now(timezone.utc)
    if environment == store.PRODUCTION:
        await _pass(counts, "suspended_on_signals", suspend_on_signals(now=now))
        await _pass(counts, "caps_lifted", lift_starter_caps(now=now))
    await _pass(counts, "notices_sent", send_notices(environment))
    result: Dict[str, Any] = {"environment": environment, **counts}
    pivota_logger.info("%s%s", SUMMARY_PREFIX, json.dumps(result, sort_keys=True, separators=(",", ":")))
    return result
