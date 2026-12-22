#!/usr/bin/env bash
# Alerting for a production environment that had none.
#   infra/gcp/setup_monitoring.sh prod|staging
#   ALERT_EMAIL=someone@example.com infra/gcp/setup_monitoring.sh prod
#
# The 2026-08-22 post-cutover audit found pivota-prod serving live payment traffic with 0 alert
# policies, 0 notification channels, 0 uptime checks and 0 log-based metrics. Every failure below
# was discoverable only by a user reporting it, or by somebody happening to look: LB 5xx, the
# invitation job failing (it runs 1,440x/day), Cloud SQL saturation, a revision that will not
# start, and TLS breaking because an _acme-challenge CNAME was dropped during a zone edit.
#
# WHY THESE FIVE - each is a failure that has already happened here, or would be silent:
#   host is down    the only check that fails when the whole path breaks, DNS included
#   TLS expiring    certs auto-renew; renewal stops SILENTLY if a DNS authorization is removed
#   LB 5xx          the user-visible symptom of nearly everything else
#   job failing     reviews-invitation-send runs every minute; a persistent failure is invisible
#   SQL saturation  this codebase has wedged on pool exhaustion before (2026-08-20 sitemap wedge)
#
# Idempotent: reuses the notification channel, skips existing uptime checks, and replaces alert
# policies by displayName so thresholds can be tuned in git and re-applied.
#
# Uses the Monitoring REST API directly rather than `gcloud alpha monitoring`, which requires the
# alpha component. A missing component makes those commands print an install prompt and exit 0 -
# so `... | wc -l` reads as "0 policies" when the truth is "the command never ran". That is how
# the audit's baseline was nearly mis-measured.
set -euo pipefail

ENV="${1:-}"
case "$ENV" in
  prod)    PROJECT=pivota-prod ;;
  staging) PROJECT=pivota-staging ;;
  *) echo "usage: $0 prod|staging" >&2; exit 2 ;;
esac

# A dedicated rehearsal worker must not read the old shared worker's reports.
REAP_WORKER_SERVICE_NAME="${REAP_WORKER_SERVICE_NAME:-worker}"
if [[ ! "$REAP_WORKER_SERVICE_NAME" =~ ^[a-z]([-a-z0-9]*[a-z0-9])?$ ]] || [ "${#REAP_WORKER_SERVICE_NAME}" -gt 63 ]; then
  echo "REAP_WORKER_SERVICE_NAME must be one exact Cloud Run service name" >&2
  exit 2
fi

GCLOUD="${GCLOUD:-gcloud}"
API="https://monitoring.googleapis.com/v3/projects/$PROJECT"
TOKEN="$("$GCLOUD" auth print-access-token)"

# An alert with no channel is decoration - and an alert pointed at the WRONG channel is worse,
# because the dashboard says "5 policies, all enabled" either way.
#
# This used to default to `gcloud config get-value account`: whoever happened to be logged in when
# the script last ran decided where production pages go. On 2026-08-28 that silently aimed every
# prod alert at an address nobody watches, and the backend sat wedged on database pool exhaustion
# for 5h40m. The uptime check DID detect it - `check_passed` for api.pivota.cc was 0.00 from 12:32
# onward and "prod: host is down" fired correctly. Nobody saw it. Detection was never the problem.
#
# So prod must say the address out loud. Staging keeps the convenience default; it pages no one.
if [ -z "${ALERT_EMAIL:-}" ]; then
  if [ "$ENV" = prod ]; then
    echo "ALERT_EMAIL is required for prod. Set it to the address that is actually READ:" >&2
    echo "  ALERT_EMAIL=you@example.com $0 prod" >&2
    echo "Refusing to infer it from \`gcloud config get-value account\` - that is how prod alerts" >&2
    echo "ended up going to an unwatched inbox (see the comment above this check)." >&2
    exit 2
  fi
  ALERT_EMAIL="$("$GCLOUD" config get-value account 2>/dev/null)"
fi
[ -n "$ALERT_EMAIL" ] || { echo "ALERT_EMAIL empty and no gcloud account set" >&2; exit 2; }

# Public hostname checks belong only to prod. Staging must never probe prod.
HOSTS=()
if [ "$ENV" = prod ]; then
  HOSTS=(api.pivota.cc gateway.pivota.cc mcp.pivota.cc commerce.mcp.pivota.cc ucp.pivota.cc acp.pivota.cc)
fi

api() { # METHOD PATH [BODY]
  if [ -n "${3:-}" ]; then
    curl -sS -m 60 -X "$1" -H "Authorization: Bearer $TOKEN" \
         -H "Content-Type: application/json" -d "$3" "$API/$2"
  else
    curl -sS -m 60 -X "$1" -H "Authorization: Bearer $TOKEN" "$API/$2"
  fi
}

check() { # JSON LABEL   -> abort on an API error rather than reporting success
  python3 -c '
import json, sys
raw = sys.stdin.read().strip()
label = sys.argv[1]
if not raw:
    sys.exit(0)
try:
    d = json.loads(raw)
except ValueError:
    sys.exit(label + " FAILED: non-JSON response: " + raw[:200])
if isinstance(d, dict) and "error" in d:
    sys.exit(label + " FAILED: " + d["error"].get("message", ""))
' "$2" <<<"$1"
}

echo "== notification channel ($ALERT_EMAIL)"
CHANNEL="$(api GET notificationChannels | python3 -c '
import json, sys
d = json.load(sys.stdin)
want = sys.argv[1]
for c in d.get("notificationChannels", []):
    if c.get("type") == "email" and c.get("labels", {}).get("email_address") == want:
        print(c["name"]); break
' "$ALERT_EMAIL")"

if [ -n "$CHANNEL" ]; then
  echo "   reusing $CHANNEL"
else
  BODY="$(python3 -c '
import json, sys
print(json.dumps({"type": "email", "displayName": "pivota " + sys.argv[2] + " alerts",
                  "labels": {"email_address": sys.argv[1]}, "enabled": True}))' "$ALERT_EMAIL" "$ENV")"
  RESP="$(api POST notificationChannels "$BODY")"
  check "$RESP" "create channel"
  CHANNEL="$(python3 -c 'import json,sys; print(json.load(sys.stdin)["name"])' <<<"$RESP")"
  echo "   created $CHANNEL"
fi

