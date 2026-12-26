# Agent discovery and purchase access

For a public catalog integration with no purchase access, see [self-service discovery](open-discovery.md). Its dedicated issuer does not enroll clients in this pilot.

## Upgrade defaults

When MCP_AGENT_ROLLOUT_JSON is **absent**, the existing ChatGPT registration keeps purchasing for verified signed-in buyers. Both services check the primary MCP_PURCHASE_CLIENT_ID and MCP_PURCHASE_AGENT_ID pairing. Ordinary supplemental OAuth registrations start with discovery access only. Reserved URL clients require their explicit URL mode even when the registry is absent. An agent name, platform label or a checkout token from another client cannot enable purchasing.

Direct partners keep their existing authentication and purchase checks when the setting is absent. This includes signed user references on legacy routes, owner-scoped selection and basket pages, and worker checks. No copy of the web agent list is needed on the worker. Agent status, rail eligibility, starter caps, gateway verification, seller exclusions, price and buyer consent continue to apply.

A **present** setting replaces those defaults. Before setting it in production, include every agent intended to continue purchasing. An empty array, blank value or malformed JSON never restores the upgrade defaults. Removing the setting restores those defaults, so use an explicit restrictive mode to pause an agent. Public distribution is a separate decision.

## Register a client

Follow [the confidential-client procedure](mcp_purchase_oauth.md) for each host and environment. Keep the current ChatGPT binding. Use a dedicated agent, confidential registration, exact host-supplied HTTPS callback, separate gateway key and separate OAuth secret for each new client. A direct integration partner can use its own agent key and verified federated buyer JWT. Do not issue shared credentials or trust client-supplied display names.

Keep MCP_PURCHASE_RESOURCE and MCP_PURCHASE_CLIENTS_JSON consistent on web and gateway. The gateway advertises pivota.checkout alone when purchase OAuth is enabled. Prefer pivota.discovery alone on the native resource for isolated review accounts. Hosts that take the advertised checkout scope can also use review mode. A current reviewer grant allows product lookup only. A checkout-scoped owner may still poll an existing purchase by ID, even after access expires. Do not reuse a reviewer or public registration for purchasing. Existing checkout authorizations can still use their configured audiences. Hosted purchase calls independently require the native audience, matching agent, issuer, client and subject. A checkout scope alone cannot open a purchase.

## Rollout and grants

- Set MCP_AGENT_ROLLOUT_JSON consistently on web, worker and gateway. Each row is [agent_id, platform, mode, requests_per_minute]. The gateway enforces the configured 1–600 rpm per verified buyer, agent and instance. The backend validates the format. An omitted agent has no additional cap. Allow up to 65 unique agents and 32 KiB of UTF-8 JSON. Use the platform identifiers in services/agent_rollout.py. Use custom for an approved integration without its own code.
- Use `pilot_open` for all verified signed-in buyers of one approved agent. A hosted purchase needs the native checkout scope and an active client binding. Explicit open access on direct routes requires verified issuer and subject claims. Guest subjects and agent keys alone cannot buy. Per-buyer pilot grants, including negative rows, do not apply in this mode. Use `pilot` to limit purchasing to individual buyers.
- Use `pilot` for a current positive per-buyer grant, `review` for expiring reviewer reads, `discovery` for reads without purchasing and `off` to stop new operations. Authenticated owners can still recover existing purchases. A duplicate or malformed named row disables that agent. An unreadable or oversized registry disables new purchases. Omitted agents cannot purchase in production. Unlisted sandbox direct clients retain their existing test routes with a valid list.
- For example, the following fictional registry keeps one open registration and restricts another to individual grants.

~~~json
[["agent_a","chatgpt","pilot_open",60],["agent_b","custom","pilot",30]]
~~~

- MCP_PILOT_BUYERS_JSON and MCP_REVIEWERS_JSON are independent secret bindings on web and gateway. For grant-restricted agents the basket worker also needs the pilot binding before opening a store. It still checks existing store outcomes after revocation. Each secret is an array of [digest, issued_at, expires_at, boolean decision] rows. Times are integer Unix seconds, inclusive at issue and exclusive at expiry. Reissue pre-release three-field grants. Both compiler and runtime cap pilot grants at 30 days and reviewer grants at seven days.
- Limit each secret to 350 rows and 32 KiB, whichever comes first. Invalid or oversized lists grant nothing. Within a readable list, malformed, expired and missing entries grant nothing. A repeated buyer, reviewer or stored owner digest blocks every row sharing that digest, even if one copy is malformed. Unrelated grants remain active. Monitor validation errors and renew approved grants before expiration. Replace superseded entries by digest. Remove test accounts and grants after review.

Use python3 scripts/agent_access_grant.py with one JSON array on protected standard input. It prints a single setting fragment. The examples are fictitious. Supply a current expiry within the permitted lifetime. Do not include JWTs, passkeys, card numbers or provider free text. Keep output out of tickets and source control.

~~~json
["pilot",["agent_a","https://issuer.example","mcpc_client_a","subject-a"],1800000000,true]
~~~

