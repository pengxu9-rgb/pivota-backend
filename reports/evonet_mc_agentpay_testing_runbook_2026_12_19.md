# Mastercard Agent Pay testing • 19 December 2026

The operator runs this procedure manually on testing. Results are recorded by shape only.

### Results so far

**This runner, token-only:** one USD pass, recorded in PR #3237. The page was open from issuance, the first `paid` returned PENDING, polling stayed PENDING for at least 60 seconds, and a later poll returned a valid DTVC token (`source=poll`). One `paid` was sent.

**Evonet's own MCP toolkit, regular Safari:** the operator reported three passes on 21 December, each for USD 5.00 with a fresh testing buyer. No checkout, charge or production service was involved in any run.

| Requested type | When the buyer approved | Response carrying the token | Total `paid` sent |
|---|---|---|---|
| Omitted (DSRP) | Before the first `paid` | `payment.await#poll`, with a cryptogram and an empty CVV | Not recorded |
| `DTVC` | Before the first `paid` | `payment.mc-action-required#paid`, with a three-digit CVV and an empty cryptogram | 1 |
| `DTVC` | After PENDING had lasted at least 60 seconds | `payment.await#poll`, with a three-digit CVV and an empty cryptogram | 1 |

In the toolkit's delayed run, the operator first opened the page after the 60-second check.

**Still unmeasured:** status-only ACTIVE followed by another `paid`, a poll repeated after a lost response, checkout setup and cancellation with a Mastercard token, and every currency other than USD.

**Release gate — setup-and-cancel must pass with this runner.** Token-only has passed once, by the poll path. Evonet confirmed DTVC for third-party card forms on 19 December. The worker sends its first `paid` after 30 seconds, often while the buyer is still on the page. The poll can return the credential directly. Whether one more `paid` after status-only ACTIVE returns it remains **UNMEASURED**. A direct token result cannot establish that.

## 1. Check isolation and select a card

Run only on an approved local Mac. **All flags apply only to the runner process. Leave deployed staging services, workers, production and the partner sandbox unchanged.** The runner generates a new testing buyer ID and fresh signed conversations per invocation. It never registers a purchase with the scheduler.

Use the pinned testing API origin `https://agent-testing.agenzo.com`. Disable recording, autofill, screenshots, request logging and body capture. Ensure no worker, automatic callback or retry can act on these conversations. The standard worker can confirm immediately. This tool blocks confirmation, pay and charge-token. The runner sends one `paid` to check approval. Only a status-only ACTIVE poll allows a second `paid`.

On Mastercard's developer page, open **Secure Card on File test cases**. In **Tokenization Eligible Test Cards For Token Authentication Framework**, select only rows marked **Successful 3DS Challenge · Eligible for Mastercard Passkeys**. Evonet tested US cards ending **4586**, **4587** and **4595**, and the Australian card ending **0148**. Use a US card for USD. Reserve the Australian card for AUD.

Only the operator enters the test card number, any future expiry, any three-digit CVV and the test 3DS code supplied privately by Evonet. Enter them only on the provider's hosted page. Never copy these inputs into code, files, logs, action payloads or the results record.

**PASS** when the testing origin, isolation controls and eligible card are verified. **STOP** if any prerequisite is missing.

### Offline checks before either run

1. Run the offline tests in `tests/test_a2a_mc_agentpay_usd_rehearsal.py`. They use fake HTTP responses, a simulated browser and a controlled clock.
2. Both modes work on battery or external power. Keep the lid open and make sure the battery will last through the run. The runner starts `caffeinate -i` to prevent idle sleep and stops if it cannot start. If the Mac sleeps, stop the rehearsal because the approval clock may be inaccurate.
3. Open a **regular** Safari window with an **about:blank** tab in front. Do not use Private Browsing. Evonet advises against it for Mastercard authentication, and earlier attempts in it failed. Test cards also changed between those attempts, so the cause is not confirmed. Turn off autofill and screen recording. From an unrecorded terminal at the repository root, check the browser handoff. The first attempt may request macOS Automation permission. The check reads only the blank-tab condition. It does not navigate, request an API key or call the provider. It cannot tell a regular window from a private one, so verify that yourself.

```sh
python3.11 -m scripts.ops.a2a_mc_agentpay_usd_rehearsal --check-browser
```

### Run the isolated USD tool

The commands below scope non-secret settings to one local process. Never run them on a deployed service or override a production profile. Enter the **testing API key at the hidden prompt only**. Never export it, put it in a command or save it in a script. No key file or existing buyer ID is needed. Do not pipe or save the session.

**Token-only** measures delayed approval and discards the credential in memory. Checkout is blocked even if its switch is on.

