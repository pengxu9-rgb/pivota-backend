# Mastercard Agent Pay testing • 19 December 2026

Peng runs this procedure manually on testing. No results are recorded here.

**Release gate — Run 1 must pass.** Evonet confirmed DTVC for third-party card forms on 19 December. The worker sends its first `paid` after 30 seconds, often while the buyer is still on the page. Whether one more `paid` after status-only ACTIVE returns the credential remains **UNMEASURED**. An immediate token result cannot establish that.

## 1. Check isolation and select a card

Use an isolated staging test buyer, the approved test store and the provider's structured testing interface. Verify the staging rail points to `https://agent-testing.agenzo.com` with `A2A_RAIL_MC_AGENTPAY_ENABLED`, token and checkout steps already on. Verify that request logging, body capture, screenshots and browser recording are off.

Use a single manual runner that can check credential shapes in memory and hold checkout setup until step 3 passes. Verify these controls offline before starting. No worker, automatic callback or retry may act on these conversations. The standard relay can submit setup as soon as a token arrives, and the worker can immediately confirm. Block checkout confirmation, pay and charge-token. The two scheduled `paid` calls in Run 1 check approval and do not submit an order.

On Mastercard's developer page, open **Secure Card on File test cases**. In **Tokenization Eligible Test Cards For Token Authentication Framework**, select only rows marked **Successful 3DS Challenge · Eligible for Mastercard Passkeys**. Evonet tested US cards ending **4586**, **4587** and **4595**, and the Australian card ending **0148**. Use a US card for USD. Reserve the Australian card for AUD.

Only Peng enters the test card number, any future expiry, any three-digit CVV and the test 3DS code supplied privately by Evonet. Enter them only on the provider's hosted page. Never copy these inputs into code, files, logs, action payloads or the results record.

**PASS** when the testing origin, approved store, capture controls, manual stop and eligible test card are verified. **STOP** on any uncertainty or missing prerequisite. Do not change environment settings.

## 2. Enroll the card

Use the testing interface directly for enrollment. B7 waits for Evonet to route Mastercard to Agent Pay on the unified add-card page and to identify the card kind on each method row. No new database column is needed.

1. Send `payment.method-add#submit` with exactly `{"brand":"mastercard_agentpay"}`. Omit email and card data.
2. Require `payment.method-add-required-card` with `linkUrl` and `paymentMethodId`. Verify the hosted testing page before opening it in the buyer browser. Peng completes enrollment and authentication there.
3. In the same conversation send `payment.method-add-required-card#bound` with `{}`. Poll `payment.method-add-await-card#poll` with `{}` about every five seconds while PENDING, within the page deadline.
4. Read `payment.method-view#submit` with `{"list_statuses":"ACTIVE"}`. Match the method ID in memory against `payment.method-list.methods[]`. An empty `supported_credentials` array is allowed.

**PASS** on ACTIVE with exactly one matching Mastercard row. **STOP** on FAILED, EXPIRED, timeout, an unknown response or an identity mismatch.

## 3. Run 1 — USD with delayed approval (required)

Use a fresh order reference and the enrolled US card. Keep the same buyer and payment conversation through the final fetch. Track elapsed time from token creation locally.

1. Send `payment.token-setup#submit` with the approved USD ceiling in cents as `amount_cents`, the fresh `external_transaction_id`, the selected `payment_method_id` and `dynamic_data_type` set to `DTVC`. USD is the default. If a picker appears, require exactly one ACTIVE match by enrolled ID and Mastercard brand, then send `payment.method-list#select-method` for the same ACTIVE row with its `id`, `payment_brand` and `dynamic_data_type` set to `DTVC`.
2. Require `payment.mc-action-required` with `paymentTokenId` and `authenticationUrl`. **PASS** the URL check only for HTTPS with the exact hostname `agent-testing.agenzo.com`. **STOP** before opening any other host, including subdomains or lookalikes. Verify the page shows USD and the approved amount.
3. Leave the page unfinished. At 30 seconds after the approval page is issued, send the first `payment.mc-action-required#paid` with `{}` once. Require `payment.await` with PENDING. While PENDING, poll `payment.await#poll` with `{}` about every five seconds in the manual interface (the worker schedules polls 15 seconds apart). If the first response is already `payment.token-result`, mark this attempt **STOP**. Discard the credential in memory and repeat with a fresh order to exercise the required path. Never replay a completed order.
4. Wait **at least 60 seconds** from token creation and observe the first await before completing approval. Click **Continue** well before approximately 570 seconds from creation. Complete the Mastercard step within the next 300 seconds. Both deadlines fall inside the 900-second link lifetime stated by Evonet. There is no `expiresIn` field yet. The worker uses `APPROVAL_PAGE_SECONDS` by default.
5. **STOP** on an unexpected shape, including a credential on any await response. When `payment.await` reports only `data.status` = ACTIVE, stop polling. Send **exactly one additional** `payment.mc-action-required#paid` with `{}` in the same conversation. Never send a third `paid`.
6. In memory, require `payment.token-result` with ACTIVE status, the original token ID and a Mastercard `networkToken`. Check all of the following before releasing the credential to step 4 inside the same runner.

   - At least one of `paymentBrand` and `networkToken.brand` identifies Mastercard. Both must agree if present.
   - `networkToken.value` is a string of 13–19 ASCII digits. `expiryDate` is a four-digit MMYY string with month 01–12.
   - `dynamicDataType` is exactly `DTVC`, `cvv` is a string of exactly three ASCII digits, and `cryptogram` is empty.

