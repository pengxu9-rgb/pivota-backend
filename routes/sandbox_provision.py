"""The sandbox's ``provision`` service: production's portal makes sandbox agents, ``ak_test_`` keys and
buyer-token issuers for portal developers through signed requests. Mounted ONLY by provision_app.py.

Design: the sandbox portal provisioning design, rev 2.3, section 4.1. The wire contract (paths,
token, claims, limits) is services/sandbox_provision_contract.py, shared with production's client.

SETTINGS (all read per request, so a revision's env is the whole story)
  SANDBOX_PROVISION_ENABLED          exactly "true" serves the ops. Anything else (unset by default): every op
                                     route answers 404 before it reads the body or touches the database.
                                     GET healthz answers either way, with "enabled".
  SANDBOX_PROVISION_PUBLIC_KEY_1     the pinned verification keys, each an EC P-256 public key in PEM (Cloud
  SANDBOX_PROVISION_PUBLIC_KEY_2     KMS's EC_SIGN_P256_SHA256 key on production). Two slots for rotation; an
                                     empty slot is skipped. Neither set, or one unparseable: 503 unavailable.
  SANDBOX_PROVISION_OWNER_SECRET     the HMAC key of owner_ref = HMAC-SHA256(secret, sub) hex. Under
                                     MIN_OWNER_SECRET_LENGTH characters (or unset): 503 unavailable. Changing it
                                     orphans every existing owner row (their agents become not_owner).
  A2A_RAIL_PILOT_AGENT_IDS, ISSUING_AGENT_EXCLUDED_AGENT_IDS, ISSUING_ASSERTION_VOUCHER_AGENT_IDS
                                     ids agent.create never hands out (as scripts/sandbox/register_partner_agent).
  AGENT_USER_JWT_ISSUERS, AGENT_USER_JWT_ISSUER, AGENT_IDENTITY_RESERVED_ISSUERS, MCP_OAUTH_AS_ISSUER
                                     the reserved issuers issuer.put refuses (db.agent_identity_issuers); the
                                     service's env must carry the same values as the sandbox web's.
  SANDBOX_REFUSED_LB_IP_DIGESTS      the lb_ip_digest values of production's and staging's public load-balancer
                                     addresses (services/pinned_fetch.py says how they are made); issuer.put's
                                     JWKS fetch refuses a name that resolves to one of them.

START (check_start_settings, called by provision_app's lifespan; the reason names the setting, never a value)
  * always: the reserved-issuer set is not empty. Without it issuer.put would let a developer register (squat)
    a partner's or Pivota's own issuer.
  * when SANDBOX_PROVISION_ENABLED is exactly "true": the pinned keys load (every set slot parses, at least one
    key), the owner secret is set and long enough, and the refused load-balancer digest list parses and is not
    empty. Dark, the service starts without them (every op answers 404).
  The per-request checks below stay: a setting that went bad after start still answers 503.

REQUEST ORDER (design 4.1 [C6]; nothing touches the database before step 4)
  0. dark switch (404), then the service's own settings (503);
  1. size: the body is read as a stream and refused past MAX_BODY_BYTES (413), whatever Content-Length says;
  2-3. the token: contract.verify against the pinned keys (signature, then every claim, op and body hash
     included). Any failure is one opaque 401 ``unauthorized``;
  4. replay: the jti goes into provision_requests (with owner_ref, op, exp); already there = 409 ``replayed``.
     The same statement prunes the two tables (db.sandbox_provision_store.record_request);
  5. rate: more than MAX_REQUESTS_PER_MINUTE of the owner's requests in the last minute = 429 ``slow_down``;
  6. the body's shape (400 ``bad_request``), ownership (403 ``not_owner``: every op but agent.create needs a
     sandbox_agent_owners row with this owner_ref; an operator-made agent has none), then the op.

ANSWERS. Success is 200 with ``result``. A refusal is ``{"error": "<code>"}``:
  400 bad_request · 401 unauthorized · 403 not_owner · 404 key_not_found, issuer_not_found ·
  409 replayed, too_many_agents, too_many_keys, idempotency_key_reused, issuer_taken · 413 too_large ·
  422 invalid_<field> (issuer.put's body), jwks_unreachable · 429 slow_down · 503 unavailable, try_again.
Every answer carries ``Cache-Control: no-store`` (two of them carry a key, shown this once).

LOGS: one line per request: op, result code, agent id, latency. Never the key, its hash or prefix, the token,
the sub or the owner_ref.
"""

from __future__ import annotations

import functools
import hmac
import hashlib
import json
import logging
import os
import time
from typing import Any, Dict, Optional, Tuple

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from db import agent_identity_issuers as issuers
from db import sandbox_provision_store as store
from db.database import database
from services import pinned_fetch
from services import sandbox_provision_contract as contract

