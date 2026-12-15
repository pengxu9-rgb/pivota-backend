# First-party VIC test flow

This is an internal, disabled coordinator. There is no runtime construction, public route, agent tool, production signer, live provider adapter, buyer interface, background job or payment executor. Leave AGENPAS_VIC_REUSE_ENABLED unset. It is an independent control from the existing VIC order, Shop Pay and A2A token paths. Do not apply migrations 321 or 322 for this review.

## Two orders under one scoped approval

1. Resolve the signed-in Shopping Agent customer through the first-party saved-card review integration. The review must be confirmed, current, for US delivery and a selected Visa. Check the locked parent, hold state, consent, merchant quote, price breakdown, shipping details and exact card choice again. A new card handle is expected on each purchase. A stable server HMAC of the buyer, member and selected method joins the same card across purchases.
2. Request an explicit reusable limit and expiry covering the first order, or a draw against that same grant. Require a first-party signed decision for each purchase and a separately signed merchant quote with enforceable exact total and expiry. A plain order review, chat response, last four digits, checkout link or logged-in session alone cannot request credentials.
3. Reserve capacity inside the review transaction, then commit before invoking the provider. The first order requires a provider-verified passkey before activation. Draws require the same buyer, agent, card, merchant, USD currency and approved terms. A provider can still require a challenge. Never substitute a different card or payment method.
4. Consume capacity only for validated issuance. A cancellation of the calling task, ambiguous response or invalid evidence retains the reservation. Read back using the existing operation key after a challenge, timeout or process restart. A mismatched final report freezes an active grant and records an error without exposing values. Investigate before any further action.
5. Revoke locally first. Once a root alias is known, request provider revocation even if a draw is outstanding. Keep the grant frozen and preserve the hold until that draw is independently resolved. A pending create must be reconciled before its root can be revoked. A repeat of a sent revocation only checks status. An expired grant can still be revoked. Neither a receipt nor the remaining balance grants permission to pay. Issuance has no effect on the existing card picker, token worker, payment metrics or merchant conversion.

## Shutdown and recovery

Keep AGENPAS_VIC_REMEDIATION_ENABLED unset. This separate control permits only signed-in owner balance checks, recovery reads and revocation while issuance is off. Both issuance gates remain mandatory for new grants and draws. The provider adapter must separately permit a remediation operation. There is no public endpoint or job.

The ledger records a verified remote revocation once. The buyer still sees revoking if exposure remains. A stale unclaimed draw can be read back after the freeze. No timeout releases capacity or causes a second write. A lost or interrupted revoke with no verified answer requires provider investigation. Preserve the operation key and reconcile any conflicting draw evidence manually.

## Trust boundaries

The signed formats are internal to Pivota. The future buyer service must derive the reviewed facts and record the explicit decision itself. The quote service must independently verify merchant-side amount enforcement and the quote deadline. It must never sign back an agent-supplied amount. Both sign canonical messages using distinct Ed25519 keys. Only public verification keys belong in this service. Test keys exist in memory only. No issuer is included.

The credential service must independently verify account entitlement, proof, merchant scope, amount, remaining balance, expiry, challenge outcomes, revocation, and the correlation of each response to a single immutable request. A negative read or missing response is inconclusive. Only definitive non-issuance can release capacity. The provider interface is an internal contract, independent of the historical CLI. No vault aliases are returned to the buyer. The signed review is never sent to the current payment worker.

## Tests and prerequisites

Run the VIC ledger, approval, lifecycle, provider and review binding tests on disposable databases. The PostgreSQL wrappers are included in the dialect gate. The review binding tests also exercise the earlier saved-card review code when present. That is a required combined check before any launch. With the dependency missing, the coordinator refuses creation and draw.

The two-order fixture grants USD 200 with an initial USD 96 order, then requests a second USD 96 credential, leaving USD 8 before revocation. These are synthetic test values. The simulated provider requires a first-order challenge and accepts the second draw without a fresh passkey. Both orders retain their original rail rows. This exercise does not certify US card support or a live merchant checkout.

Before production, agree the current Evonet API, registration and buyer consent wording, US entitlement, permitted scope, validity, challenge requirements, idempotent recovery, remaining-limit reconciliation and revocation behavior. Implement separately reviewed production issuers, vault, challenge and checkout handoff, merchant enforcement and worker fencing, stale-operation recovery and lifecycle controls. Test in Shopping Agent before any external agent.
