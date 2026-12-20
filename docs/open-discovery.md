# Self-service catalog discovery

An integrator can register an application and request access to the public catalog with a buyer's permission. No application-specific environment change is needed. This issuer grants only `pivota.discovery`. It cannot assign a marketplace agent, grant a restricted catalog or affiliate feed, retrieve order history, verify a purchase, create a cart or authorize payment. Existing private rollout rules continue to apply separately. See [agent discovery and purchase access](agent_access_rollout.md).

## Connecting an application

Use the gateway's `/.well-known/pivota-discovery` directory and follow the advertised resource metadata. These are example URLs for an enabled deployment.

1. Read `https://gateway.example/.well-known/oauth-protected-resource/discovery/mcp`. The exact resource in this example is `https://gateway.example/discovery/mcp`.
2. For issuer `https://auth.example/oauth/discovery`, read `https://auth.example/.well-known/oauth-authorization-server/oauth/discovery`. Confirm exact issuer equality. Use the advertised registration, authorization, token and JWKS endpoints. This is a distinct issuer with the existing authorization server's public signing keys.
3. POST JSON to `https://auth.example/oauth/discovery/register` with one to five exact HTTPS callbacks. Native local clients may use HTTP with a literal 127.0.0.1 or [::1] address and explicit port. A localhost hostname is rejected. The example registers a public PKCE client.

```json
{
  "client_name": "Catalog example",
  "redirect_uris": ["https://client.example/callback"],
  "token_endpoint_auth_method": "none",
  "grant_types": ["authorization_code", "refresh_token"],
  "response_types": ["code"],
  "scope": "pivota.discovery"
}
```

4. Save the returned `mcpd_` client ID. Confidential clients requesting `client_secret_basic` or `client_secret_post` receive their secret once. Keep it on the server. The dedicated registration endpoint defaults to discovery. The shared `/oauth/register` endpoint continues to register commerce clients, including when callers supply `pivota.discovery`.
5. Generate a fresh state and S256 PKCE pair. Open the advertised `/oauth/authorize` with `response_type=code`, the client ID, exact callback, state, `code_challenge`, `code_challenge_method=S256`, `scope=pivota.discovery` and the exact `resource`. The buyer signs in and chooses whether to approve. Check the returned state and issuer. Stop on a denial.
6. POST a form to the advertised `/oauth/token` with `grant_type=authorization_code`, code, client ID, redirect URI, verifier and resource. Use the registered client authentication method. Send the access token only to the exact discovery resource in the Authorization bearer header. Never send buyer tokens to stores. Refresh with the rotated token and `grant_type=refresh_token` at the same token endpoint. Codes and refresh tokens are single-use.

The access token lasts 900 seconds. It exposes an opaque subject shared across the buyer's approved discovery applications so re-registering cannot multiply a buyer's quota. Applications can correlate this pseudonym across discovery clients. The consent page explains this before approval. Keep the AS request secret stable across revisions. A rotation changes the pseudonym on subsequent issuance, including refresh.

## Buyer control

Signed-in buyers can open `/oauth/discovery/apps` on the issuer host to disconnect an app. The form binds a short-lived proof to the account, registration and current grant. Disconnecting stops pending codes and refreshes for that grant. Reconnecting creates a different handle. Already issued access tokens can remain usable for up to 15 minutes. The backend verifies current customer membership and non-guest status on issuance and renewal. The consent screen labels self-registered names unverified.

## Controller verification

- Keep `MCP_OPEN_DISCOVERY_ENABLED` absent during code rollout. The [339 migration](../db/migrations/339_mcp_open_discovery.sql.disabled) is hand-applied only and needs independent authorization. It adds client, grant and quota tables. Check that 339 is still available and verify the schema before any activation. The down migration refuses to discard an existing registration. No migration runs on service startup.
- Existing `MCP_OAUTH_AS_ENABLED=1`, a trusted HTTPS origin in `MCP_OAUTH_AS_ISSUER`, stable signing keys, request secret, working account login and the PostgreSQL OAuth store are required on web. The isolated registry uses `public.mcp_open_discovery_clients` for registrations. It reuses existing hash-only code and refresh ledgers, each bound to its client, grant and resource. No entry is created in either commerce client registry. Earlier revisions cannot resolve the new IDs as commerce clients.
- Confirm gateway limits, source exclusions, issuer pinning, client blocks and separate discovery path before inviting traffic. Only after approval set `MCP_OPEN_DISCOVERY_RESOURCE` to the same exact HTTPS URL on both sides and enable `MCP_OPEN_DISCOVERY_ENABLED=1`. Never add this URL to `MCP_OAUTH_AS_ALLOWED_RESOURCES` or use it as `MCP_PURCHASE_RESOURCE`. No rollout registry, buyer grant, purchase client, listing or feed setting needs to change. No worker setting is required.
- Verify metadata, code exchange, denied consent, account changes, disabled clients, refresh rotation, anonymous and authenticated throttling, an unchanged pilot checkout scope and refusal of a discovery token on private routes using isolated fixtures. Verify the deployed service ingress is restricted to internal and load-balancer traffic, no alternate public host bypasses it, and the trusted edge appends the observed client and its own address. Pin the verified edge forwarding addresses as a comma-separated `MCP_OPEN_DISCOVERY_LB_IPS` list on web during the separately approved activation. A missing or invalid list keeps deployed discovery closed. A forwarded header alone cannot establish trusted ingress. The legacy OAuth registry must already exist and contain no client with the reserved `mcpd_` prefix. Run the [read-only role check](../scripts/ops/open_discovery_preflight.sql) with the web service database identity. A collision stops activation. The discovery metadata endpoint returns 503 on a missing schema or registry failure.
- For emergency suspension, block the client at the gateway using `MCP_OPEN_DISCOVERY_BLOCKED_CLIENT_IDS`, then set `disabled_at` on its exact registration under normal change control. Authorization, code exchange and refresh require an active client. Issued and already in-flight tokens can remain valid until expiry without the gateway block. For complete rollback disable gateway access first and then backend issuance, retaining registration records. Do not remove or reassign pilot registrations.

## Monitoring registration

The process admits at most three simultaneous registration attempts, 120 validated attempts per process minute and ten per origin minute. PostgreSQL serializes successful registrations across web instances. Its fixed windows permit five per edge address per minute and 50 per address per UTC day, 60 total per minute and 5,000 per UTC day. IPv6 shares limits across each /48. Invalid metadata cannot consume the shared admission capacity. The origin counter stores a keyed digest and expired origin rows are removed on the next admitted minute after their respective window expires. Do not lower the global protections to accommodate one integrator. Individual requests can receive HTTP 429 with Retry-After or 503 when the registry is unavailable. Never turn a failed discovery registration into a commerce client.

Aggregate the `mcp_open_discovery` log events by operation and outcome. Registration emits `created`, `limited_local`, `limited_origin`, `limited_origin_day`, `limited_minute`, `limited_day`, `invalid_request` and `unavailable`. Authorization records approvals and denials. Token exchanges record issuances, rotations and rejections. No registration metadata, client identifier, subject, redirect, secret, code or token belongs in these labels. Investigate sustained throttling, sudden issuance growth or any registry outage before increasing quotas. Gateway tool-call telemetry and search limits are independent.
