"""Notices to ops for every automatic approval, suspension, suspension lift and caps lift (migration 333).

Design: reports/agent_self_service_go_live_design_2026_12_17.md, section 7 (Peng 12-17: a notice for each automatic
approval and suspension).

Channel: AGENT_GO_LIVE_NOTIFY_WEBHOOK_URL when set, else AGENT_REGISTRATION_NOTIFY_WEBHOOK_URL, the ops webhook that
already receives every new agent registration (services/agent_registration_notify.py; Slack incoming-webhook
compatible: `text` plus structured fields). Unset: no notice, and the history table still holds every row.

The job (jobs/agent_purchase_access_check.py) sends the history rows past each agent's notified_event_id, oldest
first, and advances that cursor only on an accepted send: a failed send is retried at the next run. Never raises.

The text names the agent (name and id), the event, who (an `auto:*` actor, or "staff": never an email), the
reason code and, for a signal, which signal fired with the counts it was judged on ("rows=12 refused=7 unknown=3
excluded=0"). Nothing about a buyer, store or product.
"""
from __future__ import annotations

import logging
import os
from typing import Any, Dict, Mapping, Optional

logger = logging.getLogger(__name__)

_TIMEOUT_SECONDS = 4.0

_WORDS = {
    "approved": "approved for purchases automatically",
    "unapproved": "no longer approved",
    "suspended": "suspended",
    "suspension_lifted": "suspension lifted (back to not ready; the job re-checks)",
    "caps_lifted": "starter caps lifted",
}


def webhook_url() -> Optional[str]:
    for name in ("AGENT_GO_LIVE_NOTIFY_WEBHOOK_URL", "AGENT_REGISTRATION_NOTIFY_WEBHOOK_URL"):
        raw = (os.getenv(name) or "").strip()
        if raw:
            return raw
    return None


#: jobs/agent_purchase_access_check.ENV_LISTED_MARK: the agent was suspended in the table while still on the env list.
_ENV_LISTED_MARK = "env_listed=1"
_STILL_ADMITTED = ("suspended in the table, but still on the env list (A2A_RAIL_PILOT_AGENT_IDS), so it is still "
                   "admitted")


def slack_escape(text: str) -> str:
    """Slack's three control characters, so a partner-chosen name cannot mention (<!channel>) or link."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def build_notice(event: Mapping[str, Any], environment: str) -> Dict[str, Any]:
    actor = str(event.get("actor") or "")
    who = actor if actor.startswith("auto:") else "staff"
    name = str(event.get("agent_name") or "").strip() or "unnamed agent"
    agent_id = str(event["agent_id"])
    detail = str(event.get("detail") or "").strip()
    listed = event["event"] == "suspended" and detail.endswith(_ENV_LISTED_MARK)
    counts = detail[: -len(_ENV_LISTED_MARK)].strip() if listed else detail
    words = _STILL_ADMITTED if listed else _WORDS.get(event["event"], event["event"])
    if event["event"] == "approved" and detail == "sandbox_waived=2":
        words += " (both sandbox checks waived)"
        counts = ""
    text = (f"Agent go-live ({environment}): {slack_escape(name)} ({agent_id}) {words}"
            f" · by {who} · reason {event['reason']}" + (f" · last 24 h: {counts}" if counts else ""))
    return {"text": text, "event": f"agent.go_live.{event['event']}", "environment": environment,
            "agent_id": agent_id, "agent_name": slack_escape(name), "actor": who, "reason": event["reason"],
            "counts": counts or None, "still_admitted_by_env_list": listed}


async def send(event: Mapping[str, Any], environment: str) -> bool:
    """Post one notice. True only when the webhook accepted it; False when unset or on any failure."""
    url = webhook_url()
    if not url:
        return False
    try:
        import httpx

        async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS) as client:
            resp = await client.post(url, json=build_notice(event, environment))
        if 200 <= resp.status_code < 300:
            return True
        logger.warning("agent go-live notify rejected: status=%s", resp.status_code)
        return False
    except Exception as exc:  # noqa: BLE001 - a notice never breaks the job
        logger.warning("agent go-live notify failed error_type=%s", type(exc).__name__)
        return False
