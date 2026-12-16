# Native MCP purchases with hosted consent

Disabled by default. This flow is scoped to a single registered confidential client,
one pilot agent and account-backed buyers on the native MCP resource. It covers
US product links with complete contact details, A2A only, and owner reads.
The OAuth grant authorizes connector access. It does not accept purchase terms.

## Rollout

1. Provision a dedicated non-service pilot agent and bind a confidential OAuth
   client using `scripts/agent_oauth_client.py provision` with the exact callback
   displayed by ChatGPT. The client must be registered at this deployment's
   issuer. Do not map by client name or trust an arbitrary dynamic registration.
2. Use the normal PR and merge workflow to roll out the backend and worker first.
   Verify the worker build includes the hosted consent guard. Keep the existing
   gateway-only policy, merchant eligibility, heartbeat, internal read, hosted
   consent and approval gates enabled. Apply migration 329 (hand-applied, gated) before
   admitting traffic; there is no startup heal on PostgreSQL.
3. Configure `MCP_PURCHASE_CLIENT_ID`, `MCP_PURCHASE_AGENT_ID` and
   `MCP_PURCHASE_RESOURCE=https://commerce.mcp.pivota.cc/mcp` on both services.
   The backend needs its own OAuth issuer, signing key, allowed resource and
   `MCP_OAUTH_AS_LOGIN_URL=https://api.pivota.cc/oauth/login`: the AS's own sign-in page, so the
   accounts cookie lands on the AS host where `/oauth/authorize` reads it. It follows `next` only
   to this AS's own authorize URL.
   Set `MCP_PURCHASE_OAUTH_ENABLED=1` on the backend before enabling the gateway.
   Keep the agent key and client secret in separate secret bindings. Do not
   log or expose the bearer token carried in `X-Pivota-Purchase-OAuth`.
4. Configure ChatGPT with the provisioned client, authorize as a signed-in
   account and refresh discovery. Verify both tools. Test a read-only US
   preparation and inspect the price, variant and hosted version before asking
   for buyer approval. Catalog quotes can be stored observations.

## Consent and recovery

Only a hosted preparation returns the offered terms version. Pass that version
unchanged on a new attempt. Stale offers fail before opening. The purchase stores
the offer separately and leaves both acceptance fields null. AgenPas issues its
own current terms and privacy offer and records the human decision separately.
A disabled consent gate parks new worker steps. The worker retains existing
pending-write reconciliation.

Pause new starts before disabling credentials. Keep identity bindings, worker,
consent and owner reads available while draining. Resolve uncertain creates with
the same body and key. Check the original owner and purchase before retrying.
The 30-minute link expiry does not close the ledger row. The A2A sweep considers
buyer deadlines, stale waits (default 24 hours) and an absolute pre-pay lifetime
(default 48 hours), excluding unsafe states such as unresolved writes. Verify the
terminal state and the deployment gate before considering cleanup complete.

Access tokens live one hour and are not checked against revocation. To cut a
client off at once, deactivate its agent binding (`scripts/agent_oauth_client.py disable`):
every purchase call then refuses, because the client no longer maps to the pilot agent.
