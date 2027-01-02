# OAuth consent and request limits

**Off by default.** The existing authorization server keeps its current behavior while `MCP_OAUTH_AS_ADMISSION_ENABLED` is absent. A code rollout alone provides no evidence of enforcement. Guest issuance, the purchase registry, discovery registration, token exchange and refresh retain their own settings and policies.

## What the opt-in changes

Each consent page has a fresh signed form and a short-lived, host-only `__Host-mcp_consent` cookie with Secure, HttpOnly and SameSite=Lax. The cookie is separate from account login and the persistent guest cookie. A pending record binds the form to that browser and to the original account or guest identity, including a visitor with no previous guest identity. The HTML carries neither the cookie value nor a raw account ID.

The shared database removes the matching pending record atomically before approval or denial. An expired, missing, mismatched or already decided form cannot redirect or issue a code. A failure after consumption requires a fresh authorization. Consent is valid for at most 600 seconds. The page has no-store, no-referrer and framing restrictions. The registered purchase and discovery paths still require the original signed-in buyer.

Requests spend all applicable fixed-window budgets in one database transaction, including malformed registration bodies, invalid authorization requests and login returns. The decision route counts submissions that pass basic form parsing. These proposed initial thresholds need staging review with shared egress traffic.

| Endpoint | Fleet | Per origin | Per origin and client |
| --- | --- | --- | --- |
| POST `/oauth/register` | 60/minute and 5,000/UTC day | 5/minute and 50/UTC day | — |
| GET `/oauth/authorize` | 600/minute | 60/minute | 30/minute |
| POST `/oauth/authorize/decision` | 600/minute | 60/minute | — |

The shared authorization page and decision limits cover every client class. The [dedicated discovery registration endpoint](open-discovery.md) keeps separate budgets. A client-specific refusal leaves remaining capacity for other clients. The origin and fleet ceilings still apply across clients. IPv6 addresses share a /48. Denials return HTTP 429 with Retry-After. Unavailable admission storage or untrusted deployed ingress returns 503. There is no per-process fallback.

Migration 347 stores only short-lived keyed digests or fixed fleet labels, expiry times, counts and internal row IDs. A zero count denotes pending consent. Each successful admission removes up to 16 expired records, skipping locked rows. Expired records are already invalid, even while traffic is idle. The staging scrub replaces unique keys on restored copies.

## Staging verification and rollback

1. Keep the new switch absent during code rollout. Confirm migration number 347 remains available. Under separate approval, apply the [single transaction](../db/migrations/347_mcp_oauth_admission.sql.disabled) on an isolated staging database before enabling the switch. No service startup or request applies it. Confirm the expected table, unique key and expiry index, plus web-role select, insert, update and delete permissions. Use a shared PostgreSQL store and the same stable `MCP_OAUTH_AS_REQUEST_SECRET` on every web instance.
2. Verify that every public request reaches web only through the intended load balancer, including alternate hostnames. Confirm that the last two forwarded addresses are the observed client and the edge itself. Set `MCP_OAUTH_AS_LB_IPS` to a comma-separated list of those verified edge addresses under the same approval. This list is independent of the discovery setting. A forwarded header alone cannot establish the ingress restriction.
3. Coordinate the opt-in `MCP_OAUTH_AS_ADMISSION_ENABLED=1` across web instances. Use a single serving cohort. Drain the old cohort and allow up to 600 seconds for outstanding forms, or require users to restart consent. Old and new signatures are deliberately incompatible. Mixed instances can reject legitimate forms and older instances can still serve legacy forms without the new controls.
4. With synthetic buyers verify approval, denial, sign-in return, guest continuity, account changes, concurrent decisions, access-token exchange, refresh and throttling. Compare aggregate 400, 401, 429 and 503 counts by route against the agreed baseline. Keep signed forms, cookies, codes, addresses, identifiers and request bodies out of operational logs. Stop on any identity mismatch yielding a code, duplicate grant, unexpected throttling or sustained storage failure.
5. For rollback, suspend new consent traffic if continued use of legacy protections is unacceptable. Coordinate any separately approved switch reversal across the serving cohort. Require fresh forms at cutover. Leave the table intact until every record expires, up to one UTC day after writes stop. The optional [reverse migration](../db/migrations/down/347_mcp_oauth_admission_down.sql) refuses to drop a table with live entries. Existing grants and refresh tokens have their own lifecycle.

No production activation, migration or guest switch change is authorized by this document.
