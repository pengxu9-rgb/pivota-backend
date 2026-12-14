"""The developer portal's sandbox: a sandbox agent per portal app, its test keys, its buyer-token issuers and
its two readiness checks. Every action is carried out BY THE SANDBOX, through its signed `provision` service;
production only records which sandbox agent each app uses.

Design: the sandbox portal provisioning design, rev 2.3, 4.1 [R] "Production", 4.2 and 5.

  GET    /agents/me/sandbox/{prod_agent_id}                       is this app set up? (no sandbox call)
  POST   /agents/me/sandbox/{prod_agent_id}/setup                 Get started: make the app's sandbox agent once
  GET    /agents/me/sandbox/{prod_agent_id}/keys                  the agent's test keys (prefix, status, last use)
  POST   /agents/me/sandbox/{prod_agent_id}/keys                  make a test key; it is shown ONCE
  DELETE /agents/me/sandbox/{prod_agent_id}/keys/{key_id}         revoke one
  PUT    /agents/me/sandbox/{prod_agent_id}/issuers               register (or replace) a buyer-token issuer
  DELETE /agents/me/sandbox/{prod_agent_id}/issuers/{issuer_id}   remove one
  GET    /agents/me/sandbox/{prod_agent_id}/readiness             issuer registered? a test purchase completed?

Rules every route keeps:
* **Dark.** Unless PORTAL_SANDBOX_PROVISION_ENABLED is exactly "true", every route answers 404 before
  anything else runs: the router's first dependency refuses before the login check, the body, the database
  or the sandbox is touched.
* **Who.** A portal login (``get_current_user``) whose agent claim is the app (``assert_agent_scope_or_owner``
  with NO staff roles: the sandbox owner is the developer's own portal user, ``sub = u:<users.id>``, which a
  staff token does not carry). The user id is the token's ``user_id`` claim (routes/agent_account.login_agent).
* **Which sandbox agent.** Always the app's active link (migration 313). A sandbox agent id is never taken
  from the client. No link: 404 ``not_set_up``. A link another portal user made: 403 ``not_link_owner``.
* **Keys.** A key passes through once, in the answer to the request that made it, with
  ``Cache-Control: no-store``. Production stores no sandbox key, hash or prefix, and logs no bodies.
* **Failures.** The sandbox not answering (timeout, connection error, 5xx, its service dark) and production
  failing to sign are one 503 ``sandbox_unavailable`` ("The sandbox isn't answering"). Production writes
  nothing half-made: the link is written only after the sandbox has made the agent.
* **Rate.** Every route that calls the sandbox first counts the request against the portal user's limit
  (RATE_LIMIT_PER_MINUTE in a sliding RATE_WINDOW_SECONDS window), after the login and owner checks and BEFORE
  anything is signed or sent; over it, 429 ``slow_down`` with ``Retry-After``, and neither KMS nor the sandbox
  is called. The count is PER WEB INSTANCE (process memory; the repository has no shared per-user limiter for
  this): with N instances a user may reach N times the limit here. The sandbox's own per-owner limit
  (contract.MAX_REQUESTS_PER_MINUTE, counted in its database) is the one that holds across instances; this one
  keeps one user from spending production's KMS signer and the sandbox's answers from a single instance.
"""

from __future__ import annotations

import collections
import hashlib
import json
import logging
import math
import re
import secrets
import threading
import time
from typing import Annotated, Any, Callable, Deque, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Path, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from db import sandbox_agent_links as links
from db.database import database
from services import sandbox_provision_client as sandbox
from services import sandbox_provision_contract as contract
from utils.auth import get_current_user
from utils.tenant_scope import assert_agent_scope_or_owner

logger = logging.getLogger(__name__)

NO_STORE = "no-store"
#: users.id is an INTEGER column, and 313's user_id is too.
MAX_USER_ID = 2**31 - 1
MAX_ID = sandbox.KEY_ID_MAX
#: The sandbox's api_keys ids are int4 (routes/sandbox_provision.MAX_KEY_ID); a bigger one is refused here.
MAX_KEY_ID = 2**31 - 1
#: The sandbox agent's name: the app's name, trimmed, printable, at most this long.
MAX_AGENT_NAME = 100

APP_NAME_SQL = "SELECT agent_name FROM public.agents WHERE agent_id = CAST(:prod_agent_id AS varchar)"

