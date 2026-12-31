# `/agent/v2/commerce/purchases`: the rail-neutral purchase door

`routes/agent_commerce_purchases.py` implements this contract. The storage is
`db/agent_purchase_ledger.py` (migration 264); the shared state vocabulary is
`services/payment_orchestration/rails.py`.

**Payment orchestration.** One purchase id (`pp_…`) and one state vocabulary across payment
rails: Reap and the A2A token rail. The reads (`GET`) open nothing, advance nothing and call no
rail. `POST` (below, its own dial) opens a purchase on the rail the router picks; it too calls no
rail (the rail's worker does that later). Purchases can still be created directly through
`POST /agent/v2/commerce/reap/purchases` (docs/reap_agentic_routes.md).

**Dark by default.** While `AGENT_PURCHASE_LEDGER_ENABLED` is not one of `1/true/on/yes`, every
request answers 404 `not_available`, whatever its shape. The dial is read per request.

## Authentication

The same two headers as the Reap routes: `X-API-Key` (the agent) and `X-Agent-User-JWT` (the
buyer). Missing buyer: 401 `agent_user_required`. Every read is scoped to the agent **and** the
buyer, in SQL; another owner's purchase and a purchase that does not exist are the same 404
`purchase_not_found`.

Errors arrive in the app-wide envelope; read the reason at `detail.error`.

### Purchases are opened through the gateway (`AGENT_PURCHASE_GATEWAY_ONLY`)

Partners buy only through the MCP endpoint, via the gateway. `POST /agent/v2/commerce/purchases`,
its link preview `POST /agent/v2/commerce/purchases/prepare`, the buyer's delivery details `POST .../{purchase_id}/delivery-details`
(and the Reap routes that open or continue a purchase, docs/reap_agentic_routes.md) also require
the gateway's own Google-signed identity token in `X-Pivota-Gateway-Identity`, verified with the
purchase channel's own audience and service-account allow-list
(`AGENT_PURCHASE_GATEWAY_OIDC_AUDIENCE`, `AGENT_PURCHASE_GATEWAY_SERVICE_ACCOUNTS`;
`utils/purchase_gateway_channel.py`), after the agent is authenticated. The dial, read per request:

| `AGENT_PURCHASE_GATEWAY_ONLY` | effect |
|---|---|
| `off` (default; also any unknown value, with a WARNING) | nothing is checked |
| `shadow` | verified, one WARNING line per call (route, agent, credential class, verdict, dial; never a token, API key, body, idempotency key, purchase id, email or address); never refuses |
| `enforce` | no verified identity, or an unconfigured verifier: **403** `detail.error` `gateway_required` (`"purchases are made through the MCP endpoint"`) |

The refusal waits for the idempotency-key lookup: a same-key same-body retry of the caller's own
purchase still replays (and a changed body is still the `409 idempotency_conflict` naming it), so a
purchase opened directly before the dial moved is never stranded; the replay is the ordinary one (a
Reap original's replay records the consent again, as every Reap replay does) and opens nothing.
Everything else is the 403.
The link preview takes no key and writes nothing, so it has nothing to replay: without the
identity it is the 403 at once, before any catalog or store read.
Nothing is opened and nothing is remembered against the key. The reads (`GET`) and
`POST /agent/v2/commerce/reap/purchases/recover` are never behind this dial.

## `GET /agent/v2/commerce/purchases/{purchase_id}`

`purchase_id` is a `pp_<24 hex>` id, or a rail's own id: Reap `rp_<24 hex>` or A2A `ap_<24 hex>` (a
rail purchase without a parent yet gets its `pp_` id on this first read). Any other shape is 404 `purchase_not_found`,
decided before any database read.

```json
{
  "purchase_id": "pp_…",
  "rail": "reap",
  "executor": "rail_managed",
  "rail_purchase_id": "rp_…",
  "state": "awaiting_buyer_authorization",
  "rail_state": "awaiting_approval",
  "created_at": "2026-10-10T11:00:00+00:00",
  "totals": {"currency": "USD", "quoted_total_minor": 4650, "…": "…"},
  "poll_after_seconds": 30,
  "next_action": {
    "type": "open_url",
    "kind": "approval",
    "url": "https://…",
    "expires_at": "2026-10-10T11:15:00+00:00"
  },
  "detail": {"…": "the rail's own owner-facing body, byte for byte"}
}
```

- `state`: one of `routing`, `needs_payment_method`, `locking`, `awaiting_buyer_authorization`,
  `placing`, `completed`, `failed`, `refused`, `expired`. The last four are terminal.
- `rail_state`: the rail's own word for the same state; for Reap, see docs/reap_agentic_routes.md.
- `next_action`: present only while the buyer must act on a rail-hosted page AND the rail route
  still offers a valid URL (`kind` is `card_binding` or `approval`). Absent means there is
  nowhere to send the buyer: poll again. With the AgenPas consent gate on (below) and no consent yet
  for that step, it is `{"kind", "expires_at", "consent_required": true}` with NO `url` (and no
  `type`): the buyer must accept Pivota's terms on the AgenPas page first.
  On the A2A rail, while the worker waits for the buyer to confirm the paying card (the card choice, below), it is
  `{"kind": "card_choice", "expires_at"}` with no `url`: a step on Pivota's own AgenPas page (the gateway puts the
  buyer's AgenPas link in it). `detail.card_choice_required = {"expires_at"}` says the same.
- `order_reference`: present on `completed`; the merchant order reference from the rail.
- `store_support`: with `STORE_SUPPORT_CONTACT_READ_ENABLED` on (default off), on a `completed` order with no hold and no
  buyer step left: `{"email"?, "page_url"?, "source": "store_page", "checked_at"}`, how the buyer reaches the store that
  sold the order, from that store's own public pages (docs/runbooks/store_support_contacts.md). At least one of
  `email` and `page_url` is there. A store's first order may be read before its contact is known: read the purchase again
  when the buyer needs the store. No key means there is nothing to give: send the buyer to the store's order page and its
  confirmation email. On this read only: not in the list, the events or the internal read below.
- On an unresolved A2A or Reap hold, the response and its `detail` both carry
  `"reconciliation_required": true` and `"retry_allowed": false`. The purchase keeps its
  current state and id. There is no buyer action. Poll this purchase using
  `poll_after_seconds`. Do not start another purchase, switch payment method, or send
  the buyer to another checkout. A hold neither proves nor rules out a charge.
  Absence of these flags never authorizes a new attempt.
  A purchase whose order (A2A) or checkout (Reap) is being sent at that moment is not told as held: every purchase
  passes through this for some seconds. It reads `placing` with the code `checkout_placing`, or `locking` with
  `checkout_dispatch_state` `dispatch_started`. If that step does not come back, or its outcome is not known, it is a
  hold. Writes take the purchase as held all the while.
- A hold does not emit a new event type. An earlier `purchase.action_required` event
  can arrive after a hold or a state change. Its action is removed before delivery,
  retry or display when the purchase is held, has moved, or cannot be verified,
  including when the page expired, was withdrawn or was replaced in the same state.
  In these cases `retry_allowed` is false. Only a confirmed hold sets
  `reconciliation_required`. Treat the event as history and fetch current status
  by purchase id before acting. A buyer page opened before a hold can no longer
  record a consent, submit a shipping address or select a card while held.
- `detail`: exactly what `GET /agent/v2/commerce/reap/purchases/{rp_id}` returns.
- 503 `state_unmapped`: the rail reported a state this service has no unified word for. Do not
  infer anything; retry later.
- 503 `ledger_unavailable`: the ledger could not be read. Says nothing about the purchase; retry.
- Reads do not depend on the Reap rail's own dial: like Reap's GET, a stored purchase stays
  readable while the rail is switched off.

## `GET /agent/internal/commerce/purchases/{purchase_id}` (server to server, AgenPas)

The gateway's read for the AgenPas page a buyer opens from a signed link (the buyer holds no agent key;
the gateway keeps no partner credentials). Dark until `AGENPAS_INTERNAL_READ_ENABLED` is on AT STARTUP:
off, the route is not registered, so every method and the OpenAPI schema look exactly like a path that
does not exist. Turning it on needs a restart.

- `X-Internal-Key` must equal `AGENPAS_INTERNAL_READ_KEY`, a key dedicated to this read (never the
  introspect key, `AGENT_AUTH_INTROSPECT_INTERNAL_KEY`). Missing or wrong: 401. Not configured on the
  server, or shorter than 32 characters: 503, never open.
- `X-Agenpas-Agent-Id` scopes the read by (agent, purchase id); another agent's purchase is the same 404
  `purchase_not_found` as no purchase. `X-Agenpas-Agent-User-Ref` is ignored (not the backend's user
  identity).
- The body is exactly the one `GET /agent/v2/commerce/purchases/{purchase_id}` returns for that purchase.
- A ledger or view fault: 503 `temporarily_unavailable`. The read writes nothing. Not exempt from the rate
  limiter (only the introspect key is): page reads count as anonymous traffic and can 429 under a burst.
- With the consent gate on (below), the body is gated like every surface and, in `needs_payment_method`,
  `locking` and `awaiting_buyer_authorization`, carries a `consent` block (gate off: no block, the body is
  byte for byte the public one):

```json
"consent": {
  "required": true, "step": "approval", "satisfied": false, "available": true, "min_dwell_seconds": 3,
  "terms_version": "…", "privacy_version": "…", "terms_url": "https://…", "privacy_url": "https://…",
  "offer": {"id": "<64 hex>", "issued_at": "2026-11-18T12:00:00Z"}
}
```

  `offer.id` is 64 hex characters; `offer.issued_at` is ISO-8601 UTC to the second ending in `Z`, and must be
  echoed byte for byte. `min_dwell_seconds` (0..120) is how long after `issued_at` the write accepts it.
  `available` is false (and there is no `offer`) when the terms / privacy URL or version, or the offer
  secret, is not configured, when the consent write is off, or when the consent table could not be read:
  the page then says "not available right now", and the hosted page stays withheld. The versions and URLs
  appear only when configured; `offer` only while available and not yet satisfied. The read writes nothing:
  the offer is stateless (an HMAC, below).
- An A2A purchase read live from a Shopify store (`product_key` "shopify_live:...") has no catalog row. With
  `AGENPAZ_LIVE_PRODUCT_IMAGE_ENABLED=1` (default off) the store read also asks for the variant's and the
  product's picture and keeps the one the rule below allows on the purchase's click row; that is the
  `product_image_url` of such a purchase. Purchases made before the switch, and live purchases from other store
  platforms, have none.
- With `AGENPAS_PRODUCT_IMAGE_ENABLED` on (default off, read per request), either rail's body carries
  `"product_image_url": "https://..."` only when the catalog has an image that is surely of the variant
  bought (`services/payment_orchestration/purchase_product_image`). The bought sku is the Reap row's
  `variant_key`, or every sku naming the Shopify variant of a cart link (Reap `shopify:<n>`, the A2A
  `checkout_url` line), never the `::canonical` placeholder, and only live (unsuppressed) rows. Their images
  must agree. The sku's own image shows when it differs from the product's (the Shopify sync copies the hero
  onto every sku). The product's image shows only for a one-variant product (counted over every sku row,
  withdrawn ones too) whose purchase names no variant of its own (no variant title, or "Default Title").
  The URL is a clean public https URL whose authority is exactly a host name, optionally `:443`
  (`clean_product_image_url`); the AgenPas gateway fetches it server-side, and
  the buyer's browser never loads a store's host. No field otherwise or when the read fails (the body is
  still served). Never in the public route or the webhooks. Off: no field.
- With `AGENPAS_PAYMENT_CARD_ENABLED` on (default off, read per request), a Reap-rail body whose checkout
  is bound to a card (`awaiting_buyer_authorization`, `placing`, `completed`, a row dispatched under the
  checkout journal) carries `"payment_card": {"network": "VISA", "last4": "4242"}`: the enrollment's own
  two display attributes, the card the checkout was created with. An A2A-rail body carries the same field
  once the token is minted on the card (`awaiting_buyer_authorization`, `placing`, `completed`): the network
  and last four from the rail's own card list, recorded for that card as the token is minted (migration 298),
  shown only while the row still names that card; never the checkout answer's `cardLast4`, which is the
  token's. The worker records it whether or not the dial is on (the dial gates only the read), and the
  columns are not cleared by a terminal state or the contact purge (display attributes, not cardholder data).
  The worker trusts the rail to mint the token on the card it named: if the rail's own approval page ever let
  the buyer switch cards, the page would still name the earlier one. `network` is the partner's word or `null`; there is no field without exactly four digits, before
  the card is bound, or when the card read fails (the body is still served). Never in the public route or
  the webhooks. Off: no field.
- With `AGENPAS_CARD_PICKER_ENABLED` and `AGENPAS_CONSENT_GATE` both on (each default off, read per request), an
  A2A-rail body whose purchase waits for
  the buyer's card (below) carries `"card_choice": {"confirmed": false, "expires_at": "...", "cards": [{"handle",
  "network", "last4", "added_at", "selected"}]}`: the buyer's ACTIVE cards as the worker last read them from the
  rail, newest first, `selected` on the card the purchase will pay with unless the buyer picks another. `handle`
  names a card for this purchase only (an HMAC of the purchase and the rail's card id under
  `AGENPAS_INTERNAL_READ_KEY`; never the card id itself, and not reversible without the key; a rotated key changes
  every handle, and a page then re-reads).
  No field otherwise (another rail, not waiting, past the token or the deadline) or when the read fails (the body
  is still served). The read calls no rail. Never in the public route or the webhooks. Off: no field.
- With `AGENPAS_BROWSER_MEMORY_ENABLED` on too (default off, read per request), an A2A-rail body carries `"browser_memory": true`
  while the purchase waits for the card step's terms and nobody accepted them yet: that consent may name the buyer's browser
  ("The remembered browser" below). Off: no field.
- With `AGENPAS_CARD_KIND_ENABLED` on (default off, read per request on `web` only; it needs migration 342), an A2A-rail body carries
  `"card_networks": ["visa", "mastercard"]` where the buyer's next press can open the card page: the card step's terms not accepted
  yet, or an open `card_choice` ("The kind of card" below). Off: no field.
- An A2A-rail body with a `card_choice`, a `payment_card` or a `can_use_saved_card` carries `"browser_buyer": "<64 hex>"` when the purchase was made for a
  remembered browser, **whatever the switch says**. The gateway shows those cards only to a page that holds that browser's
  cookie: the link is no proof, the agent holds it too. If that read fails, those fields are left out. Never in the public
  route or the webhooks.
- With `AGENPAS_DELIVERY_CHANGE_ENABLED` on (default off, read per request; it needs `AGENPAS_SHIP_TO_ENABLED` and the card
  choice on too), an A2A-rail body with a `ship_to` also carries `"ship_to_email"`, `"ship_to_ref": "<32 hex>"` (names exactly
  that email and address; the card-choice POST must bring it back) and, while the buyer may change them
  (`POST .../ship-to` below), `"can_change_ship_to": true`. Never the phone. Never in the public route or the webhooks. Off: no field.
- Either rail's body carries `"agent_display_name": "<name>"`, the name the page shows as "Requested by":
  - a name set by hand in `agents.buyer_display_name` (migration 297, a gated one-off) when that column
    is not NULL. It wins over the portal name, and it never falls through to it: `''` hides a portal name
    without the developer;
  - otherwise the name the purchase's agent registered with in the developer portal (`agents.agent_name`,
    the agent the API key belongs to), unless it is blocked (`db/agents.portal_name_is_blocked`): it
    contains a term of `PORTAL_NAME_BLOCKED_TERMS` (payment brands, "bank", "secure", Pivota, AgenPaz)
    after case, spaces, punctuation and accents are dropped and Cyrillic or Greek lookalike letters and
    digit or symbol stand-ins (0 o, 3 e, 4 a, 5 s, 7 t, $ s, @ a) are read as the Latin letter they
    imitate, and shapes that read alike match each other (i, l, capital I and 1 are one letter; rn is
    m, cl is d, vv is w), the terms reduced the same way; it has a letter outside the allowlist (after NFKD, a Latin letter must be ASCII a-z or
    A-Z, so small capitals, IPA, stroke or hook letters, ø, ß and ł refuse it; any other letter must be
    Han/CJK, Hiragana, Katakana, Hangul, Cyrillic, Greek, Arabic, Hebrew, Thai or Devanagari); it mixes
    Latin letters with Cyrillic or Greek ones (a name wholly in one script, or Latin with another allowed
    script, passes); or it is a placeholder ("Agent", "Unknown").
  - a rename hides it until checked again: `PUT /agents/{agent_id}`, the one path that changes
    `agents.agent_name`, sets `buyer_display_name = ''` in the same transaction when the name changes and
    the column is NULL. A gated one-off sets it back to NULL (or to a name) after a check. A hand-set
    value is left as it is.
  Never a fallback: not the user's full name, a legacy `name` column, "Agent" or "Unknown". No field when
  neither gives a name, the name fails the shape check (`db/agents.clean_buyer_display_name`: 1-64
  characters, NFC, no control or format characters, at least one letter or digit; never repaired) or the
  read fails (the body is still served). No dial: every clean portal name shows on deploy. Never in the
  public route or the webhooks. Accepted residual risk: a generic name that names no blocked term
  ("Fraud Prevention Team", "Apple", a bank's own name) still shows.

## `POST /agent/internal/commerce/purchases/{purchase_id}/consents` (server to server, AgenPas)

Records that the holder of the AgenPas link accepted Pivota's terms of service and privacy policy on
Pivota's page, before the rail's card page (`card_binding`) or approval page (`approval`). The
partner of the Reap rail requires that acceptance before a card is stored and again before every approval, recorded by
us; every rail that has these steps records both.

- **Dark** until `AGENPAS_CONSENT_WRITE_ENABLED` is on AT STARTUP (like the read's dial: off, the route is
  not registered and the OpenAPI schema is unchanged; turned off without a restart, it answers the
  unknown-route 404).
- **Its own key**: `X-Internal-Key` must equal `AGENPAS_INTERNAL_CONSENT_KEY` (>= 32 characters, and not
  the read key; the read key stays read-only). Missing / short / equal to the read key on the server: 503
  `internal_key_not_configured`. Missing or wrong in the request (the read key included): 401.
- `X-Agenpas-Agent-Id` scopes it as for the read. `purchase_id` may be the `pp_` id or the rail id; the
  consent is keyed on the RAIL id and the rail row is read agent-scoped (the parent is healed best effort).
- Body, exactly (strings, at most 1 KiB): the offer the read showed.

```json
{"step": "approval", "offer_id": "<offer.id>", "issued_at": "<offer.issued_at>",
 "terms_version": "<consent.terms_version>", "privacy_version": "<consent.privacy_version>"}
