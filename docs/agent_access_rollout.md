# Agent access and purchase pilot

This is a release contract for the unified AgenPaz prepare and create routes and the native MCP connector. Public distribution is a separate decision. Starting the code without configuration leaves signed-in registered clients with product discovery. **New purchases on the unified routes fail closed in deployed environments, including direct partners.** Inventory existing callers before merging. Do not deploy with an open purchase. Check existing unrelated rails and the effect of the worker controls during review.

## Register a client

Follow [the confidential-client procedure](mcp_purchase_oauth.md) for each approved host and environment. Use a fresh dedicated agent, confidential registration, exact host-supplied HTTPS redirect, separate gateway key and separate OAuth secret. Preserve the ChatGPT legacy binding. Server identity comes from the verified issuer, audience, active client registration and authenticated agent. A private Chance.ai integration can use its existing verified agent key and federated buyer JWT. Do not mint a public OAuth credential for a partner channel. No display names or wildcard grants.

Set the same MCP_PURCHASE_RESOURCE and MCP_PURCHASE_CLIENTS_JSON on web and gateway. Require pivota.discovery alone for a reviewer or public installation. It requires sign-in on a registered client. Request pivota.checkout separately for an approved pilot. A checkout token by itself authorizes no new purchase. Existing checkout-scoped owners may still read their own orders during a stop. A separate discovery registration must never be reused for purchasing.

## Operator controls

The release PR must arrange the following settings through the normal merge-triggered workflow. No setting changes are performed by these scripts.

- MCP_AGENT_ROLLOUT_JSON is shared by web, worker and gateway. Each row is [agent_id, platform, mode, requests_per_minute]. Platforms are chatgpt, claude, grok, gemini, muse, chance and custom. Modes are off, review, discovery and pilot. Limit each agent to 1–600 requests per minute. An absent list defaults to discovery. A malformed list disables access. Include each managed agent once. An omitted registration cannot purchase.
- MCP_PILOT_BUYERS_JSON and MCP_REVIEWERS_JSON are independent secret bindings on web and gateway. Their entries are [digest, UTC expiry in Unix seconds, boolean authorization]. Invalid lists, duplicate hashes, false, absent or expired evidence confer no grant. Registration mode review requires a current reviewer grant even to read. Create a separate test account through normal sign-in, use an isolated reviewer registration, and remove the grant and account after review.
- AGENPAZ_VIC_EVIDENCE_JSON is worker only. Accept only verified provider eligibility for the exact agent, member and payment method. Store a short-lived explicit positive or negative result. This is an operator import pending an authenticated provider integration. The existing payment response does not establish a per-card eligibility field. See [Visa Intelligent Commerce](https://developer.visa.com/docs/visa-intelligent-commerce). Never send card numbers, passkeys, provider free text or buyer JWTs to the compiler.

Use python3 scripts/agent_access_grant.py with a single JSON array on protected standard input. Example structures below use fake identities. Replace the expiry with a current future timestamp. The compiler caps pilot grants at 30 days, reviewer grants at seven days and card evidence at one day. It prints a single setting fragment. Merge by digest with existing grants in secret storage and remove superseded entries. Do not paste the output into tickets or source control.

~~~json
["pilot",["agent_a","https://issuer.example","mcpc_client_a","subject-a"],1800000000,true]
~~~

Use review instead of pilot with the reviewer identity. For a partner JWT set the third identity component to direct. The digest is SHA-256 of compact UTF-8 JSON [purpose, agent, issuer, client, subject], where purpose is buyer-v1 or review-v1.

~~~json
["vic",["agent_a","opaque-member","opaque-payment-method"],1800000000,false]
~~~

The card digest uses [vic-v1, agent, member, method]. A false decision means confirmed ineligibility. Missing evidence means unknown. Both stop a new VIC submit or token request before any such write. The separate UnionPay token flow retains its own payment contract. An existing unresolved write still follows reconciliation. Never resubmit based on free text. The worker guard affects deployed VIC submissions and non-UnionPay token setup, so check the worker population before rollout.

## Release checks

1. Test in an isolated environment. Refresh actual host discovery. Verify a reviewer can read a product and cannot call a cached purchase tool. Verify denial after expiry, agent isolation, emergency off, limits and owner reconciliation.
2. Check the pilot allowlist, consent offer, explicit seller exclusions, exact live price, idempotency, expiry and buyer-only acceptance. Never perform a real payment as a deployment check.
3. Controller reviews the backend first and the paired gateway second. Verify serving revisions, traffic, errors and settings after each merge-triggered deployment. Roll back by reviewed PR. To stop new purchases while preserving reads set discovery or remove pilot grants. For an incident set off, retain owner reads and check pending writes before credential rotation.
