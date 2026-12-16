"""Hosted client for the Token API that issues reusable Visa grants (VIC). DARK: nothing imports it yet.

The sandbox transport (evonet_vic_sandbox.py) is laptop-only by design. This is the transport a deployed service
uses once the broker (the journal and receipts the adapter requires) exists. It only moves a closed set of
requests and turns each answer into an `Observation`: it decides nothing about a purchase, and no credential,
raw body or provider message ever leaves it.

Measured on the provider's testing host on 2026-12-16 (reports/vic_reusable_launch_plan_2026_12_15.md, "Sandbox
write test"), and each one is a rule here:

1. The edge answers 403 text/html to a request with NO User-Agent. Every request names the client.
2. A draw went through on the provider but its answer took over 20 s (the child token was found afterwards by
   listing). A write therefore waits WRITE_READ_TIMEOUT_S, and a write that gets no definite answer raises
   `OutcomeUnknown`: it is NEVER resent (a resend with a new idempotency key would be a second draw). The caller
   recovers by READING: `find_by_reference` lists the member's tokens and matches OUR external_transaction_id.
3. A refused write is a 4xx with code 1403 and error_code INVALID_PAYMENT_METHOD for both "more than the remaining
   authorized amount" and "the authorization token is not active"; only the message differs. A write to a token
   that has ended is 409 code 1502 "in a terminal state". `Refused.reason` classifies by the measured message text
   and falls back to "refused" for anything else: the classification is for operators, never a reason to retry.
   An over-limit refusal is NOT a clean no-op: the provider also leaves a new PENDING reusable token under the
   draw's reference (a re-authorization awaiting the cardholder, no credential), which ends unused when its
   challenge expires (900 s) and then refuses a revoke as terminal. Recovery must expect it.
4. Any read of an ACTIVE token returns the full credential (token number, expiry, security code). The parser keeps
   only id, status and challenge link; the raw body is dropped and no exception carries it.
5. The API key is the developer key (the same value as the A2A rail's), sent only as X-Api-Key to an allowlisted
   origin: the production host in production, the testing host everywhere else. No proxies, no redirects, no
   retries, bounded bodies.

Switches (all unset today): AGENPAS_VIC_TOKEN_ENABLED=1, AGENPAS_VIC_TOKEN_BASE_URL, AGENPAS_VIC_TOKEN_API_KEY.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
from dataclasses import dataclass

import httpx

from services.payment_orchestration import a2a_rail, evonet_vic_wire as wire
from services.payment_orchestration.vic_provider import Request
from utils.runtime_safety import is_production_runtime

ENABLED_ENV = "AGENPAS_VIC_TOKEN_ENABLED"
BASE_URL_ENV = "AGENPAS_VIC_TOKEN_BASE_URL"
API_KEY_ENV = "AGENPAS_VIC_TOKEN_API_KEY"
USER_AGENT = "pivota-backend"
CONNECT_TIMEOUT_S = 5.0
READ_TIMEOUT_S = 15.0
WRITE_READ_TIMEOUT_S = 60.0
MAX_BODY = 65_536
MAX_LIST_BODY = 262_144
LIST_PAGE_SIZE = 50
_LIST_PATH = "/api/token/v1/payment-tokens"
_REFUSAL_REASONS = (
    ("more than the remaining authorized amount", "over_limit"),
    ("authorization token is not active", "not_active"),
    ("in a terminal state", "terminal"),
)


class TokenClientConfigError(Exception):
    """Configuration only. Never carries a key, URL path or body."""


class OutcomeUnknown(Exception):
    """A write was (or may have been) sent and no definite answer came back. Read; never resend."""


class Refused(Exception):
    """A definite 4xx: the provider did not do it. `reason` is a fixed word, never provider text."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class Inconclusive(Exception):
    """A read whose answer could not be trusted. Nothing is concluded from it."""


@dataclass(frozen=True, slots=True, repr=False)
class TokenRef:
    """One listed token, reduced to what recovery needs. No credential, no amounts beyond the preauth."""

    token_id: str
    status: str
    usage: str | None
    preauth_total_cents: int | None


def _origin(raw: str) -> str:
    try:
        origin = a2a_rail.validate_base_url(raw)
    except a2a_rail.A2ARailConfigError:
        raise TokenClientConfigError(f"{BASE_URL_ENV} is not an allowed token host") from None
    sandbox = a2a_rail._host_digest(httpx.URL(origin).host) == a2a_rail.SANDBOX_HOST_SHA256
    if is_production_runtime() == sandbox:
        # Production talks to the production host only; every other runtime to the testing host only.
        raise TokenClientConfigError(f"{BASE_URL_ENV} does not match this runtime")
    return origin


def from_env(*, transport: httpx.AsyncBaseTransport | None = None) -> "TokenClient | None":
    """None unless switched on. A bad setting with the switch on is an error, never a silent fallback."""
    if os.getenv(ENABLED_ENV, "").strip() != "1":
        return None
    key = os.getenv(API_KEY_ENV, "")
    if not re.fullmatch(r"[!-~]{16,512}", key):
        raise TokenClientConfigError(f"{API_KEY_ENV} is missing or malformed")
    return TokenClient(_origin(os.getenv(BASE_URL_ENV, "")), key, transport=transport)


