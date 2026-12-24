# Public product reads

The authenticated gateway sends the explicit purpose `product_read` to the private prepare route. The caller needs an approved production agent, a verified buyer, the gateway policy header and an enabled market. The server checks seller restrictions and the index for exclusions. Merchant onboarding and a checkout verdict are unnecessary. Configured private store bindings cannot be downgraded to public access.

The response contains a name, exact identifier, observed price in minor units, currency, stock availability, source, requested URL, merchant host and market. The host and item must match. Sold-out products remain readable. Missing or conflicting evidence fails closed. Use a separate prepare request for a purchase. Reads never issue a selection, create consent, write a purchase verdict, open a cart or authorize a payment. Product reads have separate agent request and first-sight counters with the configured agent limits. Per host, the first three reads without a verdict can run in a burst. One slot refills per configured first-sight interval. No product read consumes the first-sight slot for verifying a purchase.

All traffic still pays the shared host limit. With the default 12 requests per minute, web traffic is capped at eight, leaving four for the worker. Browsing and optional UCP comparisons together can spend up to six of the eight. The shared host and web rows apply the same lower burst threshold to browsing, preserving two requests for native verification. When only one web slot is configured, reads share it and optional comparisons are skipped.

## A link without an item ID

A read that names no item is not answered with a default when the page shows that there is a choice. If the store sells one item at that address, the read returns it. If it lists several, the read returns `product_options` instead of `product_read`: the merchant host, requested URL, market, source, product name, currency and 2 to 50 `variants`, each with its ID, title, option names and values, price in minor units and availability. The list holds every option the store publishes there, or there is no list. On a page, every option must pass the same exact checks as a read of that option alone. Anything the page declares that sets one option apart is shown, or the list is refused, and a buyer must be able to tell the options apart. The title is cut to the option's own part only at a separator after the product name.

Without a list the answer is `product_ambiguous`. That includes a Shopify product with more than one page of variants, option IDs in UUID form, a product whose sold-out option cannot be proved, and one item in the page data beside an open option in a cart form. A select or a radio group counts as open unless it holds a single value, sold-out values included. A swatch always counts. Quantity, country and subscription controls do not. The reader knows the option controls of common carts. It also knows the marks that some platforms put on a choice outside every form: Salesforce values, lists and swatches, VTEX buttons, Cafe24 lists and its `has_option` statement, Squarespace options and Volusion fields. Two different values of one option are a choice. One value is not. Salesforce values and VTEX buttons inside another product's card do not count, and Cafe24 lists do not count when the page itself says that its product has no options. A store that offers its options in another way, such as unmarked buttons, is read as the one item its page describes, so show the buyer the item's name and price before a purchase. Prepare gives `product_ambiguous` for the same pages when the link names no item.

A list or a radio group outside every cart form counts in two cases:

- Its name is an option's (`size`, `item-color`, `Choose your size`). It stands outside all forms, in the product's own form, or on a page where we see no form of the product's own. A list whose only values are `yes` and `no` (also on and off, and the same words of a few languages) is a switch, and its name does not count: some shops leave their theme's settings on the page. Inside the product's form, and on a page without one, a switch is a choice like any other.
- Its name says nothing we know, and it has several values. It stands in the product's own form, or on a page where we see none.

The product's own form is one that is called a cart and adds an item, or one with a field named for a quantity or for adding to the cart. A form for something else (a search, a review, a login) never counts. In a form that asks for an email address or a password, only an option's name does. A shop's own lists do not count in the second case: currencies, countries and states, languages, stars, sorting, search and the like (`_SITE` and `_WEAK` in `read_form_options.py`). A real option with such a name, for example tea by country, is read as before: as the one item that the page describes.

The search for the one ID (below) asks more strictly. There any control with several values is a choice, unless its own name says that it asks something else (`_OTHER`, `_ASIDE`, `_ELSE` and `_PAYS`: for example quantity, country, sorting, reviews, currency, newsletter, price alarm, consent, payment method) and no label of it names an option. Delivery and pick-up are something else only when every value is a way to ship or pick up (`Standard`, `store pickup`, but not `email` or `Ship by mail`). A list without a name is no choice when its label is `Display prices in:`.

Ecwid draws each option in a box of its own (`details-product-option`), and the page's data has one ID for the whole product. That ID does not say which value the buyer wants. So while a box holds a list or radio buttons with several values, the read and prepare answer `product_ambiguous` for the link with that ID as well as without it. An optional extra (a checkbox) stops only a link without an ID. Apart from that, and from the checks that some platforms' own readers make, an open choice does not refuse an ID.

