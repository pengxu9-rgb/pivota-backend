# Evonet Visa tokens in Shopping Agent

## Controller handoff

Review this after #3116, #3118 and #3119. Keep both AGENPAS_VIC_REUSE_ENABLED and AGENPAS_PSA_REVIEW_ENABLED unset and keep 321 and 322 unapplied. This change adds no route, worker, registration, checkout, real API key or migration. The offline adapter uses HTTPX MockTransport and a synthetic X-Api-Key. An explicit [local sandbox transport](EVONET_VIC_SANDBOX.md) requires separate configuration and a journal. Neither flag alone connects to a provider. There is no change to Shop Pay, the A2A worker, the buyer page or Chance.ai.

Run the following in an isolated checkout with the test dependencies and disposable databases.

- SQLite and source tests use `pytest -q tests/test_evonet_vic.py tests/test_evonet_vic_review.py tests/test_evonet_vic_wire.py`.
- PostgreSQL uses `pytest -q tests/test_evonet_vic_postgres.py tests/test_evonet_vic_review_postgres.py` with a disposable test database.
- Run the existing saved-card, VIC and A2A regression suites and the production app isolation check. No new production import, automatic migration or public payment path should exist.

## What the test proves

Two signed-in US Shopping Agent orders use the isolated account review route, separate buyer and quote test keys, the existing coordinator and the real test ledger. The provider and its private evidence are simulated. The first USD 96 request includes an explicit cumulative USD 200 limit. A PENDING token creates a challenge. An ACTIVE reply lacking verified passkey evidence leaves the USD 96 reserved. A verified read consumes that amount once. A second confirmed USD 96 order gets a new child token. Both immediate success and a lost response followed by read-only recovery account for the child once, leaving USD 8. A separate case holds an unexpected PENDING draw. A token revoke response alone keeps the grant frozen until separate evidence establishes grant-wide revocation.

The amounts are examples. The test never enters a merchant checkout. Neither credential issuance nor the remaining balance proves a payment or a conversion. No card digits, chat message or signed link can replace an authenticated explicit buyer decision.

## Contract and deliberate limits

The reference is [Agenzo token CLI 0.10.6](https://www.npmjs.com/package/@agenzo/token-cli/v/0.10.6) and its [pinned source](https://github.com/CardInfoLink/agenzo-cli/tree/5b2e16a1f780ca62b9f0924000e09f34fa12514f/apps/token-cli/src/payment-tokens). [The repository removed the token CLI from main](https://github.com/CardInfoLink/agenzo-cli/pull/82). The [A2A payment cards](https://atlas.cardinfolink.ai/docs/a2a-docs/a2a-cards-payment.html) describe a different integration. Pivota cannot infer reusable authorization or token-service entitlement from an existing A2A member or card. The dedicated broker must verify that mapping before any write.

| Token API under /api/token/v1 | Behavior under test |
|---|---|
| POST /payment-tokens/create | Use the reviewed Visa, member, merchant routing, explicit reusable limit, exact order cents and order reference. Require PENDING first. |
| GET /payment-tokens/{id} | Use the operation's recorded token only. A missing mapping holds the reservation. Never retry a write for discovery. |
| POST /payment-tokens/{root}/visa/draw | Use a new operation key per signed order on the same grant. Require an ACTIVE child and reject reuse of the root. The reply may omit its parent. |
| POST /payment-tokens/{root}/revoke | Verify the member and root. A token-level result alone cannot establish grant-wide revocation. |

Pivota's implementation intentionally accepts a narrow subset of token IDs, challenge origins and response fields. It requires the successful envelope and requests DAVV for these fixtures. An unexpected TAVV cryptogram or conflicting nested status keeps the hold. Confirm all of these choices in sandbox. The CLI has no caller-selected authorization expiry field. Never represent a local deadline as a confirmed provider deadline.

The Authority interface is an internal requirement. The fixture provides both a private journal and independent approval evidence. No Evonet receipt schema, signature, idempotency lookup, card mapping or grant-wide revoke endpoint has been inferred. Production requires a trusted component that durably binds each operation to its member, reviewed method, merchant, provider route, parent, child, supported checkout, amount, validity and passkey result. That component must protect credential material, ensure unique claims, and prevent a response copied from one operation from validating another. No raw payment material may be returned to an agent or stored in this ledger.

## Before connecting the sandbox

1. Obtain Evonet's current token-service sandbox agreement, approved endpoint and dedicated credentials. Verify the registered Visa agent, US eligibility, supported card identifiers and routing. Do not register another agent without checking the existing relationship.
2. Verify the provider's passkey challenge origins, final proof, expiry, balance, additional authentication, child binding, lost-response recovery, definitive declines and cancellation behavior using redacted provider fixtures. Retain holds until a definitive outcome. Confirm whether root revocation invalidates unused children.
3. Implement and review the broker, protected challenge handoff, signed buyer and enforceable merchant quote sources. Ensure the existing worker and any alternate payment method cannot execute the same purchase. Revalidate price and mandate at irreversible checkout. The dispatch preflight releases its locks before I/O and cannot replace an execution fence.
4. Exercise the actual signed-in Shopping Agent UI and approved sandbox before requesting activation. Separate provider issuance, payment success, merchant order confirmation and attributed conversion. Chance.ai follows a successful first-party pilot and separate approval.


## Controller follow-up on concurrency

The coordinator consumes each new operation's only write under the grant lock. A new reservation starts as `sending`. The winner commits `unknown` before invoking the provider. A concurrent reader seeing `sending` returns an unresolved status without consuming the claim. Duplicate writers cannot decline or release another caller's hold. Only the winner can decline locally when revocation or expiry has already prevented dispatch. An interrupted claim or unresolved response never authorizes another write. Review stale reservations operationally. There is no automatic retry, timeout release or recovery worker.

The adapter repeats the review checks after routing and still requires its own independent one-time broker claim. A revocation arriving after a committed claim must treat that operation as potentially in flight. A local lock cannot cancel a remote write already in flight.

A verified late approval for a previously declined initial grant records the exposure once and retains the root alias solely for revocation. The grant remains frozen, with the historical decline intact. Conflicting root identities, duplicate aliases and conflicting late draws require operational reconciliation. No automatic debit or credit is inferred for disputed draws.

Before activation, resolve the remaining controller findings about safe revoke retry, recovery and revocation access during a shutdown, durable dispute handling, and fencing of concurrent provider and merchant actions. Keep all existing flags off. Do not rely on an earlier `sending` row being unsent in any preexisting database. Inspect outstanding operations before adopting these semantics.
