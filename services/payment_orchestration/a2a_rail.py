"""A2A rail client: the transport for the A2A token rail (payment orchestration P1).

The rail provider exposes ONE A2A endpoint, `{base}/a2a/agents/base-orchestrator/v1/message:send`
(A2A 0.3.0, JSON-RPC 2.0). Every step is a structured "card": the server answers with cards, the client
replies with `{component, action, payload}`. This module is ONLY the transport: it authenticates,
sends one structured action, and classifies the answer. It decides nothing about a purchase.

THE RULES THIS MODULE ENFORCES, each measured against the provider's sandbox on 2026-10-11:

1. NO CARD DATA LEAVES THIS MODULE UPWARD. `payment.token-result` returns `networkToken.value` and
   `networkToken.cryptogram` in cleartext, by design on the provider's side. `_strip_credentials`
   removes every credential-shaped field from every card BEFORE a card is returned, so nothing
   above this module can log or store one. Each removal is counted (`credential_fields_stripped`),
   so an operator can see that the provider is still sending them. The provider's free-text parts
   are never returned at all (only how many there were): prose is not a shape a stripper can trust.
   THE ONE WAY A CREDENTIAL MOVES (decision owner, 2026-11-17: a network token may pass through
   Pivota; a real card number or security code never): `relay_token_to_checkout` sends the step
   whose answer carries the approved token, and in the same call, from the raw answer held in
   memory, builds the provider's checkout `card` (`checkout_card_from_network_token`) and sends
   `checkout.setup#submit` back to the SAME provider. The token goes out of this module only in
   that request body, to the provider that issued it. Nothing above the module ever receives it:
   both answers come back stripped, and inside the relay, where the token's value, cryptogram and
   expiry are known, those exact strings are also scrubbed BY VALUE from every card returned,
   whatever key they sit under (`_scrub_values`); the raw body is dropped, no exception carries a value, and
   `checkout.setup#submit` can be sent by nothing else (`RELAY_ONLY_ACTIONS`): `send_action`
   refuses it, so no caller can hand this module a card to send.
   THE SECOND WAY, dark behind AGENPAS_VIC_CHECKOUT_ENABLED (reusable Visa limits, PR 4):
   `relay_credential_to_checkout` takes no card either. It takes a READER (a coroutine function the
   limit draw supplies) and calls it inside this module, after every check that could refuse the
   setup has passed: the drawn credential is read, mapped by the same `checkout_card_from_network_token`,
   sent in the same `checkout.setup#submit`, scrubbed by value from the answer, and dropped in the same
   call. Nothing of it is returned, logged or raised.
2. ONLY ALLOWLISTED ACTIONS ARE SENT. `ALLOWED_ACTIONS` holds the payment-method, token and
   checkout steps Pivota uses. The provider's standalone money skills (`payment.pay-*`,
   `payment.charge-token-*`, `payment.token-result#charge`, refunds without an order) charge under
   the DEVELOPER's key, which would make Pivota the payee; they are not on the list, so they raise
   `ActionNotAllowed` before any byte is sent. Nor is `checkout.result#retry` (it takes a card
   again). Three allowed steps (`action-required#paid`, `visa-action-required#paid`,
   `await#poll`) are shared with a money flow, so (a) a conversation id must be one this client signed (`context_for`),
   and (b) any money-result card in an answer is `money_result`, logged at ERROR, never `ok`.
   `checkout.confirm#confirm` IS a money write (it submits the merchant's checkout, which charges
   the buyer's token): it is not a money skill under Pivota's key, it is never classed read-only,
   and its timeout is `outcome_unknown` like every other write (rule 4).
3. STRUCTURED ACTIONS ONLY, NEVER FREE TEXT. The provider's intent detection is an LLM. A free-text
   request is not deterministic, so this module has no way to send one. A free-text ANSWER where a
   card was expected (measured: `payment.method-add` without `user_email` answers "What's your
   email address?") is `unexpected_text`, and it fails closed.
4. NEVER RESEND A MAYBE-WRITE. The provider injects its own idempotency key per call
   ("new_per_call"), so a resent write after a timeout is a NEW write. A timeout or transport error on an action
   that may change state is `outcome_unknown`: the caller must read the state, never resend. So
   is any answer on such an action that does not prove the write was refused: a 5xx, a 408, an
   oversized or unparseable body. Only a 4xx is a definite "not done".
5. TRANSPORT HYGIENE, as in services/reap_agentic_client.py: the base URL is checked against an
   https host allowlist when the client is built, and every request goes to that fixed origin
   (the API key goes in a header addressed to it); no environment proxy or netrc; redirects never
   followed; response bodies read with a hard size cap; no body, payload, token, key or member id
   is ever logged.

6. IN PRODUCTION THE TOKEN STEP RUNS ONLY FOR THE CHECKOUT RELAY. In production
   (config.platform.is_production), whatever A2A_RAIL_TOKEN_STEP_ENABLED or any other env says:
   (a) with the checkout relay's dial (A2A_RAIL_CHECKOUT_STEP_ENABLED, default OFF) off, every
   `TOKEN_STEP_ACTIONS` send raises `TokenStepRefused` before any byte is sent, exactly as before;
   (b) with it on, the steps whose answer carries the approved token (`TOKEN_RELAY_SOURCES`: `paid`
   and the await poll) may be sent ONLY through `relay_token_to_checkout`: `send_action` refuses
   them (`TokenStepRefused`). The mint steps (`token-setup`, the picker's `select-method`) still go
   through `send_action`: their answer is an approval page, and a token one returns unasked is
   stripped and refused by the worker (`buyer_approval_missing`), never relayed. Until 2026-11-17 the
   refusal was unconditional. The decision owner then allowed the token (never real card data) to
   pass through Pivota, so the refusal is lifted for the one use that needs it, the relay of rule 1.
   Non-production is unchanged.
7. THE CHECKOUT WRITES HAVE THEIR OWN DIAL. `CHECKOUT_WRITE_ACTIONS` (the setup that carries the
   token, the confirm that submits the order, the cancel) raise `CheckoutStepRefused` before any
   byte is sent unless A2A_RAIL_CHECKOUT_STEP_ENABLED is on, in every environment. The checkout
   READS (`checkout.await#poll`, `checkout.lookup#submit`) are not gated here: the worker decides.
8. IN PRODUCTION THE LIMIT CHECKOUT IS REFUSED. `relay_credential_to_checkout` (the drawn credential's
   `checkout.setup#submit`, reusable Visa limits, PR 4) raises `CheckoutStepRefused` before any check, read or
   byte when the platform resolves to production (`limit_checkout_refused_in_production`), whatever
   AGENPAS_VIC_CHECKOUT_ENABLED, A2A_RAIL_CHECKOUT_STEP_ENABLED or any other env says. The worker asks the
   same function before a draw, so nothing is drawn there either.
9. A CHECK OF THE APPROVAL MAY STOP BEFORE THE STORE, OUTSIDE PRODUCTION ONLY. The provider's test service has no test
   store: a relay there goes on to a real one. With A2A_RAIL_STOP_BEFORE_CHECKOUT=1 `relay_token_to_checkout` does
   everything up to the card it would send, and then sends nothing: no cart is built, no `checkout.setup` goes out
   (`stops_before_checkout`). The limit checkout of rule 8 is refused with it, so such a purchase takes this path too. A
   value nobody knows counts as on: a typing mistake must not send a test on to a store. Where the platform resolves to
   production the setting does nothing.

Dark by default: `from_env()` returns None unless A2A_RAIL_ENABLED is on and both
A2A_RAIL_BASE_URL and A2A_RAIL_API_KEY are set.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import json
import logging
import os
import re
import unicodedata
import urllib.parse
import time
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Set, Tuple
from urllib.parse import urlparse

from config.platform import is_production as _platform_is_production
from services.payment_orchestration import checkout_amounts

logger = logging.getLogger(__name__)

A2A_RAIL_ENABLED_ENV = "A2A_RAIL_ENABLED"
A2A_RAIL_BASE_URL_ENV = "A2A_RAIL_BASE_URL"
A2A_RAIL_API_KEY_ENV = "A2A_RAIL_API_KEY"
#: Optional: signs conversation ids. Set it so an API-key rotation does not orphan open flows.
A2A_RAIL_CONTEXT_SECRET_ENV = "A2A_RAIL_CONTEXT_SECRET"
#: THE CHECKOUT RELAY'S DIAL, default OFF (rules 6 and 7). Read live on every call.
A2A_RAIL_CHECKOUT_STEP_ENABLED_ENV = "A2A_RAIL_CHECKOUT_STEP_ENABLED"
#: Rule 9.
A2A_RAIL_STOP_BEFORE_CHECKOUT_ENV = "A2A_RAIL_STOP_BEFORE_CHECKOUT"
#: `TokenRelay.refused` of a relay stopped on purpose: the approval counted, and its token came with a card that could pay.
STOPPED_BEFORE_CHECKOUT = "stopped_before_checkout"
_TRUTHY = frozenset({"1", "true", "on", "yes"})

#: SHA-256 of the provider's production and test host names (lower case). The API key is only ever
#: sent to a host whose digest is here. Digests, not names: the provider is configured, not named.
SANDBOX_HOST_SHA256 = "bcf3f60bf2bb69a3cc84a31d9b8ab40d35dc639deb33c2140479e93aeb636607"
ALLOWED_HOST_SHA256: FrozenSet[str] = frozenset({
    "c91cff4b3b7cf1ed9344a5334df60dc9751db61743bd7a41d082c35345097d7b",
    SANDBOX_HOST_SHA256,
})
#: The currency measured on the rail: USD. Without a currency field, `token-setup` read `amount_cents` as USD cents
#: (measured until 2026-12-15; every request must name USD now, see TOKEN_CURRENCY_FIELD). The create route, the
#: router and the worker's token and ceiling steps take the currencies of the markets switched on instead
#: (a2a_markets.enabled_currencies: this set by default). This set stays the VIC order step's
#: (vic_order.ORDER_CURRENCIES).
TOKEN_CURRENCIES: FrozenSet[str] = frozenset({"USD"})
#: The currencies the rail's `token-setup` was measured to honour as a `currency` field, on the rail's sandbox:
#: with `"currency": "CAD"` the approval page showed the amount in CAD, `amount_cents` read as CAD cents; without
#: the field the same request was not in CAD (measured 2026-12-15). Through the card picker too: the token-setup's
#: currency survives the picker (12.38 CAD), and the picker's select ignores its own `currency` field (12.37 USD
#: when only the select named CAD; sandbox, measured 2026-12-15). So the token-setup's field is the one that counts.
#: SGD and AUD the same way (sandbox, measured 2026-12-16, production's shape: the card named, DAVV, the currency):
#: the approval pages showed 12.41 SGD and 12.42 AUD for amount_cents 1241 and 1242, read as cents. NZD is NOT
#: here: the same request was accepted, but the provider's approval page refused it ("Currency NZD is not supported
#: for Visa hosted payment", 2026-12-16), so an NZD purchase could never be approved on this path.
#: HKD the same way (sandbox, measured 2026-12-17, production's shape): the approval page showed HK$12.46 for
#: amount_cents 1246. KRW is NOT here: as NZD, the request was accepted but the provider's approval page refused it
#: ("Currency KRW is not supported for Visa hosted payment", 2026-12-17), so a KRW purchase could never be approved.
#: JPY the same way, scaled (sandbox, measured 2026-12-17, production's shape): the provider reads `amount_cents` as
#: hundredths even for the yen, which has no minor unit. 1244 showed 12.44 yen; 124400 showed 1,244 yen and 1245000
#: showed 12,450 yen. The rail keeps the yen in whole units (quoted_total_minor), so the token request sends them
#: x 100 (TOKEN_AMOUNT_HUNDREDTHS, token_amount_cents).
#: The worker sends the field for these, and mints nothing for another non-USD currency until it is measured the
#: same way.
#: USD is not in the set (it is about currencies outside USD), but every card's request must name it too. MEASURED
#: 2026-12-24 on the provider's test service, production's shape. A Visa's, with an `order_description`: without the field
#: the answer was a text that asks for the currency, and no page; the same request with `"currency": "USD"` got the
#: approval page. Every Visa request without it since 2026-12-18 had been answered in a text only. A Mastercard's (Agent
#: Pay, DTVC) without it still got its approval page on 2026-12-22, and that same text on 2026-12-24; with it, it got the
#: page and the token that evening. The provider's documentation (v35) lists no such field on `token-setup`, for any card.
#: Not measured: a Visa's currency without a description.
TOKEN_CURRENCY_FIELD: FrozenSet[str] = frozenset({"CAD", "SGD", "AUD", "HKD", "JPY"})
#: The currencies whose whole units the provider reads in hundredths on `token-setup` (measured above: JPY). Each is
#: in TOKEN_CURRENCY_FIELD and has no minor unit (utils/money ZERO_DECIMAL_CURRENCIES). The provider has since stated
#: the rule (2026-12-17): every amount field on its API (`amount_cents`, `order_amount_cents`, `max_amount_cents`) is
#: in hundredths of the main unit whatever the currency, and the token's limit and the payment drawn on it use the
#: same units (a draw within the limit passes; over it is refused). Another zero-decimal currency joins this set
#: when it joins TOKEN_CURRENCY_FIELD.
TOKEN_AMOUNT_HUNDREDTHS: FrozenSet[str] = frozenset({"JPY"})


def token_amount_cents(total_minor: int, currency: str) -> int:
    """The `amount_cents` that `token-setup` reads as `total_minor` of `currency`: the total itself (cents, or USD
    cents), or x 100 for a currency the provider reads in hundredths (TOKEN_AMOUNT_HUNDREDTHS: 1,244 yen is 124400)."""
    return int(total_minor) * 100 if currency in TOKEN_AMOUNT_HUNDREDTHS else int(total_minor)
AGENT_ID = "base-orchestrator"
MESSAGE_PATH = f"/a2a/agents/{AGENT_ID}/v1/message:send"
TOKEN_PATH = "/orch-public/auth/token"

DEFAULT_TIMEOUT_S = 30.0
MAX_BODY_BYTES = 1024 * 1024
#: Re-mint an access token this long before the provider says it expires (tokens last 3600 s).
TOKEN_REFRESH_MARGIN_S = 120.0
#: Members whose access token is cached at once.
_TOKEN_CACHE_MAX = 10_000

#: (component, action) pairs this client may send. Everything else raises `ActionNotAllowed`.
ALLOWED_ACTIONS: FrozenSet[Tuple[str, str]] = frozenset({
    # list the buyer's cards
    ("payment.method-view", "submit"),
    # bind a card on the provider's hosted page (two card-scheme variants)
    ("payment.method-add", "submit"),
    ("payment.method-add-required-card", "bound"),
    ("payment.method-add-await-card", "poll"),
    ("payment.method-add-required", "bound"),
    ("payment.method-add-await", "poll"),
    # choose a card inside a flow (method-add from the list starts binding)
    ("payment.method-list", "select-method"),
    ("payment.method-list", "add-method"),
    # remove a card, behind the provider's own confirm step
    ("payment.method-remove", "submit"),
    ("payment.method-remove-confirm", "confirm"),
    ("payment.method-remove-confirm", "cancel"),
    # mint a token bound to an order (no charge), and wait for the buyer's approval: the scheme's
    # approval page (`visa-action-required`, measured 2026-10-12; `action-required` for the other scheme)
    # answers `paid` once the buyer is done, with the token result or the await card
    ("payment.token-setup", "submit"),
    ("payment.action-required", "paid"),
    ("payment.visa-action-required", "paid"),
    ("payment.mc-action-required", "paid"),
    ("payment.await", "poll"),
    # the provider's checkout skill: it fills and submits the merchant's checkout itself (guest
    # checkout). `setup` carries the approved token (relay only, rule 1); `confirm` submits the order
    # (irreversible, a money write); `cancel` ends a flow that was never confirmed (nothing submitted);
    # `await#poll` and `lookup` read the submission's progress. Measured on the dev host 2026-11-17.
    ("checkout.setup", "submit"),
    ("checkout.confirm", "confirm"),
    ("checkout.confirm", "cancel"),
    ("checkout.await", "poll"),
    ("checkout.lookup", "submit"),
})

#: Sent ONLY by `relay_token_to_checkout`, never by `send_action`: its payload carries the token's
#: card fields, which this module builds itself (rule 1). A caller cannot hand in a card to send.
RELAY_ONLY_ACTIONS: FrozenSet[Tuple[str, str]] = frozenset({("checkout.setup", "submit")})

#: The checkout writes, refused unless the checkout dial is on (rule 7).
CHECKOUT_WRITE_ACTIONS: FrozenSet[Tuple[str, str]] = frozenset({
    ("checkout.setup", "submit"),
    ("checkout.confirm", "confirm"),
    ("checkout.confirm", "cancel"),
})

#: The token steps whose answer may carry the approved token, so the ones the relay may follow.
TOKEN_RELAY_SOURCES: FrozenSet[Tuple[str, str]] = frozenset({
    ("payment.action-required", "paid"),
    ("payment.visa-action-required", "paid"),
    ("payment.mc-action-required", "paid"),
    ("payment.await", "poll"),
})

#: The token step: `token-setup` and the in-flow picker's `select-method` mint a network token; the
#: approval page's `paid` and the `await` poll are answered with `payment.token-result`, which carries
#: `networkToken.value` and `networkToken.cryptogram` in cleartext. Refused in production unless the
#: checkout relay is armed (rule 6).
TOKEN_STEP_ACTIONS: FrozenSet[Tuple[str, str]] = frozenset({
    ("payment.token-setup", "submit"),
    ("payment.method-list", "select-method"),
    ("payment.action-required", "paid"),
    ("payment.visa-action-required", "paid"),
    ("payment.mc-action-required", "paid"),
    ("payment.await", "poll"),
})

#: The actions that only read. Every other allowed action may change state on the provider's side,
#: so a timeout on it is `outcome_unknown` (see rule 4).
READ_ONLY_ACTIONS: FrozenSet[Tuple[str, str]] = frozenset({
    ("payment.method-view", "submit"),
    ("payment.method-add-await-card", "poll"),
    ("payment.method-add-await", "poll"),
    ("payment.await", "poll"),
    # the checkout's progress, by its task id: reads (lookup in a conversation of its own)
    ("checkout.await", "poll"),
    ("checkout.lookup", "submit"),
})

#: Key prefixes whose whole subtree is a payment credential. Matched case-insensitively with `_`,
#: `-` and `.` removed, at any depth.
_CREDENTIAL_SUBTREE_PREFIXES = ("networktoken", "upstreamcardinfo")
#: THE ONE NAME of the token-result field that carries the DAVV, inside `networkToken`. The provider's documented
#: token-result (11-19): networkToken {brand, value (the DPAN), expiryDate, cvv, cryptogram, eci,
#: dynamicDataType: "DAVV"}: the DAVV is `cvv`, read ONLY when `DAVV_MARKER_FIELD` is exactly `DAVV_MARKER`
#: (`davv_from_network_token`). A `cvv` without that marker could be a real card's CVV: it is never read or
#: relayed (`davv_missing`, nothing sent). NEVER the cryptogram: that is the TAVV, for gateway token
#: transactions, and a card form cannot take it.
DAVV_FIELD = "cvv"
#: The marker that makes `networkToken.cvv` a DAVV: exact and case-sensitive ("davv", "CVV", null or absent: no).
DAVV_MARKER_FIELD = "dynamicDataType"
DAVV_MARKER = "DAVV"
#: Keys whose value is a credential wherever they appear (same matching).
_CREDENTIAL_LEAF_KEYS = frozenset({
    "paymentaccountreference", "par", "first6no", "first6",
    "cryptogram", "tokencryptogram", "cryptogramvalue", "pan", "dpan", "fpan", "cardnumber",
    "primaryaccountnumber", "accountnumber", "tokenvalue", "cvv", "cvc", "cvv2", "cvc2", "cvn",
    "securitycode", "tavv", "track1", "track2", "eci", "ucaf", "aav",
    # dynamic CVVs (a VIC credential can carry one for key entry): a 3-digit value no digit rule sees
    "dcvv", "dcvv2", "dcvc", "icvv", "dynamiccvv", "dynamiccvv2", "dynamiccvc", "dynamicsecuritycode",
    # the DAVV's own field, from its one constant (so a renamed field is stripped wherever it is echoed)
    DAVV_FIELD.lower().replace("_", "").replace("-", "").replace(".", ""),
    # a card's or token's expiry (the checkout's `card.expiry`, echoed back): no digit rule sees "11/29"
    "expiry", "expirydate", "expdate", "expirationdate", "cardexpiry", "tokenexpiry",
})
#: Key fragments that only ever name an authentication credential (`paymentCryptogram`, `cavv`,
#: `authenticationValue`, ...), matched as substrings of the canonical key.
_CREDENTIAL_KEY_PARTS = ("crypt", "cavv", "tavv", "authenticationvalue", "authvalue")
#: 14-19 digits, optionally grouped by single spaces or dashes, that pass the Luhn check: a PAN or
#: DPAN in any spelling. The Luhn gate keeps ids and timestamps that merely contain a long digit
#: run (1 in 56 random 32-hex ids does) from being taken for a card. (13-digit PANs are retired.)
_CARD_DIGITS_RE = re.compile(r"(?<!\d)\d(?:[ -]?\d){13,18}(?!\d)")
#: Padded base64 of 15+ bytes: the shape of a cryptogram/TAVV. Not applied to URL strings.
_BASE64_BLOB_RE = re.compile(r"[A-Za-z0-9+/]{20,}={1,2}")
#: Exact keys (canonical) whose value is an order/charge reference or a time, where a long digit
#: run is expected. Only the digit rule is relaxed there, and never for a key that names a card,
#: token or account (`_CARD_WORDS`).
_REFERENCE_KEYS = frozenset({
    "orderno", "ordernumber", "orderid", "orderref", "orderreference", "merchantorderno",
    "merchantorderid", "merchantorderref", "tradeno", "outtradeno", "chargeno",
})
_TIME_KEY_SUFFIXES = ("at", "time", "timestamp", "ms", "date")
_CARD_WORDS = ("card", "pan", "token", "account", "number", "cvv", "cvc", "crypt", "track", "secret")
_PURE_DIGITS_RE = re.compile(r"^\d{1,19}\Z")
#: Past this depth a subtree is dropped (and counted): nothing legitimate nests this deep.
_MAX_STRIP_DEPTH = 24
_NAME_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}\Z")
#: Card components that report money having moved. One of these in an answer means a money flow
#: ran in a conversation this client touched: `money_result`, logged at ERROR.
_MONEY_RESULT_PREFIXES = (
    "payment.pay-", "payment.card-result", "payment.charge", "payment.refund", "payment.capture",
)
#: Hex digits of the HMAC that binds a conversation id to this client's key.
_CONTEXT_SIG_HEX = 16
_MEMBER_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}\Z")
_CONTEXT_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}\Z")
_CONTEXT_REF_RE = re.compile(r"^[A-Za-z0-9_]{1,80}\Z")
_RAIL_TOKEN_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}\Z")
_ERROR_CODE_RE = re.compile(r"^[A-Z0-9_]{1,64}\Z")


class A2ARailConfigError(RuntimeError):
    """Operator error: a wrong host, a missing key. Raised, never degraded into "unavailable"."""


class ActionNotAllowed(ValueError):
    """A (component, action) outside `ALLOWED_ACTIONS`. A programming error; nothing was sent."""


class TokenStepRefused(ActionNotAllowed):
    """A token-step action in production with the checkout relay off (rule 6); nothing was sent."""


class CheckoutStepRefused(ActionNotAllowed):
    """A checkout write with the checkout dial off (rule 7); nothing was sent."""


class CutBeforeSetup(asyncio.CancelledError):
    """`relay_token_to_checkout` was cancelled while its token step was out, or on its way: no checkout setup went out."""


MC_PAID = ("payment.mc-action-required", "paid")
MC_FLAG = "A2A_RAIL_MC_AGENTPAY_ENABLED"


#: What an Agent Pay card may pay in. Provider reports Visa parity. Widen only after the runbook currency checks pass.
MC_TOKEN_CURRENCIES = frozenset({"USD"})


def mc_enabled() -> bool:
    return (os.getenv(MC_FLAG) or "").strip().lower() in _TRUTHY


def is_enabled() -> bool:
    return (os.getenv(A2A_RAIL_ENABLED_ENV) or "").strip().lower() in _TRUTHY


def checkout_step_enabled() -> bool:
    """The checkout relay's dial (A2A_RAIL_CHECKOUT_STEP_ENABLED), default OFF. Read live."""
    return (os.getenv(A2A_RAIL_CHECKOUT_STEP_ENABLED_ENV) or "").strip().lower() in _TRUTHY


