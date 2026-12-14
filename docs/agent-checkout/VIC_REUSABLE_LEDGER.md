# Reusable VIC authorization ledger

Implementation for an isolated Shopping Agent test. No provider implementation, startup hook, environment change, API route, job, automatic migration or payment method is included. Migration 322 is hand-applied only. Keep it unapplied. Its rollback refuses either populated ledger. A staging copy with these tables populated must stop for review without rewriting their evidence.

## Contract

One allowance covers one agent, buyer, saved Visa card, merchant host and USD currency. This pilot deliberately narrows scope to a single merchant. There is no default budget, auto-renewal, platform-wide balance or Mastercard fallback. Each purchase needs its own current review and authenticated quote. Ask separately for the reusable limit and expiry. An ordinary order confirmation cannot grant a budget.

The [historical Agenzo documentation](https://github.com/CardInfoLink/agenzo-cli/blob/02e9b9379c30f950861c1faa80d6d81cf944f185/doc/token-cli.md#L269-L312) describes a first order as part of creation and a fresh credential per subsequent order. [Visa workflows](https://developer.visa.com/docs/visa-intelligent-commerce/workflows) describe drawing subsequent credentials under an instruction. Our internal interface defines the evidence an eventual adapter must provide. No current Evonet endpoint, default amount, validity period or production entitlement is inferred from those references.

- Creation reserves the first order against an explicitly requested total limit. Require verified initial passkey evidence and independently matched scope before activating the allowance.
- A draw uses the same grant and a fresh operation ID. Only one unresolved issue may exist per grant. A second purchase, other card, merchant, agent, buyer or currency cannot take its reservation. A purchase ID, rail ID or review ID cannot be spent again, even against another grant.
- The spending balance is the approved limit less issued credentials and outstanding reservations. Issuance consumes capacity conservatively. It never proves capture, payment success or merchant order creation. No automatic credit for refunds, failed checkout or unspent credentials.
- Reserve inside the buyer action transaction. Commit before provider I/O. Only the successful create or draw reservation may start a write. A crash before or after sending leaves a durable operation. Recover by purchase, then use a read by the same operation ID. Never generate a second key, retry a payment, or switch rails on an ambiguous response.
- A definitive refusal with no credential releases the reservation. Unknown results hold the amount, including on timeouts. A challenge must be verified before issuance is recorded. A late issuance still consumes budget. Expiry blocks future draws.
- Revocation blocks new draws locally first. If a write is outstanding, reconcile it and resume revocation. A successful revoke needs the matching provider reference. A lost response requires readback. No automatic retries or worker are installed.
- The payment adapter must verify provider identity, order, amount, remaining allowance, receipt freshness and passkey evidence. It must resolve type-specific, unique, non-bearer vault aliases. Never supply raw token data, account cookies, card information, cryptograms or provider URLs to the ledger. Keep aliases and fingerprints server-side. Errors must be sanitized.

## Controller notes

This change is based on main. The buyer review integration is separate. If merging alongside migration 321, keep both entries in the migration inventory and its exact total, including any other hand-applied migrations from the queue. Run the staging registry, restore, SQL preparation and dialect tests on the combined controller branch before release. No live execution is authorized.
