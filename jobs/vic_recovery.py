"""Scheduler job: settle reusable-Visa operations whose answer was lost, with no buyer present. READ ONLY.

Today only the buyer's own page re-reads an operation left `unknown` (a lost answer) or `challenge` (a passkey
the buyer may have finished without coming back), so a hold can sit until they return. This job reads each such
operation by its own key (services/payment_orchestration/vic_lifecycle.Lifecycle.recover_unattended) through the
hosted reader (vic_hosted.service_provider): no claim, no write, no revoke. The ledger records only what a
verified receipt says, exactly as when the buyer reads it.

Each run, oldest change first, at most `MAX_PER_RUN` operations and `BUDGET_S` seconds:
- `unknown` operations unchanged for `SETTLE_S` (a write may still be answering before that);
- `challenge` operations changed within `CHALLENGE_WINDOW_S`: a passkey link dies after 15 minutes, and an
  unchanged challenge read leaves the row alone, so an older one cannot move and would only crowd the run;
- `sending` operations only once their grant is frozen (`revoking`), the rule the buyer's recover() keeps.
Then sealed passkey links past their life are deleted (vic_provider_journal.purge_expired_challenges).

Logs counts only, never an identifier. The summary line (`vic_recovery: {...}`, finished runs only) is the
heartbeat. `stale_unknown` (a hold unknown for `STALE_S`), `old_challenge` and `unresolved` (a journal row tied to
no single token) are for an operator: each non-zero one is also a money alert line (utils/money_alerts,
`vic_recovery_<name>`), and a reader that cannot be built is `vic_recovery_unavailable`. The policies that page
on them: infra/gcp/monitoring/money_path_alerts.json.

OFF BY DEFAULT: runs only with AGENPAS_VIC_RECOVERY_ENABLED=1, and reads only while the hosted client is on
(AGENPAS_VIC_TOKEN_ENABLED) with the issuing or remediation switches the lifecycle already requires.

    POST /admin/scheduler/jobs/vic_recovery/run-now    # one forced run, same path
"""

from __future__ import annotations

import json
import os
import time
from collections import Counter
from typing import Any, Dict

from db import vic_authorizations as ledger, vic_provider_journal as journal
from utils import money_alerts
from utils.logger import logger as pivota_logger

ENABLED_ENV = "AGENPAS_VIC_RECOVERY_ENABLED"
SUMMARY_PREFIX = "vic_recovery: "

SETTLE_S = 120
CHALLENGE_WINDOW_S = 7200
STALE_S = 1800
MAX_PER_RUN = 20
#: Within the scheduler's deadline (services/audit_scheduler, 300 s): one operation makes at most three provider
#: reads (a list by reference, the token, the receipt's re-read), each waiting at most 20 s.
BUDGET_S = 180


def _now() -> int:
    return int(time.time())


async def run_vic_recovery() -> Dict[str, Any]:
    if os.getenv(ENABLED_ENV) != "1":
        return {"skipped": "disabled"}
    from services.payment_orchestration import vic_hosted
    from services.payment_orchestration.vic_lifecycle import Lifecycle

    try:
        provider = vic_hosted.service_provider()
    except Exception:
        # A bad setting: never fall back to another transport. No summary line: this run is no heartbeat.
        money_alerts.emit("vic_recovery_unavailable", level="error", reason="config")
        return {"skipped": "config"}
    if provider is None:
        return {"skipped": "hosted_off"}
    lifecycle = Lifecycle(provider)
    started = time.monotonic()
    now = _now()
    outcomes: Counter = Counter()
    for scope, operation_id in await ledger.open_operations(
            settled_before=now - SETTLE_S, challenge_since=now - CHALLENGE_WINDOW_S, limit=MAX_PER_RUN):
        if time.monotonic() - started >= BUDGET_S:
            outcomes["deferred"] += 1
            continue
        try:
            outcome = await lifecycle.recover_unattended(scope, operation_id)
            outcomes[outcome.status] += 1
        except Exception:
            outcomes["unavailable"] += 1
    purged = await journal.purge_expired_challenges()
    now = _now()
    counts = await ledger.attention(stale_before=now - STALE_S, challenge_since=now - CHALLENGE_WINDOW_S)
    counts["unresolved"] = await journal.count_unresolved()
    result: Dict[str, Any] = {"read": dict(sorted(outcomes.items())), "purged_links": purged, **counts}
    line = json.dumps(result, sort_keys=True, separators=(",", ":"))
    pivota_logger.info("%s%s", SUMMARY_PREFIX, line)
    for name, count in sorted(counts.items()):
        if count:
            money_alerts.emit("vic_recovery_" + name, level="error", count=count)
    return result
