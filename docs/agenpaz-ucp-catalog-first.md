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

## Compatibility evidence in a purchase preview

An authenticated gateway can send `X-Pivota-Checkout-Compatibility: v2` (or legacy `v1`) on a signed
guest purchase preview. This requests a summary of the existing verification.
It grants no merchant access, enables no flags and adds no network call.
Old clients receive the previous response. New clients must accept a response
without the summary. Deployments and rollbacks can occur in either order.

Only a successful one-unit dynamic live preview with an exact selected variant
and the existing any-item switch can return this optional top-level field.

```json
{
  "checkout_compatibility": {
    "native_evidence": "shopify",
    "ucp_catalog": "match",
    "ucp_checkout": "advertised",
    "guest_checkout": "unverified",
    "payment": "unverified"
  }
}
```

- `native_evidence` identifies the parser or inspection method that established the
  selected item. `shopify`, `woocommerce` and `bigcommerce` describe native evidence.
  `structured`, `form` and `browser` describe methods shared across store platforms.
  A platform name in the page or a product in the index is insufficient.
- `ucp_catalog` compares a unique exact item with the independently verified native
  price, currency and availability. `match` and `conflict` require the same currency.
  Ambiguity, inconsistent positive stock, missing data and unreadable responses leave
  it `unverified`. Keep the native selection authoritative and explain any discrepancy.
- `ucp_checkout` is `advertised` only for a matching checkout capability on the
  supported version and validated shopping MCP route. A checkout-only profile at
  the pinned version can declare this without a catalog call. Otherwise the value
  is normally `unverified`. In v2, `profile_only` identifies an unsupported version
  declaring checkout without a catalog, with a unique same-host or www-to-apex
  shopping MCP declaration. This flag is cached with the negative catalog result for
  60 seconds. No endpoint is followed or negotiated from that declaration. V1
  continues to say `unverified`. No routing, budget or timer change.
- Both UCP fields are `not_checked` with the existing catalog switch off. Under that
  switch, unavailable evidence, including an exhausted comparison allowance, stays
  `unverified`. The header does not override admission or budgets.
- Guest checkout and payment remain `unverified`. The merchant keeps the existing
  order and payment flow. There is no call to create or complete a UCP checkout.
  Nothing in the summary is input to start, authorization, routing, or worker
  revalidation. The separate promotion cart check retains its own existing controls.

## Offline verification across stores

Run `python -m scripts.replay_agenpaz_compatibility captures/manifest.json`.
Use `--expect captures/report.json` to compare a rerun with an earlier output.
No database, credentials, network calls, cart submissions or browser sessions are
needed. Keep real captures outside the repository. Only use public, buyer-free
product data. The tests use synthetic responses.

The manifest is a JSON array. Each row has a unique short `id` (letters, digits,
underscores or hyphens), a canonical HTTPS product `url`, the exact string
`variant_id`, a `kind` and a `sha256` object. The object maps each included part
to the lowercase SHA-256 digest of the saved response bytes. Put every part beside
the manifest as `<id>.<part>`. Hash or size failures stop replay.

| Part | Expected saved body |
| --- | --- |
| `native` (required) | For `shopify_graphql`, the public US Storefront market query for this variant. For `woo_json`, the simple Store API product by ID. For `woo_variation`, the selected variation by ID, with the parent product URL in the manifest. For `html`, the product page including its exact native form ID or SKU. |
| `ucp` | Public UCP business profile from the store host |
| `compat` | Supported version profile, when the planner requires it |
| `lookup` | Successful JSON-RPC `lookup_catalog` response for the one US variant |

For `woo_variation` also save the Store API parent body as `<id>.parent` and include its digest in `sha256.parent`. Both captures are limited to 512 KiB each. The variation must belong to the parent and resolve every choice. A parent alone cannot prove a selected price.

Replay reports the root profile's checkout declaration separately from the pinned
buyer profile result. Only exact ID lookups are compared offline. An absent
optional body leaves the corresponding check unverified. Generic HTML can cover
SHOPLINE, Shoplazza or custom sites only if the same product and checkout evidence
passes. A URL containing a SKU, multiple choices, or a mismatched canonical URL
cannot supply a missing selection. Parser results describe one captured US item.
Capture provenance, freshness, seller policy, native API precedence on shared
paths, browser execution, guest access and payment acceptance require separate
evidence. Never infer site-wide coverage or initiate an order from this report.