```sh
env PIVOTA_ENV=staging A2A_RAIL_BASE_URL=https://agent-testing.agenzo.com \
  A2A_RAIL_ENABLED=1 A2A_RAIL_MC_AGENTPAY_ENABLED=1 A2A_RAIL_TOKEN_STEP_ENABLED=1 \
  A2A_RAIL_CHECKOUT_STEP_ENABLED=0 python3.11 -m scripts.ops.a2a_mc_agentpay_usd_rehearsal token-only
```

**Setup-and-cancel** requires a previous token-only PASS. It repeats enrollment and approval with a fresh buyer. Verify the approved test store and cart amount independently. At the prompts supply the exact store hostname, HTTPS cart or checkout URL and complete test shipping, including state and ZIP code. The tool compares the URL host to your entry.

```sh
env PIVOTA_ENV=staging A2A_RAIL_BASE_URL=https://agent-testing.agenzo.com \
  A2A_RAIL_ENABLED=1 A2A_RAIL_MC_AGENTPAY_ENABLED=1 A2A_RAIL_TOKEN_STEP_ENABLED=1 \
  A2A_RAIL_CHECKOUT_STEP_ENABLED=1 python3.11 -m scripts.ops.a2a_mc_agentpay_usd_rehearsal setup-and-cancel
```

For either mode, enter the approved USD ceiling in integer cents. Follow the hidden prompts. After enrollment prepare another blank tab in regular Safari before acknowledging BOUND. **The approval page opens immediately. Leave Pay or Continue untouched until the terminal prompts you.** Check the exact amount, then click Pay or Continue when prompted and immediately acknowledge CONTINUED. After the run, close the hosted pages and delete their entries from Safari history. Regular Safari saves those addresses, and iCloud may sync them.

Exit 0 with the expected PASS lines means the selected measurement passed. Exit 1 means STOP and 2 means invalid usage. Investigate any interruption or uncertain write before another run. Never replay a conversation. A token-only PASS cannot clear step 4. Neither mode implements the non-USD runs.

## 2. Enroll the card

Use the testing interface directly for enrollment. B7 waits for Evonet to route Mastercard to Agent Pay on the unified add-card page and to identify the card kind on each method row. No new database column is needed.

1. Send `payment.method-add#submit` with exactly `{"brand":"mastercard_agentpay"}`. Omit email and card data.
2. Require `payment.method-add-required-card` with `linkUrl` and `paymentMethodId`. Verify the hosted testing page before opening it in the buyer browser. The operator completes enrollment and authentication there.
3. In the same conversation send `payment.method-add-required-card#bound` with `{}`. Poll `payment.method-add-await-card#poll` with `{}` about every five seconds while PENDING, within the page deadline.
4. Read `payment.method-view#submit` with `{"list_statuses":"ACTIVE"}`. Match the method ID in memory against `payment.method-list.methods[]`. An empty `supported_credentials` array is allowed.

For this list and the optional token-setup picker, `Discarded payment.method-list upstream_card_info` means the client removed only the documented receipts on ACTIVE rows. Each receipt must be an object or null. The runner never receives its contents. A separate stripped field or card-code echo still stops the run. Record only the fixed stage and reason on STOP. For example, `STOP method_view credential_fields_stripped` means the enrollment list failed that check. Do not replay the conversation or collect the response body.

**PASS** on ACTIVE with exactly one matching Mastercard row. **STOP** on FAILED, EXPIRED, timeout, an unknown response or an identity mismatch.

## 3. Run 1 — USD with delayed approval (required)

Use a fresh order reference and the enrolled US card. Keep the same buyer and payment conversation through the final fetch. Track elapsed time from token creation locally.

