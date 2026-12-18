# Optional catalog check before storefront reads

`AGENPAZ_UCP_CATALOG_FIRST=1` enables a web-side check for approved dynamic
single-unit product links with the any-item switch on. Leave unset for
existing behavior. There is no activation or deployment in this patch.

For a selected variant, after admission and before the native read, fetch the exact host's public
UCP profile. Use the public buyer profile's 2026-04-08 version. If a newer
profile points to that version, require an unchanged MCP endpoint. Only
the store's own standard MCP path or validated Shopify and Wix tenant
paths are supported. REST-only services and other delegated paths fall
back to native checks. A profile with cart or checkout alone is insufficient.

Only catalog lookup and search are sent. An exact URL and unambiguous ID
or SKU are needed for comparison. A product ID is usable only for a lone
optionless variant. Do not normalize a returned URL, infer a seller from
a title, or make a selection from a search result. No UCP response creates
a selection or supplies an authoritative price. Compare only the selected variant in the same currency.
Record a match or conflict without changing the native result. Seller policy, consent, idempotency, native
checkout evidence and worker revalidation remain mandatory.

Allow up to three additional metered requests on cold discovery, one on
a cached catalog route. Route cache lifetimes are five minutes for a
catalog and one minute for absence. Prices and stock are never cached.
UCP gets at most 1.8 seconds. The timeout never wraps native checks.
Cache failed discovery for one minute. URL-only purchase discovery skips comparison. Optional comparisons have a
separate agent counter and use the limited browsing share of each host.
Exhaustion skips the comparison. Native checks always pay their own budget.
A failed budget database check still refuses the request. A remote HTTP 429 falls back to native verification. Monitor timeouts,
rate limits, and `agenpaz_ucp_catalog` outcomes before wider use. Remove
the switch to return to the existing native path. No live cart, payment,
browser write, or client credential is required to run the offline tests.