```

| Answer | When |
|---|---|
| 201 `{"created": true, "consent": {step, approval_epoch, terms_version, privacy_version, evidence, accepted_at}}` | recorded |
| 200 `{"created": false, "consent": {…}}` | already recorded for this step (a double click is one row) |
| 400 `consent_refused` | not exactly that body, or the offer's HMAC does not verify for this purchase, step, approval and the current terms |
| 404 `purchase_not_found` | no such purchase for this agent |
| 409 `consent_stale` | the versions are not the configured ones, the purchase is final or not in that step, or the offer is older than 1800 s: re-read and show the fresh offer |
| 409 `consent_too_soon` | the offer is younger than `consent.min_dwell_seconds` (`AGENPAS_CONSENT_MIN_DWELL_SECONDS`, default 3) |
| 503 `consent_unavailable` | terms / privacy configuration or offer secret missing |
| 503 `temporarily_unavailable` | a ledger fault |

Any refusal writes nothing. The write calls no rail.

**A version change after a consent does not ask again.** A consent covers its step as it was offered: once
recorded for (rail purchase, step, approval epoch), that step is satisfied even if `AGENPAS_TERMS_VERSION`
or `AGENPAS_PRIVACY_VERSION` changes later in the same purchase. A re-POST with the new versions (and an
offer minted under them) answers 200 `created: false`, echoing the STORED row's versions, not the new ones.
The next step (or the next purchase) is offered under the new versions.

**Reap's contact re-entry.** While a Reap purchase asks the agent for the buyer's contact again
(`detail.contact_reentry_required`), the read's block is `available: false` with no offer, and a POST
answers 409 `consent_stale`.

**`available` is true only when the POST can succeed now**: the write route is registered (its dial was on
at startup), `AGENPAS_CONSENT_WRITE_ENABLED` is still on, `AGENPAS_INTERNAL_CONSENT_KEY` is valid (>= 32
characters, not the read key), the configuration and offer secret are set, and the consent table could be
read.

**What the record proves, and what it does not.** `evidence = link_holder_on_pivota_page`: whoever held
the AgenPas link ticked "I agree" on Pivota's page. The agent holds that link too. The dwell, and the
gateway's `Origin` / `Sec-Fetch-Site` / JSON checks, stop naive automation only; they do not prove a
human. The row holds no PII (no IP, no user agent, no email).

### The remembered browser (`AGENPAS_BROWSER_MEMORY_ENABLED`)

The payment partner knows a buyer by a member id, one per agent and end user, so one person with two assistants is two buyers
and cannot add the same card twice in one browser. On the card step the consent body may also carry
`"browser_buyer": "<64 lowercase hex>"`, the SHA-256 of a random cookie of the AgenPaz page (the cookie never reaches this
service; anywhere else, or malformed: 400 `consent_refused`). With the switch on, and the card choice running, a purchase that
waits for that step is then made for the browser's own member id, in the consent's transaction and before the consent is
written, so the consent names it. The answer adds `"browser"`:

| Answer | Meaning |
|---|---|
| 201/200, `"linked"` | the purchase is this browser's (now, or since an earlier acceptance) |
| 201/200, `"not_offered"` | the consent is recorded for the agent's own buyer, as without the field: the switch is off, an acceptance was already on record, or the purchase has a card, a page or a token |
| 409 `browser_busy` | a worker holds the row for a moment: nothing was recorded, the same call again is safe |

The first acceptance decides for good: no later call moves the purchase. Only that purchase moves; the agent's own buyer and its
other purchases stay. The browser's member is a row of `a2a_rail_buyer_refs` under the agent id `agenpaz:browser`, which no
agent has; no migration. Turning the switch off links no more purchases; the ones already linked go on, and still say whose
browser they are. Turn it on here before the gateway's, and off here before the gateway is rolled back to a version without it.

## The AgenPas consent gate (`AGENPAS_CONSENT_GATE`)

**No contact details to the A2A rail before the card step's terms.** The rail's binding request carries the buyer's
email. With the gate on (in the worker's process), a purchase whose buyer has no ACTIVE card moves from `opened` to
`needs_payment_method` with NO page and sends nothing but ONE card read (the rail's own reference for the buyer; none while it
waits, until the acceptance: a card that turns ACTIVE meanwhile is used after it): code
`card_consent_required`, deadline 30 minutes (`a2a_rail_worker.HOSTED_PAGE_SECONDS`). The views mark the card step
(`next_action.kind = card_binding`, `consent_required`, no URL), and an agent with webhooks gets `purchase.action_required` for it
(the first page that follows sends no second event, the Mastercard setup page included: the agent's link is the same). The consent write, in one transaction with the
consent, gives the wait at least 10 minutes from the acceptance and makes the row due, unless a worker holds it or it backs off;
the worker then asks for the page. So the buyer sees at most: up to 30 minutes to accept, then, once accepted, at least 10 more
for the page to come, then 30 minutes on the card page. An AgenPaz LINK lives 30 minutes: a buyer who takes longer needs a new
link from the agent; the purchase goes on meanwhile. The write-ahead of that request REQUIRES, in the same statement, the `card_binding` consent for this
purchase (`mark_binding_write_with_consent`), under any versions (a version bump does not ask again within a step) and
whatever the row's code (an older worker writes over it; the count is then lost and ONE more request goes out). An answer nobody saw is read back and asked again, at most 3 requests
(`card_consent_required:<n>`), then `failed` / `binding_not_started`. A request the rail definitely refused (a 4xx, an error card, no
token) is not one of the three: it is asked again a minute later until the deadline. A request whose outcome
no worker recorded (a crash, a killed process) is HELD for a person, never ended and never sent again: its answer may have been a
money result. Its code says so (`...:outcome_unknown:worker_error`), a line of the kind the checkout-hold alert counts is
logged (at least once: again if the row could not be written), and its contact is cleared
30 minutes after the request. So is the contact of one whose answer was not seen and whose cards cannot be read: it goes on being
read, and a read that succeeds after that ends it, `contact_purged`. The rail may then have opened a page we never saw:
a card bound there is found by the card read and used; binding charges nothing. A lapsed wait is `expired` /
`card_consent_expired`, or `buyer_action_expired` when the buyer had accepted. The gate off: exactly as before, the request goes out at once; rows already waiting are never sent
silently, they lapse, THE ONES THE BUYER HAS ACCEPTED TOO (see the order below). "Add a new card" (below) asks for its page after the APPROVAL step's consent, as before.

**The token, and a new card, only after the approval's terms.** With the gate on, the worker asks the rail for a token, or for
the page of a new card from the card choice, only in a statement that also finds this purchase's `approval` consent. The card
choice (`AGENPAS_CARD_PICKER_ENABLED`) requires that consent before it records anything, so with it on nothing changes.
**The gate on with the picker OFF takes no A2A purchase**: each one ends `failed` / `approval_consent_missing` at its first step, before the
buyer is asked for an address or a card and before anything is sent to the rail. One already past that step when the settings
changed ends the same way: at once while it waits for the card step's terms, otherwise once its order is locked, with no token
asked for (its card step had been accepted and its email had gone out with it). The rail's card and approval steps of a purchase whose
token was asked for BEFORE the gate went on are not checked again: see the order below. A service with the A2A rail on or configured (its dial, the
create dial, or a base URL) logs one ERROR at boot that names the pair.
So: the picker on, on web and on the worker, before any A2A purchase can be opened (before `A2A_RAIL_CREATE_ENABLED`).

Default off, read per request. Off, every body above is byte for byte what it was (golden-tested).

On, for a step that needs a consent (`card_binding` while the buyer binds a card, `approval` while they
approve, and, on the A2A rail, `shipping_address` while the purchase waits for the buyer's address: its form
is withheld the same way, see the shipping-address write) and while none is recorded for (rail, rail purchase, step, approval epoch), **no surface carries
the rail's hosted URL**: this door's read and list, the Reap rail's own routes (GET, list, create, resume,
recover), the `purchase.*` webhook payloads, and the internal AgenPas read. The rail's `detail` drops
`hosted_url`, keeps its deadline (`hosted_url_expires_at`, `approval_deadline`) and adds
`buyer_step = {"kind", "expires_at", "consent_required": true, "available"}` (`available` on live reads only);
`next_action` becomes
`{"kind", "expires_at", "consent_required": true}`. `purchase.action_required` still fires, with that
body. Once the consent is recorded, every surface answers today's body (URL included). The A2A rail's 3DS
page (`authenticate`, while `placing`) is never gated. A consent table that cannot be read withholds
every page (fail closed). List pages read the consents once per page.

`buyer_step.available` follows the same rule as the internal read's `consent.available`: true only when the
consent POST could succeed now (configuration and offer secret set, the write registered, its dial on and its
key valid, the consent table readable) and the step is not blocked by Reap's contact re-entry. **It is only
meaningful on a live read** (this door's GET and list, the Reap routes, the internal AgenPas read), where the
serving process computes it for its own routes. Web and the worker run the same app (`main:app`), each with
its own boot-time dials, so a value computed on the worker could disagree with web's: `purchase.*` webhook
payloads therefore never carry `buyer_step.available` (it is dropped when an event is recorded and again on
every hand-over, retry and listing, so an older stored payload goes out without it too). Read the purchase
for the live value. Set `AGENPAS_CONSENT_WRITE_ENABLED`, `AGENPAS_INTERNAL_CONSENT_KEY` and the rest of the
configuration identically on web and the worker anyway.

**One agreement for a new card (A2A only).** A buyer who adds a new card from the card choice meets the approval's terms
and the card step's one after the other. While the choice is open and neither is recorded, the internal read's block for
the approval carries `"also": "card_binding"`: the page may then word its one agreement for both steps, and says so by
sending `"also": "card_binding"` with the approval's offer. The write records BOTH rows in one transaction, or neither, and
answers with the same member. It checks for itself that the card is being chosen now; otherwise 409 `consent_stale`. With
another step, or another value, 400. Without the member everything is as before: the approval alone, then the card step's
own terms. A saved card never sends it. It takes nothing from the remembered browser (above):
that is offered only to a purchase that waits for its first card, never to one that is choosing or has asked for a new one,
whose cards are already one buyer's. The Reap rail never offers or takes it: its partner asks for an acceptance before
a card is stored and again before every approval.

**The offer** binds the agent id, the rail, the rail purchase id, the step, the approval epoch, both versions,
both URLs and `issued_at` (length-prefixed). **Rotating `AGENPAS_CONSENT_OFFER_SECRET`**: set the old value
as `AGENPAS_CONSENT_OFFER_SECRET_PREVIOUS` for at least 30 minutes (the offer's lifetime). An offer minted
under it answers 409 `consent_stale` (the page re-reads and shows a fresh offer), not 400. Without it, offers
in flight answer 400 `consent_refused`. The previous secret verifies only; nothing is minted with it.

The approval consent may be given while the rail is still pricing (`locking`) or on the approval page,
and binds to that purchase's single approval (`approval_epoch` 1 on both rails: a Reap re-quote fails the
purchase, and the A2A ledger has no re-quote edge: `awaiting_authorization -> quoting` is refused; a test
fails if it is re-added or a raw SQL writer appears, and re-adding it needs an approval epoch on the consents).

Configuration (all on the backend; none is read by the browser):

| Env | |
|---|---|
| `AGENPAS_CONSENT_GATE` | the gate, default off. **Set it on BOTH the `web` and the `worker` service** (the worker builds and sends the `purchase.*` webhooks); each logs its state once at boot (WARNING `purchase_consent: service=… AGENPAS_CONSENT_GATE=on|off …`) |
| `AGENPAS_CONSENT_WRITE_ENABLED` | the write route, default off, read at startup |
| `AGENPAS_INTERNAL_CONSENT_KEY` | the write's key, >= 32 characters, not the read key |
| `AGENPAS_TERMS_URL`, `AGENPAS_TERMS_VERSION` | Pivota's buyer terms of service: https URL, version tag (printable ASCII, <= 32) |
| `AGENPAS_PRIVACY_URL`, `AGENPAS_PRIVACY_VERSION` | Pivota's buyer privacy policy: the same shapes |
| `AGENPAS_CONSENT_OFFER_SECRET` | the offer HMAC key, >= 32 characters, backend only, and neither the read key nor the consent key (else: unconfigured, `available` false) |
| `AGENPAS_CONSENT_OFFER_SECRET_PREVIOUS` | optional: the secret before the last rotation, verification only (same rules) |
| `AGENPAS_CONSENT_MIN_DWELL_SECONDS` | a whole number 0..120, default 3 (anything else: 3); stated to the page as `consent.min_dwell_seconds` |

**Turn on, in this order**: the gateway's consent UI and rails first (`AGENPAS_CONSENT_ENABLED`,
`AGENPAS_RAILS`), then the backend configuration above and `AGENPAS_CONSENT_WRITE_ENABLED` (a restart),
then `AGENPAS_CONSENT_GATE` on the **worker FIRST, then on `web`**, one right after the other (web on and worker off sends every
card and approval URL to agents in webhooks). **Between the two, purchases wait with no way on**: with the worker on and
`web` off, a purchase without a saved card waits for an acceptance that no read asks for (no `consent_required`, no link, no
page), and it lapses after 30 minutes if `web` is not on by then. Check both boot lines. **With NO A2A purchase open and no
orphan token, and web and the worker both on this revision**: a purchase whose token was asked for while the gate was off goes
on to its checkout without any consent (only the token and a new card are fenced).
**Deliveries made before the gate went on** still hold the hosted URL in their stored payload (the
`purchase.*` event row and the agent webhook delivery row): every send re-applies the gate in the process
that sends, at send time: the first hand-over, the retry loop, and a manual retry, and the deliveries list
(the agent webhook deliveries list, `routes/agent_webhooks.py`) shows them gated too. While no consent exists for
the step, the payload goes out without the URL and with `next_action.consent_required`, so a pending
`purchase.action_required` backlog never carries a card or approval URL past the gate. The event rows are not
rewritten (a delivery row records what each attempt actually sent). **Once an attempt has sent the gated body, that
delivery stays gated**: its row now holds the body without the URL, and a later retry, even after the consent
is recorded, re-sends that body (the gate only withholds a URL; it never adds one back). An agent that gets a
gated `purchase.action_required` reads the purchase (`GET /agent/v2/commerce/purchases/{id}`) after the
buyer has agreed on the AgenPas page; that live read carries the hosted URL. A retry made after the consent
from a row that still holds the URL sends it as before. Gate on before the rest: every card / approval page is withheld and the
AgenPas page says "not available right now". **Precondition for scripts/ops/reap_local_e2e.py and the
Reap staging preflight**: the gate is off (they open the hosted page directly), or the run records the
consent step first.

**Rolling the worker back** to a revision without this: only with NO purchase that waits with a card request pending
(`needs_payment_method`, no page, `pending_write` set). An older worker reads the cards of one whose code is still
`card_consent_required:<n>` (its worker was killed before any other look), clears the request unread and lets the sweep end it: a
money answer would be lost. One whose code ends `worker_error` it leaves alone.

**Turn off**: unset `AGENPAS_CONSENT_GATE` on **`web` first, then the worker**. Bodies are today's again at once for a purchase that
has its page. **Turning it off on EITHER service ends every purchase that waits without one, accepted or not**: with `web` off
no read asks for the acceptance any more, and with the worker off nothing is sent for a waiting row, so each lapses at its
deadline (30 minutes, 10 after an acceptance). Turn it off with no A2A purchase in `needs_payment_method`, or expect those to
end. The records stay
(insert-only: nothing updates or deletes them, no PII scrub touches them).

## Buyer contact retention on the A2A rail (`A2A_RAIL_CONTACT_PURGE_DISABLED`)

The buyer terms promise the email and shipping address are deleted when the purchase ends, and no later
than 72 hours after it opens. A terminal write NULLs them; the worker's tick also purges any row older
than 72 h. That tick only runs while `A2A_RAIL_WORKER_ENABLED` is on and the rail client is configured,
so a second purge runs on its own clock: `jobs/a2a_rail_contact_purge.py`, scheduler id
`a2a_rail_contact_purge`, cron at :03, :18, :33 and :48. It NULLs `buyer_email` and
`shipping_address` on rows opened more than **71 h** ago, in any state, without moving the state, so a
contact is gone by 71 h 15 min (72 h even with two runs missed in a row). It reads none of the rail's
dials and makes no outside call; it logs counts only.

- **On by default**, on the worker (where the scheduler registers jobs). `A2A_RAIL_CONTACT_PURGE_DISABLED`
  (`1`, `true`, `on`, `yes`, read per run) is the kill switch; anything else, unset included, leaves it on.
  Turning the rail's dials off does not stop this purge, and a rail rollback must leave it on.
- On Postgres, two purges running at once (the tick, this job, a run-now) skip each other's locked rows
  (`FOR UPDATE SKIP LOCKED`) instead of waiting.
- **Fail closed.** Every enabled run that finished its purge stamps `a2a_rail_contact_purge_heartbeat`
  (migration 299, one row) and prints `a2a_rail_contact_purge: {"batches":…,"contact_purged":…}` on the pivota
  logger. The create route reads that heartbeat beside the worker's (278) and opens **no A2A purchase** unless
  it is under 50 minutes old (`CONTACT_PURGE_HEARTBEAT_MAX_AGE_SECONDS`: two missed runs, a late start and the run deadline): without a choice the request goes to
  Reap unchanged, an explicit `a2a` choice is the usual 404 `not_available_on_this_rail`, and the stale
  heartbeat is logged by name. So the kill switch, a paused job or a stalled worker also stops new A2A purchases.
  Purchases already open keep their 71 h deadline.
- **Alert:** `prod: A2A contact purge went silent` (infra/gcp/monitoring/money_path_alerts.json): the summary
  line was present in the last 24 h and absent for 50 min, the same moment the create route closes.
- A worker with `SCHEDULER_JOB_ALLOWLIST` set must name `a2a_rail_contact_purge` too, or the job is not started
  and **A2A creates stay closed** (staging: add it beside `a2a_rail_purchase_poll`).
- One forced run: `POST /admin/scheduler/jobs/a2a_rail_contact_purge/run-now`.

## `POST /agent/internal/commerce/purchases/{purchase_id}/shipping-address` (server to server, AgenPas)

The partner agent sends the buyer's shipping address; when it does not, AgenPas asks the buyer for
it. Same router as the read above: the same dial (`AGENPAS_INTERNAL_READ_ENABLED`, at startup), the same
key, the same (agent, purchase id) scoping; `X-Agenpas-Agent-User-Ref` is read and ignored.

- **Capture** is ONE predicate (`a2a_shipping_address.capture_enabled`), read by the door, the view, this
  write and the worker alike. It is on only when ALL of these are:
  - `A2A_SHIPPING_CAPTURE_ENABLED`, capture's own dial, default off;
  - this read dial (`AGENPAS_INTERNAL_READ_ENABLED`);
  - the checkout step (`A2A_RAIL_CHECKOUT_STEP_ENABLED`) and the token step (`A2A_RAIL_TOKEN_STEP_ENABLED`);
  - the AgenPas consent gate (`AGENPAS_CONSENT_GATE`: no address is ever asked for without it), AND a consent
    that can actually be given: the terms / privacy configuration and offer secret valid,
    `AGENPAS_CONSENT_WRITE_ENABLED` on and `AGENPAS_INTERNAL_CONSENT_KEY` valid
    (`purchase_consent.consent_can_be_given`).

  Every one is an env value, so the predicate gives the SAME answer in every process that has the same env
  (web and worker). It deliberately does not ask whether this process mounted the consent write's router
  (`purchase_consent.write_ready`'s mount record): only `web` mounts it, so the worker would answer
  differently from web for the same row. Set the same values on both services.
  Only with capture on does the worker wait for a missing contact, so only then does
  `POST /agent/v2/commerce/purchases` on the A2A rail accept a body without `buyer.email` and/or
  `buyer.shipping_address`, and only then does the view ask for it. One that is given is read by the Reap
  rules only: printable text and the required fields (`firstName`, `lastName`, `phone`, `addressLine1`, `city`,
  `country`), else `invalid_address`. A region or postcode is the buyer's as written, in every market and on
  every path: Pivota has no address rules of its own ("A2A markets" below). Capture off (any one of them off,
  e.g. this read dial on before the checkout dial): both stay required and every answer is as before. A request
  the router hands to Reap is parsed by Reap's own model, which still requires both.
- **Turn capture on, in this order**: the read dial, the checkout step and the token step (each per its own
  runbook), then the consent gate and its configuration (the section above), and
  `A2A_SHIPPING_CAPTURE_ENABLED` LAST: on the **worker FIRST, then `web`** (with web on and the worker off,
  the door opens purchases without a contact that the worker ends at once, `shipping_address_not_collected`).
  **Turn it off** with `A2A_SHIPPING_CAPTURE_ENABLED` on **`web` first** (no new purchase opens without its
  contact), then the worker. **Check both boot lines** (WARNING `purchase_consent: service=…`): each carries
  `A2A_SHIPPING_CAPTURE_ENABLED=on|off`, `consent_givable=yes|no` and `shipping_capture=on|off`, and web and
  the worker must agree. A worker at `shipping_capture=off` (its consent key or offer secret missing, say)
  while web is on ends every waiting purchase at its next poll.
- **What happens to waiting purchases when capture goes off** (any of the dials above, the consent gate's
  rollback included), as the code does it:
  - the worker, at the row's next poll (a parked row is polled every 60 s,
    `a2a_rail_worker.POLL_SHIPPING_ADDRESS`), ends an A2A purchase that is `opened` with its email or its
    address ABSENT: `expired`, `last_error_code` `shipping_address_not_collected`, before any rail call (no
    card read, no binding) and with the contact dropped like every terminal write
    (`a2a_rail_worker._contact_never_coming`). Only the door with capture on opens such a row, so nothing
    the capture-off door took (both parts present) is touched;
  - the view stops showing the form and the shipping step at once (the same predicate), the consent POST
    answers 409 `consent_stale` for the step (404 where its own dial is off), and this write answers 409
    `shipping_address_not_collected` (404 with the read dial off: the router is dark);
  - a recorded consent stays (insert-only). Turning capture back on does not revive an ended purchase: the
    agent opens a new one.
- **Consent first.** The form is a consent-gated step (`shipping_address`, A2A only, approval epoch 0; the
  owner's decision of 11-20). Until the buyer accepted the terms and privacy policy on the AgenPas page, no
  surface carries the field list: `detail.shipping_address_required` is withheld, `detail.buyer_step` is
  `{"kind": "shipping_address", "expires_at", "consent_required": true, "available"}` and `next_action` is
  `{"kind": "shipping_address", "consent_required": true, "expires_at"}` (no `fields_missing`). The internal
  read's `consent` block is offered for the step, the consent POST accepts `"step": "shipping_address"` (only
  for an A2A purchase that waits for its contact; otherwise 409 `consent_stale`), and once it is recorded the
  form appears as above. The write below answers 409 `shipping_address_not_collected` while capture is off
  and 409 `consent_required` before the consent (nothing written in either case; both checks run before the
  body is read), and 503 when the consent table cannot be read. Stored `purchase.*` payloads that still carry the form are
  re-gated when they are sent, retried or listed. A terms / privacy version bump does not re-ask.
- **Market.** The address's country; with no address, the one market of the purchase's own currency
  (`expected_currency`), never a default: none (or several) is 400 `shipping_market_unknown`. A market that is
  not switched on for the A2A rail ("A2A markets" below; the US only by default) is 400
  `shipping_country_unsupported`, with `markets`: the codes of the markets that are on, sorted
  (`{"error": "shipping_country_unsupported", "markets": ["US"]}`). Left out when none is on.
- **Waiting.** The purchase stays `opened` (unified `routing`), and the worker sends NOTHING for it, not even
  a card read, until its email and address are complete. The email is listed first: the card binding needs
  it. `last_error_code` is `shipping_address_required`, and the deadline is 30 minutes from creation
  (`a2a_rail_worker.SHIPPING_ADDRESS_SECONDS`). Then it is `expired` with `shipping_address_expired`, by the
  worker or the expiry sweep. "Waits" is ONE rule (`a2a_shipping_address.awaits_contact`) for the read (the
  form and the consent offer) and the consent POST: `opened`, a part missing field by field
  (`fields_missing`), never purged, the deadline not passed, capture on. Past the deadline the read offers
  nothing and the consent POST answers 409 `consent_stale`, even before the worker or the sweep ends it. There is no new state and no migration: the deadline sits in
  `buyer_action_expires_at`, with no `buyer_action_kind` / URL.
- **The view.** `next_action: {"kind": "shipping_address", "fields_missing": [...], "country": "US", "expires_at": ...}`.
  `country` is the one country the write takes for this purchase (its currency's market), so the form offers
  exactly it; absent when no one market has the currency. It
  has no `url` and no `prefill`; `expires_at` is absent until the worker has looked at the row. Field
  NAMES only (`email`, `firstName`, `lastName`, `phone`, `addressLine1`, `city`, `region`, `postalCode`,
  `country`), never a stored value. `region` and `postalCode` are never listed: the store's platform asks for
  them in its checkout if it needs them. The same names sit in `detail.shipping_address_required`.
- **Body.** Flat JSON: `email, firstName, lastName, phone, addressLine1, addressLine2, city, region,
  postalCode, country`. A part the purchase already has may be left out (no `email` when `email` is not
  in `fields_missing`); a part that is sent is read whole. The country must be a market switched on for the
  rail, else `country: unsupported`; a region or postcode is read as text (printable, at most 100 / 32
  characters), in no format of ours.
- **Write.** A compare-and-swap. It succeeds only while the purchase waits (`opened`, a part empty, the
  deadline not passed, the contact never purged) and fills only an empty part. "Empty" is the waiting
  rule's: a stored address that lacks a required field counts as absent, so the form asks for the whole
  address and the write replaces exactly that stored value (it compares on it, so an address a concurrent
  write completed is never overwritten). A complete stored address is never replaced. The purchase is then due
  at once. A submit that lands while the worker holds the row is never undone: the worker's park then finds
  the contact complete and clears the code and the deadline, so the expiry sweep cannot end it.
- **Answers.**
  - 200: the unified view (as the read).
  - The same contact sent again: 200.
  - 409 `shipping_address_conflict`: the purchase no longer waits and holds something else, the
    email or address sent differs from the stored one, or it is not an A2A-rail purchase. The body is the
    error middleware's wrapper: `{"status": "error", "error": {"code": "CONFLICT", "message":
    "shipping_address_conflict", "details": {"error": "shipping_address_conflict"}, "documentation_url":
    ...}, "detail": {"error": "shipping_address_conflict"}, "metadata": {...}}`: read `detail.error`.
  - 422 `{"status": "error", "error": "invalid_shipping_address", "field_errors": {field: code}}`.
    The codes are `required`, `invalid`, `too_long` and `unsupported`; a submitted value is never
    echoed.
  - 409 `shipping_address_not_collected`: capture is off (any of its dials, see above); nothing is
    written and the body is not read. 409 `consent_required`: no consent to the step yet. Both are wrapped
    like the conflict above: read `detail.error`.
  - 404 `purchase_not_found`: another agent's purchase, or none.
  - 400 `agent_id_required`. 401. 503.
  - Nothing of the body is logged.

## `POST /agent/internal/commerce/purchases/{purchase_id}/ship-to` (server to server, AgenPas)

The buyer corrects the email and address the page shows, before they approve (`AGENPAS_DELIVERY_CHANGE_ENABLED`, default off;
`services/payment_orchestration/a2a_delivery_details.py` has the rule). Same router as the read: its dial, key and scoping.

- Body: the shipping-address write's flat JSON, whole, and the `ship_to_ref` of the details the page showed. The phone may be left
  out (the page never shows it): the stored one stays. The country is the purchase's own.
- Only while the purchase waits for the buyer's card choice with nothing approved, under the row's lock, and only in place of
  exactly the details `ship_to_ref` names. The price, the cards and the deadline stay: the amount approved never depended on the
  address within one market.
- **What the buyer saw is what they approve.** While the switch is on, the card-choice POST (`handle` or `new_card`) must carry
  the `ship_to_ref` of the address the page showed, else 409 `ship_to_changed`: the page reads again and shows what is there now.

| Answer | When |
|---|---|
| 200 what the read answers now, whole (`consent` with it) | changed, or these exact details were there already |
| 422 `invalid_shipping_address` with `field_errors` | codes `required` / `invalid` / `too_long` / `unsupported`, never a value |
| 409 `ship_to_changed` | the page showed other details than the purchase holds: read again |
| 409 `ship_to_closed` | approved, on its way to a new card, or not waiting any more |
| 409 `purchase_busy` | a worker holds the purchase this moment, nothing changed: send it again |
| 409 `ship_to_change_unavailable` | the switch (or one it needs) is off, or another rail |
| 404 `purchase_not_found` / 400 / 401 / 503 `temporarily_unavailable` | as for the read |

**Turn on** only once the gateway sends `ship_to_ref` with every card choice: before that no purchase could be approved.
**Turn off** at any time: the approval then asks for no reference, as before; `AGENPAS_CHAT_DELIVERY_ENABLED` closes with it.

## `POST /agent/internal/commerce/purchases/{purchase_id}/card-choice` (server to server, AgenPas)

The buyer's card, confirmed on the AgenPas page's Approve, for an A2A-rail purchase that waits for it.

**The wait** (`AGENPAS_CARD_PICKER_ENABLED`, default off, read per request on `web` and the worker, and only while
`AGENPAS_CONSENT_GATE` is on too in the same process: the card is part of the buyer's approval step). On, the
worker locks the order and then asks the rail for NO token until the buyer confirmed a card: a token is bound to
the card it was asked for on, so the card is chosen before the token is asked for, or not at all. It reads the buyer's cards, keeps the ACTIVE
ones (newest first, at most 10: id, network, last four, date added; migration 300 `card_options`), names the
default (the card the purchase names if still ACTIVE, else the newest) and parks the purchase in `quoting` with
`last_error_code = card_choice_required` and a deadline of 30 minutes (`a2a_rail_worker.CARD_CHOICE_SECONDS`), set
once. It looks again every 2 minutes (`POLL_CARD_CHOICE`; a card added or removed meanwhile changes the list).
Past the deadline the sweep ends it `expired` with `buyer_action_expired`; nothing was minted. The VIC order step
waits the same way, after its first quote (no new quote while it waits; a fresh one goes out once confirmed). A
purchase that waited when the dial was turned off loses the wait's deadline and park code on its next look. No ACTIVE card left: `failed` / `token_method_unavailable`. Once confirmed,
the token goes out on the confirmed card (or the purchase fails `token_method_unavailable` if that card is gone).
A row read without migration 300's columns (a deferred heal) is parked `card_choice_schema_incomplete` and never
minted unconfirmed; the next tick after the heal goes on.
The dial off: the worker mints on the card the purchase names, exactly as before, including for a purchase that
was waiting. **Turn on** on `web` first, then the worker; **off** on the worker first, then `web` (a worker that
waits while `web` shows no choice leaves purchases waiting until the deadline).

**How the buyer gets there.** While a purchase waits (parked `card_choice_required`, nothing confirmed or asked for,
no token, the deadline ahead, the dial and the consent gate on: `a2a_purchase_view.card_choice_waits`), the agent's
view is `locking` with `next_action = {"kind": "card_choice", "expires_at"}` (no URL, no `type`) and
`detail.card_choice_required = {"expires_at"}`: the step is on the AgenPas page, and the gateway puts the buyer's
AgenPas link in that `next_action` (as for a consent-gated step), so a returning buyer with a saved card, who had no
earlier step to open the page from, is sent there too (staging run-through 11-27: without it, nothing told the agent to
hand the link over). The buyer is asked on the gateway's `card_choice` screen (its own `AGENPAS_CARD_PICKER_ENABLED`).
Once confirmed (or a new card asked for) the step is gone: the token's approval page or the card page is the next
one. **The worker's dial still must not go on before that gateway screen and the gateway's `card_choice` link are
live**: a purchase whose buyer cannot reach the page waits out the 30 minutes and expires, unminted.

Same router as the read: its dial, its key (`AGENPAS_INTERNAL_READ_KEY`) and its (agent id, purchase id) scoping,
like the shipping-address write.

- **Consent first**, before the body is read: the buyer must have accepted the approval step's terms on the AgenPas
  page (a consent row for (a2a, rail purchase, `approval`, its epoch), the same read and rule as the views' gate).
  None: 409 `consent_required`. A failed consent read: 503 (fail closed).
- Body, exactly `{"handle": "<24 hex>"}`, at most 256 bytes: a handle from the read's `card_choice.cards`. Or
  exactly `{"new_card": true}`: the buyer chose "Add a new card" (migration 301 `card_new_requested_at`, the same
  conditions as a confirmation). The worker then leaves the wait for the rail's card page (`quoting` ->
  `needs_payment_method`, only before any token; the transition refuses a row with one), binds THAT card (another
  ACTIVE card never stands in for it: not after a crash past its confirmation, not with the dial turned off since),
  takes it as the confirmed card before moving back to `quoting` (the buyer
  chose "Add card and approve"), locks the order again and asks for the token on it. The card page has its own
  terms (`card_binding`, unless they were accepted with the approval's: "One agreement for a new card" below) and deadline; a card that fails to bind ends the purchase as before. The read's
  `card_choice.new_card` is true once asked. A repeat is a 200 while the purchase is still waiting or binding; a saved
  card after it (refused by the confirmation's own SQL too, not only the route's read), a new card after a saved one
  was confirmed, or a request on an ended purchase is 409 `card_choice_closed`. No second `purchase.action_required`
  event goes to the agent for that first card page (events are deduped per purchase and rail state): the buyer is already on
  the AgenPas page that asked. A page opened after it, because the card was not added, does send one (see Webhook events). Claims of a purchase waiting for the card do not count as attempts.
- Or exactly `{"saved_card": true}`: back to the saved cards ("Back to the saved cards" below).
- **A buyer with no card yet** (`AGENPAS_APPROVE_WITH_FIRST_CARD_ENABLED`, default off, read by the A2A worker only). Off, they add a
  card first and approve after it, as before. On, a new purchase of theirs goes `opened` -> `quoting`: the worker locks the price and
  parks it for the card choice with no saved card (`card_options` `{"first_card":true}`), and the read's `card_choice` has
  `"cards": []` and `"first_card": true`. The buyer sees the address and the most they pay, and `{"new_card": true}` with the
  approval's terms accepted (and the card step's with them: "One agreement for a new card") is their approval with the card they add
  next. That card is then the confirmed one, as every card added from the choice, and the partner's own approval page follows. The
  agent's view is `locking` with `next_action.kind = "card_choice"` where it was `needs_payment_method`. Not while
  `AGENPAS_BROWSER_MEMORY_ENABLED` is on (its offer is on the card step), for a VIC order, off the checkout path, or when the contact is
  not complete: those buyers add the card first. **Turn on** last: after a gateway that shows a choice with no cards, after `web` and
  every worker run this code. **Turn off** any time: a purchase that waits already goes on by what its row says.
- **The kind of card** (`AGENPAS_CARD_KIND_ENABLED`). A partner may have a card page of its own for one kind of card, so the kind
  must be known before the page opens. The buyer says it on the page, with the press that adds the card; the agent asks nothing.
  `card_networks` lists the kinds that can pay for this purchase (`payment_programs.networks_offered`: the programs that are on for
  its rail and currency), or only the one it already states; no field when none of them has a card page of its own (`own_card_page` on
  its row there: take it off once the partner's one page takes every card). The page lists each and sends the one picked as
  `card_network`: beside `new_card` here, or in the card step's consent (`POST .../consents`, step `card_binding`). It is stored as
  the purchase's stated method (`stated_payment_method`) in the same transaction as the press, and the worker opens the page for it.
  The first press wins: another kind after it, or one that is not offered, is 409 `card_choice_stale` / `consent_stale` with nothing
  recorded. Going back to the saved cards takes it back. While the partner's page for one kind of card is the one to open, the read
  carries `card_page_network` (`"mastercard"`), so the page can say it takes only that. A page that sends none goes on as before. **Turn on** after migration 342
  and after the gateway page that draws the buttons is live. The kinds are offered from the settings of `web`, and the page is opened by
  the worker from its own: give every worker `A2A_RAIL_MC_AGENTPAY_ENABLED` and `A2A_RAIL_CHECKOUT_STEP_ENABLED` first, and take
  them off last. A purchase whose stated Mastercard has no card page of its own in the worker (one of them off there, or
  another currency) ends as `failed` / `mc_checkout_disabled` before any page opens, never on the partner's ordinary page, which would
  save the card as one that cannot pay here.
- A compare-and-swap (`db/a2a_rail_ledger.confirm_card_choice`) on exactly the cards the write read just before
  it (a handle is fixed for its purchase, so a handle the page showed still names the same card), only while
  the purchase waits (`quoting`, no token, no pending write, not purged, not confirmed, the deadline not passed) and
  no worker holds it (a held purchase may be on its way to the token on the card it names).
  It sets the card, records `card_confirmed_at`, clears the deadline and makes the purchase due at once.

| Answer | When |
|---|---|
| 200 the unified view, with `card_choice` (`confirmed: true`) while it still waits | recorded, or the same card again (also after the worker moved on) |
| 400 `invalid_card_choice` | not exactly that body |
| 409 `card_choice_unavailable` | `AGENPAS_CARD_PICKER_ENABLED` or `AGENPAS_CONSENT_GATE` is off |
| 409 `consent_required` | the buyer has not accepted the approval step's terms yet |
| 409 `card_choice_closed` | not an A2A purchase, not waiting on a card, or another card was already confirmed |
| 409 `ship_to_changed` | only with `AGENPAS_DELIVERY_CHANGE_ENABLED` on: no `ship_to_ref`, or not of the details the purchase holds now (`POST .../ship-to` above) |
| 409 `card_choice_stale` | the handle is not one of the cards the purchase now offers, the list changed since the read, or the worker holds the purchase this moment: re-read and send again |
| 409 `new_card_added` | `saved_card` only: the new card is confirmed already, the purchase goes on with it |
| 409 `purchase_busy` | `saved_card` only: a worker holds the purchase this moment, nothing changed: send it again |
| 404 `purchase_not_found` / 401 / 503 `temporarily_unavailable` | as for the read |

A 4xx is re-wrapped by ErrorHandlerMiddleware: read `detail.error`. Calls no rail; nothing of the body is logged.

**Back to the saved cards.** A buyer who asked for a new card and does not finish the card page can go back to a card they had.
No switch and no migration: while it is possible the read (and the card-choice answer) says a top-level
`can_use_saved_card: true`, and a page that finds none shows no link. It is possible while the new card is waited for
(`quoting`, `needs_payment_method`), not confirmed, before any token, before the deadline, with an earlier card in the list;
never for a purchase paid from a limit, one held for a person, or a VIC order. A worker on the row for a moment does not take
it off the read: the write then answers `purchase_busy`.

- **One statement** (`db/a2a_rail_ledger.back_to_saved_cards`), under the row's lock: only while no worker holds the row and
  nothing is pending. The worker takes a finished card as the confirmed one under its claim, so only one of the two happens:
  the card is confirmed first (`new_card_added`), or it is not this purchase's any more, whenever it is finished.
- **What it writes.** `state = quoting`; `card_new_requested_at`, the partner page and its address, `last_error_code` (with it how
  often `bound` was sent and how many pages were opened over a failed one) and the order lock are cleared; `payment_method_id`
  names a card of before. **The deadline stays**, and every later card page of the purchase ends by it: going back and forth buys
  no time. The accepted terms stay accepted. The worker locks the order again and reads the cards again before the choice is
  offered, so the buyer sees the total as it is then.
- **A card added late** on the partner's page may be in that list (`late: true`), never selected: the card the purchase names is
  one the buyer had. When only late cards are left the choice is `choose_another`, with none selected; when no card is left at
  all, the purchase opens the page to add one again.
- **How often.** A purchase asks for a new card at most three times (`NEW_CARD_REQUESTS_MAX`). Going back stays possible after the
  last one; the choice then says `new_card_spent: true` and `{"new_card": true}` is 409 `card_choice_closed`.
- **Where it is kept.** In `card_options`, beside the cards (the ledger's BACK TO THE SAVED CARDS). A purchase that never went back
  has the same value as before. An older worker or web process reads such a row as one that offers no cards yet: nothing can be
  confirmed on it there, and a worker's next look writes the list again.

## `POST /agent/v2/commerce/purchases/{purchase_id}/delivery-details`

The email and address the buyer gave their assistant, for their A2A purchase that is open and waits for them (its
`next_action.kind` is `shipping_address`). `AGENPAS_CHAT_DELIVERY_ENABLED`, default off, read per request, and only while the
buyer can see and change them on the page before approving (`AGENPAS_DELIVERY_CHANGE_ENABLED`, `AGENPAS_SHIP_TO_ENABLED`, the
card choice) and shipping-address capture is on: with any of these off, 404 `not_available`. Same headers and scoping as the
create, and behind the same gateway dial. Calls no rail.

- Body, exactly `{"buyer": {"email"?, "shipping_address"?}}`, the create's own names. What the purchase has already may be left
  out. No terms are asked for first, as for an address sent with the create; the approval's terms stay on the page.
- **It fills only what is missing, once.** The page's form and the chat write through the same statement: whoever is first counts.
  Other details than the ones there are a 409; the buyer changes them on the page.

| Answer | When |
|---|---|
| 200 the unified view and `"delivery_details": "added"` or `"already_saved"` | saved now, or these exact details were there |
| 422 `invalid_delivery_details` with `field_errors` | codes `required` / `invalid` / `too_long` / `unsupported`, never a value |
| 409 `delivery_details_already_set` | the purchase has another email or address |
| 409 `delivery_details_closed` | it does not wait for them (any more), or another rail |
| 409 `purchase_ended` / `shipping_country_unsupported` | it is over / its market is not on now |
| 400 `invalid_request` / 401 / 404 `purchase_not_found` / 503 | as for the create and the read |

No answer, error or log carries a value.

## The item page and the chat

`AGENT_SELECTION_CHAT_CHOICE_ENABLED`, default off, read per call, and only with `AGENT_PRODUCT_SELECTION_ENABLED`
(services/product_selection_chat.py). Two things the buyer settles in the chat reach their open item page
(`POST /agent/v2/commerce/product-selections`, documented in routes/agent_product_selections.py):

- **The option.** The same `client_reference` with another `suggested_variant_id` and `"chosen_in_chat": true` moves a selection
  the buyer has not approved to that option: the picks and the quote go, and the version rises, so an approval of what the page
  showed before is 409 `selection_stale`. The same option again, or a call without the field, changes nothing.
- **The purchase.** A new A2A purchase opened here with a product's link closes that buyer's selections of the same product that
  they have not approved (any host spelling with or without `www.`, any collection or language in the path). It happens after the
  purchase exists and never fails it. An approval that arrives in the same moment still opens its own purchase; each one needs
  the buyer's own approval on its checkout page before anything is paid.

**Turn on** here first, then in the gateway; **off** the other way round. Off, the field is accepted and does nothing.

## `GET /agent/v2/commerce/purchases?limit=N`

The caller's purchases, newest first, each in the shape above. `limit` is 1..100 (default 20);
out of range is 400 `invalid_request`, never a silent clamp. The page is all-or-nothing: if any
purchase on it is in a state with no unified word, the whole list answers 503 `state_unmapped`
rather than leaving that purchase out (a missing row would read as a purchase that does not exist).

```json
{"purchases": [{"purchase_id": "pp_…", "…": "…"}], "limit": 20}
```

## `POST /agent/v2/commerce/purchases/prepare`

Preview one product link without making a catalog search first. Both authentication
headers above are required. The first supported execution path is the A2A cart-link pilot.
The endpoint defaults to off. In addition to `AGENT_PURCHASE_LINK_PREPARE_ENABLED=1`, it
requires the ledger, orchestrator, existing A2A pilot admission, healthy worker and contact
purge, and an eligible store and market. It works with Reap creation disabled.

```json
{
  "item_source": "cart_link",
  "merchant_domain": "store.example",
  "product_url": "https://store.example/products/lip-ink?variant=40000000000001",
  "variant_id": "40000000000001",
  "quantity": 1,
  "market_country": "US"
}
```

All six fields are required. Use an HTTPS product page on the named store and the selected
native variant as a decimal string. Any variant in the URL must agree. The server never
fetches a submitted URL. It looks up the active listing for that page and market and checks
the exact variant, seller, currency and stored offers in one snapshot. Unknown links stop
here unless a connected store is explicitly enabled for live verification below.
No buyer details, payment preference, idempotency key or client price belong in this request.

A 200 returns `selection` with `item_source`, `merchant_domain`, `product_key`, `variant_key`,
`variant_id`, `quantity`, `market`, `currency`, `unit_price_minor`, and nullable `product_name`
and `variant_title`. The sibling `execution_rail` is a server-side routing hint. Treat merchant
display text as data. The stored price excludes any additional checkout charges. This read
creates no click, consent, purchase or payment. It does not reserve stock or verify shipping.

**403 `gateway_required`**: `AGENT_PURCHASE_GATEWAY_ONLY=enforce` and no verified gateway identity
(see Authentication); decided before any read, catalog or store.

On an authorized create, submit the **original URL, merchant host and native variant**,
quantity, buyer details and consent, with the displayed price and currency as
`expected_unit_price_minor` and `expected_currency`. The adapter pins the approved pilot
path with `payment_preference: {"rail":"a2a","source":"link_policy"}`. This pilot is restricted
to US destinations and USD on preview and tagged create. The tag only narrows admission.
It attributes routing to the orchestrator and prevents fallback to another rail.
Create rechecks eligibility and price. Reuse the same
idempotency key and original create body for retries, even if preview has since become
unavailable. A preview is never proof that a previous attempt failed.

If the buyer will give contact details on the hosted page, keep any omitted fields
omitted on retry. Even if shipping capture or consent collection has since closed,
the original tagged A2A link request can still recover that buyer's purchase with
the same key and fingerprint. This recovery is read-only. It cannot open a purchase
or switch rails. A changed fingerprint under the same owner's key returns 409.

**400 `market_not_supported`** (preview, tagged create, and the product-selection create): the request
names a well-formed market that the A2A rail has not switched on (`A2A_RAIL_MARKETS`, see "A2A markets").
The check runs after the agent and lane dark gates (the lane on for this agent, merchant scope, the
tagged lane's own dials, the Shopify-only lane: each still the dark 404, market or not) and every
malformed-request check (a malformed market or selector is still `invalid_request`), and before the
store, seller and rail gates (the rail router, the store's eligibility, `seller_excluded` and the rest).
It reads only the request and that setting, so it reveals nothing about a store or a seller. On create
it runs after the key lookup, so a retry replays. Nothing is read from a store and nothing is written.
One builder answers it everywhere (`services/payment_orchestration/a2a_markets.py`
`market_not_supported_refusal`). The body names the field and the markets the rail serves
(`served_markets`: switched on AND in a currency the rail's token step reads, USD or one measured in
`a2a_rail.TOKEN_CURRENCY_FIELD`; today the US, plus CA when it is on). A market switched on in an unmeasured
currency (JP while the yen is unmeasured) is not listed; it is not refused here either, and the router drops it
(`currency_unmeasured`):

```json
{"error": "market_not_supported", "field": "market_country", "value": "GB", "supported_markets": ["US"]}
```

`field` is `market_country` (preview and the product-selection create), `buyer.shipping_address.country`
(create with an address), or `expected_currency` (create with no address, where the currency names the
market; the body then adds `supported_currencies`, the currencies of those served markets). The body
carries exactly these keys (and the app's `error`); the gateway reads exactly them. `value` is the code, upper-cased. A served market in
another currency (the US in CAD) is unchanged: the dark 404. The product-selection create still takes the
US only: a served market other than the US is `invalid_request`, as before. The gateway relays this as
`MARKET_NOT_SUPPORTED` (PIVOTA-Agent `docs/orchestrated-purchase-tool.md`). Catalog-ID creates keep their
own market answers (`shipping_country_unsupported` on the A2A door, which the gateway also relays as
`MARKET_NOT_SUPPORTED` with its `markets`; the router's `not_available_on_this_rail`).

New URL purchases on both existing paths recheck the agent's access to the resolved
seller even when the agent skips preview. This protection applies with preview off.
Existing same-owner attempts replay before the new seller checks.

### Opt-in live verification for previously unseen Shopify products

This separate capability is disabled by default. It accepts only a canonical
`https://store.example/products/handle` and an explicit Shopify variant ID in the existing
US/USD pilot. The gateway can remove matching variant and tracking parameters before
submission. The backend never follows the link. The original indexed path remains
available. A missing live proof, a catalog conflict, a suppressed product, a known but
unpriced variant or an inconclusive store identity cannot authorize a live purchase.