def token_step_refused_in_production() -> bool:
    """True when the token step must be refused: the platform resolves to production and the checkout
    relay's dial is off. Read live from the environment on every call; no other flag, dial or kwarg
    overrides it (rule 6)."""
    return _platform_is_production() and not checkout_step_enabled()


def limit_checkout_refused_in_production() -> bool:
    """True when the limit checkout (`relay_credential_to_checkout`, the drawn credential's `checkout.setup#submit`)
    must be refused: the platform resolves to production. Read live on every call; no flag, dial or kwarg overrides
    it (rule 8). Lifting it is a reviewed code change, like rule 6's. Outside production it is refused while a check
    stops before the checkout (rule 9): the worker then goes back to the one-time token, whose relay ends there."""
    return _platform_is_production() or stops_before_checkout()


def stops_before_checkout() -> bool:
    """Rule 9: the relay ends right before the cart and the setup. Never in production, whatever the setting says. Read live
    on every call; anything but a plain off is on."""
    value = (os.getenv(A2A_RAIL_STOP_BEFORE_CHECKOUT_ENV) or "").strip().lower()
    return value not in ("", "0", "false", "no", "off") and not _platform_is_production()


def _host_digest(host: str) -> str:
    return hashlib.sha256(host.lower().encode("utf-8")).hexdigest()


def validate_base_url(raw: str) -> str:
    """The base URL, or `A2ARailConfigError`. https, an allowed host, no userinfo, no port, no path."""
    value = str(raw or "").strip().rstrip("/")
    parsed = urlparse(value)
    if parsed.scheme != "https":
        raise A2ARailConfigError(f"{A2A_RAIL_BASE_URL_ENV} must be https")
    if parsed.username or parsed.password:
        raise A2ARailConfigError(f"{A2A_RAIL_BASE_URL_ENV} must not contain userinfo")
    if parsed.port is not None or parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise A2ARailConfigError(f"{A2A_RAIL_BASE_URL_ENV} must be a bare https origin")
    if _host_digest(parsed.hostname or "") not in ALLOWED_HOST_SHA256:
        raise A2ARailConfigError(f"{A2A_RAIL_BASE_URL_ENV} host is not an allowed rail host")
    return f"https://{parsed.hostname.lower()}"


def validate_sandbox_base_url(raw: str) -> str:
    """Require the test origin even if the production host is a valid rail endpoint."""
    origin = validate_base_url(raw)
    if _host_digest(urlparse(origin).hostname or "") != SANDBOX_HOST_SHA256:
        raise A2ARailConfigError("Expected the sandbox rail host")
    return origin


@dataclass(frozen=True)
class CardAction:
    id: str
    dispatch: Optional[str] = None
    role: Optional[str] = None


@dataclass(frozen=True)
class Card:
    """One structured card from the provider, with every credential field already removed."""

    component: str
    kind: Optional[str]
    data: Dict[str, Any]
    actions: Tuple[CardAction, ...]

    def action_ids(self) -> Tuple[str, ...]:
        return tuple(a.id for a in self.actions)