**PASS** only if the first paid returned await, the poll reached status-only ACTIVE and the additional paid returned that complete credential. **STOP** on refusal, FAILED, deadline expiry, mismatch, another await or an unreadable credential. Do not submit checkout setup on a failed check.

**Keep Mastercard off in production without this PASS.** If the fetch cannot supply the credential, wait for Evonet's planned `networkToken` on await. On 19 December Evonet also mentioned a possible token query the following week. Wait for documentation before implementing either response, then repeat the delayed approval test.

## 4. Check the USD form and cancel

In the same runner, start a fresh checkout conversation. Send `checkout.setup#submit` once with the test cart's `checkout_url`, test shipping, a fresh checkout idempotency key and the card. Map `number` from the token value, `expiry` from MMYY to MM/YY, `cvv` from the validated DTVC, `name` from test shipping and `brand` to lowercase `mastercard`. Require `checkout.confirm` for that cart. Never send confirm, pay or charge-token.

In that checkout conversation send `checkout.confirm#cancel` with `{}` exactly once. Verify in the testing interface that cancellation ended the flow without an order. The documented response is a text explanation with no card. Do not retain the text or infer cancellation from arbitrary prose. The worker treats a text-only response as `checkout_cancel_unresolved`. Never override that hold or retry the action.

**PASS** only on accepted setup and definite cancellation. **STOP** on a scrubbed echo, wrong cart, unexpected task, error, timeout or uncertain cancellation. Escalate by test run reference only.

## 5. Currency runs after USD passes

Proceed only after steps 3 and 4 pass. Evonet states that Mastercard supports the same currencies as Visa. The worker still enforces `MC_TOKEN_CURRENCIES = {"USD"}`. Use the provider's testing interface for these independent page checks. Leave the worker allowlist unchanged.

Use a fresh test order and payment conversation per currency. Follow steps 3.1–3.2 with the selected card and the currency and amount below in place of USD. Supply `currency` on `payment.token-setup#submit` itself. If a picker appears, repeat the same currency on selection. Apply the same exact-host check before opening the page. Compare the displayed currency and amount in memory. Stop each page check before approval. Do not send paid or submit checkout for these page checks.

| Run | Setup | PASS | STOP |
| --- | --- | --- | --- |
| 2 · CAD | Set `currency` to `CAD` and send the amount in Canadian cents. | Page shows CAD and the amount equals `amount_cents / 100` Canadian dollars. | Other currency, missing amount or wrong scale. |
| 3 · JPY | Set `currency` to `JPY` and send whole yen × 100 as `amount_cents`. | Page shows JPY and the original whole-yen amount. | Other currency, fractional yen or wrong scale. |
| 4 · AUD | Enroll the Australian card ending 0148 using step 2. Select its matching ID, set `currency` to `AUD` and send Australian cents. | Page shows AUD and the amount equals `amount_cents / 100` Australian dollars. | Wrong card, other currency, missing amount or wrong scale. |

Record **PASS** or **STOP** separately for each currency, including USD. A refusal, missing page or host mismatch always means STOP. Widen the allowlist only after the currency runs pass and the change is reviewed separately.

## Record shapes only

Keep one entry per run with the currency label, PASS or STOP at each step, component sequence, field names and types, ID presence and match booleans, exact-host check, expiry field presence, timing checks, displayed currency and scale checks, and credential shape checks. Include whether the single post-ACTIVE fetch returned a network token. Record skipped steps as unobserved. Never retain actual IDs, URLs, host values, amounts, payloads, buyer details, card data, authentication codes or tokens.
