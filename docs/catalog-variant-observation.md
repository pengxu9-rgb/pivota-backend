# Variant coverage in agent search

Search consumers need to distinguish a complete set of options from one surviving row. This projection reads only existing source data. It makes no extra merchant or database requests.

- A source must declare a matching integer `variant_count` or an exhausted `variants_page_info` with both directions explicitly false and no cursor. Conflicting observations fail even when one declaration matches.
- Require the same nonempty `snapshot_id` on the source and every sibling. Seeds use the data object that supplied the variants. Connected products use product and variant platform metadata. No timestamp, fallback SKU or array length can establish coverage.
- A complete projection exposes the count and an opaque correlation value on the product and its variants. The token is scoped to the source snapshot, listing and membership. It is only a consistency check. Source tokens are not copied into these new fields.
- A truncated or conflicting projection can emit `variants_incomplete`. Missing evidence is unknown. Preserve the 30-row seed cap. The v2 adapter rechecks the normalized rows and carries option labels only on supported observations. Existing commerce verification still withholds price and stock.
- Older writers may supply neither field. This change has no migration or backfill. Measure coverage by writer before rollout. Never synthesize a count from displayed search hits. No option match grants a price, inventory, seller, source or purchase permission.

For release review run the observation tests, v2 search contracts, seed option tests and discovery budget regressions alongside the gateway contract. Include truncated, duplicate, out-of-stock and mixed-observation cases.