_FAILED_TASK_STATES = frozenset({"failed", "rejected", "canceled"})
#: A2A 0.3 task states. Anything else from the provider is reported as None, not passed upward.
_TASK_STATES = frozenset({
    "submitted", "working", "input-required", "completed", "canceled", "failed", "rejected",
    "auth-required", "unknown",
})


@dataclass
class A2AResult:
    """The outcome of one call. `ok` only for `kind == "cards"`.

    kind:
      cards             one or more structured cards (`cards`); `ok` unless the task failed
      error_card        the provider answered with its `error` card (`error_code`, `recoverable`)
      money_result      an answer carried a money-result card; never `ok`, logged at ERROR
      unexpected_text   free text where a card was expected; fail closed (on a maybe-write it is
                        NOT safe to resend: check `resend_safe`)
      outcome_unknown   a maybe-write did not get a definite answer; read state, never resend
      timeout           a read-only action timed out (safe to retry)
      transport         a read-only action failed to connect (safe to retry)
      http_error        a non-2xx (redirects included); on a maybe-write only a 4xx other than 408
      protocol_error    a JSON-RPC `error`, or a body that is not the documented shape (read-only)
      too_large         the body exceeded `MAX_BODY_BYTES` (read-only)
      auth_failed       the token exchange failed
    """

    kind: str
    cards: List[Card] = field(default_factory=list)
    #: How many free-text parts the answer had. Their content is never returned (rule 1).
    text_parts: int = 0
    #: A token request's answer: one of its texts may name an issued token (`text_token_evidence`). The text is dropped.
    text_token_evidence: bool = False
    #: A token request's answer: which known subjects its texts name (`text_names`), as our own fixed words. For the log only.
    text_names: FrozenSet[str] = frozenset()
    task_state: Optional[str] = None
    error_code: Optional[str] = None
    recoverable: Optional[bool] = None
    http_status: Optional[int] = None
    credential_fields_stripped: int = 0
    #: How many card-code echoes (a 3-digit run next to a card-code word, `_CARD_CODE_RE`) the answer had, in
    #: its prose or its card strings. Each card string is removed WHOLE; prose is never returned anyway. Also
    #: counted in `credential_fields_stripped`. Before a confirm the setup's answer is then not confirmed; after
    #: a confirm the worker HOLDS on it (money may have moved), never fails it.
    card_codes_scrubbed: int = 0
    #: The conversation id the provider answered under (validated), to check it kept ours.
    context_id: Optional[str] = None
    #: Whether the action sent may have changed state on the provider's side.
    may_write: bool = False
    #: Set on a checkout setup's answer only: a text part shows an amount the ceiling cannot be verified
    #: against (read here with services/payment_orchestration/checkout_amounts; the text is never returned).
    text_amounts_refused: bool = False
    guest_session_verified: bool = False
    elapsed_s: float = 0.0
    #: Part of credential_fields_stripped due only to enrollment receipts on method rows.
    #: The picker may include those for existing cards before any token is requested.
    picker_metadata_stripped: int = 0
    #: `auth_failed` because the provider answered the token exchange 429. Not an `http_status`: the request itself got none.
    throttled: bool = False

    @property
    def resend_safe(self) -> bool:
        """True only when sending the same action again cannot do a write twice: a read, or a
        write the provider definitely refused (a 4xx other than 408, an error card, no token)."""
        return not self.may_write or self.kind in ("http_error", "error_card", "auth_failed")

    @property
    def ok(self) -> bool:
        return self.kind == "cards" and self.task_state not in _FAILED_TASK_STATES

    def card(self, component: str) -> Optional[Card]:
        for card in self.cards:
            if card.component == component:
                return card
        return None


# ── credential stripping ─────────────────────────────────────────────────────────────────────


def _canon(key: Any) -> str:
    return str(key).lower().replace("_", "").replace("-", "").replace(".", "")


def _luhn(digits: str) -> bool:
    total = 0
    for index, char in enumerate(reversed(digits)):
        n = int(char)
        if index % 2:
            n = n * 2 - 9 if n > 4 else n * 2
        total += n
    return total % 10 == 0


def _has_card_number(text: str) -> bool:
    return any(_luhn(re.sub(r"[ -]", "", m.group(0))) for m in _CARD_DIGITS_RE.finditer(text))


def _is_credential_key(key: Any, parent: str = "") -> bool:
    """`parent` is the canonical key of the enclosing object (`token` for `token.number`)."""
    canon = _canon(key)
    text = str(key)
    return (
        canon in _CREDENTIAL_LEAF_KEYS
        or (canon == "dtvc" and mc_enabled())
        or canon.startswith(_CREDENTIAL_SUBTREE_PREFIXES)
        or any(part in canon for part in _CREDENTIAL_KEY_PARTS)
        or ("token" in canon and canon.endswith(("number", "value", "pan")))
        or ("token" in parent and canon in ("number", "value", "pan", "data"))
        or _has_card_number(text)
        or bool(_BASE64_BLOB_RE.search(text))
    )


def _digits_expected(key: Any) -> bool:
    """A key whose value may legitimately be a long number: an order reference or a time."""
    canon = _canon(key)
    if any(word in canon for word in _CARD_WORDS):
        return canon in _REFERENCE_KEYS and "card" not in canon and "token" not in canon
    return canon in _REFERENCE_KEYS or canon.endswith(_TIME_KEY_SUFFIXES)


def _strip_string(value: str, *, digits: bool = True) -> Tuple[Optional[str], int]:
    """The string, or None when it carries a credential. The WHOLE value goes, not a substring:
    a mangled id would otherwise be sent back to the provider instead of failing loudly."""
    if digits and _has_card_number(value):
        return None, 1
    if not value.startswith(("https://", "http://")) and _BASE64_BLOB_RE.search(value):
        return None, 1
    return value, 0


def _strip_credentials(value: Any, depth: int = 0, parent: str = "") -> Tuple[Any, int]:
    """A copy of `value` with every credential field removed, and how many were removed."""
    if depth > _MAX_STRIP_DEPTH:
        return None, 1
    if isinstance(value, dict):
        out: Dict[str, Any] = {}
        removed = 0
        for key, item in value.items():
            if _is_credential_key(key, parent):
                removed += 1
                continue
            if _digits_expected(key) and (
                isinstance(item, str) or (isinstance(item, int) and not isinstance(item, bool))
            ):
                if isinstance(item, int):
                    out[key] = item
                    continue
                cleaned, count = _strip_string(item, digits=not _PURE_DIGITS_RE.match(item))
                out[key] = cleaned
                removed += count
                continue
            cleaned, count = _strip_credentials(item, depth + 1, _canon(key))
            out[key] = cleaned
            removed += count
        return out, removed
    if isinstance(value, list):
        items = []
        removed = 0
        for item in value:
            cleaned, count = _strip_credentials(item, depth + 1, parent)
            items.append(cleaned)
            removed += count
        return items, removed
    if isinstance(value, str):
        return _strip_string(value)
    if isinstance(value, int) and not isinstance(value, bool) and _has_card_number(str(abs(value))):
        return None, 1
    if isinstance(value, float) and value.is_integer() and _has_card_number(str(int(abs(value)))):
        return None, 1
    return value, 0


def _name(value: Any) -> Optional[str]:
    """A provider-supplied identifier (component, kind, action id), or None if it is not one."""
    if isinstance(value, str) and _NAME_RE.match(value) and not _has_card_number(value):
        return value
    return None


def _is_money_result(component: str) -> bool:
    return component.startswith(_MONEY_RESULT_PREFIXES)


#: `error_code` of an answer that carries a Mastercard refusal AND one of the cards below. It is not a refusal: an order
#: may be in, or may be one confirm away. Never failed on, never confirmed (a2a_rail_worker holds the purchase).
MC_REFUSAL_BESIDE_CHECKOUT = "mc_refusal_beside_checkout"
_CHECKOUT_PROGRESS = frozenset({"checkout.await", "checkout.result", "checkout.confirm"})


# ── response parsing ─────────────────────────────────────────────────────────────────────────


def _latest_agent_parts(task: Mapping[str, Any], *, token_request: bool = False) -> List[Mapping[str, Any]]:
    """The parts of the agent's answer to THIS message: agent messages after the last user one,
    or, when the history ends with the user's own message, the task's `status.message`."""
    history = task.get("history") if isinstance(task.get("history"), list) else []
    last_user = -1
    for index, message in enumerate(history):
        if isinstance(message, dict) and message.get("role") == "user":
            last_user = index
    messages = [m for m in history[last_user + 1:] if isinstance(m, dict) and m.get("role") == "agent"]
    # An exact replay of a single identified agent message carries no additional
    # answer. Preserve every distinct message, even if the two cards look alike.
    if (token_request and len(messages) == 2 and _name(messages[0].get("messageId"))
            and messages[0] == messages[1]):
        messages = messages[:1]
    status = task.get("status") if isinstance(task.get("status"), dict) else {}
    if not messages and isinstance(status.get("message"), dict) and status["message"].get("role") == "agent":
        messages = [status["message"]]
    parts: List[Mapping[str, Any]] = []
    for message in messages:
        if isinstance(message.get("parts"), list):
            parts.extend(p for p in message["parts"] if isinstance(p, dict))
    return parts


def _card_from(data: Mapping[str, Any]) -> Tuple[Card, int]:
    """Identifiers must look like identifiers (a PAN in an action id is dropped, not returned)."""
    raw_actions = data.get("actions") if isinstance(data.get("actions"), list) else []
    actions = tuple(
        CardAction(id=action_id, dispatch=_name(a.get("dispatch")), role=_name(a.get("role")))
        for a in raw_actions
        if isinstance(a, dict) and (action_id := _name(a.get("id")))
    )
    inner = data.get("data") if isinstance(data.get("data"), dict) else {}
    cleaned, removed = _strip_credentials(inner)
    component = _name(data.get("component")) or ""
    if not component and isinstance(data.get("component"), str) and _has_card_number(data["component"]):
        removed += 1
    kind = _name(data.get("kind"))
    return Card(component=component, kind=kind, data=cleaned, actions=actions), removed


def _reports_checkout(task: Mapping[str, Any], parts: List[Mapping[str, Any]]) -> bool:
    """A checkout card anywhere in this answer: its own parts, the status message or an artifact."""
    status = task.get("status") if isinstance(task.get("status"), dict) else {}
    artifacts = task.get("artifacts") if isinstance(task.get("artifacts"), list) else []
    groups: List[Any] = [parts]
    for holder in (status.get("message"), *artifacts):
        groups.append(holder.get("parts") if isinstance(holder, dict) else None)
    for part in (p for group in groups if isinstance(group, list) for p in group if isinstance(p, dict)):
        data = part.get("data")
        component = data.get("component") if isinstance(data, dict) else None
        if isinstance(component, str) and component in _CHECKOUT_PROGRESS:
            return True
    return False


def _artifacts_report_money(task: Mapping[str, Any]) -> bool:
    artifacts = task.get("artifacts") if isinstance(task.get("artifacts"), list) else []
    for artifact in artifacts:
        parts = artifact.get("parts") if isinstance(artifact, dict) else None
        for part in parts if isinstance(parts, list) else []:
            data = part.get("data") if isinstance(part, dict) else None
            component = data.get("component") if isinstance(data, dict) else None
            if isinstance(component, str) and _is_money_result(component):
                return True
    return False


#: A card security code echoed in text: a standalone 3-digit run beside a card-code word, with at most three
#: words or separators between them, either order ("cvv 715", "CVV: 715", "security code is 715",
#: "715 (cvv)", "davv=715"). Read case-insensitively after NFKC and the invisible-character strip. ANY such
#: code counts, ours or not: the DAVV is token data. Bare "card" and bare "verification" are NOT words here
#: ("card ending 123", "order verification 123", "card 1 of 3" never match).
#: Aligned with the credential and card-shaped key lists (cvv / cvc / cvn / cv2 / cid / csc, the dynamic ones).
_CARD_CODE_WORDS = (
    r"cvv2|cvc2|dcvv2|dcvv|dcvc|icvv|cvv|cvc|cvn|cv2|cid|csc|davv|dynamic[\W_]*(?:cvv2?|cvc|security[\W_]*code)"
    r"|security[\W_]*code|card[\W_]*code|verification[\W_]*code"
    r"|card[\W_]*verification(?:[\W_]*(?:value|number|code))?"
)
_CARD_CODE_GAP = r"(?:[\W_]+[a-z]+){0,3}[\W_]*"
_CARD_CODE_RE = re.compile(
    r"(?<![a-z0-9])(?:" + _CARD_CODE_WORDS + r")(?![a-z])" + _CARD_CODE_GAP + r"(?<![0-9])[0-9]{3}(?![0-9])"
    r"|(?<![0-9.,$])[0-9]{3}(?![0-9])[\W_]*(?:[a-z]+[\W_]+){0,3}?(?:" + _CARD_CODE_WORDS + r")(?![a-z])"
)


def _fold(text: str) -> str:
    """What a card-code match is made on: HTML entities and %-escapes decoded ("&#55;", "cvv%20715"), NFKC,
    invisible characters removed, lower case, every decimal digit (Arabic-Indic, full-width, ...) read as its
    ASCII digit, dotted letters joined ("c.v.v" -> "cvv"; never digits: "7.1.5" stays a version, not a code),
    and runs of whitespace collapsed to one space."""
    text = html.unescape(text)
    if "%" in text:
        text = urllib.parse.unquote(text)
    text = checkout_amounts.normalise(text).lower()
    text = "".join(str(unicodedata.digit(ch)) if ch.isdigit() and not ch.isascii() and unicodedata.digit(ch, None) is not None
                   else ch for ch in text)
    text = _DOTTED_WORD_RE.sub(lambda m: m.group(0).replace(".", ""), text)
    return _WHITESPACE_RE.sub(" ", text)


