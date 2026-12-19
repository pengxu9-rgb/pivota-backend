# Public product reads

The authenticated gateway sends the explicit purpose `product_read` to the private prepare route. The caller needs an approved production agent, a verified buyer, the gateway policy header and an enabled market. The server checks seller restrictions and the index for exclusions. Merchant onboarding and a checkout verdict are unnecessary. Configured private store bindings cannot be downgraded to public access.

The response contains a name, exact identifier, observed price in minor units, currency, stock availability, source, requested URL, merchant host and market. The host and item must match. Sold-out products remain readable. Missing or conflicting evidence fails closed. Use a separate prepare request for a purchase. Reads never issue a selection, create consent, write a purchase verdict, open a cart or authorize a payment. Product reads have separate agent request and first-sight counters with the configured agent limits. Per host, the first three reads without a verdict can run in a burst. One slot refills per configured first-sight interval. No product read consumes the first-sight slot for verifying a purchase.

All traffic still pays the shared host limit. With the default 12 requests per minute, web traffic is capped at eight, leaving four for the worker. Browsing and optional UCP comparisons together can spend up to six of the eight. The shared host and web rows apply the same lower burst threshold to browsing, preserving two requests for native verification. When only one web slot is configured, reads share it and optional comparisons are skipped.

## Release order

Land the shared storefront parsers and the UCP catalog module first. Deploy this change with `AGENPAZ_PRODUCT_READ_ENABLED` unset. After separate activation approval, enable it on backend web before the gateway. Keep the existing production approval, public-store, market and any-item gates. Roll back gateway first, then web. No worker or schema changes.

With `AGENPAZ_UCP_CATALOG_FIRST=1`, the reader first checks the public catalog for an exact observation. A missing match can fall back to a native store read. UCP and Shopify use the requested market. WooCommerce and structured page observations currently require US and explicit USD. Only an empty JavaScript shell can reach the optional isolated renderer. It requires an inspect key and no open key, and uses only discover and inspect. An unavailable renderer leaves such products unresolved.

For release verification use an approved signed-in connector with read-only requests. Check an unavailable variant, an excluded seller, a mismatched ID and an ambiguous product. Count an item only with an exact identity, explicit currency, price and availability. Report checkout and payment separately. Do not include buyer data in traces.

## Exact evidence on a storefront page

Only the read path recognizes the additional product graph, selected variant and legacy product-code evidence. It can reduce a product group to a single explicitly requested child or use a single exact offer corroborated by its aggregate. A parent, a range and a recommended product cannot select a variant. A public product initializer contributes literal JSON only. The reader never evaluates that script or submits a form. Ambiguity, invalid scope, unsupported price conditions or disagreement on identity, money or stock stop the read.

An alternate route needs exact product evidence and the original host. Only the requested URL is fetched. Each admitted page path and additional product identifier participates in index exclusions before a result is returned. Every live seller and brand gate still applies. The checkout path performs its own verification from scratch.

HTML retrieval accepts a single valid gzip stream from an origin that ignored the identity request. Both received and decoded sizes must fit the existing 2 MiB limit. Redirects, oversized bodies and access challenges remain unsupported. The one-hour age limit is unchanged. A dated observation includes its age and never carries promotion hints.

The service logs the read outcome and a closed refusal reason, with separate page validation stages and optional promotion outcomes. Compare those counts by revision. Do not infer a cause from HTTP 409 counts across different product mixes.

## Offline regression

Run the following from the backend root using a private, reviewed fixture directory. The pack contains the ordered 150 US/USD selections, independent page evidence keyed by test ID, and local HTML named by test ID. Each body must match its SHA-256 digest. The reader evaluates dates at capture time. Missing and oversized bodies remain explicit. The suite checks exact IDs, prices, stock and negative controls. The optional expected file also catches lost reads and changes in typed offers.

```sh
python3.11 -m scripts.replay_storefront_reads \
  "$PACK/products.json" "$PACK/public-evidence.json" "$PACK/raw" \
  --expect "$PACK/expected.json"
```

No live endpoint is queried. Keep real captures out of source control. A synthetic pack runs in CI. The two parsers are scored independently, including offers on products that could not pass a live read. API routing, cache validity, agent authorization, seller standing and live coverage require separate verification through the signed-in connector.
