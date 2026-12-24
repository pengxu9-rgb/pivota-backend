# Card setup and uncertain replies

This applies to `payment.token-setup#submit` and `payment.method-list#select-method`. Either action can issue a token. Neither submits an order to the store. A token response alone cannot authorize checkout.

| Provider evidence | Worker action | Operator action |
| --- | --- | --- |
| HTTP 200 with prose only (`unexpected_text`), unparseable answer, timeout, conflicting cards, malformed error or ambiguous HTTP response | Keep the write pending. The next worker reconciles locally and ends the purchase with `token_request_unresolved` or the existing exhaustion code. | Leave the purchase closed. Check with the provider before requesting another attempt. |
| A single method list with exactly one active match for the same ID and brand, alone or with one text that names no token | Select that method in the same conversation after the usual consent and eligibility checks. | Stop if the enrolled card cannot be identified uniquely. |
| One valid approval page | Wait for the buyer's own approval. | Follow the existing approval schedule. |
| A synchronously issued token without a buyer approval step | Refuse the purchase and keep the token reference when safe for the existing orphan process. | Check token expiry and provider remediation. Never use the token to complete an order. |
| Explicit failed mint, clean nonrecoverable error or definite request refusal | End setup. Generic errors cannot reopen card selection. | Check the provider contract for this exact action and failure. Never infer card eligibility from a status or message. |
| Any money-result card | Park for human reconciliation. | Check payment and order state before any further action. |

## What a token request must say

**The currency, USD included, for every card.** Measured on the provider's test service on 2026-12-24, with production's request shape. A Visa's request (with an `order_description`): without `currency` the answer was a text that asks for it, and no approval page. The same request with `"currency": "USD"` got the approval page. Every Visa request without the field since 2026-12-18 had been answered with text only. A Mastercard's (Agent Pay) request without it still got its approval page on 2026-12-22, and the same text on 2026-12-24. The provider's documentation (v35) lists no `currency` for `payment.token-setup#submit`, so check this again by measuring, not by reading.

**What the money is for.** Since its documentation v35 (2026-12-22) the provider requires `order_description` on `payment.token-setup#submit` for a Visa card: 1 to 255 characters saying what the money is spent on. It is sent to Visa and shown to the cardholder on the approval page. Without it the provider asks for it in a text and creates no token. Other cards ignore it.

The worker builds it from the purchase's own row ([order_description.py](../services/payment_orchestration/order_description.py)): quantity, item, option and store, such as `1 x Rose Balm, 30 ml, from store.example`. Long parts are cut. It never holds buyer data, a price, a link or an id. We have not measured since when production enforces the rule, or whether the currency alone would do.

The description is sent for every card that is not labeled Mastercard or UnionPay, because a card without a known label may be a Visa. For a Mastercard the text of 2026-12-24 named only the currency, though the description was missing too. `payment.method-list#select-method` does not carry the description, or a currency for USD: the documentation lists only the card and its brand there, and the currency of the setup survives the selection (measured 2026-12-15).

## Investigating a failed setup

1. Use the worker's `token_request` log event and the existing rail log. Record only the time window, action, response kind, HTTP status, outcome and `text_names`. Never copy response text, tokens, card details, links or buyer data into logs or tickets.
   `text_names` says which known subjects a text named, in our own fixed words: `order_description`, `currency`, `passkey`, `not_supported`, or `none`. We know one of the provider's texts (it asks for the currency), so `none` proves nothing, and a named subject is only a lead for the question to the provider. It never proves that no token was created and never permits a retry.
2. For `next=provider_review_no_retry`, ask the provider to check issuance and expiry through an authorized read-only channel. An empty local orphan count cannot rule out a token whose ID never reached the worker. Do not replay the action, clear the journal by hand or start a replacement purchase while issuance is unresolved.
3. Require a documented action-specific structured denial that guarantees no token was minted and no order was accepted before adding a card refusal mapping. Keep `_CARD_REFUSALS` empty until then. A transport failure obtaining service credentials before sending the request is handled separately.

## Verification limits

The pre-approval refusal records the terminal state and clears the matching pending write in one ledger update. Only a purchase still in `quoting` with a pending setup or method selection and no prior token, checkout task or merchant order can take that path. Expiry cannot clear a token request. The separate VIC authorization flow can close its own marker when the provider explicitly confirms expiry.

The [offline client fixtures](../tests/test_a2a_rail_client.py) use the sandbox response shape measured on 2026-10-11 with fake values. The [worker tests](../tests/test_a2a_rail_worker.py) replay its empty picker with text, synchronous token with text, text-only question and recoverable error. None permits a second mint. The [Mastercard fixture](../tests/test_a2a_mc_agentpay.py) exercises the structured picker and approval page.

Additional synthetic checks cover an exact replay with the same message ID, a status echo with scalar metadata, null enrollment information, a scrubbed MMYY expiry and brand capitalization. Two distinct picker cards, conflicting token evidence, a picker with two texts or with a text that may name a token (the word, a link, a card-length number or a card code) and pending or undocumented task states remain unresolved. Before expanding the rollout, confirm the provider’s current non-empty picker, task state, message sequence and status echo using approved sanitized sandbox evidence. The local fixtures cannot establish those current wire shapes.

An artifact on a token answer is accepted only when every part of it repeats a part already read. Measured on the test service on 2026-12-22: a text and the approval page in history, no status message, and the same page again in one artifact. The saved test-service answers of 2026-11 hold one text beside every card list, and none of those texts names a token; every text beside an approval page or an issued token does. A card list with its text has not been measured as the answer to `payment.token-setup#submit` itself.

Status messages that repeat history must have matching parts. An omitted or null metadata field carries no information. Both copies are still checked for conflicting cards or token evidence. An explicit agent message with missing, null or empty parts cannot confirm a populated history. It remains unresolved and cannot authorize a second token request. The archived evidence does not establish whether the provider currently emits these variants.

The [PostgreSQL ledger tests](../tests/test_a2a_rail_ledger_postgres.py) exercise the refusal update during competing writes. If a token, checkout task or merchant order appears while waiting on the row, the refusal cannot replace it.

The worker and Shop Pay fixtures exercise synthetic responses only. A pre-submit review binds the amount, discounts, shipping service, tax and checkout identity. Changed terms require fresh approval even if the total stays equal or decreases. Once submission starts, recover by reading the store state. Repeating the Pay tap cannot authorize a second submission.

Keep the [promotion checkout gate](agenpaz-promotions.md) off until the provider can honor the reviewed terms at submission or reject a change. The [Mastercard verification runbook](../reports/evonet_mc_agentpay_testing_runbook_2026_12_19.md) requires separate partner evidence. Passing local tests establishes neither live card eligibility nor successful payment.
