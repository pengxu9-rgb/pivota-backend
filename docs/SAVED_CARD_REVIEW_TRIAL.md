# Saved-card review in Pivota Shopping Agent

Local US exercise only. No FastAPI route, consumer session, merchant, credential, token or payment service is involved. The existing A2A worker must still reject an immediate active token without buyer approval. The trial runs separately and has no live switch.

## How to run

Use the companion Shopping Agent checkout with Node 24 dependencies installed and Python 3.11 or newer. From that UI checkout run `python3 scripts/run_saved_card_trial.py --backend /path/to/pivota-backend`. Both repositories must contain the committed trial files. Stop the launcher to discard the in-memory reviews.

For the backend alone, run `python -m pytest -q tests/test_saved_card_review.py tests/test_saved_card_trial.py` with the backend test environment. The HTTP test uses an ephemeral IPv4 loopback socket.

## What the local test verifies

- One server-created review belongs to one synthetic buyer and order. The sample merchant quotes USD 51.49 for two Blue items including shipping and tax. A five-minute review window is a local test choice.
- A server-only digest binds the quote, merchant, offer, SKU, card handle, delivery details, agent, buyer, purchase and deadline. Recheck all fields on confirmation and after any challenge. Reject a changed quote or an estimate. The digest detects changes only.
- The buyer explicitly confirms on the card. The test can request separate verification, stop after a cancellation or decline, or hold a reported payment without a receipt. Each action is consumed under a lock. Never infer approval from chat text, the last four digits, accepting terms or selecting a card.
- Status is read-only with respect to payments. Refresh after uncertainty. Replaying an action gets a conflict. Each of the two entry paths selects the same synthetic offer. A fresh private browser profile starts a separate exercise. At 128 reviews restart the fixture.

## Evidence still needed before any live change

1. Obtain Evonet's accepted proof for an authenticated buyer action in an embedded third-party surface, per network, program, merchant and US card. Establish the scope of any prior approval, challenge response and revocation. Verify whether the partner agreement covers this distribution.
2. Verify a current authoritative merchant quote and enforce it before merchant submission. A2A standalone capture and external Shopify checkout are different payment paths. Use one executor. An active token alone establishes neither buyer approval nor a paid order.
3. Persist the actual authenticated buyer action with scope, version, expiry, immutable offer and order references. Atomically consume it with the existing payment journal. Keep uncertain outcomes held until reconciled. Measure confirmed payment and merchant order issuance separately.
4. Demonstrate a real sandbox challenge, successful merchant receipt, decline, changed price, delayed response, replay and refund in Shopping Agent before partner exposure. No production rails are enabled by this change.

See the [A2A payment card contract](https://atlas.cardinfolink.ai/docs/a2a-docs/a2a-cards-payment.en.html) sections 9.5, 13, 16.4 and 24 and the separate [merchant checkout contract](https://atlas.cardinfolink.ai/docs/a2a-docs/a2a-cards-checkout.en.html) sections 1–4.