class TokenClient:
    def __init__(self, origin: str, key: str, *, transport: httpx.AsyncBaseTransport | None = None):
        self._origin = origin
        self._key = key
        self._transport = transport

    def __repr__(self) -> str:
        return "TokenClient(<configured>)"

    @property
    def host(self) -> str:
        """The allowlisted host (no key, no path). The passkey page is served from it (measured)."""
        return httpx.URL(self._origin).host

    async def _exchange(self, method: str, path: str, *, headers: dict, body: dict | None, write: bool,
                        cap: int) -> tuple[int, bytes, str]:
        read_timeout = WRITE_READ_TIMEOUT_S if write else READ_TIMEOUT_S
        request = httpx.Request(
            method, self._origin + path, json=body,
            headers={**headers, "X-Api-Key": self._key, "User-Agent": USER_AGENT, "Accept": "application/json",
                     "Accept-Encoding": "identity"},
            extensions={"timeout": dict(connect=CONNECT_TIMEOUT_S, read=read_timeout, write=CONNECT_TIMEOUT_S,
                                        pool=CONNECT_TIMEOUT_S)},
        )
        transport = self._transport or httpx.AsyncHTTPTransport(verify=True, trust_env=False, retries=0)
        try:
            async with asyncio.timeout(read_timeout + 2 * CONNECT_TIMEOUT_S):
                response = await transport.handle_async_request(request)
                try:
                    if response.headers.get("content-encoding", "identity") != "identity":
                        raise ValueError
                    buf = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(buf) + len(chunk) > cap:
                            raise ValueError
                        buf.extend(chunk)
                    ctype = response.headers.get("content-type", "").split(";")[0].strip().lower()
                    return response.status_code, bytes(buf), ctype
                finally:
                    await response.aclose()
        except Exception:
            # Timeout, transport error, oversized or encoded body: no definite answer. Nothing from the
            # exception is kept (it can hold the request or the body).
            pass
        finally:
            if self._transport is None:
                await transport.aclose()
        raise (OutcomeUnknown() if write else Inconclusive())

    async def send(self, req: Request, *, now: int, member_id: str, method_id: str, provider_id: str | None,
                   root_id: str | None) -> wire.Observation:
        """One create, draw or revoke. Returns the parsed observation, or raises Refused / OutcomeUnknown."""
        message = wire.build(req, now=now, member_id=member_id, method_id=method_id, provider_id=provider_id,
                             root_id=root_id)
        if message.method != "POST":
            raise OutcomeUnknown()  # unreachable by construction: build() only reads with a lookup id
        status, raw, ctype = await self._exchange("POST", message.path, headers=message.headers, body=message.body,
                                                  write=True, cap=MAX_BODY)
        if 400 <= status < 500 and status not in (408, 429) and ctype == "application/json":
            raise Refused(_refusal_reason(raw))
        if not 200 <= status < 300 or ctype != "application/json":
            raise OutcomeUnknown()  # 5xx, 408, 429, a redirect or an HTML edge page: it may have been done
        try:
            return wire.parse(status, raw, request=req, member_id=member_id, method_id=method_id,
                              provider_id=provider_id, root_id=root_id)
        except ValueError:
            raise OutcomeUnknown() from None

    async def read(self, req: Request, *, now: int, lookup_id: str, member_id: str, method_id: str,
                   provider_id: str | None, root_id: str | None) -> wire.Observation:
        """GET one token by its provider id, checked against the operation that made it."""
        message = wire.build(req, now=now, member_id=member_id, method_id=method_id, provider_id=provider_id,
                             root_id=root_id, lookup_id=lookup_id)
        status, raw, ctype = await self._exchange("GET", message.path, headers={}, body=None, write=False,
                                                  cap=MAX_BODY)
        if status != 200 or ctype != "application/json":
            raise Inconclusive()
        try:
            return wire.parse(status, raw, request=req, member_id=member_id, method_id=method_id,
                              provider_id=provider_id, root_id=root_id, lookup_id=lookup_id)
        except ValueError:
            raise Inconclusive() from None

    async def find_by_reference(self, *, member_id: str, reference: str) -> list[TokenRef]:
        """The member's tokens whose external_transaction_id is exactly `reference` (newest page only).

        An empty answer is NOT proof that nothing was issued (the list is one page): the caller keeps the
        reservation and reads again later.
        """
        if not (wire._identifier(member_id) and wire._identifier(reference)):
            raise Inconclusive()
        path = f"{_LIST_PATH}?member_id={member_id}&page_size={LIST_PAGE_SIZE}"
        status, raw, ctype = await self._exchange("GET", path, headers={}, body=None, write=False,
                                                  cap=MAX_LIST_BODY)
        if status != 200 or ctype != "application/json":
            raise Inconclusive()
        try:
            envelope = json.loads(raw.decode("utf-8"), object_pairs_hook=wire._unique,
                                  parse_constant=wire._reject_number, parse_float=wire._reject_number)
        except (ValueError, RecursionError):
            raise Inconclusive() from None
        items = envelope.get("data") if type(envelope) is dict and envelope.get("code") == "0000" else None
        if type(items) is not list:
            raise Inconclusive()
        found = []
        for item in items:
            if type(item) is not dict:
                raise Inconclusive()
            if item.get("external_transaction_id") != reference:
                continue
            if (item.get("member_id", member_id) != member_id or not wire._token(item.get("id"))
                    or item.get("status") not in ("PENDING", "ACTIVE", "REVOKED")):
                raise Inconclusive()
            if item["status"] != "ACTIVE" and "network_token" in item and not wire._emptied(item["network_token"]):
                raise Inconclusive()
            preauth = item.get("preauth_total_cents")
            found.append(TokenRef(item["id"], item["status"],
                                  item.get("usage") if item.get("usage") in ("single", "reusable") else None,
                                  preauth if type(preauth) is int and preauth >= 0 else None))
        return found


def _refusal_reason(raw: bytes) -> str:
    try:
        message = json.loads(raw.decode("utf-8")).get("message")
    except Exception:
        return "refused"
    text = message.lower() if type(message) is str else ""
    for needle, reason in _REFUSAL_REASONS:
        if needle in text:
            return reason
    return "refused"
