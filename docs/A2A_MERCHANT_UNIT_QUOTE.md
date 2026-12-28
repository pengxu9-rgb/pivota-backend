# Merchant unit price at A2A creation

`A2A_DOOR_LIVE_QUOTE_ENABLED` is a backend switch, off by default. It allows a verified Shopify UCP price to replace a different indexed price for one A2A purchase. It relies on the existing gateway `START_PURCHASE_DOOR_READ_ENABLED` and backend `A2A_DOOR_LIVE_PROOF_ENABLED` channel. Keep the purchase audience separate from eligibility and restrict the purchase service account list to the gateway. There is no client quote field or reusable bearer quote.

1. The gateway reads the selected variant directly at creation and sends its observation over the authenticated purchase channel. The backend checks the gateway identity, merchant host, market, product handle, variant, availability and currency. A missing or unauthenticated observation has no price authority. The original stored-proof path still applies in its absence.
2. The mirror must have a usable, unambiguous seller offer on the selected variant. A placeholder still requires exact price agreement. Link checks compare stored offers against the original catalog amount before any substitution.
3. A differing price must be at most 60 seconds old with up to five seconds of future clock skew at the money check. Expired quotes return `row_price_stale`. The original five-minute identity proof window remains unchanged for equal prices.
4. The unit amount and currency must exactly equal the buyer's `expected_unit_price_minor` and `expected_currency`. A change in either direction returns `price_changed`. Show a fresh offer and obtain buyer confirmation before making a new request. Never copy the observed amount into the buyer's fields automatically.
5. The rail cap applies to the accepted unit amount times quantity. The purchase ledger and offer trace use this amount. Click context records the indexed amount, observed amount and observation time when they differ. Catalog data stays unchanged. A retry replays the original purchase. Changing buyer money requires a new idempotency key.

This covers the item unit amount. Merchant eligibility, consent, shipping, tax, final total checks and payment approval remain independent. Reap, WooCommerce and connected-store live link selection retain their existing rules.

## Rollout and rollback

Run the shared SQLite and PostgreSQL cases in `tests/test_a2a_door_live_proof*.py`. Validate the two price directions, mismatched expected money, clock limits, identity failure, quantity limits and replay in an isolated environment. This switch enables no purchase rail by itself. To restore the stored-price equality rule, unset the quote switch or set it to 0. Existing purchases keep their original amounts.

## Only the store's price sells

`A2A_LIVE_PRICE_REQUIRED` is a backend switch, off by default. It does nothing unless both door switches above are on.
On, an A2A purchase of a catalog item opens only at a price the store gave during this request. The stored price finds the
product and never sells it.

| Case | Answer |
|---|---|
| The store said nothing about the option, or the read did not come from the gateway | 409 `row_variant_unverified`, `verification_reason: store_timeout` (try again) |
| The buyer named no option | 409 `row_variant_ambiguous` |
| A WooCommerce store, a product link to an indexed item, or an imported listing: no live read covers it here | 409 `row_variant_unverified`, `verification_reason: checkout_unverified` |

Purchases that take the live path already (`AGENPAZ_KNOWN_ITEM_LIVE_ENTRY`) never reach this rule.

## Sole-variant placeholder live quotes (default off)

`A2A_DOOR_LIVE_QUOTE_SOLE_PLACEHOLDER_ENABLED` is a backend switch, off by default. It does nothing unless both
`A2A_DOOR_LIVE_PROOF_ENABLED` and `A2A_DOOR_LIVE_QUOTE_ENABLED` are on. On, when our stored offer sits on the
product-level `::canonical` placeholder SKU and the stored storefront proof is a fresh sole-variant proof
(`CART_PROOF_SCOPE_SOLE` with `live_variant_count == 1`), a verified gateway `door_read` whose currency matches and
whose read time is inside the 60-second quote window may supply `door_quote` instead of refusing `row_price_stale`.
Multi-variant placeholder offers (`CART_PROOF_SCOPE_NAMED`) remain strictly refused (`row_unpriced`), and stale
stored proofs never authorize a differing placeholder price.

## Shop Pay and Reap gateway `door_read` pass-through (default off)

`PURCHASE_DOOR_LIVE_QUOTE_RAILS_ENABLED` is a backend switch, off by default. It does nothing unless both
`A2A_DOOR_LIVE_PROOF_ENABLED` and `A2A_DOOR_LIVE_QUOTE_ENABLED` are on. On, a verified gateway `door_read` naming
the exact Shopify `variant_id` on a `cart_link` purchase is passed into `_load_cart_link_item` for:

- Shop Pay purchase opening (`POST /agent/v2/commerce/purchases` routed to `shop_pay`),
- Reap purchase opening (direct `POST /agent/v2/commerce/reap/purchases` and unified-door handoff), and
- Reap contact-paused resume verification (`POST /agent/v2/commerce/reap/purchases/{purchase_id}/resume`).

On create, the validated live quote supplies the unit price checked against `expected_unit_price_minor`, pilot scope /
rail caps, click context (`price_source: "door_live"`, `catalog_unit_minor`, `quoted_unit_minor`, `quoted_at`), and
the purchase row's `our_price_minor` without writing back to `catalog_offers`. On resume, the live quote is compared
against the purchase's immutable bound `our_price_minor` and currency without modifying either. `door_read` is never
part of the idempotency fingerprint. An absent or unauthenticated read is ignored, and `A2A_LIVE_PRICE_REQUIRED`
remains scoped to the A2A rail.