#: The sandbox's refusals the portal shows as they are (status, code).
_PASSED_ON = {
    "too_many_agents": 409, "too_many_keys": 409, "idempotency_key_reused": 409, "issuer_taken": 409,
    "key_not_found": 404, "issuer_not_found": 404, "slow_down": 429, sandbox.INVALID_REQUEST: 422,
    sandbox.JWKS_UNREACHABLE: 422, sandbox.TOO_LARGE: 413, "not_owner": 403,
}
#: The sandbox (or production's signer) can't serve the request: one answer the portal words as
#: "The sandbox isn't answering".
_UNAVAILABLE = frozenset({sandbox.SANDBOX_UNAVAILABLE, sandbox.SANDBOX_OFF, sandbox.SIGNER_UNAVAILABLE,
                          sandbox.NOT_CONFIGURED})


#: The per-user limit on routes that call the sandbox (see "Rate" above): the sandbox's own per-owner figure.
RATE_LIMIT_PER_MINUTE = contract.MAX_REQUESTS_PER_MINUTE
RATE_WINDOW_SECONDS = 60.0
#: Users tracked at once; past it, users with nothing in the window go first, then the least recently seen.
RATE_MAX_TRACKED_USERS = 10_000


class PerUserSlidingWindow:
    """At most ``limit`` counted requests per user in any ``window_seconds``. In-process only. A refused request
    is not counted, so a user who keeps retrying is let back in as their oldest counted request ages out."""

    def __init__(self, *, limit: int, window_seconds: float, max_users: int,
                 clock: Callable[[], float] = time.monotonic):
        if limit < 1 or window_seconds <= 0 or max_users < 1:
            raise ValueError("limit, window_seconds and max_users must be positive")
        self.limit = limit
        self.window = window_seconds
        self.max_users = max_users
        self._clock = clock
        self._hits: "collections.OrderedDict[int, Deque[float]]" = collections.OrderedDict()
        self._lock = threading.Lock()

    def hit(self, user_id: int) -> Optional[float]:
        """Count one request for ``user_id``: None when allowed, else the seconds until it would be."""
        now = self._clock()
        with self._lock:
            bucket = self._hits.get(user_id)
            if bucket is None:
                if len(self._hits) >= self.max_users:
                    self._make_room(now)
                bucket = self._hits[user_id] = collections.deque()
            else:
                self._hits.move_to_end(user_id)
            while bucket and now - bucket[0] >= self.window:
                bucket.popleft()
            if len(bucket) >= self.limit:
                return self.window - (now - bucket[0])
            bucket.append(now)
            return None

    def tracked(self) -> int:
        return len(self._hits)

    def _make_room(self, now: float) -> None:
        for user_id in [u for u, b in self._hits.items() if not b or now - b[-1] >= self.window]:
            del self._hits[user_id]
        while len(self._hits) >= self.max_users:
            self._hits.popitem(last=False)


_rate = PerUserSlidingWindow(limit=RATE_LIMIT_PER_MINUTE, window_seconds=RATE_WINDOW_SECONDS,
                             max_users=RATE_MAX_TRACKED_USERS)


def _charge_rate(user_id: int) -> None:
    """Count this request against the user's limit; over it, 429 ``slow_down`` before any signing or sending."""
    wait = _rate.hit(user_id)
    if wait is not None:
        raise HTTPException(status_code=429, detail={"error": "slow_down"},
                            headers={"Retry-After": str(max(1, math.ceil(wait)))})


def require_portal_sandbox_enabled() -> None:
    """The router's first dependency: when dark, a 404 identical to an unknown path's, before the login check."""
    if not sandbox.portal_provision_enabled():
        raise HTTPException(status_code=404, detail="Not Found")


router = APIRouter(prefix="/agents/me/sandbox", tags=["agent-sandbox"],
                   dependencies=[Depends(require_portal_sandbox_enabled)])


def _refuse(status: int, code: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"error": code})


