"""Shopping Agent adapter for the Agenzo token API, restricted to offline tests.

The token API and the A2A worker are separate. There is no live transport,
secret lookup, registration, checkout, charge, runtime factory or fallback.
We require independent vault evidence even for an HTTP 200 with ACTIVE.
"""
from __future__ import annotations

import os
import time
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urlsplit

import httpx

from services.payment_orchestration import evonet_vic_review, evonet_vic_wire as wire
from services.payment_orchestration import saved_card_evidence, vic_review_binding
from services.payment_orchestration.vic_provider import Request, Response, checked_response, validate_request

_TEST_HOST = "agent-dev.agenzo.com"  # Testing profile in the pinned CLI. No socket transport.


@dataclass(frozen=True, slots=True, repr=False)
class Route:
    """Verified by the broker before use. IDs never come from an agent or a URL."""

    request: Request
    member_id: str
    method_id: str
    provider_id: str
    review_id: str | None
    root_id: str | None


@dataclass(frozen=True, slots=True, repr=False)
class Receipt:
    """Internal proof checked by a separate trust service, never an Evonet DTO.

    A grant-wide revocation must be independently established, including
    what happens to issued children. A token-level response is insufficient.
    """

    route: Route
    observation: wire.Observation
    decision: Response
    grant_revoked: bool = False


class Authority(Protocol):
    """The provider-side broker owns the private journal. No production issuer yet.

    Claim the operation once, atomically, only for an entitled agent, merchant
    mapping, member and selected card. On draw/revoke, resolve the existing
    authorization alias under the entire scope. Never re-claim an uncertain
    attempt. The broker journals the observed token before acknowledging it.
    A lost ID must be reconciled independently. A read must never mint a token.

    Receipts come from independent verification of the original request,
    proof of the passkey when required, the grant and its remaining capacity,
    exact order, expiry, child-parent relation and vault mappings. The raw
    HTTP response cannot establish those facts. Only opaque aliases leave.
    """

    async def claim(self, request: Request) -> Route: ...
    async def lookup(self, operation_id: str) -> tuple[Route, str] | None: ...
    async def receipt(self, operation_id: str) -> Receipt | None: ...


def _now() -> int:
    return int(time.time())


def _enabled() -> bool:
    return (os.getenv("PIVOTA_ENV") == "test" and os.getenv(vic_review_binding.ENABLED) == "1"
            and os.getenv(saved_card_evidence.ENABLED) == "1")


def _check_route(request: Request, route: Route) -> None:
    if type(route) is not Route:
        raise ValueError
    validate_request(route.request, now=_now(), reconciliation=True)
    if request != route.request or (request.operation == "revoke") != (route.review_id is None):
        raise ValueError


def _decision(route: Route, observed: wire.Observation, receipt: Receipt | None) -> Response:
    """A response and its separately sourced evidence must tell the same story."""
    req = route.request
    if (type(receipt) is not Receipt or type(receipt.observation) is not wire.Observation
            or type(receipt.grant_revoked) is not bool):
        raise ValueError
    _check_route(req, receipt.route)
    if receipt.route != route or receipt.observation != observed:
        raise ValueError
    answer = checked_response(req, receipt.decision, now=_now())
    expected = {"PENDING": "challenge", "ACTIVE": "issued", "REVOKED": "revoked"}[observed.status]
    if answer.status != expected or receipt.grant_revoked != (expected == "revoked"):
        raise ValueError
    return answer


class EvonetVIC:
    """Per-session adapter. Use only via Lifecycle, with an isolated provider simulator."""

    def __init__(self, *, cookie: str, authority: Authority, transport: httpx.MockTransport):
        if type(transport) is not httpx.MockTransport or authority is None:
            raise ValueError("offline VIC transport required")
        self._transport = transport
        self._authority = authority
        self._cookie = cookie

    async def create_reusable(self, request: Request) -> Response:
        return await self._run(request, "create")

    async def draw(self, request: Request) -> Response:
        return await self._run(request, "draw")

    async def revoke(self, request: Request) -> Response:
        return await self._run(request, "revoke")

    async def reconcile(self, request: Request) -> Response:
        return await self._run(request, "read")

    async def _run(self, req: Request, action: str) -> Response:
        read = action == "read"
        validate_request(req, now=_now(), reconciliation=read)
        unknown = Response(req, "unknown")
        if not _enabled() or (not read and action != req.operation):
            return unknown
        try:
            lookup_id = None
            if read:
                previous = await self._authority.lookup(req.operation_id)
                if previous is None:
                    return unknown
                route, lookup_id = previous
                # None would silently turn a GET back into a POST in build().
                if type(lookup_id) is not str or not lookup_id:
                    return unknown
            else:
                route = await self._authority.claim(req)
            _check_route(req, route)
            ids = dict(member_id=route.member_id, method_id=route.method_id,
                       provider_id=route.provider_id, root_id=route.root_id)
            message = wire.build(req, now=_now(), lookup_id=lookup_id, **ids)
            if message.method != ("GET" if read else "POST"):
                return unknown
            if not read and action != "revoke":
                # Revalidate *after* any slow route or entitlement lookup.
                deadline = await evonet_vic_review.check_dispatch(
                    req, cookie=self._cookie, review_id=route.review_id,
                    member_id=route.member_id, method_id=route.method_id)
                if _now() >= min(deadline, req.expires_at):
                    return unknown
            if not _enabled() or type(self._transport) is not httpx.MockTransport:
                return unknown
            status, raw = await self._exchange(message)
            observed = wire.parse(status, raw, request=req, **ids)
            # The pinned Visa create contract starts at the hosted challenge.
            # A lost response can still be accounted for by a verified read.
            if ((action == "create" and observed.status != "PENDING")
                    or (req.operation == "draw" and observed.status != "ACTIVE")
                    or (read and observed.token_id != lookup_id)
                    or (req.operation == "revoke" and observed.token_id != route.root_id)
                    or (req.operation == "draw" and observed.token_id == route.root_id)
                    or (observed.payment_url is not None and urlsplit(observed.payment_url).netloc != _TEST_HOST)):
                return unknown
            # The verifier receives only the operation ID. Never ask it to
            # echo this response, the request or a locally inferred status.
            return _decision(route, observed, await self._authority.receipt(req.operation_id))
        except Exception:
            # No raw HTTP exception or data in logs. Never release a reservation
            # on ambiguous errors, missing evidence or a failed vault lookup.
            return unknown

    async def _exchange(self, message: wire.Wire) -> tuple[int, bytes]:
        # Invoke the mock transport directly. No redirect, cookie jar,
        # environment proxy, retry or HTTP client log of token-bearing paths.
        request = httpx.Request(
            message.method, f"https://{_TEST_HOST}{message.path}",
            headers={**message.headers, "X-Api-Key": "offline-fixture-only", "Accept-Encoding": "identity"},
            json=message.body,
        )
        response = await self._transport.handle_async_request(request)
        try:
            if response.headers.get("content-encoding", "identity") != "identity":
                raise ValueError
            buf = bytearray()
            async for chunk in response.aiter_bytes():
                if len(buf) + len(chunk) > 65_536:
                    raise ValueError
                buf.extend(chunk)
            return response.status_code, bytes(buf)
        finally:
            await response.aclose()
