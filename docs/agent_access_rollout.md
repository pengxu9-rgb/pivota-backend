# Agent discovery and private purchase access

The production unified and legacy Reap purchase routes, selection approvals and basket preparation require an approved buyer. Check the existing ChatGPT pilot and all direct callers before merging. With no configuration, new production attempts are unavailable. Removing a grant preserves authenticated owner recovery and does not terminate an existing purchase. Public distribution is a separate decision.

## Register a client

Follow [the confidential-client procedure](mcp_purchase_oauth.md) for each host and environment. Keep the current ChatGPT binding. Use a dedicated agent, confidential registration, exact host-supplied HTTPS callback, separate gateway key and separate OAuth secret for each new client. A direct integration partner can use its own agent key and verified federated buyer JWT. Do not issue shared credentials or trust client-supplied display names.

Keep MCP_PURCHASE_RESOURCE and MCP_PURCHASE_CLIENTS_JSON consistent on web and gateway. The gateway advertises pivota.checkout alone when purchase OAuth is enabled. Prefer pivota.discovery alone on the native resource for isolated review accounts. Hosts that take the advertised checkout scope can also use review mode. A current reviewer grant allows product lookup only. A checkout-scoped owner may still poll an existing purchase by ID, even after access expires. Do not reuse a reviewer or public registration for purchasing. Existing checkout authorizations can still use their configured audiences. Hosted purchase calls independently require the native audience, matching agent, issuer, client and subject. A checkout scope alone cannot open a purchase.

## Rollout and grants

- Set MCP_AGENT_ROLLOUT_JSON consistently on web, worker and gateway. Each row is [agent_id, platform, mode, requests_per_minute]. The gateway enforces the configured 1–600 rpm per verified buyer, agent and instance. The backend validates the format. An omitted agent has no additional cap. Allow up to 65 unique agents and 32 KiB of UTF-8 JSON. Use the platform identifiers in services/agent_rollout.py. Use custom for an approved integration without its own code.
- Modes are off, review, discovery and pilot. Only pilot may purchase. Backend product reads continue for omitted agents or an invalid purchase list. Off stops product reads for that agent. Review requires a current reviewer grant. A malformed or duplicate named entry disables only that agent. An unreadable or oversized registry disables all new purchases. Unlisted nonproduction direct clients keep their existing test routes when the list is valid or absent. Hosted OAuth always checks the pilot grant.
- MCP_PILOT_BUYERS_JSON and MCP_REVIEWERS_JSON are independent secret bindings on web and gateway. The basket worker also needs the pilot binding before opening any approved store. It still checks existing store outcomes after revocation. Each secret is an array of [digest, issued_at, expires_at, boolean decision] rows. Times are integer Unix seconds, inclusive at issue and exclusive at expiry. Reissue pre-release three-field grants. Both compiler and runtime cap pilot grants at 30 days and reviewer grants at seven days.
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

1. Obtain owner approval separately for each step. Confirm no open purchases, matching PR heads, green CI and independent controller review. Arrange settings first through reviewed PRs and the deployment workflow triggered by merging into main. Without the settings, either code change suspends new purchases by the existing pilot.
2. Preserve the active pilot registration, its exact buyer grants and consistent resource and client settings. Verify serving settings privately, including worker grants for basket placement. Check the renewal owner and alert before expiry. Verify existing picker and consent settings on both sides before relying on card reselection.
3. With separate authorization, verify the backend release first and then the gateway. Check revisions, traffic, errors, signed-in discovery, buyer isolation, seller exclusions, price, consent and recovery. Use fixtures for provider tests. Never retry an unresolved payment as a release check.
4. To pause new attempts, remove grants or use discovery. Off preserves checkout-scoped owner polling. The gateway denies cached starts after revocation. Recover through get_order. The backend still answers authenticated same-key retries read-only. Roll back through a reviewed PR.
