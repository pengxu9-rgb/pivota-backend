# Search publication ownership

The gateway drain alone reconciles `search_index` jobs. The general worker cannot claim or finish those rows, even after a lease expires. A missing receipt can mean that the external write completed. Preserve the original claim until the gateway reconciles the document and membership. Ordinary targets retain their existing claim checks and use the timezone-aware timestamp from migration 194.

## Configuration

The scheduler defaults to `SEARCH_INDEX_PUBLICATION_WORKER=false`. This change requires no new secrets in that mode. No job should be activated as part of merging this change.

A future, separately approved rollout needs the gateway drain with conditional writes, withdrawal handling and reconciliation. Before enabling the job, verify the following.

- Use a dedicated HTTPS writer origin and an index-scoped credential. The job mounts `CATALOG_SERVING_INDEX_WRITER_BASE_URL` and `CATALOG_SERVING_INDEX_WRITER_API_KEY` from their corresponding secrets. It must never reuse a reader credential.
- Set `CATALOG_SERVING_INDEX_NAME` explicitly to the intended concrete index. Validate the index and its grants independently. The scheduler enforces the name syntax and sets `CATALOG_SERVING_INDEX_DRAIN_ONLY=1` for the enabled job.
- Establish complete producer coverage for updates and withdrawals, catch up outstanding jobs and compare membership against authoritative listings. Verify repair of ambiguous receipts, missing data and tombstones on an isolated index. Monitor queue age, exhausted attempts, stale leases and read withdrawals.
- Keep serving traffic separate from publication. If publication stops, withhold stale reads and retain outstanding claims for reconciliation. Do not clear a claim merely to restart the queue.

The scheduler regression tests use a fake cloud CLI. PostgreSQL coverage exercises generic worker isolation and normal completions. Neither verifies the live secret bindings or the deployed gateway.
