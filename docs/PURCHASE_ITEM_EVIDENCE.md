# Paid-item evidence for the US Shopify pilot

A completed checkout task and a matching, independently observed Shopify paid order answer different questions. This report measures their overlap. It never completes a purchase, changes a retry, releases funds or calculates commission.

## Rollout

1. Qualify one real merchant, its single connected Shopify tenant, the buyer flow and its existing signed orders/paid webhook or authenticated order polling permission. Confirm that the merchant permits order-line processing. Use migration 282 for the current merchant test marker. No new tables or scopes are created.
2. Set `PURCHASE_ITEM_EVIDENCE_ENABLED=1` and `PURCHASE_ITEM_EVIDENCE_STORES=m_example=example.myshopify.com` on the webhook process, order poller and reporting environment after approval. Use comma-separated exact merchant and shop pairs. Multiple shops for one merchant disable collection for that merchant. Neither value is a credential. A missing dial or pair disables collection. Use the canonical Shopify admin host even if the cart opens on a different storefront domain.
3. The existing poller will add `cancelled_at` and `line_items` on every page of the enrolled shop's paid orders. The response can contain line properties. Keep payload logging off. Only the validated numeric product, variant, order number, units, unit price, paid total and fixed source are added to the existing conversion metadata. Raw line items, contact data, URL and payment details never enter this projection. Existing edge access and retention apply. The first close wins, including when the first close lacks evidence. No historical backfill.
4. Run on a read-only connection (the report also reads inside one read-only transaction on Postgres) with one authenticated agent identity and an offset-aware UTC interval. Configure the same test purchase exclusions as the activity report. A disabled collection setting also prevents matching that store in the report.

```sh
python -m jobs.purchase_item_evidence --agent sample_agent \
  --since 2026-12-12T00:00:00+00:00 --until 2026-12-13T00:00:00+00:00
```

The interval selects purchase creation times, inclusive start and exclusive end. Current evidence can arrive later. Rerun a cohort after reconciliation. The report refuses more than seven days, 500 attempts or 1,000 joined rows. Shorten the interval when refused. Counts cover that agent's A2A attempts, including attempts outside enrolled shops. Absent counters are zero. Known tests are excluded. Only receipt matches enter the item groups, keyed by seller and Shopify product and variant. The store's numeric order number must match the worker reference with or without a leading #. Custom number formats and withheld references remain unmatched.

The US cart must have exactly one line, with matching click, seller, buyer-side agent, currency, variant, unchanged quantity and unit price. Its paid total must equal the final recorded total within the approved maximum. Gross paid cents include taxes and shipping and can reflect discounts. This is an observation of paid status at first close. Refunds already recorded on the edge exclude a match. A later refund, cancellation or dispute may be absent. This report does not measure net settlement or prove delivery. Keep all missing or conflicting evidence out of sales training data. Investigate through the existing owner and operator tools before any further action.

Disable the two collection settings across all processes to stop new collection. Preserve receipts under the existing data policy. Report results can change with the current allowlist or test flags.
