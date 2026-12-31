# Temporary hold on three catalog triggers

The one merge adding `scripts/pause_catalog_schedules.py` must follow the separately
reviewed worker stop. Before merge, verify effective Scheduler get and pause access,
the inactive growth and re-enqueue flags, no leases, upcoming imports or new work,
and an independent queue review covering 43 held and 34 failed records. Preserve these
records. Pausing removes the drain log signal. Recheck queue counts independently
while paused and before any separately reviewed restart. Run outside the retailer
claim blackout with a fresh idle receipt. Keep the domainless audit paused until an
in-scope offer appears or an ingest check replaces the cron. Keep the identity
catch-up paused pending a reviewed fixed job image and replay validation.

This workflow only pauses the retailer drain, weekly identity catch-up and weekly
domainless currency report. It retains all jobs and execution history. Scheduler
operations are sequential. On any failure, check each trigger independently and
hold for a new reviewed change. Do not retry, resume or compensate manually.
The external referral pause, domain currency checks, destination sweep, merchant
connectors, RelGraph and purchasing are outside this transition.