Both modes require seller permissions and US checkout eligibility. The table in `318_a2a_shopify_link_evidence.sql.disabled`
is a separate, manual prerequisite. All workers processing this queue must support
live evidence before the API switch is enabled. An old worker cannot resolve a live
product's exclusion brand from the catalog. Keep the table and compatible workers
while any live attempt can still be processed, even after disabling new attempts.

#### Public Shopify storefronts

`AGENT_PURCHASE_LINK_PUBLIC_SHOPIFY_ENABLED=1` on web enables a tokenless
[Storefront API](https://shopify.dev/docs/api/storefront/latest#tokenless-access)
query for a single unit on eligible US storefronts. No merchant installation, Shopify
token, product import or catalog write is required. The server accepts only exact
hosts on the checked-in US Tier B list unless the dynamic policy below applies. Existing pilot agent, market, seller scope,
merchant availability and exclusion checks still apply. The server resolves only
public IPs, pins those addresses for HTTPS, and never follows redirects. The query
contains the variant GID and US context. No buyer data or credentials are sent.

The primary host, shop ID, product URL, product ID and variant must agree. The
verified shop name and domain determine the observed seller via the pure ADR-009
identity function. The vendor can differ from the shop. Check both names against
exclusions and require either existing seller access or the dynamic purchase grant. This switch cannot
grant seller permissions. A configured installed shop cannot fall back to this path.

Public reads never request inventory scope. The variant and product must be available
for sale with no backorder, subscription, bundle or price break, and quantity rules
must allow exactly the requested unit. A request for more than one unit on this path
is refused. In the evidence table, `store_id=sf.<numeric Shopify shop ID>` identifies
a public proof. Its `shop_domain` is the primary storefront host and `available=1`
means that one unit was offered for sale. It is neither a count of stock on hand nor
a reservation. The installed-shop path retains the numeric inventory check.

Before activation verify migration 318 and compatible web and worker revisions,
the agent's approved seller scope, and direct Storefront connectivity from both
services. Keep the public switch off until those checks pass. On rollback turn off
new starts first. In-flight orders still use the public proof on the worker, so
retain the US host entry, compatible workers and evidence table while draining.

#### AgenPaz first-sight eligibility for approved agents

A product-link preview and a fresh tagged A2A start can check an unseen US
store without prior checkout measurements, prior card observations, a merchant
installation, a host allowlist entry or a catalog import. An affirmative preview
means an item can be offered for review. The store, shipping and payment partner
can still reject checkout. It makes no promise about a particular card.

**Permission.** Set `AGENPAZ_DYNAMIC_PURCHASE_AGENT_IDS` on web to the exact
approved IDs, also in `A2A_RAIL_PILOT_AGENT_IDS`. Leave empty during rollout.
This purchase grant can exceed a nonempty catalog scope. It never mutates the
scope. An explicitly empty scope, a checkout token and an unverified gateway
are ineligible. Keep merchant-restricted agents out. ChatGPT uses the bound
OAuth client and hosted terms. Chance.ai and future partners use their own
approved API key, verified buyer JWT and consent record. No new permission
applies to catalog calls, picker drafts or installed-shop credentials.

**Admission.** The gateway supplies `X-Pivota-AgenPaz-Policy: guest-browser-v5`
with its purchase OIDC identity. Web independently verifies the identity, agent
and buyer. An exact owner replay returns before fresh merchant reads.

- Keep seller exclusions, operator vetoes, open rail blocks, quarantine,
  marketplace, test-store and seller standing checks. Unreadable controls refuse
  admission. Variant stock and price come from the item.
- **Store verdicts come from live reads only** (migration 331,
  `agenpaz_store_verdicts`). Tier B and `merchant_purchasability` rows are not
  read. An unexpired store-side negative refuses (`AGENPAZ_STORE_NEGATIVE_DAYS`,
  default 7). A positive passes without a new first sight for
  `AGENPAZ_STORE_POSITIVE_HOURS` (default 24). With no verdict, the request's
  first store read is a first-sight check. A passed check or a completed
  checkout records a positive. A negative is recorded only for the store's own
  refusal: `card_not_accepted` (the item's Offer names only methods that are
  certainly not cards, read after the variant and stock match, or the checkout
  card for this merchant says so), `login_required` (a redirect to the store's
  sign-in page or the checkout card says so; a password box on a page is not),
  `no_guest_checkout`, `guest_cart_unavailable` (a fresh 401 on a cart action),
  `checkout_pay_disabled`. Card names match in any case and spelling; a
  method we cannot place records nothing. `card_not_accepted` and
  `guest_cart_unavailable` speak for one item: each is kept for that item and
  becomes the store's negative only when a second distinct item says it too. A
  first-sight negative never replaces an unexpired checkout positive. Our own
  errors, timeouts, a 403 (a WAF or challenge), a 405, a captcha or challenge
  at checkout, store 5xx and 429 answers, a confirm card naming another
  merchant and the budget below record nothing.
- **One shared store budget** (`store_fetch_budget`, rows of
  `crawl_egress_pacer`): one first sight per store host per
  `AGENPAZ_STORE_FIRST_SIGHT_SECONDS` (default 600); product reads have their
  own first-sight bucket per store host: `AGENPAZ_STORE_READ_FIRST_BURST`
  (default 3) back to back, then one per `AGENPAZ_STORE_READ_FIRST_SECONDS`
  (unset: the first-sight seconds);
  `AGENPAZ_STORE_HOST_PER_MINUTE` (default 12) requests per host, web and
  worker together; the web also has its own rate of that less
  `AGENPAZ_STORE_HOST_WORKER_RESERVE` (default 4) a minute, so the worker's
  reserve holds under sustained preview load;
  `AGENPAZ_STORE_AGENT_PER_HOUR` (default 120) requests per agent (the worker's
  are counted, never refused, and never reset the hour); and
  `AGENPAZ_STORE_AGENT_FIRST_SIGHTS_PER_HOUR` (default 30) first sights per
  agent. A first sight is given back when the store never answered. Reads are
  charged before their own timeout: a slow budget is a 429, never a refused
  item. A refusal is 429 `store_check_rate_limited` with `Retry-After` (until
  every bucket admits) and `retry_after_seconds`. The worker reserves a guest
  cart's six requests before the relay and, over budget, holds the purchase
  with nothing sent.
- Partner go-live (migration 333, hand-applied; dark). With
  `AGENT_PURCHASE_ACCESS_READ_ENABLED` on, an agent the periodic job approved in
  `agent_purchase_access` (production: every required check passing, including the
  owner's accepted partner terms; never by hand) is admitted on the A2A pilot
  list and the any-store URL purchase, as if named on
  `A2A_RAIL_PILOT_AGENT_IDS` and `AGENPAZ_DYNAMIC_PURCHASE_AGENT_IDS`. Those env
  lists stay the emergency override, and the read switch is the table's kill
  switch. A suspension (staff, or the job on a refusal, outcome-unknown or
  excluded-seller spike) refuses new creates within 30 s; a purchase already
  open finishes or expires as it would. Seller exclusions, rail blocks, host
  safety, run conditions and the per-purchase passkey apply as before.
- Chance AI's exact production registration skips the sandbox issuer and
  simulated purchase checks. The job still requires an active key, readable
  production issuer keys and current owner acceptance of the partner terms.
  It records `sandbox_waived=2` on approval. Earlier sandbox evidence stays
  in storage. Staff see three required checks. The partner API marks the two
  unused slots with `waived: true` and `passed: false`. No other agent or
  sandbox registration inherits this exception. Removing the exception alone
  does not revoke an existing production approval. Use the normal suspension
  process if access must stop.
- Starter caps, OFF by default: nothing is capped, and nothing is read for
  them, unless `AGENT_STARTER_CAPS_ENABLED` is on. On, while a table-approved
  agent's caps apply (until `AGENT_STARTER_CAPS_LIFT_AFTER_CLEAN_ORDERS`,
  default 20, completed purchases since its approval), a new create past its
  UTC day's
  `AGENT_STARTER_CAPS_ORDERS_PER_DAY` (default 10) orders or
  `AGENT_STARTER_CAPS_SPEND_PER_DAY` spend in the attempt's currency (default
  `USD:50000,CAD:70000,SGD:70000,AUD:75000`; a currency with no entry is
  refused) is refused 429 `agent_daily_limit_reached`. Failed, refused and
  expired purchases do not count; a replay is never capped. Only an agent on
  `A2A_RAIL_PILOT_AGENT_IDS` is exempt; being on another list (such as
  `AGENPAZ_DYNAMIC_PURCHASE_AGENT_IDS`) does not exempt an agent the table
  admits.
