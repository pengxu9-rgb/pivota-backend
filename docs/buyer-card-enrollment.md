# Single-buyer hosted card page

Run `uvicorn buyer_card_enrollment_app:app --host 0.0.0.0 --port 8080` as a dedicated service built from the backend. It serves only `GET` and `POST` at `/accounts/buyer/v1/card-enrollment`. The existing Accounts proxy presents that route at `https://agent.pivota.cc/api/accounts/buyer/v1/card-enrollment` and preserves the buyer's session, the Origin header and the manual redirect. The GET reviews the email disclosure and the applicable terms. On an authenticated same-origin form POST, the service validates consent, reserves the single request, calls `payment.method-add#submit` and returns a 303 to the exact production provider origin. An expired or already consumed grant cannot create another session. A lost provider response consumes the grant.

| Setting | Value or source |
|---|---|
| `BUYER_CARD_ENROLLMENT_ENABLED` | `true` for the approved pilot |
| `BUYER_CARD_ENROLLMENT_USER_SHA256` | Lowercase SHA-256 hex over the exact UTF-8 `id` from the signed-in Pivota Accounts buyer |
| `BUYER_CARD_ENROLLMENT_UNTIL` | UTC epoch seconds, no more than 24 hours ahead |
| `BUYER_CARD_ENROLLMENT_BUCKET` | Private Cloud Storage bucket reserved for this pilot |
| `BUYER_CARD_ENROLLMENT_OFFER_KEY` | Dedicated random HMAC key, 32 or more bytes, stable across replicas |
| `AGENPAS_TERMS_URL`, `AGENPAS_TERMS_VERSION`, `AGENPAS_PRIVACY_URL`, `AGENPAS_PRIVACY_VERSION` | Approved production policy versions and HTTPS links on `pivota.cc` or `merchant.pivota.cc` |
| `A2A_RAIL_BASE_URL`, `A2A_RAIL_API_KEY` | Existing production provider origin and the authorized credential for card enrollment |

The runtime verifies only the presented Accounts access cookie at the existing first-party `https://api.pivota.cc/accounts/auth/me` endpoint. Use an isolated runtime identity. Its storage grant is object creation for exactly `evonet-card-display/v1/claim.json` in the selected bucket. Keep the bucket private and retain that object throughout the pilot. The service creates it with generation precondition `0` before sending any enrollment request. The claim records the pseudonymous buyer digest, accepted policy versions, email disclosure and timestamp. It contains no email address, provider credential or provider URL. The service requires neither a database connection nor a platform JWT signing key. General A2A purchase and checkout flags are independent of this entrypoint.

Run `python -m pytest tests/test_buyer_card_enrollment.py` for offline coverage of the account lookup, consent, single-use reservation protocol, retries, excluded provider hosts and redirect. The Cloud Storage concurrency check uses a simulated conditional-create endpoint. Production acceptance requires observing the provider's visible empty card-number input in a browser.
