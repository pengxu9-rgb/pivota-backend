# Magento / Adobe Commerce adapter

## Current scope

The native adapter covers Adobe Commerce PaaS/on-premises and Magento Open
Source. It uses a merchant-created Integration Access Token and keeps the core
catalog and telemetry contracts platform-neutral.

```text
POST /integrations/magento/connect
POST /products/sync-universal/
GET  /integrations/magento/{store_id}/status
GET  /webhooks/adobe-commerce/{store_id}?challenge=...
POST /webhooks/adobe-commerce/{store_id}
```

Catalog synchronization uses `GET /rest/{store_view}/V1/products` with
`searchCriteria` pagination. Configurable products additionally read
`GET /rest/{store_view}/V1/configurable-products/{sku}/children`. Products and
children are mapped into `StandardProduct` and `StandardProductVariant`, then
flow through the existing universal catalog ingest without a Magento-specific
core path.

The adapter treats missing inventory data conservatively: a product is not
declared orderable unless Magento returns usable stock state. Access tokens are
stored only in the existing merchant-store credential blob and are never
returned by status endpoints.

## Telemetry boundary

Universal Web/Server Collector and `/merchant-events/v1/batch` remain the
coverage path for browser product, cart, checkout, session, and agent-identity
events. The native Adobe I/O Events receiver adds asynchronous order, payment,
and refund closure without changing the canonical event bus.

Set both `adobe_io_client_id` and the store-specific `adobe_io_provider_id` on
`POST /integrations/magento/connect`, register the returned
`adobe_io_webhook_path` in Adobe Developer Console, and subscribe the Commerce
event provider to these observer events:

- `observer.checkout_submit_all_after`
- `observer.sales_order_save_after`
- `observer.sales_order_invoice_save_after`
- `observer.sales_order_creditmemo_save_after`

The receiver supports Adobe's GET challenge, verifies that every CloudEvent is
addressed to the configured `recipientclientid` and signed provider `source`,
and validates at least one RSA-SHA256 Adobe I/O signature. Public keys are
accepted only from the fixed `static.adobeioevents.com/prod/keys/` namespace
and cached for less than 24 hours. Single-event and batches of up to 100
CloudEvents are supported.

The mapper persists only allowlisted commerce facts. It never retains address,
email, arbitrary extension attributes, or payment-card fields present in the
full Commerce observer payload. Paid invoices create `payment.succeeded`; fully
paid orders create `order.paid`; successful credit memos create
`refund.succeeded`. All facts carry the native order ID into the existing
`MerchantCommerceEvent` ledger for correlation.

Configure each Commerce subscription with only the fields needed by the mapper:

- checkout/order: `entity_id`, `increment_id`, `state`, `status`,
  `grand_total`, `total_paid`, `total_due`, `order_currency_code`,
  `customer_id`, `payment.last_trans_id`, and item `item_id`, `product_id`,
  `sku`, `qty_ordered`, `price`, `row_total`, `row_total_incl_tax`
- invoice: `entity_id`, `order_id`, `state`, `transaction_id`, `grand_total`,
  `order_currency_code`, and the same safe item commerce fields
- credit memo: `entity_id`, `increment_id`, `order_id`, `state`,
  `transaction_id`, `grand_total`, `order_currency_code`, and the same safe item
  commerce fields

Do not subscribe address, email, payment-card, or arbitrary extension-attribute
fields.

Adobe Commerce Webhooks are deliberately not used for telemetry because they
are synchronous interception/validation hooks and can affect the originating
Commerce operation. Adobe I/O subscription and Developer Console registration
remain merchant-side setup; the catalog Integration Token alone cannot create
that registration.

Adobe Commerce as a Cloud Service is also a separate authentication increment:
it uses IMS OAuth 2 server-to-server credentials plus Adobe organization/API
headers and a different REST base URL. Those credentials are deliberately not
accepted by the PaaS Integration Token connection route.

## Official references

- https://developer.adobe.com/commerce/webapi/rest/
- https://developer.adobe.com/commerce/webapi/get-started/authentication/
- https://developer.adobe.com/commerce/webapi/rest/use-rest/performing-searches
- https://developer.adobe.com/commerce/webapi/rest/tutorials/orders/order-add-items
- https://developer.adobe.com/commerce/extensibility/events/
- https://developer.adobe.com/commerce/extensibility/events/events-reference
- https://developer.adobe.com/events/docs/guides/
- https://developer.adobe.com/commerce/extensibility/webhooks/api
- https://developer.adobe.com/commerce/webapi/rest/authentication/server-to-server

## Scoped merchant catalog

The merchant catalog extension defaults off. In an authorized test environment set
`MAGENTO_MERCHANT_CATALOG_ENABLED=true`, then connect with `use_catalog_grant=true`.
The returned store ID binds each permitted view and its native website. Legacy
connections keep the original universal sync path. An already-synced legacy store
requires identity reconciliation before moving its numeric IDs to scoped IDs.

Use the existing `POST /merchant/integrations/commerce-index/sources` with
provider `magento`, status `active`, a real `consent_ref`, and the authorized
mapping at `source_metadata.magento_views[store_id][store_view_code]`. Keep
existing approved views when updating that source contract. A view records:

