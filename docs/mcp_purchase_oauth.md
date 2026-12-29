# Native MCP purchases with hosted consent

Disabled by default. Each approved confidential client maps to its own pilot
agent and account-backed buyers on the native MCP resource. It covers
US product links with complete contact details, A2A only, and owner reads.
The OAuth grant authorizes connector access. It does not accept purchase terms.

See [agent access controls](agent_access_rollout.md) before rollout. With no rollout registry, the primary ChatGPT pair retains access and additional clients start in discovery. With an explicit registry, use `pilot_open` for all verified signed-in buyers of an approved agent or `pilot` for individual grants.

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

## Private US Shopify variant preview

This optional trial is off by default. Keep it off pending separate approval
for migration 345 after 318, compatible readers and workers, and confirmation
that no outstanding purchase depends on localized URL proof. The presence of
either private setting below blocks the broad mode and its localized proof
workers, even for an empty or malformed value. Preserve all existing evidence.

Only the original verified hosted buyer can receive a one-unit preview with an
explicit US variant. The reviewed activation requires the selected-link mode
`AGENPAZ_SHOPIFY_SELECTED_US_URL_ENABLED=preview` and both private settings.
Each holds a single `[[digest, issued, expires, true]]` row with integer Unix
seconds, a maximum duration of seven days and an exclusive expiry. Hashes are
lowercase SHA-256 hex over compact UTF-8 JSON arrays.

- `SHOPIFY_HOSTED_TRIAL_SCOPE_JSON` must match the gateway's independently
  pinned original enrollment. The search digest covers
  `["search-v1",agent,issuer,client,subject]`. The scope digest covers
  `["shopify-hosted-scope-v1",search_digest,issued,expires]` using the original
  search times as numbers. Do not derive this setting from a rotating tester list.
- `AGENPAZ_SHOPIFY_SELECTED_US_PREVIEW_GRANT_JSON` must fit entirely inside that
  original window. Its digest covers
  `["shopify-selected-us-preview-v1",agent,issuer,client,subject]`.
  Replacing either setting invalidates an in-flight preview. Revoking the
  original enrollment also requires withdrawing the private trial on both services.

Keep both values private. No purchase, payment, cart check, shared seller
approval or worker authorization follows from a preview. Ordinary seller
budgets and cooldowns still apply.

## Additional hosts

The original three settings remain in place for ChatGPT. Leave
`MCP_PURCHASE_CLIENTS_JSON` unset to keep only that client.

**Never add a previously used client ID to `MCP_PURCHASE_CLIENTS_JSON`, even
if the client is confidential.** Provision a fresh, dedicated confidential
registration before its first grant. Otherwise earlier account-backed grants
for that client could gain purchase access.

Use an approved non-service agent and the exact HTTPS callback displayed by
the host. Never trust a display name, share ChatGPT's credentials or put
credentials in the list. The example below uses **fictional** IDs.

```json
[
  ["mcpc_example1", "agent_example1", "GROK"],
  ["mcpc_example2", "agent_example2", "GEMINI"],
  ["mcpc_example3", "agent_example3", "MUSE"]
]
```

Each tuple contains the exact client ID, exact agent ID and public suffix of
the gateway's secret binding. Both services read the same list. The backend
never needs gateway keys. Each column must be unique across the list. The
legacy client and agent are reserved. IDs match `[A-Za-z0-9_-]{1,128}`, suffixes
match `[A-Z][A-Z0-9_]{0,31}`. The limit is 64 entries and 32768 UTF-8 bytes.
Malformed or ambiguous configuration disables all additional purchase mappings,
leaving ChatGPT independent. Ordinary OAuth access retains its own policy.

1. Roll out code through reviewed merges to main and the triggered workflows,
   backend first. No database migration or setting change is needed for this
   code release. Verify ChatGPT sign-in, discovery and prepare before activation.
2. Provision one approved client at a time. Confirm the agent is active.
   In production, an approved `agent_purchase_access` row (migration 333)
   satisfies both A2A and dynamic purchase eligibility when the backend has
   `AGENT_PURCHASE_ACCESS_READ_ENABLED=1` and a usable production snapshot.
   The independent overrides are `A2A_RAIL_PILOT_AGENT_IDS` for A2A and
   `AGENPAZ_DYNAMIC_PURCHASE_AGENT_IDS` for dynamic purchases. Without table
   approval, dynamic purchases require membership in both lists. Agent status,
   applicable caps and seller exclusions still apply.
   Use the normal reviewed configuration release process for both
   services. Mount only that agent's key in the gateway. Never pass API keys,
   client secrets or tokens through a prompt, PR or ticket.
3. Verify the host supports a confidential client, S256 PKCE, the exact resource
   and `pivota.checkout`. A discovered registration endpoint alone grants no
   purchase access. Keep unsupported hosts off. Require real signed-in
   `tools/list` and `prepare_purchase` on each host. Repeat with ChatGPT.
   A successful API call alone cannot certify a host. Stop before starting
   purchases, accepting terms or paying.
4. A consent form opened before this release may need to be reopened after
   rollout. The new form pins the signed-in account. Existing grants keep
   their client and owner. Refresh rotates once even on simultaneous retries.
   The owner reference includes issuer, client and buyer. A replacement
   client cannot read its predecessor's orders. Drain open purchases before
   planned rotation. For urgent removal disable the active registration first,
   then remove that row and its gateway key through the reviewed rollout.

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