def _sandbox_refusal(exc: sandbox.SandboxProvisionError) -> HTTPException:
    if exc.code in _PASSED_ON:
        return _refuse(_PASSED_ON[exc.code], exc.code)
    if sandbox.INVALID_FIELD_RE.match(exc.code):  # issuer.put: which field the sandbox refused
        return _refuse(422, exc.code)
    if exc.code in _UNAVAILABLE:
        return _refuse(503, sandbox.SANDBOX_UNAVAILABLE)
    # unauthorized, replayed, bad_response, anything new: production's or the sandbox's fault, not the user's.
    logger.error("sandbox_provision refused: code=%s status=%s", exc.code, exc.status)
    return _refuse(502, "sandbox_error")


def _portal_user_id(current_user: Dict[str, Any]) -> int:
    raw = current_user.get("user_id")
    text = raw if isinstance(raw, str) else (str(raw) if isinstance(raw, int) and not isinstance(raw, bool) else "")
    if not re.fullmatch(r"[1-9][0-9]{0,9}", text) or int(text) > MAX_USER_ID:
        # An agent-portal login always carries it; a token without it is stale or not a portal login.
        raise _refuse(401, "log_in_again")
    return int(text)


async def _authorize(current_user: Dict[str, Any], prod_agent_id: str) -> int:
    """Dark check (again: the router's dependency is the first), the owner check, then the portal user id."""
    require_portal_sandbox_enabled()
    await assert_agent_scope_or_owner(database, current_user, prod_agent_id, staff_roles=())
    user_id = _portal_user_id(current_user)
    if not 1 <= len(prod_agent_id) <= 50:
        raise _refuse(404, "not_set_up")
    return user_id


def _client() -> sandbox.SandboxProvisionClient:
    return sandbox.client_from_env()


async def _linked_agent(prod_agent_id: str, user_id: int) -> str:
    link = await links.active_link_for_app(prod_agent_id)
    if link is None:
        raise _refuse(404, "not_set_up")
    _check_link_owner(link, user_id)
    return link["sandbox_agent_id"]


def _check_link_owner(link: Dict[str, Any], user_id: int) -> None:
    if int(link["user_id"]) != user_id:
        raise _refuse(403, "not_link_owner")


def setup_idempotency_key(prod_agent_id: str) -> str:
    """Derived from the app, so two first visits for one app ask for ONE sandbox agent (the second answer is
    ``already_done``). 44 characters of [a-z0-9:], inside contract.IDEMPOTENCY_KEY_RE."""
    return "app:" + hashlib.sha256(prod_agent_id.encode("utf-8")).hexdigest()[:40]


async def _app_name(prod_agent_id: str) -> str:
    raw = await database.fetch_val(APP_NAME_SQL, {"prod_agent_id": prod_agent_id})
    name = " ".join("".join(ch for ch in str(raw or "") if ch.isprintable()).split())[:MAX_AGENT_NAME].strip()
    return name or prod_agent_id


def _created_answer(created: sandbox.Created) -> Dict[str, Any]:
    out: Dict[str, Any] = {"result": created.result, "sandbox_agent_id": created.agent_id, "key_id": created.key_id,
                           "key": None, "prefix": None}
    if created.result == "created":
        out["key"], out["prefix"] = created.key, created.prefix
    return out


async def _json_body(request: Request, model: type) -> Any:
    """The body, parsed only after the dark, login and owner checks (FastAPI would parse a declared body
    model first, and answer a malformed one with 422 even when the routes are dark)."""
    raw = await request.body()
    if len(raw) > contract.MAX_BODY_BYTES:
        raise _refuse(413, sandbox.TOO_LARGE)
    try:
        doc = json.loads(raw) if raw.strip() else {}
        return model.model_validate(doc)
    except (ValueError, ValidationError):
        raise _refuse(422, "invalid_request") from None


# --- bodies -----------------------------------------------------------------------------------------------

_IdemKey = Annotated[str, StringConstraints(strict=True, pattern=contract.IDEMPOTENCY_KEY_RE.pattern)]
_Text = Annotated[str, StringConstraints(strict=True, min_length=1, max_length=512)]
_Url = Annotated[str, StringConstraints(strict=True, min_length=1, max_length=2048)]
_Alg = Annotated[str, StringConstraints(strict=True, min_length=1, max_length=16)]
_Scope = Annotated[str, StringConstraints(strict=True, min_length=1, max_length=128)]


class KeyCreateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    #: The portal's per-click key: a retry of the same click answers already_done (no key) instead of a
    #: second key. Absent: a fresh one, so the request is not deduplicated.
    idempotency_key: Optional[_IdemKey] = None


class IssuerBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    issuer: _Text
    jwks_uri: _Url
    audience: _Text
    algs: Optional[List[_Alg]] = Field(default=None, max_length=8)
    authorized_party: Optional[_Text] = None
    required_scopes: Optional[List[_Scope]] = Field(default=None, max_length=20)


# --- routes -----------------------------------------------------------------------------------------------


@router.get("/{prod_agent_id}")
async def get_sandbox_setup(prod_agent_id: str, response: Response,
                            current_user: dict = Depends(get_current_user)):
    """Whether this app has its sandbox agent yet. Reads production only."""
    user_id = await _authorize(current_user, prod_agent_id)
    link = await links.active_link_for_app(prod_agent_id)
    response.headers["Cache-Control"] = NO_STORE
    if link is None:
        return {"set_up": False, "sandbox_agent_id": None}
    _check_link_owner(link, user_id)
    return {"set_up": True, "sandbox_agent_id": link["sandbox_agent_id"]}


@router.post("/{prod_agent_id}/setup")
async def set_up_sandbox(prod_agent_id: str, response: Response, current_user: dict = Depends(get_current_user)):
    """Get started. If the app is linked, the link (no key). Otherwise the sandbox makes the agent (the same one
    for every first visit of this app, by the derived idempotency key), then ONE short transaction records the
    link. ``created`` carries the first key, once; ``already_done`` (the sandbox made it on an earlier try whose
    answer was lost) carries none, and the portal offers "Make a new key" and revoking the lost one."""
    user_id = await _authorize(current_user, prod_agent_id)
    response.headers["Cache-Control"] = NO_STORE
    link = await links.active_link_for_app(prod_agent_id)
    if link is not None:
        _check_link_owner(link, user_id)
        return {"result": "already_set_up", "sandbox_agent_id": link["sandbox_agent_id"], "key_id": None,
                "key": None, "prefix": None}
    # A cheap pre-check so a user at the limit makes no sandbox call; record_link's locked count decides.
    if await links.count_active_links(user_id) >= contract.MAX_AGENTS_PER_OWNER:
        raise _refuse(409, "too_many_agents")
    name = await _app_name(prod_agent_id)
    _charge_rate(user_id)
    try:
        created = await _client().agent_create(sub=contract.sub_for_user(user_id), name=name,
                                               idempotency_key=setup_idempotency_key(prod_agent_id))
    except sandbox.SandboxProvisionError as exc:
        raise _sandbox_refusal(exc) from None

    recorded = await links.record_link(prod_agent_id, user_id, created.agent_id)
    if recorded.outcome == links.INSERTED:
        return _created_answer(created)
    if recorded.outcome == links.APP_ALREADY_LINKED and recorded.link is not None:
        _check_link_owner(recorded.link, user_id)
        if recorded.link["sandbox_agent_id"] == created.agent_id:
            # A concurrent first visit recorded the same agent first; a key the sandbox made is still this app's.
            return _created_answer(created)
        logger.warning("sandbox_provision setup: unlinked sandbox agent %s (app %s already linked)",
                       created.agent_id, prod_agent_id)
        return {"result": "already_set_up", "sandbox_agent_id": recorded.link["sandbox_agent_id"], "key_id": None,
                "key": None, "prefix": None}
    # The sandbox agent exists but no link names it: logged (ids only) so an operator can remove it.
    logger.warning("sandbox_provision setup: unlinked sandbox agent %s (app %s, %s)",
                   created.agent_id, prod_agent_id, recorded.outcome)
    if recorded.outcome == links.LIMIT_REACHED:
        raise _refuse(409, "too_many_agents")
    if recorded.outcome == links.SANDBOX_AGENT_TAKEN:
        raise _refuse(409, "sandbox_agent_taken")
    raise _refuse(409, "setup_conflict")