#: A word spelt with dots between single LETTERS ("c.v.v", "c.v.v.2"). Digits are never joined: "Version 7.1.5"
#: must not read as the code 715.
_DOTTED_WORD_RE = re.compile(r"(?<![a-z0-9])(?:[a-z]\.){2,}[a-z0-9](?![a-z0-9])")
_WHITESPACE_RE = re.compile(r"\s+")


def has_card_code(text: Any) -> bool:
    """Whether `text` shows ANY card security code (`_CARD_CODE_RE`): the rule for answers AFTER the confirm,
    where a match holds (safe) and the DAVV is no longer known. Pure; never logs."""
    if not isinstance(text, str) or not text:
        return False
    folded = _fold(text)
    return _CARD_CODE_RE.search(folded.replace("dtvc", "davv") if mc_enabled() else folded) is not None


def davv_echo_matcher(davv: str) -> Callable[[Any], bool]:
    """The rule for the relay's setup answer (BEFORE the confirm): only OUR DAVV, digits folded to ASCII and
    separators allowed between them ("7 1 5", "7-1-5"), beside a card-code word, at most three words away.
    "CVV verified. Order 123" is not our code, so the purchase is not cancelled for it. A leading-zero DAVV
    ("077") is also caught without its zeros ("cvv 77"), as it reads once echoed as a number."""
    forms = {davv}
    short = _davv_short_form(davv)
    if short is not None:
        forms.add(short)
    digits = "|".join(r"[\W_]?".join(re.escape(d) for d in form) for form in sorted(forms, key=len, reverse=True))
    code = r"(?<![0-9])(?:" + digits + r")(?![0-9])"
    pattern = re.compile(
        r"(?<![a-z0-9])(?:" + _CARD_CODE_WORDS + r")(?![a-z])" + _CARD_CODE_GAP + code
        + r"|" + code + r"[\W_]*(?:[a-z]+[\W_]+){0,3}?(?:" + _CARD_CODE_WORDS + r")(?![a-z])")

    def _matches(text: Any) -> bool:
        if not isinstance(text, str) or not text:
            return False
        folded = _fold(text)
        return pattern.search(folded.replace("dtvc", "davv") if mc_enabled() else folded) is not None

    return _matches


def _scrub_card_codes(value: Any, matches: Callable[[Any], bool] = has_card_code, depth: int = 0) -> Tuple[Any, int]:
    """`value` with every string that shows a card code (`matches`) removed WHOLE (None), and how many."""
    if depth > _MAX_STRIP_DEPTH:
        return value, 0
    if isinstance(value, dict):
        out: Dict[str, Any] = {}
        total = 0
        for key, item in value.items():
            out[key], count = _scrub_card_codes(item, matches, depth + 1)
            total += count
        return out, total
    if isinstance(value, list):
        items, total = [], 0
        for item in value:
            cleaned, count = _scrub_card_codes(item, matches, depth + 1)
            items.append(cleaned)
            total += count
        return items, total
    if isinstance(value, str) and matches(value):
        return None, 1
    return value, 0


def _dtvc_refused(text: Any) -> bool:
    return isinstance(text, str) and bool(re.search(r"\bDTVC\)? cannot be charged here\b", text, re.I))


def token_evidence(value: Any, depth: int = 0) -> bool:
    """Detect a possible mint on a picker or refusal, including inside scrubbed objects."""
    if depth > _MAX_STRIP_DEPTH:
        return True
    if isinstance(value, dict):
        return any(_canon(key) in {
            "paymenttokenid", "paymenttoken", "tokenid", "token", "networktoken",
            "paymenturl", "authenticationurl", "checkouturl",
        } or token_evidence(item, depth + 1) for key, item in value.items())
    return isinstance(value, list) and any(token_evidence(item, depth + 1) for item in value)


#: What a text that reports an issued token holds: the word, a page's link or a card-length number. MEASURED on saved
#: test-service answers (2026-11): every approval page's and token result's text names its token, no card list's does.
_TEXT_TOKEN_RE = re.compile(r"token|ptk_|cryptogram|://|(?:[0-9][ -]?){13}", re.I)


def text_token_evidence(text: Any) -> bool:
    """`token_evidence` for a text: whether it may name an issued token. Not a string: True (nothing was read)."""
    return not isinstance(text, str) or _TEXT_TOKEN_RE.search(unicodedata.normalize("NFKC", text)) is not None


#: The subjects worth telling apart when a token request is answered in text only: our word, and how a text names it.
#: Of the provider's texts one is known (2026-12-24: it asks for the currency), so `none` proves nothing and a name is a
#: lead to look into, never a reason to fail, retry or replace a purchase.
_TEXT_NAMES: Tuple[Tuple[str, "re.Pattern[str]"], ...] = (
    ("order_description", re.compile(r"order[\W_]{0,3}description|spent on|订单(?:描述|说明)")),
    ("currency", re.compile(r"(?<![a-z])currenc(?:y|ies)(?![a-z])|币种|货币")),
    ("passkey", re.compile(r"(?<![a-z])(?:pass[\W_]{0,3}keys?(?![a-z])|fido)|通行密钥")),
    ("not_supported", re.compile(
        r"not[\W_]{1,3}(?:be[\W_]{1,3}|yet[\W_]{1,3}|currently[\W_]{1,3})?support|n['’]?t[\W_]{1,3}support|unsupported"
        r"|not[\W_]{1,3}eligible|ineligible|不支持")),
)


def text_names(text: Any) -> FrozenSet[str]:
    """Which of the subjects in `_TEXT_NAMES` a text names. Returns our own words, never a part of the text."""
    if not isinstance(text, str):
        return frozenset()
    folded = _fold(text)
    return frozenset(name for name, pattern in _TEXT_NAMES if pattern.search(folded))


def _picker_enrollment_field(key: str, value: Any) -> bool:
    # The scrubber removes the entire upstream object as one field. Only
    # exempt it after checking the original contents, never the scrubbed copy.
    name = _canon(key)
    if name == "upstreamcardinfo":
        return value is None or (isinstance(value, dict) and not token_evidence(value))
    if name == "expirydate":
        return value is None or (isinstance(value, str) and bool(_TOKEN_EXPIRY_RE.fullmatch(value)))
    return name in {"first6no", "first6", "paymentaccountreference", "par"} and not isinstance(value, (dict, list))


def _token_status_echo(extra: Any, parts: List[Mapping[str, Any]]) -> bool:
    """Status may echo the same parts with scalar transport metadata.
    Check both copies before scrubbing. Never discard a second card or token."""
    # An explicit empty agent message cannot confirm a nonempty answer in
    # history. Do not treat parts=[] like an omitted status message.
    if not isinstance(extra, list) or len(extra) != len(parts):
        return False
    for echo, original in zip(extra, parts):
        if not isinstance(echo, dict):
            return False
        for part in (original, echo):
            metadata = part.get("metadata")
            # Null carries no fields, just like omitted metadata. Still inspect
            # the other copy and compare all non-metadata fields below.
            if metadata is None:
                continue
            if (not isinstance(metadata, dict) or token_evidence(metadata)
                    or any(isinstance(v, (dict, list)) or has_card_code(v) for v in metadata.values())
                    or _strip_credentials(metadata)[1]):
                return False
        if {k: v for k, v in echo.items() if k != "metadata"} != {k: v for k, v in original.items() if k != "metadata"}:
            return False
    return True


def _artifacts_repeat(task: Mapping[str, Any], parts: List[Mapping[str, Any]]) -> bool:
    """Every artifact only repeats parts already read from the answer (`_token_status_echo`, part by part), so ignoring
    it loses nothing. MEASURED on a token request: the answer is a text and the approval card, and its one artifact is
    that same card. A second card, another token, a text not in the answer, an artifact with no parts, or token
    evidence beside the parts: False, and the caller keeps the outcome unknown."""
    artifacts = task.get("artifacts")
    if artifacts is None:
        return True
    if not isinstance(artifacts, list):
        return False
    for artifact in artifacts:
        held = artifact.get("parts") if isinstance(artifact, dict) else None
        if not isinstance(held, list) or not held:
            return False
        rest = {key: value for key, value in artifact.items() if key != "parts"}
        if token_evidence(rest) or _scrub_card_codes(rest)[1] or _strip_credentials(rest)[1]:
            return False
        if not all(any(_token_status_echo([part], [read]) for read in parts) for part in held):
            return False
    return True


def parse_response(body: Any, *, card_code: Callable[[Any], bool] = has_card_code,
                   token_request: bool = False, mastercard: bool = True) -> A2AResult:
    """Classify one JSON-RPC response body. Pure: no I/O, no logging. `card_code` decides which echoed card
    codes count (any code by default; the relay's setup answer passes `davv_echo_matcher(<our DAVV>)`).
    `mastercard` False: the caller knows this purchase does not pay with a Mastercard, so an error card is only an
    error card, never a Mastercard refusal (`INVALID_PAYMENT_METHOD` names no network)."""
    if not isinstance(body, dict):
        return A2AResult(kind="protocol_error")
    if "error" in body:
        return A2AResult(kind="protocol_error")
    task = body.get("result")
    if not isinstance(task, dict) or task.get("kind") != "task":
        return A2AResult(kind="protocol_error")
    status = task.get("status") if isinstance(task.get("status"), dict) else {}
    state = status.get("state")
    echoed = task.get("contextId")
    result = A2AResult(
        kind="cards",
        task_state=state if isinstance(state, str) and state in _TASK_STATES else None,
        context_id=(
            echoed if isinstance(echoed, str) and _CONTEXT_ID_RE.match(echoed) and not _has_card_number(echoed)
            else None
        ),
    )
    money = False
    refusal = None
    # A Mastercard charge refusal is evidence only at a later step. It cannot
    # establish that a token request failed without issuing a token.
    mc = mc_enabled() and not token_request
    parts = _latest_agent_parts(task, token_request=token_request)
    for part in parts:
        if part.get("kind") == "data" and isinstance(part.get("data"), dict):
            card, removed = _card_from(part["data"])
            result.credential_fields_stripped += removed
            if token_request and removed and card.component == "payment.method-list":
                # Count only v2.8 enrollment fields on the method itself. An extra token
                # on the picker or elsewhere in a row must still block a second mint.
                methods = part["data"]["data"].get("methods")
                if isinstance(methods, list):
                    result.picker_metadata_stripped += sum(
                        1 for method in methods if isinstance(method, dict) for key, value in method.items()
                        if _picker_enrollment_field(key, value)
                    )
            scrubbed_data, codes = _scrub_card_codes(card.data, card_code)
            if codes:
                card = Card(component=card.component, kind=card.kind, data=scrubbed_data, actions=card.actions)
                result.card_codes_scrubbed += codes
                result.credential_fields_stripped += codes
            if card.component == "error":
                if mc and _dtvc_refused(card.data.get("message")):
                    refusal = "mc_dtvc_charge_refused"
                if mc and card.data.get("upstream_code") == "INVALID_PAYMENT_METHOD":
                    refusal = "mc_invalid_payment_method"
                code = str(card.data.get("code") or "")
                result.kind = "error_card"
                result.error_code = code if _ERROR_CODE_RE.match(code) else "UNKNOWN"
                result.recoverable = bool(card.data.get("recoverable"))
            money = money or _is_money_result(card.component)
            result.cards.append(card)
        elif part.get("kind") == "text":
            if mc and _dtvc_refused(part.get("text")):
                refusal = "mc_dtvc_charge_refused"
            result.text_parts += 1
            if token_request and text_token_evidence(part.get("text")):
                result.text_token_evidence = True
            if token_request:
                result.text_names |= text_names(part.get("text"))
            if card_code(part.get("text")):
                result.card_codes_scrubbed += 1
                result.credential_fields_stripped += 1
    # Artifacts are never returned, but a money-result card there is still a money flow.
    money = money or _artifacts_report_money(task)
    if token_request:
        # History normally repeats the status message, and an artifact the card in history (measured on the
        # test service, 2026-12-22). An ADDITIONAL answer in either must never turn a picker into permission to mint.
        message = status.get("message")
        extra = message.get("parts") if isinstance(message, dict) and message.get("role") == "agent" else parts
        if not _artifacts_repeat(task, parts) or not _token_status_echo(extra, parts):
            money = money or _artifacts_report_money({"artifacts": [message]})
            result.kind = "outcome_unknown"
    if money:
        result.kind = "money_result"
    elif refusal and _reports_checkout(task, parts):
        # Not a clean refusal: the cards stay, and no reader may take this for an answer it can act on.
        result.kind, result.error_code, result.recoverable = "error_card", MC_REFUSAL_BESIDE_CHECKOUT, False
        logger.error("a2a_rail: %s refusal=%s", MC_REFUSAL_BESIDE_CHECKOUT, refusal)
    elif refusal and mastercard:
        result.kind, result.error_code, result.recoverable = "error_card", refusal, False
        result.cards.clear()
        logger.warning("a2a_rail: %s", refusal)
    elif result.kind == "cards" and not result.cards:
        result.kind = "unexpected_text" if result.text_parts else "protocol_error"
    return result


# ── the checkout relay (rule 1's one exception) ──────────────────────────────────────────────

#: The card brands the checkout skill takes (`card.brand`).
CHECKOUT_CARD_BRANDS: FrozenSet[str] = frozenset({"visa", "mastercard"})
#: Brands KNOWN never to fit that form, letters and digits only (`names_unusable_brand`). Not "anything else": a label we do
#: not know (or none) is no evidence, since the relay reads the brand from the approval's own answer.
CHECKOUT_UNUSABLE_BRANDS: FrozenSet[str] = frozenset({
    "unionpay", "chinaunionpay", "unionpayinternational", "amex", "americanexpress", "discover", "jcb",
    "diners", "dinersclub", "dinersclubinternational", "maestro",
})


