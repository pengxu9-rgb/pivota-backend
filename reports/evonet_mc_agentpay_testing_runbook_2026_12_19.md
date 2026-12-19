# Mastercard Agent Pay testing • 19 December 2026

Peng runs this manually. This procedure has not been executed. Use an isolated staging test buyer, a testing Mastercard supplied for that environment, and the approved test store. Use the provider's structured action interface, with the same buyer and conversation throughout each flow. Disable body capture, screenshots, browser recording and request logging. Use a runner that can stop before checkout confirmation. The normal worker can confirm immediately.

## 1. Check isolation

Verify the staging rail points exactly to `https://agent-testing.agenzo.com`, the Mastercard flag `A2A_RAIL_MC_AGENTPAY_ENABLED` and the token and checkout steps are on, and the merchant is the isolated test store. Confirm automatic submission is disconnected. Do not change configuration during this procedure.

**PASS** only if all checks hold. **STOP** on any other host, missing control, or uncertainty about submission.

## 2. Add the test card

Use the testing action interface directly. The backend new-card choice requires separate durable storage and is unavailable in this change.

1. Send `payment.method-add#submit` with exactly `{"brand":"mastercard_agentpay"}`. Supply no email or card data.
2. Require `payment.method-add-required-card` with `linkUrl` and `paymentMethodId`. Open the verified page in the buyer browser. Enter the testing credential there and complete authentication.
3. Send `payment.method-add-required-card#bound` with `{}`. Send `payment.method-add-await-card#poll` with `{}` about every five seconds while PENDING, within the page deadline.
4. Read `payment.method-view#submit` with `{"list_statuses":"ACTIVE"}`. Match the returned method ID in memory. Check the matching row in `payment.method-list.methods[]`. An empty supported_credentials array is allowed.

**PASS** on ACTIVE and exactly one matching Mastercard row. **STOP** on FAILED, EXPIRED, timeout, unknown shape or identity mismatch.

## 3. Mint and approve in USD

1. Use a fresh testing order reference and the approved USD ceiling in cents. Send `payment.token-setup#submit` with amount_cents, external_transaction_id, payment_method_id from step 2 and dynamic_data_type set to DTVC. USD is the default. If the picker returns, select the same ACTIVE ID with `payment.method-list#select-method` using its id, payment_brand and dynamic_data_type set to DTVC.
2. Require `payment.mc-action-required`, paymentTokenId and authenticationUrl. Inspect the HTTPS hostname locally against the approved testing host. Record only the host classification and whether an ExpiresIn field exists. If absent, use the worker's APPROVAL_PAGE_SECONDS deadline. Open in the browser, complete the cardholder step, then send `payment.mc-action-required#paid` with `{}`.
3. For immediate `payment.token-result`, verify ACTIVE and matching paymentTokenId. For `payment.await`, poll `payment.await#poll` with `{}` about every five seconds while PENDING. If the status alone becomes ACTIVE, send the same paid action exactly once more. This fetch is **UNMEASURED**. If the first run is immediate, record the fetch as unobserved. Use a fresh isolated order to measure the pending path, never replay a completed one.
4. Inside the relay verify matching ID, ACTIVE, Mastercard, networkToken.value and expiryDate present, dynamicDataType DTVC, empty cryptogram and a three-ASCII-digit string in cvv. Keep all credential material in memory only.

**PASS** only on that token-result shape. **STOP** on refusal, failed status, deadline, unknown response, mismatched ID, missing credential or second await after the fetch. Never request another fetch. Non-USD approval is **UNMEASURED** and excluded.

## 4. Check the form and cancel

In the same in-memory relay use a fresh checkout conversation. Submit `checkout.setup#submit` once with the test cart checkout_url, test shipping, the order's checkout idempotency key and card. Map number from value, expiry from MMYY to MM/YY, cvv from the validated DTVC, name from test shipping and brand to lowercase mastercard. Require checkout.confirm for that test cart. Send `checkout.confirm#cancel` once and verify cancellation. Never send confirm, pay, charge-token or retry.

**PASS** only if setup accepts the card and cancellation is definite. **STOP** on a scrubbed echo, wrong cart, unexpected task, uncertain response or uncertain cancellation. Escalate by test run reference only.

## Record shapes only

For each step retain PASS or STOP, component names, field names and types, method and token ID present/matching booleans, host classification (testing match or unknown), expiry presence, immediate or await path, and post-ACTIVE networkToken present, absent or unobserved. Keep no literal IDs, host values, URLs, bodies, buyer details, amounts, card data or tokens. Leave the flag off outside the authorized testing window.
