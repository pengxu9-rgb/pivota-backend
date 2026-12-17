# AgenPaz deferred checkout rehearsal

Run this before enabling HTML forms or private browser checkout. This rehearsal
uses local fixtures with no buyer, payment, credential, external store or
production setting. It covers the same resolver for every approved agent.
The product must still pass seller exclusions, exact item verification,
the agent grant, supported market and the buyer's consent flow.

## Backend fixtures

Use an isolated test environment with the repository's test dependencies and
a disposable test database. Leave `DATABASE_URL` unset for pytest's local SQLite
default. Run from the backend root.

```sh
python -m pytest -q tests/test_agenpaz_checkout_rehearsal.py \
  tests/test_agenpaz_cart.py tests/test_agenpaz_browser_cart.py
```

The rehearsal replaces seller and purchase records with fixture data and
intercepts storefront and private browser calls. It never calls a purchase
endpoint. For each of a SKU, a UUID and a leading-zero ID, check that

- HTML selection sends no add request. The worker re-reads the same page, sends
  one exact form and opens the portable checkout without the cart cookies.
- Only the explicit `cart[add][id]` add operation may POST to `/cart`. The ID
  must equal the offer SKU, and any `cart[add][quantity]` must equal one.
  A generic update, another action, a script inside the form or a price
  discrepancy must stop before a handoff.
- A JavaScript shell sends one private inspect request. Only the worker
  resolver sends an open request. A missing or different selector,
  conflicting cart evidence, login, cross-origin target or invalid receipt
  must fail. In particular, `135` cannot satisfy `000135`.

## Private renderer fixtures

In the gateway repository, use the locked Playwright and sandboxed Chromium
from its guest browser PR job. Run from the gateway root.

```sh
GUEST_BROWSER_TESTS=1 NODE_OPTIONS="--require=$PWD/tests/_support/netGuard.cjs" \
  node --test tests/guest_browser.node.test.cjs tests/guest_browser_guards.node.test.cjs
```

Require zero failures and zero skips. The tests intercept every storefront
response. They check a single hydrated product, one exact cart action, the
second clean browser context, cookie isolation, replay refusal and the
mock partner's one-time claim. The mock cannot certify a payment partner.

## Before any live test

Keep `AGENPAZ_GUEST_CART_ENABLED` and `AGENPAZ_BROWSER_CART_MODE` unset
through the compatibility release. Confirm 318 and 332 before 334. Migration
334 takes exclusive locks on both tables with a three-second lock timeout.
Verify `product_id` and `variant_id` are `VARCHAR(64) NOT NULL` on
`public.a2a_shopify_link_evidence` and nullable `VARCHAR(64)` on
`public.agenpaz_order_outcomes` before testing longer IDs. Do not rerun
318 or 332 after 334. Their original shape checks require VARCHAR(20).
Keep the wider columns if either table retains a longer identifier.
Confirm both serving web and worker revisions
support the same item binding. The gateway's guest browser flag enables
selector routing independently of the backend's cart modes.

For a separately approved test, use a controlled fixture storefront first.
Test one mode at a time. HTML requires `AGENPAZ_GUEST_CART_ENABLED=1` on
worker and web. Portable mode requires a private renderer, distinct inspect
and open credentials, a passing sandbox probe and
`AGENPAZ_BROWSER_CART_MODE=portable` on worker and web. Keep the open key on
the worker only among backend services. See the gateway's
[private renderer runbook](https://github.com/pengxu9-rgb/PIVOTA-Agent/blob/main/docs/guest-browser.md).
Partner mode requires separate certification and explicit activation.

Use only reviewed PRs merged into main and their merge-triggered workflows
for production changes. Confirm preview returns the expected identifier,
price, quantity and hosted consent version. Stop at preview unless the buyer
separately authorizes a purchase. Never retry an ambiguous add. A real
worker cart write can leave an abandoned merchant cart. If a test fails,
halt new admissions, drain existing writes with the matching worker and
renderer, then revert the activation through the same reviewed workflow.