Use review for reviewer grants and direct in the client slot for partner JWTs. The digest is SHA-256 of compact UTF-8 JSON [purpose, agent, issuer, client, subject] with buyer-v1 or review-v1 as the purpose.

For a direct buyer who needs selection or basket pages, append the server-resolved 64-character lowercase agent_user_ref_hash as a fifth compiler input. Verify it belongs to the same agent and buyer. The compiler appends a digest of [owner-v1, agent, agent_user_ref_hash]. Page actions use the stored owner and the same decision and expiry. Creation additionally matches the authenticated buyer. Omit this field for OAuth and for direct grants that do not need these pages.

## Payment responses

The provider decides card eligibility. There is no local per-card approval list or migration for this change. With the picker and consent enabled, a disabled saved method or a confirmed pre-authorization refusal returns to card choice. The buyer must confirm a different method or explicitly ask to add a card. The refused card cannot be confirmed again on that step. A purchase without a usable picker ends safely without an automatic retry.

Keep the action and code pairs in _CARD_REFUSALS empty until the provider confirms an exact structured response guarantees that no token was created or order accepted. Never infer a refusal from prose, a generic error or a status number. Unparseable token responses go through reconciliation. The worker never resends an unseen token request. Uncertain order submissions use the existing read-back path. A later authorization or checkout failure never reopens this picker.

## Planned cutover

1. Confirm owner approval for each step, no open purchases, matching PR heads, green CI and independent controller review. Use only reviewed PRs merged into main and the workflows triggered by those merges. This upgrade requires no new settings. Verify the existing resource, primary pairing and agent credentials on both services.
2. Inventory direct access privately before enabling an explicit registry. Include A2A_RAIL_PILOT_AGENT_IDS, REAP_AGENTIC_PILOT_SCOPE, and the approved production rows in agent_purchase_access when AGENT_PURCHASE_ACCESS_READ_ENABLED is active. Dynamic storefronts require A2A admission and either AGENPAZ_DYNAMIC_PURCHASE_AGENT_IDS or table approval. Check signed claim support before moving legacy direct partners to an explicit mode. Keep the same registry on web, worker and gateway. Add grants for restricted buyers and reviewers before switching modes.
3. Verify the picker and consent settings. Deploy backend then gateway in immediate succession with separate approval. The updated gateway handles a disabled card on the buyer page. Check serving versions, traffic, errors, signed-in discovery and purchase preparation without starting a purchase. Use fixtures for provider tests. Never retry an unresolved payment as a release check.
4. For ordinary registrations, pause new attempts using discovery or off, or remove the grant for a buyer in pilot mode. Off preserves checkout-scoped owner polling for ordinary clients. For URL pilots, keep the mode and revoke the buyer grant as described below. The gateway denies cached starts after revocation. Recover through get_order. The backend still answers authenticated same-key retries read-only. Roll back through a reviewed PR.

## Optional product link pilot

These registrations are private and disabled by default. The platform labels `chatgpt`, `claude`, `gemini`, `grok`, `muse`, `chance`, `copilot` (Copilot Studio), `perplexity` and `custom` identify channels. They confer no permissions or evidence of host support. Use a dedicated agent for each channel. Keep existing primary and direct registrations intact. Changing an absent rollout registry to an explicit list changes defaults for omitted agents. Inventory and review all existing clients before considering that change.

For a new native URL pilot, independently confirm the host supports confidential credentials, an exact registered HTTPS redirect, S256 and resource indicators. Check the host-supplied callback offline using placeholders like these.

~~~sh
python scripts/agent_oauth_client.py provision --url-pilot --agent-id agent_example \
  --redirect-uri https://host.example/callback --client-name Host --registered-by operator
~~~

This checks one exact HTTPS callback against the runtime policy without reading a secret or connecting to the database. It cannot verify domain ownership or host approval. Compare the full URI to the host's verified value before any separately authorized provisioning. Never include a password or key in a callback.

* After approval, follow the existing confidential provisioning procedure with `--url-pilot`. This creates a dedicated `mcpc_url_` ID with 32 lowercase hex digits using the existing database tables. For an existing agent this requires a supplemental mapping. New dedicated agents use the isolated registry below. Both require an active confidential registration and `url_pilot` mode. Never set it as the primary client or repoint it. Rotate by provisioning a separate registration. Removing the mapping, disabling the registration or changing the mode stops grant issuance, refresh and owner access for a reserved ID. To pause new attempts while preserving receipts, remove the buyer grant and retain the registration, mode and credentials.
* A URL OAuth grant covers only `pivota.checkout` on the exact native purchase resource. Require the explicit scope at authorization and an exact HTTPS origin with path `/mcp`. Code and refresh exchanges may omit redundant resource and scope fields. A supplied value must match exactly. The server rechecks the registration and grant before consuming the code or rotating a refresh token. Ordinary clients already configured for URL mode also receive these checks while in URL mode.
* For a confidential OAuth client, use mode `url_pilot`, the registered issuer and client, and checkout scope. Verify the active issuer binding and the agent API key separately.
* For a partner server use mode `url_partner` and a registered per-agent federated issuer. Require the agent API key and a buyer JWT whose normalized user reference is exactly the issuer followed by a colon and the subject. Use a stable, unpadded, non-guest subject without an issuer prefix. Every signed user reference alias must match the subject or its issuer-qualified form, including lower-priority aliases. The global issuer cannot stand in for this binding.
* Compile a grant by passing `["url", [agent, issuer, client, subject], expires_unix_seconds, true]` privately to `python scripts/agent_access_grant.py` on stdin. For partner tokens use the literal string `direct` as client. Merge the four-field row into the private `MCP_URL_PILOT_BUYERS_JSON` on gateway and web. The purpose is `url-buyer-v1`. Maximum lifetime is 30 days. Use the shortest feasible window. No owner digest, general pilot, guest, review or search grant substitutes for this grant.

