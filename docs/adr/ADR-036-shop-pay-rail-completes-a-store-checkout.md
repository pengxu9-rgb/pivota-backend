# ADR-036: Pivota completes a store's UCP checkout with the buyer's own Shop Pay, from one backend function

**Status:** Accepted in part, 2026-12-11. The owner approved D1 (the rail and the one sender) and D2 (the second agent profile), US only at first. Nothing here is switched on. Every flag below is off by default. The first real order is a separate go, after Shopify grants the two permissions (see "What Shopify must grant").

**Decision owner:** Founder. **Runtime owners:** the backend's agent-purchase code owner (rail, ledger, worker, sender) and the AgenPaz gateway's code owner (the buyer page, the second profile, `start_purchase`).

## Related

- **ADR-016 (proposed):** Pivota is non-custodial. This rail keeps that: Shop Pay charges the buyer and the store is merchant of record. Pivota names the buyer's saved instrument by id, holds no card data and no funds.
- **ADR-029 (proposed):** one payment router. This adds a third rail to it.
- **ADR-030 (proposed):** Pivota as a protocol platform. This rail uses the store's own UCP door and Shop's wallet. It integrates no store and holds no merchant key.
- Design: the AgenPaz Shop Pay and Link design, rev 2 (2026-12-11, sections 3 and 5; an internal note, not in this repository). This ADR records what was decided from it.

## Context

Shop Pay is a large share of US checkouts on Shopify stores. Today Pivota hands the shopper to the store's own checkout for payment, or to one of two rails (Reap, the A2A token rail) that place the order for us. Pivota never completes a store's UCP checkout itself. Two blocks enforce that:

- The backend UCP client's `_ALLOWED_TOOLS` (`services/merchant_ucp_checkout.py`) excludes `complete_checkout`: "Widening this list is the decision, not a diff."
- The gateway UCP client throws on `complete_checkout` (`refuseCompleteCheckout()`, `src/services/ucpBuyerAgentClient.js`).

Shopify's agent pages describe a path where an agent completes a checkout with the buyer's saved Shop Pay instrument. The buyer signs in to Shop. The agent exchanges that login for a buyer-linked token for one store, creates the checkout with it, and calls `complete_checkout` naming the instrument by `id`, with no credential.

## Decision

### D1. A third rail, `shop_pay`, executor `ucp_complete`

`router.RAILS` gains `shop_pay`; `RAIL_EXECUTOR["shop_pay"] = "ucp_complete"` (a new executor: Pivota completes the store's checkout, rather than a rail's agent placing the order); purchase ids `sp_`. The rail keeps its own ledger (`shop_pay_purchases`) with its own state machine:

| Rail state | Unified state | Buyer action |
|---|---|---|
| `opened` | `routing` | — |
| `awaiting_shop_login` | `needs_payment_method` | `wallet_sign_in` (our page, no URL to agents) |
| `building_checkout` | `locking` | — |
| `awaiting_pay` | `awaiting_buyer_authorization` | `pay_confirm` (our page, no URL to agents) |
| `completing` | `placing` | `authenticate` only when the store hands back a hosted step |
| `completed`, `failed`, `refused`, `expired` | same | — |

`refused` and `expired` are written only before `completing`. From `completing` on, a row is `failed` only on an answer that itself says nothing was charged; everything else is HELD and read.

The router takes `shop_pay` on an EXPLICIT choice only. The no-choice rule (A2A when it passes, else Reap) is unchanged, so no purchase moves to this rail unless an agent asks for it. Filters, each a named refusal: `shop_pay_rail_disabled`, `agent_not_in_pilot`, `shop_pay_worker_unavailable`, `item_source_unsupported` (a Shopify store with a UCP door), `market_unsupported` (`SHOP_PAY_RAIL_MARKETS`, default `US`), `currency_market_mismatch`, `offer_code_unsupported`, and an optional pilot fence on merchants.

### D2. The block lifts in ONE backend function, nowhere else

- `services/payment_orchestration/shop_pay_complete.py` holds the only code path that sends `complete_checkout`. `merchant_ucp_checkout._ALLOWED_TOOLS` gains nothing. The send path is reachable only from that function, as `RELAY_ONLY_ACTIONS` is for the A2A relay.
- It refuses unless every one of these holds: the rail flag and the sender flag are on and the kill switch is off; the purchase is an `sp_` row in `completing` with its dispatch journal stamp (`complete_started_at`, a column on the row) written; the market and the agent are on the pilot lists; a fresh `get_checkout` still matches the buyer's recorded Pay tap (total, currency, address, instrument, checkout fingerprint); the instrument is one Shop Pay instrument from the latest checkout response, by `id`, with no `credential` member. The function has no parameter through which a card or token could be passed.
- The gateway does NOT change: `ucpBuyerAgentClient.js` keeps its throw, and `ucpCompletionGate.js` stays unconnected.