def names_unusable_brand(brand: Any) -> bool:
    """The card's label is, whole, a brand the checkout's card form can never take, in any case or spacing."""
    return isinstance(brand, str) and re.sub(r"[^a-z0-9]", "", brand.lower()) in CHECKOUT_UNUSABLE_BRANDS
#: The shipping fields the checkout skill takes (measured 2026-11-17). This is the REQUEST's field list, not an
#: address rule: which fields an address needs is the merchant platform's checkout's, which the skill fills.
#: `state` and `zip_code` are sent when the buyer gave a region / postcode and are never required: the provider does
#: not ask for them; a store platform may.
CHECKOUT_SHIPPING_REQUIRED: Tuple[str, ...] = (
    "email", "first_name", "last_name", "phone", "country", "address1", "city",
)
CHECKOUT_SHIPPING_OPTIONAL: Tuple[str, ...] = ("address2", "state", "zip_code")
_CHECKOUT_SHIPPING_MAX = 256
_TOKEN_NUMBER_RE = re.compile(r"^[0-9]{13,19}\Z")
_TOKEN_EXPIRY_RE = re.compile(r"^(0[1-9]|1[0-2])([0-9]{2})\Z")
_IDEMPOTENCY_KEY_RE = re.compile(r"^[A-Za-z0-9_.:-]{8,128}\Z")
_COUNTRY_RE = re.compile(r"^[A-Z]{2}\Z")


#: The DAVV: exactly three ASCII digits (a dynamic CVV).
_DAVV_RE = re.compile(r"^[0-9]{3}\Z")


def davv_from_network_token(network_token: Any, expected: str = DAVV_MARKER, *, brand: Any = None) -> Optional[str]:
    """Read only the requested form credential. A cryptogram never substitutes for a CVC."""
    if not isinstance(network_token, Mapping):
        return None
    if network_token.get(DAVV_MARKER_FIELD) != expected:
        return None
    if mc_enabled():
        required = {"DAVV": "visa", "DTVC": "mastercard"}.get(expected)
        actual = str(network_token.get("brand") or brand or "").strip().lower()
        if not required or actual != required or (brand and str(brand).strip().lower() != required):
            return None
        if expected == "DTVC" and network_token.get("cryptogram") not in (None, ""):
            return None
    elif expected != DAVV_MARKER:
        return None
    value = network_token.get(DAVV_FIELD)
    return value if isinstance(value, str) and _DAVV_RE.match(value) else None


def checkout_card_from_network_token(network_token: Any, *, brand: Any, name: Any,
                                     expected: str = DAVV_MARKER) -> Optional[Dict[str, str]]:
    """THE ONE PLACE the approved network token becomes the checkout skill's `card`. Pure: no I/O, no
    logging, never raises; None when any field is missing or malformed (the caller sees only that).

    THE PROVIDER'S ANSWER (11-18): `checkout.setup` has no network-token field; the card is filled as a
    normal card, EXACTLY these five keys (their example: {"number", "expiry", "cvv", "name", "brand"}):
      number = `networkToken.value` (the DPAN); expiry = `networkToken.expiryDate` read as MMYY and sent as
      "MM/YY"; cvv = the requested three-digit DAVV or DTVC from networkToken.cvv;
      name = the buyer's first + last name from the purchase's shipping contact (no cardholder name is
      received); brand = the card's brand (visa or mastercard).
    The cryptogram and the ECI (the TAVV, for gateway token transactions) are NEVER sent. No DAVV: None (the
    relay says `davv_missing`); any other field missing or malformed, an empty name included: None."""
    if not isinstance(network_token, Mapping):
        return None
    number = network_token.get("value")
    davv = davv_from_network_token(network_token, expected, brand=brand)
    expiry = network_token.get("expiryDate")
    card_brand = str(brand or "").strip().lower()
    holder = " ".join(str(name or "").split())
    if not (isinstance(number, str) and _TOKEN_NUMBER_RE.match(number)):
        return None
    if davv is None:
        return None
    match = _TOKEN_EXPIRY_RE.match(expiry) if isinstance(expiry, str) else None
    if match is None or card_brand not in CHECKOUT_CARD_BRANDS or not 0 < len(holder) <= _CHECKOUT_SHIPPING_MAX:
        return None
    return {
        "number": number,
        "expiry": f"{match.group(1)}/{match.group(2)}",
        "cvv": davv,
        "name": holder,
        "brand": card_brand,
    }


def _clean_field(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > _CHECKOUT_SHIPPING_MAX or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text):
        return None
    return text


def checkout_shipping(value: Any) -> Optional[Dict[str, str]]:
    """The checkout skill's `shipping`, validated, or None. Only the skill's own keys; every required
    one present (`state` and `zip_code` are not); no value that carries a card number (an address is never a way
    to send card data). Never raises, never logs (the values are the buyer's PII)."""
    if not isinstance(value, Mapping):
        return None
    allowed = set(CHECKOUT_SHIPPING_REQUIRED) | set(CHECKOUT_SHIPPING_OPTIONAL)
    if not set(value) <= allowed:
        return None
    out: Dict[str, str] = {}
    for key in (*CHECKOUT_SHIPPING_REQUIRED, *CHECKOUT_SHIPPING_OPTIONAL):
        if value.get(key) is None:
            continue
        text = _clean_field(value.get(key))
        if text is None or _has_card_number(text):
            return None
        out[key] = text
    if any(key not in out for key in CHECKOUT_SHIPPING_REQUIRED) or not _COUNTRY_RE.match(out["country"]):
        return None
    return out


if TYPE_CHECKING:
    from services.payment_orchestration.guest_cart import CartRequest


@dataclass(frozen=True)
class CheckoutSetup:
    """What the relay sends with the token: everything but the card, which only this module builds.
    The buyer's address and name are kept out of repr, so an error message cannot quote them."""

    checkout_url: str = field(repr=False)
    shipping: Mapping[str, str] = field(repr=False)
    cardholder_name: str = field(repr=False)
    #: Deterministic per purchase (the provider lists it as required), so a repeat is one checkout.
    idempotency_key: str = ""
    #: The approval ceiling (minor units): the setup answer's PROSE is read against it here, in the
    #: transport, so no text leaves this module (`text_amounts_refused`). None: any text part refuses.
    ceiling_minor: Optional[int] = None
    #: The purchase's currency. Outside USD no prose amount can be verified (none is measured): any amount-shaped
    #: text part refuses (checkout_amounts.text_amount_shaped). None (not given) is read as "not USD": refused too.
    currency: Optional[str] = None
    cart_request: Optional[CartRequest] = field(default=None, repr=False)


def _setup_problem(setup: Any) -> Optional[str]:
    """Why `setup` cannot be sent (a fixed phrase, never a value), or None."""
    if not isinstance(setup, CheckoutSetup):
        return "setup must be a CheckoutSetup"
    url = str(setup.checkout_url or "")
    authority = url.split("/", 3)[2] if url.startswith("https://") and url.count("/") >= 2 else ""
    if not authority or "@" in authority or len(url) > 2048 or any(ch.isspace() or ord(ch) < 0x20 for ch in url):
        return "checkout_url must be an https URL with a host and no credentials"
    if checkout_shipping(setup.shipping) is None:
        return "shipping is incomplete or not the checkout's shape"
    if not _IDEMPOTENCY_KEY_RE.match(str(setup.idempotency_key or "")):
        return "idempotency_key must be 8..128 of [A-Za-z0-9_.:-]"
    return None


def checkout_setup_problem(setup: Any) -> Optional[str]:
    """Why `relay_token_to_checkout` would refuse `setup` before sending anything (a fixed phrase), or
    None. Lets a caller check BEFORE it records a write-ahead."""
    return _setup_problem(setup)


@dataclass
class TokenRelay:
    """The outcome of `relay_token_to_checkout`. Both answers are stripped like every other answer.

    token     the answer to the token step that was sent (`paid` or the await poll)
    checkout  the answer to `checkout.setup#submit`, or None when it was not sent
    refused   why it was not sent although the answer was THIS purchase's ACTIVE token (a code:
              `network_token_missing`, `davv_missing`, `card_unmappable`, `cart_unavailable`, or on purpose
              STOPPED_BEFORE_CHECKOUT); None otherwise
    store_reason  with `cart_unavailable`: the store's own refusal (db/agenpaz_store_verdicts.STORE_REASONS), or
              None when the cart failed on our side (a timeout, a check of ours, the budget)
    """

    token: A2AResult
    checkout: Optional[A2AResult] = None
    refused: Optional[str] = None
    store_reason: Optional[str] = None


#: The reusable-Visa checkout's switch (PR 4): `relay_credential_to_checkout` refuses before anything while it is not "1".
VIC_CHECKOUT_ENABLED_ENV = "AGENPAS_VIC_CHECKOUT_ENABLED"


@dataclass
class CredentialRelay:
    """The outcome of `relay_credential_to_checkout`: the setup's answer (stripped and scrubbed by value), or why
    nothing was sent (`credential_unreadable`, `davv_missing`, `card_unmappable`). Exactly one is set."""

    checkout: Optional[A2AResult] = None
    refused: Optional[str] = None


#: A known credential value shorter than this is matched exactly, never as a substring: an expiry like
#: "1129" occurs inside ordinary ids and order numbers.
_SCRUB_SUBSTRING_MIN = 8




def _davv_short_form(davv: str) -> Optional[str]:
    """A leading-zero DAVV without its zeros ("077" -> "77"), as an echo reads once it went through a number; None
    when there is no leading zero, or when fewer than TWO digits would remain ("007", "000"): a one-digit needle
    would cancel on any `quantity: 7`, `errorCount: "0"` or "Ships in 7 days". Such a DAVV is caught verbatim
    ("007"), and in prose beside a card word as written. RESIDUAL: a short form split across two values
    ({"a": "7", "b": "7"}) is not caught; nothing stores or sends it."""
    if not (davv.isdigit() and davv.isascii()):
        return None
    short = str(int(davv))
    return short if short != davv and len(short) >= 2 else None


def _scrub_needles(network_token: Mapping[str, Any]) -> Tuple[Tuple[str, ...], FrozenSet[str]]:
    """(substrings, exact values) to scrub: the token's value and cryptogram anywhere in a string, its
    expiry (raw and as "MM/YY") and its DAVV (`DAVV_FIELD`) only as a WHOLE value: "715" alone, never inside
    another value ("$715.00", "Suite 715"), and in prose only as a whole token in card context; a leading-zero
    DAVV also without its zeros when two digits remain (`_davv_short_form`).
    ON PURPOSE the needle reads `networkToken.cvv` WITHOUT the dynamicDataType marker: an unmarked cvv is never
    relayed (davv_missing comes first), and scrubbing it if echoed is only stricter. Do not "fix" it."""
    contains: List[str] = []
    exact = set()
    for key in ("value", "cryptogram", "expiryDate", DAVV_FIELD):
        raw = network_token.get(key)
        if not isinstance(raw, str) or not raw.strip():
            continue
        raw = raw.strip()
        short = _davv_short_form(raw) if key == DAVV_FIELD else None
        if short is not None:
            # A leading-zero DAVV ("077") may come back as the number 77 or the string "77": the same code.
            exact.add(short)
        # A cryptogram is base64: its padding is optional, so the unpadded form is the same credential.
        for form in {raw, raw.rstrip("=")} if key == "cryptogram" else {raw}:
            if len(form) >= _SCRUB_SUBSTRING_MIN and key != DAVV_FIELD:
                contains.append(form)
            exact.add(form)
        match = _TOKEN_EXPIRY_RE.match(raw) if key == "expiryDate" else None
        if match:
            exact.add(f"{match.group(1)}/{match.group(2)}")
    return tuple(contains), frozenset(exact)


def _scrub_value(value: Any, contains: Tuple[str, ...], exact: FrozenSet[str], depth: int = 0) -> Tuple[Any, int]:
    """`value` with every string (or number) that is, or carries, a known credential removed WHOLE."""
    def hit(text: str) -> bool:
        return text in exact or any(needle in text for needle in contains)

    if depth > _MAX_STRIP_DEPTH:
        return None, 1
    if isinstance(value, dict):
        out: Dict[str, Any] = {}
        removed = 0
        for key, item in value.items():
            if hit(str(key)):
                removed += 1
                continue
            out[key], count = _scrub_value(item, contains, exact, depth + 1)
            removed += count
        return out, removed
    if isinstance(value, list):
        items, removed = [], 0
        for item in value:
            cleaned, count = _scrub_value(item, contains, exact, depth + 1)
            items.append(cleaned)
            removed += count
        return items, removed
    if isinstance(value, str) or (isinstance(value, (int, float)) and not isinstance(value, bool)):
        text = str(int(value)) if isinstance(value, float) and value.is_integer() else str(value)
        return (None, 1) if hit(text) else (value, 0)
    return value, 0


def _scrub_values(result: Optional[A2AResult], network_token: Any) -> None:
    """Remove the token's own value, cryptogram and expiry BY VALUE from every card of `result`, in place:
    whatever key the provider echoes them under (rule 1). Counted in `credential_fields_stripped`."""
    if result is None or not isinstance(network_token, Mapping):
        return
    contains, exact = _scrub_needles(network_token)
    if not contains and not exact:
        return
    def hit(text: Optional[str]) -> bool:
        return bool(text) and (text in exact or any(n in text for n in contains))

    if hit(result.context_id):
        result.context_id = None
        result.credential_fields_stripped += 1
    cards: List[Card] = []
    for card in result.cards:
        data, removed = _scrub_value(card.data, contains, exact)
        component, kind = card.component, card.kind
        for name in (component, kind or ""):
            if name and (name in exact or any(n in name for n in contains)):
                removed += 1
        if component in exact or any(n in component for n in contains):
            component = ""
        if kind is not None and (kind in exact or any(n in kind for n in contains)):
            kind = None
        actions = []
        for action in card.actions:
            if hit(action.id):
                removed += 1
                continue
            dispatch = None if hit(action.dispatch) else action.dispatch
            role = None if hit(action.role) else action.role
            removed += (dispatch != action.dispatch) + (role != action.role)
            actions.append(CardAction(id=action.id, dispatch=dispatch, role=role))
        actions = tuple(actions)
        result.credential_fields_stripped += removed
        cards.append(Card(component=component, kind=kind, data=data, actions=actions))
    result.cards = cards


