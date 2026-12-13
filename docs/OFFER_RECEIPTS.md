# US offer payment evidence

The worker observes each one-shot money operation under its own purchase ID. A2A checkout confirmation and Shop Pay completion have one local submission key per child. An A2A access-token retry before the request leaves the worker keeps that key. Token minting, setup, a Shop Pay preflight, status reads, worker claims and webhook redelivery add no attempts. The Reap hosted checkout exposes no direct merchant submission. Keep it in checkout coverage only.

## Controller sequence

1. Apply the additive offer trace migration before enabling collection. Confirm the API and workers have the same configuration. `OFFER_TRACE_ENABLED=1` enables the measurement writes. It does not arm a rail.
2. Verify the Shopify receipt projection from backend PR #3106 is installed. It needs `PURCHASE_ITEM_EVIDENCE_ENABLED=1` and an explicit `PURCHASE_ITEM_EVIDENCE_STORES` seller-to-Shopify-domain mapping. The graph requires its own rights grant. Enable neither collection nor publication without the appropriate authorization.
3. Run the following command in the backend worker environment for one authenticated agent ID and a UTC checkout creation window. Substitute the actual agent and dates. Rerun for late webhooks and refunds. Windows are start-inclusive and end-exclusive, with a seven-day maximum. Shorten the window if it spans more than 500 eligible purchases or 1,000 joined rows.

```sh
python -m jobs.offer_receipts --agent "$AGENT_ID" \
  --since 2026-12-11T00:00:00Z --until 2026-12-12T00:00:00Z
```

4. Reconcile controlled outcomes against the merchant and payment provider before opening partner traffic. Run the job again for each historical checkout window affected by a later adjustment. The job is an explicit replay tool. Scheduling remains with Controller. Disabling the trace switch stops observation and reconciliation without changing checkout behavior.

## Interpreting results

The dispatch time records the start of a provider-bound operation. A transport timeout remains unresolved. A held A2A decline becomes a decline observation only after the existing manual evidence workflow confirms it. Shop Pay completion and A2A placement alone are rail completion signals. Neither proves final settlement. The submission success measure is conservative while merchants lack signed payment evidence. Segment by rail and report unknown coverage before comparing performance.

This job accepts only the gated US USD single-line A2A Shopify paid item projection. It requires the same scoped buyer, parent and child, exact attributed cart, seller, order number and final amount within the approved ceiling. The verified conversion timestamp dates the money and line observations. A different product, variant, quantity or unit price yields `paid_line_mismatch`. A second purchase claiming the same canonical receipt yields `conflict`. Both require investigation. No manual choice event can settle a payment.

Refund snapshots contain cumulative minor units for the same receipt. The report uses their maximum once. The job checks the USD major-unit equivalent, removes disputes from cumulative refunds and flags disputed or inconsistent totals for review. `adjustment_conflict` suppresses graph publication and preserves historical conversion. A signed refund arriving before any paid-item projection may leave the order unverified.

The command outputs aggregate classifications for the current replay, including already observed receipts. Worker measurement failures are logged by exception class. Check for missing dispatch records and queue the affected purchases for investigation. Never retransmit a financial operation to fill an analytics gap. Missing projection code, disabled gates, absent receipts and ambiguous evidence cannot be repaired by an agent claim.
