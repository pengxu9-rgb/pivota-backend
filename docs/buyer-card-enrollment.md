# Single-buyer hosted card page

Run `uvicorn buyer_card_enrollment_app:app --host 0.0.0.0 --port 8080` as a dedicated service built from the backend. Its GET at `https://pay.agenpaz.com/agenpas/card-setup` displays a fixed link to the Accounts review page while the pilot is enabled and within its deadline. It accepts no parameters and issues no provider session. A private ChatGPT connector may return this public landing URL. The designated buyer authenticates at the Accounts page. Native ChatGPT MCP OAuth identity requires separate verification.

The existing Accounts proxy presents the service's `GET` and `POST` at `/accounts/buyer/v1/card-enrollment` as `https://agent.pivota.cc/api/accounts/buyer/v1/card-enrollment` and preserves the buyer's session, the Origin header and the manual redirect. The GET reviews the email disclosure and the applicable terms. The buyer personally accepts the published pilot terms and submits the form. On an authenticated same-origin form POST, the service validates consent, reserves the single request, calls `payment.method-add#submit` and returns a 303 to the exact production provider origin. An expired or already consumed grant cannot create another session. A lost provider response consumes the grant.

| Setting | Value or source |
|---|---|
| `PIVOTA_ENV` | Must be explicitly set to `production` on the dedicated service |
| `BUYER_CARD_ENROLLMENT_ENABLED` | `true` for the approved pilot |
| `BUYER_CARD_ENROLLMENT_USER_SHA256` | Lowercase SHA-256 hex over the exact UTF-8 `id` from the signed-in Pivota Accounts buyer |
| `BUYER_CARD_ENROLLMENT_UNTIL` | UTC epoch seconds, no more than 24 hours ahead |
| `BUYER_CARD_ENROLLMENT_BUCKET` | Private Cloud Storage bucket reserved for this pilot |
| `BUYER_CARD_ENROLLMENT_OFFER_KEY` | Dedicated random HMAC key, 32 or more bytes, stable across replicas |
| `AGENPAS_TERMS_URL`, `AGENPAS_TERMS_VERSION`, `AGENPAS_PRIVACY_URL`, `AGENPAS_PRIVACY_VERSION` | Approved production policy versions and HTTPS links on `pivota.cc` or `merchant.pivota.cc` |
| `A2A_RAIL_BASE_URL`, `A2A_RAIL_API_KEY` | Production provider origin and the provider credential mounted under the pilot release procedure |

The runtime verifies only the presented Accounts access cookie at the existing first-party `https://api.pivota.cc/accounts/auth/me` endpoint. Use an isolated runtime identity. Its storage grant is object creation for exactly `evonet-card-display/v1/claim.json` in the selected bucket. Keep the bucket private and retain that object throughout the pilot. The service creates it with generation precondition `0` before sending any enrollment request. The claim records the pseudonymous buyer digest, accepted policy versions, email disclosure and timestamp. It contains no email address, provider credential or provider URL. The service requires neither a database connection nor a platform JWT signing key. General A2A purchase and checkout flags are independent of this entrypoint.

Run `python -m pytest tests/test_buyer_card_enrollment.py` for offline coverage of the account lookup, consent, single-use reservation protocol, retries, excluded provider hosts and redirect. The Cloud Storage concurrency check uses a simulated conditional-create endpoint. Production acceptance requires observing the provider's visible empty card-number input in a browser.