# Validate the actual resource after BOTH create and reuse. Explicit UNVERIFIED
# requires verification; omitted/UNSPECIFIED can mean verification is not required.
# Neither a usable API state nor VERIFIED establishes delivery of the current alert:
# a controlled notification and confirmation from the intended recipient are still required.
# https://docs.cloud.google.com/monitoring/api/ref_v3/rest/v3/projects.notificationChannels
#
# `${CHANNEL#projects/*/}` is a SHORTEST-prefix strip: `*` cannot swallow the
# second `/` because the character after `projects/` is `p`, so this yields
# `notificationChannels/<id>`, which `api()` prefixes with the project path. `##`
# would yield a bare id and GET a 404, making the warning fire unconditionally
# and training the reader to ignore it. A test pins the single `#`.
if ! CHANNEL_RESPONSE="$(api GET "${CHANNEL#projects/*/}")"; then
  echo "FAILED: notification channel GET failed; delivery readiness is unknown." >&2
  exit 1
fi
CHANNEL_VERIFIED="$(python3 -c '
import json, sys
raw = sys.stdin.read().strip()
try:
    channel = json.loads(raw)
except ValueError:
    sys.exit("FAILED: notification channel GET returned missing or malformed JSON.")
if not isinstance(channel, dict) or "error" in channel:
    sys.exit("FAILED: notification channel GET returned an invalid resource or API error.")
if channel.get("name") != sys.argv[1] or channel.get("type") != "email":
    sys.exit("FAILED: notification channel GET returned the wrong resource or channel type.")
if channel.get("enabled") is not True:
    sys.exit("FAILED: notification channel is disabled or its enabled state is missing.")
labels = channel.get("labels")
if not isinstance(labels, dict) or labels.get("email_address") != sys.argv[2]:
    sys.exit("FAILED: notification channel recipient does not match ALERT_EMAIL.")
status = channel.get("verificationStatus", "VERIFICATION_STATUS_UNSPECIFIED")
if status not in ("VERIFIED", "UNVERIFIED", "VERIFICATION_STATUS_UNSPECIFIED"):
    sys.exit("FAILED: notification channel verification state is invalid or unsupported.")
print(status)
' "$CHANNEL" "$ALERT_EMAIL" <<<"$CHANNEL_RESPONSE")"
if [ "$CHANNEL_VERIFIED" = UNVERIFIED ]; then
  echo "   WARNING: channel is UNVERIFIED and requires verification before it can function." >&2
  echo "   Complete the channel verification process, then confirm actual alert receipt." >&2
  echo "FAILED: notification channel cannot receive alerts; no policy reconciliation was performed." >&2
  exit 1
elif [ "$CHANNEL_VERIFIED" = VERIFICATION_STATUS_UNSPECIFIED ]; then
  echo "   Channel verification status is omitted/UNSPECIFIED; verification may not be required."
fi
echo "   Channel API state does not prove alert delivery. Confirm a controlled notification"
echo "   with the intended recipient before marking delivery readiness complete."

echo "== uptime checks"
UP="$(api GET uptimeCheckConfigs)"
for h in "${HOSTS[@]}"; do
  NAME="uptime-${h//./-}"
  FOUND="$(python3 -c '
import json, sys
d = json.load(sys.stdin)
for c in d.get("uptimeCheckConfigs", []):
    if c.get("displayName") == sys.argv[1]:
        print(c["name"]); break
' "$NAME" <<<"$UP")"
  if [ -n "$FOUND" ]; then echo "   $h exists"; continue; fi
  BODY="$(python3 -c '
import json, sys
host, name, project = sys.argv[1], sys.argv[2], sys.argv[3]
print(json.dumps({
  "displayName": name,
  "monitoredResource": {"type": "uptime_url", "labels": {"host": host, "project_id": project}},
  "httpCheck": {"path": "/health", "port": 443, "useSsl": True,
                "validateSsl": True, "requestMethod": "GET"},
  "period": "300s", "timeout": "10s",
  "selectedRegions": ["USA_OREGON", "EUROPE", "ASIA_PACIFIC"]}))' "$h" "$NAME" "$PROJECT")"
  RESP="$(api POST uptimeCheckConfigs "$BODY")"
  check "$RESP" "uptime $h"
  echo "   created $h"
done

echo "== log-based metrics"
# "prod: host is down" tells you the service is unreachable. It does not tell you WHY, and on
# 2026-08-28 the why took three hours of log spelunking to establish: every error in the window was
# `PoolCheckoutTimeout: timed out waiting 120.0s for a database connection`, while Cloud SQL sat at
# 28 of 300 connections with 23 of them IDLE. The database was healthy the whole time; the
# application was holding pool slots it never returned.
#
# TWO alternatives and NO `severity>=ERROR`, both load-bearing. The line this
# codebase deliberately emits for the condition is db/database.py's
# `logger.warning("database pool checkout timed out after %.1fs ...")` — a
# WARNING whose text does not contain the class name. Meanwhile the designed
# handling path (utils/db_retry.py -> db_busy_http_exception) turns the exception
# into HTTPException(503), for which FastAPI logs no traceback at all. A filter
# requiring ERROR *and* the class name therefore matches only when the exception
# escapes every classifier — the exact outcome PoolCheckoutTimeout exists to
# prevent. It caught 08-28 and would degrade toward never firing as more of the
# ~15 call sites adopt with_asyncpg_busy_retry: an enabled policy that cannot
# fire, the same defect this PR fixes on the LB 5xx rate.
#
# That distinction is invisible to every other policy here. "Cloud SQL connections high" watches
# num_backends, which was at 9% - it CANNOT catch a leak on the client side, because a leaked
# connection looks identical to an idle one from the server. This metric names the failure directly.
METRIC=pool_checkout_timeout
if "$GCLOUD" logging metrics describe "$METRIC" --project "$PROJECT" >/dev/null 2>&1; then
  echo "   $METRIC exists"
else
  "$GCLOUD" logging metrics create "$METRIC" --project "$PROJECT" \
    --description "Count of PoolCheckoutTimeout - the app cannot obtain a DB connection from its own pool" \
    --log-filter='resource.type="cloud_run_revision" AND (textPayload:"PoolCheckoutTimeout" OR textPayload:"database pool checkout timed out")' \
    --quiet
  echo "   created $METRIC"
fi

# The retailer ingest drain (jobs/retailer_ingest_drain.py) prints ONE summary line per STAGE (an
# execution may run several back to back), sort_keys JSON with json.dumps' default ", " / ": "
# separators (the filters match that spacing), carrying the lane's job counts by status on EVERY
# line, idle ones included:
#   retailer_ingest_drain: {"job_id": "rij_...", "jobs": {"held": 1, "queued": 3}, "outcome": "held", ...}
#
# These are the two conditions the "Cloud Run job failing" policy CANNOT see: the stage was
# recorded, so the execution exits 0. An unexpected exception is NOT here - that exits 1 and is the
# job-failing policy's.
#
#   HELD is a STANDING condition, so it keys on the count (`"held": N`, N >= 1), not only on the
#   stage that produced it: a store waiting for review keeps matching on every tick, idle ticks
#   included, until someone approves or cancels it. `"outcome": "held"` is kept as an alternative so
#   the stage that holds a store alerts even if its line's count predates the transition. The regex
#   cannot match `"outcome": "held"` or `"status": "held"` (a string, not a digit, follows the
#   colon), nor anything inside a reason string (json.dumps escapes those quotes).
#   FAILED is per EVENT (`"status": "failed"` on the stage that gave up). A failed job is terminal
#   and stays failed, so a count-based alert would page forever.
#
# Created OR UPDATED, unlike pool_checkout_timeout above: these filters are keyed on the job's own
# output format, so a change to either side has to reach the live metric on the next run.
RID_HELD_FILTER='resource.type="cloud_run_job" AND resource.labels.job_name="retailer-ingest-drain" AND textPayload:"retailer_ingest_drain: " AND (textPayload=~"\"held\": [1-9]" OR textPayload:"\"outcome\": \"held\"")'
RID_FAILED_FILTER='resource.type="cloud_run_job" AND resource.labels.job_name="retailer-ingest-drain" AND textPayload:"retailer_ingest_drain: " AND textPayload:"\"status\": \"failed\""'
upsert_log_metric() { # NAME DESCRIPTION FILTER
  if [[ "$1" == reap_agentic_poll_* ]]; then
    set -- "$1" "$2" "${3/resource.labels.service_name=\"worker\"/resource.labels.service_name=\"$REAP_WORKER_SERVICE_NAME\"}"
  fi
  if "$GCLOUD" logging metrics describe "$1" --project "$PROJECT" >/dev/null 2>&1; then
    "$GCLOUD" logging metrics update "$1" --project "$PROJECT" --description "$2" --log-filter="$3" --quiet
    echo "   updated $1"
  else
    "$GCLOUD" logging metrics create "$1" --project "$PROJECT" --description "$2" --log-filter="$3" --quiet
    echo "   created $1"
  fi
}
upsert_log_metric retailer_ingest_drain_held \
  "Retailer ingest drain summary lines (one per stage) that saw a HELD job (a store needs review before it can be applied)" \
  "$RID_HELD_FILTER"
upsert_log_metric retailer_ingest_drain_failed \
  "Retailer ingest drain stages that left a job FAILED - the ledger gave up on that store" \
  "$RID_FAILED_FILTER"

# The hourly purchasability sweep's IP breaker (jobs/merchant_purchasability_sweep.py, "AN IP
# THROTTLE STOPS THE RUN"). A trip EXITS 0 - the job is hourly and the job-failing policy pages
# per failed task, so a 14-17 h throttle window would page every hour - and prints one
# `IP_THROTTLE {...}` line whose `"ip_throttled":true` is what this counts. json.dumps there uses
# separators=(",", ":"), hence no space after the colon. Keyed on the JOB too: the nightly
# referral refresh prints the same line and already fails its execution on a trip.
MPS_THROTTLED_FILTER='resource.type="cloud_run_job" AND resource.labels.job_name="merchant-purchasability-sweep" AND textPayload:"IP_THROTTLE " AND textPayload:"\"ip_throttled\":true"'
upsert_log_metric merchant_purchasability_sweep_ip_throttled \
  "Merchant purchasability sweep runs stopped by the IP breaker - many distinct stores throttled the crawl egress at once" \
  "$MPS_THROTTLED_FILTER"

# The Reap agentic purchase rail (jobs/reap_agentic_purchase_poll.py) is a scheduler job on the
# `worker` SERVICE, not a Cloud Run job: it has no task to fail, so "prod: Cloud Run job failing"
# cannot see it, and Cloud Monitoring cannot read the ledger. Everything below keys on the lines
# that job writes. Read on staging 2026-10-01, where the rail is armed - these are whole
# textPayloads, and NEITHER carries a severity:
#   stdout  [2026-10-01 09:39:48,028] INFO - reap_agentic_poll: PollReport(requeued=0, ..., errors=0, skipped_disabled=0, duration_ms=19)
#   stderr  reap_agentic: purchase=rp_... state=needs_enrollment held at enrollment_pending, retry in 30s
# The first is the per-run report, through utils.logger's own stdout handler. The second is what
# every MODULE logger's WARNING/ERROR looks like on this service: nothing configures the root
# logger, so the line leaves through Python's last-resort handler as the bare message on stderr -
# no level name in the text and no severity on the entry. A filter with `severity>=ERROR` would
# be an enabled metric that can never count; these match text only.
#
#   REPORT   every report line. A report is printed by every completed maintenance tick, including missing
#            credentials and disabled provider reads. This is job/retention heartbeat, not arming. It is the input of the "went silent" policy below, not an alert itself.
#   STUCK    a report whose `stuck_over_age` is >= 1. A STANDING condition: every completed maintenance tick
#            repeats it until the purchase moves. `[1-9]` cannot match `stuck_over_age=0`, nor the
#            `stuck_over_age=-1` the job prints when the count could not be taken - that tick is
#            FAILING's (errors=1), not a claim that nothing is stuck.
#   FAILING  (a) a report with `errors` >= 1 - anchored `, errors=` so it is that field and not
#            the tail of some later one; (b) ANY other `reap_agentic_poll: ` line - with the root
#            logger at WARNING the only ones that survive are the job's WARNING and ERROR lines
#            (a raised step, a claim that outlived the loop, 'processing' past the attempt
#            ceiling, a bad dial, a budget spent before the claim); (c) the scheduler runner
#            saying this job's run blew its deadline or would not unwind. The runner quotes the
#            job id with repr(), hence the `.` either side of it.
#
#            A DEPLOY THAT LANDS MID-STEP MUST NOT PAGE, and it writes up to 2 + N lines for a
#            run holding N claims. Two are excluded by text, one is simply not matched:
#              `released on cancellation`  the job's own line, one per claim it was interrupted
#                                          holding. Its `finally` releases them on a cancel
#                                          exactly as it does a leftover - but a leftover on a
#                                          run that FINISHED its loop is a bug and keeps its own
#                                          ERROR text (`STILL CLAIMED after the loop`), which
#                                          this still matches, as does the report's errors=N.
#              `wrapper cancelled`         the runner abandoning the in-flight run.
#              `Job "..." raised an exception`  APScheduler, for the CancelledError that follows.
#            The first of these was missed in the first cut of this filter: measured by review,
#            a real poller cancelled through the real runner with three claimed rows matched 3
#            lines. A run cancelled at its DEADLINE writes the same per-claim lines, and pages
#            anyway through the runner's own `exceeded its ... run deadline` line (c). A run
#            that raises on every tick prints no report, and that is the "went silent" policy's.
REAP_POLL_REPORT_FILTER='resource.type="cloud_run_revision" AND resource.labels.service_name="worker" AND textPayload:"reap_agentic_poll: PollReport("'
REAP_POLL_STUCK_FILTER='resource.type="cloud_run_revision" AND resource.labels.service_name="worker" AND textPayload:"reap_agentic_poll: PollReport(" AND textPayload=~"stuck_over_age=[1-9]"'
REAP_POLL_FAILING_FILTER='resource.type="cloud_run_revision" AND resource.labels.service_name="worker" AND ((textPayload:"reap_agentic_poll: " AND (textPayload=~", errors=[1-9]" OR NOT textPayload:"PollReport(") AND NOT textPayload:"released on cancellation") OR (textPayload=~"scheduler job .reap_agentic_purchase_poll." AND NOT textPayload:"wrapper cancelled"))'
upsert_log_metric reap_agentic_poll_report \
  "Reap agentic purchase poller report lines - one per completed maintenance run, including provider/create pauses" \
  "$REAP_POLL_REPORT_FILTER"
upsert_log_metric reap_agentic_poll_stuck \
  "Reap agentic purchase poller reports that counted a purchase stuck more than 30 minutes past its deadline" \
  "$REAP_POLL_STUCK_FILTER"
upsert_log_metric reap_agentic_poll_failing \
  "Reap agentic purchase poller failures - a report with errors, any warning or error line of the job, or its run deadline exceeded" \
  "$REAP_POLL_FAILING_FILTER"

# Separate queues: neither is an ordinary stuck purchase or a transient poll failure.
REAP_POLL_HUMAN_FILTER='resource.type="cloud_run_revision" AND resource.labels.service_name="worker" AND textPayload:"reap_agentic_poll: PollReport(" AND textPayload=~"checkout_needs_human=[1-9]"'
REAP_POLL_CONTACT_FILTER='resource.type="cloud_run_revision" AND resource.labels.service_name="worker" AND textPayload:"reap_agentic_poll: PollReport(" AND textPayload=~"contact_retention_blocked=[1-9]"'
upsert_log_metric reap_agentic_poll_human \
  "Reap checkout outcomes requiring authenticated human reconciliation" \
  "$REAP_POLL_HUMAN_FILTER"
upsert_log_metric reap_agentic_poll_contact \
  "Reap precheckout purchases held after buyer contact retention elapsed" \
  "$REAP_POLL_CONTACT_FILTER"

# The A2A rail's worker holds a checkout for a human when money MAY have moved
# (services/payment_orchestration/a2a_rail_worker: _hold_before_paying and _checkout_hold). It writes
# `a2a_rail_worker: checkout held for a human purchase=<id> code=<code>` ONCE, when the hold is written;
# every later tick parks the row unread and writes nothing like it. So one line = one new hold.
# The same line, after the hold was written, for a write left pending by a step that crashed (`_hold_crashed_write`, the card
# consent wait's unrecorded answer included) and for an answer that reported money moving (`_park_money_result`). When that write
# raised, was cut or found the claim gone the line ends ` unconfirmed` (and is written again at the next look, if there is one).
# The purchase id stays in the log line only; neither the metric nor the policy carries it.
A2A_CHECKOUT_HELD_FILTER='resource.type="cloud_run_revision" AND resource.labels.service_name="worker" AND textPayload:"a2a_rail_worker: checkout held for a human "'
upsert_log_metric a2a_rail_checkout_held \
  "A2A rail checkouts held for a human (one line per new hold; money may have moved)" \
  "$A2A_CHECKOUT_HELD_FILTER"

# The purchase EVENTS job (jobs/agent_purchase_events.py -> services/payment_orchestration/purchase_events.py), a scheduler
# job on the worker that tells an agent its purchase moved. Nothing pages for it today: every failure below is a WARNING
# through the module logger (the bare message on stderr, as for the Reap lines above), the run still counts as ok, and its
# counts line is a module INFO that prod drops.
#   FAILING    a candidate read that failed (`<rail> candidate read failed`), the consent-wait read that fell back to the
#              plain one (`a2a candidate read without the consent waits`), a purchase whose judgement raised (`detect failed
#              purchase=`), the whole detect raising (`detect failed error_type=`), and the A2A parent heal failing (`a2a
#              parent heal failed`). One line alone is noise (a tick is 30 s by default); the policy needs 10 in 10 minutes.
#   ABANDONED  `hand-over failed ... now=abandoned`: the event reached its attempt ceiling and will never be sent. One line
#              is one lost push; it pages alone. `now=released` (a retry later) is not counted.
#   RUNNER     the scheduler runner saying this job's run blew its deadline or would not unwind (the Reap filter's shape:
#              repr() quotes the id, hence the `.` either side). `wrapper cancelled` is a deploy landing mid-run, not a
#              failure. APScheduler's own `Job "..." raised an exception` is NOT matched, as for the Reap poller: the
#              cancel at every shutdown writes it too.
APE_FAILING_FILTER='resource.type="cloud_run_revision" AND resource.labels.service_name="worker" AND textPayload:"agent_purchase_events: " AND (textPayload:" candidate read failed " OR textPayload:" candidate read without the consent waits " OR textPayload:"agent_purchase_events: detect failed " OR textPayload:" parent heal failed ")'
APE_ABANDONED_FILTER='resource.type="cloud_run_revision" AND resource.labels.service_name="worker" AND textPayload:"agent_purchase_events: hand-over failed " AND textPayload:" now=abandoned"'
APE_RUNNER_FILTER='resource.type="cloud_run_revision" AND resource.labels.service_name="worker" AND textPayload=~"scheduler job .agent_purchase_events." AND NOT textPayload:"wrapper cancelled"'
upsert_log_metric agent_purchase_events_failing \
  "Purchase events job: a failed candidate read, a failed judgement or detect, or a failed A2A parent heal" \
  "$APE_FAILING_FILTER"
upsert_log_metric agent_purchase_events_abandoned \
  "Purchase events job: an event given up on after its last hand-over attempt (one line = one lost push)" \
  "$APE_ABANDONED_FILTER"
upsert_log_metric agent_purchase_events_runner \
  "Purchase events job: the scheduler runner cancelled a run at its deadline or could not unwind it" \
  "$APE_RUNNER_FILTER"

# The A2A rail's poller (jobs/a2a_rail_purchase_poll.py -> a2a_rail_worker.run_tick). Its counts line is a WARNING but a
# quiet tick prints nothing, so it can carry a FAILING metric only, not a "went silent" one (silence is seen by the create
# route's stale heartbeat, which refuses new A2A purchases; nothing pages for it).
#   FAILING    one purchase's step raised (`step failed purchase=`), a sweep or the orphan-token pass failed, the
#              heartbeat write failed (the create route then refuses new purchases), or the runner's deadline / zombie
#              line for this job (`wrapper cancelled` excluded, as above).
#   MONEY      the transport's own line for an answer that carried a money-result card (services/payment_orchestration/
#              a2a_rail.py `_done`): "nothing may act on this answer". The worker parks such a purchase for a human and
#              the held-checkout alert pages for it when the hold is written; this one counts the ANSWER itself, so a
#              money-shaped answer on any action, the ones no hold follows included, is seen.
A2A_POLL_FAILING_FILTER='resource.type="cloud_run_revision" AND resource.labels.service_name="worker" AND ((textPayload:"a2a_rail_worker: step failed " OR textPayload=~"a2a_rail_worker: [a-z_]+ sweep failed " OR textPayload:"a2a_rail_worker: orphan token pass failed " OR textPayload:"a2a_rail_purchase_poll: heartbeat write failed ") OR (textPayload=~"scheduler job .a2a_rail_purchase_poll." AND NOT textPayload:"wrapper cancelled"))'
A2A_MONEY_RESULT_FILTER='resource.type="cloud_run_revision" AND resource.labels.service_name="worker" AND textPayload:"a2a_rail: a money-result card came back on "'
upsert_log_metric a2a_rail_poll_failing \
  "A2A rail poller failures: a step that raised, a failed sweep or orphan pass, a failed heartbeat, or its run deadline" \
  "$A2A_POLL_FAILING_FILTER"
upsert_log_metric a2a_rail_money_result \
  "A2A rail answers that carried a money-result card (the transport's line; nothing may act on such an answer)" \
  "$A2A_MONEY_RESULT_FILTER"

echo "== alert policies"
# Two replies used to be read as good news, and both now ABORT where the run previously went on:
#   * an ERROR DOCUMENT from the list. `d.get("alertPolicies", [])` over {"error": ...} is an empty
#     list, i.e. "this policy does not exist yet" - so the create ran without the delete and left
#     a second policy under the same displayName.
#   * a create reply with NO POLICY NAME in it. check() passes an empty body (curl exit 0, nothing
#     written), so the predecessor was deleted and nothing had replaced it.
# Neither changes what is sent: the bodies come from policy()/promql_policy() and are untouched.
require_policy_name() { # JSON LABEL   -> abort unless the reply is a created policy
  python3 -c '
import json, sys
raw = sys.stdin.read().strip()
label = sys.argv[1]
try:
    d = json.loads(raw)
except ValueError:
    d = None
name = d.get("name") if isinstance(d, dict) else None
if not (isinstance(name, str) and "/alertPolicies/" in name):
    sys.exit(label + " FAILED: the reply carries no policy name, so nothing was created: "
             + (raw[:200] or "an empty reply"))
' "$2" <<<"$1"
}

# Policy generators retain the exact prod payloads. Normalize at BOTH write paths
# so staging cannot inherit prod names, including the new-metric retry path.
environment_policy_name() {
  printf '%s:%s' "$ENV" "${1#prod:}"
}
environment_policy_body() {
  if [ "$ENV" = prod ]; then printf '%s' "$1"; return; fi
  python3 -c '
import json, sys
body = json.loads(sys.argv[1])
for entry in [body, *body.get("conditions", [])]:
    name = entry.get("displayName", "")
    if name.startswith("prod:"):
        entry["displayName"] = sys.argv[2] + name[5:]
print(json.dumps(body))' "$1" "$ENV:"
}

upsert() { # DISPLAY_NAME BODY   -> replace by displayName so thresholds live in git
  set -- "$(environment_policy_name "$1")" "$(environment_policy_body "$2")"
  OLD="$(api GET alertPolicies | python3 -c '
import json, sys
d = json.load(sys.stdin)
if not isinstance(d, dict) or "error" in d:
    sys.exit("list policies FAILED: " + json.dumps(d)[:200])
for p in d.get("alertPolicies", []):
    if p.get("displayName") == sys.argv[1]:
        print(p["name"]); break
' "$1")"
  if [ -n "$OLD" ]; then
    R="$(curl -sS -m 60 -X DELETE -H "Authorization: Bearer $TOKEN" "https://monitoring.googleapis.com/v3/$OLD")"
    check "$R" "delete $1"
  fi
  R="$(api POST alertPolicies "$2")"
  check "$R" "policy $1"
  require_policy_name "$R" "policy $1"
  echo "   $1"
}

# RENOTIFY (optional twelfth argument, e.g. 3600s): the same notificationChannelStrategy as
# promql_policy's RENOTIFY below. Omitted, the JSON is byte for byte what it was before the
# argument existed (tests/test_reap_rail_alerts.py pins the rendered bodies by digest).
policy() { # DISPLAY_NAME DOC FILTER ALIGNER REDUCER GROUPBY COMPARISON THRESHOLD ALIGN_PERIOD DURATION AUTOCLOSE [RENOTIFY]
  python3 -c '
import json, sys
args = sys.argv[1:]
channel = args.pop()
if len(args) not in (11, 12):
    sys.exit("policy: expected 11 arguments plus an optional RENOTIFY, got %d" % len(args))
(name, doc, filt, aligner, reducer, groupby, comparison,
 threshold, align_period, duration, autoclose) = args[:11]
agg = {"alignmentPeriod": align_period, "perSeriesAligner": aligner,
       "crossSeriesReducer": reducer}
if groupby:
    agg["groupByFields"] = groupby.split(",")
strategy = {"autoClose": autoclose}
if len(args) == 12:
    strategy["notificationChannelStrategy"] = [
        {"notificationChannelNames": [channel], "renotifyInterval": args[11]}]
print(json.dumps({
  "displayName": name,
  "documentation": {"content": doc, "mimeType": "text/markdown"},
  "combiner": "OR",
  "conditions": [{
    "displayName": name,
    "conditionThreshold": {
      "filter": filt,
      "aggregations": [agg],
      "comparison": comparison,
      "thresholdValue": float(threshold),
      "duration": duration,
      "trigger": {"count": 1}}}],
  "notificationChannels": [channel],
  "alertStrategy": strategy}))' "$@" "$CHANNEL"
}

# RENOTIFY (optional, e.g. 3600s) re-sends the notification for an incident that is still open:
# alertStrategy.notificationChannelStrategy[].renotifyInterval, which the API bounds to between 30
# minutes and 24 hours. Omitted, the JSON is byte for byte what it was before the argument existed
# - upsert() deletes and re-creates, so a field added to every policy here would land on the live
# load-balancer policy on the next run.
#
# NEW_METRIC (optional, the literal word) sets disableMetricValidation on the condition. A PromQL
# policy is otherwise refused unless every metric it names already has a descriptor, and a log
# metric this script created seconds ago may not have one yet; with the check off the policy is
# accepted, evaluates to nothing until the metric exists, and to data after. Use it only for a
# metric this script creates, and keep the name under test: the API will no longer catch a typo.
# Optional trailing SEVERITY= and SUBJECT= arguments affect only the policy that opts in.
# A subject can name the labels retained by a PromQL aggregation instead of relying on the
# default resource display name (which is missing for an ungrouped PromQL sum).
promql_policy() { # DISPLAY_NAME CONDITION_NAME DOC QUERY DURATION EVAL_INTERVAL AUTOCLOSE [RENOTIFY [NEW_METRIC]] [SEVERITY=...] [SUBJECT=...]
  python3 -c '
import json, sys
args = sys.argv[1:]
channel = args.pop()
metadata = {}
while args and args[-1].startswith(("SEVERITY=", "SUBJECT=")):
    key, value = args.pop().split("=", 1)
    if key in metadata or not value:
        sys.exit("promql_policy: duplicate or empty " + key)
    metadata[key] = value
if "SEVERITY" in metadata and metadata["SEVERITY"] not in {"WARNING", "ERROR", "CRITICAL"}:
    sys.exit("promql_policy: unsupported severity " + repr(metadata["SEVERITY"]))
(name, condition_name, doc, query, duration, evaluation_interval, autoclose) = args[:7]
condition = {"query": query, "duration": duration, "evaluationInterval": evaluation_interval}
strategy = {"autoClose": autoclose}
if len(args) > 7:
    strategy["notificationChannelStrategy"] = [
        {"notificationChannelNames": [channel], "renotifyInterval": args[7]}]
if len(args) > 8:
    if args[8] != "NEW_METRIC":
        sys.exit("promql_policy: the ninth argument can only be NEW_METRIC, got " + repr(args[8]))
    condition["disableMetricValidation"] = True
body = {
  "displayName": name,
  "documentation": {"content": doc, "mimeType": "text/markdown"},
  "combiner": "OR",
  "conditions": [{
    "displayName": condition_name,
    "conditionPrometheusQueryLanguage": condition}],
  "notificationChannels": [channel],
  "alertStrategy": strategy}
if "SEVERITY" in metadata:
    body["severity"] = metadata["SEVERITY"]
if "SUBJECT" in metadata:
    body["documentation"]["subject"] = metadata["SUBJECT"]
print(json.dumps(body))' "$@" "$CHANNEL"
}

# A policy over a log metric THIS RUN may have created seconds ago. Monitoring rejects such a
# policy until the metric's descriptor is visible to it - "Cannot find metric(s) that match type
# ... If a metric was created recently, it could take up to 10 minutes to become available" - and
# through upsert() that rejection would abort the whole run from check(). That wording is the
# API's as it has been reported, NOT captured by running this script: the match below is on two
# fragments of it, and if the real text carries neither, the first run stops at check() with the
# API's own message after every upsert() above has completed. Re-running ten minutes later is the
# remedy either way. So, for these only:
#
#   * CREATE FIRST, DELETE AFTER. upsert() deletes the old policy and then posts the new one, so a
#     rejected post leaves NO policy. Here the old one (every one carrying this displayName - a
#     run that died between the two steps leaves a pair) is removed only once its replacement
#     exists, so a failed run leaves whatever was live exactly as it was.
#   * THAT ONE REJECTION is waited out, NEW_METRIC_RETRY_SECONDS at a time, on a budget of
#     NEW_METRIC_TRIES shared by every policy that goes through here (10 minutes by default, not
#     10 minutes each). ANY OTHER API error still aborts through check(), as everywhere else.
#   * THE LIST MUST BE A LIST AND THE CREATE MUST NAME A POLICY, as in upsert() - an error
#     document read as "no predecessors" leaves a duplicate, and an empty create reply read as
#     success deletes the predecessor of a policy that was never made. Both abort.
#   * OUT OF BUDGET, the policy is DEFERRED, not fatal: its name is kept, the run carries on to
#     the summary, and the script exits 1 at the very end saying which policies to re-run for.
#     Every policy posted through upsert() above has already been written by then.
NEW_METRIC_TRIES="${NEW_METRIC_TRIES:-20}"
NEW_METRIC_RETRY_SECONDS="${NEW_METRIC_RETRY_SECONDS:-30}"
NEW_METRIC_DEFERRED=""
upsert_on_new_metric() { # DISPLAY_NAME BODY
  set -- "$(environment_policy_name "$1")" "$(environment_policy_body "$2")"
  local stale old resp err
  stale="$(api GET alertPolicies | python3 -c '
import json, sys
d = json.load(sys.stdin)
if not isinstance(d, dict) or "error" in d:
    sys.exit("list policies FAILED: " + json.dumps(d)[:200])
for p in d.get("alertPolicies", []):
    if p.get("displayName") == sys.argv[1]:
        print(p["name"])
' "$1")"
  while :; do
    resp="$(api POST alertPolicies "$2")"
    err="$(python3 -c '
import json, sys
try:
    d = json.loads(sys.stdin.read() or "{}")
except ValueError:
    d = {}
if isinstance(d, dict) and "error" in d:
    print(d["error"].get("message", ""))
' <<<"$resp")"
    case "$err" in
      *"Cannot find metric"*|*"could take up to 10 minutes"*)
        if [ "$NEW_METRIC_TRIES" -le 0 ]; then
          NEW_METRIC_DEFERRED="${NEW_METRIC_DEFERRED}${NEW_METRIC_DEFERRED:+, }$1"
          echo "   DEFERRED $1 - its log metric is not visible to Monitoring yet" >&2
          return 0
        fi
        NEW_METRIC_TRIES=$((NEW_METRIC_TRIES - 1))
        echo "   $1: log metric not visible to Monitoring yet, retrying in ${NEW_METRIC_RETRY_SECONDS}s"
        sleep "$NEW_METRIC_RETRY_SECONDS"
        ;;
      *) break ;;
    esac
  done
  check "$resp" "policy $1"
  # Nothing is deleted until the reply NAMES the policy it created.
  require_policy_name "$resp" "policy $1"
  for old in $stale; do
    resp="$(api DELETE "${old#projects/*/}")"
    check "$resp" "delete $1"
  done
  echo "   $1"
}

