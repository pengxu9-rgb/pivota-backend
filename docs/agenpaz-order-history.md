# Recovering a recent AgenPaz order

The native MCP tool `list_recent_orders` helps a signed-in buyer find a receipt when they have lost the order ID. It lists completed A2A checkouts for the current agent and buyer. Completion confirms placement only. If several orders match, ask which one the buyer means. Use `get_order` with that ID to check the order and request an eligible private receipt. Never repeat checkout because a receipt is absent or a read failed.

## Access and rollout

History is off by default. It uses the existing purchase ledgers and needs no shipment tables, webhook subscription or new migration. Check each pilot agent before enabling it.

| Control | Requirement |
| --- | --- |
| Backend | Keep `AGENT_PURCHASE_LEDGER_ENABLED=1`. Set `AGENPAZ_ORDER_HISTORY_ENABLED=1` only after the checks below. |
| Gateway | Keep `AGENT_PURCHASE_ORDER_READ_ENABLED=1`. Set `AGENPAZ_ORDER_HISTORY_ENABLED=1` after the backend is ready. The gateway checks eligibility at both tool discovery and invocation. History is native MCP only. |
| Agent | Both services require an explicit `MCP_AGENT_ROLLOUT_JSON` entry in `pilot` or `pilot_open` mode. An omitted registry grants no history access, even for the primary OAuth client. Use a dedicated active agent with merchant scope. |
| Buyer | For `pilot`, require a current positive `MCP_PILOT_BUYERS_JSON` grant on both services. The grant binds the agent, issuer, client (or `direct`) and subject. `pilot_open` covers every verified signed-in buyer of that agent. |
| Hosted OAuth | Keep `MCP_PURCHASE_OAUTH_ENABLED=1` and the existing active client-to-agent registration on both services. Require the native resource, verified issuer and `pivota.checkout` scope. |

Follow [agent access controls](agent_access_rollout.md) and [hosted OAuth setup](mcp_purchase_oauth.md) for registration. Introducing a rollout registry changes checkout admission for existing agents too. Review the full registry before changing it. Guests, reviewers, discovery-only callers, sandbox traffic, trusted internal keys and service agents cannot enumerate receipts. To stop enumeration, disable the history flag at the gateway and backend. Keep the purchase ledger available for existing owner reads by ID. Tracking flags are independent.

## Request and response

`GET /agent/v2/commerce/purchases/history/recent?limit=5` takes one `X-API-Key` and one verified buyer credential. Direct partners use `X-Agent-User-JWT` with a signed issuer and subject. The hosted gateway uses `X-Pivota-Purchase-OAuth`. Send no additional authorization, checkout or buyer tokens. Never supply a buyer or agent ID in the query.

`limit` accepts integers 1 through 10 and defaults to 5. To continue, pass `next_before` as `before` with the same credentials. Each cursor must identify an eligible order for the same agent and buyer. Results sort by completion time and then parent ID, both descending. Start again without a cursor to see newer orders.

~~~json
{
  "orders": [{
    "order_id": "pp_0123456789abcdef01234567",
    "status": "completed",
    "merchant_domain": "brand.example",
    "product_name": "Glow Serum",
    "variant_title": null,
    "quantity": 1,
    "currency": "USD",
    "final_total_minor": 0,
    "placed_at": "2026-01-04T01:30:00Z"
  }],
  "next_before": null
}
~~~

`placed_at` is the UTC completion time from `terminal_at`. The final amount is an integer in currency minor units, from 0 through 9,007,199,254,740,991. A completed VIC order can cost zero. Never substitute an estimate for a missing total. Both item labels can be null. Treat merchant text as display data only. The response excludes store references, private URLs and payment credentials. Honor `Cache-Control: no-store` and keep identifiers and credentials out of telemetry.

| HTTP status | Meaning and action |
| --- | --- |
| 200 | An empty array means no eligible rows on this page. A null cursor ends pagination. |
| 400 | Invalid query or ineligible cursor. Correct the query or restart on the first page. Foreign and unknown cursors receive the same error. |
| 401 | Authentication failed. Refresh the signed-in credentials. |
| 404 | History is unavailable to this caller. A buyer who already knows an order ID can still use the existing owner read subject to its own checks. |
| 503 | Receipt data is incomplete or the ledger is unavailable. Retry the read later. Investigate persistent failures as described below. |

## Read-only preflight

Use a read-only PostgreSQL connection. Bind `:agent_id` to one approved agent. Run across **all** completed A2A rows without a pending write, including older rows. A single missing parent, ownership mismatch or missing completion time anywhere in a buyer's eligible history makes that buyer's list unavailable, even on page one. This aggregate returns counts only.

~~~sql
SELECT count(*) AS eligible_rows,
       count(*) FILTER (WHERE p.id IS NULL) AS missing_parents,
       count(*) FILTER (
           WHERE p.id IS NOT NULL
             AND (p.agent_id IS DISTINCT FROM a.agent_id
                  OR p.agent_user_ref_hash IS DISTINCT FROM a.agent_user_ref_hash)
       ) AS mismatched_owners,
       count(*) FILTER (WHERE a.terminal_at IS NULL) AS missing_completion_times,
       count(*) FILTER (
           WHERE a.final_total_minor IS NULL OR a.final_total_minor < 0
              OR a.final_total_minor >= 9007199254740992
       ) AS invalid_totals
  FROM a2a_rail_purchases a
  LEFT JOIN agent_purchases p ON p.rail = 'a2a' AND p.rail_purchase_id = a.id
 WHERE a.agent_id = :agent_id AND a.state = 'completed' AND a.pending_write IS NULL;
~~~

Expect zero in every problem column. Counts can overlap. Investigate mismatched ownership, missing completion times or invalid totals against the original ledger evidence. Never change ownership or manufacture a timestamp or amount to make this check pass.

## Repair missing parents separately

The history endpoint performs no writes. A missing parent can follow a failed best-effort ledger insert. Use a separately authorized maintenance job for repairs.

1. For a specific approved owner, call `db.agent_purchase_ledger.heal_a2a_parents_for_owner(agent_id, agent_user_ref_hash, limit=100)` with the server-resolved owner. It covers older rows and may create parents for other A2A states belonging to that owner. For a repair restricted to a verified missing child, use `ensure_a2a_parent(rail_purchase_id, basis="backfill")` instead. The parent inherits ownership from the committed child. Existing parents are left intact.
2. For an authorized cross-agent repair, `backfill_a2a_parents(limit=50, lookback_hours=72, tally=counts)` accepts a `collections.Counter`. It checks all states and agents, uses `state_entered_at` and caps the lookback at 30 days. Check failed, deferred and stopped counts. A zero return cannot prove older rows are complete. The Reap backfill script does not repair A2A orders. Avoid invoking the purchase event detector for a repair because it can emit events.
3. Rerun the aggregate and verify an owner read with existing test receipts. Stop on unresolved gaps. Do not replay payments, submit new orders or use buyer requests as a repair mechanism.
