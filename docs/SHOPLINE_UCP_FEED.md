# SHOPLINE UCP Feed pilot

This job consumes partner-provisioned snapshots for internal discovery. It uses a dedicated PostgreSQL database and does not enroll merchants, write public catalog rows, claim live stock or invoke checkout. A candidate needs the existing seller admission and live offer checks before customer use.

## Agreement to confirm with SHOPLINE

Obtain the sandbox Business Profile, exact HTTPS feed-list URL, CDN hostnames, market IDs, file formats, terms and polling policy. Request one Merchant Feed and one Product Feed sample, including the stable join field, how seller withdrawals are represented and the live lookup endpoint for the same product and variant IDs. The Merchant Feed extension in the example is synthetic. Its name, fields and serialization require confirmation.

The gateway branch adds a separate draft platform profile at `/.well-known/ucp-agent-feed`. Register its exact URL for feed access. The existing MCP buyer profile remains on UCP 2026-04-08. The platform declares common.feed and catalog.feed plus a REST binding. Only the publisher provides the endpoint. Confirm the draft version and registration with SHOPLINE before enablement.

## Configuration

- Start from `docs/shopline-feed.example.json`. Replace example hosts, IDs and fields. The configuration comes from a trusted operator. Use a distinct source ID for each partner/entitlement/configuration. A changed configuration requires a new source ID so old data cannot be reassigned. Retire the previous source under the agreed retention policy.
- Set `UCP_FEED_PROFILE_ENABLED=1` on the gateway and set the same `UCP_FEED_PROFILE_URL` on gateway and polling job. The gateway reads the existing public signing JWK and key ID. Provision the job's `UCP_AGENT_SIGNING_PRIVATE_KEY`, `UCP_AGENT_SIGNING_PUBLIC_JWK` and `UCP_AGENT_SIGNING_KEY_ID` via the runtime secret store. No private material belongs in a config file. The job requires `SHOPLINE_FEED_SYNC_ENABLED=1`.
- `discover` needs only source, business_profile, list_endpoint and agent_profile. It performs one signed inventory read and prints feed metadata without download links. Follow the advertised polling interval and Retry-After for subsequent operations. Use sync or watch for ongoing polling.
- Configure `file_hosts` with exact approved manifest/file hosts. One merchant feed can serve several market feeds. Merchant records use a configured Common Feed extension and a configured gzip JSONL format. Map string IDs and display names by dotted field paths. Bind each selected catalog to either a fixed merchant_id or a merchant_field on Product. A dynamic binding requires a Merchant Feed. For individual merchants without a Merchant Feed, omit merchant and bind each catalog explicitly.
- Use Python 3.11+, backend requirements and a persistent private PostgreSQL 17 database supplied via `SHOPLINE_FEED_DATABASE_URL`. Install `pyarrow==24.0.0` in the job image for Parquet. Run init once with schema creation privileges. Use a dedicated role with only schema usage, read/write on these three tables and temporary table privileges for polling. Connections need session affinity for advisory locks and staging.
- No schema migration runs at web startup. No scheduler, deployment, user-facing route for results or production grants are included. The controller owns activation.

## Job commands

From the backend root in a configured test environment, with the partner configuration in `$FEED_CONFIG`:

```sh
python -m jobs.shopline_feed discover "$FEED_CONFIG"
python -m jobs.shopline_feed init
python -m jobs.shopline_feed sync "$FEED_CONFIG"
python -m jobs.shopline_feed search shopline-sandbox "lip balm" --feed us-en --merchant merchant-1
```

For recurring reads schedule the one-shot sync command, or run `python -m jobs.shopline_feed watch "$FEED_CONFIG"` under a supervisor. A failed operation exits nonzero with a short error code. Poll timing and Retry-After persist for sync and watch. The source lock prevents overlapping jobs. Stop the job to suspend ingestion. Disable the separate profile flag to withdraw its declaration.

## Data and controls

The job validates the agent's live profile against its configured signing key before each poll. It discovers the feed endpoint from the Business Profile and requires an exact match with the approved endpoint. Only the feed-list GET includes signed agent headers. Manifest and file GETs are separate, with no cookies or forwarded agent credentials. All connections use public-address checks, pinned TLS and no redirects.

A full snapshot replaces only its previous feed after all selected files validate. The importer checks identity, format, context, timestamps, declared record type, SHA-256 digests when present and core Product/Variant fields. It preserves nested records and minor units. It stages data in temporary tables and atomically publishes into a market-scoped full-text index. A duplicate ID, bad row or incomplete download aborts publication. An authoritative feed withdrawal retires that feed. Removing a merchant hides unchanged products. Results include the snapshot time and `requires_live_check=true`.

The current pilot accepts base snapshots in gzip JSONL and Parquet. Supplemental overlays, delta streams, calendar-month intervals and unrecognized serialization are unsupported. Limits are 8 MiB per control document, 128 MiB per file, 1 GiB expanded per file and 4 MiB per JSON line. Confirm actual SHOPLINE file sizes. Use a resource-limited worker for external data. The field checks cover indexed data and do not implement every optional UCP extension.

## Offline verification

Set `SHOPLINE_FEED_TEST_DSN` only to a disposable PostgreSQL database named `shopline_feed_test`. Install the Parquet dependency to include its test. Run `python -m pytest -q tests/test_shopline_feed.py tests/test_ucp_request_signing.py tests/test_pinned_fetch.py`. The fixture generates temporary keys and uses reserved example hosts. Without the dedicated database, integration tests skip. No live credentials are needed.

References: [Common Feed](https://ucp.dev/draft/specification/common/feed/), [Catalog Feed](https://ucp.dev/draft/specification/shopping/catalog/feed/), [UCP signatures](https://ucp.dev/2026-04-08/specification/signatures/).
