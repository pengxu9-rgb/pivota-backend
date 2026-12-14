# Shopping Agent saved-card review

**Implementation only.** The accounts router is absent from the app and OpenAPI. Only the isolated test app includes it. Migration 321 is hand-applied and excluded from boot. No environment, payment worker, payment partner, existing AgenPaz page or Shop Pay flow changes here.

## What a decision means

A signed-in account submitted a decision about a particular saved card and one exact set of checkout facts. This is application evidence. An authenticated request alone cannot establish a human gesture, a passkey assertion or a network mandate. No decision starts a payment, confirms the existing card picker, cancels an underlying order, submits an order, creates an outbox event or authorizes another service to act.

Only US delivery and a single quoted USD item line are supported. The two cards in the test have identical last four digits and different handles. The selected handle determines the card. If a second card would show the same brand and digits, the review is refused. A link holder, agent API key, text reply or last four digits cannot stand in for the signed-in account.

## Isolated contract

An isolated app accepts POST /accounts/purchases/{purchase_id}/saved-card-review from the Shopping Agent browser origin with an accounts access cookie, application/json and X-Pivota-Review set to 1. All responses disallow caching. No customer, price, policy or agent identifiers are accepted in the body.

| Action | Other field | Result |
| --- | --- | --- |
| prepare | handle | Read the current buyer view. Repeating it with the same handle recovers the same review and expiry. |
| confirm | review_id | Recheck consent, the locked purchase and the digest. Record the decision only if still eligible. |
| cancel | review_id | Close only this review. |
| status | review_id | Recover the same review or a minimal terminal receipt. A pending review can expire or become invalid on this read. |

Always read review_status. A 200 may report expired or invalidated. A confirmed receipt means only that the choice was recorded. Every response carrying a review has payment_authorized set to false. Never show a success screen or call payment APIs from this response. On an ambiguous result, recover by the same session and review. Never auto-create a replacement purchase.

One record per purchase and rail purchase. Five minutes maximum, shortened by the card wait and account session. The same account token must still be valid, with OTP or password authentication within 15 minutes. A refresh changes the session binding. These are conservative local test limits. Changing the card, session or facts cannot overwrite an existing review. A new review epoch and a safe way to abandon the old purchase are future work.

Migration 321 stores the USD amount, opaque offer and facts digests, scoped card handle, owner and session hashes, purchase identifiers, policy versions and timestamps. No raw account tokens, shipping fields, card numbers, payment method IDs or checkout links are copied into the evidence table. The pending view uses the existing private shipping projection. Keep it out of logs, agent responses, model context and analytics. A digest can detect drift against a fresh read. It cannot reconstruct deleted evidence.

For internal analysis, match an existing offer_checkout_bindings row on rail = 'a2a', rail_purchase_id, agent_id and owner_hash. The review's offer digest is purchase-specific and must never substitute for the commerce graph UID. A recorded decision contributes neither a payment attempt nor a conversion. Those come from the payment and order outcomes.

## Conditions before a separate integration change

1. Verify that real Shopping Agent purchases use Pivota's OAuth issuer and the authenticated customer ID under the configured agent. No match by email. Verify session refresh, origin, CORS, account revocation, browser protections and the actual AgenPaz card in a first-party test.
2. Obtain a trusted final quote with expiry and enforce the amount at merchant commit. The current token checkout allowance is rejected. VIC quote transport is unavailable on the live path. The five-minute review timer does not guarantee merchant quote validity.
3. Get Evonet's written decision on US eligibility, accepted authentication and mandate evidence, additional verification and synchronous responses. Preserve provider challenges and existing refusal of an unexpected active token.
4. Review evidence retention and key rotation, migration inventory, readiness monitoring, and recovery. A separately reviewed execution change must revalidate the purchase and consume provider-accepted proof once with reconciliation for uncertain results. Do not feed a review receipt into the existing card-choice endpoint.
5. Validate in Shopping Agent first. Keep external agents including Chance.ai outside this test.

## Local checks

Use a disposable SQLite database or a dedicated PostgreSQL test database. The fixture creates its own schema on PostgreSQL. The credentials and merchant data are synthetic. The PostgreSQL dialect gate also discovers the database and HTTP tests via test_saved_card_review_postgres.py.

```sh
python -m pytest -q tests/test_accounts_saved_card_review.py tests/test_saved_card_reviews_db.py tests/test_saved_card_snapshot.py tests/test_saved_card_review.py
```

The pure digest helper and its unit tests match trial PR #3113 byte for byte. This change can be reviewed on main without the synthetic HTTP server or the UI trial.