### D3. Money safety

- One checkout per purchase: `store_checkout_id` is written once (compare-and-set) and never replaced (a trigger; it is cleared only from an ended row no complete was sent for, or by the staging scrub, and an ended row takes none), and no two purchases hold the same store checkout (a partial UNIQUE on `merchant_domain, store_checkout_id`); `create_checkout` carries `pvt-<sp id>-create`; a create timeout is `outcome_unknown`, never resent.
- One complete per purchase: the journal stamp (`complete_started_at`) and the key `pvt-<sp id>-complete` are written BEFORE the send and never regenerated. The schema holds it too: the stamp is never changed, `completing` needs the stamp and the buyer's whole Pay tap and ends only as `completed` or `failed`, and an ended row (exactly the rows with `terminal_at`) never changes state. A timeout or unreadable answer is the HELD code `complete_outcome_unknown`, then reads only (`get_checkout` with backoff). No automatic resend.
- No "you weren't charged" unless the store's answer proves it.

### D4. Tokens and buyer data

- Login: Shop OAuth (authorization code with PKCE) at `accounts.shop.app`, started from our page per purchase; `state` is a single-use HMAC bound to the purchase and the link token, 10 minutes. The client secret never leaves the backend.
- The buyer-linked token (60 minutes, not refreshed) is encrypted on the rail row, never leaves the backend (its only users are the worker, the sender and the buyer page's review read, which shows the wallet address without storing it), and is erased at the terminal state or at 60 minutes, whichever is first. The Shop access token and the exchange grant are used once in memory and dropped. No refresh token is asked for or kept. No token appears in a log, a webhook, the public read or the page.
- The address is read through for display and never stored, and the rail keeps no email or phone. That is within the owner's 2026-12-10 rule (buyer contact per purchase only, no saved contacts).
- Nothing outlives the purchase: no Pivota account for the buyer.

### D5. A second agent profile (owner decision D2)

The existing agent profile stays byte-identical (`payment_handlers: {}`, `completes_payment: false`). The rail uses a SECOND profile URL, served only while the rail flag is on, which says truthfully that Pivota completes checkout with Shop Pay only, after the buyer signs in to Shop and confirms the total: `completes_payment: true`, `is_payment_processor: false`, capability `dev.ucp.common.identity_linking`, and `payment_handlers` listing `dev.shopify.shop_pay` in the platform shape, if Shopify confirms it must be declared (question Q3).

### D6. US only first

`SHOP_PAY_RAIL_MARKETS` defaults to `US`. Another market is a later go.

## What Shopify must grant (not self-serve)

The checkout-completion permission on our client, and the wallet scopes that list the buyer's saved instruments. Neither has a public application. The questions (Q1-Q6) were sent by the owner on 2026-12-11; they are kept outside this repository. If Shopify does not grant both, this rail cannot run, and nothing here is a substitute.

## Phases

| Phase | What | Blocked on | Money moved |
|---|---|---|---|
| S0 | Q1-Q6 to Shopify | Owner sends | None |
| S1 | Build dark, in PRs: (1) this ADR; (2) migration, ledger, rail map, router filters; (3) the Shop token chain and the login routes; (4) the worker and the sender, sender flag off; (5) gateway: the AgenPaz screens and routes, the second profile, `start_purchase` accepting `shop_pay` | Nothing | None |
| S2 | Staging: a login on a development store to a buyer-linked token, one checkout, the review screen; STOP before Pay | S0 answers, a test Shop account | None |
| S3 | Staging `complete_checkout` in test mode: paid; total changed before Pay; timeout → held → read; empty wallet; a challenge | Q5 | Test only |
| S4 | First prod order: US, one pilot agent, one item, the owner watching. Flips in order, each its own go: ledger → create → gateway → worker → sender | Owner's gos | One real order |

## Still open (not decided by this ADR)

D4-D7 and D11-D12 of the design: challenge handling in v1 (the store's own checkout), reads-only after a timed-out complete (recommended), an empty wallet refused back to the chat (recommended), one `__Host-` cookie binding the login to the browser, per-purchase Shop grants under "no accounts for agent users", and the page chooser later. S1 builds the recommended answer for each behind its flag; changing one is a small diff.

## Consequences

- Pivota becomes a party that completes payment on this rail. Our second profile says so, and stores, Shopify and partners may classify us differently for it.
- Disputes on a Pivota-sent complete: the store is merchant of record and Shop Pay charges the buyer, but who is answerable for an unauthorised completion is not stated on any page read. The Pay-tap record (time, total, currency, instrument label, checkout fingerprint, terms version) is our evidence.
- The 60-minute token covers login, review and any hold reads. A slow buyer expires; a held row may outlive the token, and then the UCP order webhook and an operator close are the remaining paths.