logger = logging.getLogger("sandbox_provision")

router = APIRouter(tags=["sandbox-provision"])

ENABLED_SETTING = "SANDBOX_PROVISION_ENABLED"
PUBLIC_KEY_SETTINGS = ("SANDBOX_PROVISION_PUBLIC_KEY_1", "SANDBOX_PROVISION_PUBLIC_KEY_2")
OWNER_SECRET_SETTING = "SANDBOX_PROVISION_OWNER_SECRET"
MIN_OWNER_SECRET_LENGTH = 32
REFUSED_AGENT_ID_SETTINGS = ("A2A_RAIL_PILOT_AGENT_IDS", "ISSUING_AGENT_EXCLUDED_AGENT_IDS",
                             "ISSUING_ASSERTION_VOUCHER_AGENT_IDS")
MAX_NAME_LENGTH = 120
MAX_KEY_ID = 2 ** 31 - 1
MAX_ISSUER_ID = 2 ** 63 - 1

#: The body keys each op takes; any other key is a bad_request.
_BODY_KEYS = {
    "agent.create": ({"name", "idempotency_key"}, set()),
    "key.list": ({"agent_id"}, set()),
    "key.create": ({"agent_id", "idempotency_key"}, set()),
    "key.revoke": ({"agent_id", "key_id"}, set()),
    "issuer.put": ({"agent_id", "issuer", "jwks_uri", "audience"}, {"algs", "authorized_party", "required_scopes"}),
    "issuer.delete": ({"agent_id", "issuer_id"}, set()),
    "readiness.get": ({"agent_id"}, set()),
}
assert set(_BODY_KEYS) == set(contract.OPS)

_STATUS = {
    "bad_request": 400, "unauthorized": 401, "not_owner": 403, "key_not_found": 404, "issuer_not_found": 404,
    "replayed": 409, "too_many_agents": 409, "too_many_keys": 409, "idempotency_key_reused": 409,
    "issuer_taken": 409, "too_large": 413, "jwks_unreachable": 422, "slow_down": 429, "unavailable": 503,
    "try_again": 503,
}
_NO_STORE = {"Cache-Control": "no-store"}


