# Agent discovery and private purchase access

The production unified and legacy Reap purchase routes, selection approvals and basket preparation require an approved buyer. Check the existing ChatGPT pilot and all direct callers before merging. With no configuration, new production attempts are unavailable. Removing a grant preserves authenticated owner recovery and does not terminate an existing purchase. Public distribution is a separate decision.

## Register a client

Follow [the confidential-client procedure](mcp_purchase_oauth.md) for each host and environment. Keep the current ChatGPT binding. Use a dedicated agent, confidential registration, exact host-supplied HTTPS callback, separate gateway key and separate OAuth secret for each new client. A direct partner such as Chance.ai can use its own agent key and verified federated buyer JWT. Do not issue shared credentials or trust client-supplied display names.

Keep MCP_PURCHASE_RESOURCE and MCP_PURCHASE_CLIENTS_JSON consistent on web and gateway. The gateway advertises pivota.checkout alone when purchase OAuth is enabled. For an isolated reviewer or discovery registration explicitly request pivota.discovery alone on the native resource. Check that the host can request it separately before onboarding. Do not reuse a reviewer or public registration for purchasing. Existing checkout authorizations can still use their configured audiences. Hosted purchase calls independently require the native audience, matching agent, issuer, client and subject. A checkout scope alone cannot open a purchase.

## Rollout and grants

- Set MCP_AGENT_ROLLOUT_JSON consistently on web and gateway. Each row is [agent_id, platform, mode, requests_per_minute]. The gateway enforces the configured 1–600 rpm per instance across the agent's users. The backend validates the format. An omitted agent has no additional cap. Allow up to 65 unique agents and 32 KiB of UTF-8 JSON. Platforms are chatgpt, claude, grok, gemini, muse, chance and custom.
- Modes are off, review, discovery and pilot. Only pilot may purchase. Backend product reads continue for omitted agents or an invalid purchase list. Off stops product reads for that agent. Review requires a current reviewer grant. Invalid rollout data disables new purchases. Unlisted nonproduction direct clients keep their existing test routes when the list is valid or absent. Hosted OAuth always checks the pilot grant.
- MCP_PILOT_BUYERS_JSON and MCP_REVIEWERS_JSON are independent secret bindings on web and gateway. The worker uses AGENPAZ_VIC_EVIDENCE_JSON for marked purchases and never infers enrollment from the current rollout. Each secret is an array of [digest, issued_at, expires_at, boolean decision] rows. Times are integer Unix seconds, inclusive at issue and exclusive at expiry. Reissue pre-release three-field grants. Both compiler and runtime cap pilot grants at 30 days, reviewers at seven days and card evidence at one day.
- Limit each secret to 350 unique rows and 32 KiB, whichever comes first. Invalid or oversized lists, duplicate digests, missing and expired entries grant nothing. Monitor validation errors and renew approved grants before expiration. Replace superseded entries by digest. Remove test accounts and grants after review.

Use python3 scripts/agent_access_grant.py with one JSON array on protected standard input. It prints a single setting fragment. The examples are fictitious. Supply a current expiry within the permitted lifetime. Do not include JWTs, passkeys, card numbers or provider free text. Keep output out of tickets and source control.

~~~json
["pilot",["agent_a","https://issuer.example","mcpc_client_a","subject-a"],1800000000,true]
~~~

Use review for reviewer grants and direct in the client slot for partner JWTs. The digest is SHA-256 of compact UTF-8 JSON [purpose, agent, issuer, client, subject] with buyer-v1 or review-v1 as the purpose.

For a direct buyer who needs selection or basket pages, append the server-resolved 64-character lowercase agent_user_ref_hash as a fifth compiler input. Verify it belongs to the same agent and buyer. The compiler appends a digest of [owner-v1, agent, agent_user_ref_hash]. Page actions use the stored owner and the same decision and expiry. Creation additionally matches the authenticated buyer. Omit this field for OAuth and for direct grants that do not need these pages.

~~~json
["vic",["agent_a","opaque-member","opaque-payment-method"],1800000000,false]
~~~

The card digest uses [vic-v1, agent, member, method]. Import only authenticated provider evidence. There is no automated provider lookup here. Missing evidence means unknown. False means confirmed ineligibility. Both prevent a marked purchase's first non-UnionPay token request or VIC order submission. Reusable limits cannot attest to their funding method, so marked purchases return to card choice before a new draw. Pending writes still reconcile. Never retry an unresolved payment based on provider text.

## Release sequence

1. Verify the new heads, CI, no open purchases and existing pilot registrations. Get separate approval for settings and migration. Use only reviewed PRs merged into main and the deployment workflow they trigger. Keep new admissions paused until schema and worker checks pass. If pilot continuity is required, coordinate the cutover with the controller before merge.
2. Verify the worker understands the marker. Migration 337 is disabled at startup. Include its gated application through the approved release process before allowing new pilot purchases. Check that public.a2a_rail_purchases.vic_evidence_required is nullable boolean without a default. Missing schema rolls back pilot purchase creation. Only new pilot A2A rows set the marker, in the creation transaction. No backfill. Never downgrade the worker while marked purchases can still advance. The down migration refuses if any marker exists.
3. Verify the web and gateway settings and secret bindings. Refresh signed-in discovery on each host. Test an approved fixture and a denied buyer in isolation, including expiry, seller exclusions, live price, consent offer and buyer-only acceptance. Confirm owner recovery and changed-body conflicts after grant removal. Use no live payment as a release check.
4. Review serving revisions, traffic and errors. To pause purchases remove grants or use discovery. Off preserves checkout-scoped owner polling. The gateway denies cached start calls after revocation. Recover through get_order. The backend still answers authenticated same-key retries read-only. Keep pending writes in reconciliation. Roll back through a reviewed PR.
