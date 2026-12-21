# Variant coverage in agent search

Search consumers need to distinguish a complete set of options from one surviving row. This projection reads only existing source data. It makes no extra merchant or database requests.

- A source must declare a matching integer `variant_count` or an exhausted `variants_page_info` with both directions explicitly false and no cursor. Conflicting observations fail even when one declaration matches.
- Require the same nonempty `snapshot_id` on the source and every sibling. Seeds use the data object that supplied the variants. Connected products use product and variant platform metadata. No timestamp, fallback SKU or array length can establish coverage.
- A complete projection exposes the count and an opaque correlation value on the product and its variants. The token is scoped to the source snapshot, listing and membership. It is only a consistency check. Source tokens are not copied into these new fields.
- A truncated or conflicting projection can emit `variants_incomplete`. Missing evidence is unknown. Preserve the 30-row seed cap. The v2 adapter rechecks the normalized rows and carries option labels only on supported observations. Existing commerce verification still withholds price and stock.
- Older writers may supply neither field. This change has no migration or backfill. Measure coverage by writer before rollout. Never synthesize a count from displayed search hits. No option match grants a price, inventory, seller, source or purchase permission.

For release review run the observation tests, v2 search contracts, seed option tests and discovery budget regressions alongside the gateway contract. Include truncated, duplicate, out-of-stock and mixed-observation cases.

## Adapter and compatibility boundaries

WooCommerce variant observation writes are **off by default**. Only the exact value `WOOCOMMERCE_VARIANT_OBSERVATION_ENABLED=1` on a process performing product sync enables them. The adapter checks at both fetch and conversion. With the switch off, WooCommerce uses the original list and metadata path. This switch has no effect on Shopify or on reads of existing evidence.

Enable only in a separately planned rollout. The first normal sync of each eligible WooCommerce product adds `variant_count` and `snapshot_id` to product metadata and a revision to each variation. The metadata change can update `content_changed_at` via migration 138, affecting sitemap dates and cached product pages. Disabling the switch stops generating new evidence. It does not erase stored keys or undo timestamps. A later ordinary sync can replace metadata. The switch does not trigger a sync.

The connected-product adapters can retain evidence during a normal sync. A WooCommerce variation response must be a single page whose reported total, parent variation IDs, row identities and normalized attributes agree. Shopify requires an explicit count or exhausted connection on the received listing. An embedded array by itself stays unknown. Neither adapter makes a new call. Existing records are not rewritten. The scoped digest correlates the exact option set from that response. It conveys no freshness or purchasing rights.

The SDK, v1, v2 and shop projections keep the same distinction between missing and contradictory evidence. Legacy unreported truncation or deduplication does not add a marker. A declared observation that loses rows is incomplete. A complete, explicitly counted single listing may have no options. This grants no named choice. Shopify ProductVariant GIDs remain intact. V1 keeps its historical composite display ID alongside the bare variant ID. The attached seed data is stripped of source snapshot IDs, including nested revisions.

For rollout, measure declared fields, same-revision coverage and actual adapter acceptance separately. The aggregate database sample predates the optionless singleton change. Its options-present column measures only typed options. An unknown upstream total must remain unknown across all agent paths.