class Refused(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _status(code: str) -> int:
    if code.startswith("invalid_"):
        return 422
    return _STATUS[code]


def enabled(env: Optional[Dict[str, str]] = None) -> bool:
    return (os.environ if env is None else env).get(ENABLED_SETTING) == "true"


@functools.lru_cache(maxsize=4)
def _load_keys(pems: Tuple[str, ...]) -> tuple:
    return contract.load_public_keys(pems)


def _pinned_keys() -> tuple:
    try:
        keys = _load_keys(tuple(os.environ.get(name, "") for name in PUBLIC_KEY_SETTINGS))
    except Exception:  # noqa: BLE001 - a misconfigured slot: refuse to serve, never fall back
        raise Refused("unavailable") from None
    if not keys:
        raise Refused("unavailable")
    return keys


def _owner_secret() -> bytes:
    secret = os.environ.get(OWNER_SECRET_SETTING, "")
    if len(secret.strip()) < MIN_OWNER_SECRET_LENGTH:
        raise Refused("unavailable")
    return secret.strip().encode("utf-8")


class StartRefused(RuntimeError):
    """The provision service's settings cannot serve safely; the lifespan raises it and the service does not
    start. The message names the setting and the rule, never a value."""


RESERVED_ISSUER_SETTINGS = ("AGENT_USER_JWT_ISSUERS", "AGENT_USER_JWT_ISSUER", "AGENT_IDENTITY_RESERVED_ISSUERS",
                            "MCP_OAUTH_AS_ISSUER")


def check_start_settings() -> None:
    """Refuse to start (:class:`StartRefused`) on settings that would let the service run unsafe. See START in
    the module docstring."""
    if not issuers.reserved_issuers():
        raise StartRefused(
            "provision_app refuses to start: the reserved-issuer set is empty; set %s as the sandbox web service "
            "has them (without it issuer.put would accept a platform or partner issuer)"
            % " / ".join(RESERVED_ISSUER_SETTINGS))
    if not enabled():
        return
    try:
        keys = _load_keys(tuple(os.environ.get(name, "") for name in PUBLIC_KEY_SETTINGS))
    except Exception:  # noqa: BLE001 - the reason is the setting, not the parser's text
        raise StartRefused("provision_app refuses to start: %s holds something that is not an EC P-256 public key "
                           "PEM" % " or ".join(PUBLIC_KEY_SETTINGS)) from None
    if not keys:
        raise StartRefused("provision_app refuses to start: %s is enabled and neither %s holds a key"
                           % (ENABLED_SETTING, " nor ".join(PUBLIC_KEY_SETTINGS)))
    if len(os.environ.get(OWNER_SECRET_SETTING, "").strip()) < MIN_OWNER_SECRET_LENGTH:
        raise StartRefused("provision_app refuses to start: %s is unset or shorter than %d characters"
                           % (OWNER_SECRET_SETTING, MIN_OWNER_SECRET_LENGTH))
    try:
        digests = pinned_fetch.refused_lb_ip_digests()
    except ValueError as exc:  # its text names the setting and the entry's position only
        raise StartRefused("provision_app refuses to start: %s" % exc) from None
    if not digests:
        raise StartRefused("provision_app refuses to start: %s is enabled and %s is empty (issuer.put could reach "
                           "production's load balancers)" % (ENABLED_SETTING, pinned_fetch.REFUSED_LB_IP_DIGESTS_ENV))


def owner_ref_for(secret: bytes, sub: str) -> str:
    return hmac.new(secret, sub.encode("utf-8"), hashlib.sha256).hexdigest()


def _refused_agent_ids() -> frozenset:
    ids = set()
    for name in REFUSED_AGENT_ID_SETTINGS:
        ids.update(part.strip() for part in (os.environ.get(name) or "").split(",") if part.strip())
    return frozenset(ids)


async def _read_body(request: Request) -> bytes:
    """The body, read as a stream and refused at the first byte past MAX_BODY_BYTES. A declared Content-Length
    over the cap is refused before reading; a smaller one proves nothing and is not trusted."""
    declared = request.headers.get("content-length")
    if declared is not None and declared.strip().isdigit() and int(declared.strip()) > contract.MAX_BODY_BYTES:
        raise Refused("too_large")
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > contract.MAX_BODY_BYTES:
            raise Refused("too_large")
    return bytes(body)


def _token(request: Request) -> Optional[str]:
    raw = request.headers.get(contract.AUTH_HEADER)
    if raw is None or not raw.startswith(contract.BEARER):
        return None
    return raw[len(contract.BEARER):]


def _parse_body(op: str, body: bytes) -> Dict[str, Any]:
    try:
        doc = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise Refused("bad_request") from None
    if not isinstance(doc, dict):
        raise Refused("bad_request")
    required, optional = _BODY_KEYS[op]
    if not required <= set(doc) or set(doc) - required - optional:
        raise Refused("bad_request")
    if "agent_id" in required and not _is_str_match(doc["agent_id"], contract.AGENT_ID_RE):
        raise Refused("bad_request")
    if "idempotency_key" in required and not _is_str_match(doc["idempotency_key"], contract.IDEMPOTENCY_KEY_RE):
        raise Refused("bad_request")
    if op == "agent.create":
        name = doc["name"]
        if (not isinstance(name, str) or not name.strip() or len(name.strip()) > MAX_NAME_LENGTH
                or not name.strip().isprintable()):
            raise Refused("bad_request")
        doc["name"] = name.strip()
    if op == "key.revoke" and not _is_id(doc["key_id"], MAX_KEY_ID):
        raise Refused("bad_request")
    if op == "issuer.delete" and not _is_id(doc["issuer_id"], MAX_ISSUER_ID):
        raise Refused("bad_request")
    return doc


def _is_str_match(value: Any, pattern: Any) -> bool:
    return isinstance(value, str) and pattern.match(value) is not None


def _is_id(value: Any, ceiling: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 < value <= ceiling


# --- the ops --------------------------------------------------------------------------------------------------


def _made(made: store.Made) -> Dict[str, Any]:
    out: Dict[str, Any] = {"result": made.result, "agent_id": made.agent_id, "key_id": made.key_id}
    if made.result == "created":
        out["key"] = made.key
        out["prefix"] = made.prefix
    return out


async def _op_agent_create(owner_ref: str, doc: Dict[str, Any]) -> Dict[str, Any]:
    return _made(await store.create_agent(database, owner_ref=owner_ref, name=doc["name"],
                                          idempotency_key=doc["idempotency_key"],
                                          refused_ids=_refused_agent_ids()))


async def _op_key_list(owner_ref: str, doc: Dict[str, Any]) -> Dict[str, Any]:
    return {"result": "ok", "keys": await store.list_keys(database, doc["agent_id"])}


async def _op_key_create(owner_ref: str, doc: Dict[str, Any]) -> Dict[str, Any]:
    return _made(await store.create_key(database, owner_ref=owner_ref, agent_id=doc["agent_id"],
                                        idempotency_key=doc["idempotency_key"]))


async def _op_key_revoke(owner_ref: str, doc: Dict[str, Any]) -> Dict[str, Any]:
    if not await store.revoke_key(database, doc["agent_id"], doc["key_id"]):
        raise Refused("key_not_found")
    return {"result": "revoked", "key_id": doc["key_id"]}


async def _op_issuer_put(owner_ref: str, doc: Dict[str, Any]) -> Dict[str, Any]:
    body = {k: v for k, v in doc.items() if k != "agent_id"}
    try:
        reg = issuers.normalize_registration(body, resolve_host=False)
    except issuers.IssuerValidationError as exc:
        raise Refused("invalid_%s" % exc.field) from None
    holder = await issuers.find_active_owner_row(reg.issuer, db=database)
    if holder is not None and holder != doc["agent_id"]:
        raise Refused("issuer_taken")
    try:
        raw = await pinned_fetch.fetch(reg.jwks_uri, refuse_prod_targets=True)
        jwks = json.loads(raw.decode("utf-8"))
    except (pinned_fetch.PinnedFetchRefused, UnicodeDecodeError, ValueError):
        raise Refused("jwks_unreachable") from None
    if not issuers.jwks_has_usable_key(jwks):
        raise Refused("jwks_unreachable")
    issuer_id = await store.put_issuer(database, owner_ref=owner_ref, agent_id=doc["agent_id"], reg=reg)
    return {"result": "registered", "issuer_id": issuer_id}


async def _op_issuer_delete(owner_ref: str, doc: Dict[str, Any]) -> Dict[str, Any]:
    if not await issuers.disable_issuer_row(doc["agent_id"], doc["issuer_id"], db=database):
        raise Refused("issuer_not_found")
    return {"result": "removed", "issuer_id": doc["issuer_id"]}


async def _op_readiness_get(owner_ref: str, doc: Dict[str, Any]) -> Dict[str, Any]:
    return {"result": "ok", **(await store.readiness(database, doc["agent_id"]))}


_OPS = {
    "agent.create": _op_agent_create,
    "key.list": _op_key_list,
    "key.create": _op_key_create,
    "key.revoke": _op_key_revoke,
    "issuer.put": _op_issuer_put,
    "issuer.delete": _op_issuer_delete,
    "readiness.get": _op_readiness_get,
}
assert set(_OPS) == set(contract.OPS)


# --- the request ----------------------------------------------------------------------------------------------


async def _serve(op: str, request: Request, log: Dict[str, Any]) -> Dict[str, Any]:
    keys = _pinned_keys()
    secret = _owner_secret()
    body = await _read_body(request)
    token = _token(request)
    try:
        verified = contract.verify(token, body=body, op=op, public_keys=keys, now=int(time.time()))
    except contract.TokenRefused:
        raise Refused("unauthorized") from None
    owner_ref = owner_ref_for(secret, verified.sub)
    if not await store.record_request(database, jti=verified.jti, owner_ref=owner_ref, op=op, exp=verified.exp):
        raise Refused("replayed")
    if await store.requests_in_last_minute(database, owner_ref) > contract.MAX_REQUESTS_PER_MINUTE:
        raise Refused("slow_down")
    doc = _parse_body(op, body)
    if op != "agent.create":
        log["agent_id"] = doc["agent_id"]
        holder = await store.owner_of(database, doc["agent_id"])
        if holder is None or not hmac.compare_digest(holder, owner_ref):
            raise Refused("not_owner")
    try:
        answer = await _OPS[op](owner_ref, doc)
    except store.StoreRefused as exc:
        raise Refused(exc.code) from None
    log["agent_id"] = answer.get("agent_id", log.get("agent_id"))
    return answer


def _op_route(op: str):
    async def handle(request: Request) -> JSONResponse:
        if not enabled():
            return JSONResponse({"detail": "Not Found"}, status_code=404)
        started = time.monotonic()
        log: Dict[str, Any] = {"agent_id": None}
        code = "error"
        try:
            answer = await _serve(op, request, log)
            code = answer["result"]
            return JSONResponse(answer, status_code=200, headers=_NO_STORE)
        except Refused as exc:
            code = exc.code
            return JSONResponse({"error": exc.code}, status_code=_status(exc.code), headers=_NO_STORE)
        except Exception as exc:  # noqa: BLE001 - never a traceback, never a detail
            code = "unavailable"
            logger.warning("sandbox_provision op=%s failed type=%s", op, type(exc).__name__)
            return JSONResponse({"error": "unavailable"}, status_code=503, headers=_NO_STORE)
        finally:
            logger.info("sandbox_provision op=%s result=%s agent_id=%s latency_ms=%d", op, code,
                        log["agent_id"] or "-", int((time.monotonic() - started) * 1000))

    handle.__name__ = "provision_" + op.replace(".", "_")
    return handle


for _op in contract.OPS:
    router.add_api_route(contract.op_path(_op), _op_route(_op), methods=["POST"], include_in_schema=False)


@router.get(contract.HEALTHZ_PATH, include_in_schema=False)
async def healthz() -> JSONResponse:
    return JSONResponse({"ok": True, "enabled": enabled()}, headers=_NO_STORE)