#: A word before a short credential value in prose that says it IS the card's (an expiry): "exp 11/29",
#: "expires 1129", "valid thru 11/29", "card ending ... 11/29".
_PROSE_CARD_CONTEXT_RE = re.compile(r"(?i)\b(?:exp\w*|valid|thru|through|card)\b\W*(?:\w+\W+){0,2}\Z")


def _scrub_prose(text: str, contains: Tuple[str, ...], exact: FrozenSet[str]) -> str:
    """The token's value and cryptogram removed from prose anywhere; a short value (the expiry "1129" /
    "11/29") only as a whole token in card context, never inside an amount or an id: "Order total:
    $1129.00" keeps its amount, so it is read (and refused) like any other."""
    for needle in sorted(contains, key=len, reverse=True):
        text = text.replace(needle, " ")
    for needle in sorted(set(exact) - set(contains), key=len, reverse=True):
        pattern = re.compile(r"(?<![\w$.,/])" + re.escape(needle) + r"(?![\w.,/])")
        text = pattern.sub(lambda m: " " if _PROSE_CARD_CONTEXT_RE.search(m.string[:m.start()]) else m.group(0), text)
    return text


def _text_parts_refused(body: Any, network_token: Any, ceiling: Optional[int], currency: Optional[str]) -> bool:
    """Whether any text part of the agent's answer shows an amount the ceiling cannot be verified against
    (checkout_amounts.text_refused). The token's own values are removed from the text first. No ceiling:
    any text part refuses. A purchase in another currency than USD: any amount-shaped text part refuses, in
    whatever currency (checkout_amounts.text_amount_shaped). Never raises; the text is not kept."""
    try:
        task = body.get("result") if isinstance(body, dict) else None
        texts = [str(p.get("text") or "") for p in _latest_agent_parts(task) if p.get("kind") == "text"] if isinstance(
            task, dict) else []
        if not texts:
            return False
        if ceiling is None:
            return True
        contains, exact = _scrub_needles(network_token) if isinstance(network_token, Mapping) else ((), frozenset())
        if str(currency or "").upper() != "USD" and sum(len(t) for t in texts) > checkout_amounts.TEXT_SCAN_MAX_TOTAL_CHARS:
            return True  # bounded scan (fails closed): this much prose outside USD is refused unread
        for text in texts:
            text = _scrub_prose(text, contains, exact)
            if str(currency or "").upper() != "USD":
                if checkout_amounts.text_amount_shaped(text):
                    return True
                continue
            if checkout_amounts.text_refused(text, ceiling):
                return True
        return False
    except Exception:  # noqa: BLE001 - unreadable prose refuses (and nothing of it is logged)
        return True


def _approved_token(body: Any, expected_token_id: str) -> Optional[Mapping[str, Any]]:
    """The raw `payment.token-result` data in the agent's answer that names `expected_token_id` and is
    ACTIVE, or None. Reads the unstripped body: the caller must not keep or return what it gets."""
    task = body.get("result") if isinstance(body, dict) else None
    if not isinstance(task, dict):
        return None
    for part in _latest_agent_parts(task):
        data = part.get("data") if part.get("kind") == "data" else None
        inner = data.get("data") if isinstance(data, dict) else None
        if not (isinstance(inner, dict) and data.get("component") == "payment.token-result"):
            continue
        if inner.get("paymentTokenId") == expected_token_id and str(inner.get("status") or "").upper() == "ACTIVE":
            return inner
    return None


# ── the client ───────────────────────────────────────────────────────────────────────────────


