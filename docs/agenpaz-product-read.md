# Public product reads

The authenticated gateway sends the explicit purpose `product_read` to the private prepare route. The caller needs an approved production agent, a verified buyer, the gateway policy header and an enabled market. The server checks seller restrictions and the index for exclusions. Merchant onboarding and a checkout verdict are unnecessary. Configured private store bindings cannot be downgraded to public access.

The response contains a name, exact identifier, observed price in minor units, currency, stock availability, source, requested URL, merchant host and market. The host and item must match. Sold-out products remain readable. Missing or conflicting evidence fails closed. Use a separate prepare request for a purchase. Reads never issue a selection, create consent, write a purchase verdict, open a cart or authorize a payment. Product reads have separate agent request and first-sight counters with the configured agent limits. Per host, the first three reads without a verdict can run in a burst. One slot refills per configured first-sight interval. No product read consumes the first-sight slot for verifying a purchase.

All traffic still pays the shared host limit. With the default 12 requests per minute, web traffic is capped at eight, leaving four for the worker. Browsing and optional UCP comparisons together can spend up to six of the eight. The shared host and web rows apply the same lower burst threshold to browsing, preserving two requests for native verification. When only one web slot is configured, reads share it and optional comparisons are skipped.

## Release order

Land the shared storefront parsers and the UCP catalog module first. Deploy this change with `AGENPAZ_PRODUCT_READ_ENABLED` unset. After separate activation approval, enable it on backend web before the gateway. Keep the existing production approval, public-store, market and any-item gates. Roll back gateway first, then web. No worker or schema changes.

With `AGENPAZ_UCP_CATALOG_FIRST=1`, the reader first checks the public catalog for an exact observation. A missing match can fall back to a native store read. UCP and Shopify use the requested market. WooCommerce and structured page observations currently require US and explicit USD. Only an empty JavaScript shell can reach the optional isolated renderer. It requires an inspect key and no open key, and uses only discover and inspect. An unavailable renderer leaves such products unresolved.

For release verification use an approved signed-in connector with read-only requests. Check an unavailable variant, an excluded seller, a mismatched ID and an ambiguous product. Count an item only with an exact identity, explicit currency, price and availability. Report checkout and payment separately. Do not include buyer data in traces.
