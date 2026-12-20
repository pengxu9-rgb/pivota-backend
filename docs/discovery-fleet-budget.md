# PostgreSQL fleet connection budget

Use this offline calculation to compare the current deployment, a candidate and their overlap before proposing any change in search concurrency. It evaluates one physical PostgreSQL server. It reads one local JSON file and prints one JSON result. It never contacts the database, reads runtime secrets or changes a deployment. Existing service checks still apply.

```sh
python3 -I -S scripts/ops/discovery_fleet_budget.py docs/discovery-fleet-example.json
```

Copy the [synthetic example](discovery-fleet-example.json) to a private directory for each scenario. Use reviewed effective limits from the exact deployment under evaluation. Keep hostnames, credentials and production inventories outside the repository.

## Input contract

The version 1 format requires every field in the example. Unknown fields, duplicate JSON keys, fractional numbers, booleans and quoted numbers are invalid. Use positive integers for limits and process counts. Use explicit zeroes for verified absent allowances. Use JSON `null` for an unverified pool size or allowance. The tool withholds a passing result until these bounds are known.

1. Set `max_connections` from the server under review. Separate logical databases on one server consume the same capacity. Use [metadata from an authorized controller read](discovery-capacity-controller.sql) for the server and reserved slots.
2. For each of `web`, `worker` and `gateway`, specify the shared `service_limit`. List every reachable or draining revision, including tagged revisions with zero normal traffic. Include the candidate when modeling rollout. For each revision supply its unique `id`, its `instance_limit`, and independently pooling `processes` per instance. If a service has no shared cap, use the sum of its revision caps. If the effective limits are unknown, get that evidence before using a result.
3. Supply one entry per pool, including idle and lazily initialized pools. `slots` is the effective maximum per process, including any overflow. `placement` is `primary` for this server, `separate` for a verified different physical server, `unknown` for unconfirmed placement, or `disabled` with exactly zero slots when the pool cannot open. An unknown placement counts toward this server and forces HOLD. Verify placement independently of secret reference names. Budget other physical servers separately.

| Pool | How to count it |
|---|---|
| Web and worker `main` | Use the normalized larger value of `DB_POOL_MIN_SIZE` and `DB_POOL_MAX_SIZE` from the backend runtime. Count main pools on the primary. |
| Web and worker `sync` | Include the synchronous SQLAlchemy engine on the same binding as `main`. Use the independently verified maximum, including overflow. An unknown maximum must remain null. |
| Gateway `main` | Use the effective `DB_POOL_MAX` from the serving revision and current runtime defaults. |
| Gateway `pci_kb`, `ingredient_reference`, `ingredient_signal` | Use the effective limits for each independent pool. Check fallback bindings. Signal can open against reference or main even without its own URL. Multiple pools pointing at one database still add. |

## Allowances

These are additional concurrent server slots across the entire scenario. Include each consumer once.

| Field | Evidence needed |
|---|---|
| `server_reserved` | Sum of PostgreSQL superuser and other server-reserved slots |
| `operations` | Positive operating margin for maintenance and recovery beyond server-reserved slots |
| `checkout` | Positive headroom for critical workloads, including checkout and reconciliation, beyond slots already counted in normal pools |
| `jobs` | Sum of concurrent job execution limits times parallel tasks, processes and connections per task, including overlap and retry windows |
| `direct` | Extra direct clients such as advisory locks, checks, one-off reads and startup connections |
| `rollout_extra` | Surge beyond modeled shared limits, draining connections, restart overlap or simultaneous old and new pools during reset |
| `other` | Remaining services or clients using this server |

## Calculation and decision

For a revision, multiply its per-process pool sum by process count. Fill the service cap from the highest per-instance cost down to the lowest, taking at most each revision's limit. This computes the largest plausible aggregate within the supplied caps. Repeating the calculation with only `main` yields the independent main subtotal. Main and combined maxima can occur on different revisions. Only the combined maximum enters total demand. Do not sum the two subtotals.

In the synthetic example, the tagged web revision can consume two instances at six connections each, leaving two at five on the serving revision. Web thus needs 22, worker 2 and gateway 18. Combined pools consume 42 slots and allowances consume 14. A server limit of 56 fits exactly. One more job slot produces HOLD.

| Exit | Result | Meaning |
|---|---|---|
| 0 | `FIT` | The supplied complete arithmetic fits after allowances. No release approval follows. |
| 1 | `HOLD` | An input is unresolved, critical headroom is absent or counted demand exceeds capacity. |
| 2 | `INVALID` | Repair the inventory or JSON before interpreting results. |

`scenario_shortfall` is the excess of counted demand over the limit, floored at zero. Unknown slot counts contribute no number, so a zero shortfall alone cannot indicate safety. `headroom_after_allowances` is null when inputs remain unresolved or critical margins are absent.

This is planning evidence. It cannot detect an omitted revision, prove physical placement, allocate connections at runtime or protect a shared checkout pool. Check evidence freshness and scope at review. Before increasing concurrency, compare pool wait, connection holder time, discovery admission and checkout latency under realistic staging traffic. A lower instance cap can also reduce request capacity. Check both effects before recommending a setting.