## Exact merchant controls

`AGENPAZ_MERCHANT_CONTROL_HOSTS` defaults to empty. It accepts comma-separated
exact lowercase product hosts. There is no wildcard or implicit www match.
Keep it empty pending separate merchant and payment partner validation.
The existing approved dynamic, any-item, US/USD, one-unit, admission, seller,
exclusion, freshness, storage and strategy gates still apply. Shared product
paths require the positive Shopify API absence check. The same host list and
strategy must be available at worker revalidation. Revoking a host can prevent
a pending purchase from continuing. Long IDs depend on migration 334.

* SHOPLINE requires a tenant on myshopline.com or the reviewed custom domain below, one main product, matching
  canonical and offer URLs, price agreement, positive stock, matching parent
  and variant fields and one enabled main add control for one unit. Matching
  installment and quick-view copies cannot supply the main control. The
  structured-link gate is also required. The existing partner path can use
  the store's [single-item permanent cart link](https://developer.shopline.com/docs/apps/sales-channel/permanent-cart-links/).
  The AJAX form is never submitted. V2 identifies this proof as `shopline`.
  V1 omits this new strategy. A standalone exact item read does not grant
  purchase eligibility or need the host switch.
* A Shoplazza product JSON selection needs its exact UUID, matching canonical
  URL, explicit brand or the pinned Ajax exception below, parent, selected record and matching variant list,
  stock, price and a static one-unit POST form or the Ajax proof below. All identifiers count
  for exclusions. A JS button alone is insufficient.
* A numeric independent product page without a canonical link can use matching
  Open Graph and uppercase offer URL evidence plus the same product ID in
  its path, structured SKU and form. The only multipart exception is described below.
* Both static URL-encoded cases require the guest-cart gate and a single supported POST
  to the same store's /cart/add. The existing worker rechecks the binding,
  submits at most once and verifies a portable checkout separately. Preview
  never posts a form. The existing WooCommerce and BigCommerce paths keep
  precedence. No merchant ACP capability or partner support is inferred.

Replay runs the new parsers offline without the host switch. It measures what
the saved page proves. It cannot confirm live availability of a partner, a
tenant's permission, guest checkout, an order or a payment.


### P1 follow-up for merchant cart controls

Keep all new paths off pending separate validation. Preview reads the product
page only. The same approved guest worker retains the durable claim, verifies
the original item again and makes at most one add attempt. A timeout, login,
lost reply, changed selection or ambiguous response stops the attempt. A
fresh cookie-free read must still prove the exact one-unit USD checkout before
the existing partner can receive any portable link. A cart response cannot
prove payment acceptance. No ACP, UCP checkout or payment permission changes.

* The SHOPLINE server-rendered theme can use the same gated permalink only
  for a US page with an explicit USD offer. A selected ID supplied by the
  buyer must equal the displayed variant, its list record and SKU URL. The
  parser checks the parent, price, brand, options, stock, quantity and add
  control. It never runs page code or chooses the first variant for the
  buyer. The parent, printed SKU and variant ID all participate in exclusion.
* Both new POST methods also require an exact host in
  `AGENPAZ_MERCHANT_ACTION_HOSTS` (empty by default), in addition to
  `AGENPAZ_MERCHANT_CONTROL_HOSTS`, any-item and the existing guest-cart
  gate. Configure neither list here. Removing a host blocks revalidation.
