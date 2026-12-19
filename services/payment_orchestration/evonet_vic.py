"""Shopping Agent adapter for the Agenzo token API: offline (mock), laptop sandbox, or hosted.

The token API and the A2A worker are separate. There is no checkout or charge
here. We require independent vault evidence even for an HTTP 200 with ACTIVE.
The hosted transport (evonet_vic_token_client.TokenClient) needs the broker
(vic_broker.Broker) and its own switches; it is constructed only by vic_hosted.
"""
from __future__ import annotations

import os
import time
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urlsplit

import httpx

from services.payment_orchestration import evonet_vic_review, evonet_vic_token_client as tokens, evonet_vic_wire as wire
from services.payment_orchestration import saved_card_evidence, vic_review_binding
from services.payment_orchestration.evonet_vic_sandbox import REMEDIATION, SandboxTransport
from services.payment_orchestration.vic_provider import Request, Response, checked_response, validate_request

_TEST_HOST = "agent-testing.agenzo.com"  # Testing profile in the pinned CLI. No socket transport.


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


class SandboxAuthority(Authority, Protocol):
    """Persist the token mapping for reads. This must not create proof.

    The journal must atomically pin each operation to its original token.
    The independent receipt verifier cannot promote an observation to an
    approval without separate evidence of passkey, scope and eligibility.
    """

    async def journal(self, operation_id: str, observation: wire.Observation) -> bool: ...


def _has_broker(authority: Authority) -> bool:
    return all(callable(getattr(authority, name, None)) for name in ("claim", "receipt", "journal", "lookup"))


def _now() -> int:
    return int(time.time())


#: Writes (create, draw, revoke) on the hosted transport need this on top of AGENPAS_VIC_TOKEN_ENABLED, so reads
#: and recovery can be switched on first.
HOSTED_WRITES = "AGENPAS_VIC_TOKEN_WRITES_ENABLED"


def _enabled(action: str, *, hosted: bool = False) -> bool:
    issuing = os.getenv(vic_review_binding.ENABLED) == "1" and os.getenv(saved_card_evidence.ENABLED) == "1"
    remediation = action in ("read", "revoke") and os.getenv(REMEDIATION) == "1"
    if hosted:
        # The client's own configuration pins the host to the runtime (production host only in production).
        return (os.getenv(tokens.ENABLED_ENV) == "1" and (issuing or remediation)
                and (action == "read" or os.getenv(HOSTED_WRITES) == "1"))
    return os.getenv("PIVOTA_ENV") == "test" and (issuing or remediation)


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
    # A read of a PENDING token carries no link while the create's answer does (measured 12-16): the token and
    # its status must agree, the link is the journal's.
    if (receipt.route != route or receipt.observation.token_id != observed.token_id
            or receipt.observation.status != observed.status):
        raise ValueError
    answer = checked_response(req, receipt.decision, now=_now())
    expected = {"PENDING": "challenge", "ACTIVE": "issued", "REVOKED": "revoked"}[observed.status]
    if answer.status != expected or receipt.grant_revoked != (expected == "revoked"):
        raise ValueError
    return answer


class EvonetVIC:
    """Per-session adapter. Use only via Lifecycle, with a test authority."""

    def __init__(self, *, cookie: str | None, authority: Authority,
                 transport: httpx.MockTransport | SandboxTransport | tokens.TokenClient):
        if cookie is None and (type(transport) is not tokens.TokenClient
                               or getattr(authority, "read_only", None) is not True):
            # No buyer: only the hosted recovery reader (vic_hosted.service_provider) may exist without one.
            raise ValueError("VIC buyer session required")
        if type(transport) in (SandboxTransport, tokens.TokenClient):
            if not _has_broker(authority):
                raise ValueError("VIC journal required")
        elif type(transport) is not httpx.MockTransport or authority is None:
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
        transport = self._transport
        sandbox = type(transport) is SandboxTransport
        hosted = type(transport) is tokens.TokenClient
        journaled = sandbox or hosted
        if (not _enabled(action, hosted=hosted) or (not read and action != req.operation)
                or (not read and self._cookie is None)
                or (not journaled and type(transport) is not httpx.MockTransport)
                or (sandbox and not transport.permitted(action))
                or (journaled and not _has_broker(self._authority))):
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
            deadline = None
            if not read and action != "revoke":
                # Revalidate *after* any slow route or entitlement lookup.
                deadline = await evonet_vic_review.check_dispatch(
                    req, cookie=self._cookie, review_id=route.review_id,
                    member_id=route.member_id, method_id=route.method_id)
                if _now() >= min(deadline, req.expires_at):
                    return unknown
            if not _enabled(action, hosted=hosted) or self._transport is not transport:
                return unknown
            if journaled and not _has_broker(self._authority):
                return unknown
            if sandbox:
                observed = await transport._observe(req, action=action, lookup_id=lookup_id, deadline=deadline, **ids)
            elif hosted:
                if deadline is not None and _now() >= deadline:
                    return unknown
                try:
                    if read:
                        observed = await transport.read(req, now=_now(), lookup_id=lookup_id, **ids)
                    else:
                        observed = await transport.send(req, now=_now(), **ids)
                except tokens.Refused as refused:
                    # Definite: nothing was issued. Over limit (the provider's leftover PENDING re-authorization
                    # has no credential and is never shown to anyone) or the grant is no longer active. Anything
                    # else stays unknown and is read again.
                    if action in ("create", "draw") and refused.reason in ("over_limit", "not_active"):
                        return checked_response(req, Response(req, "declined"), now=_now())
                    return unknown
            else:
                status, raw = await self._exchange(message)
                observed = wire.parse(status, raw, request=req, lookup_id=lookup_id, **ids)
            # The pinned Visa create contract starts at the hosted challenge.
            # A lost response can still be accounted for by a verified read.
            if ((action == "create" and observed.status != "PENDING")
                    or (req.operation == "draw" and observed.status != "ACTIVE")
                    or (read and observed.token_id != lookup_id)
                    or (req.operation == "revoke" and observed.token_id != route.root_id)
                    or (req.operation == "draw" and observed.token_id == route.root_id)
                    or (not journaled and observed.payment_url is not None
                        and urlsplit(observed.payment_url).netloc != _TEST_HOST)
                    # Measured: the passkey page is served by the token API's own host.
                    or (hosted and observed.payment_url is not None
                        and urlsplit(observed.payment_url).netloc != transport.host)):
                return unknown
            if observed.status == "PENDING" and observed.payment_url is None:
                # Read-only status. Keep the original challenge and hold intact.
                # An earlier receipt cannot turn this poll into a new challenge.
                return Response(req, "pending") if read and req.operation == "create" else unknown
            if journaled and await self._authority.journal(req.operation_id, observed) is not True:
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