class A2ARailClient:
    """One instance per process. Holds a per-member access-token cache; nothing else is stateful."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        transport: Any = None,
        clock: Callable[[], float] = time.monotonic,
        context_secret: Optional[str] = None,
        total_timeout_s: Optional[float] = None,
    ) -> None:
        self._base = validate_base_url(base_url)
        if not str(api_key or "").strip():
            raise A2ARailConfigError(f"{A2A_RAIL_API_KEY_ENV} is not set")
        self._api_key = str(api_key).strip()
        self._timeout_s = float(timeout_s)
        #: Wall-clock bound on one whole call (token exchange or action), on top of httpx's.
        self._total_timeout_s = float(total_timeout_s if total_timeout_s is not None else 2 * self._timeout_s)
        self._transport = transport
        self._clock = clock
        self._tokens: Dict[str, Tuple[str, float]] = {}
        # One in-flight exchange per member: a slow exchange for one buyer stalls only that buyer,
        # and concurrent calls for the same buyer share it. Entries leave when the exchange ends.
        self._minting: Dict[str, "asyncio.Future[Optional[str]]"] = {}
        #: Members whose last token exchange was answered 429.
        self._throttled: Set[str] = set()
        # Signs conversation ids. Its own secret when configured, so rotating the API key does not
        # orphan conversations waiting on a buyer; the API key otherwise.
        secret = str(context_secret or "").strip() or self._api_key
        self._context_key = secret.encode("utf-8")

    def context_for(self, member_id: str, ref: str) -> str:
        """The conversation id for one Pivota purchase (`ref`) by one buyer (`member_id`), signed.

        `send_action` accepts only ids made here FOR THAT MEMBER, so a caller can neither continue
        a conversation this client did not start (rule 2: some allowed steps are shared with a
        money flow) nor continue one buyer's conversation under another buyer's token.
        """
        if not _CONTEXT_REF_RE.match(str(ref or "")):
            raise ValueError("context ref must be 1..80 of [A-Za-z0-9_]")
        if not _MEMBER_ID_RE.match(str(member_id or "")):
            raise ValueError("member_id must be an opaque id of 1..128 safe characters")
        return f"pvt-{ref}-{self._context_sig(member_id, ref)}"

    def _context_sig(self, member_id: str, ref: str) -> str:
        message = f"a2a-context:{member_id}:{ref}".encode("utf-8")
        return hmac.new(self._context_key, message, hashlib.sha256).hexdigest()[:_CONTEXT_SIG_HEX]

    def _is_own_context(self, context_id: str, member_id: str) -> bool:
        match = re.fullmatch(r"pvt-([A-Za-z0-9_]{1,80})-([0-9a-f]{%d})" % _CONTEXT_SIG_HEX, context_id)
        return bool(match) and hmac.compare_digest(match.group(2), self._context_sig(member_id, match.group(1)))

    def _client(self):
        import httpx

        # `follow_redirects=False` explicitly: a 3xx re-sends the bearer token wherever Location
        # points, past the host allowlist. A redirect is a visible http_error instead.
        # `trust_env=False`: no environment proxy and no .netrc credentials for this host.
        return httpx.AsyncClient(
            timeout=self._timeout_s, follow_redirects=False, transport=self._transport, trust_env=False
        )

    async def _post_json(self, path: str, body: Mapping[str, Any], headers: Mapping[str, str]):
        """(status, parsed body or None, too_large). Raises httpx errors to the caller."""
        async with self._client() as client:
            async with client.stream(
                "POST", f"{self._base}{path}", json=dict(body),
                headers={"Content-Type": "application/json", **headers},
            ) as resp:
                chunks: List[bytes] = []
                size = 0
                async for chunk in resp.aiter_bytes():
                    size += len(chunk)
                    if size > MAX_BODY_BYTES:
                        return resp.status_code, None, True
                    chunks.append(chunk)
                raw = b"".join(chunks)
        try:
            return resp.status_code, json.loads(raw.decode("utf-8")) if raw else None, False
        except (UnicodeDecodeError, ValueError, RecursionError):
            return resp.status_code, None, False

    async def _access_token(self, member_id: str) -> Optional[str]:
        cached = self._tokens.get(member_id)
        if cached and cached[1] - self._clock() > TOKEN_REFRESH_MARGIN_S:
            return cached[0]
        pending = self._minting.get(member_id)
        if pending is None:
            pending = asyncio.ensure_future(self._mint(member_id))
            self._minting[member_id] = pending
            pending.add_done_callback(lambda _f, m=member_id: self._minting.pop(m, None))
        # Shielded: a caller that gives up does not cancel the exchange others are waiting on.
        return await asyncio.shield(pending)

    async def _mint(self, member_id: str) -> Optional[str]:
        self._throttled.discard(member_id)
        try:
            status, body, too_large = await asyncio.wait_for(
                self._post_json(TOKEN_PATH, {"api_key": self._api_key, "member_id": member_id}, {}),
                self._total_timeout_s,
            )
        except Exception as exc:  # noqa: BLE001 - every failure is "no token", logged by type only
            logger.warning("a2a_rail: token exchange failed error_type=%s", type(exc).__name__)
            return None
        token = body.get("access_token") if isinstance(body, dict) else None
        if status != 200 or too_large or not isinstance(token, str) or not token:
            logger.warning("a2a_rail: token exchange refused http_status=%s", status)
            if status == 429:
                self._throttled.add(member_id)
            return None
        try:
            expires_in = float(body.get("expires_in") or 0)
        except (TypeError, ValueError):
            expires_in = 0.0
        now = self._clock()
        if len(self._tokens) >= _TOKEN_CACHE_MAX:
            # Bounded: drop expired entries, then the soonest-expiring, never the one being set.
            for stale in [m for m, (_, exp) in self._tokens.items() if exp <= now]:
                self._tokens.pop(stale, None)
            while len(self._tokens) >= _TOKEN_CACHE_MAX:
                self._tokens.pop(min(self._tokens, key=lambda m: self._tokens[m][1]), None)
        self._tokens[member_id] = (token, now + max(0.0, expires_in))
        return token

    async def send_action(
        self,
        *,
        member_id: str,
        context_id: str,
        component: str,
        action: str,
        payload: Optional[Mapping[str, Any]] = None,
        mastercard: bool = True,
    ) -> A2AResult:
        """Send ONE structured action in conversation `context_id` on behalf of `member_id`. `mastercard`: see
        `parse_response`."""
        if (component, action) in RELAY_ONLY_ACTIONS:
            # Its payload is a card: only `relay_token_to_checkout` builds one (rule 1).
            raise ActionNotAllowed(f"{component}#{action} is sent only by the checkout relay")
        if (component, action) in TOKEN_RELAY_SOURCES and _platform_is_production() and checkout_step_enabled():
            # Rule 6 (b): in production the approved token is received only by the relay, which uses it
            # and returns nothing of it. (With the relay's dial off, `_send` refuses these anyway.)
            logger.error("a2a_rail: REFUSED %s#%s in production outside the checkout relay; nothing was sent",
                         component, action)
            raise TokenStepRefused(f"{component}#{action} is sent only through the checkout relay in production")
        result, _ = await self._send(
            member_id=member_id, context_id=context_id, component=component, action=action, payload=payload,
            mastercard=mastercard)
        return result

    async def relay_token_to_checkout(
        self,
        *,
        member_id: str,
        context_id: str,
        component: str,
        action: str,
        payload: Optional[Mapping[str, Any]] = None,
        expected_token_id: str,
        expected_marker: str = DAVV_MARKER,
        checkout_context_id: str,
        setup: CheckoutSetup,
    ) -> TokenRelay:
        """Send the token step `component#action` (`paid`, or the await poll) and, when its answer is
        the ACTIVE token `expected_token_id`, relay that token into the provider's checkout in the same
        call: `checkout.setup#submit` in `checkout_context_id`, with `setup` and the card this module
        builds from the raw answer (rule 1). Everything is checked before the first byte is sent, so a
        token never arrives with nowhere to go. Returns both answers stripped; never raises once the
        first request is out (a failure of the second request is classified, like any answer), but for a
        cancel: `CutBeforeSetup` when it came before the setup could have gone out."""
        if (component, action) == MC_PAID and (not mc_enabled() or expected_marker != "DTVC"):
            raise ActionNotAllowed("Mastercard approval requires DTVC")
        if expected_marker == "DTVC" and (not mc_enabled() or (component, action) not in (MC_PAID, ("payment.await", "poll"))):
            raise ActionNotAllowed("unexpected DTVC source")
        if (component, action) not in TOKEN_RELAY_SOURCES:
            raise ActionNotAllowed(f"{component}#{action} does not answer with the approved token")
        if not checkout_step_enabled():
            raise CheckoutStepRefused(f"the checkout relay is off ({A2A_RAIL_CHECKOUT_STEP_ENABLED_ENV})")
        problem = _setup_problem(setup)
        if problem is not None:
            raise ValueError(problem)
        if not (isinstance(expected_token_id, str) and _RAIL_TOKEN_ID_RE.match(expected_token_id)):
            raise ValueError("expected_token_id must be the rail's token id")
        self._check_conversation(member_id, checkout_context_id)
        # What the token answer carried, read from the raw body INSIDE `_send`, before its log line: the
        # approved token result and its network token, for the scrub and the card. Dropped in `finally`.
        held: Dict[str, Any] = {}

        def _take_token(result: A2AResult, body: Any) -> None:
            try:
                approved = _approved_token(body, expected_token_id) if result.ok else None
                network_token = approved.get("networkToken") if approved is not None else None
                held["approved"] = approved
                if isinstance(network_token, Mapping):
                    held["network_token"] = network_token
                    _scrub_values(result, network_token)
            except Exception as exc:  # noqa: BLE001 - never raised out of `_send`; the relay sends nothing
                logger.warning("a2a_rail: token answer unreadable error_type=%s", type(exc).__name__)
                held.clear()

        try:
            token_result, body = await self._send(
                member_id=member_id, context_id=context_id, component=component, action=action, payload=payload,
                inspect=_take_token, mastercard=expected_marker == "DTVC")
        except asyncio.CancelledError:
            held.clear()
            raise CutBeforeSetup() from None
        body = None
        relay = TokenRelay(token=token_result)
        approved = network_token = card = checkout_payload = None
        try:
            approved, network_token = held.get("approved"), held.get("network_token")
            token_card = token_result.card("payment.token-result") if token_result.ok else None
            if approved is None or token_card is None or token_card.data.get("paymentTokenId") != expected_token_id:
                # Not this purchase's ACTIVE token (pending, failed, another token, a money result): nothing
                # goes to the checkout; the caller reads `token` as it always has.
                return relay
            if not isinstance(network_token, Mapping):
                relay.refused = "dtvc_missing" if expected_marker == "DTVC" else "network_token_missing"
                return relay
            brand = approved.get("paymentBrand") or network_token.get("brand")
            if davv_from_network_token(network_token, expected_marker, brand=brand) is None:
                relay.refused = "dtvc_missing" if expected_marker == "DTVC" else "davv_missing"
                return relay
            card = checkout_card_from_network_token(network_token, brand=brand, name=setup.cardholder_name,
                                                    expected=expected_marker)
            if card is None:
                relay.refused = "card_unmappable"
                return relay
            if stops_before_checkout():
                relay.refused = STOPPED_BEFORE_CHECKOUT
                return relay
            url = setup.checkout_url
            receipt = None
            if setup.cart_request is not None:
                # The resolver has no access to the approval, card, shipping or partner context.
                from services.payment_orchestration import guest_cart, store_fetch_budget
                try:
                    req = setup.cart_request
                    if (not isinstance(req, guest_cart.CartRequest) or req.anchor != url
                            or setup.idempotency_key != f"pvt-{req.purchase}-checkout"):
                        raise ValueError()
                    async with store_fetch_budget.turn(req.host):  # waited for outside the cart's own time
                        resolved = await asyncio.wait_for(guest_cart.resolve(req), timeout=7)
                    if req.product_key.startswith(guest_cart.SESSION_PREFIX):
                        if not isinstance(resolved, guest_cart.browser_cart.Session):
                            raise ValueError()
                        url, receipt = resolved.url, resolved.receipt
                    elif isinstance(resolved, str):
                        url = resolved
                    else:
                        raise ValueError()
                except Exception as exc:
                    # No setup sent. Never fall back to the anchor or retry a possibly created cart.
                    relay.refused = "cart_unavailable"
                    # Only the store's own refusal is a store verdict (guest_cart.StoreSide); ours never is.
                    relay.store_reason = getattr(exc, "reason", None) if isinstance(exc, guest_cart.links.StoreSide) else None
                    return relay
            checkout_payload = {
                "checkout_url": url,
                "shipping": checkout_shipping(setup.shipping),
                "card": card,
                "idempotency_key": setup.idempotency_key,
            }
            known = network_token
            ceiling = setup.ceiling_minor
            currency = setup.currency

            def _read_setup_answer(result: A2AResult, body: Any) -> None:
                _scrub_values(result, known)
                if setup.cart_request is not None:
                    # The partner may echo a bearer checkout URL or just its opaque key.
                    key = re.split(r"[/=?]", url)[-1]
                    _scrub_values(result, {"value": url, "cryptogram": key if key != "checkout" else ""})
                if receipt is not None:
                    # Only the partner's single-use adoption callback receives this receipt.
                    confirm = result.card("checkout.confirm")
                    proof = confirm.data.get("guestCartReceipt") if confirm else None
                    result.guest_session_verified = isinstance(proof, str) and hmac.compare_digest(
                        proof.encode(), receipt.encode())
                # The answer's prose: read for amounts HERE, with the token's own values removed first, and
                # only a yes/no kept. Prose never leaves this module (rule 1).
                result.text_amounts_refused = _text_parts_refused(body, known, ceiling, currency)

            relay.checkout, _ = await self._send(
                member_id=member_id, context_id=checkout_context_id, component="checkout.setup",
                action="submit", payload=checkout_payload, inspect=_read_setup_answer,
                # Before the confirm: only an echo of OUR DAVV refuses the answer (cancel, not confirm).
                card_code=davv_echo_matcher(card["cvv"]), mastercard=expected_marker == "DTVC")
            known = None
        except Exception as exc:  # noqa: BLE001 - classified, never raised: the frame holds the token
            # `_send` classifies every transport failure itself; this is anything else. The setup may or
            # may not have gone out: outcome unknown (and the exception's text, which could quote a
            # value, is dropped: only its type is logged).
            logger.warning("a2a_rail: checkout relay failed error_type=%s", type(exc).__name__)
            relay.checkout = A2AResult(kind="outcome_unknown", may_write=True)
        finally:
            body = approved = network_token = card = checkout_payload = known = None  # noqa: F841 - drop them
            held.clear()
        return relay

    async def relay_credential_to_checkout(
        self,
        *,
        member_id: str,
        checkout_context_id: str,
        setup: CheckoutSetup,
        read_credential: Callable[[], Any],
    ) -> CredentialRelay:
        """The limit draw's twin of `relay_token_to_checkout` (rule 1, the second way): send ONE
        `checkout.setup#submit` in `checkout_context_id` with `setup` and the card this module builds from the
        drawn credential. `read_credential` is awaited HERE, only after every check that could refuse has
        passed; it returns an object with `number`, `expiry_mmyy`, `davv` and `brand` (vic_autodraw.DrawnCredential).
        The card is the same five keys, built by the same `checkout_card_from_network_token` (a DAVV only, never
        a cryptogram). Every check before the first byte raises (ValueError, CheckoutStepRefused); once the
        reader is called nothing raises: a reader that fails or answers anything else is `refused`, nothing sent.
        In production it is refused first, whatever every switch says (rule 8)."""
        if limit_checkout_refused_in_production():
            logger.error("a2a_rail: REFUSED the limit checkout.setup#submit in production; nothing was read or sent")
            raise CheckoutStepRefused("the limit checkout is refused in production")
        if os.getenv(VIC_CHECKOUT_ENABLED_ENV) != "1":
            raise CheckoutStepRefused(f"the limit checkout is off ({VIC_CHECKOUT_ENABLED_ENV})")
        if not checkout_step_enabled():
            raise CheckoutStepRefused(f"the checkout relay is off ({A2A_RAIL_CHECKOUT_STEP_ENABLED_ENV})")
        problem = _setup_problem(setup)
        if problem is not None:
            raise ValueError(problem)
        if not callable(read_credential):
            raise ValueError("read_credential must be a coroutine function")
        self._check_conversation(member_id, checkout_context_id)
        relay = CredentialRelay()
        drawn = network_token = card = checkout_payload = known = None
        try:
            try:
                drawn = await read_credential()
                network_token = {
                    "value": getattr(drawn, "number"), "expiryDate": getattr(drawn, "expiry_mmyy"),
                    DAVV_FIELD: getattr(drawn, "davv"), DAVV_MARKER_FIELD: DAVV_MARKER,
                }
                brand = getattr(drawn, "brand")
            except Exception as exc:  # noqa: BLE001 - the reader's text could quote a value: its type only
                logger.warning("a2a_rail: drawn credential unreadable error_type=%s", type(exc).__name__)
                relay.refused = "credential_unreadable"
                return relay
            if davv_from_network_token(network_token, brand=brand) is None:
                relay.refused = "davv_missing"
                return relay
            card = checkout_card_from_network_token(network_token, brand=brand, name=setup.cardholder_name)
            if card is None:
                relay.refused = "card_unmappable"
                return relay
            checkout_payload = {
                "checkout_url": setup.checkout_url,
                "shipping": checkout_shipping(setup.shipping),
                "card": card,
                "idempotency_key": setup.idempotency_key,
            }
            known = network_token
            ceiling, currency = setup.ceiling_minor, setup.currency

            def _read_setup_answer(result: A2AResult, body: Any) -> None:
                _scrub_values(result, known)
                result.text_amounts_refused = _text_parts_refused(body, known, ceiling, currency)

            relay.checkout, _ = await self._send(
                member_id=member_id, context_id=checkout_context_id, component="checkout.setup",
                action="submit", payload=checkout_payload, inspect=_read_setup_answer,
                card_code=davv_echo_matcher(card["cvv"]), mastercard=False)  # a limit's credential is a Visa's
        except Exception as exc:  # noqa: BLE001 - classified, never raised: the frame holds the credential
            logger.warning("a2a_rail: limit checkout relay failed error_type=%s", type(exc).__name__)
            relay.refused = None
            relay.checkout = A2AResult(kind="outcome_unknown", may_write=True)
        finally:
            drawn = network_token = card = checkout_payload = known = None  # noqa: F841 - drop them
        return relay

    def _check_conversation(self, member_id: str, context_id: str) -> None:
        if not _MEMBER_ID_RE.match(str(member_id or "")):
            raise ValueError("member_id must be an opaque id of 1..128 safe characters")
        if not _CONTEXT_ID_RE.match(str(context_id or "")):
            raise ValueError("context_id must be 1..128 safe characters")
        if not self._is_own_context(context_id, member_id):
            raise ValueError("context_id was not made by this client's context_for() for this member")

    async def _send(
        self,
        *,
        member_id: str,
        context_id: str,
        component: str,
        action: str,
        payload: Optional[Mapping[str, Any]] = None,
        inspect: Optional[Callable[[A2AResult, Any], None]] = None,
        card_code: Callable[[Any], bool] = has_card_code,
        mastercard: bool = True,
    ) -> Tuple[A2AResult, Any]:
        """(the classified, stripped result, the RAW parsed body or None). The raw body may carry a
        credential: only `relay_token_to_checkout` looks at it, and nothing returns it upward.
        `inspect(result, body)`, when given, runs on a parsed answer BEFORE it is logged (`_done`), so the
        relay's by-value scrub happens before any part of the answer reaches a log line."""
        if (component, action) not in ALLOWED_ACTIONS:
            raise ActionNotAllowed(f"{component}#{action} is not an allowed rail action")
        if (component, action) in TOKEN_STEP_ACTIONS and token_step_refused_in_production():
            logger.error(
                "a2a_rail: REFUSED %s#%s in production: the token step hands Pivota a network token and "
                "cryptogram, allowed in production only for the checkout relay (%s is off); nothing was sent",
                component, action, A2A_RAIL_CHECKOUT_STEP_ENABLED_ENV,
            )
            raise TokenStepRefused(f"{component}#{action} is refused in production (A2A token step)")
        if (component, action) == MC_PAID and not mc_enabled():
            raise ActionNotAllowed("Mastercard Agent Pay disabled")
        if (component, action) in CHECKOUT_WRITE_ACTIONS and not checkout_step_enabled():
            logger.error("a2a_rail: REFUSED %s#%s: the checkout dial is off; nothing was sent", component, action)
            raise CheckoutStepRefused(f"{component}#{action} is refused while the checkout dial is off")
        self._check_conversation(member_id, context_id)
        body = {
            "jsonrpc": "2.0",
            "id": str(uuid.uuid4()),
            "method": "message/send",
            "params": {
                "message": {
                    "messageId": str(uuid.uuid4()),
                    "role": "user",
                    "contextId": context_id,
                    # A DataPart and nothing else: there is no way to send free text (rule 3).
                    "parts": [{"kind": "data", "data": {
                        "component": component, "action": action, "payload": dict(payload or {}),
                    }}],
                }
            },
        }
        json.dumps(body)  # fail here, not mid-request, on a payload that cannot be serialised
        may_write = (component, action) not in READ_ONLY_ACTIONS
        started = self._clock()

        token = await self._access_token(member_id)
        if token is None:
            refused = A2AResult(kind="auth_failed", throttled=member_id in self._throttled)
            return self._done(refused, component, action, started), None
        import httpx

        try:
            # httpx's timeout is per phase (a drip-fed answer never trips it): this bounds the call.
            status, parsed, too_large = await asyncio.wait_for(
                self._post_json(MESSAGE_PATH, body, {"Authorization": f"Bearer {token}"}),
                self._total_timeout_s,
            )
        except (httpx.TimeoutException, asyncio.TimeoutError):
            kind = "outcome_unknown" if may_write else "timeout"
            return self._done(A2AResult(kind=kind), component, action, started), None
        except httpx.HTTPError:
            kind = "outcome_unknown" if may_write else "transport"
            return self._done(A2AResult(kind=kind), component, action, started), None
        except Exception:  # noqa: BLE001 - anything else mid-request: same rule, classified not raised
            kind = "outcome_unknown" if may_write else "transport"
            return self._done(A2AResult(kind=kind), component, action, started), None
        if status == 401:
            # The cached token was refused: forget it so the next call re-mints. Never resent here.
            self._tokens.pop(member_id, None)
        if too_large:
            kind = "outcome_unknown" if may_write else "too_large"
            return self._done(A2AResult(kind=kind, http_status=status), component, action, started), None
        if status != 200:
            # Only a 4xx (other than 408) proves a write was refused. A 5xx, a 408, a 202 or a 3xx
            # does not: on a maybe-write those are outcome_unknown.
            refused = 400 <= status < 500 and status != 408
            kind = "outcome_unknown" if may_write and not refused else "http_error"
            return self._done(A2AResult(kind=kind, http_status=status), component, action, started), None
        result = parse_response(parsed, card_code=card_code, mastercard=mastercard,
                                token_request=(component, action) in TOKEN_STEP_ACTIONS - TOKEN_RELAY_SOURCES)
        result.http_status = status
        if may_write and result.kind == "protocol_error":
            result.kind = "outcome_unknown"
        if inspect is not None:
            inspect(result, parsed)
        return self._done(result, component, action, started), parsed

    def _done(self, result: A2AResult, component: str, action: str, started: float) -> A2AResult:
        result.may_write = (component, action) not in READ_ONLY_ACTIONS
        result.elapsed_s = round(self._clock() - started, 3)
        # WARNING, not INFO: prod drops module-logger INFO (no handler below the root's WARNING), and this line is the
        # only per-call record of a rail call (no body is ever logged, rule 5). The 12-08 prod test order failed with
        # no such line to hand the provider. It carries names, a status and a time only.
        logger.warning(
            "a2a_rail: action=%s#%s kind=%s cards=%s http_status=%s stripped=%s elapsed_s=%s",
            component, action, result.kind, ",".join(c.component for c in result.cards[:8]),
            result.http_status, result.credential_fields_stripped, result.elapsed_s,
        )
        if result.kind == "money_result":
            logger.error(
                "a2a_rail: a money-result card came back on %s#%s; nothing may act on this answer",
                component, action,
            )
        if result.credential_fields_stripped:
            logger.warning(
                "a2a_rail: removed %s credential field(s) from %s#%s (the provider still sends them)",
                result.credential_fields_stripped, component, action,
            )
        return result