if [ "${#HOSTS[@]}" -gt 0 ]; then
upsert "prod: host is down" "$(policy \
  "prod: host is down" \
  "An uptime check against a public pivota.cc host is failing. This is the only alert that fires when the whole path breaks - DNS, load balancer, TLS or the service itself." \
  'metric.type="monitoring.googleapis.com/uptime_check/check_passed" AND resource.type="uptime_url"' \
  ALIGN_FRACTION_TRUE REDUCE_MEAN resource.label.host COMPARISON_LT 0.6 300s 300s 3600s)"

upsert "prod: TLS certificate expiring" "$(policy \
  "prod: TLS certificate expiring" \
  "A certificate is within 14 days of expiry. These are Certificate-Manager MANAGED certs that renew automatically, so this firing means renewal is BLOCKED - almost always because an _acme-challenge CNAME was removed from the pivota.cc zone. Fix the DNS authorization before the cert actually expires." \
  'metric.type="monitoring.googleapis.com/uptime_check/time_until_ssl_cert_expires" AND resource.type="uptime_url"' \
  ALIGN_MIN REDUCE_MIN resource.label.host COMPARISON_LT 14 3600s 3600s 86400s)"
fi

# Preserve the 1% ratio and 10-minute windows as traffic changes. Retain LB/backend identity on
# BOTH sides of the ratio: a project-wide sum hid which backend failed and let healthy backends
# dilute it. On 2026-10-27 that also produced a notification "on __missing__" with no severity.
# Keep edge failures with an unassigned backend in scope; do not filter backend_target_name.
upsert "prod: load balancer 5xx" "$(promql_policy \
  "prod: load balancer 5xx" \
  "LB 5xx ratio > 1% over 10m" \
  'The external load balancer/backend is returning more than 1% 5xx over a rolling 10-minute window, sustained for 10 minutes. Project: ${metric_or_resource.label.project_id}; forwarding rule: ${metric_or_resource.label.forwarding_rule_name}; backend: ${metric_or_resource.label.backend_target_name}. Inspect load-balancer request logs and the corresponding service request/error logs. A revision that will not start, database saturation, or an unhandled exception can cause this user-visible failure. An unassigned backend can indicate an edge routing failure.' \
  'sum by (project_id, forwarding_rule_name, backend_target_name) (rate(loadbalancing_googleapis_com:https_request_count{monitored_resource="https_lb_rule",response_code_class="500"}[10m])) / sum by (project_id, forwarding_rule_name, backend_target_name) (rate(loadbalancing_googleapis_com:https_request_count{monitored_resource="https_lb_rule"}[10m])) > 0.01' \
  600s 60s 3600s SEVERITY=ERROR \
  'SUBJECT=LB 5xx >1%: ${metric_or_resource.label.project_id} / ${metric_or_resource.label.forwarding_rule_name} / ${metric_or_resource.label.backend_target_name}')"

