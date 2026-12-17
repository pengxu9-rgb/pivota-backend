"""The VIC broker: the `Authority` the EvonetVIC adapter requires (evonet_vic.py). DARK: nothing constructs it yet.

Per buyer session, like the adapter. It never trusts the answer the adapter got:

- `claim` pins which provider objects an operation may touch, from OUR records only: a create's member and card
  come from the buyer's own A2A purchase (the card whose fingerprint is the request's card_ref); a draw's or
  revoke's come from the grant's verified create. Called after the ledger's claim_write; once per operation.
- `journal` pins the provider token an answer named, once. A different token later marks the row unresolved.
- `lookup` gives the pinned token for a read; for a lost answer it finds the token by OUR reference
  (external_transaction_id) in the member's token list. Exactly one candidate or nothing.
- `receipt` comes only from a fresh read of the pinned token, checked against the original request. A create
  counts as passkey-approved only when our own reads saw it PENDING first and ACTIVE afterwards.

Only `vault_` aliases leave; provider ids, the passkey link and any credential stay here (journal, migration 324).
"""
from __future__ import annotations

import hmac
import os
import re
import time

from db import vic_authorizations as ledger, vic_provider_journal as store
from services.payment_orchestration import evonet_vic_token_client as tokens, evonet_vic_wire as wire
from services.payment_orchestration.evonet_vic import Receipt, Route
from services.payment_orchestration.vic_provider import Request, Response, validate_request

_MEMBER = re.compile(r"pvm_[0-9a-f]{24}")
PROVIDER_ENV = "AGENPAS_VIC_TOKEN_PROVIDER_ID"
ALLOW_DEFAULT_STORE_ENV = "AGENPAS_VIC_TOKEN_ALLOW_DEFAULT_STORE"


def _store_route() -> str:
    """The store a new grant is created in: an explicit provider id, or the account's default store only when
    both the id and a separate switch say so (the rule be#3139 set for the laptop sandbox). Never empty."""
    value = os.getenv(PROVIDER_ENV, "")
    if value == wire.SANDBOX_DEFAULT_STORE:
        _require(os.getenv(ALLOW_DEFAULT_STORE_ENV) == "1")
        return value
    _require(wire._identifier(value))
    return value
_EXPECTED = {"create": ("PENDING", "ACTIVE"), "draw": ("ACTIVE",), "revoke": ("REVOKED",)}


class BrokerRefused(Exception):
    """No route, no receipt. Never carries an identifier."""


def _now() -> int:
    return int(time.time())


def _require(ok: bool) -> None:
    if not ok:
        raise BrokerRefused


async def _buyer(cookie: str):
    from services.payment_orchestration import saved_card_evidence as ev

    return await ev._buyer(cookie)


async def _card_for(req: Request, rail_purchase_id: str, buyer) -> tuple[str, str]:
    """The (member, card) on the buyer's own purchase whose fingerprint is the request's card_ref."""
    from services.payment_orchestration import saved_card_evidence as ev, vic_review_binding as reviews

    current = await ev.rail.get_purchase_for_owner(rail_purchase_id, buyer.agent_id, buyer.owner_hash)
    _require(bool(current) and type(current.get("member_id")) is str and bool(_MEMBER.fullmatch(current["member_id"])))
    options = ev.rail.decode_card_options(current.get("card_options")) or []
    key = reviews._card_key(ev, buyer)
    matches = [
        option for option in options
        if (option.get("network") or "").lower() == "visa" and type(option.get("id")) is str
        and hmac.compare_digest(reviews._fingerprint(key, agent=buyer.agent_id, owner=buyer.owner_hash,
                                                     member=current["member_id"], method=option["id"]), req.card_ref)
    ]
    _require(len(matches) == 1)
    return current["member_id"], matches[0]["id"]