def from_env(**kwargs: Any) -> Optional[A2ARailClient]:
    """The configured client, or None while the dial is off. A set but invalid config raises."""
    if not is_enabled():
        return None
    kwargs.setdefault("context_secret", os.getenv(A2A_RAIL_CONTEXT_SECRET_ENV) or None)
    return A2ARailClient(
        os.getenv(A2A_RAIL_BASE_URL_ENV) or "",
        os.getenv(A2A_RAIL_API_KEY_ENV) or "",
        **kwargs,
    )


class ReceiptOnlyMethodList(A2AResult):
    """Sandbox list whose only removals were documented method receipts. All counts stay intact."""


class _UnexpectedTokenResult(A2AResult):
    """The sandbox refused a token result and cleared all cards."""


_REHEARSAL_KINDS = frozenset({
    "cards", "error_card", "money_result", "unexpected_text", "outcome_unknown", "timeout",
    "transport", "http_error", "protocol_error", "too_large", "auth_failed",
})
_REHEARSAL_COMPONENTS = frozenset({
    "error", "payment.method-add-required-card", "payment.method-add-await-card",
    "payment.method-list", "payment.mc-action-required", "payment.await",
    "payment.token-result", "checkout.confirm",
})


def rehearsal_response_summary(result: A2AResult) -> str:
    """Bounded output from stripped metadata only. Even syntactically valid names may contain IDs."""
    def label(value, allowed):
        return value if type(value) is str and value in allowed else "other"

    status = result.http_status
    http = status if type(status) is int and 100 <= status <= 599 else "none"
    state = "none" if result.task_state is None else label(result.task_state, _TASK_STATES)
    names = [label(card.component, _REHEARSAL_COMPONENTS) for card in result.cards[:4]]
    if len(result.cards) > 4:
        names.append("more")
    if isinstance(result, _UnexpectedTokenResult):
        names = ["payment.token-result(cleared)"]
    return (f"http_status={http} task_state={state} kind={label(result.kind, _REHEARSAL_KINDS)} "
            f"components={','.join(names) or 'none'} text={bool(result.text_parts)} "
            f"stripped={bool(result.credential_fields_stripped)} card_codes={bool(result.card_codes_scrubbed)}")


def _only_method_receipts_removed(result: A2AResult, body: Any) -> bool:
    """Check the same single card the parser consumed. Never return or traverse a receipt."""
    if not result.credential_fields_stripped or result.card_codes_scrubbed:
        return False
    task = body.get("result") if isinstance(body, dict) else None
    if not isinstance(task, dict):
        return False
    for part in _latest_agent_parts(task):
        card = part.get("data") if part.get("kind") == "data" else None
        if not isinstance(card, dict) or card.get("component") != "payment.method-list":
            continue
        data = card.get("data")
        rows = data.get("methods") if isinstance(data, dict) else None
        cleaned = result.cards[0].data.get("methods")
        if not isinstance(rows, list) or not isinstance(cleaned, list) or len(rows) != len(cleaned):
            return False
        # _strip_credentials counts each discarded subtree once, even when null.
        # Only this exact key directly on an ACTIVE row can account for a removal.
        receipts = 0
        for row, safe_row in zip(rows, cleaned):
            if not isinstance(row, dict) or not isinstance(safe_row, dict) or "upstream_card_info" in safe_row:
                return False
            if "upstream_card_info" in row:
                value = row["upstream_card_info"]
                if row.get("status") != "ACTIVE" or (value is not None and not isinstance(value, dict)):
                    return False
                receipts += 1
        return receipts == result.credential_fields_stripped
    return False


class SandboxMCClient(A2ARailClient):
    """One USD rehearsal, never used by from_env or the worker.

    Enforce the action boundary below *both* send_action and the automatic relay.
    After delayed approval, accept a token from the poll itself or one paid
    after status-only ACTIVE. Both paths use the same in-memory validation.
    The runner sees booleans, never the raw token or the checkout payload.
    """

    _PAYMENT = frozenset({
        ("payment.method-add", "submit"),
        ("payment.method-add-required-card", "bound"),
        ("payment.method-add-await-card", "poll"),
        ("payment.method-view", "submit"),
        ("payment.token-setup", "submit"),
        ("payment.method-list", "select-method"),
        MC_PAID, ("payment.await", "poll"),
    })
    _SETUP = ("checkout.setup", "submit")
    _CANCEL = ("checkout.confirm", "cancel")
    _POLL = ("payment.await", "poll")

    def __init__(self, base_url: str, api_key: str, *, with_setup: bool, transport=None, clock=time.monotonic):
        super().__init__(validate_sandbox_base_url(base_url), api_key, transport=transport, clock=clock)
        self._with_setup = with_setup
        self._counts = {}
        self._pending = self._active = False
        self._issued = self._deadline = None
        self._delayed_pending = False
        self._approval_context = self._checkout_context = None
        self._expected = None
        self._picker_context = None
        self._setup_matches = False
        self._validated = False
        self._check_origin()

    def fresh_context(self, member_id: str, prefix: str) -> str:
        # parse_response discards an echoed ID containing a card-shaped digit
        # run. Check the complete signed ID locally, before any request.
        for _ in range(8):
            context = self.context_for(member_id, prefix + "_" + uuid.uuid4().hex)
            if not _has_card_number(context):
                return context
        raise ActionNotAllowed("unable to allocate a safe test conversation")

    @property
    def validated(self) -> bool:
        return self._validated

    def acknowledge_continue(self, context_id: str, deadline: float) -> None:
        """Arm credential handling only after the operator prompt and a delayed PENDING poll."""
        now = self._clock()
        if (context_id != self._approval_context or not self._pending or not self._delayed_pending
                or self._deadline is not None or now >= self._issued + 570 or not now < deadline <= now + 300):
            raise ActionNotAllowed("unexpected approval acknowledgment")
        self._deadline = deadline

    @property
    def can_cancel(self) -> bool:
        return self._setup_matches and not self._counts.get(self._CANCEL)

    @property
    def checkout_counts(self) -> Tuple[int, int, int]:
        """Setup, cancel, confirm attempts. A definite response is also required for a PASS."""
        return (self._counts.get(self._SETUP, 0), self._counts.get(self._CANCEL, 0),
                self._counts.get(("checkout.confirm", "confirm"), 0))

    @property
    def testing_host(self):
        return urlparse(validate_sandbox_base_url(self._base)).hostname

    def _check_origin(self):
        from config import platform
        if (not platform.is_staging() or _platform_is_production() or not mc_enabled()
                or (os.getenv("A2A_RAIL_TOKEN_STEP_ENABLED") or "").strip().lower() not in _TRUTHY
                or not is_enabled() or (self._with_setup and not checkout_step_enabled())
                or validate_sandbox_base_url(self._base) != self._base):
            raise ActionNotAllowed("USD rehearsal requires the enabled staging test rail")

    def _done(self, result: A2AResult, component: str, action: str, started: float) -> A2AResult:
        # Preserve request metadata but skip the base logger's provider-supplied component names,
        # even when an embedding terminal has not disabled logging.
        result.may_write = (component, action) not in READ_ONLY_ACTIONS
        result.elapsed_s = round(self._clock() - started, 3)
        return result

    async def _send(self, *, component, action, context_id, inspect=None, **kwargs):
        self._check_origin()
        pair = component, action
        count = self._counts.get(pair, 0)
        continued = self._deadline is not None
        if count and pair not in (MC_PAID, self._POLL, ("payment.method-add-await-card", "poll")):
            raise ActionNotAllowed("repeated rehearsal action")
        if pair == self._SETUP:
            allowed = (self._with_setup and self.validated and context_id != self._approval_context
                       and self._clock() < self._deadline)
            if allowed:
                self._checkout_context = context_id
        elif pair == self._CANCEL:
            allowed = self.can_cancel and context_id == self._checkout_context
        elif pair == MC_PAID:
            allowed = (context_id == self._approval_context and self._expected is not None
                       and ((count == 0 and inspect is None and 30 <= self._clock() - self._issued < 60) or
                            (count == 1 and self._active and continued and self._clock() < self._deadline
                             and (inspect is not None) == self._with_setup)))
        elif pair == self._POLL:
            allowed = (self._pending and not self._active and context_id == self._approval_context
                       and (not continued or self._clock() < self._deadline)
                       and (inspect is not None) == (continued and self._with_setup))
        else:
            allowed = pair in self._PAYMENT and not self._counts.get(MC_PAID)
        payload = kwargs.get("payload") or {}
        if pair == ("payment.method-add", "submit"):
            allowed = allowed and payload == {"brand": "mastercard_agentpay"}
        elif pair in (("payment.token-setup", "submit"), ("payment.method-list", "select-method")):
            # Selection may mint a token. Only a returned picker opens this path,
            # never a page, a missing response or another conversation.
            allowed = allowed and self._expected is None
            if component == "payment.method-list":
                allowed = allowed and self._picker_context == context_id
            # Reproduce the worker's USD-only wire shape. No overrides or additional fields.
            if component == "payment.token-setup":
                fields = {"amount_cents", "external_transaction_id", "payment_method_id", "dynamic_data_type", "currency"}
                allowed = (allowed and type(payload.get("amount_cents")) is int and payload["amount_cents"] > 0
                           and payload.get("currency") == "USD")
            else:
                fields = {"id", "payment_brand", "dynamic_data_type"}
                allowed = allowed and payload.get("payment_brand") == "mastercard"
            allowed = allowed and set(payload) == fields and payload.get("dynamic_data_type") == "DTVC"
        elif pair in (MC_PAID, self._POLL, self._CANCEL):
            allowed = allowed and not payload
        if not allowed:
            raise ActionNotAllowed("action outside USD rehearsal")
        self._counts[pair] = count + 1  # consume before I/O, even on an ambiguous write
        if pair == self._POLL:
            # Only another clean PENDING can rearm polling. A token, even an
            # invalid one, must never open a second poll or a fallback paid.
            self._pending = False
        unexpected_token = False

        def check(result, body):
            nonlocal unexpected_token
            clean = (result.ok and result.context_id == context_id and len(result.cards) == 1
                     and result.task_state in ("completed", "input-required") and not result.card_codes_scrubbed)
            has_token = result.card("payment.token-result") is not None
            if (pair == MC_PAID and count == 1) or (pair == self._POLL and continued and has_token):
                approved = _approved_token(body, self._expected) if clean and self._clock() < self._deadline else None
                token = approved.get("networkToken") if approved else None
                if isinstance(token, Mapping):
                    _scrub_values(result, token)
                    brands = [data[key] for data, key in ((approved, "paymentBrand"), (token, "brand"))
                              if key in data]
                    self._validated = bool(
                        result.context_id == context_id
                        and result.cards[0].component == "payment.token-result"
                        and result.cards[0].data.get("paymentTokenId") == self._expected
                        and brands and all(isinstance(b, str) and b.lower() == "mastercard" for b in brands)
                        and token.get("cryptogram") == ""
                        and checkout_card_from_network_token(token, brand="mastercard",
                                                             name="Test Buyer", expected="DTVC")
                    )
                if not self.validated:
                    unexpected_token = has_token
                    result.kind = "protocol_error"
                    result.cards.clear()
                    return  # do not supply the raw answer to the checkout relay
            elif has_token:
                unexpected_token = True
                result.kind = "protocol_error"  # never pass an early token to a caller
                result.cards.clear()
                return
            if inspect is not None:
                inspect(result, body)
            if pair == self._SETUP and clean:
                confirm = result.card("checkout.confirm")
                self._setup_matches = bool(
                    confirm and "cancel" in confirm.action_ids() and not result.credential_fields_stripped
                    and confirm.data.get("cardLast4") == kwargs["payload"]["card"]["number"][-4:])
                if not self._setup_matches:
                    result.kind = "protocol_error"

        result, body = await super()._send(component=component, action=action, context_id=context_id,
                                           inspect=check, **kwargs)
        if unexpected_token:
            return _UnexpectedTokenResult(**vars(result)), None
        if (result.ok and result.task_state in ("completed", "input-required")
                and result.context_id == context_id and len(result.cards) == 1 and not result.card_codes_scrubbed):
            card = result.cards[0]
            if result.credential_fields_stripped:
                if (pair not in (("payment.method-view", "submit"), ("payment.token-setup", "submit"))
                        or card.component != "payment.method-list" or not _only_method_receipts_removed(result, body)):
                    return result, None
                result = ReceiptOnlyMethodList(**vars(result))
            if pair in (("payment.token-setup", "submit"), ("payment.method-list", "select-method")):
                if pair == ("payment.token-setup", "submit") and card.component == "payment.method-list":
                    self._picker_context = context_id
                if card.component == MC_PAID[0]:
                    self._expected = card.data.get("paymentTokenId")
                    self._approval_context = context_id
                    self._issued = self._clock()
            if card.component == "payment.await" and (pair == self._POLL or (pair == MC_PAID and count == 0)):
                self._pending = card.data == {"status": "PENDING"}
                if pair == self._POLL:
                    self._delayed_pending = self._pending and self._clock() >= self._issued + 60
                    self._active = continued and card.data == {"status": "ACTIVE"}
        return result, None  # the rehearsal never returns raw bodies