* Shoplazza requires the product JSON, seller, matching product form, checked
  option radios, quantity and add control. The worker uses the documented
  [single-variant Ajax action](https://www.shoplazza.dev/docs/theme/references/ajax-api/cart)
  with the product and variant IDs, quantity one and add-to-cart source.
  It never clicks buy-now. It checks one matching response line and reads
  the same host's cart. No response-supplied API endpoint is followed.
* The independent short order form requires a numeric ID, displayed one-unit
  USD price, positive stock and a specific multipart add button. The worker
  rebuilds four text fields from its own fresh page. It never serializes
  arbitrary controls, files, wishlist values or a buyer session. The ephemeral
  form token stays out of the binding, ledger and responses.
* Signed v2 reports `shoplazza_ajax` and `multipart_form` when eligible.
  V1 keeps `form`. Offline replay can report `shoplazza_control_missing_vendor`
  without admitting the product. A site name cannot supply a missing vendor.

On 19 pinned public captures, the earlier P1 parser recognized five items
and this revision recognized eight. Three in-stock Pololu pages accounted
for the difference. Two Artssus controls lacked a vendor. Sunnystep's
tenant offered JPY and Yushop2u offered MYR. These examples do not establish
live guest checkout, real-store SHOPLINE execution or payment success.

### P1 store identity and US market evidence

Both pin maps default to empty. They are server configuration only. Product
URLs, page metadata, tool arguments and replay files cannot enroll a store.
Keep activation on hold pending merchant, partner and release review. Changing
a pin can interrupt pending work. Review open purchases before rotation.

* For modern SHOPLINE forms, require the US customer country and USD in the
  storefront bootstrap, an exact public product route, no signed-in customer
  or design mode, and agreement with selected country controls. A US option
  in a country list or a dollar sign alone cannot establish the market.
  If the bootstrap supplies `isLogin`, only boolean `false` is consistent
  with guest checkout. Preview and worker verification reject writes to
  protected fields even with comments between tokens, and reject calls
  that use the theme as a mutation target, such as `Object.assign(Shopline, patch)`.
  Copying the theme into a separate object does not change its evidence.
  The older product preload path stays tenant-only with its own checks.
* Custom hosts additionally need an exact entry in
  `AGENPAZ_SHOPLINE_DOMAIN_PINS` of the form
  `{"shop.example":{"id":"1756288624321","handle":"demo"}}`.
  Confirm the mapping independently with the merchant before considering
  enrollment. Both fields must match the bootstrap and are bound to the
  selected item. The worker revalidates the pin before constructing a
  one-unit permalink on the original host. V2 reports `shopline_domain`
  for this distinct selection. V1 omits it. No redirect, script execution,
  automatic localization or currency conversion is used.
* Only a Shoplazza Ajax selection with an explicitly empty vendor can use
  `AGENPAZ_SHOPLAZZA_STORE_PINS`, for example
  `{"garden.example":{"id":"12543","slug":"flowers","name":"Florist"}}`.
  Require independent merchant verification of the store as the direct
  seller. Compare the custom host with its platform tenant on the same
  product. The store ID, slug and name must agree with the approved record.
  The product resource, site name, production settings, currency and both
  platform store references must agree on every read.
* The existing ledger vendor field carries the bound seller label for this
  strategy. It is never written to the product catalog. The product brand
  remains unknown. A brand restriction requiring resolution blocks the item.
  Preview, revalidation and the pre-add worker retain seller and exclusion
  checks. The response must still have one matching line, blank vendor and
  the original option pairs. V2 reports `shoplazza_store_ajax`. V1 retains
  `form`. Neither permits a guest checkout or payment on its own.

For a read-only consistency check, supply two saved public HTML responses
from independently verified origins. This command never fetches a URL,
changes configuration or grants approval.

```sh
python -m scripts.compare_shoplazza_store "$PRODUCT_URL" "$VARIANT_UUID" merchant.html tenant.html
```

Repeat `--also URL UUID MERCHANT_HTML TENANT_HTML` to compare further
products in the same run. Every pair must match on its own. The whole
set must share the exact custom host, tenant, store ID, name and slug.
Repeated paths, parent IDs or selected variants fail the comparison.
Compare the printed digests with the independent capture log. Matching files are
corroboration only. A copied page cannot establish ownership. Offline replay
uses the same pin maps when supplied to the test process. Keep these
results separate from the unconfigured baseline.

Across 23 saved products the previous parser recognized eight. Seven
remain without pins because a USD demo identified the customer country
as Japan. Two Artssus variants also passed with an isolated test pin.
Both tenant copies agreed and are excluded from the denominator. No
real US SHOPLINE page has yet passed this replay. Public listings without
raw variant and market proof, challenged hosts and redirects are not passes.

### Discovery on independent numeric product pages

For an admitted merchant, a one-unit preview without a variant can list
a single item at `/product/<id>` even when the page omits its canonical
link. The product SKU, Open Graph URL and exact uppercase `Offer.URL`
must agree with the literal address. The existing independent form
selector must still verify the price, availability, seller and one-item
control. A conflicting canonical, multiple choices or a missing host
permission stops discovery. Return the option for buyer confirmation.
Never submit the form during discovery.

For BigCommerce, a visible quantity of one is insufficient when the
native quantity limits preclude it or the page reports conflicting
availability. An HTML maximum of zero blocks selection even when the
theme uses zero in its own data attributes for an unset limit.

### Shoplazza single-item previews and US market observations

On an admitted Shoplazza store with a reviewed blank-vendor pin, a bare
product URL may return one option for buyer confirmation. Require proof
that the Shopify API is absent, both host permissions, exactly one
variant, one value per option and a matching Open Graph retailer UUID.
Run the native form, store and seller checks even when the ID is inferred.
Never select a default from a multi-variant product. Do not infer a brand
from the store name. Store identity checks also reject competing claims
on sibling variants and a tenant host that differs from the declared slug.
The two-file comparison uses the same selected item and form checks before
reporting a candidate. The result grants no permission.

For SHOPLINE preload themes, conflicting customer country, currency or
design-mode declarations invalidate a native preview even with a US
localization control. A declared handle must match the tenant. A numeric
store ID cannot be verified from the tenant hostname alone, so a preload
declaring one fails verification. Offline replay can additionally report
`shopline_market` for a localized `/en-us/products/<handle>` capture.
Keep the locale in the manifest URL and record the requested
[`country=US` parameter](https://help.shopline.com/hc/en-001/articles/55945269594265-Locking-a-Market-with-the-Country-URL-Parameter)
in the collection log. A matching theme route, localization form, USD
offer and stocked SKU can describe a **saved** price. Report the theme's
customer country and any meta refresh independently. This observation
never supplies a native result, a UCP comparison price or a checkout URL.
Suppress it on conflicting customer or locale data, replacement of the
theme object, or unknown computed writes. Only the exact reviewed
`loadFeatures` script from the three saved observations is exempt from
the computed-write check. A changed bundle needs review before reuse.

On 30 December 2026 the offline roster grew from 46 to 75 cases, including
two Shopify controls and negative/demo pages. Exact-ID replay recognized
25 without seller pins and 33 with an isolated Artssus pin, unchanged from
main on the same 75 responses. One of eight Artssus pages gained a
single-option preview without a supplied ID. Seven still required a choice.
Three localized SHOPLINE captures carried prices on a retired storefront
with a Japan customer country and a redirect. All 24 SHOPLINE captures
remained unverified for native checkout. No seller was enrolled.


### January 1 offline coverage

The 113-case replay includes 35 SHOPLINE, 32 Shoplazza, 18 WooCommerce,
10 BigCommerce, 16 independent and two Shopify control cases. With exact
IDs, 33 passed without a pin and 44 passed with the isolated Artssus pin.
All 113 verdicts stayed the same in both configurations. Three new pairs
matched on independent Artssus product paths. They represent one seller.
Five localized SHOPLINE price observations still showed a JP customer and
a refresh. No SHOPLINE page proved US checkout eligibility.

For a blank vendor, the parser recognizes the literal production settings
and the platform alias. Direct and computed assignments, prefix changes
and recognized Object or Reflect mutations of those roots veto the pin
and offline comparison. Ordinary reads do not establish identity. This
static check cannot authenticate a merchant or interpret arbitrary scripts.
Independent seller verification and the existing exact host pin remain
required. No checkout, payment or activation authority follows from replay.

### Explicit options at pinned Shoplazza stores

When the buyer supplies an exact lowercase variant UUID, an admitted, pinned
Shoplazza store can return a different option on the plain page. Preview,
recheck and the worker's pre-cart read request the public product page with
only the reconstructed `?variant=<uuid>`. The product URL, handle, seller
exclusions and purchase binding stay query-free. The response must still
prove the selected option, stock, USD price and native cart action. Branded
items retain the brand check. Blank vendors require the exact pinned store
identity and unknown-brand policy. An ignored selector or a change of seller
during worker recheck fails without a default-page or browser retry. Discovery remains limited
to a single unambiguous option. This change adds no pins or host grants.
