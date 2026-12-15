"""Offline codec for the historical Agenzo CLI at 5b2e16a1f780ca62b9f0924000e09f34fa12514f.

Mirrors apps/token-cli/src/payment-tokens/{visa-create,visa-draw,get,revoke}.ts.
No endpoint, API key, network I/O or settlement action lives here. Token
status alone proves neither a passkey ceremony nor authorization scope.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from services.payment_orchestration.vic_provider import Request, _merchant, validate_request

_PATH = "/api/token/v1/payment-tokens"
_INVALID = "invalid VIC token message"


@dataclass(frozen=True, slots=True, repr=False)
class Wire:
    method: str
    path: str
    headers: dict
    body: dict | None


@dataclass(frozen=True, slots=True, repr=False)
class Observation:
    """Private to the adapter. Never expose token IDs or challenge links to agents."""

    token_id: str
    status: str
    payment_url: str | None = None


def _identifier(value: object) -> bool:
    # A deliberately narrow subset of IDs. No encoded separators or query syntax.
    return type(value) is str and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", value) is not None


def _token(value: object) -> bool:
    return (_identifier(value) and value.startswith("ptk_") and len(value) > 4
            and not re.search(r"[0-9]{13,}", value))


def _scope(req: Request, member_id: str | None, method_id: str | None, provider_id: str | None,
           root_id: str | None) -> None:
    # provider_id None = the developer's default store: the create body then omits it (measured 12-16 on the
    # testing host: a create without it answers provider_id null). A named one must be configured for us.
    if (type(req) is not Request or not all(_identifier(v) for v in (member_id, method_id))
            or not (provider_id is None or _identifier(provider_id))
            or (req.operation == "create" and root_id is not None)
            or (req.operation != "create" and not _token(root_id))):
        raise ValueError(_INVALID)


def build(req: Request, *, now: int, member_id: str, method_id: str, provider_id: str | None,
          root_id: str | None, lookup_id: str | None = None) -> Wire:
    """Use trusted member, selected method and merchant routing from the adapter.

    Every recovery requires a previously bound provider token ID. The
    historical API has no documented lookup by our operation key.
    """
    validate_request(req, now=now, reconciliation=lookup_id is not None)
    _scope(req, member_id, method_id, provider_id, root_id)
    if lookup_id is not None:
        if (not _token(lookup_id) or (req.operation == "draw" and lookup_id == root_id)
                or (req.operation == "revoke" and lookup_id != root_id)):
            raise ValueError(_INVALID)
        return Wire("GET", f"{_PATH}/{lookup_id}", {}, None)

    headers = {"Idempotency-Key": req.operation_id}
    if req.operation == "revoke":
        return Wire("POST", f"{_PATH}/{root_id}/revoke?member_id={member_id}", headers, None)
    if req.amount_minor > 99_999_999 or req.limit_minor > 99_999_999_999:
        raise ValueError(_INVALID)
    order = dict(member_id=member_id, currency=req.currency, external_transaction_id=req.purchase_id)
    visa = dict(order_amount_cents=req.amount_minor, dynamic_data_type="DAVV")
    if req.operation == "draw":
        return Wire("POST", f"{_PATH}/{root_id}/visa/draw", headers, {**order, **visa})
    # The CLI has no caller-selected expiry. A separate verifier must enforce
    # the local deadline and verify the actual provider terms before use.
    routing = {} if provider_id is None else {"provider_id": provider_id}
    return Wire("POST", f"{_PATH}/create", headers, {
        **order, "type": "network_token", "payment_method_id": method_id, **routing,
        "visa": {**visa, "merchant_order_id": req.purchase_id,
                 "usage": "reusable", "max_amount_cents": req.limit_minor},
    })


def _unique(pairs: list) -> dict:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError(_INVALID)
    return obj


def _reject_number(_: str) -> None:
    raise ValueError(_INVALID)


def _challenge(url: object) -> bool:
    # Syntax only. The caller must independently pin the exact allowed origin.
    if (type(url) is not str or not 1 <= len(url) <= 4096 or not url.startswith("https://")
            or not re.fullmatch(r"[!-~]+", url) or "\\" in url or "#" in url):
        return False
    return _merchant(urlsplit(url).netloc)


def _consistent(data: dict, expected: dict) -> bool:
    # A contradictory echo is disqualifying. Absent echoes are never proof.
    # A legacy TAVV cryptogram conflicts with the requested DAVV even
    # when the provider omitted the type. Never return either value.
    if (any(data.get(key) not in (None, "") for key in ("cryptogram", "token_cryptogram"))
            or "currency" in data and data["currency"] != "USD"
            or any(data[k] not in ("visa", "Visa") for k in ("brand", "payment_brand") if k in data)
            or data.keys() & {"error", "errors", "error_code", "reason", "code", "payment_token_id", "vcn",
                              "amount", "max_amount", "success"}):
        return False
    return all(type(data[k]) is type(expected[k]) and data[k] == expected[k] for k in data.keys() & expected.keys())


_CREDENTIAL_FIELDS = ("value", "cvv", "cryptogram", "token_cryptogram", "number", "pan")


def _emptied(nested: object) -> bool:
    return type(nested) is dict and all(nested.get(k) in (None, "") for k in _CREDENTIAL_FIELDS)


def _observation(envelope: object, expected: dict, *, read: bool = False) -> Observation:
    if (type(envelope) is not dict or envelope.get("code") != "0000"
            or envelope.keys() - {"code", "message", "data"}):
        raise ValueError(_INVALID)
    data = envelope.get("data")
    if type(data) is not dict or not _token(data.get("id")) or not _consistent(data, expected):
        raise ValueError(_INVALID)
    status = data.get("status")
    if status not in ("PENDING", "ACTIVE", "REVOKED"):
        raise ValueError(_INVALID)
    # The CLI's RevokeResult omits brand and type. Revoking a token is
    # insufficient evidence that the provider invalidated the entire grant.
    for field, value in (("type", "network_token"), ("payment_brand", "visa")):
        if (status != "REVOKED" or field in data) and data.get(field) != value:
            raise ValueError(_INVALID)
    # A revoked token still carries its network_token object with the token number, security code and
    # cryptogram emptied; brand, data type and the token's expiry date stay (measured 12-16 on the testing
    # host, by GET and by list, root and drawn child alike). Only an ACTIVE token may hold a credential.
    if "network_token" in data and status != "ACTIVE" and not _emptied(data["network_token"]):
        raise ValueError(_INVALID)
    for key in ("visa", "network_token"):
        if key not in data:
            continue
        nested = data[key]
        if (type(nested) is not dict or not _consistent(nested, expected)
                or ("status" in nested and nested["status"] != status)):
            raise ValueError(_INVALID)
    url = data.get("payment_url")
    if status == "PENDING":
        # A read of a PENDING token carries no link (measured 12-16 by GET and by list); only the create's own
        # answer does. A link that IS present must still be well formed.
        if not _challenge(url) and not (read and url is None):
            raise ValueError(_INVALID)
    elif url is not None:
        raise ValueError(_INVALID)
    return Observation(data["id"], status, url)


def parse(status_code: int, raw: bytes, *, request: Request | None = None, member_id: str | None = None,
          method_id: str | None = None, provider_id: str | None = None, root_id: str | None = None,
          read: bool = False) -> Observation:
    """Project a bounded success envelope. Treat every error as inconclusive."""
    if type(status_code) is not int or not 200 <= status_code < 300 or type(raw) is not bytes or len(raw) > 65_536:
        raise ValueError(_INVALID)
    expected = {"dynamic_data_type": "DAVV", "usage": "reusable"}
    if request is not None:
        _scope(request, member_id, method_id, provider_id, root_id)
        expected.update(member_id=member_id, payment_method_id=method_id, provider_id=provider_id,
                        currency=request.currency, idempotency_key=request.operation_id)
        if request.operation != "revoke":
            # A revoke answers with the ROOT's record, whose order fields are the create's (measured 12-16):
            # they describe another operation, so they are not echoes of this one.
            expected.update(
                external_transaction_id=request.purchase_id, merchant_order_id=request.purchase_id,
                parent_payment_token_id=root_id if request.operation == "draw" else None,
                order_amount_cents=request.amount_minor, amount_cents=request.amount_minor,
                max_amount_cents=request.limit_minor,
            )
    elif any(v is not None for v in (member_id, method_id, provider_id, root_id)):
        raise ValueError(_INVALID)
    try:
        return _observation(json.loads(raw.decode("utf-8"), object_pairs_hook=_unique,
                                       parse_constant=_reject_number, parse_float=_reject_number), expected,
                            read=read)
    except (ValueError, RecursionError):
        # Discard decoder exceptions, which can contain the entire response.
        pass
    raise ValueError(_INVALID)