- The approved guest-card path requires neither UCP nor ACP. A negative census
  result, no published profile or an unavailable protocol service does not
  block it. An open merchant block still wins. The separate legacy run
  condition and other rails keep their policy. There is no new discovery
  endpoint, discovery key, relay requirement or protocol request.
- Preview reads the item without creating a guest cart or testing a card.
  A fresh start repeats admission and price checks before opening a purchase,
  with the exact seller persisted by migration 330. The worker rechecks
  the seller, item and bound checkout link or form even while grants drain.
- The payment partner runs guest checkout with the buyer-authorized card.
  Before the A2A checkout confirm action, require a single actionable setup
  response naming the same merchant, card brand and last four, with no
  reported login, guest or payment incompatibility. Cancel on mismatch.
  These are setup checks. The provider can still fail when it actually tries
  the merchant checkout. Preserve approval, amount ceilings, challenge
  recording and uncertain-write reconciliation. Never retry through another
  merchant, another payment path or an account login.
- Known Shopify items retain indexed seller, suppression, SKU and price checks.
  Conflicts with existing records cannot be used to create a new live identity.
- **One store, either spelling.** Every policy and fact check of this lane
  (host safety, store verdicts, the store budget, an operator's merchant off,
  open rail blocks, exclusions, seller standing) runs on the canonical host, one
  leading `www.` folded, so a fact recorded under `shop.example` binds
  `www.shop.example` and the reverse. The product URL's own host (bare or
  `www.`) is used only to bind and read the exact page, and only when it folds to
  the request's merchant; `www.www.` and any other host are refused.
- **Any item, any market** (`AGENPAZ_LIVE_ANY_ITEM_ANY_MARKET=1` on web and
  worker, default off). Every dynamic link takes the live proof, whether or not
  the item is indexed. The live read is the only source of price, variant, stock
  and currency; the index never prices this path (no live read is a refusal).
  The index is read for exclusion signals only: the sellers and brands of the
  indexed products matching the item (its own page in any stored spelling:
  either scheme, www or not, any case, a locale or collection prefix before
  `/products/<handle>`, a trailing slash, a query or a fragment; or its product
  or variant ID) go through the seller-exclusion check,
  every one of them; more than 200 refuses as `seller_check_unavailable`. A
  Shopify store is read in the buyer's market (Storefront
  `@inContext(country:)`) and priced in its presentment currency, which must be
  the market's. A market is served only when `A2A_RAIL_MARKETS` has it on and
  the token step reads its currency (USD or `a2a_rail.TOKEN_CURRENCY_FIELD`).
  The seller check, guest cart included, runs in the purchase's own market,
  and a checkout's store verdict is recorded only in the market its currency
  names. Otherwise prepare and create answer 400 `market_not_supported` (`field`,
  `value`, `supported_markets`, and `supported_currencies` when the currency
  named the market), before any store read. Preview lists every live variant
  (`variants`: id, title, options, price, availability); the order re-reads the
  buyer's chosen variant, and the worker re-proves it in its market. Store pages
  other than Shopify's stay US. Turned off, an open purchase made under it in
  another currency is held (seller_check_unavailable), never re-proved in the
  US; an open USD purchase of an item that is not indexed is re-proved by the
  legacy US live proof, as any dial-off live purchase is.
- **Known items enter the live path** (`AGENPAZ_KNOWN_ITEM_LIVE_ENTRY=1`, with
  the dial above; default off). A create naming our catalog's `product_key` (the
  gateway's `start_purchase` for a catalog row) by an AgenPaz agent, and a
  product selection's quote and approve, take the live path. The catalog row is
  a pointer only: the store host, its product page (the row's own, else its
  seed's, an https `/products/<handle>` page on that store's canonical host
  only; a `www.` twin is skipped) and where the read starts (the buyer's
  variant; else the named sku's; else the one variant every stored spelling
  folds to, from a bounded, ordered read that refuses past its cap). The buyer
  picks the variant: with none named, the store's live answer must list, in a
  whole list (no further page, not a full one), exactly one variant for sale,
  the one read, counting every variant whatever its price or currency, else
  `row_variant_ambiguous`; a page read (no Storefront API) cannot show that, so
  it is refused the same way. Price, currency, variant and stock come from the live
  read; no answer is a refusal, never the stored price, and no other rail may
  price it instead. The known-item create is admitted like a product link
  (gateway identity, verified key, the agent's grant, the store's checks) but
  without the policy header, which the gateway sends on product links only; a
  selection is admitted by its own internal key. ONE PROOF: a `door_read` riding
  along (the gateway's or the picker's) is checked (admitted by this path, fresh,
  this host, market, variant and product page) and never prices; a stale or
  unadmitted one is refused. The click records `catalog_product_key` and
  `price_source: live_read`. A key that opened a purchase replays it. A
  selection's eligibility (which options the item page lets the buyer pick) asks
  the same admission and not the catalog, so an option the catalog does not name
  stays choosable; only a `door_read` that refuses it, or prices it above the
  rail's limit, rules it out. On the catalog path too, eligibility refuses an
  option priced above that limit (`amount_over_limit`). It is a hint: the quote
  reads the price again and decides.

**Live page adapters.** Non-Shopify pages require one unit in US/USD. Use canonical HTTPS URLs
on the named public host. Public reads pin DNS, reject redirects and stale or
oversized responses, and send no credentials or buyer data. Migration 318 stores
the selection with the purchase. The non-Shopify key prefix is
`storefront_live:v1:` and its store ID binds platform, host, path, product, SKU,
name, brand and cart strategy. The worker checks the saved selection again before dispatch.

For a dynamic storefront page, supply the exact public identifier as a string of
1–64 ASCII letters, digits, underscores or hyphens, including at least one letter
or nonzero digit. Case, leading zeros and UUID punctuation are significant. The
Shopify variant, Woo Store API product ID and BigCommerce form ID stay positive
decimal strings of up to 20 digits. The native SKU used for BigCommerce checkout
comes from the verified item. An agent cannot replace that item with a guessed SKU.
Existing agent grants, merchant blocks, seller exclusions, market rules and the
buyer confirmation flow still apply. No grant or platform switch changes here.

Migration 334 requires 318 and 332. It widens product and variant IDs on both
the live evidence table and the order outcomes table to VARCHAR(64) in one
transaction, outside application startup. Preview and create refuse IDs over 20
characters until all four columns have the expected width and nullability.
This check reads only column metadata. A long ID that cannot fit an outcome
would otherwise permanently lose its product details during writeback.
Verify with 334 after the upgrade because 318 and 332 expect the original
widths. Roll back application changes via PR. Keep the wider schema while
either table retains a long ID. The down migration refuses to truncate data.

