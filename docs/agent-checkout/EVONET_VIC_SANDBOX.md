# Local Evonet VIC connection check

Pivota has approval to test reusable Visa in sandbox. A direct test confirmed token API access for a designated staging identity on the default store. Verify the wallet member and explicit provider mapping independently before using the adapter. Keep the service off. Do not apply 321 or 322, register another agent, change hosted variables or connect merchant checkout as part of this work.

## Read-only check

Run in a clean, local backend checkout with the test dependencies installed. Use a test member with synthetic data. Inject the dedicated key from the approved secret manager in the process environment. Do not put any key in chat, command arguments, source files or logs.

| Environment variable | Required for the probe |
| --- | --- |
| PIVOTA_ENV | `test` on an unmanaged machine |
| TEST_ALLOW_NETWORK | `1` |
| AGENPAS_VIC_SANDBOX_ENABLED | `1` |
| AGENPAS_VIC_SANDBOX_BASE_URL | `https://agent-testing.agenzo.com` exactly |
| AGENPAS_VIC_SANDBOX_API_KEY | Dedicated sandbox token-service key |
| AGENPAS_VIC_SANDBOX_MEMBER_ID | Known test member for this token-service registration |

Leave every payment, VIC issue, remediation and sandbox write flag unset. Use a dedicated process without wire debug logging or TLS key logging. The probe refuses these settings because HTTP library logs can expose challenge links or cookies before a redirect is rejected. No existing A2A or production credential is read as a fallback.

- `python -m scripts.ops.evonet_vic_sandbox_check` checks local configuration only. It exits 2 if unavailable.
- With the approved test identity, `python -m scripts.ops.evonet_vic_sandbox_check --check-member` sends one GET to the token service's member-filtered payment-methods list. Exit 0 means the list call was accepted, even for an empty result. Exit 1 means unverified. No response fields are printed. This check cannot prove VIC eligibility, card mapping, passkey behavior or payment success.

The origin pin matches the [Agenzo testing profile](https://github.com/CardInfoLink/agenzo-cli/blob/ca10079f4b42a9a7bfd0a3c2e10aa1eb4d74f52b/packages/cli-core/config/config-manager.ts#L17-L24) and the existing pinned sandbox origin. Requests use the [historical token API contract](https://github.com/CardInfoLink/agenzo-cli/tree/5b2e16a1f780ca62b9f0924000e09f34fa12514f/apps/token-cli/src) as a test hypothesis. Confirm these endpoints and the hosted passkey origin with Evonet. Never try another host or a live key on failure.

## Gated adapter

The transport has no application factory or inbound route. An explicit local test harness must inject it into EvonetVIC with a trusted broker. The sandbox requires an exact member, `AGENPAS_VIC_SANDBOX_METHOD_ID`, `AGENPAS_VIC_SANDBOX_MERCHANT`, `AGENPAS_VIC_SANDBOX_PROVIDER_ID` and `AGENPAS_PSA_REVIEW_AGENT_ID`. A dedicated `AGENPAS_VIC_SANDBOX_WRITES_ENABLED` gate controls all POSTs. The two issue gates still apply. A separate remediation gate permits only read or revoke when issuance is disabled. All default off.

See [the VIC contract](EVONET_VIC_CONTRACT.md) for the broker obligations. The sandbox additionally requires a durable, one-to-one journal. It must record a mapping independently from proof verification. Unknown or inconsistent results retain the hold. A lookup may only read the original token. Never repeat a write to discover an ID. The HTTP response is insufficient evidence of a passkey, an authorized draw, grant-wide revocation, a charge or an order. No live broker, vault, redirect or payment is implemented here.

## Explicit test store selection

Use an explicit configured provider ID by default. To exercise the designated sandbox account's default store, both the trusted route and `AGENPAS_VIC_SANDBOX_PROVIDER_ID` must specify the reserved marker `@default` and `AGENPAS_VIC_SANDBOX_ALLOW_DEFAULT_STORE` must be `1`. An empty ID never selects a store. The marker never leaves the adapter. The create request omits the provider field for that route only. A null provider echo conflicts with a named provider. A named echo conflicts with the default store. A missing echo proves no association.

Sandbox creates suppress email delivery because the operator opens the one-time passkey link directly. In separate tests the draw returned top-level usage `single` with `is_last=true` and `reusable` with the parameter omitted. The adapter accepts both labels only on a distinct draw token. Always bind future draws to the original grant in the vault. Neither label proves parentage, remaining capacity, expiry, eligibility or the right to reuse a credential.

## Pending authorization reads

The testing host can return PENDING without a challenge link when reading an existing authorization. Require a valid hosted link on the original create response. Only a status GET for the exact journaled create token may omit the field. Preserve the existing hold and challenge, including an unknown outcome after a lost reply. Never post again to obtain a new link. A pending read cannot issue a credential, extend the deadline or prove a passkey.

The sandbox status GET for a pending token can include a placeholder with empty credential fields and a TAVV label. Only the exact empty shape on a linkless pending create read is ignored. Active responses still reject TAVV. A token reference can contain a long numeric run inside a compact UUIDv4. The parser accepts that narrow shape only when no 13–19 digit substring passes the card checksum. Treat any other rejected reference as an unknown outcome and investigate without a second write.

The create response can omit the order, member and store echoes. Before handing a challenge to a tester, use a separate scoped GET to verify the original token, member, method, store and order. No write response or polling result substitutes for broker evidence.

Run `pytest -q tests/test_evonet_vic_sandbox.py tests/test_evonet_vic_sandbox_pending.py` and `pytest -q tests/test_evonet_vic_sandbox_postgres.py` with disposable databases. Tests replace the socket transport with an in-memory peer before configuring synthetic settings. No provider access is needed.
