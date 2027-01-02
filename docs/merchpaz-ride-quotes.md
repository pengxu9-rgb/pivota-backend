# MerchPaz mock airport transfer quote pilot

**T&L supplier E provides mock data only. This integration is disabled by default and is not production ready.** The development exercise simulates a one-way ride from JFK Terminal 4 to Grand Central Terminal. No real fare, vehicle availability or fulfillment is established. The private source field is a merchant scope identifier and has no payment role. This route has no booking, hold, payment, order, cancellation or handoff token. Any future transaction belongs to AgenPaz and needs separate authorization and supplier verification.

## Access

The backend hides this private endpoint from OpenAPI and defaults to disabled. It requires all of the following.

- Explicit `PIVOTA_ENV` of `development`, `test` or `staging`. Host environment indicators must agree. A managed host must be staging with `GOOGLE_CLOUD_PROJECT=pivota-staging`. Production and partner sandbox are excluded.
- `MERCHPAZ_RIDE_QUOTES_ENABLED=1` and `MERCHPAZ_RIDE_QUOTE_AGENT_IDS` containing the calling external agent ID. This comma-separated list governs partners. It does not grant access to individual shoppers or a shared OAuth client.
- One `X-API-Key` for that active partner and one `X-Agent-User-JWT` signed by its registered issuer. The current merchant scope must permit `evonet_agenzo`. Existing partner authentication, request counters, quotas and rate limits apply.
- Server-side `A2A_RAIL_BASE_URL` set to `https://agent-dev.agenzo.com` and its approved development `A2A_RAIL_API_KEY`. Only the fixed supplier quote endpoint is called. The gateway never needs this key.

Configuration, secrets and traffic stay unchanged by adding this code. Activation is separate. Clearing the enable flag or removing the agent ID stops access, including before returning in-flight results.

The route checks the active key against the canonical `api_keys` table and verifies partner scope even on a cache hit. It repeats these checks after reserving quota before sending a trip, when the supplier responds, inside final accounting and after commit. Each admitted attempt gets one quota row containing only partner ID, fixed endpoint, method, server-generated request ID, status and timing. The row starts at terminal failure (503). A failed insert blocks the request. The final update, its verification and any late denial correction run in one short transaction after supplier I/O. A failed write rolls back to 503. A separate check after commit withholds expired or revoked results even if subsequent storage is unavailable. In that case the recorded status can reflect the committed read instead of the final denial. No retry or second debit occurs.

## Private contract

Send `POST /agent/v2/travel/rides/quotes` as UTF-8 JSON with exactly five fields. No query string, retail search fields, personal details, arbitrary addresses or action parameters are accepted. The gateway resolves an explicit New York local time and offset to a future Unix timestamp in seconds within 365 days. Counts are integers covering 1–64 passengers and 0–128 bags. A missing or unsupported slot produces HTTP 422 with `status: "CLARIFY_REQUIRED"`, unknown availability and no quote, supplier call or quota debit. The following values are fixed-time test fixtures.

```json
{
  "pickup": "JFK_T4",
  "dropoff": "GRAND_CENTRAL_TERMINAL",
  "pickup_time": 1800003600,
  "passenger_count": 1,
  "luggage_count": 1
}
```

```json
{
  "source": "evonet_agenzo",
  "environment": "development",
  "data_mode": "MOCK",
  "production_ready": false,
  "availability_status": "MOCK_QUOTES_AVAILABLE",
  "transactability_mode": "QUOTE_ONLY",
  "checkout_enabled": false,
  "selection_ref": null,
  "quote_only": true,
  "pickup": "JFK_T4",
  "dropoff": "GRAND_CENTRAL_TERMINAL",
  "pickup_time": 1800003600,
  "passenger_count": 1,
  "luggage_count": 1,
  "checked_at": 1800000000,
  "quotes": [{
    "vehicle_class": "Comfort Sedan",
    "passenger_capacity": 3,
    "luggage_capacity": 3,
    "amount_minor": 4250,
    "price_completeness": "BASE_FARE_FEES_UNVERIFIED",
    "total_verified_amount": null,
    "currency": "USD",
    "expires_at": 1800000300,
    "expiry_source": "local_limit",
    "fees_included": null
  }]
}
```

The adapter makes one request with a five-second deadline, fixed coordinates, pickup time and counts. It sends no traveler identity, partner credentials or other request headers from the caller. It follows no redirects, retries no request and creates no quote or transaction records.

Both the passenger and luggage limits must independently meet the requested counts. Conflicting capacity fields exclude the vehicle. Up to five eligible mock options appear in ascending order by group base fare in USD cents. Tolls, airport and congestion surcharges, taxes and gratuity are unverified. Never present an all-in total. The display deadline is the earliest of a supplied expiry, pickup and five minutes from request start. A local limit grants no price lock or reservation. Empty `quotes` means `NO_MATCHING_MOCK_QUOTES`. Timeouts and access denials return no fares and never trigger another provider or cached response. Supplier messages, references and instructions are withheld.

Responses carry `Cache-Control: private, no-store`. Except for the slot clarification above, error bodies contain only an `error` code.

| HTTP | Code |
| --- | --- |
| 401 | `RIDE_AUTH_REQUIRED` |
| 403 | `RIDE_NOT_ALLOWED` |
| 404 | `RIDE_QUOTES_DISABLED` |
| 422 | `INVALID_RIDE_REQUEST` |
| 429 | `RIDE_RATE_LIMITED` |
| 502 | `RIDE_INVALID_RESPONSE` |
| 503 | `RIDE_UNAVAILABLE` |

Run `python -m pytest -q tests/test_merchpaz_ride_quotes.py` for isolated route, admission and supplier projection tests. These use in-memory transports and do not establish live supplier availability.