@router.get("/{prod_agent_id}/keys")
async def list_sandbox_keys(prod_agent_id: str, response: Response, current_user: dict = Depends(get_current_user)):
    user_id = await _authorize(current_user, prod_agent_id)
    agent_id = await _linked_agent(prod_agent_id, user_id)
    _charge_rate(user_id)
    try:
        keys = await _client().key_list(sub=contract.sub_for_user(user_id), agent_id=agent_id)
    except sandbox.SandboxProvisionError as exc:
        raise _sandbox_refusal(exc) from None
    response.headers["Cache-Control"] = NO_STORE
    return {"keys": [{"key_id": k.key_id, "prefix": k.prefix, "status": k.status, "created_at": k.created_at,
                      "last_used": k.last_used} for k in keys],
            "max_active_keys": contract.MAX_ACTIVE_KEYS_PER_AGENT}


@router.post("/{prod_agent_id}/keys")
async def create_sandbox_key(prod_agent_id: str, request: Request, response: Response,
                             current_user: dict = Depends(get_current_user)):
    user_id = await _authorize(current_user, prod_agent_id)
    body = await _json_body(request, KeyCreateBody)
    agent_id = await _linked_agent(prod_agent_id, user_id)
    idempotency_key = body.idempotency_key or ("key:" + secrets.token_hex(16))
    _charge_rate(user_id)
    try:
        created = await _client().key_create(sub=contract.sub_for_user(user_id), agent_id=agent_id,
                                             idempotency_key=idempotency_key)
    except sandbox.SandboxProvisionError as exc:
        raise _sandbox_refusal(exc) from None
    response.headers["Cache-Control"] = NO_STORE
    return _created_answer(created)


@router.delete("/{prod_agent_id}/keys/{key_id}")
async def revoke_sandbox_key(prod_agent_id: str, response: Response,
                             key_id: int = Path(..., gt=0, le=MAX_KEY_ID),
                             current_user: dict = Depends(get_current_user)):
    user_id = await _authorize(current_user, prod_agent_id)
    agent_id = await _linked_agent(prod_agent_id, user_id)
    _charge_rate(user_id)
    try:
        await _client().key_revoke(sub=contract.sub_for_user(user_id), agent_id=agent_id, key_id=key_id)
    except sandbox.SandboxProvisionError as exc:
        raise _sandbox_refusal(exc) from None
    response.headers["Cache-Control"] = NO_STORE
    return {"result": "revoked", "key_id": key_id}


@router.put("/{prod_agent_id}/issuers")
async def put_sandbox_issuer(prod_agent_id: str, request: Request, response: Response,
                             current_user: dict = Depends(get_current_user)):
    user_id = await _authorize(current_user, prod_agent_id)
    body = await _json_body(request, IssuerBody)
    agent_id = await _linked_agent(prod_agent_id, user_id)
    _charge_rate(user_id)
    try:
        answer = await _client().issuer_put(sub=contract.sub_for_user(user_id), agent_id=agent_id,
                                            registration=body.model_dump())
    except sandbox.SandboxProvisionError as exc:
        raise _sandbox_refusal(exc) from None
    response.headers["Cache-Control"] = NO_STORE
    return answer


@router.delete("/{prod_agent_id}/issuers/{issuer_id}")
async def delete_sandbox_issuer(prod_agent_id: str, response: Response,
                                issuer_id: int = Path(..., gt=0, le=MAX_ID),
                                current_user: dict = Depends(get_current_user)):
    user_id = await _authorize(current_user, prod_agent_id)
    agent_id = await _linked_agent(prod_agent_id, user_id)
    _charge_rate(user_id)
    try:
        answer = await _client().issuer_delete(sub=contract.sub_for_user(user_id), agent_id=agent_id,
                                               issuer_id=issuer_id)
    except sandbox.SandboxProvisionError as exc:
        raise _sandbox_refusal(exc) from None
    response.headers["Cache-Control"] = NO_STORE
    return answer


@router.get("/{prod_agent_id}/readiness")
async def get_sandbox_readiness(prod_agent_id: str, response: Response,
                                current_user: dict = Depends(get_current_user)):
    user_id = await _authorize(current_user, prod_agent_id)
    agent_id = await _linked_agent(prod_agent_id, user_id)
    _charge_rate(user_id)
    try:
        ready = await _client().readiness_get(sub=contract.sub_for_user(user_id), agent_id=agent_id)
    except sandbox.SandboxProvisionError as exc:
        raise _sandbox_refusal(exc) from None
    response.headers["Cache-Control"] = NO_STORE
    return {"issuer_registered": ready.issuer_registered, "test_purchase_completed": ready.test_purchase_completed}