class Broker:
    def __init__(self, *, cookie: str, client: tokens.TokenClient):
        _require(type(cookie) is str and bool(cookie) and isinstance(client, tokens.TokenClient))
        self._cookie = cookie
        self._client = client
        self.read_only = False

    @classmethod
    def service(cls, client: tokens.TokenClient) -> "Broker":
        """READ-ONLY, for recovery with no buyer present (jobs/vic_recovery). Every lookup stays scoped to the
        ledger row's own agent and owner; `claim` is refused, so no write can be routed through it."""
        _require(isinstance(client, tokens.TokenClient))
        broker = cls.__new__(cls)
        broker._cookie = None
        broker._client = client
        broker.read_only = True
        return broker

    def __repr__(self) -> str:
        return "Broker(<service>)" if self.read_only else "Broker(<session>)"

    async def _owned(self, operation_id: str) -> tuple[dict, Request]:
        """The ledger operation and its exact request, only for the signed-in buyer who owns it."""
        op = await store.operation(operation_id)
        _require(op is not None)
        if not self.read_only:
            buyer = await _buyer(self._cookie)
            _require(_now() < buyer.valid_until and buyer.agent_id == op["agent_id"]
                     and buyer.owner_hash == op["owner_hash"])
        entry = await ledger.operation(ledger.Scope(op["agent_id"], op["owner_hash"], op["authorization_id"]),
                                       operation_id)
        validate_request(entry.request, now=_now(), reconciliation=True)
        return op, entry.request

    @staticmethod
    def _route(req: Request, op: dict, row: dict) -> Route:
        _require(row["authorization_id"] == req.authorization_id and row["kind"] == req.operation)
        return Route(request=req, member_id=row["member_id"], method_id=row["method_id"],
                     provider_id=row["provider_id"], review_id=None if req.operation == "revoke" else op["review_id"],
                     root_id=row["root_token_id"])

    async def claim(self, request: Request) -> Route:
        _require(not self.read_only)  # a claim precedes a write, and a write needs the buyer
        op, req = await self._owned(request.operation_id)
        _require(req == request and op["status"] == "unknown" and op["kind"] == req.operation)
        if req.operation == "create":
            buyer = await _buyer(self._cookie)
            member, method = await _card_for(req, op["rail_purchase_id"], buyer)
            provider, root, reference = _store_route(), None, req.purchase_id
        else:
            grant = await store.grant(req.authorization_id)
            _require(grant is not None and grant["grant_alias"] == req.authorization_ref
                     and grant["observed"] == "ACTIVE")
            member, method, provider, root = (grant["member_id"], grant["method_id"], grant["provider_id"],
                                              grant["token_id"])
            reference = req.purchase_id if req.operation == "draw" else None
        _require(await store.claim(operation_id=req.operation_id, authorization_id=req.authorization_id,
                                     kind=req.operation, member_id=member, method_id=method, provider_id=provider,
                                     root_token_id=root, reference=reference))
        return self._route(req, op, await store.row(req.operation_id))

    async def journal(self, operation_id: str, observation: wire.Observation) -> bool:
        try:
            _op, req = await self._owned(operation_id)
            row = await store.row(operation_id)
            _require(row is not None and type(observation) is wire.Observation
                     and observation.status in ("PENDING", "ACTIVE", "REVOKED"))
            if req.operation == "draw":
                _require(observation.token_id != row["root_token_id"])
            if req.operation == "revoke":
                _require(observation.token_id == row["root_token_id"])
            if not await store.set_token(operation_id, observation.token_id, observation.status):
                await store.unresolved(operation_id)
                return False
            if req.operation == "create" and observation.status == "PENDING" and observation.payment_url:
                _require(await store.set_challenge(operation_id, observation.token_id,
                                                     observation.payment_url) is not None)
            return True
        except Exception:
            return False

    async def lookup(self, operation_id: str) -> tuple[Route, str] | None:
        try:
            op, req = await self._owned(operation_id)
            row = await store.row(operation_id)
            _require(row is not None and row["state"] != "unresolved")
            route = self._route(req, op, row)
            if row["token_id"] is not None:
                return route, row["token_id"]
            if req.operation == "revoke":
                return route, row["root_token_id"]
            # A lost answer. One page of the member's tokens: no match is not proof of nothing.
            found = await self._client.find_by_reference(member_id=row["member_id"], reference=row["reference"])
            # A draw never adopts a PENDING token: an over-limit refusal leaves a PENDING re-authorization under
            # the draw's reference (measured 12-16).
            candidates = [
                ref for ref in found
                if ref.usage == "reusable" and ref.status in _EXPECTED[req.operation] + ("REVOKED",)
                and ref.token_id != row["root_token_id"]
            ]
            if len(candidates) > 1:
                await store.unresolved(operation_id)
                return None
            if not candidates:
                return None
            chosen = candidates[0]
            if not await store.set_token(operation_id, chosen.token_id, chosen.status):
                await store.unresolved(operation_id)
                return None
            return route, chosen.token_id
        except Exception:
            return None

    async def receipt(self, operation_id: str) -> Receipt | None:
        try:
            op, req = await self._owned(operation_id)
            row = await store.row(operation_id)
            # A revoke's target is known by construction (its grant's root), even when its answer was lost.
            token = row["root_token_id"] if row and req.operation == "revoke" else (row or {}).get("token_id")
            _require(row is not None and token is not None and row["token_id"] in (None, token)
                     and row["state"] in (("claimed",) if req.operation == "revoke" else ()) + ("journaled", "verified"))
            route = self._route(req, op, row)
            observed = await self._client.read(req, now=_now(), lookup_id=token, member_id=route.member_id,
                                               method_id=route.method_id, provider_id=route.provider_id,
                                               root_id=route.root_id)
            _require(observed.token_id == token and observed.status in _EXPECTED[req.operation])
            if row["token_id"] is None:
                _require(await store.set_token(operation_id, token, observed.status))
            saved = await store.verified(operation_id, token, observed.status)
            _require(saved is not None)
            if req.operation == "create" and observed.status == "PENDING":
                challenge = saved["challenge_alias"]
                if challenge is None and observed.payment_url:
                    challenge = await store.set_challenge(operation_id, row["token_id"], observed.payment_url)
                _require(challenge is not None)
                decision = Response(req, "challenge", challenge_ref=challenge)
            elif req.operation == "create":
                _require(saved["passkey_seen_at"] is not None and saved["pending_seen_at"] is not None)
                decision = Response(req, "issued", authorization_ref=saved["grant_alias"],
                                    credential_ref=saved["credential_alias"], passkey_verified=True)
            elif req.operation == "draw":
                decision = Response(req, "issued", authorization_ref=req.authorization_ref,
                                    credential_ref=saved["credential_alias"])
            else:
                decision = Response(req, "revoked", authorization_ref=req.authorization_ref)
            return Receipt(route=route, observation=observed, decision=decision,
                           grant_revoked=req.operation == "revoke")
        except Exception:
            return None