The gateway uses the exact channel mode as the internal item_source for product reads, preparation and creation. Old request models reject both values. The backend only normalizes it to cart_link for the matching registration, before the usual validations and owner-scoped key lookup. Fresh attempts require gateway identity, the guest-browser policy header, a verified agent key, US shipping capture, one chosen variant, verified USD price and hosted terms. The internal A2A routing policy conveys no buyer payment choice. Buyer contact, acceptance and payment stay on the hosted page. No new worker, schema, provider or payment retry behavior is introduced.

Deploy with no setting changes. Require independent authorization for each channel after both revisions serve, caller limits are enforced and hosted shipping, consent, owner reads, price checks, seller rules and reconciliation have been tested. Revoke new access by removing the specific grant on both services. Keep the registration and owner credentials while receipts need servicing. A known ID remains owner-scoped. If a start response was lost, recover only the identical request and key while authorized. Escalate unresolved outcomes for reconciliation before any new attempt. Revocation does not cancel an existing order.

## Isolated product-link onboarding

Use this path for **new** private channels. Preserve the existing primary, supplemental and direct configuration exactly. In particular, leave an absent `MCP_AGENT_ROLLOUT_JSON` absent. No global cutover, grants, rail admission or production changes accompany deployment.

1. Verify both serving revisions support isolated identities. Confirm the backend uses PostgreSQL and the active `api_keys` table. Provisioning refuses legacy plaintext and alternative key tables. An offline input check is available with `python scripts/provision_url_pilot_agent.py --channel oauth --name Host`. Use `direct` for a server partner. Without `--apply` the script reads no secret or database.
2. Only after separate operator approval, mount a unique externally generated `URL_PILOT_AGENT_API_KEY` in the secure provisioning job. Its format is `ak_live_` and 64 lowercase hex digits. Keep this key separate from service credentials and OAuth secrets. The approved job adds `--apply` and returns only the new agent identifier. It writes a redacted marker and a domain-separated digest in one transaction. Ordinary key lookups, including those on older revisions, cannot use that digest. There is no portal account. Provision a replacement agent for rotation. Ordinary key creation, reset and rotation are refused.
3. OAuth channels use a generated `agent_url_o_` identifier and the confidential `--url-pilot` procedure above. Bind the agent key to the approved private gateway slot. Direct channels use a generated `agent_url_d_` identifier and a dedicated federated issuer. Each suffix is 16 lowercase hex digits. Keep both types out of the primary, supplemental and global registries. Existing agents cannot be converted.
4. Obtain independent review of rail admission, merchant policy, starter caps, gateway quotas, approved buyer grants and host sign-in before activation. The new agent has no portal merchant list. Existing purchase checks including merchant exclusions and price, shipping and consent safeguards still apply. Registry membership alone never satisfies rail admission or a buyer grant.
5. After approval, supply the same protected `MCP_URL_PILOT_REGISTRY_JSON` to backend web and gateway. Its value is an array of rows shaped `[agent, platform, mode, rpm, client, slot]`. OAuth uses `url_pilot`, any listed platform except `chance`, a reserved URL client and a slot matching `[A-Z][A-Z0-9_]{0,31}`. Direct uses `url_partner`, either `chance` or `custom`, and two JSON nulls. Use whole-number RPM from 1 to 600. The gateway enforces the per-buyer cap. The backend keeps its agent-level limits. No more than 32 rows or 32 KiB. Duplicate identities, client or slot collisions, or malformed rows disable this registry only. Missing entries cannot inherit legacy purchase access.

Only the gateway may use a dedicated key. Each product read, prepare, create and known-receipt request needs the purchase channel's verified OIDC identity, a single API key and exactly one matching buyer assertion. The two POST endpoints retain the guest-browser policy header. Direct introspection additionally requires one `X-Pivota-URL-Pilot-Version: 1` header on the existing internal-key-protected endpoint. Only a live direct registration returns `url_pilot_key`. OAuth keys cannot authenticate by introspection.

For a pause, revoke the affected buyer grant. Keep the registration and credentials while owners need receipts. Removing a binding or key stops owner recovery too. Dedicated agents cannot enumerate receipts, create selections or baskets, or open stores through basket workers. Reconcile in-flight purchases through the existing worker and owner flows. Never retry an unknown payment. Before rolling back to software without URL client protections, retire dedicated credentials and review outstanding sign-ins and receipts with the controller.
