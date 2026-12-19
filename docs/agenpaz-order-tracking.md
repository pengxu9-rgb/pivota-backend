# Post-purchase questions in AgenPaz

An A2A purchase being completed confirms placement. A buyer can find the receipt through [recent orders](agenpaz-order-history.md) or by a known purchase handle. History has its own eligibility checks. The payment worker does no shipment work.

## What each reader receives

| Reader | Behavior |
| --- | --- |
| Private buyer confirmation, including a reopened receipt | The original purchase view with the existing validated merchant order link when available. No shipment read, delivery state, estimate or coverage placeholder. |
| Shared purchase event, existing purchase list, recent orders | No A2A merchant status URL or shipment projection. Recent history also excludes store references and payment fields. |
| Agent GET for one completed A2A purchase | Removes the private merchant destination even with tracking disabled. With `AGENPAZ_ORDER_TRACKING_ENABLED=1`, adds `tracking` after the owner read. A held order, buyer action or nonterminal purchase is ineligible. |
| Native MCP | Use the agent read for later questions via `get_order`. The gateway strips shipment data from checkout and replay and keeps the merchant URL private. |

Default fallback is `{"coverage":"receipt_only","order_state":"placed","delivery_summary":"unknown","packages":[]}`. A validated merchant destination changes coverage to `store_link` even without a reference. If the gateway cannot issue a fresh private link, it falls back to `receipt_only`. Neither is evidence that anything shipped.

## Merchant order links

The worker reads only the explicit `order_status_url` on a successful checkout result matched to the recorded task or on an approved, matched VIC order reporting checkout completion. It checks the merchant host, HTTPS, URL syntax and payment credential guards. It never derives the destination from an order number, a cart, or a generic final browser URL. There is no fetch during ingestion. A task match and merchant host do not independently prove which order the partner linked.

The worker and the private receipt check the destination against the checkout and buyer action pages, ignoring query and fragment changes. They reject cart and payment entry paths and check decoded text for payment credentials. A valid post-purchase page such as a Shopify checkout thank-you page keeps its original signed URL. These checks also apply to previously stored links.

The existing `merchant_order_status_url` column holds the link. A missing browser order ID still requires manual reconciliation. A verified VIC completion can lack a display number. On a payment hold the lease release saves the first eligible link privately in the same update, leaving the pending write intact. Neither a saved link nor an order reference resolves a hold. Unbound tasks, declines and failed approvals cannot supply links. Only a completed private receipt can expose a revalidated destination.

Link capture needs no migration or tracking flag. For the next authorized checkout, verify field presence, persistence and buyer visibility without copying the URL into logs. Check that reopening from the receipt shows the intended order. An absent field cannot be reconstructed for historical purchases.

The browser checkout result’s generic `order_id` is a display reference. A separate partner `confirmation_number` is deliberately ignored by the worker. Another provider can send an explicit store order number. Both paths share `order_reference`. Do not guess which number was emailed, infer its type from formatting, use it for authorization, or call it the store’s order number without evidence. [Shopify explains the difference](https://help.shopify.com/en/manual/fulfillment/setup/order-status-page/order-confirmation-numbers). Buyer recovery uses our owner-scoped purchase ID.

## Offline journal

No external source is registered. There is no inbound endpoint, scheduled polling or notification sender. Both history and the receipt function without migration 337. The disabled SQL file is excluded from startup. The down migration refuses to discard any binding, event or notification.

A future authenticated adapter must provide a verified source, exact merchant, original checkout task, immutable provider order key and complete package manifest. A trusted adapter should encode the verified native identifier into a stable, typed, URL-safe key. Store the seller’s later display number separately only after the identity match is proven. Neither a private URL nor a confirmation number proves this binding. [Shopify Order MCP](https://shopify.dev/docs/agents/orders/order-mcp) is restricted to the originating agent with the relevant scope.

- `Journal.bind` matches the parent and A2A row, owner, completed state, task, store and quantity. This first version supports a single item with up to 99 units in 20 packages. The manifest is fixed. A replacement requiring new keys must wait for explicit rebinding support.
- A worker owns a dedicated idle psycopg2 connection. `ingest` appends complete normalized snapshots starting at sequence 1. Identical retries are harmless. Conflicting event identities are rejected. A purchase lock serializes versions and the change notice in one transaction. Raw webhooks, package identifiers, addresses and tracking URLs do not enter projections.
- `reconcile` drains a bounded batch and returns the next sequence needed, if any. A gap retains the previous snapshot. A time regression or a reversal can yield `needs_correction`. The last valid prefix remains visible as stale until a new explicit correction arrives. An unchanged snapshot, duplicate, backfill or buffered replay generates no alert. The outbox holds only opted-in live head changes. A future sender must recheck consent, current authority, revision and revocation.
- The optional read requires both an explicit source in `APPROVED_SOURCES` and `AGENPAZ_SHIPMENT_READ_ENABLED=1`. It has a 350 ms timeout. Failure falls back to the same receipt facts. A gap, conflict or open shipment unchecked for 24 hours suppresses estimates. Source or binding revocation suppresses the snapshot. Full delivery requires all packages to be delivered.

## Verifying merchant link capture

For the next authorized checkout, note the UTC time window. Search worker logs for
`merchant_link_capture` and gateway logs for `merchant_link_receipt`. The two events
carry no shared identifier. Multiple purchases in the same window require an
owner-scoped ledger check to establish which one saved a URL. Return only a
presence flag. Never paste a private link into logs, tickets or chat.

The worker emits one summary per matched successful browser result or approved
VIC completion handled by a worker step. It uses the poll job's warning level
because production filters worker info logs. This event alone is not an alert.

| Field | Interpretation |
| --- | --- |
| `status_url_received` | A nonempty status field was present after transport credential scrubbing. Missing here does not prove a raw provider response omitted it. |
| `status_url_validated` | The candidate passed the worker's URL checks. |
| `status_url_rejection_reason` | Null on acceptance. Otherwise `missing`, `invalid`, `invalid_host`, `off_domain`, `checkout_destination` or `credential`. |
| `order_reference_present` | The result included a reference. It may be unusable or different from the store's number. |
| `write_result` | `completed` or `held` when the ledger returns a row, `no_row` on a refused or lost write, `unconfirmed` if no result was observed. |
| `status_url_persisted` | True only when the returned row contains this accepted candidate. False includes a hold keeping an older link. Null means unknown. |

If a completed row has a link but the gateway receives none, check backend receipt
validation and the private read path. Held links must stay private. Confirm the
destination against the store's email and the purchased items separately. Never
repeat checkout to investigate an absent diagnostic.

## Verification and activation

Run the SQLite order history, tracking and shipment evidence tests, then `test_agenpaz_order_history_postgres.py`, `test_agenpaz_shipments_postgres.py` and `test_repo_sql_prepare_postgres.py` on disposable PostgreSQL. Never run the journal tests on a shared database. Verify the schema registry and staging preflight after migration changes.

Before a history pilot, check for incomplete parents as documented in the history guide. Enable the gateway's private URL filtering before enabling the matching backend tracking flag. Enable history on the backend before advertising it on the gateway. Use separate flags to stop history, tracking reads and any future source. A shipping integration requires a redacted post-checkout example on the same merchant and checkout task, a documented authorization lifetime after contact deletion, missed-event recovery and a tested stop control. No live feed or outbound notification is approved here.

Production changes require authorized pull requests merged into main and their merge-triggered workflows.
