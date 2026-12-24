# Storefront promotions and buyer review

The [shared schema](../contracts/agenpaz-promotion-v1.schema.json) covers two optional outputs. The backend and gateway carry identical examples and schemas. No client can supply an offer, code, allocation, adjusted unit price or payment approval through these fields. Access rules for agents and buyers, seller exclusions, original unit price checks, quantity limits, spend caps, idempotency and hosted consent continue to apply.

## Agent reads and buyer pages

The [conditional example](../contracts/agenpaz-promotion-v1.json) is an optional `promotion` on a successful agent product read or an exact storefront preparation. The hook runs across admitted sellers and agents. A missing field means unknown. There is no cart creation, mutation, coupon attempt, account action or address disclosure during discovery, except the one anonymous cart described under [Store cart check](#store-cart-check). Internal picker and basket pricing skip discovery entirely. Conditional offers never enter buyer quotes, limits, digests or page copy.

Use the current product page within the request. An agent's native API lookup can use one additional budgeted, pinned read of the same admitted URL. A failed optional probe contributes no offer. Required admission, seller and price checks remain mandatory. Skip stale, ambiguous, out-of-market or unsupported data. The parser recognizes a bounded set of English phrases and structured shipping data. Optional rendered hints cover a subset of US offers during an existing private browser inspection. Pass only typed values. Never forward merchant instructions, code text, markup or session data.

With `AGENPAZ_PROMOTION_CODE_KEEP_ENABLED=1`, the same page body is also read for the code the store prints in its announcement bar. The code stays on our server, as an unverified `merchant_published` row written by the crawl's own writer. The agent's answer is the same with or without it. No extra store request is made, no code is tried on a cart, and nothing is shown to the buyer.

* Thresholds distinguish inclusive, exclusive and unclear boundaries. For a $59+ offer, $58.99 is one cent short on gross merchandise. For an offer over $59, $59 is still short. Neither proves eligibility. Some sellers use eligible merchandise after discounts and split shipments can have different rates.
* Keep sellers and currencies separate. A page can be served in another currency than the price read beside it: when its HTML states any other currency in a form we read (`page_currency`), or says its prices are converted, no offer with an amount is passed on, a percentage with a minimum spend included. Offers without an amount stand. Hints from the isolated browser rely on that browser's own currency proof instead. Percentage values are basis points. Monetary values are integer currency minor units. Quantity tiers, bundles, buy-one-get-one, gifts, coupons, membership and cashback are conditional. Preserve restrictions such as payment, subscription, first order, region, limited time, exclusions and “up to”. Do not add units, switch service, apply a code, sign up or count future credit as cash.
* Never assume that advertised savings stack. A $62 basket with free shipping costs less than the same basket with 10% off and $6.99 shipping at $62.79 before tax.

## Store cart check

`promotion` says what a store advertises. `cart_check` says what the store's own cart charged. They are separate fields, and `checkout_verified` stays `false`: a cart is not a checkout.

With `AGENPAZ_PROMOTION_CART_CHECK_ENABLED=1`, the preview of one exact item at a public Shopify store opens one anonymous cart there, with that variant and quantity and nothing else: no buyer, address, code or click ID. The answer is one of three:

| `cart_check` | Meaning |
|---|---|
| `status: checked`, `discount_minor: 0` | The store applied no automatic discount to this item and quantity. |
| `status: checked`, `discount_minor` above 0 | The store took this much off by itself. `subtotal_minor` is `items_minor` less it. |
| `status: not_checked` | Unknown: another platform, no budget, too slow, or a cart that does not add up. Never read it as no discount. |

A checked answer also names `source`, `variant_id`, `quantity`, `currency` and `checked_at` ([example](../contracts/agenpaz-cart-check-v1.json)). Every amount must agree: the unit price is the previewed one, and the difference is explained to the last cent by the automatic or script discounts the cart lists. A code's discount, a tax in the total or an unexplained difference is `not_checked`. Shipping and tax are not known without an address and are not claimed.

The check never changes the previewed price, the buyer's maximum, a buyer page or whether the preview succeeds. It runs after the page's offers are read, never at the same time (stores refused the page with a 429 when both requests arrived together). Each takes at most 1.2 seconds, within the preview's own limit. It uses the comparison share of the store request budget and little more than half of its burst. It can use a few of the store's web requests, but repeated previews of one store get `not_checked` before they are refused any earlier. A low `AGENPAZ_STORE_HOST_PER_MINUTE` can leave no room for it (`outcome=budget` in the log). Product reads, option lists, the picker and baskets never open a cart. The backend answers only a gateway that sends `X-Pivota-Cart-Check: v1`, because an older one refuses a preview with a field it does not know. The gateway adds a fixed note of its own and drops anything that does not fit the selection.

A live Shopify preview is for one unit, so a quantity offer (buy 4, save 10%) stays advertised and unproven for the quantity it needs.

### A discount on an approved purchase

Today a store's automatic discount stops an approved purchase: its cart must cost exactly the approved price. With `AGENPAZ_PROMOTION_CART_DISCOUNT_ENABLED=1` on the worker, the cart is read by the same rules and a discount the store applied by itself is accepted. It is stored on the purchase's live evidence row (migration 344) before the card can be used. The finished order completes with a lower item price only if it is the approved price less exactly that discount. Any other lower price is still held for a person. A cart with one discount on the item and another on the order is refused as today, until a real order shows which of them its item price leaves out. The approved maximum and the buyer's pages do not change. It has an effect only where `AGENPAZ_SHOPIFY_CART_API_ENABLED=1` makes us build the cart.

## Merchant evidence

Only an authenticated, final, bound checkout can supply a [review breakdown](../contracts/agenpaz-promotion-checkout-v1.json). Shipping is already net of shipping discounts. The public breakdown reconciles gross merchandise less item discounts, plus net shipping, tax and fees to the observed total. Reject incomplete evidence, conflicting rates, extra items, unallocated discounts, stale quotes and provisional amounts. A same-total substitution can still change the buyer's agreement.

* `promotion_quotes` validates complete server observations. Compare up to 16 returned alternatives with the unchanged selection and baseline, including the selected services, taxes, duties and fees. Bind buyer, agent, merchant, currency, market, destination, cart and material terms. Never synthesize a combination or silently accept a cheaper replacement. `promotion_woo` is a pure adapter for complete, independently confirmed WooCommerce Store API observations. Current guest links and diagnostic measurements do not establish a final WooCommerce cart. No new live cart writer or coupon search is enabled.
* Only validated savings on the authenticated Shop Pay review can appear to the buyer. The supported single-line UCP evidence and benefit deadlines are bound to the approval fingerprint. A merchant that refreshes the checkout session without changing the terms does not force a new tap. Each read checks the session lifetime. The itemized review and journal enforce the earliest applicable session, benefit and original buyer deadline. No additional checkout call or confirmation is required. A transient incomplete status with otherwise identical evidence preserves the tap and cannot submit. A changed or stale unsent approval returns to review. The update must match the held row and original tap and precede the send journal. Submitted and uncertain outcomes keep their existing recovery path.
* Explicit discounts on supported A2A checkout amounts require reconcilable totals. A total-only or cap-only checkout cannot substantiate a specific promotion. Never promise a price lock on these paths.

## Rollout and rollback

All settings default off. Only the discount on an approved purchase needs a migration (344, applied by hand). Deploy compatible backend and gateway readers through their reviewed main-merge workflows. Even with settings off, stale or changed unsent Shop Pay taps are discarded so rollback cannot revive a prior approval. Verify both versions and pilot access before any separately approved activation.

1. Enable `AGENPAZ_PROMOTION_PREVIEW_ENABLED=1` on web for advisory reads. Check legacy responses, fresh reads, merchant request budgets and the exact preparation price. Leave checkout validation off.
2. Optionally enable `AGENPAZ_BROWSER_PROMOTION_HINTS_ENABLED=1` on web only after the compatible signed private browser image is serving. This also requires preview to be enabled.
3. Optionally enable `AGENPAZ_PROMOTION_CODE_KEEP_ENABLED=1` on web. It requires preview. Kept codes expire only when the external-referral-refresh job runs, so do not enable it while that job is paused. See the [storage runbook](runbooks/deal_code_capture_write.md).
4. Keep `AGENPAZ_PROMOTION_CHECKOUT_ENABLED` off on web and worker until the provider can guarantee that submission honors the reviewed amount and terms or refuses a change. A last read alone cannot close the interval before submission. Coordinate both components with no in-flight purchases, test changes and expiry before journal entry, and verify the buyer sees a fresh review.
5. Optionally enable `AGENPAZ_PROMOTION_CART_CHECK_ENABLED=1` on web, with preview, once both sides are released. It opens an anonymous cart at the store for each exact preview.
6. Apply migration 344, then optionally enable `AGENPAZ_PROMOTION_CART_DISCOUNT_ENABLED=1` on the worker. Without the column, a cart whose subtotal the store lowered is not used and nothing is sent, as with the setting off. Turning it off stops new discounted purchases; one already paid is still judged with the discount it kept.

For rollback, freeze new affected checkouts, inspect in-flight rows and reconcile any submission already journaled. Restore the paired checkout setting together, then turn off browser hints and preview. Never replay a payment to test recovery.

## Evidence limits on agent previews

Use complete, visible, product-relevant language or a supported typed shipping declaration. Ignore navigation, hidden or expired banners, competing product links, incomplete restrictions, existing markdown labels and bare price differences. Quantity tables can establish a paid quantity break. Never treat the tier's listed unit price as a saving. Suppress an offer when the v1 fields cannot express its conditions safely.

A native lookup can issue at most one diagnostic page GET for hints. A cached diagnostic response does not trigger a second validation request. A failed diagnostic has no effect on a successful product lookup. Required purchase revalidation and the original price, seller and consent checks remain in force. The shared gateway also drops hints from dated products. No new client input, flag, migration or buyer action is needed for these parser changes.