1. Send `payment.token-setup#submit` with the approved USD ceiling in cents as `amount_cents`, the fresh `external_transaction_id`, the selected `payment_method_id` and `dynamic_data_type` set to `DTVC`. USD is the default. If a picker appears, require exactly one ACTIVE match by enrolled ID and Mastercard brand, then send `payment.method-list#select-method` for the same ACTIVE row with its `id`, `payment_brand` and `dynamic_data_type` set to `DTVC`.
2. Require `payment.mc-action-required` with `paymentTokenId` and `authenticationUrl`. **PASS** the URL check only for HTTPS with the exact hostname `agent-testing.agenzo.com`. **STOP** before opening any other host, including subdomains or lookalikes. Verify the page shows USD and the approved amount as soon as the runner opens it. Keep the page open during the first paid.
3. Leave the page unfinished. At 30 seconds after the approval page is issued, send the first `payment.mc-action-required#paid` with `{}` once. Require `payment.await` with PENDING. While PENDING, poll `payment.await#poll` with `{}` about every five seconds in the manual interface (the worker schedules polls 15 seconds apart). If the first response is already `payment.token-result`, mark this attempt **STOP**. Discard the credential in memory and repeat with a fresh order to exercise the required path. Never replay a completed order.
4. Wait for the terminal prompt. The runner requires a first paid at 30 to under 60 seconds and PENDING through **at least 60 seconds** after page issuance. An early ACTIVE or token result stops the run. Click **Pay** or **Continue** well before approximately 570 seconds from creation. Complete the Mastercard step within the next 300 seconds. Both deadlines fall inside the 900-second link lifetime stated by Evonet. There is no `expiresIn` field yet. The worker uses `APPROVAL_PAGE_SECONDS` by default.
5. After acknowledging the click, continue polling in the same conversation. Require one of the following responses.

   - `payment.await` with exactly `{"status":"PENDING"}` keeps polling.
   - A direct `payment.token-result` ends polling immediately. Validate it in the same call (`source=poll`). Never send another `paid`, even if validation fails.
   - `payment.await` with exactly `{"status":"ACTIVE"}` ends polling and allows **exactly one** additional `payment.mc-action-required#paid` with `{}`. Validate that answer (`source=post_active_paid`). Never send a third `paid`.

   **STOP** on any other shape, including extra fields or a credential embedded inside `payment.await`.

6. In memory, require `payment.token-result` with ACTIVE status, the original token ID and a Mastercard `networkToken`. Check all of the following before releasing the credential to step 4 inside the same runner.

   - At least one of `paymentBrand` and `networkToken.brand` identifies Mastercard. Both must agree if present.
   - `networkToken.value` is a string of 13–19 ASCII digits. `expiryDate` is a four-digit MMYY string with month 01–12.
   - `dynamicDataType` is exactly `DTVC`, `cvv` is a string of exactly three ASCII digits, and `cryptogram` is empty.

**PASS** the measured path only if the first paid returned PENDING, the delay and prompt checks passed and the selected path returned a complete matching credential. **STOP** on refusal, FAILED, deadline expiry, mismatch, another await after the second paid or an unreadable credential. Do not submit checkout setup on a failed check.

**Keep Mastercard off in production.** A direct poll PASS leaves the status-only ACTIVE fetch unmeasured. Record each path separately. The isolated runner does not change the worker or clear the checkout and cancellation requirements.

## 4. Check the USD form and cancel

In the same runner, start a fresh checkout conversation. Send `checkout.setup#submit` once with the test cart's `checkout_url`, test shipping, a fresh checkout idempotency key and the card. Map `number` from the token value, `expiry` from MMYY to MM/YY, `cvv` from the validated DTVC, `name` from test shipping and `brand` to lowercase `mastercard`. Require `checkout.confirm` for that cart. Never send confirm, pay or charge-token.

When the client identifies one clean matching checkout with the expected token last four and a cancel action, send `checkout.confirm#cancel` with `{}` once in that conversation. This cleanup precedes the runner’s merchant, shipping and brand checks so a failed echo check still cancels. If the client cannot identify the checkout safely, STOP without guessing or retrying.

**PASS** requires matching setup details, the counts `setup=1 cancel=1 confirm=0` and a completed text-only cancel reply in the same conversation. The counts describe the runner’s actions. They do not independently verify the provider’s internal state. Do not retain the text. The worker still treats text-only cancellation as `checkout_cancel_unresolved`. Never override a worker hold.

**STOP** on a wrong cart, echo mismatch, scrubbed credential, unexpected task, error, timeout or ambiguous cancel. Do not retry. Escalate by test run reference only.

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

On `response_not_ok`, record the preceding `Response` line alongside the STOP stage. It reports the HTTP status, task state, rail classification (`kind`), up to four recognized component labels and flags for text, credential removal and card-code removal. `none` means unavailable, `other` masks unfamiliar labels and `more` indicates additional components. HTTP 200 can still accompany a failed task or an error card.

`payment.token-result(cleared)` means the client rejected an early or invalid token result and cleared all cards. It does not establish credential validity. An `outcome_unknown` may indicate a write reached the provider. Never replay it. Keep capture and request logging off.

Record the exit code and shape-only PASS or STOP lines. Include the setup, cancel and confirm counts for setup-and-cancel. Keep one entry per run with the currency label, PASS or STOP at each step, component sequence, field names and types, ID presence and match booleans, exact-host check, expiry field presence, timing checks, displayed currency and scale checks, and credential shape checks. Record the validated source and whether a post-ACTIVE fetch was attempted. Record skipped steps as unobserved. Never retain actual IDs, URLs, host values, amounts, payloads, buyer details, card data, authentication codes or tokens.
