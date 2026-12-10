# Magento payment acceptance

A prepared Magento quote establishes the merchant's items and totals. A partner purchase also needs a way for the partner to open that exact checkout, buyer approval, an eligible merchant and an accepted payment program on the merchant's processor. The Connect integration token only grants its assigned Commerce API resources.

| Partner rail | Program | Existing Pivota contract | Magento merchant sandbox | Magento production |
| --- | --- | --- | --- | --- |
| A2A | Visa Intelligent Commerce (VIC) | Proposed hosted approval/order transport with a wire fixture. The existing token relay is separately gated. Both checkout flows require a merchant entry the partner can open. | Unverified | Disabled |
| A2A | Mastercard Agent Pay | The rail recognizes the Mastercard card brand. Program-specific acceptance and execution evidence are outstanding. | Unverified | Disabled |
| Reap | VIC | Partner variant checkout and a Shopify-specific cart link exist. A Magento continuation and VIC-specific processing evidence are outstanding. | Unverified | Disabled |
| Reap | Mastercard Agent Pay | The present partner interface provides no program-specific Magento acceptance contract. | Unverified | Disabled |

These are the statuses for this implementation on December 10, 2026. The machine-readable matrix uses the merchant's current evidence. A result from a different store view, method, market, currency, program, partner or environment cannot qualify the requested combination. [Visa Intelligent Commerce](https://developer.visa.com/docs/visa-intelligent-commerce) · [Mastercard Agent Pay](https://www.mastercard.com/us/en/business/artificial-intelligence/mastercard-agent-pay.html)

## Inspect a connected merchant

Set `MAGENTO_PARTNER_PREFLIGHT_ENABLED=1` in a test environment. The merchant or an authorized employee can read `GET /integrations/magento/{store_id}/payment-acceptance` with `store_view_code`, `market`, `currency` and `method` query parameters. The method is Magento's payment method code. The server resolves the active store and tenant. The response gives separate sandbox and production evidence states and the current dispatch blocker for each partner/program pair.

On the existing `POST /agent/v2/commerce/purchases` door, a prepared Magento selection uses `item_source=magento_guest_cart`, the existing product/variant keys, and a `magento_checkout` object containing `store_id`, `store_view_code`, `method` and `program`. The buyer must name a shipping market. The router checks scope and current production acceptance after its normal idempotency lookup. Every native Magento candidate currently returns unavailable. This applies to explicit partner preferences too. No Magento API mask, shopper credential, redirect supplied by a caller, or card data belongs in this request.

## Reconcile an acceptance run

For an authorized partner test, capture the approved order terms, the partner's terminal order report and the merchant's paid order. The operator must independently check the merchant's grant and that the PSP and partner identify the requested agentic program. A generic card approval, successful cart, or Magento offline order does not provide these attestations.

Run `python scripts/check_magento_partner_acceptance.py < redacted-run.json`. The input is a local evidence format. The exact schema is available from `AcceptanceRun.model_json_schema()` in that script. It accepts a single line item with exact child SKU, quantity and all-in total in minor units. Hash the merchant order reference in both source records. Omit buyer details and payment credentials. The result compares the approval, partner and merchant facts and emits a proposed receipt without order identifiers. Exit 0 means all checks passed, 1 means a mismatch, and 2 means invalid input. Contract fixtures use `verification_mode=fixture`.

After a reviewer checks provenance, existing `db.audit_evidence` functions can record the result in the merchant's audit run. Use a claimed, active `magento_partner_checkout` execution route for the exact storefront host. Deposit a merchant-owned `acceptance_signal` with the receipt as `payload_jsonb`, level `tested`, and an expiry from the partner and merchant authorization. Use `partner_sandbox` for an actual partner sandbox run and `supervised_live` for an authorized production run. A newer failed or withdrawn receipt supersedes an earlier success on that combination. An operator can deactivate the route on withdrawal. This release creates no receipts in an operational database.

## Execution boundary

The backend owns routing, consent, the purchase ledger and reconciliation. The gateway prepares the merchant checkout. Magento's core guest cart is an API session, without a portable browser continuation in these interfaces. The partners' current cart-link validation and minting are Shopify-specific. Until a partner supplies and tests its Magento handoff, the router has no executable native Magento route. Enabling the evidence read or supplying a positive receipt cannot dispatch an order. A future release needs that carrier, a supervised test of quote, consent, placement and reconciliation, a tested stop on declines, and the existing merchant and rail gates. The merchant remains payee and merchant of record. Refunds go to the merchant as requests.

The November 17 amendment allows the narrowly scoped existing in-memory relay back to the payment partner under its own switches. The Magento integration adds no credential transport and makes no direct card-network credential call. [ADR-028](adr/ADR-028-agent-completed-checkout.md) · [ADR-029](adr/ADR-029-one-payment-router.md) · [ADR-030](adr/ADR-030-pivota-as-protocol-platform-card-networks-as-credential-layer.md)