| Field | Meaning |
| --- | --- |
| `store_url` | Exact normalized HTTPS origin and optional installation path on the connected store |
| `market`, `currency` | Explicit buyer market and currency. REST catalog prices also require a matching observed website base currency |
| `catalog_storage` | `request_only` for transient discovery, or `durable` for canonical publication |
| `allow_discovery` | Permission to return normalized catalog pages. Canonical catalog publication and buyer-facing offers also require this grant |
| `allow_live_quote` | Permission to read a fresh storefront quote for one exact parent and variant |
| `allow_matching` | Permission to process variant identifiers through shared matching and enrichment |
| `retained_use` | Set `ongoing_publication_and_derivatives` only when Pivota may continue holding and publishing existing copies and derivations after access ends, including enrichment/model processing |
| `expires_at` | Optional timezone-qualified end of access. Expired or malformed terms close reads and reingest |

Disabling the source or removing a view stops new scoped requests. A revocable
discovery or limited-retention agreement can use request-only reads. These return
`Cache-Control: private, no-store` and create no local catalog, identity or matching
rows. Existing durable systems preserve content keys, quality snapshots and derived
indexes. Use request-only access for a grant requiring erasure of those copies on
withdrawal. Source quarantine can suppress selected readers and the existing
pruner can tombstone listings, but neither purges shared derivatives. Reserve
the `adobe_platform_feed` provider for future contracts. Its adapter and activation
are disabled.

All of these POST operations resolve an active merchant store and its exact view:

| Suffix under `/integrations/magento/{store_id}` | Body in addition to `store_view_code` | Result |
| --- | --- | --- |
| `/capabilities` | None | Read-only REST collection check where allowed and GraphQL schema evidence for storefront, catalog and cart. An unavailable schema yields unknown capabilities |
| `/catalog/read-page` | Optional `after_entity_id`, `updated_since`, and `limit` (1–100) | One transient normalized page for authorized discovery |
| `/catalog/sync-page` | Same | Idempotent cache/Commerce Graph ingest, counts and next entity cursor |
| `/live-offer` | Exact `parent_sku`, `variant_sku`, `market`, `currency` | Current final price plus currency and stock state, or an unverified response. No quantity guarantee |

In a sandbox set `PIVOTA_MERCHANT_TOKEN` to its merchant session credential and run:

```sh
python scripts/sync_magento_catalog.py --base-url "$PIVOTA_TEST_ORIGIN" \
  --store-id "$STORE_ID" --store-view-code "$STORE_VIEW" --checkpoint ./magento-cursor.json
```

The runner performs a full pass first. Later runs include products updated since
the start of the preceding successful pass. A child-only change may leave its
parent's timestamp untouched, so each delta page also lists configurable parents
and asks Magento once for the IDs updated since the cursor. A parent's children
are re-read only when the parent or one of its `configurable_product_links`
changed. If that ID list is unreadable or over 1,000 IDs, every parent on the
page is re-read. Sales never move `updated_at` (Magento records them as
reservations), so sale-driven stock is left to the serving-time live check.

Neither `GET /V1/products` nor `/configurable-products/{sku}/children` returns
`stock_item` on Magento 2.4.8. Each scoped page therefore makes one storefront
GraphQL read (`products(filter: {sku: {in: ...}})`, `Store` = the granted view) for
its parent SKUs. Magento's `stock_status` (salable, MSI reservations included)
sets each variant's `available`; a child is available only with its parent, and a
SKU the storefront does not return (out of stock and hidden, not visible, disabled)
is unavailable. Quantities stay unknown (0). If that read fails the page fails and
the cursor stays. Legacy page-number reads are unchanged and still carry no stock.

The checkpoint binds
origin, store, and view. It advances only after page acceptance. `--full` detects
hard deletions and assignment changes that produced no update event. Use periodic
full passes in addition to deltas. Pages reflect successive merchant reads, not
a transactionally frozen snapshot.

The full pass reconciles only the entity-ID interval it read in the selected
store/view/market namespace. A delta reconciles explicitly withdrawn products
and removed child memberships. The existing `CATALOG_SYNC_PRUNE_TOMBSTONE_ENABLED`
switch and scope cap govern retirement; a blocked reconciliation returns 409 and
leaves the cursor for retry. Currencies and observed website ID come from store
configuration, with a website filter on the products REST request. SKU and entity
ID are scoped to the listing. Verified GTINs flow to existing matching. Product
referrals use the merchant's same-host scoped base link and the existing attributed
redirect. Inventory and base price caches never authorize payment. Sandbox and
merchant acceptance must establish actual merchant-specific offers.

[Adobe REST search criteria](https://developer.adobe.com/commerce/webapi/rest/use-rest/performing-searches) ·
[Store configuration](https://developer.adobe.com/commerce/webapi/graphql/schema/store/queries/store-config) ·
[Configurable product variants](https://developer.adobe.com/commerce/webapi/graphql/schema/products/interfaces/types/configurable)

## Checkout and payment

The gateway owns the native guest-cart client and isolated Open Source environment in `PIVOTA-Agent/integrations/magento-sandbox`. The corresponding backend read test is `tests/test_magento_open_source_sandbox.py`. Adobe Shopper MCP has a separate tenant binding and sandbox operator command in the gateway's `mcp-server` package. Payment acceptance is scoped to the exact merchant, view, market, currency, checkout method, rail and program. [Partner evidence and AgenPaz routing](MAGENTO_PAYMENT_ACCEPTANCE.md)
