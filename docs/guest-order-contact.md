# Guest checkout contact and order access

**Publication stays on hold.** The gateway's optional guest marker and the [authorization server controls](mcp-oauth-admission.md) are separate releases. This change grants no purchase permission and creates no positive email verification signal.

## Data contract

- An authenticated agent can restrict an intent with `buyer_identity_provenance=agent_asserted`. An unmarked prefill, a shipping address, a buyer reference or a signed-in caller alone leaves legacy behavior in place. The signed token carries the restriction through re-minting and takes precedence over the order body. There is no additional contact data in the claim.
- The native and UCP adapters create orders directly. An independently approved gateway rollout may put the same value in `metadata.buyer_identity_provenance` on `POST /agent/v2/orders` for a verified OAuth guest. The gateway owns the guest session binding. No raw guest subject is required on the order.
- Only the restrictive value can be set by this contract. The server strips caller-provided positive labels and unverified owner aliases on a marked order. Verified agent user references may still bind the order. A signed-in account saving its own order using a bound checkout token establishes account ownership only. It does not verify the email recipient.
- Existing JSON order metadata persists the restriction. Normal status and metadata writes use the stored value in the same update. The merchant dashboard list and merchant detail expose the marker without returning other metadata. Missing provenance must never be interpreted as confirmed.

## Access and delivery

An asserted address cannot by itself authorize public resume, email lookup, account order access, cancellation, saving a checkout, purchase history or verified-review eligibility. Saved owners, independently authorized agent operations and valid order-scoped tracking tokens retain their respective checks. Existing unmarked orders and previously issued tracking tokens are unchanged.

For marked contacts Pivota suppresses confirmations before minting a tracking link. It also suppresses review mail including forced sends, refuses new verified-buyer invitations and disables both Shopify REST receipt options. This is a conservative interim policy. The original proposal for optional merchant mail with a warning and recipient suppression link remains open. An authenticated account or vault flow still needs a trusted recipient-confirmation event before any `buyer_confirmed` label can be emitted. Store systems receive the contact details needed for fulfillment and may have independent mail automations.

## Review and release

1. Review backend readers, writers and worker before the gateway. Verify the unmarked partner, registered-buyer and pilot paths. Exercise a marked order on isolated staging with all external calls stubbed. Test duplicate requests and stale writes, the merchant list and detail, owner-only access, and both mail queues. Check that no identity or address enters telemetry.
2. Before any activation, address outstanding unmarked intents, legacy replays, store notification policy, merchant control and recipient verification. Verify which upstream merchant systems suppress receipts and how their own automations behave. Bind any future confirmed status to independent evidence. Keep guest publication on hold pending that review.
3. Keep gateway `MCP_GUEST_ORDER_PROVENANCE_ENABLED` off until a separate decision. Backend readers enforce the restriction whenever it is present. To roll back after marking starts, suspend affected guest writes first. Keep readers, workers and update protections for persisted rows. Disabling the marker alone would create unmarked new orders.
4. Migration 345 is only for the independent OAuth admission controls. Order provenance needs no DDL. Neither change enables general discovery, public purchase, unattended payments or merchant enrollment.
