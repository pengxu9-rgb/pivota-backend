# Held Purchase Poll Backoff (`HELD_PURCHASE_POLL_AFTER_SECONDS`)

## Problem

When an A2A or Reap non-terminal purchase enters a human-only operator hold (`needs_reconciliation(rail, row) == True`), `services/payment_orchestration/purchase_reconciliation.py:poll_only` strips action fields and sets `reconciliation_required: true` and `retry_allowed: false`, but leaves `poll_after_seconds` at the state's active cadence (`5` or `15` seconds). At `5` seconds per poll, each held order induces `12` requests/minute indefinitely, consuming partner rate-limit quota.

## Configuration

| Env var | Default | Valid range | Behavior |
|---|---|---|---|
| `HELD_PURCHASE_POLL_AFTER_SECONDS` | Unset (disabled) | ASCII integer in `[60, 3600]` | Read per call in `poll_only`. When unset, empty, `0`, `off`, `false`, `no`, non-integer, or outside `[60, 3600]`, disabled (`None`) and responses are byte-identical to prior behavior. |

Example activation value: `HELD_PURCHASE_POLL_AFTER_SECONDS=600` (10 minutes).

## Semantics & Safety Invariants

- Applied only in `poll_only(view, held=True)` (covers A2A `a2a_purchase_view.build_view`, Reap `routes/agent_commerce_reap._owner_public_body`, unified `pp_*` envelopes in `purchase_view.unified_body`, and held stored-action rechecks in `recheck_stored_action`).
- Raises any non-`None` finite numeric (non-boolean) `poll_after_seconds` strictly below `configured_seconds` on both the envelope and recursively on `detail` to `configured_seconds`, while leaving existing intervals `>= configured_seconds` (including fractional intervals such as `610.75`) untouched.
- Never sets `poll_after_seconds` when it is `None` or absent (terminal purchases remain `None`).
- Never changes `poll_after_seconds` when `poll_only(..., held=False)` runs (e.g., transient owner-read failure, missing parent, or moved state in `recheck_stored_action`).
- Never changes non-held purchases (including transient `placing_now` or Reap `create_in_flight`).
- Pure copy semantics: never mutates the input `view`, `detail`, or stored event dict.

## Rollout & Rollback

1. Deploy with `HELD_PURCHASE_POLL_AFTER_SECONDS` unset (no behavior change).
2. Enable in staging/production by setting `HELD_PURCHASE_POLL_AFTER_SECONDS=600` (no code change or migration required).
3. Roll back immediately by unsetting `HELD_PURCHASE_POLL_AFTER_SECONDS` or setting it to `off` / `0`.