# ONE FAILED TASK ATTEMPT OPENS AN INCIDENT: DURATION 0s, not 300s. completed_task_attempt_count is
# a sparse per-attempt DELTA: a failed attempt is ONE 5-minute aligned point of 1, then explicit 0s.
# A 300s duration asks that lone point to hold the condition true for a full 300s, which it does only
# on the boundary - sometimes, not reliably. relgraph-sync failed BOTH attempts every night from
# 2026-10-22 to 2026-10-31 (and 2026-10-02 to 2026-10-08 before that) and nobody was paged. The
# drain and Reap policies above already use 0s for the same reason: a sparse count writes no run of
# points for a duration timer to watch.
#
# AD HOC JOBS ARE EXCLUDED; every other failed execution pages. With 0s, a one-off that exits non-zero
# ON PURPOSE (a GATE_CLOSED, a refused migration, an exit-3/4/5 verdict) or on a typo would page too:
# 2026-10-03..11-02 that was 62 of 201 failed 5-minute windows, across 47 ad hoc jobs. An ad hoc job
# is owned by whoever launched it and watched by them; nobody else can act on its failure. Excluded:
#   .+-[0-9]+         a name ending in a number: scripts/ops/run_oneoff_job.sh's $JOB_PREFIX-$$-$RANDOM
#                     (oneoff-43396-3521, census-seeds-43121-1210), deploy_worker.sh's
#                     verify-worker-$$-$RANDOM, restore_to_cloudsql.sh's killconns-$$ and verify-import-$$,
#                     and hand-named runs like reap-iconic-catalog-<hash>-1004210000. 44 jobs, 43 windows.
#   .+-20YYMMDD[hhmmss][-...]  a job named for its launch date, by hand: krave-schema-256-ro-20261004-prod
#                     and verify-lb-ck-20261027-<hash> are the two the rule above misses; in the last week
#                     also sgc-census*-2026103108... and deal-census-adr027-20261029115547 (no failures).
#   oneoff-           run_oneoff_job.sh's default JOB_PREFIX (all 11 seen also end in a number).
#   verify-           ad hoc verification jobs (3 seen, all also caught above).
#   eval-             eval-sql-runner, the eval-clone SQL runner, whose gates exit non-zero. 1 job, 17 windows.
# Read back 2026-11-02 (timeSeries.list, read-only): Monitoring accepts this exact filter; of the 61
# jobs with a failed attempt in the 30 days it keeps 14 - all 13 scheduled ones that failed - and drops
# 47 (every one ad hoc, none with a Cloud Scheduler trigger). One one-off name fits none of these and
# still pages (relgraph-health-<hash>, 1 window in 30 days).
# A NEW SCHEDULED JOB MUST NOT be named like these: ending in -<digits>, carrying a -20YYMMDD date, or
# starting with oneoff-, verify- or eval- would make its failures silent.
# tests/test_monitoring_policy_snapshot.py checks every literal job name infra/gcp/ and scripts/ create,
# schedule or execute, and the triggers live in prod on 2026-11-02, against the exclusions; and checks
# that the templated ad hoc names there (killconns-$$, verify-import-$$, ...) ARE excluded.
#
# ONE INCIDENT PER FAILED EXECUTION, about. A first attempt that fails and is retried is recorded as
# result="retried", not "failed" (read back for relgraph-sync 2026-10-31: attempt 0 retried at 11:11Z,
# attempt 1 failed at 11:42Z), so only the LAST attempt counts here, and a retry that succeeds pages
# nothing. In the 30 days to 2026-11-02 every failing job had at most one failed attempt per 5 minutes,
# so with these exclusions prod would have had 136 incidents, ~4.5 a day: 90 from the three scheduled
# jobs that failed every day (external-seed-sentinel-nongrowth, store-audit-commerce-reprobe-enqueue,
# store-audit-ucp-reprobe-enqueue), relgraph-sync 19, the rest 1-5 each. The incident closes when the
# 300s window rolls past the failed point (~5 minutes): one email per failed execution, plus its close.
# RENOTIFY 3600s is for a job that keeps failing (reviews-invitation-send runs every minute: the
# window never empties and the incident stays open), so one missed email is not the only page.
#
# STAGING TOO: environment_policy_body() renames this same body to "staging: Cloud Run job failing", so
# the next `setup_monitoring.sh staging` gives staging the same 0s, renotify and exclusions, paging the
# staging channel (by default whoever runs the script). Its 7 failed attempts in the same 30 days were
# all ad hoc and excluded: 0 incidents.
#
# A job that fails and then stays SILENT - never runs again - is invisible here; for relgraph-sync
# that is "prod: relgraph-sync has not succeeded in a day" at the end of this file.
upsert "prod: Cloud Run job failing" "$(policy \
  "prod: Cloud Run job failing" \
  "A Cloud Run job task attempt FAILED (one failed attempt opens this; the job is named in the incident). Ad hoc jobs are not watched (names ending -<digits>, as scripts/ops/run_oneoff_job.sh makes them, names carrying a -20YYMMDD launch date, or names starting oneoff-, verify- or eval-): whoever launched one owns its failure. reviews-invitation-send runs every minute and relgraph-sync daily; a persistent failure in either is otherwise completely silent - relgraph-sync failed every night from 2026-10-22 to 2026-10-31 without a page, when this policy needed the failure to hold for 5 minutes. Only an execution's LAST attempt counts (a retried attempt is result=retried), so a failed execution opens one incident and a retry that succeeds opens none. The incident closes about 5 minutes after the failed attempt; while a job keeps failing it stays open and repeats hourly. Read the execution's logs: \`gcloud run jobs executions list --job JOB --region us-west1\`. For retailer-ingest-drain, a failure here is an UNEXPECTED exception (the run is recorded as outcome=error in retailer_ingest_runs); stages that end held or failed exit 0 and page through their own retailer-ingest policies instead." \
  'metric.type="run.googleapis.com/job/completed_task_attempt_count" AND resource.type="cloud_run_job" AND metric.label.result="failed" AND NOT resource.label.job_name = monitoring.regex.full_match(".+-[0-9]+") AND NOT resource.label.job_name = monitoring.regex.full_match(".+-20[0-9]{6}([0-9]{6})?(-.+)?") AND NOT resource.label.job_name = starts_with("oneoff-") AND NOT resource.label.job_name = starts_with("verify-") AND NOT resource.label.job_name = starts_with("eval-")' \
  ALIGN_SUM REDUCE_SUM resource.label.job_name COMPARISON_GT 0 300s 0s 3600s 3600s)"

# A 300s alignment covers several 60s samples; empty windows must not reset the duration timer.
# This is continuous job occupancy (running_executions > 0 for 5h), not per-execution age: one wedged
# run or runs chained back to back both fire it; two short overlapping runs do not.
# FIVE HOURS since 2026-10-20 (was two; the owner): the nightly reviews up to 10,000 labels at concurrency
# 12 (setup_scheduler.sh relgraph_sync_env). Measured 2026-10-20: 3,000 at 16 in ~37 minutes after a
# ~31-minute build, so 10,000 at 12 is ~3.0-4.0 h a normal night and four hours left ~40 minutes of
# margin. Five still warns an hour before the 21600s task timeout ends a wedged attempt.
upsert "prod: relgraph-sync running over five hours" "$(policy \
  "prod: relgraph-sync running over five hours" \
  "relgraph-sync has running executions continuously for five hours. The daily run reviews up to 10,000 labels at concurrency 12 and takes ~3.0-4.0 hours (build ~30 minutes, review ~2.5-3.5 hours); the inner step timeout is 300 minutes. Task timeout is 21600s with max-retries 1, so a wedged task can remain alive well after the expected run. It fires on continuous occupancy of five hours or more, whether one wedged run or runs chained back to back; two short overlapping runs do not trip it. Sampling/visibility lag can delay the alert several minutes." \
  'metric.type="run.googleapis.com/job/running_executions" AND resource.type="cloud_run_job" AND resource.label.job_name="relgraph-sync"' \
  ALIGN_MAX REDUCE_SUM resource.label.job_name COMPARISON_GT 0 300s 18000s 18000s)"

# RETIRED NAMES. upsert() replaces a policy by displayName, so a renamed policy would leave its old
# one live and firing. Each old name is deleted here, after its successor above has been written, and
# the run then re-lists to prove it: the old name gone, exactly one successor live. The listing goes
# into a variable, NOT the for-list: a command substitution that fails in a for-list is just an empty
# list, so a listing error would retire nothing and report success (2026-10-20 review).
retire_policy() { # OLD_DISPLAY_NAME SUCCESSOR_DISPLAY_NAME
  set -- "$(environment_policy_name "$1")" "$(environment_policy_name "$2")"
  local olds old resp
  olds="$(api GET alertPolicies | python3 -c '
import json, sys
d = json.load(sys.stdin)
if not isinstance(d, dict) or "error" in d:
    sys.exit("list policies FAILED: " + json.dumps(d)[:200])
for p in d.get("alertPolicies", []):
    if p.get("displayName") == sys.argv[1]:
        print(p["name"])
' "$1")" || { echo "!! retire $1: listing alert policies FAILED; nothing retired" >&2; exit 1; }
  for old in $olds; do
    resp="$(api DELETE "${old#projects/*/}")"
    check "$resp" "retire $1"
    echo "   retired $1"
  done
  api GET alertPolicies | python3 -c '
import json, sys
d = json.load(sys.stdin)
if not isinstance(d, dict) or "error" in d:
    sys.exit("retire check: list policies FAILED: " + json.dumps(d)[:200])
names = [p.get("displayName") for p in d.get("alertPolicies", [])]
if sys.argv[1] in names:
    sys.exit("retire check FAILED: " + sys.argv[1] + " is still live")
if names.count(sys.argv[2]) != 1:
    sys.exit("retire check FAILED: expected one " + sys.argv[2] + ", found %d" % names.count(sys.argv[2]))
' "$1" "$2"
  echo "   checked: $1 absent, $2 live"
}
retire_policy "prod: relgraph-sync running over two hours" "prod: relgraph-sync running over five hours"
# The four-hour name lived only in this change's review (never reconciled); retired in case a run wrote it.
retire_policy "prod: relgraph-sync running over four hours" "prod: relgraph-sync running over five hours"

upsert "prod: Cloud SQL connections high" "$(policy \
  "prod: Cloud SQL connections high" \
  "Postgres backends are above 80% of max_connections (300). This codebase has wedged on pool exhaustion before - see the 2026-08-20 sitemap incident, where a plan built without statistics opened enough connections to exhaust the pool. Look for a stuck query or a revision that will not scale down." \
  'metric.type="cloudsql.googleapis.com/database/postgresql/num_backends" AND resource.type="cloudsql_database"' \
  ALIGN_MAX REDUCE_SUM "" COMPARISON_GT 240 300s 300s 3600s)"

# EVERY POLICY OVER A LOG METRIC THIS SCRIPT CREATES goes through `upsert_on_new_metric`, from here
# down: Monitoring takes up to 10 minutes to see a new log metric, and plain `upsert` aborts the run
# on "Cannot find metric(s)" (2026-10-08, the purchasability policy below). In prod these three
# metrics are long-standing, but a brand-new project's first run would abort right here, before every
# policy after it. The waiting writer retries, defers past its budget, and creates before it deletes.
# tests/test_reap_rail_alerts.py holds the rule from the filters: no plain `upsert` reads a user metric.
upsert_on_new_metric "prod: database pool exhausted" "$(policy \
  "prod: database pool exhausted" \
  "The backend cannot get a connection from its own pool (PoolCheckoutTimeout). Check Cloud SQL num_backends FIRST: if it is low - it was 28/300 on 2026-08-28 - the database is fine and the application is leaking pool slots, so restarting the revision restores service while the leak is found. There is no liveness probe on the web service, so a wedged instance is never recycled on its own." \
  'metric.type="logging.googleapis.com/user/pool_checkout_timeout" AND resource.type="cloud_run_revision"' \
  ALIGN_SUM REDUCE_SUM resource.label.service_name COMPARISON_GT 0 300s 300s 3600s)"

# DURATION 0s, not the 300s the pool policy uses: a log-based counter writes no points between
# matching lines, so a condition that must hold for 300s can miss a lone event entirely.
#
# HELD aligns over 3600s, TWICE the drain's 30-minute cadence. While a store is held every tick
# matches, so the hour-wide sum never drops to 0 between ticks and this stays ONE open incident
# rather than a fresh email every half hour; it closes about an hour after the last held job is
# approved or cancelled. It also closes if the trigger is PAUSED - no executions, no lines - so a
# disarmed drain with a held store is silent: check the ledger before disarming.
# FAILED is a one-off event and keeps the 300s window.
upsert_on_new_metric "prod: retailer ingest held for review" "$(policy \
  "prod: retailer ingest held for review" \
  "At least one retailer ingest job is HELD: a BLOCK flag stopped the store and nothing is written until someone decides. This stays open while any job is held. Read the flags: \`SELECT id, domain, brand, status_reason FROM retailer_ingest_jobs WHERE status = 'held'\` and the job's latest retailer_ingest_runs row (checks, flags). Then approve (optionally excluding handles or accepting flag keys) or cancel it via db/retailer_ingest.py approve()/cancel()." \
  'metric.type="logging.googleapis.com/user/retailer_ingest_drain_held" AND resource.type="cloud_run_job"' \
  ALIGN_SUM REDUCE_SUM resource.label.job_name COMPARISON_GT 0 3600s 0s 3600s)"

upsert_on_new_metric "prod: retailer ingest job failed" "$(policy \
  "prod: retailer ingest job failed" \
  "A retailer-ingest-drain stage left a job FAILED: crawl capped or failed, currency unproven, retry budget spent, apply refused (MAY BE PARTIAL), or the apply gate / read-back disagreed. The execution itself exited 0, so the Cloud Run job-failing policy does not fire for this. Read \`SELECT id, domain, brand, status_reason FROM retailer_ingest_jobs WHERE status = 'failed' ORDER BY updated_at DESC\` and the job's latest retailer_ingest_runs row." \
  'metric.type="logging.googleapis.com/user/retailer_ingest_drain_failed" AND resource.type="cloud_run_job"' \
  ALIGN_SUM REDUCE_SUM resource.label.job_name COMPARISON_GT 0 300s 0s 3600s)"

# ONE INCIDENT PER THROTTLE WINDOW, not one per hour: aligned over 7200 s, twice the sweep's hourly
# cadence, so while every run trips the sum never drops to 0 between runs (the same reasoning as
# "held for review" above, at the sweep's cadence). It closes ~2 h after the last tripped run.
# `upsert_on_new_metric`, NOT `upsert`: its log metric is created by THIS script (above), and
# Monitoring takes up to 10 minutes to see a new metric. With plain `upsert` the first prod run
# (2026-10-08) aborted here with "Cannot find metric(s)", before the five Reap policies below; this
# defers the policy instead, and creates before it deletes, so a re-run can never leave it missing.
upsert_on_new_metric "prod: purchasability sweep IP-throttled" "$(policy \
  "prod: purchasability sweep IP-throttled" \
  "The hourly merchant-purchasability-sweep stopped itself: enough distinct Shopify stores throttled the crawl egress (429 / 503 + Retry-After / Cloudflare challenge) that it stopped contacting merchants. The execution exited 0 on purpose. Nothing is demoted by a throttle, but a positive window is only RENEWED by a positive check: a throttle longer than the 72 h TTL ages every merchant to browse_only, and with MERCHANT_PURCHASABILITY_ENFORCE on, the Reap rail then refuses them. A fresh NAT IP did not help on 2026-10-07. Read the job's IP_THROTTLE lines and docs/runbooks/merchant_purchasability.md, \"An IP throttle stops the run\"." \
  'metric.type="logging.googleapis.com/user/merchant_purchasability_sweep_ip_throttled" AND resource.type="cloud_run_job"' \
  ALIGN_SUM REDUCE_SUM resource.label.job_name COMPARISON_GT 0 7200s 0s 7200s)"

# The Reap agentic purchase rail. Five policies over the five log metrics above; the runbook
# for all of them is docs/runbooks/reap_agentic_purchase.md, "Alerts".
#
# STUCK aligns over 900s. The armed poller reports every 30s, but one run may legitimately take
# most of its 600s run deadline, and the window must outlast the longest gap between two reports
# or a standing condition becomes a fresh incident per slow tick. DURATION 0s for the reason the
# drain policies give: a log counter writes no points between matching lines.
upsert_on_new_metric "prod: Reap purchase stuck over 30 minutes" "$(policy \
  "prod: Reap purchase stuck over 30 minutes" \
  "The Reap purchase poller reported stuck_over_age >= 1: at least one purchase is more than 30 minutes past the last moment the rail's own rules allow it to stay in its state. In quoting, processing and resolving that is 30 minutes in the state - and processing means the buyer APPROVED and the payment has no outcome yet. A buyer still on a live hosted page is NOT counted: needs_enrollment and awaiting_approval count only when the expire sweep should have taken the row 30 minutes ago. Find them: \`SELECT id, state, state_entered_at, last_error_code, attempts, claimed_by, hosted_url_expires_at FROM reap_agentic_purchases WHERE state IN ('resolving','needs_enrollment','quoting','awaiting_approval','processing') ORDER BY state_entered_at\`. Do NOT fail a processing row before reconciling its checkout with Reap. This stays open while any purchase is stuck. Runbook: docs/runbooks/reap_agentic_purchase.md, Alerts." \
  'metric.type="logging.googleapis.com/user/reap_agentic_poll_stuck" AND resource.type="cloud_run_revision"' \
  ALIGN_SUM REDUCE_SUM resource.label.service_name COMPARISON_GT 0 900s 0s 3600s)"

upsert_on_new_metric "prod: Reap purchase poller failing" "$(policy \
  "prod: Reap purchase poller failing" \
  "The Reap purchase poller on the worker service logged a failure: a report line with errors >= 1, a warning or error line of its own (advance RAISED, a claim STILL CLAIMED after the loop, purchases in processing at or past max_attempts, a count that could not be taken, a dial outside its bounds, the run budget spent before the claim), or the scheduler cancelled its run at the 600s deadline. Read the lines: worker service logs, textPayload containing reap_agentic_poll. The messages carry purchase ids and exception TYPES only. Runbook: docs/runbooks/reap_agentic_purchase.md, Alerts and When errors > 0." \
  'metric.type="logging.googleapis.com/user/reap_agentic_poll_failing" AND resource.type="cloud_run_revision"' \
  ALIGN_SUM REDUCE_SUM resource.label.service_name COMPARISON_GT 0 300s 0s 3600s)"

# SILENT is "the heartbeat WAS there and has STOPPED", not "there is no heartbeat". The left side
# needs a report line in the 24 hours before the last 15 minutes; `unless` then drops it while the
# last 15 minutes still have one. An environment that has never been armed has no series, the left
# side is an empty vector, and the policy cannot fire. Arming the rail arms the alert; nothing has
# to be switched on with it. Checked 2026-10-01 through the PromQL query API (read-only): this
# shape answers an empty vector in pivota-prod, where REAP_AGENTIC_ENABLED is unset; and over an
# existing log metric there (retailer_ingest_drain_failed) it answers a value when the earlier
# window has lines and the later one has none, and nothing when both have them.
#
# sum_over_time, NOT increase or rate: in PromQL a log counter is a per-minute DELTA sample (the
# count for that minute, zero-filled only next to a match), not a cumulative counter, so increase()
# reads every drop as a reset - it answered 12 for a week whose samples add up to 11.
#
# THE NUMBERS, and the documentation each one leans on:
#   15m   of silence, then the 300s duration: ~20 minutes to fire. One run can take its whole 600s
#         deadline between two reports, and a log-based metric "may take up to 10 minutes" to
#         reach Monitoring (logging/docs/logs-based-metrics/troubleshooting), so a 10-minute
#         window could read empty over a healthy poller.
#   24h   of look-back, the most the platform allows here: "You can only alert on the most recent
#         25 hours of data for ... user-defined Log-Based metrics", and "the sum of your retest
#         window, alignment period, and any time shift caused by using the offset modifier must
#         be at most 25 hours" (monitoring/promql/promql-in-alerting). 5m + 24h + 15m = 24h20m.
#   3600s renotify: while the incident is open the email repeats hourly, so one missed message is
#         not the only page. The API allows 30 minutes to 24 hours (AlertStrategy.
#         NotificationChannelStrategy.renotifyInterval). No other policy in this file sets it.
#
# WHAT THIS CANNOT DO. 24 hours after the last report the left side is empty, the condition stops
# being true and the incident closes - fixed or not. From then on a dead poller produces NO signal
# from any of the five policies: the other four require lines from a running poller.
# Maintenance heartbeat continues with creation or provider reads disabled, including missing
# credentials. Deliberately pausing the scheduler or excluding the job stops reports; snooze
# this policy for that maintenance window until scheduling resumes or the 24 hours run out.
upsert_on_new_metric "prod: Reap purchase poller went silent" "$(promql_policy \
  "prod: Reap purchase poller went silent" \
  "report line present in the last 24h, absent for 15m" \
  "The Reap purchase poller was printing its per-run report and has printed none for about 20 minutes. Scheduled maintenance reports have stopped; privacy sweeps and purchase progression may be delayed. Check worker readiness, /__scheduler_health, the job allowlist, deliberate scheduler maintenance and exceptions before the report. Maintenance heartbeat continues when creation or provider reads are disabled, including missing Reap credentials; those flags alone do not explain silence. This repeats hourly while it is open. For a deliberate scheduler pause, snooze the policy for the reviewed maintenance window; do not infer failed or unpaid checkout outcomes from silence. The condition stops being true 24 hours after the last report, fixed or not, and after that a dead poller raises nothing. It cannot fire in an environment that printed no report in the previous 24 hours. Runbook: docs/runbooks/reap_agentic_purchase.md, Alerts." \
  '(sum(sum_over_time(logging_googleapis_com:user_reap_agentic_poll_report{monitored_resource="cloud_run_revision"}[24h] offset 15m)) > 0) unless (sum(sum_over_time(logging_googleapis_com:user_reap_agentic_poll_report{monitored_resource="cloud_run_revision"}[15m])) > 0)' \
  300s 60s 3600s 3600s NEW_METRIC)"


upsert_on_new_metric "prod: Reap checkout needs human reconciliation" "$(policy \
  "prod: Reap checkout needs human reconciliation" \
  "The poller counted checkout_needs_human >= 1. Two cohorts count here. (1) A stored checkout (awaiting_approval or processing) classified checkout_unresolvable: repeated permanent checkout read failures, a checkout with no safe approval link, or an operator-found checkout that Reap reports COMPLETED. (2) A parked checkout create (state quoting): the worker sent POST /agentic/checkouts and never established the response, so a checkout MAY EXIST at Reap for that dispatch key even though the purchase stores no checkout id; legacy quoting rows with no dispatch tracking count here too. Each needs authenticated provider evidence and an audited operator decision. Keep the purchase nonterminal. Do not create a replacement or re-create under a new key. Do not mark a create not-created without Reap confirmation. Do not fail an uncertain payment or copy buyer contact back by hand. List and resolve through python -m jobs.reap_operator (list-needs-human, list-parked, resolve-parked, resolve-checkout; dry run first, --apply needs --operator, --expect-env, --expect-database and --evidence-verified), which calls services.reap_checkout_recovery.list_parked_dispatches, resolve_parked_dispatch and resolve_checkout_manually. Runbook: docs/runbooks/reap_agentic_purchase.md, Checkout reads requiring human reconciliation, Audited manual resolution of classified checkout uncertainty and Parked checkout create." \
  'metric.type="logging.googleapis.com/user/reap_agentic_poll_human" AND resource.type="cloud_run_revision"' \
  ALIGN_SUM REDUCE_SUM resource.label.service_name COMPARISON_GT 0 900s 0s 3600s)"

upsert_on_new_metric "prod: Reap buyer contact retention blocked" "$(policy \
  "prod: Reap buyer contact retention blocked" \
  "The poller counted contact_retention_blocked >= 1: a resolving, needs_enrollment or quoting purchase whose buyer contact the retention cap (REAP_AGENTIC_CONTACT_MAX_AGE_SECONDS) erased. The purchase and its payment evidence remain, and it makes no new quote or checkout. Usually the buyer has not come back yet. Its owner view says contact_reentry_required=true, and only the buyer's own agent can restore contact: POST /agent/v2/commerce/reap/purchases/{purchase_id}/resume with the identical original request, which needs the create gate on. If nobody resumes within REAP_AGENTIC_CONTACT_REENTRY_WINDOW_SECONDS (default 86400, 24 h), measured from contact_purged_at (when the contact was erased), the poller ends a row with no dispatch evidence as contact_reentry_lapsed (needs_enrollment to expired, resolving or quoting to failed) and it leaves this count. A row whose checkout dispatch is unresolved (dispatch_started, or legacy unknown) cannot be resumed; in quoting it is also counted as checkout needs human, so work it there. Do not copy old PII, edit the row, blindly retry or create a replacement. Runbook: docs/runbooks/reap_agentic_purchase.md, Contact-paused purchases." \
  'metric.type="logging.googleapis.com/user/reap_agentic_poll_contact" AND resource.type="cloud_run_revision"' \
  ALIGN_SUM REDUCE_SUM resource.label.service_name COMPARISON_GT 0 900s 0s 3600s)"

upsert_on_new_metric "prod: A2A checkout held for a human" "$(policy \
  "prod: A2A checkout held for a human" \
  "An A2A rail checkout was held for a human: the worker logged 'a2a_rail_worker: checkout held for a human' (the purchase and its hold code are in that log line). Money MAY have moved, so the worker never retries, confirms again, cancels or fails it, and the buyer's AgenPaz page says it is checking with the store until a human ends it. 1) List the held checkouts: python -m jobs.a2a_rail_operator list-held, a read-only production one-off through the one-off gate. A line that ends unconfirmed, or a purchase the list does not show: its hold may not have been written and the worker may be going on with it. Look at that purchase at once; after a card request or a card read, turn the token dial off first (A2A_RAIL_TOKEN_STEP_ENABLED on the worker). 2) Code checkout_payment_reached_declined (the provider answered payment-reached, success false, no order id): the same day, the owner asks the provider for a written statement for THIS checkout. It must name our checkout task id or our external order reference, and say that the payment was declined, that no authorization was approved or captured, and that no order exists at the merchant. It must be dated at least 1 hour after the hold. Close it within one business day of the provider's reply, and never more than 7 days after it: python -m jobs.a2a_rail_operator close-declined, preview first, then --apply with the fence the preview printed, each a production one-off with the owner's go for that purchase (the go names the purchase, the statement's reference and whether --lookup runs). A2A_RAIL_OPERATOR_CLOSE_DECLINED_ENABLED is set only in that one-off's env, never on a service. Never re-run an apply: if its result is unclear, read the row with a preview instead. 3) Code checkout_item_price_mismatch (the order was paid, and its item price is not the approved item's): the same day, the owner asks the STORE for a written confirmation of that order. The right item, paid: finish-paid. Cancelled or refunded in full: finish-refunded. Preview first, then --apply, each a production one-off with the owner's go for that purchase; A2A_RAIL_OPERATOR_FINISH_HELD_ORDER_ENABLED is set only in that one-off's env. 4) Any other hold code (checkout_payment_reached_unconfirmed, a setup or confirm whose answer was never seen, and the rest): do not close, fail or retry it. It needs the provider's evidence and a bound lookup (close-declined --legacy-unconfirmed), or it stays held; resolve-held refuses every payment-reached hold. 5) A late order or a reversed authorization after a close: write an incident note, and the owner contacts the merchant and the provider; nothing is written to the ledger by hand. Runbook: docs/agent_purchases_routes.md, Held A2A checkouts (operator path), A provider-confirmed decline (close-declined) and An order held on its item price (finish-paid, finish-refunded)." \
  'metric.type="logging.googleapis.com/user/a2a_rail_checkout_held" AND resource.type="cloud_run_revision"' \
  ALIGN_SUM REDUCE_SUM resource.label.service_name COMPARISON_GT 0 900s 0s 3600s)"

# The purchase events job and the A2A poller (metrics above). FAILING needs 10 lines in 10 minutes (about 5 minutes of
# ticks that all fail); every other one pages on its first line. DURATION 0s, as everywhere here: a log counter writes no
# points between matching lines.
upsert_on_new_metric "prod: purchase events job failing" "$(policy \
  "prod: purchase events job failing" \
  "The purchase events job (agent_purchase_events, worker service) logged at least 10 failures in 10 minutes: a candidate read that failed, the A2A consent-wait read falling back, a purchase whose judgement raised, or the A2A parent heal failing. While it lasts, agents are told late, or not at all, that their purchase moved: a settled purchase is told once the job recovers if that is inside its lookback (72 h by default), but a buyer-must-act moment (a card page, an approval page) is lost once its page expires. No money moves through this job and get_order still answers. Read the lines: worker service logs, textPayload containing agent_purchase_events (exception TYPES and purchase ids only). One purchase failing on every tick is also listed there by id; candidates are read oldest first, 200 per rail, so enough such rows hide every newer purchase. Runbook: docs/agent_purchases_routes.md, Webhook events (purchase.*)." \
  'metric.type="logging.googleapis.com/user/agent_purchase_events_failing" AND resource.type="cloud_run_revision"' \
  ALIGN_SUM REDUCE_SUM resource.label.service_name COMPARISON_GT 9 600s 0s 3600s)"

upsert_on_new_metric "prod: purchase event given up" "$(policy \
  "prod: purchase event given up" \
  "The purchase events job gave up on an event after its last hand-over attempt: the worker logged 'agent_purchase_events: hand-over failed ... now=abandoned' (the event id is in that line). That agent will never receive that push; get_order still answers for the purchase. Look at the agent's webhook destination and the delivery attempts for that event before anything else; an event is not re-sent by hand. Runbook: docs/agent_purchases_routes.md, Webhook events (purchase.*)." \
  'metric.type="logging.googleapis.com/user/agent_purchase_events_abandoned" AND resource.type="cloud_run_revision"' \
  ALIGN_SUM REDUCE_SUM resource.label.service_name COMPARISON_GT 0 900s 0s 3600s)"

upsert_on_new_metric "prod: purchase events job past its deadline" "$(policy \
  "prod: purchase events job past its deadline" \
  "The scheduler runner cancelled a run of agent_purchase_events at its run deadline, or a cancelled run would not unwind (the runner's 'scheduler job ... agent_purchase_events' line). A deploy landing mid-run does not count. Read /__scheduler_health and the worker's lines just before it: a slow candidate read or a hanging webhook send are the usual causes. Runbook: docs/agent_purchases_routes.md, Webhook events (purchase.*)." \
  'metric.type="logging.googleapis.com/user/agent_purchase_events_runner" AND resource.type="cloud_run_revision"' \
  ALIGN_SUM REDUCE_SUM resource.label.service_name COMPARISON_GT 0 900s 0s 3600s)"

upsert_on_new_metric "prod: A2A purchase poller failing" "$(policy \
  "prod: A2A purchase poller failing" \
  "The A2A rail's poller (a2a_rail_purchase_poll, worker service) logged a failure: a purchase's step raised (a2a_rail_worker: step failed, with the purchase id and the exception type), a sweep or the orphan-token pass failed, the heartbeat write failed (the create route then refuses new A2A purchases until it is fresh again), or the scheduler cancelled its run at the deadline. A step that raised is retried on the next tick; one that keeps raising is the same purchase in every line. Do not edit the row, and never retry a checkout by hand: a held checkout pages through its own alert. Runbook: docs/agent_purchases_routes.md." \
  'metric.type="logging.googleapis.com/user/a2a_rail_poll_failing" AND resource.type="cloud_run_revision"' \
  ALIGN_SUM REDUCE_SUM resource.label.service_name COMPARISON_GT 0 300s 0s 3600s)"

upsert_on_new_metric "prod: A2A money-result answer" "$(policy \
  "prod: A2A money-result answer" \
  "The A2A rail answered with a money-result card ('a2a_rail: a money-result card came back on <component>#<action>'): an answer that says money moved. Nothing acts on such an answer; the worker parks the purchase for a human, and the held-checkout alert also pages when the hold is written. Look at the worker's lines next to it for the purchase id, then follow the held-checkout runbook (list-held first). If no hold follows, the answer came on an action no hold covers: turn the token dial off first (A2A_RAIL_TOKEN_STEP_ENABLED on the worker), then ask the provider about that conversation. Runbook: docs/agent_purchases_routes.md, Held A2A checkouts (operator path)." \
  'metric.type="logging.googleapis.com/user/a2a_rail_money_result" AND resource.type="cloud_run_revision"' \
  ALIGN_SUM REDUCE_SUM resource.label.service_name COMPARISON_GT 0 900s 0s 3600s)"

# LAST, after every other policy and retirement, on purpose: hour() in a PromQL ALERT condition was
# checked only through the read-only query API, not by a policy create. If the create refuses it, check()
# aborts the run here - with every other policy already reconciled - instead of leaving the ones after it
# unwritten. (A deferred new-metric policy's NOT CREATED notice below is then not printed; re-run.)
#
# "Did YESTERDAY'S relgraph-sync run succeed?", asked every minute from 00:00Z to 10:00Z. The policies
# "Cloud Run job failing" and "running over five hours" see a job that fails or runs long; neither sees a job that does not RUN - scheduler
# paused or deleted, trigger auth broken, job deleted - and a job-failing incident closes about 5
# minutes after its failure, so one missed email is the only trace of a failed night. This one stays
# open through the morning, every morning after a night with no success.
#
# THE QUERY: the count of SUCCEEDED executions of relgraph-sync over the last 24h is 0, and the UTC
# hour is before 10.
#   * `or vector(0)`: a DELTA metric has no samples at all in a window with no completions (zeros
#     are written only next to a completion), so the sum is an EMPTY vector, not 0, and `== 0` alone
#     could never fire. Read back 2026-11-02 (PromQL query API, read-only): the bare sum answered an
#     empty vector at 2026-10-23T00:05Z and 2026-10-28T05:00Z. `or vector(0)` turns "no series" -
#     job never ran, job deleted, metric gone - into 0, which fires.
#   * sum_over_time, not increase()/rate(): the same per-minute DELTA samples as the Reap heartbeat
#     ("went silent", above; see its note); increase() reads every drop to 0 as a counter reset.
#   * result="succeeded" is the label value Cloud Run writes (read back 2026-11-02: "succeeded" and
#     "failed" are the two series for relgraph-sync).
#
# WHY A TIME-OF-DAY GATE AND NOT A ~26h WINDOW. A normal night finishes 11:00-14:30Z, so two
# consecutive successes can be ~27h apart (more when a retry succeeds); a "no success in the last W
# hours" check without a gate needs W plus its duration over that to never fire on a normal night. The platform caps the reach
# at 25h ("the sum of your retest window, alignment period, and any time shift caused by using the
# offset modifier must be at most 25 hours", monitoring/promql/promql-in-alerting), so that design
# is impossible. With the gate the question is exact instead:
#   - the run starts 10:37Z (setup_scheduler.sh: sched relgraph-sync-cron "37 10 * * *"), and with
#     --task-timeout 21600s and --max-retries 1 its LAST possible success is ~22:40Z the same day
#     (live config read back 2026-11-02: timeoutSeconds 21600, maxRetries 1, cron "37 10 * * *" UTC);
#   - so for any time T from 00:00Z to 10:00Z, the window [T-24h, T] starts between 00:00Z and
#     10:00Z the day before: it holds ALL of yesterday's run (from 10:37Z) and NONE of the day
#     before's (which ended by ~22:40Z two days back). 0 successes in it means yesterday's run did
#     not succeed. Reach: 24h + 300s duration = 24h05m, under the 25h cap.
#   tests/test_monitoring_policy_snapshot.py pins the cron, timeout and retries this leans on.
#
# BACKTEST, 2026-09-22..2026-11-02 (query_range over this exact query, read-only): it fires the
# morning after every night with no successful execution - 09-28/29/30, 10-03..10-09 and
# 10-23..11-01 - and on no other morning.
#
# WHAT IT CANNOT DO.
#   * It fires at ~00:05Z, up to ~12h after the failure; "Cloud Run job failing" is the fast page.
#   * It CLOSES at 10:00Z every day, fixed or not (the gate ends), and the close sends a "resolved"
#     email. If the next run fails too, it re-opens at ~00:05Z the next day. A closed incident is not
#     a successful run: check the execution list.
#   * Any successful relgraph-sync execution in the window counts, a manual one included, so a manual
#     success at 08:00Z hides a failed scheduled run the night before.
#   * A run that exits 0 having done nothing useful is a success here. NOTHING covers that today:
#     relgraph-health (infra/gcp/setup_relgraph_health_job.sh) checks the graph once it is armed;
#     relgraph-health-cron had no live trigger in prod (read back 2026-11-02).
#   * A deliberate pause of relgraph-sync-cron fires it every morning: snooze it for the pause.
#   * It is prod only: setup_scheduler.sh creates every trigger paused by default (PAUSED=1), and
#     over a paused staging trigger this would page every morning.
#   * Moving the cron outside ~10:00-11:50Z (it must start after the gate closes and be able to end
#     by midnight), or raising the timeout or retries so a run can succeed after midnight, breaks the
#     arithmetic above; the pinning test fails first.
# RENOTIFY 14400s: open 00:05-10:00Z, so ~3 emails per failed night (00:05, 04:05, 08:05).
if [ "$ENV" = prod ]; then
upsert "prod: relgraph-sync has not succeeded in a day" "$(promql_policy \
  "prod: relgraph-sync has not succeeded in a day" \
  "no succeeded relgraph-sync execution in the 24h before a 00:00-10:00Z check" \
  "relgraph-sync (daily at 10:37Z) has had NO successful execution in the last 24 hours: yesterday's run failed both attempts or never started (scheduler paused or deleted, trigger auth broken, job deleted). A normal run succeeds by about 14:30Z. This is checked from 00:00Z to 10:00Z only: it opens at ~00:05Z, repeats every 4 hours, and closes at 10:00Z WHETHER OR NOT the job was fixed; it re-opens the next morning if that night fails too. A manual successful run counts. Read \`gcloud run jobs executions list --job relgraph-sync --region us-west1 --project pivota-prod\` and the failed execution's logs; also check \`gcloud scheduler jobs describe relgraph-sync-cron --location us-west1 --project pivota-prod\` (state, last attempt status). For a deliberate pause, snooze this policy." \
  '((sum(sum_over_time(run_googleapis_com:job_completed_execution_count{monitored_resource="cloud_run_job",job_name="relgraph-sync",result="succeeded"}[24h])) or vector(0)) == 0) and on() (hour() < 10)' \
  300s 60s 3600s 14400s \
  'SUBJECT=relgraph-sync: no successful run in the last 24 hours')"
fi

echo
echo "channel : $ALERT_EMAIL"
api GET alertPolicies | python3 -c '
import json, sys
d = json.load(sys.stdin)
ps = d.get("alertPolicies", [])
print("policies:", len(ps))
for p in ps:
    print("   -", p.get("displayName"), "| enabled:", p.get("enabled"))
'
api GET uptimeCheckConfigs | python3 -c '
import json, sys
d = json.load(sys.stdin)
print("uptime  :", len(d.get("uptimeCheckConfigs", [])))
'

if [ -n "$NEW_METRIC_DEFERRED" ]; then
  echo "NOT CREATED: $NEW_METRIC_DEFERRED" >&2
  echo "This run created their log metrics and Monitoring could not see them yet. Every other" >&2
  echo "policy above was written. Re-run this script in 10 minutes, with the same ALERT_EMAIL." >&2
fi

if [ -n "$NEW_METRIC_DEFERRED" ]; then
  exit 1
fi
