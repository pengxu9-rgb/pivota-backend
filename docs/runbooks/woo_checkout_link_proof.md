# WooCommerce checkout-link proofs (daily job)

Writes `public.woo_checkout_link_proofs` (migration 315): for each of our mirrored products on a listed
WooCommerce store, whether the store's own checkout link (`/checkout-link/?products=<id>:1`, WooCommerce 10.0+)
puts that product on checkout at OUR price with a card to pay by. The A2A create's WooCommerce branch
(`routes/agent_commerce_woo_cart.py`, behind `A2A_WOO_CHECKOUT_LINK_ENABLED`) reads these rows and refuses a
missing, non-ELIGIBLE or older-than-48 h proof.

| Piece | Where |
|---|---|
| Job | `python -m jobs.woo_checkout_link_proof` (`--plan`, `--dry-run`, `--only HOST`) |
| Product id by slug (no side effect) | `services/woo_checkout_link_preflight.py`, `lookup_product_id` |
| The check (one guest cart) | `services/woo_checkout_link_preflight.py`, `preflight` |
| Storage | `db/woo_checkout_link_proofs.py` (`upsert_proof`, `fetch_proofs`, `table_present`) |
| Schema | `db/migrations/315_*`, applied by its kit BEFORE this job is armed |
| Provisioning | `infra/gcp/setup_woo_checkout_link_proof_job.sh` |

## Order

1. 315 applied by its kit (the job never builds the table; without it every mode, `--plan` and `--dry-run`
   included, exits 2 asking nobody).
2. Provision dark: `setup_woo_checkout_link_proof_job.sh <env> <tag> <stores>`.
3. `--plan` by hand (`gcloud run jobs execute woo-checkout-link-proof --args=-m,jobs.woo_checkout_link_proof,--plan`):
   lists each candidate product and why ours would be skipped. No store request, gate not needed.
4. Arm: the same script with `--enable` (gate true, trigger resumed). Only then the purchase flag, separately.

Web Bot Auth, as for the reap jobs (`docs/runbooks/crawl_identity.md`): `WEB_BOT_AUTH=on` in the caller's
environment signs every store request (refused unless `WEB_BOT_AUTH_PRIVATE_KEY` exists and `sa-worker` can read
it), `WEB_BOT_AUTH=off` removes signing, unset KEEPS what the job has (a re-run would otherwise wipe it).

## The egress rule

Run only from `pivota-crawl`, never from `worker`/`web`/the default subnet (the payment partners' allowlisted
NAT). Never from a laptop. Never an `audit_scheduler` entry. Inside the job: request starts ≥ 1.5 s apart across
every store, ≤ 3 stores in flight, ≤ 20 products ASKED per store (never-proven first, then the oldest proofs), the
store order turning by the day, a 20-minute budget checked per product (a product starts only with its worst case,
14 requests, left).

Every request also passes `services/crawl_politeness.py`, as the reap jobs' do: robots.txt for the exact URL, the
host's own interval and Crawl-delay, its Retry-After/backoff hold (waited ≤ 10 s, else not sent), and every answer
is fed back to its per-host backoff (no IP breaker is installed: a throttle already ends its store). Before a
product is asked, robots.txt must allow the product list, the cart and the checkout link (a common
`Disallow: /checkout` covers `/checkout-link/`). robots.txt groups are matched on our product token `PivotaAgent`
and our earlier name `PivotaBot` (every group naming either must allow; `*` only when none does), never on the
whole User-Agent. robots.txt is read
with the declared User-Agent, through the crawl transport (signed when signing is on), paced and counted with
the run's other requests. crawl_politeness caches robots.txt per process for an hour, so a run reads each host (and
its www sibling) once. A store whose own robots.txt is not read within 38 s is done for the run
(`STORE_ROBOTS_UNREAD`). A www sibling's robots.txt that hangs at a hop ends that request as a transport timeout
(20 s), is read again on the retry, and two such products end the store (`STORE_UNREADABLE`).

## What one product costs, and the side effect

Our own reads first (the loader's: row, seed, seller, the market's currency, our one price on the
`::canonical` sku). Then one Store API read (`/wp-json/wc/store/v1/products?slug=<page slug>`): only a
**simple** product goes on; any other type is written PRODUCT_TYPE_UNSUPPORTED. Then the preflight: product,
empty-cart payment methods, and the checkout link, which makes **one guest cart** on the store (our click id
`clk_wooproof_<UTC stamp>_<n>`, no buyer data, nothing ordered or paid). A product whose store price differs
from ours stops before the cart.

**What the store sees.** Each guest cart is a cart session the store keeps (WooCommerce: about 48 h). Anything on
the store that fires on add-to-cart (a plugin hook, a server-side ad pixel, an abandoned-cart tool) sees one
add-to-cart per proven product per day, up to 20 per store per day.

Caps: a result after the cart step is never retried. One retry per stage, 5 s later: a lookup or a preflight that
failed before the cart without a throttle (so up to two lookups and two preflights: at most six requests before
the cart, twelve with apex/www hops). A lookup saying the page names no product is asked twice too, and written only
when both answers are that same refusal. A store ends for the run on any throttle or challenge (no Retry-After is waited on), a robots.txt
refusal, a robots.txt not read in time, a request crawl_politeness held back, or two asked products in a row without a definite answer (a WAF's
plain 403, an outage). Its remaining products are counted (`STORE_THROTTLED`, `STORE_ROBOTS_DISALLOWED`,
`STORE_ROBOTS_UNREAD`, `STORE_HELD`, `STORE_UNREADABLE`) and get no request.

## What is written

A definite answer replaces the proof. An indefinite one (blocked, transport error, throttle, robots) writes
nothing: the old proof ages out of the 48 h window on its own. When the page's slug no longer names one product,
said the same way twice 5 s apart, and a proof exists, the proof is replaced by SLUG_NOT_FOUND / SLUG_AMBIGUOUS /
STORE_API_ABSENT under its old store id. STORE_API_ABSENT is only WordPress's own JSON `rest_no_route` 404: any
other 404 (a CDN or maintenance page) or a 410 is the store not answering. Nothing is deleted.

## Exit codes

`2` store list unreadable/empty or table absent (nothing asked) · `4` a write failed, a check raised, or a
store's products could not be read from our database · `3`
budget ran out · `1` more than a quarter of asked products indefinite · `0` otherwise or gate off.