| Platform | Web setting | Required live selection |
|---|---|---|
| Shopify | `AGENT_PURCHASE_LINK_PUBLIC_SHOPIFY_ENABLED=1` | Tokenless Storefront query for an exact variant under `/products/<handle>`. |
| WooCommerce | `A2A_WOO_CHECKOUT_LINK_ENABLED=1` | A simple product on `/product/<slug>/`, matching Store API ID, brand, price, stock and limits. Uses the [checkout link](https://developer.woocommerce.com/docs/best-practices/urls-and-routing/checkout-urls/). The static Woo merchant list is unnecessary for this grant. |
| BigCommerce | `AGENPAZ_BIGCOMMERCE_LINK_ENABLED=1` | Canonical product page, native template, matching product controls with no options, and one in-stock USD offer. Scoped microdata requires matching Open Graph evidence. Uses [single-SKU direct checkout](https://support.bigcommerce.com/s/article/How-can-I-add-a-product-to-the-cart-with-a-link?language=en_US). |
| Structured links | `AGENPAZ_STRUCTURED_LINK_ENABLED=1` | One canonical Schema.org Product with the exact SKU, a single in-stock USD Offer and a [checkoutPageURLTemplate](https://schema.org/checkoutPageURLTemplate) tied to that SKU. |
| HTML cart forms | `AGENPAZ_GUEST_CART_ENABLED=1` on web and worker | Same exact Product and Offer without a template. A single unambiguous GET or POST add-to-cart form must bind that ID and one unit. |

Product routes include hyphenated root slugs, paths under product, product-page,
item, p, pd, dp, shop, store, listing, buy, sku, product-detail, goods or catalog,
nested pages, .htm, .html and .phtml pages and trailing /p. A product path
is bounded to eight segments and 200 characters. The adapter reads at most
2 MiB of product HTML and 512 KiB of Woo JSON. Inline JSON-LD arrays and graphs
may link a single product to local Offer, Brand and price nodes. The parser
never requests referenced URLs. Competing offers and conflicting prices fail. Native
adapters take priority. Only an absent native endpoint may lead to another
adapter. A declined item, malformed response, authentication failure or
challenge stops the attempt. Explicitly incompatible payment methods veto
the offer. A structured template can bind the item using a path such as
`/cart/{id}` or `/checkout?items={VARIANT_ID_1}:{Quantity_1}`. The agent
supplies only a product selector.

For rejected selections, HTTP 409 retains `row_variant_unverified`. An optional
`verification_reason` names a failed check from the fixed list in
`services/payment_orchestration/storefront_contract.py`. No merchant response,
cookie, page text or buyer data is forwarded. A Shopify shop is accepted at its
main address only. When it answers elsewhere on its own site (`www.` added or left
out, a `checkout.` subdomain), HTTP 409 `seller_identity_unverified` carries that
address as `main_host`: ask for `https://<main_host>/products/<handle>`. That
question is then the first look at the store. A shop that names another site is
refused without it. A store budget refusal uses HTTP
429 with `store_check_rate_limited`, `retry_after_seconds` and `Retry-After`.
Wait that long. For a create retry, reuse the exact request and key. Resolve
any earlier uncertain outcome first. For newly supported nonnumeric selectors
the request hash binds the exact page URL. Legacy numeric requests keep their
existing fingerprints.

Use the [local cart rehearsal](runbooks/agenpaz_deferred_checkout_rehearsal.md)
before considering a separate rollout of forms or private browsers.

**Deferred cart construction.** Start stores the product URL as a non-secret
anchor for forms. The selection hash covers the form method, action, item,
quantity and anti-forgery field names. Preview, start, replay, polling and
reconciliation never submit a cart form. Only the worker holding the pending
relay write can build a cart, after matching the buyer's active token. The
resolver receives no buyer, shipping or card data. A seven-second timeout,
failed proof or uncertain cart action aborts checkout without a second cart
attempt. The merchant may retain an abandoned cart until its own expiry.

- On a public Shopify variant the default remains the attributed permalink.
  Enable `AGENPAZ_SHOPIFY_CART_API_ENABLED=1` on the worker to use
  [cartCreate](https://shopify.dev/docs/api/storefront/2026-04/mutations/cartCreate)
  for approved first-sight purchases. Check the returned click, exact line,
  US country, USD unit and subtotal, and same-host checkout URL. A failed
  mutation never falls back to the permalink.
- For an HTML form the worker reads the same product afresh and submits
  only the bound fields and fresh anti-forgery values to a recognized cart
  action on that host. It can follow one cart page and one checkout entry
  redirect. It opens the resulting opaque checkout URL without the cart
  cookies and verifies the exact single item, quantity and USD unit from
  a Schema.org Order or embedded cart JSON with line and subtotal amounts.
  The partner receives only the validated URL as its cart input. Cookies,
  form tokens and that URL stay out of the purchase ledger. The click is
  attributed locally for forms. No merchant-side click tracking is assumed.
- Unsupported cart APIs, a Magento guest mask alone, ambiguous choice,
  cross-host handoff or unverifiable checkout stay closed. A successful preview
  cannot guarantee that the partner can pay.

**JavaScript and cookie-bound sessions.** Browser support is off by default.
The [browser contract](https://github.com/pengxu9-rgb/PIVOTA-Agent/blob/main/docs/guest-browser.md)
defines the private signed requests, network policy and payment partner integration.
Configure the dedicated `AGENPAZ_BROWSER_ORIGIN` and separate
`AGENPAZ_BROWSER_INSPECT_KEY` (web and worker) and `AGENPAZ_BROWSER_OPEN_KEY`
(worker only). Inspect runs before admission and again during worker checks.
It requires a single hydrated product and exact add control. Conflicting
static metadata vetoes the attempt. The worker alone opens a cart under the
pending relay write after matching buyer approval. No card, contact, cookie
or raw page data crosses the browser RPC.

- `AGENPAZ_BROWSER_CART_MODE=portable` verifies the rendered checkout from
  a second clean context. Only a verified opaque same-origin URL can pass.
- `AGENPAZ_BROWSER_CART_MODE=partner` additionally requires
  `AGENPAZ_PARTNER_SESSION_VERIFIED=1` on web and worker, and the partner's
  embedded browser service. The partner claims the exact page once using
  its existing checkout idempotency key and URL. It returns the private
  adoption receipt as `guestCartReceipt` on the checkout confirmation card.
  The worker cancels on a missing or wrong receipt. Never switch modes on
  failure. This requires partner certification before production activation.

**Rollout.** Deploy reviewed merges to main using their triggered workflows.
Verify web, worker and gateway versions, purchase OIDC audience, issuer bindings,
seller decision functions, migration 295, 318, 329 for hosted terms, 330 for
seller binding, 331 for store verdicts, and the `crawl_egress_pacer` table (251). Disabled migrations
need separate approval. Configure the following through the approved rollout.

- Verify the trusted purchase OIDC hop, both A2A token and checkout steps on
  the payment worker, and the partner's guest-card setup contract. Web and
  worker need working pinned product reads and access to the live seller
  checks (`seller_exclusion_for_row` from 303 and `seller_may_show_detail`
  from 304). Leave the shared `SELLER_EXCLUSION` rollout unchanged.
  All dynamic agents use live exclusion checks at preview, fresh start and
  worker execution, including when that switch is unset. A missing seller
  listing allows an attempt. An explicit exclusion stops it. If the live
  check fails, web refuses the request and the worker holds the purchase
  for retry. Neither can rely on a cached clearance.
  Keep the grant empty if the partner cannot complete guest checkout.
  Keep the VIC order path off for deferred carts. Deploy capable workers
  before enabling form reads on web. Keep worker settings stable until
  outstanding purchases drain, including during rollback.
- Enable only validated adapters and approved agent IDs. Check authenticated
  ChatGPT and partner previews independently. Stop for buyer approval before
  start. Roll back new grants first. Keep worker protections,
  exclusion checks and evidence available until in-flight orders drain.

#### Installed Shopify storefronts

Set `AGENT_PURCHASE_LINK_LIVE_SHOPIFY_STORES` on the web service and every A2A worker
to the same JSON list of exact bindings, for example

```json
[{"merchant_domain":"store.example","shop_domain":"fixture.myshopify.com","store_id":"store_example","merchant_id":"merch_example"}]
```

Use the verified primary storefront domain. For this pilot only apex-style hosts without
a leading `www.` are eligible. Each configured Shopify host, store ID and storefront must
be unique. The matching active `merchant_stores` installation must have its own
`storefront_access_token` in the credential blob. There is no fallback to a global
or Admin credential. Verify the token's
[product listing and inventory scopes](https://shopify.dev/docs/api/usage/access-scopes)
and the pinned [Storefront API version](https://shopify.dev/docs/api/usage/versioning).
The web service and workers need read access to the installation and egress to its pinned
Shopify API. Use the full migration including `shop_domain` and `click_id`. A partial schema
cannot enable new live selections. Only then can `AGENT_PURCHASE_LINK_LIVE_SHOPIFY_ENABLED=1`
on the web service admit new live selections.

#### Shared purchase checks

Prepare and each fresh tagged start independently issue one bounded, read-only
[Storefront variant query](https://shopify.dev/docs/api/storefront/2026-04/objects/ProductVariant)
on the selected Shopify host. Both require fresh US context, the primary domain,
exact online product URL, product and variant IDs, sellable stock for the requested
quantity, compatible quantity rules and a positive USD price. Backorders, bundles,
required subscriptions and volume pricing are outside this pilot. Inventory can include
pickup-only stock. The downstream quote must still prove shipping and the final amount.

The same attributed cart builder, money checks, consent and key transaction apply.
Purchase evidence records seller, store, canonical Shopify host, click ID, vendor, product,
variant, availability, amount, quantity and observation time in the purchase transaction.
No catalog rows are written. The worker verifies the original observation against the
purchase time and checks the exact cart, click, US address and seller exclusions. Before
the quote or token, before a relay that can start checkout, and immediately before a
checkout confirmation, the worker also obtains a fresh Storefront proof. Each query has
a 2.25 second deadline. A new observation must be at most 15 seconds old and match the
original item, quantity, vendor and price. Installed shops must still have an active binding. Public shops must still return the same shop ID and seller.

An unavailable proof before the quote, token or relay defers the send. A lost proof
after setup invokes the existing journaled cancel in the same step, before confirmation.
Only a confirmed cancellation ends that attempt. An uncertain cancellation remains held.
Pending writes, existing order polls and reconciliation never trigger a fresh selection
or resubmission. A same-owner key replay recovers its existing purchase without another
Shopify call. Never recover an uncertain response with a new key. Disabling new starts
leaves existing attempts eligible for verification. Removing an installation from the
worker allowlist blocks further sends for it, so retain that binding while draining.

Malformed selectors return 400. Disabled or out-of-scope requests return 404.
Unknown or ambiguous products, insufficient evidence, unavailable merchants and excess
amounts return 409. An unavailable selection read returns 503.

## `POST /agent/v2/commerce/purchases`

Opens a purchase on the rail `services/payment_orchestration/router.py` picks. **Dark**: unless BOTH
`PAYMENT_ORCHESTRATOR_ENABLED` and `AGENT_PURCHASE_LEDGER_ENABLED` are on, every request answers
404 `not_available`, with two exceptions decided after the key lookup (step 1 below): a same-key
same-body retry of the caller's own purchase, on either rail, replays it with the answer it gets
while the door is on, READ-ONLY (no consent, key or buyer write); and a changed body under the
caller's own key is the 409 `idempotency_conflict` that names its purchase. Anything else (a new
attempt, a malformed body, a missing end user or consent, another buyer's key, a refusal tombstone,
a key whose purchase is not visible) is the same 404 `not_available`, so a dark door is no probe.
Same authentication as the reads.

**Body**: the Reap create body (docs/reap_agentic_routes.md, `item_source`, `merchant_domain`,
`product_key`, `variant_key` (never the `<product_key>::canonical` placeholder: `409 row_variant_unverified`) or (cart link) `variant_id`, `quantity`, `buyer {email, shipping_address, consent_version}`,
`idempotency_key`, `expected_unit_price_minor` + `expected_currency`, `offer_code`, `return_url`)
plus an optional `payment_preference: {"rail": "reap" | "a2a"}` and an optional `payment_method` (below).

**`payment_method`** (dark: `PAYMENT_METHOD_CHOICE_ENABLED`): how the buyer said they want to pay,
`{"type": "card", "network": "visa"}` or `{"type": "wallet", "wallet": "shop_pay"}`. Which rail takes which method is one
table, `services/payment_orchestration/payment_programs.py`.
- **Off:** a new create that states a well-formed one is 400 `payment_method_not_available` with an empty `payment_methods`, and
  opens nothing: the same request without it may be sent (with a new key). It is never dropped without a word. A malformed one is
  ignored. A well-formed one is in the request's fingerprint either way, so a retry of a purchase opened while it was on replays.
- **On:** a malformed one is 400 `invalid_request`. Only a rail with a program that takes the method, and is on, is asked,
  in that method's order, and the decision's rule set reads `env_v1_method` / `env_v2_method`. When there is none, the answer
  is 400 `payment_method_not_available` with `payment_methods`, what this request could state instead (possibly nothing). It
  comes after the key lookup and before any write; when nothing that is on takes the method at all, before any read too.
  A stated wallet its rail cannot take for this agent, store or market is the same answer. Same key, other method: 409 `idempotency_conflict`.
  A program held to fewer currencies than its rail is not asked for a purchase in another one.
- **It is stored** as `stated_payment_method` on the rail's own purchase row, in the create's transaction (migration 342,
  by hand, BEFORE the switch: without the column a create that states a method answers 503 and writes nothing).
- **A card that is not the one stated** ends the purchase with `card_not_usable_here` when nothing on that rail takes it,
  before any token or checkout. It is never moved to another rail. A saved card of another kind is not picked for the buyer:
  they are asked for the one they named. A limit the buyer approved is outside this rule.
- **Settings**, which act only on a create that states a method: `PAYMENT_PROGRAMS_OFF` (program names, comma separated)
  and `PAYMENT_METHOD_ORDER` (`card:visa=reap_visa>a2a_visa; ...`). They remove or reorder, never add.
- **The processes.** The switch is read by the web only: it decides what is stored, and what is stored holds in the workers and
  after the switch goes off. `PAYMENT_PROGRAMS_OFF` and a program's own settings must be the same on the web, the A2A worker
  and the Reap poller: for Mastercard `A2A_RAIL_MC_AGENTPAY_ENABLED` and `A2A_RAIL_CHECKOUT_STEP_ENABLED`, both. A web without
  them refuses every stated Mastercard. Deploy the workers with this code before the switch goes on: an older worker does not read the column.

**Order of decisions**:
1. The request is normalised exactly as the Reap cart-link lane does it, and the **idempotency key
   is looked up first**, in the key table both rails share: a retry with the same key and body
   replays the ORIGINAL purchase on its ORIGINAL rail, whatever the router would answer today. A
   Reap original is answered by the Reap route, which replays it even while Reap's create is off (so
   does the loser of a same-key race to a Reap purchase); a different body is 409 `idempotency_conflict`, which
   names the key's purchase (`purchase_id`, `rail`) when it opened one, so the caller can read it.
   The stored fingerprint is keyed (`h2:` HMAC under `PURCHASE_REQUEST_HASH_KEY`), and it is spent
   once the key is past 71 h and its purchase is terminal: see docs/reap_agentic_routes.md.
2. A new attempt without the shown-money pair is 400 `invalid_request`, before the router. With no
   `PURCHASE_REQUEST_HASH_KEY` configured, a new attempt is 503 `request_fingerprint_unavailable`
   here, before the router and any write.
3. The router:
   - **An explicit `payment_preference.rail` is never silently changed.** An `a2a` choice the A2A
     rail cannot take is 404 `not_available_on_this_rail` (the Reap route's wording for an
     unavailable rail; the reason is logged, never returned) and is never sent to Reap. `reap`
     goes to the Reap route.
   - **No choice**: the A2A rail when it may take the request (its dials, the agent's pilot
     membership, a cart link with no offer code, the (merchant, market) proven list, a cap for the
     currency, and, while `PARTNER_AGENT_RUN_CONDITION_RAILS` names `a2a`, ADR-030 D11's run
     condition), else the Reap route, unchanged.
   - **The run condition (dark).** While `PARTNER_AGENT_RUN_CONDITION_RAILS` names `a2a`, a request
     that passes every other A2A filter has two records read for the host it names: a fresh stored
     "publishes an agentic checkout protocol" fact (`db/merchant_agent_checkout_facts`, migration 294)
     and no open challenge or block on the A2A rail (`db/partner_agent_merchant_blocks`, migration 295).
     Either one failing, or unreadable, drops the A2A rail with `agent_run_condition_unmet`: no choice
     goes to Reap (which applies its own run condition when `reap` is listed), an `a2a` choice is the
     404 above. Nothing is read for any other request, a replay included. The decision's rule set is
     `env_v2` while it is on, `env_v1` otherwise. Because the router answers before the A2A create
     runs, an `a2a` choice for a merchant that is both switched off and failing the run condition
     answers that 404 (`not_available_on_this_rail`), not `merchant_disabled`.
     Each read is bounded at 2 s, and the two run one after the other. With both rails listed and
     every read timing out, a request that goes to Reap can wait about 8 s longer: up to 4 s here and
     up to 4 s in Reap's own filter. A setting with an entry that is not a rail name (`reap;a2a`,
     `a2a-rail`) enforces only the names it does spell right, and logs one WARNING per value.
     **After create**, while the setting names `a2a` in the WORKER's environment too, the token rail
     worker reads the same two records again right before each send to the merchant (the VIC quote,
     the token request, the relay that carries the token into the checkout). Not met: nothing is
     sent, and the purchase ends with `merchant_not_eligible`: `refused` before the quote or the
     token, `failed` at the relay (a token was minted). At the relay, a record that cannot be read
     (and no definite no from the other) is not a failure: the purchase stays
     `awaiting_authorization`, its code ends `:merchant_check_unavailable`, the worker asks again
     on the next tick, and the approval page's deadline ends it (`expired`, `buyer_action_expired`)
     if the record stays unreadable. A checkout answered with a
     definite `captcha-failed` records a challenge for this rail and merchant (source `worker`)
     before the purchase fails, which closes the merchant to the A2A agent until an operator clears
     it on ADR-030 D11's evidence (`scripts/partner_agent_merchant_blocks.py`). The CAPTCHAs
     purchases met before the setting named `a2a` are recorded once, by an operator, with that
     tool's `backfill-captcha` (a gated one-off).
   - **No fallback after routing.** A request routed to the A2A rail that the A2A create then
     refuses (pricing, the Tier B verdict, the amount check, the buyer's details, ...) is REFUSED with
     that reason. It is never retried on Reap: the router decides once, before anything is written.
4. Reap: the request is handed to the Reap route, which answers in its own shape.
5. A2A: the Reap cart-link lane's checks (purchasability when enforced, an operator's disabled
   merchant row, the Tier B verdict, our catalog price and the shown-money check), the buyer's
   details by the Reap rail's own rules, the amount check (`amount_ok`: no spending cap, see Money), then our click and cart link,
   then the purchase and its key in one transaction (rolled back if another request wins the key).
   **One open payment per item.** In that transaction, under a lock per (agent, buyer), a purchase by the
   same buyer of the same item that was paid or may have been refuses this one: 409 `purchase_in_progress`
   with `purchase_id` and `rail` naming it, nothing written, the refused key not spent. That is one that is
   placing, held for a check, or with a money answer (`a2a_rail_worker.may_be_paid`); one still waiting for its
   buyer does not count (it can be replaced), and neither does one that completed or ended. One whose card details
   are going out this very moment is not refused here: the worker's check below stops the second. The item is read
   from the store link (`services/payment_orchestration/purchase_item.py`: the store and the variant; on Shopify the
   variant alone, which is numbered across all its stores), not from the catalog's key, the quantity or the
   idempotency key. **A new key is not a way around it**: read the purchase it names. A held purchase keeps refusing until a person closes it, and that includes a card decline the provider has
   not confirmed in writing (`checkout_payment_reached_declined`, ended only by `close-declined`, which has a switch of
   its own). With `A2A_RAIL_DECLINED_ENDS_ENABLED` a decline ends by itself, and the buyer can try again at once. The other holds written after payment was reported (`_CHECKOUT_PAYMENT_REACHED_CODES`), a money answer, and a
   payment write left by a crashed step before `paying` have no closing command yet: until one exists, that buyer
   cannot buy that item again through the same agent.
   **In the worker**, the same check runs again under the same lock, with the write-ahead of each send that
   carries card details to the store: two purchases of one item may both wait for their buyer, and both may be
   approved. The later one ends with nothing sent, `failed` / `duplicate_purchase` (`refused` before a token),
   also when the other one completed after this one was opened. While the other's details are going out, this one
   waits a tick (`...:duplicate_purchase_wait`) and looks again. Not covered: an earlier purchase of the item on the
   Reap or Shop Pay rail, another agent's, and the VIC order step (dark). A Shop Pay purchase is refused by an earlier
   A2A one when it is opened, but its own worker does not look again.

**403 `gateway_required`**: `AGENT_PURCHASE_GATEWAY_ONLY=enforce` and no verified gateway identity
(see Authentication); decided right after step 1's key lookup, so a retry still replays.

**Response** (A2A): `202 {"purchase_id": "ap_…", "rail": "a2a", "state": "<unified>", "rail_state": "opened",
"poll_after_seconds": 5, "variant_title": …}`. Read it with the GET above.

**404 bodies differ on purpose**: `not_available` is this door being dark; `not_available_on_this_rail`
is the door being on and an explicit rail choice that cannot be honoured (the Reap route's word for an
unavailable rail). Neither names a reason, and neither opens anything.

## A2A markets (`A2A_RAIL_MARKETS`)

`services/payment_orchestration/a2a_markets.py` is the one table of the markets the A2A rail can take; the
door, the address write, the router, the worker's token and ceiling steps and the checkout relay all read it.

- **Switched on by config, one market at a time.** `A2A_RAIL_MARKETS` (comma-separated, read per call, on
  web and worker alike) names the markets that are on. Unset or blank: the US only, exactly as before. A code
  not in the table is ignored and logged as a WARNING (`USA` turns the US off: check the log after a change).
  Set to anything, it is the whole list (`CA` alone switches the US off).
- **Currency is the market's.** The router takes the rail only when the shown currency is the market's own
  (`currency_market_mismatch` otherwise: a Canadian address shown in USD never takes it). The address write
  refuses a country other than the market of the purchase's currency (`country: unsupported`), and the worker
  refuses one before anything is minted (`shipping_market_mismatch`) and never builds the relay with one.
- **The table:** US, CA, AU, NZ, SG, JP, KR, TW, HK. Each market's currency is the market registry's
  (`config/market_registry.json`). The rail prices a cart link through the Reap lane's loader with its own
  market's currency, so KR and TW are priced without joining the Reap lane's market map (which is also the
  merchant directory's list of Reap's agentic markets: Reap is not advertised there).
- **Addresses: no rules of ours.** Which address fields a purchase needs, and in what format, is the store
  platform's to say (its checkout answer), and Visa validates what it is sent (VIC: a country code, a postcode
  where the country has one). The rail requires only the fields its checkout relay sends (`firstName`,
  `lastName`, `phone`, `addressLine1`, `city`, `country`). A region the buyer gives is sent as `state` and a
  postcode as `zip_code`, exactly as written; with none, neither is sent.
- **Money.** A purchase is priced, minted and checked in its market's currency, in that currency's minor units
  (yen and won are whole units). Nothing is converted. **The caps are optional** (the owner's decision: the
  target is no spending cap of ours; the buyer approves the maximum and the card issuer authorises it).
  `rail_router.amount_ok` always refuses a number that cannot be a price (not a positive whole amount, or over
  `AMOUNT_SANITY_MAX_MINOR`, 10^9 minor units) or a currency whose market is off: at create
  (`amount_over_limit`), on a quote's all-in total (`vic_quote_over_limit`) and on the checkout ceiling
  (`checkout_ceiling_over_rail_limit`). Each cap applies only while its env is set; unset or blank, there is
  none:
  - `A2A_RAIL_MAX_TOTAL_MINOR` (web and worker), per currency (`USD:3000,CAD:4000`), at the same three places. Set
    with no entry for the currency: refused. Set but naming no usable cap ("lots"): the router drops the rail
    (`amount_limit_unset`).
  - `A2A_RAIL_CHECKOUT_CEILING_MAX_MINOR` (worker), on the checkout ceiling (`checkout_ceiling_over_cap`).

  Removing either value is the owner's flip (rollback: put it back). The ceiling's envs
  (`A2A_RAIL_CHECKOUT_TAX_ALLOWANCE_BPS`, `A2A_RAIL_CHECKOUT_SHIPPING_ALLOWANCE_MINOR`, and the cap while set)
  take `CUR:value` entries. A bare value is USD's, as before, and only as the first entry; the defaults are USD's only. A
  thousands separator ("2,000") or any other stray entry makes the whole value unusable (logged): USD takes
  its default, as a bad value did before, and every other currency is refused. Any other currency needs its
  own usable entry in both allowances (and in the ceiling cap while it is set), or its purchases are refused `checkout_ceiling_unconfigured`.
- **The final total.** The worker completes a checkout only on a total it can read in the purchase's currency
  (`a2a_rail_worker.checkout_total_minor`). Outside USD it reads only marks that name one currency: the ISO
  code ("CAD 25.00", "25.00 CAD") and symbols no other currency uses (CA$, C$, A$, AU$, NZ$, SG$, S$, NT$,
  HK$, JP¥, ₩, 円, 원). A bare "$" or "¥" is not read. Any other spelling is held for a human
  (`checkout_total_*`), never guessed.
- **The confirm card and the setup prose.** USD purchases are read exactly as before (`checkout_amounts`). In
  any other currency no confirm card or prose shape has been measured, so ANY amount on a card or in the prose,
  in any currency or script, is refused before anything is submitted (`confirm_card_refused_outside_usd`,
  `text_amount_shaped`): a currency symbol or code next to a number ("$15.00", "JPY 1500"); a number followed
  by 円 / 원 / 元 / 幣 / 蚊 ("1,500円", "1500 円", "100港幣", "100 港元整", "330 新台幣", "100 蚊"; a spaced bare 円 / 元 /
  蚊 with a Han character after it begins a word or place, "2 元朗", "1 蚊帳", and is not an amount); 港幣 or 新台幣 before a
  number ("港幣 100"); a market's code in any case ("100 hkd", "NTD 330") or by yen / won / dollars ("15 Canadian dollars"); a total word, English
  or CJK, before a number ("合計 1500", "お会計は1500です", "Order value 1500"), on a card also as a key
  ({"合計": "1500"}). Addresses, postcodes, quantities and dates are not amounts ("1-2 円山町", "〒150-0043",
  "Qty 2"). No positive ceiling refuses too. A card that shows no amount (the measured card) proceeds on the
  token cap.

**Before a market goes on**, in the sandbox, for that currency:
1. One token: the cap the provider echoes equals the `amount_cents` we sent, read in that currency's minor
   units (the yen and won cases decide between ×1 and ×100). Outside USD the worker names the currency on
   `token-setup` and on the picker's select (`"currency": "CAD"`), and only for a currency in
   `a2a_rail.TOKEN_CURRENCY_FIELD`. Another one never takes the rail: the router drops it before the purchase is
   opened (`currency_unmeasured`; with no choice the request goes to Reap), and the worker still refuses it before
   anything is sent (`token_currency_unmeasured`) for a purchase opened before its currency left the set.
   Measured for CAD on the sandbox (2026-12-15): with the field, the approval page showed the amount in CAD, read as
   cents; without it, not in CAD. USD sends no field, as before. Through the card picker (a token-setup that names
   no card, then the picker's select): the select ignores currency (12.37 USD when only the select named CAD); the
   token-setup's currency survives the picker (12.38 CAD). So the token-setup's field decides. The select still
   names it: harmless, and the shape the rail answered with.
   Measured for SGD and AUD on the sandbox (2026-12-16, production's shape): the approval pages showed 12.41 SGD
   and 12.42 AUD for amount_cents 1241 and 1242. NZD was accepted by `token-setup`, but the provider's approval
   page refused it ("Currency NZD is not supported for Visa hosted payment"), so NZD is not in the set and NZ
   cannot go on this path.
   Measured for HKD the same way (2026-12-17): the approval page showed HK$12.46 for amount_cents 1246. KRW was
   refused by the provider's approval page ("Currency KRW is not supported for Visa hosted payment"), so KR cannot
   go on this path either. JPY was taken, but the approval page showed 12.44 yen for amount_cents 1244: the
   provider reads the amount as hundredths even for the yen, which the rail keeps in whole units. Sent x 100 it
   reads right (2026-12-17: 124400 showed 1,244 yen, 1245000 showed 12,450 yen), so the token request sends the
   yen x 100 (`a2a_rail.TOKEN_AMOUNT_HUNDREDTHS`, `token_amount_cents`); every other amount stays in whole yen.
   The provider has since stated the rule (2026-12-17): every amount field on its API is in hundredths of the main
   unit whatever the currency, and a token's limit and the payment drawn on it use the same units, so a draw
   within the limit passes and one over it is refused. The reusable-Visa path's wire module sends its
   amounts as stored; it is USD-only today, and a zero-decimal currency there needs the same x 100.
2. One checkout end to end: the address fills the store's form (a region given as `state`), and the
   `checkout.result` total reads (`checkout_total_minor`) or is held. A store that refuses the address answers
   in its checkout, and that answer is what the buyer is shown.
3. The ceiling's two allowance entries set for its currency, and an entry in each cap that is set.
4. The merchant's own facts for that market, as for the US: its `A2A_RAIL_MERCHANTS` entry, a fresh
   purchasability fact and the daily cart-link (Tier B) verdict for the market.

Then add the market to `A2A_RAIL_MARKETS`, on web and worker, as its own go.

**Switching a market off stops NEW purchases only.** A purchase there that is still `opened` or `needs_payment_method`
ends at the worker's next step, before any new call (`opened` -> `refused`, `needs_payment_method` -> `failed`, both
`shipping_country_unsupported`; a pending write is resolved first, and a held row stays held), and its address form is
no longer offered. A purchase that already holds a payment token is NOT stopped by `A2A_RAIL_MARKETS`: the token and
checkout dials and the run condition stop it, and those dials act on every market at once.
- **Switch order** (both services read `A2A_RAIL_MARKETS` per call: web's door opens, the worker ends): turning a market
  ON goes to the worker first, then web; turning one OFF goes to web first, then the worker. Otherwise a purchase opened
  in the gap is ended on its first step.
- **An unreadable value** (naming no market, or any code outside the table: `USA`, `US;CA`, `,`, `GB`) ends nothing:
  what was meant cannot be told. The door still refuses new purchases by it; the worker waits for a readable value.
- **Until the worker's next step** a `needs_payment_method` purchase in a switched-off market still offers its card
  page and the card terms; only the address form (and its write) is withdrawn at once.

## Operations

- Turn on, in this order:
  1. Backfill while the dial is still off (the table exists from the self-heal; the backfill is
     idempotent and safe beside live traffic): `python scripts/backfill_agent_purchases.py --dry-run`,
     then without `--dry-run`.
  2. Set `AGENT_PURCHASE_LEDGER_ENABLED=1`. From then on the Reap create route writes each new
     purchase's parent after its own commit (best-effort and bounded at 1 s on Postgres; a failure
     or a timeout is logged and never affects the purchase).
  3. Run the backfill once more for purchases opened between steps 1 and 2.
  Reads also heal: a single read heals that purchase, and a list read heals that owner's newest 100.
  Every heal goes row by row: a purchase whose parent cannot be written is logged and skipped, the
  rest are still healed, and that purchase is left alone (per process) for 10 minutes by the backfill
  and the event job, and for 30 seconds by list reads, before it is tried again. Five failures in a
  row end that heal run. The backfill script prints `failed=` per batch, carries on past failed rows,
  and exits 1 if any row failed. **Exit 1** means some Reap purchases still have no parent: the purchases
  themselves are untouched, but those rows are missing from the unified list until healed. Its last
  line is `done parented=… failed_attempts=… missing_parents=…`; the WARNING lines
  `reap parent heal failed purchase=rp_… error_type=…` name each one. Fix the cause, then run the
  backfill again until it exits 0 (`missing_parents=0`).
- Turn off: unset the dial. The table stays; nothing reads or writes it.

### How soon an A2A purchase moves (`A2A_RAIL_FAST_STEPS_ENABLED`)

Read by the **worker** only, default off. Off, the worker makes one pass every `A2A_RAIL_POLL_INTERVAL_SECONDS` (20): one step
for each due purchase, one purchase after the other. On (`services/payment_orchestration/a2a_rail_loop.py` runs the
steps, `a2a_rail_pace.py` holds the numbers):

| | Off | On |
|---|---|---|
| The worker's own next step | the next pass, up to 20 s | about 1 s |
| Purchases stepped at once | 1 | `A2A_RAIL_STEPS_AT_ONCE`: 4 (1 to 10), each of another buyer. One buyer's purchases, and the requests to one store, still go one after the other; the purchases at one store leave a place free, so that a slow store holds up no other |
| The buyer is on the card page | looked at every pass | first after 10 s, then every 5 s; every 10 s from 3 minutes, every pass from 10. The times of the "card added?" message (60, 180, 420, 900 s) stay |
| The buyer is on the approval page | first asked at 30 s, then every pass | first asked at 8 s (`A2A_RAIL_EARLY_PAID_SECONDS`, up to 25; 0: at 30 s, as when off), then as above. A "no" before 30 s decides nothing (`paid_sent:1:<variant>:not_yet`). Mastercard's first ask stays at 30 s, unless `A2A_RAIL_MC_EARLY_PAID_SECONDS` (default 0: off; up to 25, meant to be 8) says sooner: then the same, and its refusals before 30 s decide nothing either. Unset while a purchase waits after that early ask: its next one is at 90 s |
| The order is being placed | every pass | every 5 s |
| A read or a check failed | tried again after 60 s | after 5, 10, 20, 40, then 60 s |
| The seller check right before the submission could not be made | the purchase ends | made once more 2 s later; still not made, the purchase ends |
| A new worker's first look | 20 s after it starts | 5 s |
| A release cuts a token relay before the checkout's setup went out | held for a person | the next worker goes on asking (`paid_sent:<n>:await_unseen:paid_unseen`). If the answer that was cut was the one with the token and the provider does not give it again: as after any unread `paid`, held when it says only "active", failed (nothing charged) when the token comes without its card |

A step, its checks, what is written before each send and what holds a purchase for a person are the same code either way. Two
workers, as during a release, never step the same purchase: the claim decides, one conditional UPDATE a purchase.

- **What slows it down.** The provider publishes no request limit, so the purchases that only wait (for their buyer, for the
  store, for a read to work again) share about `A2A_RAIL_LOOKS_PER_MINUTE` (60; 10 to 600). That is five buyers at the full pace.
  With more, everybody is looked at less often, all by the same factor: 40 buyers who have just got a page, each about every
  40 s. A step that moves a buyer on (some eight requests in a purchase's whole life) is never held back and comes on top; so does
  the first look at each purchase after a worker started. One 429 from the provider, on any request: for 5 minutes the "off"
  numbers, a quarter of those looks (the ones already planned go out one by one, four seconds apart) and one step at a time, and
  the line `a2a_rail_pace: the provider answered 429`.
- **How long it goes on trying.** A purchase in `opened` still ends after 20 tries (`attempts_exhausted`, `reconcile_exhausted`),
  but with the switch on only once it is 800 s old too, as long as 20 passes took: the tries come sooner after one another.
- **The store's budget.** A live link's store is read about every 15 s while its buyer is on the approval page (every pass when off),
  and always again right before the submission. The worker charges those reads to the agent's hourly budget too: set
  `AGENPAZ_STORE_AGENT_PER_HOUR` on the worker to the web's value.
- **The database.** With nothing due, one indexed SELECT a second, and the sweeps of a pass every 20 s as before.
- **When the worker stops (a release).** What a step in flight has to write down (a claim given back, a cut relay resolved) is
  written before the database closes: `services/audit_scheduler.stop_scheduler` waits up to 4.5 s for the runs it cut, of every
  job, with the switch on or off. Before, those purchases stayed claimed for 10 minutes.
- **Turn on:** set it on the worker and roll a revision. The first run logs `a2a_rail_loop: fast steps on:` once per process. **Turn
  off:** unset it. A purchase in flight goes on either way: its code and its counts mean the same to both.
- **Lines to look into:** `stepped 12 times in 20s and is due again; it waits a tick` (a purchase that goes round without getting
  anywhere) and `it did not stop after its run was cut; left to the requeue` (its claim frees itself after 10 minutes; the alert
  "A2A purchase poller failing" counts it). `one look failed, made again in 3s` alone needs nobody: the second in a row says
  `claim sweep failed`, which the same alert counts, and the third ends the run.

### Checking an approval on staging without a store (`A2A_RAIL_STOP_BEFORE_CHECKOUT`)

The provider's test service has no test store: with the checkout step on, a test purchase goes on to a real store. Set to `1`
on the **staging worker**, the purchase takes the real path (the same token request, the relay, the polls) and ends right
before the cart and `checkout.setup`: `failed`, `checkout_card_unavailable:stopped_before_checkout`, and the worker's line
`approved token not relayable purchase=… reason=stopped_before_checkout`. That code is reached only after the approval counted
and its token came with a card and its three-digit code. Nothing goes to the provider's checkout or to the store (the product
page is read, as in every purchase). Only empty, `0`, `false`, `no` and `off` are off: any other value stops, so that a typing
mistake sends no test to a store. In production the setting does nothing. The worker says once, at its first run, that it is
on: `a2a_rail_purchase_poll: A2A_RAIL_STOP_BEFORE_CHECKOUT is on`. Unset it after the check.

### The post-order write-back (`AGENPAZ_ORDER_WRITEBACK_ENABLED`, migration 332)

Peng's rule (12-16): an order is placed without its offer in our commerce index; the product and seller are
added afterwards, with conversion data. `db/agenpaz_order_outcomes.py` does that for the A2A rail.

- **What:** one row per completed live-path AgenPaz purchase (`agenpaz_seller_id` set, live evidence from 318) in
  `agenpaz_order_outcomes`. Each row records:
  - the store (`store_host` with `www.` folded, `shop_domain`) and the seller (`seller_id`);
  - the product and variant the live read bound (`product_key`, `product_id`, `product_path`, `variant_id`, and
    `item_ref`, the digest `agenpaz_store_verdicts` uses), plus titles and brand;
  - the price that read proved (`unit_minor`, `quantity`, `currency`, `market_country`, `read_at`);
  - what was paid (`paid_total_minor`), when (`ordered_at`, `ended_at`), and the agent that sent it (`agent_id`).
- **Paid orders only:** a purchase that failed, was refused or expired leaves nothing here, because its price was read
  at the store and never paid. How it ended stays on the purchase itself. Rows written before this rule can still hold
  other outcomes, so a reader must ask for `outcome = 'completed'`.
- **No buyer data:** the row holds no email, name, address, phone, buyer reference, card, token, order number,
  link or click.
- **Pointers and evidence, never truth:** nothing reads the table to price, admit or refuse a purchase, and nothing
  is written to `catalog_*`. A catalog row would make the item "known" and send the dial-off lane to the indexed
  price. `tests/test_agenpaz_order_outcomes.py` fails on any new reader of the table.
- **When:** the A2A rail worker writes at the end of every tick, after its steps. It writes purchases that completed
  in the last 30 days and have no row yet, at most 25 per tick. That covers purchases completed by the worker and by
  an operator.
- **Bounded:** the sweep must never delay the next tick's money steps.
  - On Postgres each statement runs in its own transaction with its own `statement_timeout` (2 s for reads, 1 s for
    writes), so the server ends a slow statement and nothing is cancelled from the client.
  - No write starts after 3 s; what is left waits for the next tick.
  - The read of due purchases uses 332's partial index `ix_a2a_rail_purchases_agenpaz_ended` (dynamic purchases in
    a terminal state, by `terminal_at`) and reaches the evidence and this table by primary key.
- **Retention:** a row is kept 395 days (13 months) after its purchase ended, then the same sweep deletes it, at most
  500 a tick, using `ix_agenpaz_order_outcomes_ended_at`.
- **Idempotency:** the key is `purchase_id`, written with `ON CONFLICT DO NOTHING`.
- **Failures:** the write-back is best-effort and never touches the purchase. A failure that may pass later (a
  timeout, a lost connection, the table missing) is logged by error type only and retried on the next tick.
- **Written once or skipped once:** a purchase whose pointers cannot be named, or whose row the database refuses for
  its data (SQLSTATE class 22 or 23), gets a skip row instead: `skip_reason` (`no_pointer` / `unwritable`) and no
  pointer or evidence column (a CHECK enforces all or none). It is never due again, so it can never hold up the
  purchases behind it in the oldest-first batch.
- **Turning it on:**
  1. Apply 332 (`db/migrations/332_agenpaz_order_outcomes.sql.disabled`, gated one-off,
     `scripts/ops/apply_parted_migration.py`). It has three parts: the table, the purchases index (built
     `CONCURRENTLY`, so purchase reads and writes go on), and a verify part that must pass.
  2. Set `AGENPAZ_ORDER_WRITEBACK_ENABLED=1` on the payment worker. Off (the default), the write-back issues no
     query. On without the table, it logs a WARNING each tick and writes nothing.
  3. Rows for purchases that completed in the previous 30 days are written in the first ticks.
- **Turning it off:** unset the switch. The table stays. To reverse 332, use
  `down/332_agenpaz_order_outcomes_down.sql`, which refuses while any row exists. It drops the table and both
  indexes; dropping the purchases index locks the purchases table for an instant, under a 5 s lock timeout.

### The Shop Pay rail's schema (`SHOP_PAY_RAIL_SCHEMA_ENABLED`, migration 316, ADR-036)

Migration 316 builds the Shop Pay rail's two tables (with their guard trigger) and widens two CHECKs of the LIVE
`agent_purchases` (rail `shop_pay`, executor `ucp_complete`). It is HAND-APPLIED ONLY:
`db/migrations/316_shop_pay_rail_ledger.sql.disabled`, which the boot migration runner never reads, on any host (a
plain `.sql` would be applied wherever the full startup runs, staging included). And on Postgres the boot heal builds
none of it while `SHOP_PAY_RAIL_SCHEMA_ENABLED` is off (the default, read at startup). So a deploy never applies 316.
Nothing reads the two tables until then: the door refuses `shop_pay` before any read, and the legacy buyer-hash lookup
and the staging scrub skip a table that is not there. (SQLite, local and test databases only, always builds them.)

**In this order**:
1. Apply 316 by its kit, under its own go (copy pattern; the kit first reads that `ck_agent_purchases_rail` already
   lists `'a2a'`, migration 268), with `scripts/ops/apply_parted_migration.py` (dry run first, then `--apply`). Its
   parts: `1-tables` (new objects only), `2-parent-checks` (the parent's two CHECKs re-added NOT VALID under a 500 ms
   lock_timeout, skipped where they already read the new lists), `3-parent-validate` (VALIDATE, which lets reads and
   writes go on). A lock timeout rolls back that part only: rerun from it.
2. Set `SHOP_PAY_RAIL_SCHEMA_ENABLED=true` (a restart). Every boot after finds 316 built and its heal issues no DDL
   (`tests/test_shop_pay_rail_schema_flag_postgres.py`).
3. Only then the rail's own dials (`SHOP_PAY_RAIL_ENABLED`, `SHOP_PAY_RAIL_CREATE_ENABLED`), each its own go.

Turning the flag on BEFORE step 1 makes the next boot build 316's objects itself (guarded, under the heal
lock_timeout): don't. Turning it off again changes nothing: the boot then runs no heal, and the tables stay.

**Rollback once 316 is applied**: the oldest image that may run is the one that ships 316 (this PR). An older image's
boot heal compares `agent_purchases`' CHECKs with 268's exact text and would narrow them back to `('reap', 'a2a')`,
refusing every Shop Pay parent row. Taking 316 out is its down file,
`db/migrations/down/316_shop_pay_rail_ledger_down.sql`, applied as a gated one-off under its own go by the same runner
as 316 (`scripts/ops/run_oneoff_job.sh scripts/ops/apply_parted_migration.py <the down file>`, dry run, then
`--apply`). It is one part in one transaction, and it refuses while any Shop Pay row exists.

### Held A2A checkouts (operator path)

The A2A rail's checkout step HOLDS a purchase whenever it cannot prove what happened at the rail provider:
a setup or confirm whose answer nobody saw (`checkout_setup_unresolved`, `checkout_confirm_unresolved`),
a `paid` sent through the relay whose step was cut, a total it cannot verify, and the other codes in
`a2a_rail_worker._CHECKOUT_HOLD_CODES`. A held purchase stays in `paying` (the agent sees `placing`) for
good: no sweep ends `paying`, and **nothing ends a hold automatically** except one READ: for a hold whose
cause is an answer nobody saw (`a2a_rail_worker._CHECKOUT_LOOKUP_CODES`: setup / confirm / cancel unresolved,
the pending check, paying without a task, a prose / unrecognised / error-card confirm answer), the worker
asks the provider `checkout.lookup#submit` with our idempotency key (`pvt-<purchase id>-checkout`), read-only,
in its own conversation. The first lookup comes when the hold's own park ends, about 10 minutes after the
hold (`POLL_PARKED`); then again each time the time in `paying` has doubled, within 4 hours, and at most 9
times per purchase, ever: each one is counted BEFORE it is sent (`checkout_lookups`, migration 290), so a
crash in the middle of one still counts. An answer for the task the purchase recorded from ITS OWN confirm
answer (bound) goes through the ordinary result rules: completed only on a verified total in the row's
currency (a `currency` field naming another one is unverified) with the approved item's own price (below), a held
code stays held, a "not submitted"
fails it, an await goes back to polling. **N1 IS CLOSED BY "NO UNBOUND COMPLETION"**: the provider (11-19)
creates a checkout task only after our confirm, and a lookup answer echoes nothing we sent (no idempotency
key, checkout URL or merchant; its `card_last4` names the card, not the purchase), so an answer for a task
the purchase never recorded (unbound) cannot be verified as ours. It never completes the purchase, never
records an order id or a total, never adopts the task, never fails it and never makes it "not charged": the
hold stays, whatever it says. One that says the checkout succeeded or payment happened (`success: true`, or a
`result_status` / `status` that says paid, completed or payment-reached; a `state` only when it itself names a
payment, never `completed` alone, which is the task's lifecycle) moves the hold to
`checkout_payment_reached_unconfirmed`, which resolve-held refuses. Exact binding (an `idempotency_key`
echo) comes back only in its own review, once the provider confirms it. A result's status is read from
`status` or the documented `result_status` (both present and different: unrecognised, held); the fields
not read (`errors`, `duration_ms`, `card_last4`) are ignored and never stored; `subtotal` is compared and never
stored, and `shipping_fee` / `tax` are kept only on a completed purchase whose parts add up to its total.
**The approved item's own price**: the approved amount is a maximum, so an order for a dearer or a cheaper item can
fit inside it. A result whose `subtotal` reads as another amount than the approved unit price times the quantity is held as
`checkout_item_price_mismatch`. One with no `subtotal`, or with one that is not a readable
amount in the purchase's currency (an amount that names another currency is one of these: the total was already read in
the purchase's own; a bare "$" or "¥" is the purchase's currency only beside the answer's own `currency`), completes on its
verified total, and logs one line to count (`checkout completed without an item
price`: the subtotal's type and masked shape, the card network, the store type; never an amount). So does the right item
price under a lower total (an order discount, store credit: `checkout completed below its item price`).
The hold keeps, for the person who settles it, the store's order number, the verified total, and shipping and tax when they
add up to it; staff see them, the agent and the buyer do not, and `resolve-held` never ends a row that carries an order
(`an_order_is_recorded`). Right orders that are held as well, because a result does not tell them from another item: a
store discount taken inside the subtotal; a subtotal that shows one unit's price for several; a subtotal before tax where the
approved price includes it (or after tax where it does not); shipping inside the subtotal; an amount in cents. An option
that costs the same is NOT caught: a
result names no item, so that needs the store's own order record. The check is on this checkout path only, after payment: a VIC order's answer carries no
item subtotal, and a review card shown before payment is still held to the ceiling alone, so another item's price there is
paid first and held after. While discounts are not read (docs/agenpaz-promotions.md keeps
`AGENPAZ_PROMOTION_CHECKOUT_ENABLED` off), an order the store discounted is held as well.
**Rolling back** to a worker without this code, for WHATEVER reason (a traffic move included), needs these steps FIRST: pause
the poller, list the rows held on it, and before the older worker's poller starts, move each one's code to
`checkout_total_unverified` (a payment-reached hold every version keeps) in a one-off with its own go. With none listed,
nothing is needed. Skipped, an older worker does not know the code and reads such a row again. Within 24 hours of the
confirm it completes the order, whatever item it was. After 24 hours it writes `checkout_result_overdue` over the hold, and
an older `resolve-held` then calls the row `eligible`: a PAID order could be ended as "not charged". A money-result answer parks it for good (`money_result_seen`, never "not charged"); anything else
leaves it held. It never resends a setup or a confirm, and never looks up a
hold written after payment was reported. A 409 on the
confirm (the same key with another body: our own bug) is held and never looked up. Otherwise a human does:

1. List them (read-only, no PII): `python -m jobs.a2a_rail_operator list-held`. Each line is one purchase:
   its id, its state and hold code, which write is pending, whether a checkout task id is recorded. A line with `ended_by` says
   what ends the row. An order held on its item price (`checkout_item_price_mismatch`) names `finish-paid` and
   `finish-refunded` (below). Any other line with `ended_by` is
   a row NO command ends (one exception, told by its line: a held card request, `close-held-wait` below), in any state: a write a crashed step left pending (the code ends `worker_error`) or an answer that
   reported money moving (`money_result_seen`). Nothing else below applies to it: nobody
   edits or ends it by hand, the owner asks the provider in writing, and no worker deploy goes out meanwhile without the owner's word.
   **That it is not in `paying` does not say that there is no order:** our confirm never went out, but a relay's setup may have
   carried the token and the contact to the provider, which may have checked out; and a buyer who approves at the provider after the
   crash leaves an ACTIVE token there that nobody reads. Ask the provider, whatever the state.
   Its buyer is offered no step: the owner's read, a replayed create, the AgenPas page's read (the card choice too, which then
   takes no card; and one parked on a money answer takes no address) and an event's body carry none. (An event stored before the crash is sent as it was stored; a page or a partner
   window that was already open stays open.) A VIC order's row says so in `ended_by`: its step has its own holds, and one whose
   authorization's step crashed is not listed (the worker goes on reading it).
   **The alert fired and the purchase is NOT in the list: look at it at once.** The hold may never have been written (the line then
   ends `unconfirmed`: the write raised, was cut, or the claim was gone) and the worker may be going on with it. In `opened`
   or with a card request or a card read it then goes on towards a token: turn the token dial off first
   (`A2A_RAIL_TOKEN_STEP_ENABLED`), then look. Any other step's write stays pending or is held by its own rule.
   A step that is cut (its run's deadline, a shutdown) waits up to 3 seconds for the hold it is writing; a money answer's park whose
   write raised is written once more by the tick, so an `unconfirmed` row may be in the list after all. A process killed
   before the line leaves none, and no later look writes it: killed before the write, the client's own `a money-result card came
   back` ERROR is all there is; killed between the write and the line, `list-held` shows the row.
   A hold's write that is stuck on a dead connection keeps its pool slot until the operating system gives that connection up: the
   runner's clean-up of a cut run reaches the run's own connection, not this one.
2. **Check the provider's side for that purchase** (its order lookup, its dashboard, its support). Look for
   an order and for a charge on the purchase's token.
3. Only if there is **no order and no charge**: preview, then apply. In production run it as a one-off job
   (`scripts/ops/run_oneoff_job.sh`, behind the one-off gate):

       python -m jobs.a2a_rail_operator resolve-held --purchase-id ap_... --expected-code <the code from step 1>
       python -m jobs.a2a_rail_operator resolve-held --purchase-id ap_... --expected-code <code> --lookup
       python -m jobs.a2a_rail_operator resolve-held --purchase-id ap_... --expected-code <code> \
           --apply --operator <handle> --expect-env production --provider-checked

   `--lookup` (dry run only) adds ONE read-only lookup by our idempotency key and shows its safe fields only
   (`state`, `result_status`, `total`, `subtotal`, `currency`, `task_id`; never `card_last4` or the order id), read at
   that moment and NEVER stored (not even as a lookup count). An answer for a task the purchase did not
   record from its own confirm answer is labelled "UNBOUND: this answer may belong to another purchase;
   not verified as ours": it is a hint for your check in step 2, never proof. An answer that reports payment
   (bound or not, read as above, or a money-result card) makes the preview `eligible: false`, reason
   `payment_reported_by_lookup`: escalate, never resolve it here. So does a scrubbed answer (`lookup_answer_scrubbed`), and one
   that says the checkout still runs (`checkout_still_running`: the provider may still place the order), and a result beside an
   error (`lookup_answer_unclear`; a paid one is `payment_reported_by_lookup`), and one that names an order beside a status such
   as `script-error` or `timeout` (`lookup_names_an_order`: an order or confirmation number, the store's order page, or a value
   that was removed because it looked like a card's; the number itself is never shown). `found: false` says why
   in `answer`: `not_found` is the provider's word, and `unexpected_text` its words without a card (by its documentation: a
   checkout it does not know; the text is never shown); neither is proof. Anything else (`http_error`, `timeout`, `transport`,
   ...) means that nobody answered (`lookup_not_answered`: ask again later). Only a HELD row is looked up.

   `--apply` runs its OWN read-only lookup the same way (when the rail client is configured) and refuses
   (exit 3) for the same reasons: what the preview saw is never stored, so the apply reads again. With no
   client configured the apply rests on your `--provider-checked` statement, as before; its answer
   carries that `lookup`, so it can be read afterwards. `--lookup` together with `--apply` is a usage error
   (exit 2): `--apply` always does its own. That lookup is a provider call too: the go for an `--apply` run
   covers it only when it says so.

   The purchase ends `failed` / `operator_confirmed_not_charged`. The write is a compare-and-swap on the
   code you read and refuses a row a worker holds right now, so a row that moved since is not touched
   (exit 3, with the reason).
4. If the provider DID place the order (or charged the token), do **not** resolve it here: it is not a
   failed purchase. Record the merchant's order number by hand with an engineer; there is no command for
   that yet.

`checkout.relay#paid` held as `checkout_setup_unresolved` after a cut step: the setup carrying the token
may or may not have gone out. If the provider shows no checkout session for the purchase at all, nothing
was set up, and the purchase can be resolved as above.

**Who may run it.** `list-held`, the preview (`resolve-held` without `--apply`) and `resolve-held --apply`
all read or write production, so each is a **production one-off**: run it through the one-off gate (`oneoff_gate.sh`,
GATE_OPEN first; the ops tooling, not this repo), **one job at a time**, and only with **the owner's go for that purchase**. The tool does not
check the gate itself.
`--lookup` also sends a provider call (one read-only checkout lookup), so it is a production one-off under the
same rule; the go for the preview does not cover it unless it names --lookup.

**Never "not charged" over a recorded payment.** A hold written after the provider reported
`payment-reached` (`checkout_total_over_approved`, `checkout_total_unverified`,
`checkout_order_id_card_shaped`, `checkout_payment_no_order`, `checkout_payment_reached_unconfirmed`,
`checkout_payment_reached_declined` (the measured decline, below), `checkout_item_price_mismatch`, and
`checkout_answer_scrubbed`, written when an answer that may follow a confirm echoed a card code (the confirm's answer, a poll, a result, or a lookup, which may also run on a row whose confirm never went out); the
set is `a2a_rail_worker._CHECKOUT_PAYMENT_REACHED_CODES`; `checkout_payment_reached_unconfirmed` is also
written for a result status we do not know that speaks of payment or completion, e.g. `paid`, `completed`, never
for its negation such as `unpaid` or `payment_failed`; `checkout_order_id_card_shaped` is no longer written: an order id
that may echo the card or the token now COMPLETES without its reference, as `checkout_order_reference_withheld`) is refused, whatever the flags
(`payment_reached_recorded`): our own ledger says the order may be placed and paid. **Escalate; the merchant
refunds.** (One of them, `checkout_item_price_mismatch`, has commands of its own: "An order held on its item price" below.)

**Not too soon.** A purchase must have been in `paying` for at least an hour
(`OPERATOR_MIN_HOLD_AGE_SECONDS`) before it can be resolved: the provider's staged checkout lapses after
about 30 minutes, and a check made sooner can miss an order that lands later. The write refuses a younger
row itself (`held_too_recently` in the preview).

**What a resolution causes.** The preview reads that purchase by id and shows its code, how long it has
been held, and whether the apply would be accepted. A resolved purchase keeps its token id: the next worker
tick's orphan pass voids that token on the rail (when a voider is configured), a second rail call caused by
the resolution.

**What it resolves, and what it does not.** `resolve-held` ends ONLY a checkout hold: a purchase in
`paying` with a token, held with one of the codes in `a2a_rail_worker._CHECKOUT_HOLD_CODES`, the code
alone (exit 3 otherwise). It does not resolve, and an operator must not try to resolve by other means:
- a VIC order hold (`vic_*` codes),
- `money_result_seen` (an answer reported money moving where none should have),
- a compound code (one carrying a schedule prefix, e.g. `paid_sent:...:...`, or `worker_error`).
For those, **escalate** to an engineer with the purchase id and the code. Never edit the database by hand:
the row's pending write and code are the only record of what may have happened at the provider.

**What the buyer sees.** A resolution usually lands after the buyer's 30-minute payment link has expired.
The buyer learns the outcome from a fresh read: the agent's `get_order` in the chat (the purchase body,
`state` `failed` with `last_error_code` `operator_confirmed_not_charged`), never from the old link.

### A held card request (`close-held-wait`)

A purchase waiting for the card step's terms, accepted, whose one card request left no recorded answer (its worker died, or the
write of the answer failed) is held in `needs_payment_method` with the code `...:outcome_unknown:worker_error` and the request
(`payment.method-add#submit`) still pending. A row whose pending write is a bound card's (`payment.method-add-required-card#bound`)
is not this close's: a card came back, and a person decides. It stays open until a human ends it. It has no card, token, order or checkout, and the worker never reads, resends
or ends it. After the provider confirms **in writing** that nothing was authorized, nothing was charged and no order was placed
for that request:

       python -m jobs.a2a_rail_operator close-held-wait --purchase-id ap_...        # the fence, and conversation_prefix to ask with
       python -m jobs.a2a_rail_operator close-held-wait --purchase-id ap_... \
           --evidence-reference <opaque handle> --evidence-file-sha256 <sha256 of the statement file> \
           --evidence-observed-at <when it was sent, ISO with offset> \
           --provider-reference-kind conversation_id --provider-reference <value> \
           --attest-no-authorization --attest-no-charge --attest-no-merchant-order
       # then, with the fence the preview printed:
           ... --apply --operator <handle> --expect-env <PIVOTA_ENV> --expected-code <code> \
           --expected-state-entered-at <iso> --expected-pending-write <w> --expected-pending-write-at <iso>

It ends `failed` / `operator_confirmed_not_charged` (the buyer is told they weren't charged), so **without the statement there is
no close**, however old the row. The statement must name the conversation the request went out in (it starts with
`pvt-<purchase id>-`; our reference for the buyer is refused, since it is the same for every purchase of one agent and user),
be sent at least an hour after the request, and be at most 7 days old. It
is off unless `A2A_RAIL_OPERATOR_CLOSE_HELD_WAIT_ENABLED` is on in the one-off's own env, needs `A2A_RAIL_BASE_URL` (the evidence
is recorded against that provider), and never calls the provider. **The record** is a row in
`a2a_rail_held_wait_close_audit` (migration 308, append-only), written in ONE statement with the transition: the fence, the
operator's handle (never an email), the evidence reference, the statement file's sha256, the evidence digest, the times and
the attestations; never the statement's text, the buyer's contact, the member id or the provider reference. The statement's
file hash and its reference are each UNIQUE there, so **one statement closes one wait** (a second use is refused
`evidence_already_used`, and neither row changes). A re-run after a lost answer with the same evidence and operator answers
`already_resolved`. The evidence reference is an opaque handle for the statement: never the conversation id (`pvt-...`), the
buyer's member id (`pvm_...`) or the provider reference (`evidence_reference_names_the_conversation_or_the_buyer`; 308 has the
same CHECK). A record for a row that is still held (`record_without_close`: the two statements of the test arm were cut between
them) is refused on every re-run: stop, write nothing by hand, and tell the controller. 308 has no startup heal: until its gated one-off has applied it, the apply refuses
(`held_wait_close_audit_not_ready`). Keep the statement file. A production one-off, like the others: the gate, one at a time,
the owner's go.

**A request for ANOTHER card page.** When a card is not added, the worker can ask for one more page
(`A2A_RAIL_CARD_RETRY_ENABLED`), and with Mastercard on it can ask for the Agent Pay page. If the step crashes before it records
the answer, the purchase is held in `needs_payment_method` with the request still pending, its earlier page and card still on
the row, and the code `[bound_sent:<n>[:agentpay][:ask<k>|:retry<k>]:]outcome_unknown:worker_error`. `list-held` names this
command for it, and the preview says `held_for: another_card_page`. **The same command, evidence and guards close it**, and the
old page goes with the close. A price and the provider's order lock may be on the row (the buyer chose "new card"); a token, a
checkout task, a merchant order, a final total, a confirmed card, a VIC order or a money answer refuses it. **Its record needs
migration 341** (`db/migrations/341_a2a_held_card_page_close.sql.disabled`, hand-applied after 308 as a gated one-off with
`scripts/ops/apply_parted_migration.py`): until then the apply refuses with `held_page_close_audit_not_ready`. Apply 341 before
`A2A_RAIL_CARD_RETRY_ENABLED` goes on.

**Another card page because the buyer asks for one** (`A2A_RAIL_CARD_RETRY_ENABLED` on the WEB service too). The provider may
keep a card PENDING for good although its page told the buyer that it was not added (a Visa's failed check). While a purchase waits
on a card page, the internal read then carries `card_page_again`, and `POST /agent/internal/commerce/purchases/{id}/card-page`
takes the buyer's word (routes/agent_internal_commerce_purchases.py has the contract). It is kept as `asked<k>` where `ask<k>`
stands above, until the worker looks: a card that is in after all is used; otherwise another page is asked for, in the same count
of two. The worker does that whatever its own switch says. A row is never held with `asked<k>`: the request itself writes
`ask<k>` first. Off on the web service: nothing is offered, and no press is taken.

### An order held on its item price (`finish-paid`, `finish-refunded`)

`checkout_item_price_mismatch` means the order was placed and PAID, inside the approved maximum, and the item's price in the
store's result is not the approved item's: another item or option, or the store's own discount. Only the store knows which. Ask
the **store** for a written confirmation of that order the same day (the order number, the item with its option and quantity, the
total, and whether it stands; the employee page shows the order number and the total the hold kept), then end the purchase
one of two ways:

| The store confirms | Command | The purchase ends |
|---|---|---|
| the approved item, option and quantity; paid; neither cancelled nor refunded | `finish-paid` | `completed` / `operator_confirmed_paid`, with the store's order number and total: a normal order from then on |
| the order was cancelled, or refunded in full | `finish-refunded` | `failed` / `operator_confirmed_refunded`: the buyer WAS charged and got it back, so it is never told as "not charged" |

**Every other case has NO command, on purpose, and stays held:** a wrong item the buyer keeps, a wrong item the store will not
take back, a partial refund, an order the store cannot find. The buyer paid, and neither ending would be true: `completed`
says the approved item was bought, `failed` says the money came back. Tell the owner, and settle it with the store and the
buyer. Once the store has refunded it in full, `finish-refunded` ends it; anything else needs a new ending, decided by the
owner and built first. Never attest what the store did not confirm to clear the list. While it stays held, the row is in
`list-held`, the agent reads it as unresolved, and the same buyer cannot order that item again through that agent.

**Before the first `finish-refunded`** the checkout page's own wording for `operator_confirmed_refunded` must be live in the
gateway: an older one tells the buyer only that the purchase failed.

       python -m jobs.a2a_rail_operator finish-paid --purchase-id ap_...      # the fence, and what the buyer approved
       python -m jobs.a2a_rail_operator finish-paid --purchase-id ap_... \
           --evidence-reference <opaque handle> --evidence-file-sha256 <sha256 of the confirmation file> \
           --evidence-observed-at <when it was sent, ISO with offset> \
           --order-number <the store's> --order-total 21.98 --order-currency USD \
           --attest-right-item --attest-paid [--lookup]            # finish-refunded: --attest-refunded-in-full instead
       # then, with the fence the preview printed:
           ... --apply --operator <handle> --expect-env <PIVOTA_ENV> --expected-code checkout_item_price_mismatch \
           --expected-state-entered-at <iso> --expected-token-digest16 <hex> --expected-task-digest16 <hex> \
           --expected-pending-write <w|none> [--accept-no-provider-answer]

- **Off by default:** `A2A_RAIL_OPERATOR_FINISH_HELD_ORDER_ENABLED` on the one-off job's env only, never on a service; off, both
  refuse before any read. They also refuse until migration 340 has been applied (`held_order_finish_audit_not_ready`).
- **Who:** a production one-off, one at a time, with the owner's go for THAT purchase. `--lookup` and `--apply` each send one
  read-only provider call, so the go must cover it.
- **The order total** is typed as the store states it, always with its two decimals (`21.98`; none for JPY or KRW), in the
  purchase's currency. The preview shows how it was read. A total above the approved maximum is refused.
- **The provider is always asked.** `--apply` runs its OWN lookup, once, after every other check, and compares the answer for
  this purchase's own task with what the operator typed: status, order number, currency, total.
  - All the same: it goes on, recorded as `agreed`.
  - Anything different: refused (`provider_answer_differs`, with the names of what differs, never the values). Settle that with
    the store and the provider first; no flag passes it.
  - A timeout, an error, no rail client, or the checkout dial off: refused (`provider_lookup_failed`). Try again later.
  - Nothing found, prose, an answer for another task, or a result that agrees but names no task: refused (`no_provider_answer`)
    unless `--accept-no-provider-answer` is given. The record keeps which of the three it was. How long the provider keeps a result was never measured, so finish an
    order soon after the store answers.
- **The hold kept** the order number and the total the store's result gave (NULL on a hold written before that). Another number or
  total typed is refused (`order_number_is_not_the_one_the_hold_kept`, `order_total_is_not_the_one_the_hold_kept`).
- **Refused as well:** a row that moved since the preview; one in `paying` for less than an hour; a confirmation dated less than
  an hour after the purchase entered `paying`, in the future, or more than 7 days ago; an order number shaped like a card or a
  token, one of our own ids, or already on another purchase of that store (www or not) on this rail, a held one included; a
  confirmation that already finished another order; a purchase paid from a buyer's spending limit (its capacity is settled
  apart: escalate).
- **An order number the command cannot take** (13 to 19 digits that pass the card-number check, or a character outside
  `A-Z a-z 0-9 _ . : -`) has NO command: escalate to an engineer. Never type another number, or part of it, instead.
- **The record** is a row in `a2a_rail_held_order_finish_audit` (migration 340, append-only), written in ONE statement with the
  transition: the fence, the operator's handle, the confirmation's reference and file hash, the attestations, the store's order
  number and the total, and what the lookup said. No buyer contact, no member id, no card or token. For a refunded order it is
  the ONLY place that holds the order number and total. No route, page or report reads it; whoever can query the production
  database can. The job's output never repeats the order number.
- **A re-run** after a lost answer, with the same confirmation and operator, answers `already_resolved` and writes nothing.
- **What it causes.** `finish-paid`: `purchase.completed` fires, and the order counts for the seller, the reports and the store
  receipts like any completed one, dated when it was finished. Its commission is counted when the hold kept shipping and tax;
  when it did not (the store's parts did not add up, or an older hold) the basis is unknown: shown, never invoiced.
  `finish-refunded`: `purchase.failed` fires, and the reports count a failed purchase; the buyer's page says the store cancelled
  or refunded the order; its amount no longer counts against a spending cap; its token is never voided by the orphan pass (it
  paid, and a refund goes back through it). The employee page shows either as closed by a person, without the operator's name.
- **Never:** another hold code, a refund or a cancel (the store does those), a batch, a row edited by hand.

### A provider-confirmed decline (`close-declined`)

**The hold.** The worker writes `checkout_payment_reached_declined` for exactly one answer: status
`payment-reached`, `success` EXACTLY `false`, and no order id in the RAW answer (the `order_id` key absent, or
`null`, or exactly `""`; `a2a_rail_worker._raw_order_id_absent`). Anything else stays
`checkout_payment_reached_unconfirmed`: `success` missing, or an order id of any other shape (a whitespace
string, `"#"`, `0`, a float, an object, a list), since a malformed order id may still be an order. It is a
payment-reached hold like the others: `resolve-held` refuses it, and the worker never looks it up.

**Ended by the system instead (`A2A_RAIL_DECLINED_ENDS_ENABLED`, the worker only, default off).** Exactly `1`: that same
answer ends the purchase at once as `failed` / `checkout_payment_declined`. No person, no alert, and the buyer can start
again with another card. It rests on the provider's documentation of its checkout result: `payment-reached` with `success`
false means that the order did not go through, usually because the payment was declined, and that one may start over with
another card; an outcome that the provider does not know has statuses of its own (`timeout`, `script-error`), and those stay
held. Two more fields must be empty in the RAW answer, because the provider fills them only when an order went through:
`confirmation_number` and `order_status_url`. With anything in one of them (a space or a `0` included) the purchase is held
as above. So is it when our client removed anything from the answer because it looked like a card number: that may have been
an order number.

- The same answer ends a purchase whose confirm answer nobody saw, when the worker's own lookup reads it.
- A purchase that is held already stays a person's (`close-declined`), whatever the switch says.
- The token stays off the orphan list for 72 hours, as after `close-declined`.
- "Declined" is the usual reason, not a proof of one: the buyer's bank may show a pending amount for some days. Say that no
  order was placed; do not promise that nothing will show on the card.
- The worker writes one line for each: `a2a_rail_worker: payment declined at the store, purchase ended`, with the card
  network and the kind of store.
- A page that does not know the code yet shows its "we're checking" wording. So the gateway that names it goes first.

**The close.** After the provider confirms **in writing** that this purchase was declined (no authorization
approved or captured, and no order at the merchant), a human ends it as `failed` /
`operator_confirmed_declined`:

       python -m jobs.a2a_rail_operator close-declined --purchase-id ap_... \
           --evidence-reference <opaque handle> --evidence-file-sha256 <sha256 of the statement file> \
           --evidence-observed-at <when it was sent, ISO with offset> \
           --provider-reference-kind checkout_task_id|external_order_reference --provider-reference <value> \
           --attest-no-authorization --attest-no-merchant-order [--lookup]
       # then, with the fence the preview printed:
           ... --apply --operator <handle> --expect-env <PIVOTA_ENV> --expected-code <code> \
           --expected-state-entered-at <iso> --expected-token-digest16 <hex> --expected-task-digest16 <hex> \
           --expected-pending-write <w|none>

- **Off by default:** `A2A_RAIL_OPERATOR_CLOSE_DECLINED_ENABLED` on the one-off job's env only. When it's off,
  the command refuses before any read. It also refuses while the audit table or its append-only trigger is
  missing. Migration 296 is their only builder: it has no startup heal, and it's applied once, as a gated
  one-off after the merge.
- **Who:** a production one-off, one at a time, with the owner's go for THAT purchase. The go names the
  statement's reference and whether `--lookup` runs. Preview first: it prints the fence (the code,
  `state_entered_at`, 16-hex sha256 prefixes of the token id and of the task id, whether a task is recorded,
  the pending write) and never either id. Given the evidence, it also says whether the apply would be accepted.
- **The evidence:**
  - The statement must name one of OUR ids: the checkout task id, or the external order reference we sent
    with the token. It must equal the purchase's own value.
  - It must be dated at least `OPERATOR_MIN_HOLD_AGE_SECONDS` after the hold began (after the staged checkout
    lapsed), no later than now plus 5 s, and no more than 7 days ago.
  - Only the reference, the file's hash and the facts above are recorded, append-only, in
    `a2a_rail_manual_resolution_audit`, with a digest computed on the server. Never the statement's text,
    card data, the buyer's contact or the token id.
- **The fence:** the code, `state_entered_at`, the token and task digests, and the pending write. Every
  `--apply` guard runs before anything is read or sent, so a wrong `--expect-env` costs no provider call. Not
  `updated_at`, because the worker claims and releases a held row every `POLL_PARKED`; not `claimed_by`,
  because that claim never moves the row, and its release writes nothing once the close clears it. On
  Postgres the transition and the audit row are ONE statement.
- **`--lookup`:** ONE read-only lookup (a provider call, so the go must name it). It must be BOUND (the
  task the purchase recorded from its own confirm answer), with `success` false, a decline status and no
  order id (`a2a_rail_worker.answer_is_confirmed_decline`). Anything else refuses. A row held under the
  legacy `checkout_payment_reached_unconfirmed` closes only with `--legacy-unconfirmed`, which makes that
  lookup mandatory. That needs `A2A_RAIL_CHECKOUT_STEP_ENABLED` in the one-off's env; the lookup doesn't count
  toward `checkout_lookups`. A legacy row with no recorded task is refused.
- **A replay** with the same evidence and operator answers `already_resolved` and writes nothing; anything
  else on a closed purchase is refused.
- **Never:** a retry, a setup, a confirm, a cancel, a new token, a refund claim, `completed`, an order id or a
  total, another code, state or rail, or a batch.

**Being told, and how soon.**
- **The alert:** "prod: A2A checkout held for a human" (infra/gcp/setup_monitoring.sh, log metric
  `a2a_rail_checkout_held`). It fires on the worker's `a2a_rail_worker: checkout held for a human` line, which the
  worker writes once, when it holds a checkout (later ticks park the row and write nothing like it). It writes the same
  line for a write left pending by a step that crashed, in any state (the code ends `outcome_unknown:worker_error`, and the
  buyer's page says it is being checked), and for an answer that reported money moving (`money_result_seen`). `list-held`
  lists both, with `ended_by`: no command ends them, but a wait held on its card request (`close-held-wait`, above); an order
  held on its item price is in the list with its own commands. The line is written after the hold; one that ends `unconfirmed`, or whose
  purchase the list does not show, is looked at at once (step 1 of the operator path). The policy's
  text is this runbook. Neither the metric nor the policy carries a purchase id: the id is in the log line.
  `list-held` is the check that the alert works.
- **The target:** the owner asks the provider for the written statement the same day the alert fires, and the close
  runs within **one business day** of the provider's reply (and never more than 7 days after it, the evidence rule
  above).

**What a close causes.**
- **The agent:** `get_order` shows `failed` / `operator_confirmed_declined`, and `purchase.failed` fires
  ("ended without an order"). The agent may offer to buy again, which is right only because the decline is
  confirmed in writing.
- **The token:** it stays OFF the orphan list for 72 hours after `terminal_at`
  (`ORPHAN_DECLINED_HOLD_SECONDS`), so a late authorization or dispute can still be matched to it first.

**If a late order or a reversed authorization appears after a close.** `failed` is terminal. Write an
incident note with the purchase id, the merchant's order number or the authorization reference, and the time.
The owner then contacts the merchant and the provider (cancel or refund at the merchant). Nothing is written to
the ledger by hand; the audit row stays as the record of what was believed and why.

### Rail scorecard (read-only)

`python -m jobs.purchase_rail_scorecard [--days 14] [--min-sample 30] [--exclude-agent-id <id> ...]`
prints one JSON object: per rail, merchant domain, market and new or returning buyer, how many
purchases were routed, how they ended (completed, failed, refused, expired, held, in flight), the
success rate (completed over finished; a held purchase counts against the rail) and the named codes
that ended the rest. It also counts how those purchases came to their rail, from the parent's stored
routing plan. It only reads (three SELECTs), calls no rail, changes no routing, and prints no buyer,
agent or purchase identifier. In production it runs as a one-off job behind the one-off gate. Test
agents are not removed by themselves: pass each as `--exclude-agent-id`. The module docstring defines
every number and states the limits.

## Webhook events (`purchase.*`)

Agents can be told about a purchase instead of polling. Events go through the existing agent
webhook system (`services/agent_webhook_service.py`): the same configuration (destination URL,
subscribed events), signing, retries and delivery log as the `order.*` events.

| Event | When | `data` |
|---|---|---|
| `purchase.action_required` | the buyer must open a rail-hosted page: `needs_payment_method` (`next_action.kind = card_binding`) or `awaiting_buyer_authorization` (`kind = approval`) | the unified purchase, with `next_action.url` (with the consent gate on and no consent yet: `next_action.consent_required`, no url) |
| `purchase.completed` | the merchant order was placed | the unified purchase, with `order_reference` |
| `purchase.failed` | the purchase ended without an order that stands: `failed`, `refused` or `expired` (`data.state` says which; `last_error_code` `operator_confirmed_refunded`: the store cancelled or refunded it in full) | the unified purchase |

`data` is exactly the body of `GET /agent/v2/commerce/purchases/{id}` at the moment the event was
detected.

**A purchase can need the buyer's card more than once.** While it stays in `needs_payment_method`, a new card page can
take the place of the one the buyer had, and each such page sends a `purchase.action_required` of its own, with its own
`id`, the new `next_action.url` and the reason in `detail.card_step_reason`:

| `detail.card_step_reason` | What to tell the buyer |
|---|---|
| `card_not_added` | the card was not added and nothing was charged; try again on the new page, and complete the passkey step if it is offered |
| `add_mastercard_again` | their Mastercard needs a one-time setup to pay here; enter the card again on the new page |

Send the buyer to the new link: the earlier one no longer works, and an earlier event not yet delivered goes out without
its link. No event is sent while a new page is only being asked for. When no more pages are offered, the purchase ends
(`purchase.failed`, `card_binding_failed`). A card page whose 30 minutes ran out without a card ends it `expired`, with
`card_page_expired`: nothing was ordered or charged, and the buyer can start again.

**An approval can be too late to start before the purchase ends.** A Mastercard's approval page has to be started within 9
minutes, and the purchase waits longer, for a buyer who started in time: 15 minutes. Any purchase also ends a moment after its
deadline, up to about a minute. Until then the state stays `awaiting_buyer_authorization`, `next_action` is absent, and
`detail.approval_link_closed = {"ends_at"}` says so, with the deadline. Tell a buyer who has not approved that this approval's time
is over, and start a new purchase only when this one has ended (`expired`). No event is sent for `approval_link_closed`.

Envelope and signature, as for every agent webhook:

```
POST <destination_url>
X-Pivota-Event: purchase.completed
X-Pivota-Delivery: whd_…
X-Pivota-Timestamp: <unix seconds>
X-Pivota-Signature: v1=<hex HMAC-SHA256(signing_secret, "<timestamp>.<raw body>")>

{"id": "evt_…", "type": "purchase.completed", "created_at": "…", "data": {…}}
```

Receiver rules:

- **De-duplicate on `id`.** Every delivery and every retry of one event carries the same `id`.
  Delivery is at-least-once.
- **Do not rely on order.** Each event carries the purchase as of its own state (`data.state`); a
  retried delivery can arrive after a newer one. `GET /agent/v2/commerce/purchases/{id}` is always
  the authoritative read.
- Answer 2xx quickly. 408, 429 and 5xx are retried (60 s, 5 min, 30 min, 2 h, 12 h); other
  statuses are not.

Subscribing: `purchase.*` events are in the webhook catalog. New webhook configurations receive them
by default. **An existing configuration with an explicit event list must add them**, and an event
that happens while the agent is not subscribed (or has no destination) is recorded as `skipped` and
is not sent later: an event is about the moment it happened, and `GET` answers for any purchase the
agent asks about afterwards.

Operations: events are detected and handed to the webhook sender by the worker job
`agent_purchase_events` (every `AGENT_PURCHASE_EVENTS_INTERVAL_SECONDS`, default 30). It is dark
unless `AGENT_PURCHASE_WEBHOOKS_ENABLED` and `AGENT_PURCHASE_LEDGER_ENABLED` are both on **on the
worker service** (the job runs there; the ledger flag on `web` alone does not arm it).

- Events are written to `agent_purchase_events` (migration 265) before anything is sent.
- Both rails are detected, Reap and the A2A token rail, by the same rules. An A2A purchase whose
  parent row the create route did not write (it is written best effort after the purchase commits)
  is given its parent by the job before it reads, up to 50 per run, so it is not missed. The heal
  uses the same window as the read below (state entered within the lookback), whenever the purchase
  was created. The job's counts include `a2a_parent_heal_failed`, `a2a_parent_heal_deferred` (rows
  read in that run that were skipped, waiting to retry after a failure) and `a2a_parent_heal_stopped`
  (the run gave up after failures in a row).
- Only purchases that entered their current state within `AGENT_PURCHASE_EVENTS_LOOKBACK_HOURS`
  (default 72, max 168) are considered, so switching the dial on does not replay old purchases;
  it DOES send events for purchases that changed state within that window. For a quiet first
  arming, set the lookback to 1 for the first run.
  **A pause or outage longer than the lookback drops the events of purchases that changed state
  during it**; they stay readable with `GET`.
- An action state is only an event while its page is attached and live. A purchase whose page is
  refused is recorded `skipped` (`no_action`) and re-checked every 5 minutes, so a page the rail
  re-publishes in the same state still produces the event. An owner mismatch or an unmapped state
  is recorded `skipped` once, finally.
- When webhook delivery is switched off (`WEBHOOK_DELIVERY_ENABLED`, which outside production is off
  by default), nothing is claimed: events stay `pending` and go out when delivery is on again.
- `status = handed_over` means the sender accepted the event; `delivery_status` is its first
  delivery's outcome (`delivered`, `retrying`, `failed`). A non-retryable answer (for example 404)
  ends the event as `handed_over` / `failed`: watch `delivery_status`, and the agent delivery log.
- An event the sender raised on ten times is `abandoned` (kept, visible). The job can be paused and
  run on demand from the admin scheduler routes.

### Alerts (prod, `infra/gcp/setup_monitoring.sh`)

Log metrics on the worker's own lines; each policy's text is its runbook.

| Policy | Pages on |
|---|---|
| `prod: purchase events job failing` | 10 lines in 10 minutes of: a failed candidate read, the consent-wait read falling back, a judgement or detect that raised, a failed A2A parent heal |
| `prod: purchase event given up` | one `hand-over failed ... now=abandoned` (one lost push) |
| `prod: purchase events job past its deadline` | the scheduler runner's deadline or zombie line for `agent_purchase_events` (a deploy landing mid-run does not count) |
| `prod: A2A purchase poller failing` | one A2A step that raised, a failed sweep, orphan-token pass or heartbeat write, or the poller's deadline line |
| `prod: A2A money-result answer` | one transport line for an answer that carried a money-result card |

None of them sees a job that stopped running: the A2A poller's silence shows only as the create route's stale
heartbeat (new A2A purchases are refused), and the events job has no "went silent" policy.

### Public product observations

The approved-agent `purpose=product_read` branch can return a structured page observation with an integer `observation_age_seconds` from 1 to 3600. Age describes the HTTP representation at read time, using the larger of the Age header and elapsed time since Date. Surface it as cached, with a warning about changed prices and availability. Never reuse it as a selection, consent, or checkout price. The HTML observer does not persist or replay cookies, cache response bodies, follow redirects or send buyer credentials. It reads only the currency label from the response for storefronts with ambiguous dollar notation.

OpenCart observations require one matching product panel, currency evidence, exact SKU and a separately retained native product ID. An equivalent same-origin slug may omit one category. A delegated Shopify catalog lookup can report the original store’s checkout subdomain only for a single matching product handle and exact variant GID. The reader checks both hosts against seller controls and never follows the catalog URL. Purchase verification continues to require its original URL and fresh native evidence.