Some page evidence counts only for an item that the caller names: a product beside a list of suggestions or a second object with only reviews, a price range over one item, a product code or number in the address, a language in the address. When the read of a link without an ID ends in a refusal, the reader looks for the one ID that the page gives its own item, and makes the exact read of that ID. The answer is the same as for a caller who sent it. The reader takes no ID from a page with two products or IDs, a stated group, a price range over more than one item, a UUID, or an address that selects an item (`?sku=`: the store's default). It also takes none when the page shows a hint of a choice: a list or radio group with several values, a swatch, size letters or words, a legend or label that asks for an option, a link to the same address with something chosen in it, data that lists several sizes, colors or models, or two buttons whose words do not say that they do something else (`38` and `39`, but not `Add to cart` and `Search`). Shops that draw their options in the browser have them only in the page's scripts, so a list of two or more sizes, colors, variants, SKUs, options or values there, or in an attribute, is a hint as well, also when it belongs to a suggested product. So are a heading such as `Select size` and an element that is named for an option (`<size-picker>`). The log says which of our words stopped it (`own_item_id withheld=data:variants`), never the store's text. A wrong hint costs only this extra read. When the exact read refuses too, the answer keeps the first reason. This list of hints cannot be complete. It shows that the page states one item and that we saw no choice, never that the store has no other options. So show the buyer the item's name and price here too.

A WooCommerce product with variations is read twice: the product, then all its variations in one request. A variation counts by its own record, never by the product's copy of it. The list holds what the shop's page offers. It is refused above 50 options, when one leaves a choice open ("any size"), or when one cannot be proved. An exact variation ID is read with its product, which holds the brand and the names of the choices. The product's own ID is `variant_mismatch`. Prepare gives the same list for such a product and takes one variation from it, by its ID.

The index is asked about every listed option, as a SKU and, for items without a parent, as a product. So a list is refused for the same exclusions as a read of any one of them. Seller checks also run before a list is returned. It carries no promotion and authorizes nothing.

An exact ID that a readable product does not have is `variant_mismatch`.

A list or a read is browsing evidence. Prepare can still refuse the option. Outside Shopify and WooCommerce it does not yet take one option from a page that describes them as a product group or as several offers of one product, whatever ID is sent.

## One item ID

On a BigCommerce page the read returns the product ID of the store's cart form, whether the caller sent it, the SKU or nothing, when prepare's own parser takes that ID from the same page and the listed item is bound to the page. `requested_variant_id` then names the SKU that was sent. In every other case the read keeps the ID the page lists. The index is asked about both IDs, whichever one was sent.

## A cached page

Freshness limits are unchanged: one hour for a dated observation, seconds for a price that prepare may offer. When prepare gets a cached page it asks for the same address again, as before. If the answer is still cached, it makes one last GET with a random `nocache` key, so that a shared cache has nothing stored for it. A read makes that last GET when the page is beyond its hour. Every GET is metered and the original time limit covers all of them. The page must still name the original URL as its own. A store may repeat the requested address in the page, so our own key is removed from the answer before it is read. A store that refuses the key, or answers from a cache again, is refused with `store_response_stale`. Optional promotion lookups get no second request.

A first sight that the store answered stays spent, even when a later request of the same check fails.

## Release order

Deploy the matching gateway first, then backend web, then the purchase worker. The previous gateway rejects `product_options` and `requested_variant_id` as an unreadable answer. It never treats them as a product. To roll back, restore the backend first, then the gateway. The worker shares the page fetch, so a purchase that needed the last GET cannot be rechecked by an older worker: it ends as unavailable, never as a charge. No schema changes.

The same order holds for WooCommerce variations in prepare. The previous gateway answers a list from a store page as unavailable. An older worker cannot recheck a purchase of a variation: it ends as unavailable, never as a charge.

`AGENPAZ_PRODUCT_READ_ENABLED` turns product reads on, on backend web before the gateway. To turn them off, unset it on the gateway first. Keep the existing production approval, public-store, market and any-item gates.

With `AGENPAZ_UCP_CATALOG_FIRST=1`, the reader first checks the public catalog for an exact observation. A missing match can fall back to a native store read. UCP and Shopify use the requested market. WooCommerce and structured page observations currently require US and explicit USD. Only an empty JavaScript shell can reach the optional isolated renderer. It requires an inspect key and no open key, and uses only discover and inspect. An unavailable renderer leaves such products unresolved.

For release verification use an approved signed-in connector with read-only requests. Check an unavailable variant, an excluded seller, a mismatched ID and an ambiguous product. Count an item only with an exact identity, explicit currency, price and availability. Report checkout and payment separately. Do not include buyer data in traces.

## Exact evidence on a storefront page

Only the read path recognizes the additional product graph, selected variant and legacy product-code evidence. It can reduce a product group to a single explicitly requested child or use a single exact offer corroborated by its aggregate. A parent, a range and a recommended product cannot select a variant. A public product initializer contributes literal JSON only. The reader never evaluates that script or submits a form. Ambiguity, invalid scope, unsupported price conditions or disagreement on identity, money or stock stop the read.

An alternate route needs exact product evidence and the original host. Only the requested URL is fetched. Each admitted page path and additional product identifier participates in index exclusions before a result is returned. Every live seller and brand gate still applies. The checkout path performs its own verification from scratch.

HTML retrieval accepts a single valid gzip stream from an origin that ignored the identity request. Both received and decoded sizes must fit the existing 2 MiB limit. Redirects, oversized bodies and access challenges remain unsupported. The one-hour age limit is unchanged. A dated observation includes its age and never carries promotion hints.

A store at a `/products/` address is asked as a Shopify store first. A 404 without Shopify's version header means that it is not one, and the page is read. After any other definite answer (200, a redirect, 400, 401, 403, 405, 410 and the like) this read looks at the page too, but only when neither the answer nor the page shows a sign of Shopify. Its name, `/cdn/shop/` and `shop.app` are signs, so a page that only mentions Shopify stays refused. Such an answer never starts the renderer of this read. A timeout, a 202, a 429, a 5xx or a challenge that says so in its headers stays a refusal, and the page is not requested. An address with a trailing slash was never Shopify's own: its page is read after any of these answers, as before.

This holds for the read only. Prepare and the worker still go on from a plain 404 alone. A denial, a block page and a store on another platform can give the same answer, and none of them establishes absence for a purchase. So a product at such an address can be read and is then refused in prepare with `store_response_invalid`.

## Price in prepare

Prepare asks its own strict price check first. For an offer that this check refuses, it asks the read's check: a second amount that repeats the price, a higher crossed-out price, or an end date that has not passed. The price always comes from the offer, never from the second amount. A member price, a price for more than one unit, a sale price in the second block or a different currency is still `price_unverified`. A brand is still required for a purchase and not for a read.

The service logs the read outcome and a closed refusal reason, with separate page validation stages and optional promotion outcomes. A refused store answer is logged as `store_read` with its source, HTTP status and reason. For the Shopify question, `not_shopify` means only that the answer showed another platform, and the read may still succeed. A plain 404 is not logged. Missing product data is logged as `product_data missing=` with our own field names. An open choice is logged as `open_choice seen=` with `box`, `mark` (a platform's own mark), `form` (in the cart form) or `list` (outside it). For a link without an ID, `own_item_id withheld=` names the kind of sign and the sign: `control:`, `hint:` or `data:`. These lines are warnings, because production drops lower levels. They hold no address, header or text of the store. Compare those counts by revision. Do not infer a cause from HTTP 409 counts across different product mixes.

## Offline regression

Run the following from the backend root using a private, reviewed fixture directory. The pack contains the ordered 150 US/USD selections, independent page evidence keyed by test ID, and local HTML named by test ID. Each body must match its SHA-256 digest. The reader evaluates dates at capture time. Missing and oversized bodies remain explicit. The suite checks exact IDs, prices, stock and negative controls. The optional expected file also catches lost reads and changes in typed offers.

```sh
python3.11 -m scripts.replay_storefront_reads \
  "$PACK/products.json" "$PACK/public-evidence.json" "$PACK/raw" \
  --expect "$PACK/expected.json"
```

No live endpoint is queried. Keep real captures out of source control. A synthetic pack runs in CI. The two parsers are scored independently, including offers on products that could not pass a live read. API routing, cache validity, agent authorization, seller standing and live coverage require separate verification through the signed-in connector.

A handle under `/products/` may hold a word like `basket`, `order` or `login` (`/products/basket-tote`). A handle made only of such words and numbers (`/products/cart-add`, `/products/order-1234`) is refused before any request. At such an address only Shopify's answer or the store's public catalog is used. The page itself is not read, because prepare could not buy from it.

Prepare's first request for a page may take four seconds, because some stores need three to build a large one. All of prepare's requests still share one seven-second limit. An optional promotion hint keeps the shorter limit.
